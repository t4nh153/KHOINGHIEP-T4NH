"""
Module API Nhạc tích hợp từ xiaozhi-music-api (tối ưu cho mạch ESP32-S3 / TienHuyIoT).
Thứ tự ưu tiên chuẩn:
  1. Smart Cache (0.01s)
  2. Upstream Node (nếu cấu hình)
  3. YouTube (sử dụng cookies.txt nếu có -> thử tiếp không cookie nếu cookie hết hạn)
  4. SoundCloud (chỉ dùng làm phương án dự phòng khi YouTube không lấy được)

Đặc biệt: Bổ sung cổng /stream_mp3 chuyển đổi trực tiếp mọi định dạng YouTube (m4a/webm/opus/hls)
thành luồng MP3 chuẩn cho ESP32, tránh hoàn toàn lỗi 403 lệch IP GoogleVideo và lỗi giải mã!
"""

from __future__ import annotations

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
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import RedirectResponse, StreamingResponse

logger = logging.getLogger("xiaozhi-music")

router = APIRouter()

# Tự động tìm cookies.txt ở cả thư mục gốc dự án lẫn cùng thư mục file hiện tại
_CANDIDATE_COOKIES = [
    Path(__file__).resolve().parent / "cookies.txt",
    Path(__file__).resolve().parent.parent / "cookies.txt",
]
COOKIE_FILE = next((str(p) for p in _CANDIDATE_COOKIES if p.exists()), str(_CANDIDATE_COOKIES[-1]))

UPSTREAM_NODE_URL = os.environ.get("UPSTREAM_URL", "").rstrip("/")
ADMIN_KEY = os.environ.get("ADMIN_KEY", "gia-su-thpt-secret")

# ==================== SMART IN-MEMORY CACHE (SỐNG 4 GIỜ) ====================
MUSIC_CACHE: dict[str, tuple[dict[str, Any], float]] = {}
CACHE_LOCK = threading.Lock()
CACHE_TTL = 14400  # 4 giờ


def get_cached_music(query: str) -> dict[str, Any] | None:
    clean_k = query.strip().lower()
    with CACHE_LOCK:
        if clean_k in MUSIC_CACHE:
            data, exp = MUSIC_CACHE[clean_k]
            if time.time() < exp:
                logger.info(f"[MUSIC CACHE HIT] '{clean_k}' ({data.get('source')}) -> 0.01s")
                return data
            del MUSIC_CACHE[clean_k]
    return None


def set_cached_music(query: str, data: dict[str, Any]) -> None:
    if not data or not data.get("url"):
        return
    clean_k = query.strip().lower()
    with CACHE_LOCK:
        if len(MUSIC_CACHE) > 1000:
            now = time.time()
            expired = [k for k, (_, exp) in MUSIC_CACHE.items() if now >= exp]
            for k in expired:
                del MUSIC_CACHE[k]
        MUSIC_CACHE[clean_k] = (data, time.time() + CACHE_TTL)
        logger.info(f"[MUSIC CACHED] '{clean_k}' | Nguồn: {data.get('source')} | Bài: {data.get('title')}")


def get_cache_size() -> int:
    with CACHE_LOCK:
        return len(MUSIC_CACHE)


def _prepare_writable_cookie_file() -> str | None:
    """Copy cookies.txt ra thư mục tạm để yt-dlp đọc/cập nhật an toàn trên Render."""
    if os.environ.get("USE_COOKIE", "1") == "0":
        return None
    if os.path.exists(COOKIE_FILE) and os.path.getsize(COOKIE_FILE) > 0:
        tmp_cookie = os.path.join(tempfile.gettempdir(), "xiaozhi_yt_cookies.txt")
        try:
            if not os.path.exists(tmp_cookie):
                shutil.copyfile(COOKIE_FILE, tmp_cookie)
            return tmp_cookie
        except Exception:
            return COOKIE_FILE
    return None


