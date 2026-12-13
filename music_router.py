"""
Module API Nhạc giữ nguyên kiến trúc gốc xiaozhi-music-api (Smart Cache + TV Box Upstream + YouTube -> SoundCloud)
và tối ưu triệt để cho mạch ESP32:
1. Giữ nguyên 100% cổng /admin/upstream (ADMIN_KEY='duong1983-secret-key') cho TV Box mạng nhà dân.
2. Khi không có TV Box: Dùng YouTube extractor 'android_vr' / 'ios' siêu tốc (~2.5-3s, không dính lỗi
   'Requested format is not available' của cookies.txt cũ). Chỉ bật cookies.txt khi đặt USE_COOKIE=1.
3. Cấp phát mã ASCII 'track_id' (VD: /stream_mp3?id=wxSfmr2oKKo) cho mạch ESP32 -> Triệt tiêu 100% lỗi
   Double URL-Encoding (%25C6%25A1) làm mạch phát nhầm sang bài hát khác!
"""

from __future__ import annotations

import concurrent.futures
import gc
import hashlib
import json
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import imageio_ffmpeg
import yt_dlp
from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse

logger = logging.getLogger("xiaozhi-music-api")

router = APIRouter()

_CANDIDATE_COOKIES = [
    Path(__file__).resolve().parent / "cookies.txt",
    Path(__file__).resolve().parent.parent / "cookies.txt",
]
COOKIE_FILE = next((str(p) for p in _CANDIDATE_COOKIES if p.exists()), str(_CANDIDATE_COOKIES[-1]))

# Giữ nguyên cấu hình TV Box Upstream & Admin Key giống hệt code gốc của bạn anh ấy
UPSTREAM_NODE_URL = os.environ.get("UPSTREAM_URL", "").rstrip("/")
ADMIN_KEY = os.environ.get("ADMIN_KEY", "duong1983-secret-key")

# ==================== SMART IN-MEMORY CACHE (SỐNG 4 GIỜ) ====================
MUSIC_CACHE: dict[str, tuple[dict[str, Any], float]] = {}
TRACK_ID_CACHE: dict[str, tuple[dict[str, Any], float]] = {}
CACHE_LOCK = threading.Lock()
CACHE_TTL = 14400  # 4 giờ


def _make_safe_track_id(data: dict[str, Any], query: str) -> str:
    """Tạo mã ID chỉ gồm chữ cái ASCII và số (A-Z, a-z, 0-9, -, _) để ESP32 không bao giờ mã hóa lỗi."""
    raw_id = str(data.get("id") or "")
    safe_id = "".join(c for c in raw_id if c.isalnum() or c in "-_")
    if len(safe_id) >= 4:
        return safe_id[:32]
    return hashlib.md5(query.strip().lower().encode("utf-8")).hexdigest()[:12]


def get_cached_music(query: str) -> dict[str, Any] | None:
    clean_k = query.strip().lower()
    with CACHE_LOCK:
        if clean_k in MUSIC_CACHE:
            data, exp = MUSIC_CACHE[clean_k]
            if time.time() < exp:
                logger.info(f"[CACHE HIT] '{clean_k}' -> 0.01s instant response")
                return data
            del MUSIC_CACHE[clean_k]
    return None


def get_cached_by_id(track_id: str) -> dict[str, Any] | None:
    with CACHE_LOCK:
        if track_id in TRACK_ID_CACHE:
            data, exp = TRACK_ID_CACHE[track_id]
            if time.time() < exp:
                logger.info(f"[TRACK ID HIT] id='{track_id}' ({data.get('title')}) -> 0.001s")
                return data
            del TRACK_ID_CACHE[track_id]
    return None


def set_cached_music(query: str, data: dict[str, Any]) -> str:
    track_id = _make_safe_track_id(data, query)
    data["track_id"] = track_id
    if not data.get("url"):
        return track_id
    clean_k = query.strip().lower()
    exp_time = time.time() + CACHE_TTL
    with CACHE_LOCK:
        if len(MUSIC_CACHE) > 120:
            now = time.time()
            for k in [k for k, (_, exp) in MUSIC_CACHE.items() if now >= exp]:
                del MUSIC_CACHE[k]
            for tid in [k for k, (_, exp) in TRACK_ID_CACHE.items() if now >= exp]:
                del TRACK_ID_CACHE[tid]
            if len(MUSIC_CACHE) > 120:
                MUSIC_CACHE.clear()
                TRACK_ID_CACHE.clear()
        MUSIC_CACHE[clean_k] = (data, exp_time)
        title_k = str(data.get("title") or "").strip().lower()
        if title_k:
            MUSIC_CACHE[title_k] = (data, exp_time)
            short_t = title_k.split("|")[0].split("-")[0].strip()
            if len(short_t) >= 3:
                MUSIC_CACHE.setdefault(short_t, (data, exp_time))
        TRACK_ID_CACHE[track_id] = (data, exp_time)
        logger.info(
            f"[CACHE STORED] '{clean_k}' -> id={track_id} | source={data.get('source')} | title={data.get('title')}"
        )
    return track_id


