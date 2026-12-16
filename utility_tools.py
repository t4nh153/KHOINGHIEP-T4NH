"""
Các công cụ MCP tiện ích đời sống mở rộng:
1. Thời tiết chính xác dùng trực tiếp OpenWeatherMap API của người dùng (~0.2s, hiện tại & dự báo).
2. Đọc báo đa nguồn từ 5 tờ báo lớn Việt Nam: VnExpress, Tuổi Trẻ, Thanh Niên, Dân Trí, VietnamNet (hỗ trợ chế độ Tổng hợp đa báo).
3. Tra cứu Kết quả Bóng đá Trực tiếp (Live), các trận quốc tế vừa đá gần đây & lịch sắp tới (ESPN Live API + Bóng đá Việt Nam).
4. Tra cứu Kết quả Xổ số kiến thiết 3 miền Bắc - Trung - Nam (RSS XSKT).
"""

from __future__ import annotations

import datetime as dt
import html
import json
import math
import os
import random
import re
import threading
import unicodedata
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import httpx

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
DEFAULT_OWM_KEY = "ddc9e1b7171964a244720a31e006bb9e"

# ============================================================================
# HỆ THỐNG RSS ĐA BÁO CHÍ VIỆT NAM (5 TỜ BÁO LỚN)
# ============================================================================
MULTI_NEWS_SOURCES: dict[str, dict[str, str]] = {
    "vnexpress": {
        "name": "VnExpress",
        "tin_moi": "https://vnexpress.net/rss/tin-moi-nhat.rss",
        "thoi_su": "https://vnexpress.net/rss/thoi-su.rss",
        "giao_duc": "https://vnexpress.net/rss/giao-duc.rss",
        "khoa_hoc": "https://vnexpress.net/rss/khoa-hoc.rss",
        "cong_nghe": "https://vnexpress.net/rss/so-hoa.rss",
        "the_gioi": "https://vnexpress.net/rss/the-gioi.rss",
        "kinh_doanh": "https://vnexpress.net/rss/kinh-doanh.rss",
        "the_thao": "https://vnexpress.net/rss/the-thao.rss",
    },
    "tuoitre": {
        "name": "Báo Tuổi Trẻ",
        "tin_moi": "https://tuoitre.vn/rss/tin-moi-nhat.rss",
        "thoi_su": "https://tuoitre.vn/rss/thoi-su.rss",
        "giao_duc": "https://tuoitre.vn/rss/giao-duc.rss",
        "khoa_hoc": "https://tuoitre.vn/rss/khoa-hoc.rss",
        "cong_nghe": "https://tuoitre.vn/rss/nhip-song-so.rss",
        "the_gioi": "https://tuoitre.vn/rss/the-gioi.rss",
        "kinh_doanh": "https://tuoitre.vn/rss/kinh-doanh.rss",
        "the_thao": "https://tuoitre.vn/rss/the-thao.rss",
    },
    "thanhnien": {
        "name": "Báo Thanh Niên",
        "tin_moi": "https://thanhnien.vn/rss/home.rss",
        "thoi_su": "https://thanhnien.vn/rss/thoi-su.rss",
        "giao_duc": "https://thanhnien.vn/rss/giao-duc.rss",
        "khoa_hoc": "https://thanhnien.vn/rss/cong-nghe.rss",
        "cong_nghe": "https://thanhnien.vn/rss/cong-nghe.rss",
        "the_gioi": "https://thanhnien.vn/rss/the-gioi.rss",
        "kinh_doanh": "https://thanhnien.vn/rss/kinh-te.rss",
        "the_thao": "https://thanhnien.vn/rss/the-thao.rss",
    },
    "dantri": {
        "name": "Báo Dân Trí",
        "tin_moi": "https://dantri.com.vn/rss/home.rss",
        "thoi_su": "https://dantri.com.vn/rss/xa-hoi.rss",
        "giao_duc": "https://dantri.com.vn/rss/giao-duc.rss",
        "khoa_hoc": "https://dantri.com.vn/rss/khoa-hoc-cong-nghe.rss",
        "cong_nghe": "https://dantri.com.vn/rss/suc-manh-so.rss",
        "the_gioi": "https://dantri.com.vn/rss/the-gioi.rss",
        "kinh_doanh": "https://dantri.com.vn/rss/kinh-doanh.rss",
        "the_thao": "https://dantri.com.vn/rss/the-thao.rss",
    },
    "vietnamnet": {
        "name": "VietnamNet",
        "tin_moi": "https://vietnamnet.vn/rss/tin-moi-nhat.rss",
        "thoi_su": "https://vietnamnet.vn/rss/thoi-su.rss",
        "giao_duc": "https://vietnamnet.vn/rss/giao-duc.rss",
        "khoa_hoc": "https://vietnamnet.vn/rss/cong-nghe.rss",
        "cong_nghe": "https://vietnamnet.vn/rss/cong-nghe.rss",
        "the_gioi": "https://vietnamnet.vn/rss/the-gioi.rss",
        "kinh_doanh": "https://vietnamnet.vn/rss/kinh-doanh.rss",
        "the_thao": "https://vietnamnet.vn/rss/the-thao.rss",
    },
}

LOTTERY_FEEDS: dict[str, tuple[str, str]] = {
    "mien_bac": ("Xổ số Miền Bắc (XSMB)", "https://xskt.com.vn/rss-feed/mien-bac-xsmb.rss"),
    "mien_trung": ("Xổ số Miền Trung (XSMT)", "https://xskt.com.vn/rss-feed/mien-trung-xsmt.rss"),
    "mien_nam": ("Xổ số Miền Nam (XSMN)", "https://xskt.com.vn/rss-feed/mien-nam-xsmn.rss"),
}

# Các giải đấu bóng đá lớn trên thế giới (ESPN Live Scoreboard Codes)
FOOTBALL_LEAGUES: dict[str, list[tuple[str, str]]] = {
    "ngoai_hang_anh": [("Ngoại hạng Anh (Premier League)", "eng.1")],
    "cup_c1": [("Cúp C1 Châu Âu (Champions League)", "uefa.champions")],
    "cup_c2": [("Cúp C2 Châu Âu (Europa League)", "uefa.europa")],
    "la_liga": [("La Liga (Tây Ban Nha)", "esp.1")],
    "serie_a": [("Serie A (Ý)", "ita.1")],
    "bundesliga": [("Bundesliga (Đức)", "ger.1")],
    "ligue_1": [("Ligue 1 (Pháp)", "fra.1")],
    "quoc_te": [
        ("Giao hữu & Vòng loại Quốc tế FIFA", "fifa.world"),
        ("UEFA Nations League", "uefa.nations"),
        ("ASEAN Cup / AFF", "aff.championship"),
        ("Giao hữu Quốc tế", "fifa.friendly"),
    ],
    "tong_hop": [
        ("Ngoại hạng Anh", "eng.1"),
        ("Champions League (C1)", "uefa.champions"),
        ("La Liga", "esp.1"),
        ("Serie A", "ita.1"),
        ("Bundesliga", "ger.1"),
    ],
}


def _strip_html(raw: str) -> str:
    text = html.unescape(raw or "")
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return text.strip()


def _remove_accents(s: str) -> str:
    nfkd = unicodedata.normalize("NFKD", s.replace("đ", "d").replace("Đ", "D"))
    return "".join(c for c in nfkd if not unicodedata.combining(c))


def _normalize_vn_city_for_owm(loc: str) -> str:
    clean = _remove_accents(loc).lower()
    clean = re.sub(r"\b(tinh|thanh pho|tp\.?|quan|huyen)\b", " ", clean)
    clean = re.sub(r"\s+", " ", clean).strip()

    aliases = {
        "hcm": "Ho Chi Minh City,VN",
        "sai gon": "Ho Chi Minh City,VN",
        "ho chi minh": "Ho Chi Minh City,VN",
        "hn": "Hanoi,VN",
        "ha noi": "Hanoi,VN",
        "thai nguyen": "Thai Nguyen,VN",
        "hai phong": "Haiphong,VN",
        "da nang": "Da Nang,VN",
        "can tho": "Can Tho,VN",
        "ba ria vung tau": "Vung Tau,VN",
        "thua thien hue": "Hue,VN",
    }
    if clean in aliases:
        return aliases[clean]
    if "," in loc:
        return loc.strip()
    return f"{clean.title()},VN"


# ============================================================================
# 1. THỜI TIẾT DÙNG OPENWEATHERMAP API CỦA NGƯỜI DÙNG
# ============================================================================
def get_weather_forecast(location: str) -> dict[str, Any]:
    loc_input = (location or "Thái Nguyên").strip()
    api_key = os.getenv("OPENWEATHER_API_KEY", DEFAULT_OWM_KEY).strip() or DEFAULT_OWM_KEY
    owm_query = _normalize_vn_city_for_owm(loc_input)

    with httpx.Client(timeout=8.0, headers={"User-Agent": USER_AGENT}) as client:
        cur_resp = client.get(
            "https://api.openweathermap.org/data/2.5/weather",
            params={"q": owm_query, "appid": api_key, "units": "metric", "lang": "vi"},
        )
        if cur_resp.status_code != 200:
            cur_resp = client.get(
                "https://api.openweathermap.org/data/2.5/weather",
                params={"q": loc_input, "appid": api_key, "units": "metric", "lang": "vi"},
            )
        if cur_resp.status_code != 200:
            return {
                "status": "error",
                "message": f"Không tìm thấy dữ liệu thời tiết cho '{loc_input}'.",
            }

        cur_data = cur_resp.json()
        main_obj = cur_data.get("main") or {}
        wind_obj = cur_data.get("wind") or {}
        weather_list = cur_data.get("weather") or [{}]

        fc_resp = client.get(
            "https://api.openweathermap.org/data/2.5/forecast",
            params={
                "q": owm_query,
                "appid": api_key,
                "units": "metric",
                "lang": "vi",
                "cnt": 16,
            },
        )
        forecasts_by_day: dict[str, dict[str, Any]] = {}
        if fc_resp.status_code == 200:
            for item in fc_resp.json().get("list") or []:
                dt_txt = str(item.get("dt_txt") or "")
                if len(dt_txt) < 10:
                    continue
                day_str = dt_txt[:10]
                m = item.get("main") or {}
                w = (item.get("weather") or [{}])[0]
                pop = round(float(item.get("pop") or 0) * 100)
                temp_val = float(m.get("temp") or 0)

                if day_str not in forecasts_by_day:
                    forecasts_by_day[day_str] = {
                        "date": day_str,
                        "min_c": temp_val,
                        "max_c": temp_val,
                        "rain_chance_percent": pop,
                        "condition": w.get("description", ""),
                    }
                else:
                    d_entry = forecasts_by_day[day_str]
                    d_entry["min_c"] = min(d_entry["min_c"], temp_val)
                    d_entry["max_c"] = max(d_entry["max_c"], temp_val)
                    d_entry["rain_chance_percent"] = max(d_entry["rain_chance_percent"], pop)
                    if "12:00:00" in dt_txt and w.get("description"):
                        d_entry["condition"] = w["description"]

    days_list = list(forecasts_by_day.values())
    return {
        "status": "ok",
        "location": loc_input,
        "current": {
            "temperature_c": round(float(main_obj.get("temp") or 0), 1),
            "feels_like_c": round(float(main_obj.get("feels_like") or 0), 1),
            "humidity_percent": main_obj.get("humidity"),
            "wind_ms": wind_obj.get("speed"),
            "condition": weather_list[0].get("description", ""),
        },
        "upcoming_days": days_list[:2],
    }


