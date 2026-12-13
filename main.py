"""
SERVER HỢP NHẤT THƯƠNG MẠI GIA SƯ AI LUMI — PHÁT TRIỂN BỞI DINHTUANANH (RENDER 24/24):
1. Cầu nối MCP WebSocket chính cho mạch chủ LUMI + Hệ thống Cấp phép Thương mại (Khách gửi Link MCP -> Chờ Admin PIN 150309 phê duyệt -> Kích hoạt).
2. YouTube-First Music Streaming API (/play, /stream_pcm, /stream_mp3) & Đài Radio VOV Trực tuyến (/radio_mp3).
3. Cổng /health tự phục hồi 24/24 cho UptimeRobot.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

try:
    from src.mcp_ws_bridge import BRIDGE_STATUS, MCP_TOOLS, run_mcp_bridge_forever
    from src.music_router import get_cache_size, get_cookie_status, router as music_router
    from src.utility_tools import get_active_alarms_list, get_thpt_exam_countdown
except ModuleNotFoundError:
    from mcp_ws_bridge import BRIDGE_STATUS, MCP_TOOLS, run_mcp_bridge_forever  # type: ignore
    from music_router import get_cache_size, get_cookie_status, router as music_router  # type: ignore
    from utility_tools import get_active_alarms_list, get_thpt_exam_countdown  # type: ignore

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("lumi-commercial-server")

ADMIN_PIN = os.environ.get("ADMIN_PIN", "150309")
REGISTRY_FILE = Path(os.environ.get("MCP_REGISTRY_FILE", "/tmp/lumi_mcp_registry.json" if os.name != "nt" else "lumi_mcp_registry.json"))

_stop_event = asyncio.Event()
_mcp_task: asyncio.Task | None = None

# Lưu danh sách yêu cầu kích hoạt MCP thương mại: request_id -> dict
_mcp_registry: dict[str, dict[str, Any]] = {}
_active_tasks: dict[str, dict[str, Any]] = {}


class McpActivationRequest(BaseModel):
    mcp_url: str
    customer_name: str = "Khách hàng LUMI"
    contact_info: str = ""
    device_name: str = "LUMI S3 Standard"
    student_grade: str = "12"


class AdminMcpAction(BaseModel):
    pin: str
    request_id: str
    action: str  # "approve" | "reject" | "revoke"


def _save_registry() -> None:
    try:
        serializable = {
            rid: {k: v for k, v in item.items()}
            for rid, item in _mcp_registry.items()
        }
        REGISTRY_FILE.write_text(json.dumps(serializable, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:
        logger.warning(f"Không lưu được file registry tạm: {exc}")


def _load_registry_and_resume() -> None:
    if not REGISTRY_FILE.exists():
        return
    try:
        data = json.loads(REGISTRY_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            for rid, item in data.items():
                _mcp_registry[rid] = item
                if item.get("status") == "approved" and item.get("mcp_url"):
                    _start_customer_bridge(rid, item["mcp_url"])
    except Exception as exc:
        logger.warning(f"Không nạp được registry cũ: {exc}")


def _start_customer_bridge(request_id: str, mcp_url: str) -> None:
    existing = _active_tasks.get(request_id)
    if existing and existing.get("task") and not existing["task"].done():
        return
    ev = asyncio.Event()
    task = asyncio.create_task(run_mcp_bridge_forever(ev, endpoint_override=mcp_url))
    _active_tasks[request_id] = {"stop_event": ev, "task": task}
    logger.info(f"[COMMERCIAL MCP] Đã kích hoạt cầu nối cho {request_id}")


def _stop_customer_bridge(request_id: str) -> None:
    existing = _active_tasks.pop(request_id, None)
    if existing:
        ev = existing.get("stop_event")
        t = existing.get("task")
        if ev:
            ev.set()
        if t and not t.done():
            t.cancel()
        logger.info(f"[COMMERCIAL MCP] Đã ngắt cầu nối của {request_id}")


def _ensure_mcp_task_running() -> None:
    global _mcp_task
    if _mcp_task is None or _mcp_task.done():
        logger.info("Khởi chạy luồng nền LUMI Master MCP Bridge...")
        _mcp_task = asyncio.create_task(run_mcp_bridge_forever(_stop_event))


@asynccontextmanager
async def lifespan(app: FastAPI):
    _stop_event.clear()
    _ensure_mcp_task_running()
    _load_registry_and_resume()
    yield
    _stop_event.set()
    if _mcp_task and not _mcp_task.done():
        _mcp_task.cancel()
        try:
            await _mcp_task
        except asyncio.CancelledError:
            pass
    for rid in list(_active_tasks.keys()):
        _stop_customer_bridge(rid)


app = FastAPI(
    title="LUMI — Hệ sinh thái Gia Sư AI THPT (Developed by DinhTuanAnh)",
    description="Backend Thương mại LUMI: Phê duyệt MCP Thiết bị + Gia sư Toán-Lý-Hóa + YouTube Audio & VOV Radio",
    version="2.1.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(music_router)


def _get_active_devices_summary() -> dict[str, int]:
    master_online = 1 if BRIDGE_STATUS.get("connected") else 0
    approved_total = sum(1 for x in _mcp_registry.values() if x.get("status") == "approved")
    customer_running = sum(
        1
        for rid, item in _mcp_registry.items()
        if item.get("status") == "approved"
        and _active_tasks.get(rid)
        and not _active_tasks[rid]["task"].done()
    )
    return {
        "master_online": master_online,
        "approved_customers": approved_total,
        "running_customers": customer_running,
        "total_active_devices": master_online + customer_running,
    }


@app.api_route("/", methods=["GET", "HEAD"])
def home():
    _ensure_mcp_task_running()
    dev_summary = _get_active_devices_summary()
    return {
        "status": "online",
        "brand": "LUMI AI Tutor",
        "developer": "DinhTuanAnh",
        "contact": "https://www.facebook.com/dinht4nh",
        "mcp_bridge": BRIDGE_STATUS,
        "active_devices": dev_summary,
        "cookie_status": get_cookie_status(),
        "registered_tools": [t["name"] for t in MCP_TOOLS],
        "pending_mcp_requests": sum(1 for x in _mcp_registry.values() if x.get("status") == "pending"),
        "approved_mcp_devices": dev_summary["approved_customers"],
        "cached_songs": get_cache_size(),
    }


@app.api_route("/health", methods=["GET", "HEAD"])
def health_check():
    _ensure_mcp_task_running()
    dev_summary = _get_active_devices_summary()
    return {
        "status": "ok",
        "brand": "LUMI",
        "mcp_connected": BRIDGE_STATUS["connected"],
        "active_devices": dev_summary["total_active_devices"],
        "cookie_active": get_cookie_status()["active"],
        "total_tool_calls": BRIDGE_STATUS.get("total_tool_calls", 0),
        "cached_songs": get_cache_size(),
    }


@app.get("/api/alarms")
def api_get_alarms():
    """Cổng đồng bộ danh sách báo thức & đếm ngược thi THPT cho mạch ESP32 và trang quản trị."""
    return {
        "status": "ok",
        "alarms": get_active_alarms_list(),
        "thpt_countdown": get_thpt_exam_countdown(),
    }


@app.post("/api/mcp/request")
async def submit_mcp_activation_request(req: McpActivationRequest):
    """Khách hàng gửi Link MCP -> Chuyển vào hàng đợi PENDING chờ Admin DinhTuanAnh duyệt mới chạy."""
    url = (req.mcp_url or "").strip()
    if not (url.startswith("wss://") or url.startswith("ws://")):
        raise HTTPException(status_code=400, detail="Link MCP phải bắt đầu bằng wss:// hoặc ws://")

    req_id = "LUMI-" + hashlib.md5(url.encode("utf-8")).hexdigest()[:6].upper()
    masked = url[:26] + "..." + url[-8:] if len(url) > 38 else url

    existing = _mcp_registry.get(req_id)
    if existing and existing.get("status") == "approved":
        _start_customer_bridge(req_id, url)
        return {
            "status": "approved",
            "request_id": req_id,
            "message": f"Thiết bị {req_id} đã được Admin phê duyệt và đang hoạt động!",
        }

    _mcp_registry[req_id] = {
        "request_id": req_id,
        "customer_name": (req.customer_name or "Khách hàng LUMI").strip(),
        "contact_info": (req.contact_info or "").strip(),
        "device_name": (req.device_name or "LUMI S3 Standard").strip(),
        "student_grade": (req.student_grade or "12").strip(),
        "mcp_url": url,
        "masked_url": masked,
        "status": "pending",
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    _save_registry()
    logger.info(f"[MCP REQUEST PENDING] {req_id} từ {req.customer_name} chờ Admin phê duyệt")
    return {
        "status": "pending",
        "request_id": req_id,
        "message": (
            f"Đã gửi yêu cầu kích hoạt mã {req_id}! Thiết bị đang ở trạng thái CHỜ DUYỆT. "
            "Sau khi Admin DinhTuanAnh phê duyệt trên trang Quản trị, gói Gia sư LUMI sẽ tự động kích hoạt."
        ),
    }


# Tương thích đường dẫn cũ /api/mcp/connect nhưng chuyển thẳng vào quy trình chờ duyệt thương mại
@app.post("/api/mcp/connect")
async def legacy_connect_redirect(req: McpActivationRequest):
    return await submit_mcp_activation_request(req)


@app.get("/api/mcp/status")
def check_mcp_request_status(request_id: str = Query(..., description="Mã yêu cầu LUMI-XXXXXX")):
    rid = request_id.strip().upper()
    item = _mcp_registry.get(rid)
    if not item:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy mã yêu cầu {rid}")
    return {
        "request_id": rid,
        "customer_name": item.get("customer_name"),
        "device_name": item.get("device_name"),
        "status": item.get("status"),
        "updated_at": item.get("updated_at"),
    }


@app.get("/api/admin/overview")
def admin_overview(pin: str = Query(..., description="Mã PIN 6 chữ số Admin")):
    if pin.strip() != ADMIN_PIN:
        raise HTTPException(status_code=401, detail="Mã PIN Admin không chính xác!")
    _ensure_mcp_task_running()

    requests_list = sorted(
        [
            {
                "request_id": v["request_id"],
                "customer_name": v.get("customer_name", ""),
                "contact_info": v.get("contact_info", ""),
                "device_name": v.get("device_name", ""),
                "student_grade": v.get("student_grade", "12"),
                "masked_url": v.get("masked_url", ""),
                "status": v.get("status", "pending"),
                "created_at": v.get("created_at", ""),
                "updated_at": v.get("updated_at", ""),
                "bridge_running": bool(
                    _active_tasks.get(v["request_id"])
                    and not _active_tasks[v["request_id"]]["task"].done()
                ),
            }
            for v in _mcp_registry.values()
        ],
        key=lambda x: x.get("updated_at", ""),
        reverse=True,
    )

    dev_summary = _get_active_devices_summary()
    return {
        "status": "ok",
        "developer": "DinhTuanAnh",
        "mcp_bridge": BRIDGE_STATUS,
        "active_devices": dev_summary,
        "cookie_status": get_cookie_status(),
        "cached_songs": get_cache_size(),
        "tools": [{"name": t["name"], "description": t["description"][:115]} for t in MCP_TOOLS],
        "master_device": {
            "device_name": "LUMI Master (Mạch chủ DinhTuanAnh)",
            "student_grade": "12",
            "status": "Online" if BRIDGE_STATUS["connected"] else "Reconnecting",
            "connected_at": BRIDGE_STATUS.get("last_connected_at") or "Trực tuyến",
        },
        "requests": requests_list,
    }


@app.post("/api/admin/mcp/action")
async def admin_approve_or_revoke_mcp(body: AdminMcpAction):
    if body.pin.strip() != ADMIN_PIN:
        raise HTTPException(status_code=401, detail="Mã PIN Admin không chính xác!")

    rid = body.request_id.strip().upper()
    item = _mcp_registry.get(rid)
    if not item:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy yêu cầu {rid}")

    act = body.action.strip().lower()
    now_str = time.strftime("%Y-%m-%d %H:%M:%S")
    if act == "approve":
        item["status"] = "approved"
        item["updated_at"] = now_str
        _start_customer_bridge(rid, item["mcp_url"])
        _save_registry()
        return {"status": "ok", "request_id": rid, "new_state": "approved", "message": f"Đã DUYỆT & KÍCH HOẠT thiết bị {rid}!"}
    elif act in ("reject", "revoke"):
        item["status"] = "rejected" if act == "reject" else "revoked"
        item["updated_at"] = now_str
        _stop_customer_bridge(rid)
        _save_registry()
        return {"status": "ok", "request_id": rid, "new_state": item["status"], "message": f"Đã NGẮT / TỪ CHỐI quyền truy cập MCP của {rid}!"}
    elif act == "delete":
        _stop_customer_bridge(rid)
        _mcp_registry.pop(rid, None)
        _save_registry()
        return {"status": "ok", "request_id": rid, "new_state": "deleted", "message": f"Đã xóa yêu cầu {rid}."}
    else:
        raise HTTPException(status_code=400, detail="Hành động không hợp lệ")


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", 8000))
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=False)