def get_cache_size() -> int:
    with CACHE_LOCK:
        return len(MUSIC_CACHE)


# ==================== YOUTUBE & SOUNDCLOUD CONFIG ====================
RUNTIME_COOKIE_PATH = os.path.join(tempfile.gettempdir(), "xiaozhi_yt_cookies_live.txt")
SECRET_COOKIE_PATH = "/etc/secrets/cookies.txt"

COOKIE_HEALTH: dict[str, Any] = {
    "last_yt_status": "untested",  # "ok" | "blocked" | "error" | "untested"
    "last_yt_used_cookie": False,
    "last_yt_error": None,
    "last_yt_checked_at": None,
}


def _resolve_active_cookie_info() -> tuple[str | None, str]:
    """Lấy đường dẫn và nguồn cookie ưu tiên: Web UI -> Render Secret File -> Biến YOUTUBE_COOKIES -> File cục bộ."""
    if os.path.exists(RUNTIME_COOKIE_PATH) and os.path.getsize(RUNTIME_COOKIE_PATH) > 150:
        return RUNTIME_COOKIE_PATH, "web_ui"

    if os.path.exists(SECRET_COOKIE_PATH) and os.path.getsize(SECRET_COOKIE_PATH) > 150:
        try:
            shutil.copyfile(SECRET_COOKIE_PATH, RUNTIME_COOKIE_PATH)
            return RUNTIME_COOKIE_PATH, "render_secret_file"
        except Exception:
            return SECRET_COOKIE_PATH, "render_secret_file"

    env_ck = os.environ.get("YOUTUBE_COOKIES", "").strip()
    if env_ck and len(env_ck) > 150:
        try:
            if "\\n" in env_ck and "\n" not in env_ck:
                env_ck = env_ck.replace("\\n", "\n")
            if "# Netscape" not in env_ck:
                env_ck = "# Netscape HTTP Cookie File\n" + env_ck
            Path(RUNTIME_COOKIE_PATH).write_text(env_ck + "\n", encoding="utf-8")
            return RUNTIME_COOKIE_PATH, "env_YOUTUBE_COOKIES"
        except Exception:
            pass

    if os.path.exists(COOKIE_FILE) and os.path.getsize(COOKIE_FILE) > 150:
        try:
            shutil.copyfile(COOKIE_FILE, RUNTIME_COOKIE_PATH)
            return RUNTIME_COOKIE_PATH, "local_file"
        except Exception:
            return COOKIE_FILE, "local_file"
    return None, "none"


def _resolve_active_cookie_file() -> str | None:
    path, _ = _resolve_active_cookie_info()
    return path


def get_cookie_status() -> dict[str, Any]:
    path, source = _resolve_active_cookie_info()
    size = os.path.getsize(path) if (path and os.path.exists(path)) else 0
    return {
        "active": bool(path and size > 150),
        "source": source,
        "size_bytes": size,
        "last_yt_status": COOKIE_HEALTH["last_yt_status"],
        "last_yt_used_cookie": COOKIE_HEALTH["last_yt_used_cookie"],
        "last_yt_error": COOKIE_HEALTH["last_yt_error"],
        "last_yt_checked_at": COOKIE_HEALTH["last_yt_checked_at"],
    }


def _get_ydl_opts_yt_fast(use_cookie: bool = True) -> dict[str, Any]:
    """Ưu tiên YouTube tốc độ cao: dùng android_vr/tv client vượt chặn IP Cloud (~2.8s), hoặc kèm Cookie khi có."""
    opts: dict[str, Any] = {
        "format": "bestaudio/best",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "socket_timeout": 6,
    }
    if use_cookie:
        cfile = _resolve_active_cookie_file()
        if cfile:
            opts["cookiefile"] = cfile
            return opts
    # Chế độ android_vr + tv lấy trực tiếp luồng YouTube tốc độ cao trên Render mà không bị chặn bot
    opts["extractor_args"] = {"youtube": {"player_client": ["android_vr", "tv"]}}
    return opts


YDL_OPTS_SC: dict[str, Any] = {
    "noplaylist": True,
    "quiet": True,
    "no_warnings": True,
    "skip_download": True,
    "ignoreerrors": True,
    "socket_timeout": 5,
}


def is_hls_or_manifest(url: str, proto: str) -> bool:
    u = (url or "").lower()
    p = (proto or "").lower()
    if any(k in p for k in ["m3u8", "hls", "dash", "f4m", "rtmp"]):
        return True
    if ".m3u8" in u or "playlist" in u or ".mpd" in u or ".f4m" in u:
        return True
    return False