# ============================================================================
# 2. ĐỌC BÁO ĐA NGUỒN (VNEXPRESS, TUỔI TRẺ, THANH NIÊN, DÂN TRÍ, VIETNAMNET)
# ============================================================================
def _fetch_rss_items(client: httpx.Client, source_name: str, url: str, max_items: int) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    try:
        resp = client.get(url)
        if resp.status_code != 200:
            return out
        root = ET.fromstring(resp.text)
        for item in root.findall("./channel/item")[:max_items]:
            title = _strip_html(item.findtext("title") or "")
            desc = _strip_html(item.findtext("description") or "")
            if title:
                out.append(
                    {
                        "newspaper": source_name,
                        "title": title,
                        "summary": desc[:240],
                    }
                )
    except Exception:
        pass
    return out


def get_vietnam_news(
    category: str = "tin_moi",
    source: str = "tong_hop",
    limit: int = 5,
) -> dict[str, Any]:
    cat_key = (category or "tin_moi").strip().lower()
    src_key = (source or "tong_hop").strip().lower()
    limit = max(1, min(int(limit or 5), 8))

    articles: list[dict[str, str]] = []
    with httpx.Client(timeout=7.0, headers={"User-Agent": USER_AGENT}, follow_redirects=True) as client:
        if src_key in MULTI_NEWS_SOURCES:
            src_cfg = MULTI_NEWS_SOURCES[src_key]
            feed_url = src_cfg.get(cat_key) or src_cfg["tin_moi"]
            articles = _fetch_rss_items(client, src_cfg["name"], feed_url, limit)
        else:
            # Chế độ Tổng hợp đa báo: Lấy tin đầu bảng từ VnExpress, Tuổi Trẻ, Thanh Niên, Dân Trí
            per_paper = max(2, (limit + 2) // 3)
            for paper_id in ("vnexpress", "tuoitre", "thanhnien", "dantri"):
                src_cfg = MULTI_NEWS_SOURCES[paper_id]
                feed_url = src_cfg.get(cat_key) or src_cfg["tin_moi"]
                items = _fetch_rss_items(client, src_cfg["name"], feed_url, per_paper)
                articles.extend(items)
                if len(articles) >= limit + 2:
                    break
            articles = articles[:limit]

    return {
        "status": "ok",
        "source_mode": src_key,
        "category": cat_key,
        "count": len(articles),
        "articles": articles,
    }


# ============================================================================
# 3. KẾT QUẢ BÓNG ĐÁ TRỰC TIẾP & QUỐC TẾ GẦN ĐÂY (ESPN LIVE SCOREBOARD + VN)
# ============================================================================
def get_football_scores(league: str = "tong_hop") -> dict[str, Any]:
    lg_key = (league or "tong_hop").strip().lower()

    # Nếu hỏi riêng về bóng đá Việt Nam -> Đọc tin/kết quả mới nhất từ chuyên mục bóng đá VN
    if lg_key == "viet_nam":
        with httpx.Client(timeout=7.0, headers={"User-Agent": USER_AGENT}, follow_redirects=True) as client:
            vn_items = _fetch_rss_items(client, "VnExpress Bóng đá", "https://vnexpress.net/rss/the-thao.rss", 5)
            tt_items = _fetch_rss_items(client, "Tuổi Trẻ Thể thao", "https://tuoitre.vn/rss/the-thao.rss", 4)
        return {
            "status": "ok",
            "league": "Thể thao & Bóng đá Việt Nam",
            "updates": (vn_items + tt_items)[:6],
        }

    leagues_to_check = FOOTBALL_LEAGUES.get(lg_key) or FOOTBALL_LEAGUES["tong_hop"]

    # ESPN Soccer Scoreboard nhận từng ngày đơn lẻ YYYYMMDD (hoặc để trống cho vòng đấu trực tiếp hiện tại)
    now_utc = dt.datetime.now(dt.timezone.utc)
    date_params_list: list[dict[str, str]] = [
        {},  # Vòng đấu hiện tại & các trận đang Live trực tiếp
        {"dates": (now_utc - dt.timedelta(days=1)).strftime("%Y%m%d")},
        {"dates": (now_utc - dt.timedelta(days=2)).strftime("%Y%m%d")},
    ]

    live_matches: list[dict[str, Any]] = []
    finished_matches: list[dict[str, Any]] = []
    upcoming_matches: list[dict[str, Any]] = []
    seen_event_ids: set[str] = set()

    from concurrent.futures import ThreadPoolExecutor

    def _fetch_one(args_tuple: tuple[str, str, dict[str, str]]) -> tuple[str, list[dict[str, Any]]]:
        label, code, q_params = args_tuple
        try:
            with httpx.Client(timeout=6.0, headers={"User-Agent": USER_AGENT}) as client:
                r = client.get(
                    f"https://site.api.espn.com/apis/site/v2/sports/soccer/{code}/scoreboard",
                    params=q_params,
                )
                if r.status_code == 200:
                    return label, (r.json().get("events") or [])
        except Exception:
            pass
        return label, []

    tasks = [
        (lg_label, lg_code, qp)
        for lg_label, lg_code in leagues_to_check
        for qp in date_params_list
    ]

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_fetch_one, tasks))

    for lg_label, events in results:
        for ev in events:
            ev_id = str(ev.get("id") or "")
            if ev_id and ev_id in seen_event_ids:
                continue
            if ev_id:
                seen_event_ids.add(ev_id)

            comps = ev.get("competitions") or []
            if not comps:
                continue
            comp = comps[0]
            competitors = comp.get("competitors") or []
            if len(competitors) < 2:
                continue

            home = next((c for c in competitors if c.get("homeAway") == "home"), competitors[0])
            away = next((c for c in competitors if c.get("homeAway") == "away"), competitors[1])
            home_name = (home.get("team") or {}).get("displayName", "")
            away_name = (away.get("team") or {}).get("displayName", "")
            home_score = home.get("score", "0")
            away_score = away.get("score", "0")

            st_obj = ev.get("status") or {}
            st_type = st_obj.get("type") or {}
            state = st_type.get("state", "")  # 'in' (đang đá), 'post' (kết thúc), 'pre' (chưa đá)
            detail_clock = st_type.get("shortDetail") or st_type.get("description") or ""

            # Trích xuất cầu thủ ghi bàn (nếu có)
            scorers: list[str] = []
            for d in comp.get("details") or []:
                if d.get("scoringPlay"):
                    athletes = d.get("athletesInvolved") or []
                    clock_v = (d.get("clock") or {}).get("displayValue", "")
                    if athletes:
                        a_name = athletes[0].get("displayName", "")
                        scorers.append(f"{a_name} ({clock_v})" if clock_v else a_name)

            match_info: dict[str, Any] = {
                "league": lg_label,
                "date": str(ev.get("date") or "")[:10],
                "match": f"{home_name} vs {away_name}",
                "score": f"{home_score} - {away_score}" if state in ("in", "post") else "Chưa đá",
                "status": detail_clock,
            }
            if scorers:
                match_info["goal_scorers"] = ", ".join(scorers[:5])

            if state == "in":
                live_matches.append(match_info)
            elif state == "post":
                finished_matches.append(match_info)
            else:
                upcoming_matches.append(match_info)

    # Sắp xếp trận vừa đá gần nhất lên đầu
    finished_matches.sort(key=lambda x: x.get("date", ""), reverse=True)
    upcoming_matches.sort(key=lambda x: x.get("date", ""))

    return {
        "status": "ok",
        "live_now_count": len(live_matches),
        "live_matches": live_matches[:8],
        "recent_finished_matches": finished_matches[:10],
        "upcoming_matches": upcoming_matches[:6],
    }


# ============================================================================
# 4. TRA CỨU KẾT QUẢ XỔ SỐ 3 MIỀN (XSKT RSS)
# ============================================================================
def get_lottery_results(region: str = "mien_bac") -> dict[str, Any]:
    reg_norm = _remove_accents(region or "mien_bac").lower()
    if "nam" in reg_norm or "xsmn" in reg_norm or "hcm" in reg_norm:
        key = "mien_nam"
    elif "trung" in reg_norm or "xsmt" in reg_norm or "da nang" in reg_norm:
        key = "mien_trung"
    else:
        key = "mien_bac"

    label, rss_url = LOTTERY_FEEDS[key]
    with httpx.Client(timeout=8.0, headers={"User-Agent": USER_AGENT}, follow_redirects=True) as client:
        resp = client.get(rss_url)
        resp.raise_for_status()
        xml_text = resp.text

    root = ET.fromstring(xml_text)
    latest_items: list[dict[str, str]] = []
    for item in root.findall("./channel/item")[:2]:
        title = _strip_html(item.findtext("title") or "")
        desc = _strip_html(item.findtext("description") or "")
        if title or desc:
            latest_items.append(
                {
                    "draw_title": title,
                    "results_detail": desc[:850],
                }
            )

    if not latest_items:
        return {"status": "empty", "message": f"Chưa lấy được kết quả {label} lúc này."}

    return {
        "status": "ok",
        "region": label,
        "latest_draws": latest_items,
    }