def _get_ydl_opts_yt(use_cookie: bool = True) -> dict[str, Any]:
    opts: dict[str, Any] = {
        "format": "bestaudio/best",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "socket_timeout": 6,
    }
    if use_cookie:
        cfile = _prepare_writable_cookie_file()
        if cfile:
            opts["cookiefile"] = cfile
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
        logger.error(f"Lỗi đọc m3u8 chunks: {exc}")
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
            logger.warning(f"Lỗi stream chunk: {ce}")


def _extract_youtube_once(query: str, base_host: str, use_cookie: bool) -> dict[str, Any] | None:
    opts = _get_ydl_opts_yt(use_cookie=use_cookie)
    mode_tag = "with_cookie" if "cookiefile" in opts else "no_cookie"
    logger.info(f"[YOUTUBE SEARCH ({mode_tag})] Đang tìm: '{query}'")

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"ytsearch1:{query}", download=False)
        if info and "entries" in info and len(info["entries"]) > 0:
            v = info["entries"][0]
            if not v:
                return None
            formats = v.get("formats", [])
            best_fmt = find_best_progressive_audio(formats)
            if not best_fmt and v.get("url") and not is_hls_or_manifest(v.get("url"), v.get("protocol") or ""):
                best_fmt = v
            if best_fmt and best_fmt.get("url"):
                return {
                    "source": "youtube",
                    "id": v.get("id"),
                    "title": v.get("title"),
                    "duration": v.get("duration"),
                    "ext": best_fmt.get("ext") or "m4a",
                    "stream_type": "direct_progressive",
                    "raw_url": best_fmt.get("url"),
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
    return None


def extract_music(query: str, base_host: str = "") -> dict[str, Any] | None:
    """
    Tìm bài hát theo đúng thứ tự ưu tiên:
      1. Cache -> 2. Upstream -> 3. YouTube (có cookie -> không cookie) -> 4. SoundCloud.
    """
    cached = get_cached_music(query)
    if cached:
        return cached

    if not base_host:
        base_host = os.environ.get("PUBLIC_BASE_URL", "https://khoinghiep-t4nh.onrender.com").rstrip("/")

    # 1. Upstream Node (nếu có cấu hình TV Box mạng nhà dân)
    if UPSTREAM_NODE_URL:
        try:
            req_url = f"{UPSTREAM_NODE_URL}/play?q={urllib.parse.quote(query)}"
            req = urllib.request.Request(req_url, headers={"User-Agent": "GiaSu-Music-Proxy/1.0"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                if resp.status == 200:
                    body = json.loads(resp.read().decode())
                    if body.get("status") == "success" and body.get("data"):
                        res = body["data"]
                        res.setdefault("raw_url", res.get("url"))
                        set_cached_music(query, res)
                        return res
        except Exception as exc:
            logger.warning(f"Upstream node timeout: {exc}")

    # 2. ƯU TIÊN SỐ 1: YOUTUBE (Thử với cookies.txt trước; nếu cookie lỗi/hết hạn thử tiếp không cookie)
    has_cookie_file = _prepare_writable_cookie_file() is not None
    yt_attempts = [True, False] if has_cookie_file else [False]
    for use_ck in yt_attempts:
        try:
            yt_res = _extract_youtube_once(query, base_host=base_host, use_cookie=use_ck)
            if yt_res and yt_res.get("url"):
                set_cached_music(query, yt_res)
                return yt_res
        except Exception as exc:
            logger.warning(f"YouTube ({'cookie' if use_ck else 'no-cookie'}) thất bại: {exc}")

    # 3. FALLBACK DỰ PHÒNG: SOUNDCLOUD (Chỉ chạy khi YouTube hoàn toàn không lấy được)
    logger.info(f"[FALLBACK SOUNDCLOUD] YouTube không khả dụng, chuyển sang tìm SoundCloud: '{query}'")
    try:
        with yt_dlp.YoutubeDL(YDL_OPTS_SC) as ydl:
            info = ydl.extract_info(f"scsearch3:{query}", download=False)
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
        logger.error(f"SoundCloud extract lỗi: {exc}")

    return None


def _stream_ffmpeg_mp3(source_audio_url: str):
    """
    Dùng FFmpeg chuyển trực tiếp luồng YouTube (m4a/webm/opus/m3u8) sang MP3 128kbps chuẩn cho ESP32.
    Vừa giải quyết triệt để lỗi GoogleVideo khóa IP (403), vừa giúp ESP32 giải mã MP3 mượt 100%!
    """
    ffmpeg_bin = imageio_ffmpeg.get_ffmpeg_exe()
    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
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
        "128k",
        "-ar",
        "44100",
        "-ac",
        "2",
        "-f",
        "mp3",
        "pipe:1",
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=16384)
    try:
        while True:
            if proc.stdout is None:
                break
            chunk = proc.stdout.read(8192)
            if not chunk:
                break
            yield chunk
    finally:
        try:
            proc.kill()
            proc.wait(timeout=2)
        except Exception:
            pass


# ==================== ROUTES CHO MẠCH ESP32 GỌI TRỰC TIẾP ====================
@router.get("/stream_pcm")
def play_esp32_firmware_compat(
    request: Request,
    song: str = Query(..., description="Tên bài hát từ firmware TienHuyIoT"),
    artist: str = Query("", description="Tên ca sĩ (tùy chọn)"),
):
    """Endpoint tương thích 100% với hàm Esp32Music::Download() trong firmware suacode."""
    full_q = f"{song} {artist}".strip()
    if not full_q:
        raise HTTPException(status_code=400, detail="Thiếu tên bài hát")
    base_host = str(request.base_url).rstrip("/")
    result = extract_music(full_q, base_host=base_host)
    if not result or not result.get("url"):
        raise HTTPException(status_code=404, detail="Không tìm thấy luồng nhạc phù hợp")

    logger.info(
        f"[ESP32 PLAY] Bài: '{result.get('title')}' | Nguồn: {result.get('source')} -> Bơm luồng MP3 chuẩn"
    )
    return {
        "title": result.get("title") or song,
        "artist": artist or result.get("source", "YouTube"),
        "duration": result.get("duration") or 0,
        "ext": "mp3",
        "audio_url": f"/stream_mp3?q={urllib.parse.quote(full_q)}",
        "lyric_url": "",
    }


@router.get("/stream_mp3")
def stream_mp3_for_esp32(request: Request, q: str = Query(..., description="Từ khóa bài hát")):
    """Luồng MP3 128kbps trực tiếp cho vi điều khiển ESP32 (hỗ trợ mọi định dạng gốc từ YouTube/SoundCloud)."""
    base_host = str(request.base_url).rstrip("/")
    result = extract_music(q, base_host=base_host)
    if not result:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài hát")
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
        raise HTTPException(status_code=404, detail="Không tìm thấy luồng nhạc phù hợp")
    return {"status": "success", "data": result}


@router.get("/redirect")
def play_redirect(request: Request, q: str = Query(..., description="Tên bài hát cần tìm")):
    if not q.strip():
        raise HTTPException(status_code=400, detail="Vui lòng nhập tên bài hát")
    base_host = str(request.base_url).rstrip("/")
    result = extract_music(q, base_host=base_host)
    if not result or not result.get("url"):
        raise HTTPException(status_code=404, detail="Không tìm thấy luồng nhạc phù hợp")
    return RedirectResponse(url=result["url"], status_code=302)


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
    if request.query_params.get("token") != ADMIN_KEY:
        raise HTTPException(status_code=403, detail="Unauthorized")
    body = await request.json()
    UPSTREAM_NODE_URL = body.get("url", "").rstrip("/")
    return {"status": "ok", "upstream_url": UPSTREAM_NODE_URL}