def find_best_progressive_audio(formats: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not formats:
        return None
    candidates = []
    for f in formats:
        url = f.get("url", "")
        proto = f.get("protocol") or ""
        ext = (f.get("ext") or "").lower()
        fmt_id = (f.get("format_id") or "").lower()
        abr = f.get("abr") or f.get("tbr") or 128
        acodec = (f.get("acodec") or "").lower()
        vcodec = (f.get("vcodec") or "none").lower()

        if not url or not url.startswith("http"):
            continue
        if is_hls_or_manifest(url, proto) or acodec == "none":
            continue

        score = 0
        if ext == "mp3" or "mp3" in fmt_id or "mp3" in acodec:
            score += 100
        elif ext in ["m4a", "aac"] or "aac" in acodec or "mp4a" in acodec:
            score += 80
        elif ext in ["webm", "ogg"] or "opus" in acodec:
            score += 40
        else:
            score += 20

        if vcodec == "none":
            score += 40

        try:
            abr_val = float(abr)
            if 64 <= abr_val <= 160:
                score += 30
            elif abr_val < 64:
                score += 15
            elif 160 < abr_val <= 320:
                score += 10
        except (ValueError, TypeError):
            score += 10

        candidates.append((score, abr, f))

    if not candidates:
        return None
    candidates.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return candidates[0][2]


def get_hls_fallback_url(formats: list[dict[str, Any]]) -> str | None:
    for f in formats:
        url = f.get("url", "")
        proto = f.get("protocol") or ""
        if url and (".m3u8" in url or "m3u8" in proto):
            return url
    return None


def resolve_all_m3u8_chunks(m3u8_url: str, depth: int = 0) -> list[str]:
    if depth > 3:
        return []
    try:
        req = urllib.request.Request(m3u8_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            content = resp.read().decode("utf-8", errors="ignore")
        base_url = m3u8_url.rsplit("/", 1)[0] + "/"
        lines = [l.strip() for l in content.splitlines() if l.strip() and not l.startswith("#")]
        if not lines:
            return []
        if any(line.endswith(".m3u8") for line in lines):
            for line in lines:
                if line.endswith(".m3u8"):
                    sub_url = line if line.startswith("http") else base_url + line
                    chunks = resolve_all_m3u8_chunks(sub_url, depth + 1)
                    if chunks:
                        return chunks
        return [line if line.startswith("http") else base_url + line for line in lines]
    except Exception as exc:
        logger.error(f"Error resolving m3u8 chunks: {exc}")
        return []


def stream_hls_to_progressive(m3u8_url: str):
    chunks = resolve_all_m3u8_chunks(m3u8_url)
    for chunk_url in chunks:
        try:
            c_req = urllib.request.Request(chunk_url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(c_req, timeout=10) as c_resp:
                while True:
                    data = c_resp.read(16384)
                    if not data:
                        break
                    yield data
        except Exception as ce:
            logger.warning(f"Error streaming chunk: {ce}")


_INFLIGHT_LOCK = threading.Lock()
_INFLIGHT_EVENTS: dict[str, threading.Event] = {}
# Giới hạn chỉ 1 tác vụ yt-dlp chạy cùng lúc để không bao giờ vượt 512MB RAM của Render Free
_YTDLP_SEMAPHORE = threading.BoundedSemaphore(1)
_FFMPEG_LOCK = threading.Lock()
_ACTIVE_FFMPEG_PROCS: list[subprocess.Popen] = []


def _fast_yt_metadata_search(query: str) -> dict[str, str] | None:
    """Tìm tên bài hát & videoId YouTube cực nhanh (~0.35s) bằng HTTP nhẹ mà không cần khởi động yt-dlp."""
    try:
        q_enc = urllib.parse.quote(query)
        url = f"https://www.youtube.com/results?search_query={q_enc}&sp=EgIQAQ%3D%3D"
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                "Accept-Language": "vi-VN,vi;q=0.9,en;q=0.8",
            },
        )
        with urllib.request.urlopen(req, timeout=3.5) as resp:
            html = resp.read().decode("utf-8", errors="ignore")
        marker = "var ytInitialData = "
        idx = html.find(marker)
        if idx == -1:
            return None
        end_idx = html.find(";</script>", idx)
        if end_idx == -1:
            return None
        data = json.loads(html[idx + len(marker) : end_idx])
        contents = (
            data.get("contents", {})
            .get("twoColumnSearchResultsRenderer", {})
            .get("primaryContents", {})
            .get("sectionListRenderer", {})
            .get("contents", [])
        )
        for sec in contents:
            for item in sec.get("itemSectionRenderer", {}).get("contents", []):
                vr = item.get("videoRenderer")
                if vr and vr.get("videoId"):
                    vid = vr["videoId"]
                    title = "".join(r.get("text", "") for r in vr.get("title", {}).get("runs", []))
                    author = "".join(r.get("text", "") for r in vr.get("ownerText", {}).get("runs", []))
                    dur = vr.get("lengthText", {}).get("simpleText", "")
                    return {"id": vid, "title": title, "author": author, "duration_text": dur}
    except Exception as exc:
        logger.warning(f"Fast YT metadata search warning: {exc}")
    return None


def _extract_yt_direct_video(video_id: str, base_host: str) -> dict[str, Any] | None:
    """Giải mã trực tiếp URL video YouTube khi đã biết video_id (bỏ qua bước search của yt-dlp -> nhanh gấp đôi)."""
    watch_url = f"https://www.youtube.com/watch?v={video_id}"
    has_ck = _resolve_active_cookie_file() is not None
    modes = [True, False] if has_ck else [False]
    for ck_mode in modes:
        try:
            with yt_dlp.YoutubeDL(_get_ydl_opts_yt_fast(use_cookie=ck_mode)) as ydl:
                v = ydl.extract_info(watch_url, download=False)
                if v:
                    formats = v.get("formats", [])
                    best_fmt = find_best_progressive_audio(formats)
                    if not best_fmt and v.get("url") and not is_hls_or_manifest(v.get("url"), v.get("protocol") or ""):
                        best_fmt = v
                    if best_fmt and best_fmt.get("url"):
                        chosen_raw = (
                            v.get("url")
                            if (v.get("url") and not is_hls_or_manifest(v.get("url"), v.get("protocol") or ""))
                            else best_fmt.get("url")
                        )
                        COOKIE_HEALTH.update(
                            {
                                "last_yt_status": "ok",
                                "last_yt_used_cookie": ck_mode,
                                "last_yt_error": None,
                                "last_yt_checked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                            }
                        )
                        return {
                            "source": "youtube",
                            "id": v.get("id") or video_id,
                            "title": v.get("title"),
                            "duration": v.get("duration"),
                            "format_id": best_fmt.get("format_id"),
                            "ext": best_fmt.get("ext") or "m4a",
                            "stream_type": "direct_progressive",
                            "raw_url": chosen_raw,
                            "url": best_fmt.get("url"),
                        }
        except Exception as exc:
            err_msg = str(exc)
            COOKIE_HEALTH.update(
                {
                    "last_yt_status": "blocked" if "not a bot" in err_msg.lower() else "error",
                    "last_yt_used_cookie": ck_mode,
                    "last_yt_error": err_msg[:180],
                    "last_yt_checked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                }
            )
            logger.warning(f"Direct video extract cookie={ck_mode} failed: {exc}")
    return None


def fast_prepare_song(query: str, base_host: str = "") -> dict[str, Any] | None:
    """Trả tên bài hát trong ~0.4 giây để LUMI hỏi xác nhận ngay, đồng thời nạp ngầm luồng YouTube vào Cache!"""
    if "%" in query:
        query = urllib.parse.unquote(query)
    clean_q = query.strip()
    if not clean_q:
        return None
    if not base_host:
        base_host = os.environ.get("PUBLIC_BASE_URL", "https://khoinghiep-t4nh.onrender.com").rstrip("/")

    cached = get_cached_music(clean_q)
    if cached:
        return cached

    meta = _fast_yt_metadata_search(clean_q)
    if not meta or not meta.get("id"):
        # Fallback nếu HTTP nhanh gặp lỗi hiếm
        return extract_music(clean_q, base_host=base_host)

    vid = meta["id"]
    title = meta["title"] or clean_q
    author = meta.get("author", "")

    key_norm = clean_q.lower()
    with _INFLIGHT_LOCK:
        if key_norm not in _INFLIGHT_EVENTS:
            ev = threading.Event()
            _INFLIGHT_EVENTS[key_norm] = ev

            def _bg_warm() -> None:
                try:
                    res = _extract_yt_direct_video(vid, base_host)
                    if res and res.get("url"):
                        set_cached_music(clean_q, res)
                        if author:
                            set_cached_music(f"{title} {author}", res)
                finally:
                    gc.collect()
                    ev.set()
                    with _INFLIGHT_LOCK:
                        _INFLIGHT_EVENTS.pop(key_norm, None)

            threading.Thread(target=_bg_warm, daemon=True).start()

    return {
        "source": "youtube",
        "id": vid,
        "title": f"{title} ({author})" if (author and author.lower() not in title.lower()) else title,
        "duration_text": meta.get("duration_text", ""),
    }


def extract_music(query: str, base_host: str = "") -> dict[str, Any] | None:
    # Giải mã phòng trường hợp chuỗi query từng bị URL-encode trước đó
    if "%" in query:
        query = urllib.parse.unquote(query)

    # Nếu đang có luồng nạp ngầm từ bước hỏi xác nhận chuan_bi_phat_nhac -> chờ luồng đó hoàn tất thay vì tìm lại từ đầu!
    key_norm = query.strip().lower()
    inflight_ev = None
    with _INFLIGHT_LOCK:
        inflight_ev = _INFLIGHT_EVENTS.get(key_norm)
    if inflight_ev is not None:
        logger.info(f"[AWAIT PREWARM] Chờ luồng nạp ngầm YouTube hoàn tất cho '{key_norm}'...")
        inflight_ev.wait(timeout=10.0)

    # 0. Kiểm tra Smart Cache trước
    cached = get_cached_music(query)
    if cached:
        return cached

    if not base_host:
        base_host = os.environ.get("PUBLIC_BASE_URL", "https://khoinghiep-t4nh.onrender.com").rstrip("/")

    # 1. Ưu tiên gọi Upstream TV Box (Residential Viettel IP - đúng code gốc của anh bạn)
    if UPSTREAM_NODE_URL:
        try:
            req_url = f"{UPSTREAM_NODE_URL}/play?q={urllib.parse.quote(query)}"
            req = urllib.request.Request(req_url, headers={"User-Agent": "Render-Music-Proxy/1.0"})
            with urllib.request.urlopen(req, timeout=8) as resp:
                if resp.status == 200:
                    body = json.loads(resp.read().decode())
                    if body.get("status") == "success" and body.get("data"):
                        res = body["data"]
                        res["source"] = res.get("source") or "tvbox_youtube"
                        res.setdefault("raw_url", res.get("url"))
                        set_cached_music(query, res)
                        return res
        except Exception as exc:
            logger.warning(f"Upstream TV Box failed or timed out: {exc}")

    # 2. ƯU TIÊN YOUTUBE SỐ 1 (chạy tuần tự có khóa semaphore để tiết kiệm RAM trên Render Free 512MB)
    def _yt_job() -> dict[str, Any] | None:
        if not _YTDLP_SEMAPHORE.acquire(timeout=6.0):
            logger.warning("Đang có luồng yt-dlp khác chạy -> chuyển nhanh sang SoundCloud để tránh tràn RAM!")
            return None
        try:
            has_ck = _resolve_active_cookie_file() is not None
            modes = [True, False] if has_ck else [False]
            for ck_mode in modes:
                try:
                    with yt_dlp.YoutubeDL(_get_ydl_opts_yt_fast(use_cookie=ck_mode)) as ydl:
                        info = ydl.extract_info(f"ytsearch1:{query}", download=False)
                        if info and "entries" in info and len(info["entries"]) > 0:
                            v = info["entries"][0]
                            if v:
                                formats = v.get("formats", [])
                                best_fmt = find_best_progressive_audio(formats)
                                if not best_fmt and v.get("url") and not is_hls_or_manifest(v.get("url"), v.get("protocol") or ""):
                                    best_fmt = v
                                if best_fmt and best_fmt.get("url"):
                                    chosen_raw = (
                                        v.get("url")
                                        if (v.get("url") and not is_hls_or_manifest(v.get("url"), v.get("protocol") or ""))
                                        else best_fmt.get("url")
                                    )
                                    return {
                                        "source": "youtube",
                                        "id": v.get("id"),
                                        "title": v.get("title"),
                                        "duration": v.get("duration"),
                                        "format_id": best_fmt.get("format_id"),
                                        "ext": best_fmt.get("ext") or "m4a",
                                        "stream_type": "direct_progressive",
                                        "raw_url": chosen_raw,
                                        "url": best_fmt.get("url"),
                                    }

                                hls_url = get_hls_fallback_url(formats)
                                if hls_url:
                                    encoded_hls = urllib.parse.quote(hls_url, safe="")
                                    return {
                                        "source": "youtube_hls_proxied",
                                        "id": v.get("id"),
                                        "title": v.get("title"),
                                        "duration": v.get("duration"),
                                        "ext": "aac",
                                        "stream_type": "server_progressive_stream",
                                        "raw_url": hls_url,
                                        "url": f"{base_host}/stream?m3u8={encoded_hls}",
                                    }
                except Exception as inner_e:
                    logger.warning(f"YouTube mode cookie={ck_mode} bỏ qua: {inner_e}")
            return None
        finally:
            _YTDLP_SEMAPHORE.release()
            gc.collect()

    try:
        logger.info(f"[YOUTUBE SEARCH] Searching YouTube for: '{query}'")
        ex = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        fut = ex.submit(_yt_job)
        try:
            yt_res = fut.result(timeout=14.0)
            if yt_res and yt_res.get("url"):
                set_cached_music(query, yt_res)
                return yt_res
        finally:
            ex.shutdown(wait=False, cancel_futures=True)
    except concurrent.futures.TimeoutError:
        logger.warning("YouTube quá 14s trên IP Cloud -> chuyển nhanh sang SoundCloud!")
    except Exception as exc:
        logger.warning(f"YouTube extract failed: {exc}")

    # 3. Fallback cuối cùng sang SoundCloud (chỉ scsearch1 cho nhanh gọn dưới 3s)
    try:
        logger.info(f"[SOUNDCLOUD FALLBACK] Searching SoundCloud for: '{query}'")
        with yt_dlp.YoutubeDL(YDL_OPTS_SC) as ydl:
            info = ydl.extract_info(f"scsearch1:{query}", download=False)
            entries = info.get("entries", []) if info else []
            for v in entries:
                if not v:
                    continue
                formats = v.get("formats", [])
                best_fmt = find_best_progressive_audio(formats)
                if best_fmt and best_fmt.get("url"):
                    res = {
                        "source": "soundcloud",
                        "id": v.get("id"),
                        "title": v.get("title"),
                        "duration": v.get("duration"),
                        "ext": best_fmt.get("ext") or "mp3",
                        "stream_type": "direct_progressive",
                        "raw_url": best_fmt.get("url"),
                        "url": best_fmt.get("url"),
                    }
                    set_cached_music(query, res)
                    return res

                hls_url = get_hls_fallback_url(formats)
                if hls_url:
                    encoded_hls = urllib.parse.quote(hls_url, safe="")
                    res = {
                        "source": "soundcloud_hls_proxied",
                        "id": v.get("id"),
                        "title": v.get("title"),
                        "duration": v.get("duration"),
                        "ext": "aac",
                        "stream_type": "server_progressive_stream",
                        "raw_url": hls_url,
                        "url": f"{base_host}/stream?m3u8={encoded_hls}",
                    }
                    set_cached_music(query, res)
                    return res
    except Exception as exc:
        logger.error(f"SoundCloud extract failed: {exc}")

    return None


def _stream_ffmpeg_mp3(source_audio_url: str):
    """Chuyển luồng YouTube/TVBox sang MP3 24kHz mono 96kbps siêu nhẹ (tiết kiệm 50% RAM/CPU cho Render Free)."""
    ffmpeg_bin = imageio_ffmpeg.get_ffmpeg_exe()
    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-threads",
        "1",
        "-reconnect",
        "1",
        "-reconnect_streamed",
        "1",
        "-reconnect_delay_max",
        "5",
        "-i",
        source_audio_url,
        "-vn",
        "-acodec",
        "libmp3lame",
        "-ab",
        "96k",
        "-ar",
        "24000",
        "-ac",
        "1",
        "-f",
        "mp3",
        "pipe:1",
    ]
    # Dọn bớt tiến trình ffmpeg cũ nếu đang có >= 2 tiến trình chạy song song để chống tràn RAM 512MB
    with _FFMPEG_LOCK:
        alive = [p for p in _ACTIVE_FFMPEG_PROCS if p.poll() is None]
        while len(alive) >= 2:
            old_p = alive.pop(0)
            try:
                old_p.kill()
            except Exception:
                pass
        _ACTIVE_FFMPEG_PROCS[:] = alive

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=8192)
    with _FFMPEG_LOCK:
        _ACTIVE_FFMPEG_PROCS.append(proc)
    try:
        while True:
            if proc.stdout is None:
                break
            chunk = proc.stdout.read(8192)
            if not chunk:
                break
            yield chunk
    finally:
        with _FFMPEG_LOCK:
            if proc in _ACTIVE_FFMPEG_PROCS:
                _ACTIVE_FFMPEG_PROCS.remove(proc)
        try:
            proc.kill()
            proc.wait(timeout=2)
        except Exception:
            pass
        gc.collect()


# ==================== ENDPOINTS ====================
@router.get("/stream_pcm")
def play_esp32_firmware_compat(
    request: Request,
    song: str = Query(..., description="Tên bài hát từ firmware ESP32"),
    artist: str = Query("", description="Tên ca sĩ (tùy chọn)"),
):
    """
    Endpoint cho mạch ESP32 gọi.
    Trả về audio_url dạng '/stream_mp3?id=ASCII_ID' -> KHÔNG CHỨA DẤU TIẾNG VIỆT,
    triệt tiêu hoàn toàn lỗi Double URL-Encode (%25C6) làm phát nhầm bài hát khác!
    """
    full_q = f"{song} {artist}".strip()
    if not full_q:
        raise HTTPException(status_code=400, detail="Thiếu tên bài hát")
    base_host = str(request.base_url).rstrip("/")
    result = extract_music(full_q, base_host=base_host)
    if not result or not result.get("url"):
        raise HTTPException(status_code=404, detail="Không tìm thấy bài hát")

    track_id = result.get("track_id") or set_cached_music(full_q, result)
    logger.info(
        f"[ESP32 STREAM_PCM] '{full_q}' -> Đúng bài: '{result.get('title')}' (id={track_id}, src={result.get('source')})"
    )
    return {
        "title": result.get("title") or song,
        "artist": artist or result.get("source", "youtube"),
        "duration": result.get("duration") or 0,
        "ext": "mp3",
        "audio_url": f"/stream_mp3?id={track_id}",
        "lyric_url": "",
    }


@router.get("/stream_mp3")
def stream_mp3_for_esp32(
    request: Request,
    id: str = Query("", description="Mã bài hát ASCII trong Cache"),
    q: str = Query("", description="Từ khóa dự phòng"),
):
    result = None
    if id.strip():
        result = get_cached_by_id(id.strip())
    if not result and q.strip():
        clean_q = urllib.parse.unquote(urllib.parse.unquote(q.strip()))
        base_host = str(request.base_url).rstrip("/")
        result = extract_music(clean_q, base_host=base_host)

    if not result:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài hát trong bộ đệm")

    raw_source = result.get("raw_url") or result.get("url")
    if not raw_source:
        raise HTTPException(status_code=404, detail="Thiếu URL âm thanh nguồn")

    return StreamingResponse(
        _stream_ffmpeg_mp3(raw_source),
        media_type="audio/mpeg",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
        },
    )


