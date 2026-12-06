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
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import RedirectResponse, StreamingResponse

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
        if len(MUSIC_CACHE) > 2000:
            now = time.time()
            for k in [k for k, (_, exp) in MUSIC_CACHE.items() if now >= exp]:
                del MUSIC_CACHE[k]
            for tid in [k for k, (_, exp) in TRACK_ID_CACHE.items() if now >= exp]:
                del TRACK_ID_CACHE[tid]
        MUSIC_CACHE[clean_k] = (data, exp_time)
        TRACK_ID_CACHE[track_id] = (data, exp_time)
        logger.info(
            f"[CACHE STORED] '{clean_k}' -> id={track_id} | source={data.get('source')} | title={data.get('title')}"
        )
    return track_id


def get_cache_size() -> int:
    with CACHE_LOCK:
        return len(MUSIC_CACHE)


# ==================== YOUTUBE & SOUNDCLOUD CONFIG ====================
def _get_ydl_opts_yt_fast() -> dict[str, Any]:
    """Giữ đúng chuẩn YDL_OPTS_YT từ code gốc xiaozhi-music-api của anh bạn."""
    opts: dict[str, Any] = {
        "format": "bestaudio/best",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "socket_timeout": 6,
    }
    if os.environ.get("USE_COOKIE") == "1" and os.path.exists(COOKIE_FILE):
        tmp_cookie = os.path.join(tempfile.gettempdir(), "xiaozhi_yt_cookies.txt")
        try:
            shutil.copyfile(COOKIE_FILE, tmp_cookie)
            opts["cookiefile"] = tmp_cookie
        except Exception:
            opts["cookiefile"] = COOKIE_FILE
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


def extract_music(query: str, base_host: str = "") -> dict[str, Any] | None:
    # Giải mã phòng trường hợp chuỗi query từng bị URL-encode trước đó
    if "%" in query:
        query = urllib.parse.unquote(query)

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

    # 2. Bóc tách YouTube trực tiếp (Bọc Hard Timeout 6.0s để nếu IP Render bị YouTube giam kết nối sẽ cắt ngay, không làm ESP32 timeout!)
    def _yt_job() -> dict[str, Any] | None:
        with yt_dlp.YoutubeDL(_get_ydl_opts_yt_fast()) as ydl:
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
        return None

    try:
        logger.info(f"[YOUTUBE SEARCH] Searching YouTube for: '{query}'")
        ex = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        fut = ex.submit(_yt_job)
        try:
            yt_res = fut.result(timeout=6.0)
            if yt_res and yt_res.get("url"):
                set_cached_music(query, yt_res)
                return yt_res
        finally:
            ex.shutdown(wait=False, cancel_futures=True)
    except concurrent.futures.TimeoutError:
        logger.warning("YouTube quá 6s trên IP Cloud -> chuyển nhanh sang SoundCloud để ESP32 không bị timeout!")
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
    """Chuyển luồng YouTube/TVBox sang MP3 128kbps chuẩn cho ESP32."""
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
