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
import os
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