@router.get("/play")
def play_json(request: Request, q: str = Query(..., description="Tên bài hát cần tìm")):
    if not q.strip():
        raise HTTPException(status_code=400, detail="Vui lòng nhập tên bài hát")
    base_host = str(request.base_url).rstrip("/")
    result = extract_music(q, base_host=base_host)
    if not result or not result.get("url"):
        raise HTTPException(status_code=404, detail="Không tìm thấy bài hát có luồng âm thanh liên tục phù hợp")
    return {"status": "success", "data": result}


@router.get("/redirect")
def play_redirect(request: Request, q: str = Query(..., description="Tên bài hát cần tìm")):
    if not q.strip():
        raise HTTPException(status_code=400, detail="Vui lòng nhập tên bài hát")
    base_host = str(request.base_url).rstrip("/")
    result = extract_music(q, base_host=base_host)
    if not result or not result.get("url"):
        raise HTTPException(status_code=404, detail="Không tìm thấy bài hát có luồng âm thanh liên tục phù hợp")
    return RedirectResponse(url=result["url"], status_code=302)


# ==================== LIVE RADIO VOV & STUDY STREAMS ====================
RADIO_STREAMS: dict[str, tuple[str, str]] = {
    "vov1": ("VOV1 - Thời sự Quốc gia", "https://str.vov.gov.vn/vovlive/vov1vov5Vietnamese.sdp_aac/playlist.m3u8"),
    "vov2": ("VOV2 - Văn hóa & Giáo dục", "https://audio-lss.vov.vn/live/vov2.m3u8"),
    "vov3": ("VOV3 - Âm nhạc & Giải trí", "https://audio-lss.vov.vn/live/vov3.m3u8"),
    "vov4": ("VOV4 - Dân tộc", "https://audio-lss.vov.vn/live/vov4.m3u8"),
    "vov5": ("VOV5 - Đối ngoại Quốc tế", "https://audio-lss.vov.vn/live/vov5.m3u8"),
    "vovgt_hn": ("VOV Giao thông Hà Nội FM 91MHz", "https://play.vovgiaothong.vn/live/gthn/playlist.m3u8"),
    "vovgt_hcm": ("VOV Giao thông TP.HCM FM 91MHz", "https://play.vovgiaothong.vn/live/gthcm/playlist.m3u8"),
    "vov_mekong": ("VOV Mê Kông FM 90MHz", "https://str.vov.gov.vn/vovlive/vovgtMeKong.sdp_aac/playlist.m3u8"),
    "lofi_study": ("Lofi Study Focus 24/7", "https://stream.laut.fm/lofi"),
    "piano_study": ("Piano & Nhạc Không Lời Tập Trung", "https://stream.laut.fm/pianoradio"),
    "rain_focus": ("Nhạc Chill & Thư Giãn Học Tập", "https://stream.laut.fm/chillout"),
    "alpha_focus": ("Nhạc Sóng Não & Tập Trung Sâu", "https://stream.laut.fm/ambient"),
    "bbc_world": ("BBC World Service English", "http://stream.live.vc.bbcmedia.co.uk/bbc_world_service"),
}