# ============================================================================
# 5. ĐẾM NGƯỢC NGÀY THI TỐT NGHIỆP THPT QUỐC GIA + LỜI ĐỘNG VIÊN
# ============================================================================
_VN_TZ = dt.timezone(dt.timedelta(hours=7))

_MOTIVATION_QUOTES = [
    "Mỗi ngày tiến bộ thêm một phần trăm, đến ngày thi bạn sẽ bất ngờ với chính mình!",
    "Chỉ cần tập trung trọn vẹn 25 phút hôm nay, một chương khó cũng sẽ trở nên dễ dàng.",
    "Không cần học quá sức trong một đêm, chỉ cần đều đặn mỗi ngày không bỏ cuộc!",
    "Sai ở lúc luyện tập là điều tuyệt vời nhất, vì vào phòng thi bạn sẽ không bao giờ sai câu đó nữa.",
    "Một công thức nhớ chắc hôm nay có thể là điểm cộng quyết định cánh cửa đại học mơ ước của bạn.",
    "Hít thở sâu, giữ nhịp Pomodoro 25 phút học, 5 phút nghỉ — kiên trì chính là siêu năng lực của người đỗ cao!",
    "Mọi nỗ lực thầm lặng lúc này đều đang viết nên kết quả rực rỡ vào tháng Sáu tới.",
]


