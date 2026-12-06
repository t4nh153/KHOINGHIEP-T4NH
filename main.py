"""
SERVER HỢP NHẤT "2 TRONG 1" CHẠY TRÊN RENDER.COM (24/24 VỚI UPTIMEROBOT):
1. Chạy ngầm Cầu nối MCP WebSocket với Xiaozhi (Gia sư Toán-Lý-Hóa Supabase + Tìm nhạc).
2. Cung cấp HTTP Music Streaming API (/play, /redirect, /stream) cho mạch ESP32 (TienHuyIoT).
3. Cung cấp cổng /health tự phục hồi (Self-Healing) để UptimeRobot ping mỗi 5 phút.
"""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager

from dotenv import load_dotenv
from fastapi import FastAPI

try:
    from src.mcp_ws_bridge import BRIDGE_STATUS, run_mcp_bridge_forever
    from src.music_router import get_cache_size, router as music_router
except ModuleNotFoundError:
    from mcp_ws_bridge import BRIDGE_STATUS, run_mcp_bridge_forever  # type: ignore
    from music_router import get_cache_size, router as music_router  # type: ignore

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("gia-su-server")

_stop_event = asyncio.Event()
_mcp_task: asyncio.Task | None = None


def _ensure_mcp_task_running() -> None:
    global _mcp_task
    if _mcp_task is None or _mcp_task.done():
        logger.info("Khởi chạy luồng nền Xiaozhi MCP Bridge...")
        _mcp_task = asyncio.create_task(run_mcp_bridge_forever(_stop_event))


@asynccontextmanager
async def lifespan(app: FastAPI):
    _stop_event.clear()
    _ensure_mcp_task_running()
    yield
    _stop_event.set()
    if _mcp_task and not _mcp_task.done():
        _mcp_task.cancel()
        try:
            await _mcp_task
        except asyncio.CancelledError:
            pass


app = FastAPI(
    title="Xiaozhi Gia Sư THPT & Music Server",
    description="Backend hợp nhất: MCP Gia sư Toán-Lý-Hóa (Supabase RAG) + Direct Audio Stream cho ESP32",
    version="1.0.0",
    lifespan=lifespan,
)

# Gắn toàn bộ API Nhạc (/play, /redirect, /stream, /admin/upstream)
app.include_router(music_router)


@app.get("/")
def home():
    _ensure_mcp_task_running()
    return {
        "status": "online",
        "service": "Xiaozhi Gia Su THPT + Music API (2-in-1)",
        "mcp_bridge": BRIDGE_STATUS,
        "cached_songs": get_cache_size(),
        "endpoints": {
            "health_uptimerobot": "/health",
            "music_json": "/play?q=ten_bai_hat",
            "music_redirect": "/redirect?q=ten_bai_hat",
            "music_stream": "/stream?m3u8=...",
        },
    }


@app.get("/health")
def health_check():
    """Endpoint siêu nhẹ để UptimeRobot ping mỗi 5 phút giữ thức Render 24/24."""
    _ensure_mcp_task_running()
    return {
        "status": "ok",
        "mcp_connected": BRIDGE_STATUS["connected"],
        "cached_songs": get_cache_size(),
    }


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", 8000))
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=False)