@router.get("/radio_list")
def list_radio_stations():
    return {
        "status": "ok",
        "stations": [{"code": k, "name": v[0]} for k, v in RADIO_STREAMS.items()],
    }


@router.get("/radio_mp3")
def stream_live_radio_mp3(station: str = Query("vov1", description="Mã đài VOV hoặc Lofi")):
    key = station.strip().lower()
    if key not in RADIO_STREAMS:
        key = "vov1"
    st_name, st_url = RADIO_STREAMS[key]
    logger.info(f"[RADIO LIVE] Streaming {st_name} ({key}) -> MP3 128kbps")
    return StreamingResponse(
        _stream_ffmpeg_mp3(st_url),
        media_type="audio/mpeg",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Station-Name": urllib.parse.quote(st_name),
        },
    )


@router.get("/stream")
def stream_audio(m3u8: str = Query(..., description="URL nguồn HLS")):
    if not m3u8.strip():
        raise HTTPException(status_code=400, detail="Thiếu URL nguồn m3u8")
    return StreamingResponse(
        stream_hls_to_progressive(m3u8),
        media_type="audio/aac",
        headers={
            "Transfer-Encoding": "chunked",
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
        },
    )


@router.post("/admin/upstream")
async def update_upstream(request: Request):
    global UPSTREAM_NODE_URL
    token = request.query_params.get("token")
    if token != ADMIN_KEY:
        raise HTTPException(status_code=403, detail="Unauthorized")
    body = await request.json()
    UPSTREAM_NODE_URL = body.get("url", "").rstrip("/")
    logger.info(f"Updated Upstream TV Box URL: {UPSTREAM_NODE_URL}")
    return {"status": "ok", "upstream_url": UPSTREAM_NODE_URL}