def get_thpt_exam_countdown(custom_exam_date: str | None = None) -> dict[str, Any]:
    now_vn = dt.datetime.now(_VN_TZ)
    today = now_vn.date()

    raw_date = (custom_exam_date or os.environ.get("THPT_EXAM_DATE", "")).strip()
    exam_date: dt.date | None = None
    if raw_date:
        try:
            exam_date = dt.date.fromisoformat(raw_date)
        except ValueError:
            exam_date = None

    if exam_date is None:
        # Kỳ thi Tốt nghiệp THPT Quốc gia thường diễn ra cuối tháng 6 (mặc định 26/06)
        candidate = dt.date(today.year, 6, 26)
        exam_date = candidate if candidate >= today else dt.date(today.year + 1, 6, 26)

    days_left = (exam_date - today).days
    quote = _MOTIVATION_QUOTES[today.toordinal() % len(_MOTIVATION_QUOTES)]

    if days_left > 0:
        summary = f"Còn đúng {days_left} ngày (khoảng {days_left // 7} tuần) nữa là tới kỳ thi Tốt nghiệp THPT Quốc gia ({exam_date.strftime('%d/%m/%Y')})."
    elif days_left == 0:
        summary = f"Hôm nay ({exam_date.strftime('%d/%m/%Y')}) chính là ngày thi Tốt nghiệp THPT! Chúc bạn thật bình tĩnh, tự tin và làm bài xuất sắc!"
    else:
        summary = f"Kỳ thi ngày {exam_date.strftime('%d/%m/%Y')} đã diễn ra cách đây {-days_left} ngày."

    return {
        "status": "ok",
        "today_vn": now_vn.strftime("%d/%m/%Y %H:%M"),
        "exam_date": exam_date.strftime("%d/%m/%Y"),
        "days_left": days_left,
        "weeks_left": max(0, days_left // 7),
        "summary": summary,
        "motivation": quote,
    }


# ============================================================================
# 6. QUẢN LÝ BÁO THỨC & CÀI ĐẶT CHUÔNG BÁO THỨC (ĐỒNG BỘ GIỜ VIỆT NAM UTC+7)
# ============================================================================
_ALARM_LOCK = threading.Lock()
_ALARM_FILE = Path(
    os.environ.get(
        "LUMI_ALARM_FILE",
        "/tmp/lumi_alarms.json" if os.name != "nt" else "lumi_alarms.json",
    )
)

ALARM_RINGTONES: dict[str, str] = {
    "nhe_nhang": "Chuông nhẹ nhàng êm dịu",
    "piano_sang": "Piano buổi sáng trong trẻo",
    "lofi_binh_minh": "Nhạc Lofi bình minh thư giãn",
    "soi_dong": "Chuông sôi động đánh thức nhanh",
    "chuong_co_dien": "Chuông đồng hồ cổ điển",
}


def _load_alarms() -> list[dict[str, Any]]:
    if not _ALARM_FILE.exists():
        return []
    try:
        data = json.loads(_ALARM_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save_alarms(alarms: list[dict[str, Any]]) -> None:
    try:
        _ALARM_FILE.write_text(json.dumps(alarms, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def get_active_alarms_list() -> list[dict[str, Any]]:
    with _ALARM_LOCK:
        return [a for a in _load_alarms() if a.get("enabled", True)]


def _parse_hhmm(raw: str) -> tuple[int, int] | None:
    s = (raw or "").strip().lower()
    s = s.replace("h", ":").replace("giờ", ":").replace(" ", "")
    m = re.match(r"^(\d{1,2})(?::(\d{1,2}))?$", s)
    if not m:
        return None
    hh = int(m.group(1))
    mm = int(m.group(2) or 0)
    if 0 <= hh <= 23 and 0 <= mm <= 59:
        return hh, mm
    return None


def manage_alarms(
    action: str = "xem",
    gio: str = "",
    nhan: str = "Báo thức học tập LUMI",
    lap_lai: str = "mot_lan",
    kieu_chuong: str = "piano_sang",
    alarm_id: str = "",
) -> dict[str, Any]:
    act = _remove_accents(action or "xem").lower().strip()
    now_vn = dt.datetime.now(_VN_TZ)

    ringtone_key = kieu_chuong if kieu_chuong in ALARM_RINGTONES else "piano_sang"

    with _ALARM_LOCK:
        alarms = _load_alarms()

        if act in ("xem", "list", "danh_sach"):
            return {
                "status": "ok",
                "current_time_vn": now_vn.strftime("%H:%M %d/%m/%Y"),
                "total": len(alarms),
                "alarms": alarms,
                "available_ringtones": ALARM_RINGTONES,
            }

        if act in ("dat", "set", "them", "add"):
            parsed = _parse_hhmm(gio)
            if not parsed:
                return {
                    "status": "error",
                    "message": "Giờ báo thức chưa hợp lệ. Hãy đọc rõ giờ phút dạng HH:MM (ví dụ 06:00 hoặc 21:30).",
                }
            hh, mm = parsed
            time_str = f"{hh:02d}:{mm:02d}"
            target_dt = now_vn.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if target_dt <= now_vn:
                target_dt += dt.timedelta(days=1)
            mins_until = int((target_dt - now_vn).total_seconds() // 60)

            new_id = f"ALM-{len(alarms) + 1:02d}-{hh:02d}{mm:02d}"
            item = {
                "id": new_id,
                "time": time_str,
                "label": (nhan or "Báo thức học tập LUMI").strip(),
                "repeat": lap_lai or "mot_lan",
                "ringtone": ringtone_key,
                "ringtone_name": ALARM_RINGTONES[ringtone_key],
                "enabled": True,
                "created_at": now_vn.strftime("%Y-%m-%d %H:%M"),
            }
            alarms = [a for a in alarms if a.get("time") != time_str]
            alarms.append(item)
            alarms.sort(key=lambda x: x.get("time", ""))
            _save_alarms(alarms)

            hrs_left, rem_mins = divmod(mins_until, 60)
            countdown_text = f"{hrs_left} giờ {rem_mins} phút" if hrs_left > 0 else f"{rem_mins} phút"
            hint = (
                f"Nếu khoảng thời gian nhỏ hơn 180 phút (hiện còn {mins_until} phút), bạn có thể bật kèm "
                f"self.pomodoro.start(minutes={mins_until}, subject='{item['label']}') để đếm ngược trực tiếp trên màn hình LUMI."
                if 1 <= mins_until <= 180
                else "Báo thức đã lưu trên hệ thống LUMI Cloud và sẵn sàng đồng bộ qua /api/alarms."
            )
            return {
                "status": "ok",
                "message": f"Đã đặt báo thức lúc {time_str} ({item['label']}) với {item['ringtone_name']}. Còn {countdown_text} nữa sẽ tới giờ.",
                "alarm": item,
                "minutes_until": mins_until,
                "instruction": hint,
            }

        if act in ("chon_chuong", "doi_chuong", "ringtone"):
            if not alarms:
                return {
                    "status": "ok",
                    "message": f"Đã chọn mặc định kiểu chuông: {ALARM_RINGTONES[ringtone_key]}. Hiện chưa có báo thức nào đang đặt.",
                    "available_ringtones": ALARM_RINGTONES,
                }
            updated = 0
            for a in alarms:
                if not alarm_id or a.get("id") == alarm_id or (gio and a.get("time") == gio):
                    a["ringtone"] = ringtone_key
                    a["ringtone_name"] = ALARM_RINGTONES[ringtone_key]
                    updated += 1
            _save_alarms(alarms)
            return {
                "status": "ok",
                "message": f"Đã đổi chuông báo thức sang '{ALARM_RINGTONES[ringtone_key]}' cho {updated} báo thức.",
                "alarms": alarms,
            }

        if act in ("xoa", "delete", "tat", "cancel", "huy"):
            if alarm_id.lower() in ("all", "tat_ca") or (not alarm_id and not gio):
                count = len(alarms)
                _save_alarms([])
                return {"status": "ok", "message": f"Đã xóa toàn bộ {count} báo thức."}
            before = len(alarms)
            parsed = _parse_hhmm(gio) if gio else None
            target_t = f"{parsed[0]:02d}:{parsed[1]:02d}" if parsed else ""
            alarms = [
                a for a in alarms
                if not ((alarm_id and a.get("id") == alarm_id) or (target_t and a.get("time") == target_t))
            ]
            _save_alarms(alarms)
            removed = before - len(alarms)
            return {
                "status": "ok",
                "message": f"Đã hủy {removed} báo thức." if removed else "Không tìm thấy báo thức khớp để hủy.",
                "alarms": alarms,
            }

    return {"status": "error", "message": f"Hành động báo thức '{action}' không hợp lệ."}


# ============================================================================
# 7. TƯ VẤN HƯỚNG NGHIỆP & CHỌN KHỐI THI / NGÀNH ĐẠI HỌC (GDPT 2018)
# ============================================================================
_CAREER_GUIDE_DB: dict[str, dict[str, Any]] = {
    "A00": {
        "name": "Khối A00 (Toán - Vật lý - Hóa học)",
        "majors": [
            "Công nghệ thông tin, Trí tuệ nhân tạo (AI) & Khoa học dữ liệu",
            "Kỹ thuật Điện tử - Viễn thông, Vi mạch bán dẫn, Tự động hóa & Robot",
            "Kỹ thuật Hóa học, Vật liệu mới, Năng lượng tái tạo",
            "Tài chính định lượng, Logistics và Quản lý chuỗi cung ứng",
        ],
        "top_unis": "ĐH Bách khoa Hà Nội, ĐH Công nghệ (ĐHQGHN), ĐH Bách khoa TP.HCM, HV Công nghệ Bưu chính Viễn thông",
        "advice": "Khối A00 rất mạnh cho khối Kỹ thuật - Công nghệ và Vi mạch bán dẫn đang khát nhân lực 5-10 năm tới.",
    },
    "A01": {
        "name": "Khối A01 (Toán - Vật lý - Tiếng Anh)",
        "majors": [
            "Khoa học máy tính, Kỹ thuật phần mềm, An toàn thông tin",
            "Kinh tế đối ngoại, Thương mại điện tử, Fintech",
            "Kỹ thuật Hàng không, Cơ điện tử, Thiết kế vi mạch",
        ],
        "top_unis": "ĐH Ngoại thương, ĐH Kinh tế Quốc dân, ĐH Bách khoa, ĐH FPT, ĐH Quốc tế",
        "advice": "Lợi thế Tiếng Anh giúp bạn dễ xin học bổng, làm việc tại tập đoàn công nghệ đa quốc gia.",
    },
    "B00": {
        "name": "Khối B00 (Toán - Hóa học - Sinh học)",
        "majors": [
            "Y khoa, Răng - Hàm - Mặt, Dược học, Điều dưỡng",
            "Công nghệ sinh học, Kỹ thuật y sinh, Công nghệ thực phẩm",
            "Khoa học môi trường, Nông nghiệp công nghệ cao",
        ],
        "top_unis": "ĐH Y Hà Nội, ĐH Dược Hà Nội, ĐH Y Dược TP.HCM, ĐH Y Dược Thái Nguyên",
        "advice": "Phù hợp người cẩn thận, kiên trì, yêu thích chăm sóc sức khỏe và nghiên cứu sinh - hóa ứng dụng.",
    },
    "D01": {
        "name": "Khối D01 (Toán - Ngữ văn - Tiếng Anh)",
        "majors": [
            "Kinh doanh quốc tế, Marketing số, Quản trị kinh doanh",
            "Ngôn ngữ Anh, Quan hệ quốc tế, Truyền thông đa phương tiện",
            "Luật kinh tế, Sư phạm Tiếng Anh, Sư phạm Toán",
        ],
        "top_unis": "ĐH Ngoại thương, ĐH Kinh tế Quốc dân, HV Ngoại giao, ĐH Sư phạm Hà Nội",
        "advice": "Khối D01 có phổ ngành rộng nhất, kết hợp tốt giữa tư duy logic và kỹ năng giao tiếp ngoại ngữ.",
    },
    "C00": {
        "name": "Khối C00 (Ngữ văn - Lịch sử - Địa lý)",
        "majors": [
            "Báo chí, Truyền thông, Quan hệ công chúng",
            "Luật học, Tâm lý học, Sư phạm Văn - Sử - Địa",
            "Du lịch - Lữ hành, Quản trị dịch vụ văn hóa",
        ],
        "top_unis": "ĐH KHXH&NV (ĐHQGHN / TP.HCM), HV Báo chí và Tuyên truyền, ĐH Luật Hà Nội",
        "advice": "Phù hợp bạn có tư duy ngôn ngữ sắc bén, giàu cảm xúc, thích viết lách, nghiên cứu xã hội hoặc sư phạm.",
    },
    "D07": {
        "name": "Khối D07 (Toán - Hóa học - Tiếng Anh)",
        "majors": [
            "Hóa dược, Công nghệ thực phẩm, Kỹ thuật hóa học chất lượng cao",
            "Kinh tế quốc tế, Quản trị chuỗi cung ứng, Khoa học dữ liệu",
        ],
        "top_unis": "ĐH Bách khoa, ĐH Khoa học Tự nhiên, ĐH Kinh tế Quốc dân",
        "advice": "Lựa chọn thông minh cho bạn học chắc Toán - Hóa và có thế mạnh Tiếng Anh thay vì Vật lý.",
    },
}


_CUTOFF_CACHE: dict[str, Any] | None = None

_METHOD_LABELS: dict[str, str] = {
    "THPT": "Điểm thi THPT",
    "HSA": "ĐGNL HSA (ĐHQG HN)",
    "TSA": "ĐGTD TSA (Bách khoa HN)",
    "VACT": "ĐGNL V-ACT (ĐHQG HCM)",
    "HOCBA": "Xét học bạ",
    "KETHOP": "Xét tuyển kết hợp",
    "VSAT": "Đánh giá đầu vào V-SAT",
    "SPT": "ĐGNL Sư phạm (SPT)",
}

_MAJOR_SYNONYMS: dict[str, list[str]] = {
    "cong nghe thong tin": ["cong nghe thong tin", "khoa hoc may tinh", "ky thuat phan mem", "an toan thong tin", "tri tue nhan tao"],
    "cntt": ["cong nghe thong tin", "khoa hoc may tinh", "ky thuat phan mem", "an toan thong tin", "tri tue nhan tao"],
    "it": ["cong nghe thong tin", "khoa hoc may tinh", "ky thuat phan mem"],
    "ai": ["tri tue nhan tao", "khoa hoc du lieu", "khoa hoc may tinh"],
    "tri tue nhan tao": ["tri tue nhan tao", "khoa hoc du lieu", "khoa hoc may tinh"],
    "lap trinh": ["ky thuat phan mem", "cong nghe thong tin", "khoa hoc may tinh"],
    "vi mach": ["vi mach", "ban dan", "dien tu", "ky thuat may tinh"],
    "tu dong hoa": ["tu dong hoa", "co dien tu", "dieu khien", "robot"],
    "y khoa": ["y khoa", "bac si", "rang ham mat", "y hoc"],
    "bac si": ["y khoa", "rang ham mat", "y hoc co truyen"],
    "duoc": ["duoc hoc", "hoa duoc"],
    "kinh te": ["kinh te", "tai chinh", "quan tri kinh doanh", "kinh doanh quoc te", "ke toan"],
    "marketing": ["marketing", "truyen thong", "thuong mai dien tu"],
    "luat": ["luat"],
    "su pham": ["su pham"],
    "ngoai ngu": ["ngon ngu anh", "ngon ngu trung", "ngon ngu nhat", "ngon ngu han"],
    "tieng anh": ["ngon ngu anh", "su pham tieng anh"],
    "logistics": ["logistics", "chuoi cung ung", "kinh doanh quoc te"],
    "dien tu": ["dien tu", "vien thong", "tu dong hoa"],
    "co khi": ["co khi", "co dien tu", "o to"],
    "o to": ["o to", "co khi"],
    "hoa hoc": ["hoa hoc", "ky thuat hoa hoc", "hoa duoc", "cong nghe thuc pham"],
}

_SCHOOL_ALIASES: dict[str, list[str]] = {
    "bach khoa ha noi": ["BKA"],
    "bkhn": ["BKA"],
    "hust": ["BKA"],
    "kinh te quoc dan": ["KHA"],
    "neu": ["KHA"],
    "ngoai thuong": ["NTH", "NTS"],
    "ftu": ["NTH", "NTS"],
    "cong nghiep ha noi": ["DCN"],
    "haui": ["DCN"],
    "buu chinh": ["BVH", "BVS"],
    "ptit": ["BVH", "BVS"],
    "y ha noi": ["YHB"],
    "duoc ha noi": ["DKH"],
    "bach khoa hcm": ["QSB"],
    "bach khoa tphcm": ["QSB"],
    "su pham ha noi": ["SPH"],
    "cong nghe": ["QHI"],
    "uet": ["QHI"],
    "thuong mai": ["TMU"],
    "tai chinh": ["HTC"],
    "ngan hang": ["NHH"],
    "luat ha noi": ["LPH"],
    "ngoai giao": ["HQT"],
    "fpt": ["FPT"],
    "giao thong van tai": ["GHA", "GSA"],
    "xay dung": ["XDA"],
    "thuy loi": ["TLA"],
    "thai nguyen": ["DTZ", "DTK", "DTY", "DTE", "DTS", "DTF"],
}


def _load_cutoff_db() -> dict[str, Any]:
    """Nạp lười kho điểm chuẩn 295 trường nén gzip (~272 KB, tốn < 4 MB RAM)."""
    global _CUTOFF_CACHE
    if _CUTOFF_CACHE is not None:
        return _CUTOFF_CACHE

    import gzip

    candidates = (
        Path(__file__).resolve().parent / "diem_chuan_compact.json.gz",
        Path(__file__).resolve().parent.parent / "src" / "diem_chuan_compact.json.gz",
        Path(__file__).resolve().parent.parent / "UPLOAD_LEN_GITHUB" / "diem_chuan_compact.json.gz",
    )
    for p in candidates:
        if p.exists():
            try:
                with gzip.open(p, "rt", encoding="utf-8") as f:
                    raw = json.load(f)
                schools = raw.get("schools") or {}
                schools_norm = {
                    code: _remove_accents(name).lower()
                    for code, name in schools.items()
                }
                rows_indexed = []
                for row in raw.get("rows") or []:
                    # [ma_truong, nam, method_code, ten_nganh, to_hop, diem_chuan, ma_nganh]
                    rows_indexed.append((
                        row[0],
                        row[1],
                        row[2],
                        row[3],
                        _remove_accents(row[3]).lower(),
                        row[4],
                        row[5],
                        row[6],
                    ))
                _CUTOFF_CACHE = {
                    "updated_at": raw.get("updated_at"),
                    "schools": schools,
                    "schools_norm": schools_norm,
                    "rows": rows_indexed,
                }
                return _CUTOFF_CACHE
            except Exception:
                pass
    _CUTOFF_CACHE = {"schools": {}, "schools_norm": {}, "rows": []}
    return _CUTOFF_CACHE


def _parse_score_number(text: str) -> float | None:
    if not text:
        return None
    m = re.search(r"(\d+(?:[.,]\d+)?)", str(text))
    if not m:
        return None
    try:
        return float(m.group(1).replace(",", "."))
    except ValueError:
        return None


def _normalize_method_filter(phuong_thuc: str, target_val: float | None, raw_hint: str) -> str:
    pt = _remove_accents(f"{phuong_thuc} {raw_hint}").lower()
    if any(k in pt for k in ("tsa", "tu duy", "bach khoa")):
        if "tsa" in pt or "tu duy" in pt:
            return "TSA"
    if any(k in pt for k in ("hsa", "nang luc ha noi", "dgnl hn", "dgnl ha noi")):
        return "HSA"
    if any(k in pt for k in ("v-act", "vact", "nang luc hcm", "dgnl hcm", "tp hcm")):
        return "VACT"
    if "vsat" in pt or "v-sat" in pt:
        return "VSAT"
    if "spt" in pt:
        return "SPT"
    if "hoc ba" in pt:
        return "HOCBA"
    if "ket hop" in pt:
        return "KETHOP"
    if "thpt" in pt or "tot nghiep" in pt:
        return "THPT"
    if "tat ca" in pt or "all" in pt:
        return "ALL"
    # Suy luận thông minh từ thang điểm nếu người dùng chỉ đọc số điểm
    if target_val is not None:
        if target_val > 200:
            return "VACT"
        if target_val > 30:
            return "HSA"
        return "THPT"
    return "ALL"


def get_career_guidance(
    to_hop: str = "",
    so_thich: str = "",
    muc_tieu_diem: str = "",
    phuong_thuc: str = "",
    truong: str = "",
) -> dict[str, Any]:
    """Tư vấn hướng nghiệp chuyên sâu + tra cứu điểm chuẩn thật của 295 trường Đại học
    (đầy đủ các phương thức: THPT, ĐGNL HSA, ĐGTD TSA, ĐGNL V-ACT, Học bạ, Kết hợp).
    """
    key = (to_hop or "").strip().upper()
    interest_norm = _remove_accents(so_thich or "").lower().strip()
    school_norm = _remove_accents(truong or "").lower().strip()
    target_val = _parse_score_number(muc_tieu_diem)
    method_code = _normalize_method_filter(phuong_thuc or "", target_val, f"{muc_tieu_diem} {so_thich}")

    # 1. Xác định khối thi & định hướng nghề nghiệp nền tảng
    explicit_block = key if re.match(r"^[ABCD]\d{2}$", key) else ""
    guide_key = key if key in _CAREER_GUIDE_DB else ""
    if not guide_key:
        if any(k in interest_norm for k in ("y ", "y khoa", "bac si", "duoc", "sinh", "benh vien")):
            guide_key = "B00"
        elif any(k in interest_norm for k in ("bao chi", "luat", "su ", "dia ", "van ", "tam ly")):
            guide_key = "C00"
        elif any(k in interest_norm for k in ("kinh te", "marketing", "ngoai ngu", "truyen thong", "tieng anh", "quan tri")):
            guide_key = "D01"
        elif any(k in interest_norm for k in ("anh", "phan mem", "lap trinh", "fintech", "cntt", "it")):
            guide_key = "A01"
        elif any(k in interest_norm for k in ("hoa", "thuc pham")):
            guide_key = "D07"
        else:
            guide_key = "A00"
    info = _CAREER_GUIDE_DB[guide_key]

    # 2. Tra cứu kho điểm chuẩn thật 295 trường Đại học
    db = _load_cutoff_db()
    schools = db["schools"]
    schools_norm = db["schools_norm"]
    rows = db["rows"]

    # Lọc trường nếu học sinh nhắc tên trường hoặc mã trường
    matched_school_codes: set[str] = set()
    if school_norm:
        up_code = truong.strip().upper()
        if up_code in schools:
            matched_school_codes.add(up_code)
        for alias, codes in _SCHOOL_ALIASES.items():
            if alias in school_norm:
                matched_school_codes.update(c for c in codes if c in schools)
        if not matched_school_codes:
            tokens = [t for t in re.split(r"\s+", school_norm) if len(t) >= 2 and t not in ("dai", "hoc", "truong", "vien")]
            for sc, sname in schools_norm.items():
                if school_norm in sname or (tokens and all(t in sname for t in tokens)):
                    matched_school_codes.add(sc)

    # Tạo bộ từ khóa ngành học để tìm chính xác
    major_terms: list[str] = []
    if interest_norm:
        for k, syns in _MAJOR_SYNONYMS.items():
            if k in interest_norm:
                major_terms.extend(syns)
        if not major_terms:
            cleaned = re.sub(r"\b(nghe nghiep|nganh|thich|muon|hoc|ve|lam)\b", " ", interest_norm)
            cleaned = re.sub(r"\s+", " ", cleaned).strip()
            if len(cleaned) >= 2:
                major_terms.append(cleaned)

    def _match_row(r: tuple) -> bool:
        sc, yr, mcode, nganh, nganh_norm, to_hop_str, mark, ma_nganh = r
        if matched_school_codes and sc not in matched_school_codes:
            return False
        if method_code != "ALL" and mcode != method_code:
            return False
        if explicit_block and mcode == "THPT":
            if explicit_block not in (to_hop_str or "").upper():
                return False
        if major_terms:
            if not any(term in nganh_norm for term in major_terms):
                return False
        return True

    matched = [r for r in rows if _match_row(r)]
    # Nếu lọc quá chặt không ra kết quả (vd: trường không xét tổ hợp đó), nới lỏng tổ hợp/phương thức
    if not matched and matched_school_codes:
        matched = [
            r for r in rows
            if r[0] in matched_school_codes
            and (not major_terms or any(t in r[4] for t in major_terms))
        ]
    elif not matched and major_terms and method_code != "ALL":
        matched = [r for r in rows if any(t in r[4] for t in major_terms)]

    def _fmt_entry(r: tuple) -> dict[str, Any]:
        sc, yr, mcode, nganh, _, to_hop_str, mark, ma_nganh = r
        return {
            "ma_truong": sc,
            "truong": schools.get(sc, sc),
            "nganh": re.sub(r"\s+", " ", nganh).strip(),
            "ma_nganh": ma_nganh,
            "phuong_thuc": _METHOD_LABELS.get(mcode, mcode),
            "to_hop": to_hop_str or "Theo phương thức riêng",
            "diem_chuan": mark,
            "nam": yr,
        }

    # 3. Xây dựng kết quả tư vấn có cấu trúc: Tra trường cụ thể HOẶC Chia 3 nhóm nguyện vọng theo điểm
    cutoff_section: dict[str, Any] = {
        "total_schools_in_db": len(schools),
        "total_matched_records": len(matched),
        "selected_method": _METHOD_LABELS.get(method_code, "Tất cả phương thức (THPT, HSA, TSA, V-ACT, Học bạ, Kết hợp)"),
    }

    if matched_school_codes:
        # Nhóm theo phương thức để đọc rất rõ (THPT / HSA / TSA / Kết hợp...)
        by_m: dict[str, list[dict[str, Any]]] = {}
        for r in matched:
            m_lbl = _METHOD_LABELS.get(r[2], r[2])
            lst = by_m.setdefault(m_lbl, [])
            if len(lst) < 8:
                lst.append(_fmt_entry(r))
        cutoff_section["school_lookup"] = {
            "schools_found": [f"{c} - {schools.get(c, c)}" for c in sorted(matched_school_codes)[:5]],
            "cutoffs_by_method": by_m,
        }
    elif target_val is not None and matched:
        # Phân 3 nhóm chiến lược đặt nguyện vọng theo thang điểm tương ứng
        if method_code == "VACT" or target_val > 200:
            hi_min, hi_max = target_val + 20, target_val + 110
            mid_min, mid_max = target_val - 70, target_val + 20
            safe_min, safe_max = target_val - 180, target_val - 70
        elif method_code in ("HSA", "TSA") or target_val > 30:
            hi_min, hi_max = target_val + 2, target_val + 12
            mid_min, mid_max = target_val - 8, target_val + 2
            safe_min, safe_max = target_val - 20, target_val - 8
        else:
            hi_min, hi_max = target_val + 0.5, target_val + 2.2
            mid_min, mid_max = target_val - 1.5, target_val + 0.5
            safe_min, safe_max = target_val - 4.0, target_val - 1.5

        def _pick_diverse(cands: list[tuple], limit: int = 5) -> list[dict[str, Any]]:
            # Ưu tiên mỗi trường lấy tối đa 1-2 ngành tiêu biểu để gợi ý đa dạng trường
            out, used_sc = [], {}
            for r in cands:
                sc = r[0]
                if used_sc.get(sc, 0) >= 2:
                    continue
                used_sc[sc] = used_sc.get(sc, 0) + 1
                out.append(_fmt_entry(r))
                if len(out) >= limit:
                    break
            return out

        thu_suc = sorted([r for r in matched if hi_min < r[6] <= hi_max], key=lambda r: r[6])
        vua_suc = sorted([r for r in matched if mid_min <= r[6] <= mid_max], key=lambda r: abs(r[6] - target_val))
        an_toan = sorted([r for r in matched if safe_min <= r[6] < safe_min + (safe_max - safe_min)], key=lambda r: -r[6])

        cutoff_section["score_strategy_3_tiers"] = {
            "target_score": target_val,
            "nhom_thu_suc_uoc_mo": _pick_diverse(thu_suc, 4),
            "nhom_vua_suc_muc_tieu": _pick_diverse(vua_suc, 5),
            "nhom_an_toan_chac_do": _pick_diverse(an_toan, 4),
        }
        # Bổ sung thêm đối chiếu HSA & TSA cho cùng ngành để học sinh biết thêm cơ hội thi ĐGNL/ĐGTD
        if method_code == "THPT" and major_terms:
            hsa_ref = [_fmt_entry(r) for r in rows if r[2] == "HSA" and any(t in r[4] for t in major_terms)][:3]
            tsa_ref = [_fmt_entry(r) for r in rows if r[2] == "TSA" and any(t in r[4] for t in major_terms)][:3]
            if hsa_ref or tsa_ref:
                cutoff_section["extra_hsa_tsa_options"] = {"HSA": hsa_ref, "TSA": tsa_ref}
    else:
        # Chưa có điểm và chưa nêu tên trường -> trả phổ điểm mẫu gồm cả THPT, HSA, TSA
        sample_by_m: dict[str, list[dict[str, Any]]] = {}
        for mcode in ("THPT", "HSA", "TSA", "VACT"):
            sub = [r for r in matched if r[2] == mcode]
            if sub:
                # Lấy trải đều từ cao đến trung bình
                sub.sort(key=lambda r: -r[6])
                picks = []
                used_sc = set()
                for r in sub:
                    if r[0] not in used_sc:
                        used_sc.add(r[0])
                        picks.append(_fmt_entry(r))
                        if len(picks) >= 4:
                            break
                sample_by_m[_METHOD_LABELS[mcode]] = picks
        cutoff_section["reference_cutoffs_by_method"] = sample_by_m

    return {
        "status": "ok",
        "recommended_block": guide_key,
        "block_name": info["name"],
        "suggested_majors": info["majors"],
        "reference_universities": info["top_unis"],
        "career_outlook_and_advice": info["advice"],
        "user_input": {
            "to_hop": to_hop or "Chưa nêu",
            "so_thich_nganh": so_thich or "Chưa nêu",
            "muc_tieu_diem": muc_tieu_diem or "Chưa nêu",
            "phuong_thuc": phuong_thuc or "Tự động",
            "truong": truong or "Toàn quốc (295 trường)",
        },
        "admission_cutoffs_data": cutoff_section,
        "application_strategy": (
            "Nguyên tắc đặt nguyện vọng thông minh: 20% nhóm Thử sức (cao hơn mục tiêu 0,5–2 điểm), "
            "50% nhóm Vừa sức (sát mức điểm thực lực), 30% nhóm An toàn (thấp hơn 1,5–3,5 điểm). "
            "Nên thi thêm kỳ thi ĐGNL HSA (ĐHQG HN), ĐGTD TSA (Bách khoa HN) hoặc V-ACT (ĐHQG HCM) "
            "để tăng gấp đôi cơ hội trúng tuyển vào các trường top."
        ),
        "note_gdpt_2018": (
            "Theo quy chế THPT GDPT 2018: thi 2 môn bắt buộc (Toán, Ngữ văn) và 2 môn tự chọn; "
            "nhiều trường mở rộng thêm tổ hợp có Tin học, Công nghệ và xét quy đổi điểm HSA/TSA."
        ),
        "instruction": (
            "Hãy tư vấn hướng nghiệp đàng hoàng, bài bản và chi tiết dựa trên số liệu điểm chuẩn thật ở trên: "
            "(1) Đánh giá ngành học, triển vọng nghề nghiệp và khối thi phù hợp; "
            "(2) Đọc rõ các trường & mức điểm chuẩn thật (nêu rõ cả phương thức THPT, HSA, TSA nếu có, phân 3 nhóm Thử sức / Vừa sức / An toàn khi có điểm mục tiêu); "
            "(3) Đưa lời khuyên ôn tập & đặt nguyện vọng thực tế, rồi hỏi xem học sinh muốn tra sâu thêm trường hoặc phương thức nào."
        ),
    }


# ============================================================================
# 8. TRÒ CHƠI "AI LÀ TRIỆU PHÚ" PHIÊN BẢN ÔN THI THPT
# ============================================================================
_MILLIONAIRE_QUESTIONS: list[dict[str, Any]] = [
    {"id": 1, "subject": "hoa", "level": 1, "q": "Chất nào sau đây có công thức Hát hai Ét Ô bốn?", "options": ["A. Axit clohiđric", "B. Axit sunfuric", "C. Axit nitric", "D. Axit axetic"], "ans": "B", "explain": "Hát hai Ét Ô bốn là công thức của axit sunfuric."},
    {"id": 2, "subject": "hoa", "level": 1, "q": "Phản ứng giữa axit axetic và ancol etylic có xúc tác axit sunfuric đặc đun nóng gọi là phản ứng gì?", "options": ["A. Xà phòng hóa", "B. Trùng hợp", "C. Este hóa", "D. Tráng bạc"], "ans": "C", "explain": "Axit cacboxylic cộng ancol tạo thành este và nước gọi là phản ứng este hóa."},
    {"id": 3, "subject": "hoa", "level": 2, "q": "Kim loại nào sau đây dẫn điện tốt nhất trong điều kiện thường?", "options": ["A. Đồng", "B. Vàng", "C. Nhôm", "D. Bạc"], "ans": "D", "explain": "Thứ tự dẫn điện giảm dần: Bạc, Đồng, Vàng, Nhôm, Sắt."},
    {"id": 4, "subject": "hoa", "level": 2, "q": "Dung dịch chất nào sau đây làm quỳ tím chuyển sang màu xanh?", "options": ["A. Anilin", "B. Glyxin", "C. Metylamin", "D. Axit glutamic"], "ans": "C", "explain": "Metylamin có tính bazơ mạnh hơn amoniac nên làm xanh quỳ tím."},
    {"id": 5, "subject": "toan", "level": 1, "q": "Đạo hàm của hàm số y bằng x lập phương là biểu thức nào?", "options": ["A. Ba x bình phương", "B. Ba x", "C. x bình phương", "D. Hai x"], "ans": "A", "explain": "Áp dụng công thức đạo hàm x mũ n bằng n nhân x mũ n trừ 1."},
    {"id": 6, "subject": "toan", "level": 2, "q": "Trong không gian O x y z, một mặt phẳng có phương trình 2x trừ 3y cộng z trừ 5 bằng 0 có véc-tơ pháp tuyến là gì?", "options": ["A. (2, 3, 1)", "B. (2, -3, 1)", "C. (2, -3, -5)", "D. (-3, 1, -5)"], "ans": "B", "explain": "Tọa độ véc-tơ pháp tuyến chính là hệ số đứng trước x, y, z: (2, -3, 1)."},
    {"id": 7, "subject": "toan", "level": 2, "q": "Giá trị của tích phân từ 0 đến 1 của hàm số 2x đê x bằng bao nhiêu?", "options": ["A. 0", "B. 1", "C. 2", "D. 4"], "ans": "B", "explain": "Nguyên hàm của 2x là x bình phương; thay cận từ 0 đến 1 ta được 1 trừ 0 bằng 1."},
    {"id": 8, "subject": "ly", "level": 1, "q": "Đơn vị đo tần số trong hệ đo lường chuẩn SI là gì?", "options": ["A. Giây", "B. Mét", "C. Héc", "D. Ôm"], "ans": "C", "explain": "Tần số f đo bằng đơn vị Héc (Hz), bằng số dao động thực hiện trong một giây."},
    {"id": 9, "subject": "ly", "level": 2, "q": "Trong quá trình đẳng nhiệt của một lượng khí lý tưởng xác định, áp suất thay đổi như thế nào theo thể tích?", "options": ["A. Tỉ lệ thuận với thể tích", "B. Tỉ lệ nghịch với thể tích", "C. Không đổi", "D. Tỉ lệ với bình phương thể tích"], "ans": "B", "explain": "Theo định luật Bôi-lơ, khi nhiệt độ không đổi thì tích p nhân V là hằng số, nên áp suất tỉ lệ nghịch với thể tích."},
    {"id": 10, "subject": "ly", "level": 2, "q": "Hạt nhân nguyên tử được cấu tạo từ hai loại hạt nào?", "options": ["A. Prô-tôn và Ê-léc-trôn", "B. Nơ-trôn và Ê-léc-trôn", "C. Prô-tôn và Nơ-trôn", "D. Phô-tôn và Nơ-trôn"], "ans": "C", "explain": "Hạt nhân gồm các nu-clê-ôn là prô-tôn mang điện dương và nơ-trôn không mang điện."},
    {"id": 11, "subject": "su_dia", "level": 1, "q": "Chiến thắng Điện Biên Phủ lừng lẫy năm châu, chấn động địa cầu diễn ra vào ngày tháng năm nào?", "options": ["A. 19 tháng 5 năm 1954", "B. 7 tháng 5 năm 1954", "C. 30 tháng 4 năm 1975", "D. 2 tháng 9 năm 1945"], "ans": "B", "explain": "Ngày 7 tháng 5 năm 1954, quân ta bắt sống tướng Đờ Cát, kết thúc thắng lợi chiến dịch Điện Biên Phủ."},
    {"id": 12, "subject": "su_dia", "level": 1, "q": "Đỉnh núi nào cao nhất Việt Nam và được mệnh danh là Nóc nhà Đông Dương?", "options": ["A. Ngọc Linh", "B. Tây Côn Lĩnh", "C. Phan-xi-păng", "D. Bạch Mã"], "ans": "C", "explain": "Đỉnh Phan-xi-păng thuộc dãy Hoàng Liên Sơn cao 3143 mét."},
    {"id": 13, "subject": "van_anh", "level": 1, "q": "Tác giả của bài thơ Tây Tiến nổi tiếng trong chương trình Ngữ văn THPT là ai?", "options": ["A. Tố Hữu", "B. Quang Dũng", "C. Nguyễn Khoa Điềm", "D. Xuân Quỳnh"], "ans": "B", "explain": "Nhà thơ Quang Dũng sáng tác Tây Tiến năm 1948 tại Phù Lưu Chanh."},
    {"id": 14, "subject": "van_anh", "level": 2, "q": "Trong tiếng Anh, từ 'sustainable' có nghĩa tiếng Việt sát nhất là gì?", "options": ["A. Tạm thời", "B. Bền vững", "C. Nhanh chóng", "D. Phức tạp"], "ans": "B", "explain": "'Sustainable' là tính từ nghĩa là bền vững (ví dụ: sustainable development - phát triển bền vững)."},
]

_QUIZ_LOCK = threading.Lock()
_QUIZ_STATE: dict[str, Any] = {"score": 0, "streak": 0, "asked_ids": [], "current_q": None}


def play_millionaire_quiz(action: str = "bat_dau", mon_hoc: str = "tong_hop", dap_an: str = "") -> dict[str, Any]:
    act = _remove_accents(action or "bat_dau").lower().strip()
    subj = _remove_accents(mon_hoc or "tong_hop").lower().strip()

    with _QUIZ_LOCK:
        if act in ("tra_loi", "answer", "cham"):
            cur = _QUIZ_STATE.get("current_q")
            if not cur:
                return {"status": "need_start", "message": "Chưa có câu hỏi nào đang mở. Hãy gọi bat_dau để lấy câu hỏi mới!"}
            pick = (dap_an or "").strip().upper()[:1]
            correct = cur["ans"]
            is_right = (pick == correct)
            if is_right:
                _QUIZ_STATE["score"] += 10
                _QUIZ_STATE["streak"] += 1
            else:
                _QUIZ_STATE["streak"] = 0
            return {
                "status": "checked",
                "is_correct": is_right,
                "user_answer": pick,
                "correct_answer": correct,
                "explanation": cur["explain"],
                "total_score": _QUIZ_STATE["score"],
                "streak": _QUIZ_STATE["streak"],
                "message": (
                    f"Chính xác! Đáp án là {correct}. {cur['explain']} Tổng điểm hiện tại: {_QUIZ_STATE['score']} điểm."
                    if is_right
                    else f"Tiếc quá, đáp án đúng là {correct}. {cur['explain']} Tổng điểm: {_QUIZ_STATE['score']} điểm."
                ),
            }

        if act in ("bat_dau", "start", "moi"):
            _QUIZ_STATE["score"] = 0
            _QUIZ_STATE["streak"] = 0
            _QUIZ_STATE["asked_ids"] = []

        pool = [
            q for q in _MILLIONAIRE_QUESTIONS
            if (subj in ("", "tong_hop", "all") or q["subject"] == subj)
            and q["id"] not in _QUIZ_STATE["asked_ids"]
        ]
        if not pool:
            _QUIZ_STATE["asked_ids"] = []
            pool = [q for q in _MILLIONAIRE_QUESTIONS if subj in ("", "tong_hop", "all") or q["subject"] == subj]
        if not pool:
            pool = _MILLIONAIRE_QUESTIONS

        chosen = random.choice(pool)
        _QUIZ_STATE["asked_ids"].append(chosen["id"])
        _QUIZ_STATE["current_q"] = chosen
        return {
            "status": "question",
            "question_number": len(_QUIZ_STATE["asked_ids"]),
            "total_score": _QUIZ_STATE["score"],
            "question": chosen["q"],
            "options": chosen["options"],
            "instruction": "Đọc rõ câu hỏi và 4 đáp án A, B, C, D cho học sinh chọn; KHÔNG tiết lộ đáp án trước!",
        }


# ============================================================================
# 9. LỊCH VẠN NIÊN (QUY ĐỔI ÂM LỊCH VIỆT NAM UTC+7 — THUẬT TOÁN HỒ NGỌC ĐỨC)
# ============================================================================
_CAN = ["Giáp", "Ất", "Bính", "Đinh", "Mậu", "Kỷ", "Canh", "Tân", "Nhâm", "Quý"]
_CHI = ["Tý", "Sửu", "Dần", "Mão", "Thìn", "Tỵ", "Ngọ", "Mùi", "Thân", "Dậu", "Tuất", "Hợi"]
_WEEKDAYS_VI = ["Thứ Hai", "Thứ Ba", "Thứ Tư", "Thứ Năm", "Thứ Sáu", "Thứ Bảy", "Chủ Nhật"]


def _jd_from_date(dd: int, mm: int, yy: int) -> int:
    a = (14 - mm) // 12
    y = yy + 4800 - a
    m = mm + 12 * a - 3
    jd = dd + (153 * m + 2) // 5 + 365 * y + y // 4 - y // 100 + y // 400 - 32045
    return jd


def _new_moon(k: int) -> float:
    T = k / 1236.85
    T2, T3 = T * T, T * T * T
    dr = math.pi / 180.0
    Jd1 = 2415020.75933 + 29.53058868 * k + 0.0001178 * T2 - 0.000000155 * T3
    Jd1 += 0.00033 * math.sin((166.56 + 132.87 * T - 0.009173 * T2) * dr)
    M = 359.2242 + 29.10535608 * k - 0.0000333 * T2 - 0.00000347 * T3
    Mpr = 306.0253 + 385.81691806 * k + 0.0107306 * T2 + 0.00001236 * T3
    F = 21.2964 + 390.67050646 * k - 0.0016528 * T2 - 0.00000239 * T3
    C1 = (0.1734 - 0.000393 * T) * math.sin(M * dr) + 0.0021 * math.sin(2 * dr * M)
    C1 -= 0.4068 * math.sin(Mpr * dr) + 0.0161 * math.sin(dr * 2 * Mpr)
    C1 -= 0.0004 * math.sin(dr * 3 * Mpr)
    C1 += 0.0104 * math.sin(dr * 2 * F) - 0.0051 * math.sin(dr * (M + Mpr))
    C1 -= 0.0074 * math.sin(dr * (M - Mpr)) + 0.0004 * math.sin(dr * (2 * F + M))
    C1 -= 0.0004 * math.sin(dr * (2 * F - M)) - 0.0006 * math.sin(dr * (2 * F + Mpr))
    C1 += 0.0010 * math.sin(dr * (2 * F - Mpr)) + 0.0005 * math.sin(dr * (2 * Mpr + M))
    deltat = -0.000278 + 0.000265 * T + 0.000262 * T2
    return Jd1 + C1 - deltat


def _sun_longitude(jdn: float) -> float:
    T = (jdn - 2451545.0) / 36525.0
    T2 = T * T
    dr = math.pi / 180.0
    M = 357.52910 + 35999.05030 * T - 0.0001559 * T2 - 0.00000048 * T * T2
    L0 = 280.46645 + 36000.76983 * T + 0.0003032 * T2
    DL = (1.914600 - 0.004817 * T - 0.000014 * T2) * math.sin(dr * M)
    DL += (0.019993 - 0.000101 * T) * math.sin(dr * 2 * M) + 0.000290 * math.sin(dr * 3 * M)
    L = (L0 + DL) * dr
    L -= math.pi * 2 * math.floor(L / (math.pi * 2))
    return L


def _get_lunar_month11(yy: int, tz: float = 7.0) -> int:
    off = _jd_from_date(31, 12, yy) - 2415021
    k = int(off / 29.530588853)
    nm = int(math.floor(_new_moon(k) + 0.5 + tz / 24.0))
    sun_long = int(math.floor(_sun_longitude(nm - 0.5 - tz / 24.0) / math.pi * 6))
    if sun_long >= 9:
        nm = int(math.floor(_new_moon(k - 1) + 0.5 + tz / 24.0))
    return nm


def _solar_to_lunar_vn(dd: int, mm: int, yy: int, tz: float = 7.0) -> tuple[int, int, int, bool]:
    day_num = _jd_from_date(dd, mm, yy)
    k = int((day_num - 2415021.076998695) / 29.530588853)
    month_start = int(math.floor(_new_moon(k + 1) + 0.5 + tz / 24.0))
    if month_start > day_num:
        month_start = int(math.floor(_new_moon(k) + 0.5 + tz / 24.0))
    a11 = _get_lunar_month11(yy, tz)
    b11 = a11
    if a11 >= month_start:
        lunar_year = yy
        a11 = _get_lunar_month11(yy - 1, tz)
    else:
        lunar_year = yy + 1
        b11 = _get_lunar_month11(yy + 1, tz)
    lunar_day = day_num - month_start + 1
    diff = int((month_start - a11) / 29)
    lunar_leap = False
    lunar_month = diff + 11
    if b11 - a11 > 365:
        # Năm nhuận âm lịch
        k0 = int((a11 - 2415021.076998695) / 29.530588853 + 0.5)
        last_s, i = 0, 1
        arc = int(math.floor(_sun_longitude(int(math.floor(_new_moon(k0 + i) + 0.5 + tz / 24.0)) - 0.5 - tz / 24.0) / math.pi * 6))
        while arc != last_s and i < 14:
            last_s = arc
            i += 1
            arc = int(math.floor(_sun_longitude(int(math.floor(_new_moon(k0 + i) + 0.5 + tz / 24.0)) - 0.5 - tz / 24.0) / math.pi * 6))
        leap_off = i - 1
        if diff >= leap_off:
            lunar_month = diff + 10
            if diff == leap_off:
                lunar_leap = True
    if lunar_month > 12:
        lunar_month -= 12
    if lunar_month >= 11 and diff < 4:
        lunar_year -= 1
    return lunar_day, lunar_month, lunar_year, lunar_leap


def get_vietnam_calendar(ngay_duong: str = "") -> dict[str, Any]:
    now_vn = dt.datetime.now(_VN_TZ)
    target = now_vn.date()
    if ngay_duong and ngay_duong.strip():
        try:
            target = dt.date.fromisoformat(ngay_duong.strip())
        except ValueError:
            pass

    ld, lm, ly, leap = _solar_to_lunar_vn(target.day, target.month, target.year)
    can_chi_year = f"{_CAN[(ly + 6) % 10]} {_CHI[(ly + 8) % 12]}"
    weekday_vi = _WEEKDAYS_VI[target.weekday()]

    holidays_solar = {
        (1, 1): "Tết Dương lịch",
        (3, 2): "Ngày thành lập Đảng Cộng sản Việt Nam",
        (26, 3): "Ngày thành lập Đoàn TNCS Hồ Chí Minh",
        (30, 4): "Ngày Giải phóng miền Nam, thống nhất đất nước",
        (1, 5): "Ngày Quốc tế Lao động",
        (19, 5): "Ngày sinh Chủ tịch Hồ Chí Minh",
        (2, 9): "Ngày Quốc khánh nước CHXHCN Việt Nam",
        (20, 11): "Ngày Nhà giáo Việt Nam",
        (22, 12): "Ngày thành lập Quân đội Nhân dân Việt Nam",
    }
    holidays_lunar = {
        (1, 1): "Mùng 1 Tết Nguyên Đán",
        (15, 1): "Rằm tháng Giêng (Tết Nguyên Tiêu)",
        (10, 3): "Giỗ Tổ Hùng Vương",
        (5, 5): "Tết Đoan Ngọ",
        (15, 7): "Lễ Vu Lan",
        (15, 8): "Tết Trung Thu",
        (23, 12): "Ông Công Ông Táo",
    }
    note = holidays_solar.get((target.day, target.month)) or holidays_lunar.get((ld, lm)) or "Ngày bình thường"
    leap_txt = " nhuận" if leap else ""

    return {
        "status": "ok",
        "solar_date": f"{weekday_vi}, {target.strftime('%d/%m/%Y')}",
        "lunar_date": f"Ngày {ld} tháng {lm}{leap_txt} năm {can_chi_year} ({ly})",
        "holiday_note": note,
        "summary": f"Hôm nay là {weekday_vi}, ngày {target.day} tháng {target.month} năm {target.year} Dương lịch; tức ngày {ld} tháng {lm}{leap_txt} Âm lịch (năm {can_chi_year}).",
    }


# ============================================================================
# 10. TÓM TẮT NGỮ VĂN THPT & TỪ ĐIỂN TIẾNG ANH HỌC THUẬT
# ============================================================================
_LITERATURE_DB: dict[str, dict[str, str]] = {
    "tay tien": {
        "title": "Tây Tiến — Quang Dũng (1948)",
        "content": "Khắc họa vẻ đẹp thiên nhiên miền Tây hùng vĩ, dữ dội mà thơ mộng cùng hình tượng người lính Tây Tiến hào hoa, lãng mạn, bi tráng sẵn sàng hy sinh vì Tổ quốc.",
        "art": "Bút pháp lãng mạn kết hợp cảm hứng bi tráng, ngôn ngữ giàu chất nhạc và chất họa, sử dụng nhiều từ Hán Việt trang trọng.",
    },
    "viet bac": {
        "title": "Việt Bắc — Tố Hữu (1954)",
        "content": "Khúc tình ca và hùng ca về nghĩa tình cách mạng thủy chung sâu nặng giữa người cán bộ về xuôi và đồng bào chiến khu Việt Bắc sau chiến thắng Điện Biên Phủ.",
        "art": "Thể thơ lục bát truyền thống, lối đối đáp mình - ta ngọt ngào, đậm đà tính dân tộc và bức tranh tứ bình tuyệt đẹp.",
    },
    "dat nuoc": {
        "title": "Đất Nước — Nguyễn Khoa Điềm (Trích trường ca Mặt đường khát vọng)",
        "content": "Cảm nhận mới mẻ, sâu sắc về Đất Nước trên các phương diện văn hóa, lịch sử, địa lý và khẳng định tư tưởng cốt lõi: Đất Nước của Nhân dân.",
        "art": "Thể thơ tự do giàu chất suy tư chính luận kết hợp trữ tình, vận dụng sáng tạo chất liệu văn hóa dân gian (ca dao, cổ tích, phong tục).",
    },
    "song": {
        "title": "Sóng — Xuân Quỳnh (1967)",
        "content": "Diễn tả vẻ đẹp tâm hồn người phụ nữ trong tình yêu: vừa hồn nhiên, sôi nổi, khao khát mãnh liệt vừa thủy chung, sâu lắng, muốn vượt qua giới hạn thời gian.",
        "art": "Hình tượng sóng và em song hành đan xen, thể thơ năm chữ nhịp nhàng như nhịp sóng vỗ.",
    },
    "vo nhat": {
        "title": "Vợ nhặt — Kim Lân",
        "content": "Phản ánh hiện thực bi thảm của nạn đói năm 1945 nhưng ngời sáng giá trị nhân đạo: ngay trên bờ vực cái chết, con người vẫn khao khát hạnh phúc, thương yêu và hướng về ánh sáng cách mạng.",
        "art": "Tình huống truyện độc đáo éo le, miêu tả tâm lý nhân vật tinh tế (Tràng, người vợ nhặt, bà cụ Tứ), ngôn ngữ mộc mạc đời thường.",
    },
    "vo chong a phu": {
        "title": "Vợ chồng A Phủ — Tô Hoài",
        "content": "Tố cáo tội ác của chế độ thực dân phong kiến miền núi Tây Bắc và ca ngợi sức sống tiềm tàng, tinh thần phản kháng vươn lên tự giải phóng của Mị và A Phủ.",
        "art": "Nghệ thuật miêu tả tâm lý nhân vật bậc thầy (đêm tình mùa xuân và đêm đông cởi trói cho A Phủ), đậm màu sắc phong tục Tây Bắc.",
    },
    "chiec thuyen ngoai xa": {
        "title": "Chiếc thuyền ngoài xa — Nguyễn Minh Châu",
        "content": "Đặt ra bài học sâu sắc về cách nhìn đa diện đối với cuộc sống và con người: nghệ thuật chân chính phải gắn liền với hiện thực đời sống, không chỉ nhìn vẻ đẹp bề ngoài.",
        "art": "Tình huống truyện mang ý nghĩa khám phá nhận thức (bức ảnh tuyệt đẹp đối lập với cảnh bạo lực gia đình trên bờ biển).",
    },
    "nguoi lai do song da": {
        "title": "Người lái đò Sông Đà — Nguyễn Tuân",
        "content": "Ca ngợi vẻ đẹp vừa hung bạo vừa trữ tình của con sông Đà và tôn vinh vẻ đẹp tài hoa, trí dũng của người lao động bình dị trong công cuộc xây dựng Tây Bắc.",
        "art": "Phong cách tùy bút uyên bác, tài hoa, so sánh liên tưởng táo bạo, vận dụng kiến thức nhiều ngành (điện ảnh, quân sự, hội họa).",
    },
    "truyen kieu": {
        "title": "Truyện Kiều — Nguyễn Du",
        "content": "Bản cáo trạng đanh thép chế độ phong kiến bất công chà đạp quyền sống con người và tiếng khóc thương, ngợi ca vẻ đẹp tài sắc, phẩm giá của Thúy Kiều.",
        "art": "Đỉnh cao nghệ thuật thơ lục bát tiếng Việt, bút pháp ước lệ tượng trưng kết hợp tả cảnh ngụ tình xuất sắc.",
    },
}


def lookup_literature_or_english(loai: str = "ngu_van", tu_khoa: str = "") -> dict[str, Any]:
    mode = _remove_accents(loai or "ngu_van").lower().strip()
    kw = (tu_khoa or "").strip()

    if mode in ("tieng_anh", "english", "tu_dien", "dict"):
        word = re.sub(r"[^a-zA-Z\- ]", "", kw).strip().lower()
        if not word:
            return {"status": "error", "message": "Hãy đọc từ tiếng Anh bạn muốn tra cứu!"}
        try:
            url = f"https://api.dictionaryapi.dev/api/v2/entries/en/{word.replace(' ', '%20')}"
            with httpx.Client(timeout=6.0, headers={"User-Agent": USER_AGENT}) as client:
                r = client.get(url)
                if r.status_code == 200:
                    data = r.json()[0]
                    phonetic = data.get("phonetic") or ""
                    if not phonetic:
                        for ph in data.get("phonetics", []):
                            if ph.get("text"):
                                phonetic = ph["text"]
                                break
                    meanings = []
                    for m in data.get("meanings", [])[:2]:
                        pos = m.get("partOfSpeech", "")
                        defs = m.get("definitions", [])[:2]
                        for d in defs:
                            meanings.append({
                                "part_of_speech": pos,
                                "definition_en": d.get("definition", ""),
                                "example": d.get("example", ""),
                            })
                    return {
                        "status": "ok",
                        "type": "english_dictionary",
                        "word": word,
                        "phonetic": phonetic,
                        "meanings": meanings,
                        "instruction": "Đọc rõ từ tiếng Anh, giải thích ngắn gọn nghĩa tiếng Việt, từ loại và 1 ví dụ câu gần gũi với đề thi THPT.",
                    }
        except Exception:
            pass
        return {
            "status": "fallback",
            "type": "english_dictionary",
            "word": word,
            "instruction": f"Dùng kiến thức chuẩn của bạn để giải thích ngắn gọn nghĩa tiếng Việt, cách phát âm và 1 ví dụ THPT cho từ '{word}'.",
        }

    # Chế độ tóm tắt Ngữ văn THPT
    kw_norm = _remove_accents(kw).lower()
    for k, item in _LITERATURE_DB.items():
        if k in kw_norm or kw_norm in k:
            return {
                "status": "ok",
                "type": "ngu_van_thpt",
                "title": item["title"],
                "content_summary": item["content"],
                "artistic_value": item["art"],
            }

    return {
        "status": "list",
        "type": "ngu_van_thpt",
        "available_works": [v["title"] for v in _LITERATURE_DB.values()],
        "instruction": f"Chưa có bản tóm tắt sẵn cho '{kw}' trong kho gọn; hãy dùng kiến thức Ngữ văn THPT chuẩn để tóm tắt ngắn gọn nội dung và nghệ thuật tác phẩm này.",
    }
