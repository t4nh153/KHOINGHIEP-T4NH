"""
Các công cụ MCP tiện ích đời sống:
1. Thời tiết chính xác dùng trực tiếp OpenWeatherMap API của bạn (phản hồi ~0.2 giây, hỗ trợ hiện tại & ngày mai).
2. Đọc báo / Tin tức mới nhất theo chủ đề (RSS VnExpress).
3. Tra cứu Kết quả Xổ số kiến thiết 3 miền Bắc - Trung - Nam (RSS XSKT).
"""

from __future__ import annotations

import html
import os
import re
import unicodedata
import xml.etree.ElementTree as ET
from typing import Any

import httpx

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
DEFAULT_OWM_KEY = "ddc9e1b7171964a244720a31e006bb9e"

NEWS_FEEDS: dict[str, tuple[str, str]] = {
    "tin_moi": ("Tin mới nhất", "https://vnexpress.net/rss/tin-moi-nhat.rss"),
    "thoi_su": ("Thời sự", "https://vnexpress.net/rss/thoi-su.rss"),
    "giao_duc": ("Giáo dục & Tuyển sinh", "https://vnexpress.net/rss/giao-duc.rss"),
    "khoa_hoc": ("Khoa học", "https://vnexpress.net/rss/khoa-hoc.rss"),
    "cong_nghe": ("Công nghệ - Số hóa", "https://vnexpress.net/rss/so-hoa.rss"),
    "the_gioi": ("Thế giới", "https://vnexpress.net/rss/the-gioi.rss"),
    "kinh_doanh": ("Kinh doanh", "https://vnexpress.net/rss/kinh-doanh.rss"),
    "the_thao": ("Thể thao", "https://vnexpress.net/rss/the-thao.rss"),
}

LOTTERY_FEEDS: dict[str, tuple[str, str]] = {
    "mien_bac": ("Xổ số Miền Bắc (XSMB)", "https://xskt.com.vn/rss-feed/mien-bac-xsmb.rss"),
    "mien_trung": ("Xổ số Miền Trung (XSMT)", "https://xskt.com.vn/rss-feed/mien-trung-xsmt.rss"),
    "mien_nam": ("Xổ số Miền Nam (XSMN)", "https://xskt.com.vn/rss-feed/mien-nam-xsmn.rss"),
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
    """Chuẩn hóa tên tỉnh/thành phố Việt Nam sang truy vấn chuẩn cho OpenWeatherMap."""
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
# 1. THỜI TIẾT DÙNG OPENWEATHERMAP API CỦA NGƯỜI DÙNG (PHẢN HỒI ~0.2 GIÂY)
# ============================================================================
def get_weather_forecast(location: str) -> dict[str, Any]:
    loc_input = (location or "Thái Nguyên").strip()
    api_key = os.getenv("OPENWEATHER_API_KEY", DEFAULT_OWM_KEY).strip() or DEFAULT_OWM_KEY
    owm_query = _normalize_vn_city_for_owm(loc_input)

    with httpx.Client(timeout=8.0, headers={"User-Agent": USER_AGENT}) as client:
        # 1. Thời tiết hiện tại
        cur_resp = client.get(
            "https://api.openweathermap.org/data/2.5/weather",
            params={"q": owm_query, "appid": api_key, "units": "metric", "lang": "vi"},
        )
        if cur_resp.status_code != 200:
            # Thử lại với chuỗi gốc người dùng truyền vào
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

        # 2. Dự báo 48 giờ tới (hôm nay & ngày mai, 3 giờ/mốc -> 16 mốc)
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
# 2. ĐỌC BÁO TIN TỨC VIỆT NAM (VNEXPRESS RSS)
# ============================================================================
def get_vietnam_news(category: str = "tin_moi", limit: int = 5) -> dict[str, Any]:
    cat_key = (category or "tin_moi").strip().lower()
    if cat_key not in NEWS_FEEDS:
        cat_key = "tin_moi"
    cat_label, feed_url = NEWS_FEEDS[cat_key]
    limit = max(1, min(int(limit or 5), 8))

    with httpx.Client(timeout=8.0, headers={"User-Agent": USER_AGENT}, follow_redirects=True) as client:
        resp = client.get(feed_url)
        resp.raise_for_status()
        xml_text = resp.text

    root = ET.fromstring(xml_text)
    articles: list[dict[str, str]] = []
    for item in root.findall("./channel/item")[:limit]:
        title = _strip_html(item.findtext("title") or "")
        desc = _strip_html(item.findtext("description") or "")
        pub_date = (item.findtext("pubDate") or "").strip()
        if title:
            articles.append(
                {
                    "title": title,
                    "summary": desc[:260],
                    "published": pub_date,
                }
            )

    return {
        "status": "ok",
        "source": "VnExpress",
        "category": cat_label,
        "count": len(articles),
        "articles": articles,
    }


# ============================================================================
# 3. TRA CỨU KẾT QUẢ XỔ SỐ 3 MIỀN (XSKT RSS)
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