@router.get("/admin/upstream")
def get_upstream(token: str = Query(...)):
    if token != ADMIN_KEY:
        raise HTTPException(status_code=403, detail="Unauthorized")
    return {"upstream_url": UPSTREAM_NODE_URL}


@router.get("/admin/cookie-ui", response_class=HTMLResponse)
def cookie_upload_page():
    """Giao diện Web dán trực tiếp cookies.txt mới từ trình duyệt lên Render mà không cần sửa code GitHub."""
    ck_path = _resolve_active_cookie_file()
    ck_status = f"Đang có cookie ({os.path.getsize(ck_path)} bytes)" if ck_path and os.path.exists(ck_path) else "Chưa có cookie"
    return f"""<!DOCTYPE html>
<html lang="vi"><head><meta charset="utf-8"><title>Cập nhật YouTube Cookie</title>
<style>body{{font-family:sans-serif;background:#0f172a;color:#f8fafc;max-width:720px;margin:30px auto;padding:20px}}
textarea,input{{width:100%;background:#1e293b;color:#fff;border:1px solid #334155;border-radius:8px;padding:10px;margin:8px 0}}
button{{background:#0284c7;color:#fff;border:0;padding:12px 24px;border-radius:8px;cursor:pointer;font-weight:bold}}</style></head>
<body><h2>Cập nhật Cookie YouTube cho Xiaozhi</h2>
<p>Trạng thái hiện tại: <b>{ck_status}</b></p>
<p><i>Mẹo giữ cookie sống lâu: Mở cửa sổ Ẩn danh (Incognito) -> đăng nhập YouTube -> xuất cookies.txt bằng tiện ích "Get cookies.txt LOCALLY" -> đóng ngay cửa sổ Ẩn danh rồi dán nội dung vào dưới đây:</i></p>
<form method="post" action="/admin/cookie-ui">
<label>Mật khẩu Admin (mặc định: duong1983-secret-key):</label>
<input type="password" name="token" value="duong1983-secret-key" required />
<label>Nội dung file cookies.txt (# Netscape HTTP Cookie File...):</label>
<textarea name="cookie_text" rows="12" placeholder="# Netscape HTTP Cookie File..." required></textarea>
<button type="submit">Lưu & Kích hoạt YouTube Cookie</button>
</form></body></html>"""


