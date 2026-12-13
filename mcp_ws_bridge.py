"""
Cầu nối MCP (Model Context Protocol) qua WebSocket kết nối trực tiếp với Xiaozhi Cloud.
Tính năng:
- Tự động kết nối lại vĩnh viễn (Auto-Reconnect) khi Render hoặc mạng bị ngắt quãng.
- Chạy các tác vụ tra cứu Supabase & tìm nhạc trên luồng riêng (asyncio.to_thread) -> không bao giờ làm đứt Ping/Pong WebSocket.
- Cung cấp trọn bộ Công cụ Gia sư THPT (Lộ trình + RAG) & Công cụ Hâm nóng Cache Nhạc giải lao.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from typing import Any

import websockets

try:
    from src.music_router import extract_music, fast_prepare_song
    from src.supabase_service import SupabaseTutorService
    from src.utility_tools import (
        get_football_scores,
        get_lottery_results,
        get_thpt_exam_countdown,
        get_vietnam_news,
        get_weather_forecast,
        manage_alarms,
    )
except ModuleNotFoundError:
    from music_router import extract_music, fast_prepare_song  # type: ignore
    from supabase_service import SupabaseTutorService  # type: ignore
    from utility_tools import (  # type: ignore
        get_football_scores,
        get_lottery_results,
        get_thpt_exam_countdown,
        get_vietnam_news,
        get_weather_forecast,
        manage_alarms,
    )

logger = logging.getLogger("xiaozhi-mcp-bridge")

MCP_PROTOCOL_VERSION = "2024-11-05"

# Trạng thái toàn cục để endpoint /health báo cáo cho UptimeRobot & người quản trị
BRIDGE_STATUS: dict[str, Any] = {
    "connected": False,
    "last_connected_at": None,
    "reconnect_count": 0,
    "total_tool_calls": 0,
    "last_error": None,
}

# ============================================================================
# ĐỊNH NGHĨA DANH SÁCH MCP TOOLS CHO XIAOZHI AI
# ============================================================================
MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "lay_ho_so_va_lo_trinh",
        "description": (
            "Lấy hồ sơ học sinh, mục tiêu học tập, phần trăm hoàn thành lộ trình, "
            "chuyên đề đang học hiện tại, bài tiếp theo và các lỗi sai gần nhất cần ôn lại. "
            "LUÔN gọi công cụ này khi bắt đầu buổi học hoặc khi học sinh hỏi 'hôm nay học gì' / 'tiến độ của em'."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "student_id": {
                    "type": "string",
                    "description": "Mã học sinh (mặc định là 'default_student')",
                    "default": "default_student",
                }
            },
        },
    },
    {
        "name": "thiet_lap_lo_trinh_hoc",
        "description": (
            "Thiết lập hoặc đổi lộ trình học tập cá nhân hóa cho học sinh (đổi môn học Toán/Lý/Hóa, "
            "khối lớp 10/11/12, tên học sinh hoặc mục tiêu điểm số)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "student_name": {
                    "type": "string",
                    "description": "Tên của học sinh",
                },
                "grade": {
                    "type": "integer",
                    "enum": [10, 11, 12],
                    "description": "Khối lớp THPT (10, 11 hoặc 12)",
                },
                "subject": {
                    "type": "string",
                    "enum": ["toan", "ly", "hoa"],
                    "description": "Môn học muốn theo lộ trình: 'toan', 'ly', hoặc 'hoa'",
                },
                "target_goal": {
                    "type": "string",
                    "description": "Mục tiêu cụ thể, ví dụ: 'Ôn thi THPT khối A00 đạt 26 điểm'",
                },
            },
            "required": ["grade", "subject", "target_goal"],
        },
    },
    {
        "name": "tra_cuu_kien_thuc_thpt",
        "description": (
            "Tra cứu giáo án, lý thuyết, công thức, phương pháp giải hoặc lấy bài tập Toán - Lý - Hóa THPT "
            "từ kho tài liệu chuẩn trên Supabase. Hãy gọi công cụ này trước khi giảng lý thuyết hoặc khi lấy bài tập đố học sinh."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Câu hỏi hoặc nội dung chuyên đề cần tìm kiếm (ví dụ: 'phản ứng xà phòng hóa ester', 'bài tập con lắc lò xo')",
                },
                "subject": {
                    "type": "string",
                    "enum": ["toan", "ly", "hoa"],
                    "description": "Lọc theo môn học: 'toan', 'ly', hoặc 'hoa'",
                },
                "grade": {
                    "type": "integer",
                    "enum": [10, 11, 12],
                    "description": "Lọc theo khối lớp: 10, 11, hoặc 12",
                },
                "doc_type": {
                    "type": "string",
                    "enum": ["ly_thuyet", "cong_thuc", "phuong_phap", "bai_tap"],
                    "description": "Loại tài liệu muốn lấy (bỏ trống nếu muốn lấy tổng hợp)",
                },
                "difficulty": {
                    "type": "string",
                    "enum": ["nhan_biet", "thong_hieu", "van_dung", "van_dung_cao"],
                    "description": "Độ khó mong muốn (bỏ trống nếu không giới hạn)",
                },
                "keyword": {
                    "type": "string",
                    "description": "Từ khóa quan trọng bắt buộc khớp nếu có (ví dụ: 'NaOH', 'cực trị', 'tích phân')",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "luu_ket_qua_buoi_hoc",
        "description": (
            "Chấm điểm mức độ hiểu bài (thang 0-10) và lưu lại các lỗi sai của học sinh sau khi học xong một mục hoặc giải xong bài tập. "
            "Nếu điểm >= 8, hệ thống tự động đánh dấu hoàn thành bài hiện tại và mở khóa chuyên đề tiếp theo trên lộ trình!"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "subject": {
                    "type": "string",
                    "enum": ["toan", "ly", "hoa"],
                    "description": "Môn vừa học ('toan', 'ly', 'hoa')",
                },
                "topic_code": {
                    "type": "string",
                    "description": "Mã bài học trên lộ trình (ví dụ: 'hoa12_c1_b1')",
                },
                "understanding_score": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 10,
                    "description": "Điểm đánh giá mức độ hiểu bài của học sinh từ 0 đến 10",
                },
                "mistakes_note": {
                    "type": "string",
                    "description": "Ghi chú ngắn gọn lỗi sai học sinh mắc phải để buổi sau nhắc lại (để trống nếu học sinh làm đúng hết)",
                },
                "tutor_summary": {
                    "type": "string",
                    "description": "Nhận xét tóm tắt buổi học",
                },
            },
            "required": ["subject", "topic_code", "understanding_score"],
        },
    },
    {
        "name": "xem_thoi_tiet",
        "description": (
            "Xem thời tiết hiện tại và dự báo hôm nay, ngày mai (nhiệt độ, độ ẩm, khả năng mưa, tốc độ gió) "
            "cho bất kỳ tỉnh, thành phố hoặc địa điểm nào tại Việt Nam và thế giới."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "dia_diem": {
                    "type": "string",
                    "description": "Tên tỉnh/thành phố (ví dụ: 'Hà Nội', 'TP Hồ Chí Minh', 'Đà Nẵng', 'Cần Thơ')",
                }
            },
            "required": ["dia_diem"],
        },
    },
    {
        "name": "doc_bao_tin_tuc",
        "description": (
            "Đọc điểm tin báo chí mới nhất từ 5 tờ báo lớn Việt Nam (VnExpress, Tuổi Trẻ, Thanh Niên, Dân Trí, VietnamNet) "
            "hoặc điểm báo tổng hợp đa nguồn theo chuyên mục (Giáo dục & Tuyển sinh, Khoa học, Công nghệ, Thời sự, Thế giới, Kinh doanh, Thể thao)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "chu_de": {
                    "type": "string",
                    "enum": [
                        "tin_moi",
                        "giao_duc",
                        "khoa_hoc",
                        "cong_nghe",
                        "thoi_su",
                        "the_gioi",
                        "kinh_doanh",
                        "the_thao",
                    ],
                    "description": "Chuyên mục báo cần đọc (mặc định: 'tin_moi')",
                    "default": "tin_moi",
                },
                "nguon_bao": {
                    "type": "string",
                    "enum": [
                        "tong_hop",
                        "vnexpress",
                        "tuoitre",
                        "thanhnien",
                        "dantri",
                        "vietnamnet",
                    ],
                    "description": "Tờ báo muốn đọc (chọn 'tong_hop' để điểm tin kết hợp nhiều báo lớn)",
                    "default": "tong_hop",
                },
                "so_luong": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 8,
                    "description": "Số lượng bản tin muốn điểm qua (mặc định: 5)",
                    "default": 5,
                },
            },
        },
    },
    {
        "name": "tra_cuu_bong_da",
        "description": (
            "Tra cứu tỷ số bóng đá TRỰC TIẾP đang diễn ra (Live), kết quả các trận bóng đá quốc tế vừa đá gần đây (kèm cầu thủ ghi bàn) "
            "và lịch thi đấu sắp tới của Ngoại hạng Anh, Cúp C1 Champions League, Cúp C2, La Liga, Serie A, Bundesliga, Ligue 1, Quốc tế và Việt Nam."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "giai_dau": {
                    "type": "string",
                    "enum": [
                        "tong_hop",
                        "ngoai_hang_anh",
                        "cup_c1",
                        "cup_c2",
                        "la_liga",
                        "serie_a",
                        "bundesliga",
                        "ligue_1",
                        "quoc_te",
                        "viet_nam",
                    ],
                    "description": "Giải đấu cần tra cứu (mặc định: 'tong_hop' lấy tất cả giải lớn Châu Âu)",
                    "default": "tong_hop",
                }
            },
        },
    },
    {
        "name": "tra_cuu_xo_so",
        "description": (
            "Tra cứu kết quả Xổ số kiến thiết mới nhất 3 miền Bắc (XSMB), Trung (XSMT), Nam (XSMN)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "mien": {
                    "type": "string",
                    "enum": ["mien_bac", "mien_trung", "mien_nam"],
                    "description": "Miền cần xem kết quả xổ số: 'mien_bac', 'mien_trung', hoặc 'mien_nam'",
                    "default": "mien_bac",
                }
            },
            "required": ["mien"],
        },
    },
    {
        "name": "chuan_bi_phat_nhac",
        "description": (
            "Tìm và nạp sẵn bài hát trên YOUTUBE vào bộ nhớ đệm trước khi phát để TRÁNH PHÁT NHẦM BÀI. "
            "BẮT BUỘC gọi công cụ này ở lượt đầu tiên khi người dùng yêu cầu mở nhạc, sau đó đọc rõ tên bài hát tìm được để hỏi xác nhận người dùng trước khi gọi self.music.play_song."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "song_query": {
                    "type": "string",
                    "description": "Tên bài hát và tên ca sĩ (nếu có) người dùng yêu cầu, ví dụ: 'Nơi này có anh Sơn Tùng M-TP'",
                }
            },
            "required": ["song_query"],
        },
    },
    {
        "name": "dem_nguoc_thi_thpt",
        "description": (
            "Đếm ngược chính xác số ngày và số tuần còn lại đến kỳ thi Tốt nghiệp THPT Quốc gia "
            "kèm một lời động viên ngắn giàu cảm hứng. Gọi khi học sinh hỏi còn bao nhiêu ngày nữa thi THPT, "
            "chào buổi sáng hoặc cần tiếp thêm động lực học tập."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "ngay_thi": {
                    "type": "string",
                    "description": "Ngày thi tùy chọn định dạng YYYY-MM-DD (bỏ trống để dùng lịch thi THPT mặc định)",
                }
            },
        },
    },
    {
        "name": "quan_ly_bao_thuc",
        "description": (
            "Đặt báo thức, xem danh sách báo thức, xóa/hủy báo thức hoặc đổi kiểu chuông báo thức "
            "(nhẹ nhàng, piano buổi sáng, lofi bình minh, sôi động, chuông cổ điển) theo giờ Việt Nam."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["dat", "xem", "xoa", "chon_chuong"],
                    "description": "'dat' để đặt báo thức mới, 'xem' để xem danh sách, 'xoa' để hủy, 'chon_chuong' để đổi nhạc chuông",
                    "default": "xem",
                },
                "gio": {
                    "type": "string",
                    "description": "Giờ báo thức dạng HH:MM theo định dạng 24h (ví dụ: '06:00', '05:30', '21:15')",
                },
                "nhan": {
                    "type": "string",
                    "description": "Tên/ghi chú báo thức (ví dụ: 'Dậy ôn Hóa', 'Bắt đầu học bài')",
                    "default": "Báo thức học tập LUMI",
                },
                "lap_lai": {
                    "type": "string",
                    "enum": ["mot_lan", "hang_ngay", "t2_t6"],
                    "description": "Chu kỳ lặp lại báo thức",
                    "default": "mot_lan",
                },
                "kieu_chuong": {
                    "type": "string",
                    "enum": ["nhe_nhang", "piano_sang", "lofi_binh_minh", "soi_dong", "chuong_co_dien"],
                    "description": "Kiểu chuông báo thức mong muốn",
                    "default": "piano_sang",
                },
                "alarm_id": {
                    "type": "string",
                    "description": "Mã báo thức cần xóa/đổi chuông (để 'all' nếu muốn xóa hết)",
                },
            },
            "required": ["action"],
        },
    },
    {
        "name": "bat_nhac_tap_trung_study",
        "description": (
            "Chuẩn bị không gian học tập Study With Me kiểu YouTube Pomodoro 25/5 (Lofi Study, Piano & Tiếng mưa, "
            "Tiếng mưa rừng không lời, Nhạc sóng não Alpha) để tập trung sâu hoặc thư giãn 5 phút sau khi hết giờ Pomodoro."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "khong_gian": {
                    "type": "string",
                    "enum": ["lofi_study", "piano_mua", "tieng_mua_rung", "song_nao_alpha"],
                    "description": "Phong cách âm thanh: 'lofi_study', 'piano_mua' (Piano & Tiếng mưa), 'tieng_mua_rung', 'song_nao_alpha'",
                    "default": "piano_mua",
                },
                "so_phut_pomodoro": {
                    "type": "integer",
                    "minimum": 5,
                    "maximum": 120,
                    "description": "Số phút tập trung Pomodoro muốn bật kèm (mặc định 25 phút)",
                    "default": 25,
                },
            },
        },
    },
]


# ============================================================================
# BỘ BIÊN DỊCH KÝ HIỆU TOÁN - LÝ - HÓA SANG VĂN NÓI TỰ NHIÊN TIẾNG VIỆT CHO TTS
# ============================================================================
_SUBSCRIPT_MAP = str.maketrans("₀₁₂₃₄₅₆₇₈₉", "0123456789")

_VN_DIGIT_WORDS = {
    "0": "không", "1": "một", "2": "hai", "3": "ba", "4": "bốn",
    "5": "năm", "6": "sáu", "7": "bảy", "8": "tám", "9": "chín",
    "10": "mười", "11": "mười một", "12": "mười hai", "14": "mười bốn",
    "16": "mười sáu", "17": "mười bảy", "18": "mười tám", "22": "hai mươi hai",
    "31": "ba mươi mốt", "33": "ba mươi ba", "35": "ba mươi lăm",
}

# Các công thức phân tử phổ thông THPT -> văn nói chuẩn tiếng Việt (ưu tiên khớp dài trước)
_CHEM_FORMULA_TO_VOICE: list[tuple[str, str]] = [
    ("C12H22O11", "Cê mười hai, Hát hai mươi hai, Ô mười một"),
    ("CH3COOC2H5", "Cê hát ba, Cê Ô Ô, Cê hai hát năm"),
    ("CH3COOCH3", "Cê hát ba, Cê Ô Ô, Cê hát ba"),
    ("HCOOC2H5", "Hát Cê Ô Ô, Cê hai hát năm"),
    ("HCOOCH3", "Hát Cê Ô Ô, Cê hát ba"),
    ("Al2(SO4)3", "A Lờ hai, Ét Ô bốn ba lần"),
    ("Fe2(SO4)3", "Ép E hai, Ét Ô bốn ba lần"),
    ("Ca(HCO3)2", "Cê A, Hát Cê Ô ba hai lần"),
    ("Ba(HCO3)2", "Bê A, Hát Cê Ô ba hai lần"),
    ("Mg(HCO3)2", "Mờ Gờ, Hát Cê Ô ba hai lần"),
    ("Fe(NO3)3", "Ép E, Nờ Ô ba ba lần"),
    ("Fe(NO3)2", "Ép E, Nờ Ô ba hai lần"),
    ("Cu(NO3)2", "Cê U, Nờ Ô ba hai lần"),
    ("Ca(OH)2", "Cê A, Ô Hát hai lần"),
    ("Ba(OH)2", "Bê A, Ô Hát hai lần"),
    ("Fe(OH)3", "Ép E, Ô Hát ba lần"),
    ("Fe(OH)2", "Ép E, Ô Hát hai lần"),
    ("Al(OH)3", "A Lờ, Ô Hát ba lần"),
    ("Cu(OH)2", "Cê U, Ô Hát hai lần"),
    ("Mg(OH)2", "Mờ Gờ, Ô Hát hai lần"),
    ("Zn(OH)2", "Zét Nờ, Ô Hát hai lần"),
    ("C6H12O6", "Cê sáu, Hát mười hai, Ô sáu"),
    ("C6H10O5", "Cê sáu, Hát mười, Ô năm"),
    ("CH3COOH", "Cê hát ba, Cê Ô Ô Hát"),
    ("CH3CHO", "Cê hát ba, Cê Hát Ô"),
    ("C2H5OH", "Cê hai hát năm Ô Hát"),
    ("CH3OH", "Cê hát ba Ô Hát"),
    ("C6H5OH", "Cê sáu hát năm Ô Hát"),
    ("C6H5NH2", "Cê sáu hát năm Nờ Hát hai"),
    ("CH3NH2", "Cê hát ba Nờ Hát hai"),
    ("NH4NO3", "Nờ Hát bốn Nờ Ô ba"),
    ("NH4Cl", "Nờ Hát bốn Cờ Lo"),
    ("NaHCO3", "Nờ A Hát Cê Ô ba"),
    ("Na2CO3", "Nờ A hai Cê Ô ba"),
    ("Na2SO4", "Nờ A hai Ét Ô bốn"),
    ("K2SO4", "Ca hai Ét Ô bốn"),
    ("KMnO4", "Ca Mờ Nờ Ô bốn"),
    ("K2Cr2O7", "Ca hai Cờ Rờ hai Ô bảy"),
    ("H2SO4", "Hát hai Ét Ô bốn"),
    ("H3PO4", "Hát ba Pê Ô bốn"),
    ("BaSO4", "Bê A Ét Ô bốn"),
    ("CaSO4", "Cê A Ét Ô bốn"),
    ("CuSO4", "Cê U Ét Ô bốn"),
    ("FeSO4", "Ép E Ét Ô bốn"),
    ("ZnSO4", "Zét Nờ Ét Ô bốn"),
    ("MgSO4", "Mờ Gờ Ét Ô bốn"),
    ("CaCO3", "Cê A Cê Ô ba"),
    ("BaCO3", "Bê A Cê Ô ba"),
    ("AgNO3", "A Gờ Nờ Ô ba"),
    ("BaCl2", "Bê A Cờ Lo hai"),
    ("CaCl2", "Cê A Cờ Lo hai"),
    ("MgCl2", "Mờ Gờ Cờ Lo hai"),
    ("ZnCl2", "Zét Nờ Cờ Lo hai"),
    ("CuCl2", "Cê U Cờ Lo hai"),
    ("FeCl3", "Ép E Cờ Lo ba"),
    ("FeCl2", "Ép E Cờ Lo hai"),
    ("AlCl3", "A Lờ Cờ Lo ba"),
    ("Al2O3", "A Lờ hai Ô ba"),
    ("Fe2O3", "Ép E hai Ô ba"),
    ("Fe3O4", "Ép E ba Ô bốn"),
    ("HNO3", "Hát Nờ Ô ba"),
    ("NaOH", "Nờ A Ô Hát"),
    ("NaCl", "Nờ A Cờ Lo"),
    ("AgCl", "A Gờ Cờ Lo"),
    ("C2H4", "Cê hai hát bốn"),
    ("C2H2", "Cê hai hát hai"),
    ("C6H6", "Cê sáu hát sáu"),
    ("HCl", "Hát Cờ Lo"),
    ("KOH", "Ca Ô Hát"),
    ("CaO", "Cê A Ô"),
    ("CuO", "Cê U Ô"),
    ("FeO", "Ép E Ô"),
    ("MgO", "Mờ Gờ Ô"),
    ("ZnO", "Zét Nờ Ô"),
    ("CO2", "Cê Ô hai"),
    ("SO2", "Ét Ô hai"),
    ("NO2", "Nờ Ô hai"),
    ("H2O", "Hát hai Ô"),
    ("NH3", "Nờ Hát ba"),
    ("CH4", "Cê Hát bốn"),
    ("H2S", "Hát hai Ét"),
    ("Cl2", "Cờ Lo hai"),
    ("Br2", "Bờ Rôm hai"),
    ("O2", "Ô hai"),
    ("H2", "Hát hai"),
    ("N2", "Nờ hai"),
]

# Từ điển phiên âm danh pháp Hóa học GDPT 2018 sang cách đọc tự nhiên tiếng Việt cho TTS
_IUPAC_TO_VI_VOICE: list[tuple[str, str]] = [
    ("carboxylic acid", "a-xít các-bô-xy-lích"),
    ("amino acid", "a-mi-nô a-xít"),
    ("ethyl acetate", "ê-tyl a-xê-tát"),
    ("methyl acetate", "mê-tyl a-xê-tát"),
    ("methyl methacrylate", "mê-tyl mê-ta-cri-lát"),
    ("poly(vinyl chloride)", "pô-li vi-nyl cờ-lo-rua"),
    ("polyethylene", "pô-li-ê-ti-len"),
    ("polypropylene", "pô-li-prô-pi-len"),
    ("polystyrene", "pô-li-xti-ren"),
    ("glutamic acid", "a-xít glu-ta-mích"),
    ("acetic acid", "a-xít a-xê-tích"),
    ("formic acid", "a-xít phoóc-mích"),
    ("sulfuric acid", "a-xít sun-fu-rích"),
    ("nitric acid", "a-xít ni-trích"),
    ("hydrochloric acid", "a-xít hi-đrô-cờ-lo-rích"),
    ("carbohydrate", "các-bô-hi-đrát"),
    ("saccharose", "sắc-ca-rô-zơ"),
    ("cellulose", "xen-lu-lô-zơ"),
    ("fructose", "fruc-tô-zơ"),
    ("glucose", "glu-cô-zơ"),
    ("maltose", "man-tô-zơ"),
    ("glycerol", "gli-xê-rôn"),
    ("aldehyde", "an-đê-hít"),
    ("alcohol", "an-côn"),
    ("alkane", "an-kan"),
    ("alkene", "an-ken"),
    ("alkyne", "an-kin"),
    ("ketone", "xê-tôn"),
    ("ester", "ê-xte"),
    ("lipid", "li-pít"),
    ("amine", "a-min"),
    ("peptide", "pép-tít"),
    ("protein", "prô-tê-in"),
    ("polymer", "pô-li-me"),
    ("aniline", "a-ni-lin"),
    ("glycine", "gly-xin"),
    ("alanine", "a-la-nin"),
    ("valine", "va-lin"),
    ("lysine", "ly-zin"),
    ("phenol", "phê-non"),
    ("benzene", "ben-zen"),
    ("toluene", "tô-lu-en"),
    ("styrene", "xti-ren"),
    ("ethanol", "ê-ta-non"),
    ("methanol", "mê-ta-non"),
    ("ethylene", "ê-ti-len"),
    ("acetylene", "a-xê-ti-len"),
    ("methane", "mê-tan"),
    ("ethane", "ê-tan"),
    ("propane", "prô-pan"),
    ("butane", "bu-tan"),
]


def _normalize_stem_for_voice(text: str | None, subject: str | None = None) -> str:
    """Chuyển ký hiệu Toán - Lý - Hóa & danh pháp IUPAC sang văn nói tiếng Việt tự nhiên cho TTS."""
    if not text:
        return ""
    s = text.translate(_SUBSCRIPT_MAP)

    # 1. Phản ứng & liên kết Hóa học (chỉ chạy cho Hóa hoặc tổng hợp; tránh đụng dấu '=' của Toán/Lý)
    if subject in (None, "", "hoa"):
        s = re.sub(r"\s*(?:⇌|⇄|<=>|<->)\s*", " phản ứng thuận nghịch tạo thành ", s)
        s = re.sub(r"\s*(?:→|->|-->)\s*", " tạo thành ", s)
        s = re.sub(r"([A-Za-z0-9\)])≡([A-Za-z\(])", r"\1 nối ba \2", s)
        s = re.sub(r"([A-Za-z0-9\)])=([A-Z\(])", r"\1 nối đôi \2", s)
        s = re.sub(r"((?:CH\d*|C\d*H\d*|COO|OH|NH\d*|CHO|COOH|Cl|Br|NO2|C6H5))-([A-Z])", r"\1, \2", s)
        s = re.sub(r"\bt\s*°", "đun nóng", s, flags=re.IGNORECASE)
        s = s.replace("↓", " kết tủa").replace("↑", " khí bay lên")

        for formula, spoken in _CHEM_FORMULA_TO_VOICE:
            s = re.sub(
                rf"(?<![A-Za-z])(\d*){re.escape(formula)}(?![A-Za-z0-9])",
                lambda m, sp=spoken: (f"{m.group(1)} {sp}" if m.group(1) else sp),
                s,
            )
        for en_term, vi_spoken in _IUPAC_TO_VI_VOICE:
            s = re.sub(rf"\b{re.escape(en_term)}\b", vi_spoken, s, flags=re.IGNORECASE)
    else:
        s = re.sub(r"\s*(?:→|->)\s*", " tiến tới ", s)

    # 3. Ký hiệu Toán học & Vật lý sang văn nói tiếng Việt
    s = s.replace("m/s²", " mét trên giây bình phương").replace("m/s^2", " mét trên giây bình phương")
    s = s.replace("J/(kg·K)", " jun trên ki-lô-gam ken-vin").replace("J/kg.K", " jun trên ki-lô-gam ken-vin")
    s = s.replace("kW·h", " ki-lô-oát giờ").replace("kWh", " ki-lô-oát giờ")
    s = s.replace("°C", " độ C").replace("MeV", " mê-ga ê-léc-trôn vôn")
    s = s.replace("²", " bình phương").replace("³", " lập phương")
    s = s.replace("^2", " bình phương").replace("^3", " lập phương")
    s = s.replace("∛", "căn bậc ba của ").replace("√", "căn bậc hai của ")
    s = s.replace("∫", "tích phân ").replace("∑", "tổng xích-ma ")
    s = s.replace("±", " cộng trừ ").replace("≤", " nhỏ hơn hoặc bằng ").replace("≥", " lớn hơn hoặc bằng ")
    s = s.replace("≠", " khác ").replace("≈", " xấp xỉ ")
    s = s.replace("+∞", " dương vô cùng").replace("-∞", " âm vô cùng").replace("∞", " vô cùng")
    s = s.replace("∈", " thuộc ").replace("∀", " với mọi ").replace("∃", " tồn tại ")
    s = s.replace("⇒", " suy ra ").replace("⇔", " tương đương ")
    s = s.replace("⊥", " vuông góc ").replace("//", " song song ")
    s = s.replace("Δ", " đen-ta ").replace("ω", " ô-mê-ga ").replace("λ", " lam-đa ")
    s = s.replace("φ", " phi ").replace("α", " an-pha ").replace("β", " bê-ta ").replace("γ", " gam-ma ")
    s = s.replace("μ", " mi-crô ").replace("Ω", " ôm").replace("π", " pi ")

    s = re.sub(r"[ \t]{2,}", " ", s)
    return s.strip()


# Backward compatibility alias
_normalize_chemistry_for_voice = _normalize_stem_for_voice


# ============================================================================
# HÀM THỰC THI CÔNG CỤ TRÊN LUỒNG NỀN (THREAD-SAFE)
# ============================================================================
def _execute_tool_sync(name: str, args: dict[str, Any]) -> str:
    if name == "xem_thoi_tiet":
        res = get_weather_forecast(str(args.get("dia_diem") or "Hà Nội"))
        return json.dumps(res, ensure_ascii=False)

    if name == "doc_bao_tin_tuc":
        res = get_vietnam_news(
            category=str(args.get("chu_de") or "tin_moi"),
            source=str(args.get("nguon_bao") or "tong_hop"),
            limit=int(args.get("so_luong") or 5),
        )
        return json.dumps(res, ensure_ascii=False)

    if name == "tra_cuu_bong_da":
        res = get_football_scores(str(args.get("giai_dau") or "tong_hop"))
        return json.dumps(res, ensure_ascii=False)

    if name == "tra_cuu_xo_so":
        res = get_lottery_results(str(args.get("mien") or "mien_bac"))
        return json.dumps(res, ensure_ascii=False)

    if name == "dem_nguoc_thi_thpt":
        res = get_thpt_exam_countdown(args.get("ngay_thi"))
        return json.dumps(res, ensure_ascii=False)

    if name == "quan_ly_bao_thuc":
        res = manage_alarms(
            action=str(args.get("action") or "xem"),
            gio=str(args.get("gio") or ""),
            nhan=str(args.get("nhan") or "Báo thức học tập LUMI"),
            lap_lai=str(args.get("lap_lai") or "mot_lan"),
            kieu_chuong=str(args.get("kieu_chuong") or "piano_sang"),
            alarm_id=str(args.get("alarm_id") or ""),
        )
        return json.dumps(res, ensure_ascii=False)

    if name == "bat_nhac_tap_trung_study":
        style = str(args.get("khong_gian") or "piano_mua").strip().lower()
        mins = int(args.get("so_phut_pomodoro") or 25)
        presets = {
            "lofi_study": ("Lofi Chill Study 25/5 Pomodoro", "lofi chill study music 25/5 pomodoro", "lofi_study"),
            "piano_mua": ("Piano & Tiếng Mưa Tập Trung Sâu (Study With Me)", "pomodoro 25/5 piano va tieng mua study with me", "piano_study"),
            "tieng_mua_rung": ("Tiếng Mưa Rơi & Thiên Nhiên Không Lời", "rain sounds for studying deep focus no music", "rain_focus"),
            "song_nao_alpha": ("Nhạc Sóng Não Alpha Tăng Tập Trung Ghi Nhớ", "nhac song nao alpha tang tap trung ghi nho hoc tap", "alpha_focus"),
        }
        label, yt_query, radio_code = presets.get(style, presets["piano_mua"])
        base_url = os.environ.get("PUBLIC_BASE_URL", "https://khoinghiep-t4nh.onrender.com").rstrip("/")
        prepared = fast_prepare_song(yt_query, base_host=base_url)
        return json.dumps(
            {
                "status": "ready",
                "style": style,
                "label": label,
                "pomodoro_minutes": mins,
                "recommended_radio_station": radio_code,
                "prepared_youtube_title": prepared.get("title") if prepared else None,
                "instruction": (
                    f"Đã chuẩn bị không gian học tập '{label}'. "
                    f"Hãy gọi self.pomodoro.start(minutes={mins}, subject='Tập trung {label}') để bật đồng hồ Pomodoro trên màn hình, "
                    f"và gợi ý học sinh: muốn phát ngay đài '{radio_code}' (self.radio.play_station) để học cùng nhạc nền, "
                    "hay chờ hết 25 phút tập trung rồi mới bật nhạc Lofi thư giãn 5 phút!"
                ),
            },
            ensure_ascii=False,
        )

    if name in ("chuan_bi_phat_nhac", "tim_nhac_thu_gian"):
        song_q = str(args.get("song_query") or "lofi chill study").strip()
        base_url = os.environ.get("PUBLIC_BASE_URL", "https://khoinghiep-t4nh.onrender.com").rstrip("/")
        res = fast_prepare_song(song_q, base_host=base_url)
        if not res:
            return json.dumps(
                {"status": "not_found", "message": f"Chưa tìm thấy bài hát '{song_q}' trên YouTube. Hãy hỏi lại tên bài hát chính xác hơn."},
                ensure_ascii=False,
            )
        return json.dumps(
            {
                "status": "prepared_awaiting_confirmation",
                "matched_query": song_q,
                "title": res.get("title"),
                "duration_sec": res.get("duration"),
                "source": res.get("source"),
                "instruction": (
                    f"ĐÃ TÌM VÀ CHUẨN BỊ XONG BÀI '{res.get('title')}' (nguồn: {res.get('source')}). "
                    "TUYỆT ĐỐI CHƯA GỌI self.music.play_song Ở LƯỢT NÀY! Hãy hỏi lại người dùng: "
                    f"'Mình đã chuẩn bị bài {res.get('title')}, bạn xác nhận muốn LUMI phát bài này nhé?'. "
                    "Chỉ khi người dùng đồng ý ở lượt kế tiếp mới gọi self.music.play_song!"
                ),
            },
            ensure_ascii=False,
        )

    # Các công cụ Gia sư kết nối Supabase
    svc = SupabaseTutorService()
    try:
        if name == "lay_ho_so_va_lo_trinh":
            student_id = str(args.get("student_id") or "default_student")
            data = svc.get_tutor_context(student_id)
            return json.dumps(data, ensure_ascii=False)

        if name == "thiet_lap_lo_trinh_hoc":
            profile = svc.setup_student_roadmap(
                student_id=str(args.get("student_id") or "default_student"),
                student_name=str(args.get("student_name") or "Bạn học sinh"),
                grade=int(args.get("grade") or 12),
                active_subject=str(args.get("subject") or "toan"),
                target_goal=str(args.get("target_goal") or "Ôn thi THPT"),
            )
            ctx = svc.get_tutor_context(profile["student_id"])
            return json.dumps(
                {
                    "message": "Đã thiết lập lộ trình học tập thành công!",
                    "current_topic": ctx["current_topic"],
                    "next_topic": ctx["next_topic"],
                },
                ensure_ascii=False,
            )

        if name == "tra_cuu_kien_thuc_thpt":
            results = svc.search_knowledge(
                query=str(args["query"]),
                subject=args.get("subject"),
                grade=int(args["grade"]) if args.get("grade") else None,
                doc_type=args.get("doc_type"),
                difficulty=args.get("difficulty"),
                keyword=args.get("keyword"),
                limit=4,
            )
            if not results:
                return json.dumps(
                    {
                        "found": 0,
                        "note": "Chưa tìm thấy đoạn giáo án khớp hoàn toàn trong kho riêng. Hãy dùng kiến thức chuẩn THPT GDPT 2018 của bạn để giảng giải gợi mở cho học sinh.",
                    },
                    ensure_ascii=False,
                )
            # Làm gọn & phiên âm tự động toàn bộ ký hiệu Toán - Lý - Hóa để TTS đọc tự nhiên
            subj = args.get("subject")
            compact = [
                {
                    "title": r.get("title"),
                    "chapter": r.get("chapter"),
                    "doc_type": r.get("doc_type"),
                    "difficulty": r.get("difficulty"),
                    "voice_summary": _normalize_stem_for_voice(r.get("voice_summary"), subject=subj),
                    "content": _normalize_stem_for_voice(r.get("content"), subject=subj),
                }
                for r in results
            ]
            payload: dict[str, Any] = {
                "found": len(compact),
                "items": compact,
                "voice_instruction": (
                    "Đọc toàn bộ công thức Toán - Lý - Hóa bằng văn nói tiếng Việt tự nhiên như giáo viên "
                    "(nối đôi, nối ba, tạo thành, kết tủa, bình phương, căn bậc hai, ô-mê-ga, lam-đa...). "
                    "Màn hình LUMI sẽ tự động chuyển ngược lại thành công thức sách giáo khoa!"
                ),
            }
            return json.dumps(payload, ensure_ascii=False)

        if name == "luu_ket_qua_buoi_hoc":
            out = svc.record_study_session(
                student_id=str(args.get("student_id") or "default_student"),
                subject=str(args["subject"]),
                topic_code=str(args["topic_code"]),
                understanding_score=int(args["understanding_score"]),
                mistakes_note=str(args.get("mistakes_note") or ""),
                tutor_summary=str(args.get("tutor_summary") or ""),
            )
            return json.dumps(out, ensure_ascii=False)

        return json.dumps({"error": f"Không nhận diện được công cụ: {name}"}, ensure_ascii=False)
    finally:
        svc.close()


# ============================================================================
# XỬ LÝ BẢN TIN JSON-RPC 2.0 QUA WEBSOCKET XIAOZHI
# ============================================================================
async def _handle_rpc_message(raw_msg: str) -> str | None:
    try:
        msg = json.loads(raw_msg)
    except json.JSONDecodeError:
        return None

    method = msg.get("method")
    msg_id = msg.get("id")

    # Notification (không có id -> không cần trả lời)
    if msg_id is None:
        return None

    if method == "initialize":
        return json.dumps(
            {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {
                        "name": "gia-su-thpt-xiaozhi-mcp",
                        "version": "1.0.0",
                    },
                },
            },
            ensure_ascii=False,
        )

    if method == "ping":
        return json.dumps({"jsonrpc": "2.0", "id": msg_id, "result": {}})

    if method == "tools/list":
        return json.dumps(
            {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": MCP_TOOLS}},
            ensure_ascii=False,
        )

    if method == "tools/call":
        params = msg.get("params") or {}
        tool_name = params.get("name", "")
        tool_args = params.get("arguments") or {}
        BRIDGE_STATUS["total_tool_calls"] += 1
        logger.info(f"[MCP CALL] Tool={tool_name} | Args={tool_args}")

        try:
            text_result = await asyncio.wait_for(
                asyncio.to_thread(_execute_tool_sync, tool_name, tool_args),
                timeout=6.5,
            )
            is_err = False
        except asyncio.TimeoutError:
            logger.warning(f"Tool {tool_name} quá 6.5s -> trả fallback nhanh chống đơ Bot!")
            text_result = json.dumps(
                {
                    "status": "timeout_fallback",
                    "note": "Kết nối dữ liệu đang bận nhẹ, hãy trả lời ngắn gọn dựa trên kiến thức chuẩn GDPT 2018 của LUMI để không làm học sinh chờ.",
                },
                ensure_ascii=False,
            )
            is_err = False
        except Exception as exc:
            logger.exception(f"Lỗi khi thực thi tool {tool_name}")
            text_result = json.dumps({"error": str(exc)}, ensure_ascii=False)
            is_err = True

        return json.dumps(
            {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": text_result}],
                    "isError": is_err,
                },
            },
            ensure_ascii=False,
        )

    # Các method khác (resources/list, prompts/list...) trả mảng rỗng hợp lệ
    if method == "resources/list":
        return json.dumps({"jsonrpc": "2.0", "id": msg_id, "result": {"resources": []}})
    if method == "prompts/list":
        return json.dumps({"jsonrpc": "2.0", "id": msg_id, "result": {"prompts": []}})

    return json.dumps(
        {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }
    )


async def run_mcp_bridge_forever(stop_event: asyncio.Event, endpoint_override: str | None = None) -> None:
    """Vòng lặp bất tử giữ kết nối WebSocket với Xiaozhi 24/24."""
    backoff = 2
    while not stop_event.is_set():
        endpoint = (endpoint_override or os.getenv("MCP_ENDPOINT", "")).strip()
        if not endpoint or "..." in endpoint:
            BRIDGE_STATUS["connected"] = False
            BRIDGE_STATUS["last_error"] = "Chưa cấu hình MCP_ENDPOINT hợp lệ"
            await asyncio.sleep(10)
            continue

        try:
            logger.info("Đang kết nối WebSocket tới Xiaozhi MCP Endpoint...")
            async with websockets.connect(
                endpoint,
                ping_interval=20,
                ping_timeout=20,
                close_timeout=5,
            ) as ws:
                BRIDGE_STATUS["connected"] = True
                BRIDGE_STATUS["last_connected_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                BRIDGE_STATUS["last_error"] = None
                backoff = 2
                logger.info("=== ĐÃ KẾT NỐI XIAOZHI MCP THÀNH CÔNG! SẴN SÀNG PHỤC VỤ 24/24 ===")

                async for raw_message in ws:
                    if stop_event.is_set():
                        break
                    if isinstance(raw_message, bytes):
                        raw_message = raw_message.decode("utf-8", errors="ignore")
                    reply = await _handle_rpc_message(raw_message)
                    if reply:
                        await ws.send(reply)

        except asyncio.CancelledError:
            break
        except Exception as exc:
            BRIDGE_STATUS["connected"] = False
            BRIDGE_STATUS["reconnect_count"] += 1
            BRIDGE_STATUS["last_error"] = str(exc)
            logger.warning(f"Mất kết nối MCP ({exc}). Tự động kết nối lại sau {backoff}s...")
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=backoff)
            except asyncio.TimeoutError:
                pass
            backoff = min(backoff * 2, 30)

    BRIDGE_STATUS["connected"] = False
