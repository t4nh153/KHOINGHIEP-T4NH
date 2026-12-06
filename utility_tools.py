"""
Các công cụ MCP tiện ích đời sống hằng ngày (Miễn phí 100%, không cần API Key, cực nhẹ RAM):
1. Thời tiết chi tiết các tỉnh thành Việt Nam & Thế giới (Open-Meteo API).
2. Đọc báo / Tin tức mới nhất theo chủ đề (RSS VnExpress & Tuổi Trẻ, đặc biệt có chuyên mục Giáo dục THPT).
3. Tra cứu Kết quả Xổ số kiến thiết 3 miền Bắc - Trung - Nam (RSS XSKT).
"""

from __future__ import annotations

import html
import re
import unicodedata
import xml.etree.ElementTree as ET
from typing import Any

import httpx

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"

# Bảng mã thời tiết quốc tế WMO sang tiếng Việt tự nhiên
WMO_WEATHER_VI: dict[int, str] = {
    0: "Trời quang mây, nắng đẹp",
    1: "Trời ít mây",
    2: "Có mây rải rác",
    3: "Trời nhiều mây, âm u",
    45: "Có sương mù",
    48: "Sương mù dày",
    51: "Mưa phùn nhẹ",
    53: "Mưa phùn vừa",
    55: "Mưa phùn dày hạt",
    61: "Mưa nhỏ",
    63: "Mưa vừa",
    65: "Mưa to",
    80: "Mưa rào nhẹ",
    81: "Mưa rào vừa",
    82: "Mưa rào lớn",
    95: "Có mưa dông",
    96: "Mưa dông kèm gió giật",
    99: "Mưa dông mạnh",
}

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


# ============================================================================
# 1. THỜI TIẾT CHI TIẾT (OPEN-METEO)
# ============================================================================
def get_weather_forecast(location: str) -> dict[str, Any]:
    loc_clean = (location or "Hà Nội").strip()
    with httpx.Client(timeout=12.0, headers={"User-Agent": USER_AGENT}) as client:
        geo_resp = client.get(
            "https://geocoding-api.open-meteo.com/v1/search",
            params={"name": loc_clean, "count": 5, "language": "vi", "format": "json"},
        )
        geo_resp.raise_for_status()
        results = geo_resp.json().get("results") or []

        # Nếu gõ có dấu chưa khớp (VD: "TP.HCM", "Sài Gòn"), thử chuẩn hóa tên phổ biến
        if not results:
            alias_map = {
                "tphcm": "Ho Chi Minh City",
                "tp hcm": "Ho Chi Minh City",
                "sai gon": "Ho Chi Minh City",
                "hcm": "Ho Chi Minh City",
                "hn": "Hanoi",
            }
            norm_key = _remove_accents(loc_clean).lower().replace(".", " ").strip()
            fallback_q = alias_map.get(norm_key, _remove_accents(loc_clean))
            geo_resp = client.get(
                "https://geocoding-api.open-meteo.com/v1/search",
                params={"name": fallback_q, "count": 5, "language": "vi", "format": "json"},
            )
            results = geo_resp.json().get("results") or []

        if not results:
            return {"status": "error", "message": f"Không tìm thấy địa điểm '{loc_clean}'."}

        # Ưu tiên địa điểm nằm tại Việt Nam
        chosen = next((r for r in results if r.get("country_code") == "VN"), results[0])
        lat = chosen["latitude"]
        lon = chosen["longitude"]
        place_name = chosen.get("name", loc_clean)
        admin1 = chosen.get("admin1", "")

        wx_resp = client.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": lat,
                "longitude": lon,
                "current": "temperature_2m,relative_humidity_2m,apparent_temperature,weather_code,wind_speed_10m",
                "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
                "timezone": "Asia/Bangkok",
                "forecast_days": 2,
            },
        )
        wx_resp.raise_for_status()
        wx = wx_resp.json()

    cur = wx.get("current") or {}
    daily = wx.get("daily") or {}
    w_code = int(cur.get("weather_code") or 0)

    today_summary = {}
    tomorrow_summary = {}
    dates = daily.get("time") or []
    t_max = daily.get("temperature_2m_max") or []
    t_min = daily.get("temperature_2m_min") or []
    rain_prob = daily.get("precipitation_probability_max") or []
    d_codes = daily.get("weather_code") or []

    if len(dates) >= 1:
        today_summary = {
            "date": dates[0],
            "min_c": t_min[0],
            "max_c": t_max[0],
            "rain_chance_percent": rain_prob[0] if rain_prob else 0,
            "condition": WMO_WEATHER_VI.get(int(d_codes[0]), "Bình thường"),
        }
    if len(dates) >= 2:
        tomorrow_summary = {
            "date": dates[1],
            "min_c": t_min[1],
            "max_c": t_max[1],
            "rain_chance_percent": rain_prob[1] if len(rain_prob) > 1 else 0,
            "condition": WMO_WEATHER_VI.get(int(d_codes[1]), "Bình thường"),
        }

    return {
        "status": "ok",
        "location": f"{place_name} ({admin1})" if admin1 and admin1 != place_name else place_name,
        "current": {
            "temperature_c": cur.get("temperature_2m"),
            "feels_like_c": cur.get("apparent_temperature"),
            "humidity_percent": cur.get("relative_humidity_2m"),
            "wind_kmh": cur.get("wind_speed_10m"),
            "condition": WMO_WEATHER_VI.get(w_code, "Thời tiết ổn định"),
        },
        "today": today_summary,
        "tomorrow": tomorrow_summary,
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

    with httpx.Client(timeout=12.0, headers={"User-Agent": USER_AGENT}, follow_redirects=True) as client:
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
                    "summary": desc[:280],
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
    with httpx.Client(timeout=12.0, headers={"User-Agent": USER_AGENT}, follow_redirects=True) as client:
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
                    "results_detail": desc[:900],
                }
            )

    if not latest_items:
        return {"status": "empty", "message": f"Chưa lấy được kết quả {label} lúc này."}

    return {
        "status": "ok",
        "region": label,
        "latest_draws": latest_items,
    }