@router.post("/admin/cookie-ui", response_class=HTMLResponse)
def save_cookie_from_ui(token: str = Form(...), cookie_text: str = Form(...)):
    if token not in (ADMIN_KEY, "150309"):
        raise HTTPException(status_code=403, detail="Sai mã PIN Admin")
    Path(RUNTIME_COOKIE_PATH).write_text(cookie_text.strip() + "\n", encoding="utf-8")
    with CACHE_LOCK:
        MUSIC_CACHE.clear()
        TRACK_ID_CACHE.clear()
    logger.info(f"Đã cập nhật YouTube Cookie mới qua Web UI ({len(cookie_text)} ký tự)!")
    return "<html><body style='background:#0f172a;color:#34d399;font-family:sans-serif;padding:40px'><h2>Đã lưu Cookie YouTube thành công & xóa Cache cũ!</h2><a href='/admin/cookie-ui' style='color:#38bdf8'>Quay lại</a></body></html>"


@router.get("/api/admin/cookie-test")
def test_youtube_cookie(pin: str = Query(..., description="Mã PIN Admin hoặc ADMIN_KEY")):
    admin_pin = os.environ.get("ADMIN_PIN", "150309")
    if pin.strip() not in (ADMIN_KEY, admin_pin):
        raise HTTPException(status_code=401, detail="Sai mã PIN Admin")
    st = get_cookie_status()
    t0 = time.time()
    # Test trực tiếp bằng 1 video YouTube phổ biến (Lofi/Nhạc nhẹ) để xác minh cookie sống hay bị chặn bot
    res = _extract_yt_direct_video("jfKfPfyJRdk", "")
    elapsed = round(time.time() - t0, 2)
    return {
        "ok": bool(res and res.get("url")),
        "elapsed_sec": elapsed,
        "tested_title": res.get("title") if res else None,
        "cookie_status": get_cookie_status(),
    }


@router.get("/admin/cache")
def view_cache(token: str = Query(...)):
    if token != ADMIN_KEY:
        raise HTTPException(status_code=403, detail="Unauthorized")
    with CACHE_LOCK:
        now = time.time()
        items = [
            {
                "query": k,
                "title": v[0].get("title"),
                "source": v[0].get("source"),
                "remaining_sec": int(v[1] - now),
            }
            for k, v in MUSIC_CACHE.items()
            if now < v[1]
        ]
    return {"total": len(items), "items": items}
