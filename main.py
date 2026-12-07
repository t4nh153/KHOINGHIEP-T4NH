"""
SERVER HỢP NHẤT THƯƠNG HIỆU GIA SƯ AI LUMI CHẠY TRÊN RENDER.COM (24/24 VỚI UPTIMEROBOT):
1. Chạy ngầm Cầu nối MCP WebSocket với Xiaozhi (Gia sư Toán-Lý-Hóa Supabase + Tiện ích).
2. Cho phép Website LUMI (github.io) gửi Link MCP kích hoạt thiết bị mới qua /api/mcp/connect & Admin Dashboard.
3. Cung cấp HTTP Music Streaming API (/play, /stream_pcm, /stream_mp3) ưu tiên YouTube cho mạch ESP32.
4. Cung cấp cổng /health tự phục hồi (Self-Healing) để UptimeRobot ping mỗi 5 phút.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager
from typing import Any

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

try:
    from src.mcp_ws_bridge import BRIDGE_STATUS, MCP_TOOLS, run_mcp_bridge_forever
    from src.music_router import get_cache_size, router as music_router
except ModuleNotFoundError:
    from mcp_ws_bridge import BRIDGE_STATUS, MCP_TOOLS, run_mcp_bridge_forever  # type: ignore
    from music_router import get_cache_size, router as music_router  # type: ignore

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("lumi-server")

_stop_event = asyncio.Event()
_mcp_task: asyncio.Task | None = None
_extra_mcp_clients: dict[str, dict[str, Any]] = {}


class McpLinkRequest(BaseModel):
    mcp_url: str
    device_name: str = "LUMI Student Device"
    student_grade: str = "12"


def _ensure_mcp_task_running() -> None:
    global _mcp_task
    if _mcp_task is None or _mcp_task.done():
        logger.info("Khởi chạy luồng nền LUMI Xiaozhi MCP Bridge...")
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
    for item in _extra_mcp_clients.values():
        t = item.get("task")
        if t and not t.done():
            t.cancel()


app = FastAPI(
    title="LUMI — Gia Sư AI THPT & Cloud Hub",
    description="Backend thương mại LUMI: MCP Gia sư Toán-Lý-Hóa (Supabase RAG) + Web Portal API + YouTube Audio Stream",
    version="2.0.0",
    lifespan=lifespan,
)

# Bật CORS để Website LUMI trên github.io gọi API mượt mà
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Gắn toàn bộ API Nhạc (/play, /stream_pcm, /stream_mp3, /admin/cookie-ui, /admin/upstream)
app.include_router(music_router)


@app.get("/")
def home():
    _ensure_mcp_task_running()
    return {
        "status": "online",
        "brand": "LUMI AI Tutor",
        "service": "LUMI Gia Su THPT + Music API (2-in-1)",
        "mcp_bridge": BRIDGE_STATUS,
        "registered_tools": [t["name"] for t in MCP_TOOLS],
        "extra_connected_devices": len(_extra_mcp_clients),
        "cached_songs": get_cache_size(),
    }


@app.get("/health")
def health_check():
    """Endpoint siêu nhẹ để UptimeRobot và Website LUMI kiểm tra trạng thái 24/24."""
    _ensure_mcp_task_running()
    return {
        "status": "ok",
        "brand": "LUMI",
        "mcp_connected": BRIDGE_STATUS["connected"],
        "total_tool_calls": BRIDGE_STATUS.get("total_tool_calls", 0),
        "extra_devices": len(_extra_mcp_clients),
        "cached_songs": get_cache_size(),
    }


@app.post("/api/mcp/connect")
async def register_mcp_link(req: McpLinkRequest):
    """Nhận Link WebSocket MCP từ Website LUMI (github.io) và kết nối ngay lập tức."""
    url = (req.mcp_url or "").strip()
    if not (url.startswith("wss://") or url.startswith("ws://")):
        raise HTTPException(status_code=400, detail="Link MCP phải bắt đầu bằng wss:// hoặc ws://")

    default_ep = os.getenv("MCP_ENDPOINT", "").strip()
    if url == default_ep:
        _ensure_mcp_task_running()
        return {
            "status": "connected",
            "mode": "primary",
            "message": "Link MCP chính của LUMI đã được kích hoạt sẵn sàng 24/24!",
            "tools_count": len(MCP_TOOLS),
        }

    # Tạo khóa định danh ngắn không lộ toàn bộ token
    masked = url[:28] + "..." + url[-8:] if len(url) > 40 else url
    existing = _extra_mcp_clients.get(url)
    if existing and existing.get("task") and not existing["task"].done():
        return {
            "status": "already_active",
            "device_name": existing["device_name"],
            "masked_url": masked,
            "message": "Thiết bị LUMI này đang kết nối ổn định trên hệ thống!",
            "tools_count": len(MCP_TOOLS),
        }

    ev = asyncio.Event()
    task = asyncio.create_task(run_mcp_bridge_forever(ev, endpoint_override=url))
    _extra_mcp_clients[url] = {
        "device_name": req.device_name,
        "student_grade": req.student_grade,
        "masked_url": masked,
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "stop_event": ev,
        "task": task,
    }
    return {
        "status": "connected",
        "device_name": req.device_name,
        "masked_url": masked,
        "message": f"Đã gắn thành công {len(MCP_TOOLS)} kỹ năng Gia sư LUMI vào Link MCP của bạn!",
        "tools_count": len(MCP_TOOLS),
    }


@app.get("/api/admin/overview")
def admin_overview():
    """Dữ liệu tổng quan cho Bảng điều khiển Admin trên Website LUMI."""
    _ensure_mcp_task_running()
    devices = [
        {
            "device_name": "LUMI Master (Mạch chính THPT)",
            "student_grade": "12",
            "status": "Online" if BRIDGE_STATUS["connected"] else "Reconnecting",
            "connected_at": BRIDGE_STATUS.get("last_connected_at") or "Đang trực tuyến",
        }
    ]
    for info in _extra_mcp_clients.values():
        t = info.get("task")
        devices.append(
            {
                "device_name": info["device_name"],
                "student_grade": info["student_grade"],
                "status": "Online" if (t and not t.done()) else "Stopped",
                "connected_at": info["created_at"],
            }
        )
    return {
        "status": "ok",
        "mcp_bridge": BRIDGE_STATUS,
        "cached_songs": get_cache_size(),
        "tools": [{"name": t["name"], "description": t["description"][:110]} for t in MCP_TOOLS],
        "devices": devices,
    }


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", 8000))
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=False)
