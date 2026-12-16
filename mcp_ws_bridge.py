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
from pathlib import Path
from typing import Any

import websockets

try:
    from src.music_router import extract_music, fast_prepare_song
    from src.supabase_service import SupabaseTutorService
    from src.utility_tools import (
        get_career_guidance,
        get_football_scores,
        get_lottery_results,
        get_thpt_exam_countdown,
        get_vietnam_calendar,
        get_vietnam_news,
        get_weather_forecast,
        lookup_literature_or_english,
        manage_alarms,
        play_millionaire_quiz,
    )
except ModuleNotFoundError:
    from music_router import extract_music, fast_prepare_song  # type: ignore
    from supabase_service import SupabaseTutorService  # type: ignore
    from utility_tools import (  # type: ignore
        get_career_guidance,
        get_football_scores,
        get_lottery_results,
        get_thpt_exam_countdown,
        get_vietnam_calendar,
        get_vietnam_news,
        get_weather_forecast,
        lookup_literature_or_english,
        manage_alarms,
        play_millionaire_quiz,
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
    {
        "name": "tu_van_huong_nghiep_thpt",
        "description": (
            "Tư vấn hướng nghiệp chuyên sâu và tra cứu điểm chuẩn đại học thật của 295 trường toàn quốc "
            "(đầy đủ phương thức: Điểm thi THPT, ĐGNL HSA ĐHQG HN, ĐGTD TSA Bách khoa HN, ĐGNL V-ACT, Học bạ, Kết hợp). "
            "Hỗ trợ chọn khối thi, phân tích triển vọng ngành nghề, tra điểm chuẩn từng trường cụ thể "
            "hoặc chia 3 nhóm nguyện vọng (Thử sức / Vừa sức / An toàn) theo điểm mục tiêu."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "to_hop": {
                    "type": "string",
                    "description": "Khối/tổ hợp muốn hỏi nếu có (ví dụ: 'A00', 'A01', 'B00', 'D01', 'C00', 'D07')",
                },
                "so_thich": {
                    "type": "string",
                    "description": "Ngành học, sở thích hoặc định hướng nghề nghiệp (ví dụ: 'Công nghệ thông tin', 'Trí tuệ nhân tạo', 'Y khoa', 'Tự động hóa', 'Kinh tế')",
                },
                "muc_tieu_diem": {
                    "type": "string",
                    "description": "Mục tiêu điểm số theo thang tương ứng (ví dụ: '25 điểm THPT', '95 điểm HSA', '65 điểm TSA', '850 điểm V-ACT')",
                },
                "phuong_thuc": {
                    "type": "string",
                    "description": "Phương thức xét tuyển muốn tra cứu: 'thpt', 'hsa', 'tsa', 'vact', 'hoc_ba', 'ket_hop', hoặc 'tat_ca'",
                },
                "truong": {
                    "type": "string",
                    "description": "Tên hoặc mã trường Đại học cụ thể muốn tra điểm chuẩn (ví dụ: 'Bách khoa Hà Nội', 'Công nghiệp Hà Nội', 'Kinh tế Quốc dân', 'DCN', 'BKA')",
                },
            },
        },
    },
    {
        "name": "tro_choi_ai_la_trieu_phu",
        "description": (
            "Chơi trò chơi đố vui 'Ai là triệu phú' phiên bản ôn thi THPT (Toán, Lý, Hóa, Sử-Địa, Văn-Anh) "
            "có chấm điểm và giải thích ngắn gọn."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["bat_dau", "cau_tiep", "tra_loi"],
                    "description": "'bat_dau' mở lượt chơi mới, 'cau_tiep' lấy câu tiếp theo, 'tra_loi' chấm đáp án học sinh chọn",
                    "default": "bat_dau",
                },
                "mon_hoc": {
                    "type": "string",
                    "enum": ["tong_hop", "toan", "ly", "hoa", "su_dia", "van_anh"],
                    "description": "Môn muốn chơi (mặc định 'tong_hop')",
                    "default": "tong_hop",
                },
                "dap_an": {
                    "type": "string",
                    "description": "Đáp án học sinh chọn ('A', 'B', 'C' hoặc 'D') khi action='tra_loi'",
                },
            },
            "required": ["action"],
        },
    },
    {
        "name": "xem_lich_van_nien",
        "description": (
            "Xem Lịch vạn niên Việt Nam: ngày Dương lịch, quy đổi chính xác sang ngày tháng năm Âm lịch (Can Chi) "
            "và kiểm tra ngày lễ, ngày kỷ niệm lịch sử Việt Nam."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "ngay_duong": {
                    "type": "string",
                    "description": "Ngày Dương lịch muốn tra định dạng YYYY-MM-DD (bỏ trống để xem hôm nay)",
                }
            },
        },
    },
    {
        "name": "tra_cuu_van_anh_thpt",
        "description": (
            "Tóm tắt nội dung & nghệ thuật các tác phẩm Ngữ văn THPT trọng tâm (Tây Tiến, Việt Bắc, Đất Nước, Sóng, Vợ nhặt...) "
            "hoặc tra từ điển Tiếng Anh học thuật (phát âm, từ loại, nghĩa và ví dụ thi THPT)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "loai": {
                    "type": "string",
                    "enum": ["ngu_van", "tieng_anh"],
                    "description": "'ngu_van' để tóm tắt tác phẩm Ngữ văn; 'tieng_anh' để tra từ điển Tiếng Anh",
                    "default": "ngu_van",
                },
                "tu_khoa": {
                    "type": "string",
                    "description": "Tên tác phẩm Ngữ văn (ví dụ: 'Tây Tiến', 'Vợ nhặt') hoặc từ Tiếng Anh cần tra (ví dụ: 'sustainable')",
                },
            },
            "required": ["loai", "tu_khoa"],
        },
    },
]


# ============================================================================
# BỘ BIÊN DỊCH TỔNG QUÁT MỌI CÔNG THỨC HÓA - TOÁN - LÝ SANG VĂN NÓI TIẾNG VIỆT
# ============================================================================
_SUBSCRIPT_MAP = str.maketrans("₀₁₂₃₄₅₆₇₈₉", "0123456789")

# Toàn bộ nguyên tố phổ thông THPT + ký hiệu gốc hữu cơ R -> phát âm tiếng Việt tự nhiên
_ELEMENT_TO_VOICE: dict[str, str] = {
    # 2 ký tự (khớp ưu tiên trước)
    "Na": "Nờ A", "Mg": "Mờ Gờ", "Al": "A Lờ", "Si": "Ét I", "Cl": "Cờ Lo",
    "Ca": "Cê A", "Cr": "Cờ Rờ", "Mn": "Mờ Nờ", "Fe": "Ép E", "Cu": "Cê U",
    "Zn": "Zét Nờ", "Br": "Bờ Rôm", "Ag": "A Gờ", "Ba": "Bê A", "Pb": "Pê Bê",
    "Hg": "Hát Gờ", "Au": "A U", "Li": "Lờ I", "Be": "Bê E", "Ne": "Nờ E",
    "Ar": "A Rờ", "Ni": "Nờ I", "Sn": "Ét Nờ", "Pt": "Pê Tê", "He": "Hê Li",
    "Co": "Cô Ban", "As": "A Sen", "Sr": "Ét Rờ", "Cs": "Xê Si", "Ra": "Ra Đi",
    # 1 ký tự
    "H": "Hát", "C": "Cê", "N": "Nờ", "O": "Ô", "S": "Ét", "P": "Pê",
    "F": "Ép", "I": "I", "K": "Ca", "B": "Bê", "R": "Rờ",
}

_TWO_CHAR_ELS = {k for k in _ELEMENT_TO_VOICE if len(k) == 2}
_ONE_CHAR_ELS = {k for k in _ELEMENT_TO_VOICE if len(k) == 1}
# Từ ngắn tiếng Anh/Việt dễ trùng ký hiệu 2 nguyên tố -> bỏ qua nếu đứng độc lập không có số/dấu
_COMMON_NON_CHEM_WORDS = {
    "In", "No", "As", "He", "Co", "Ca", "Ba", "Be", "Bi", "La", "Ra", "Ta", "Na",
    "Ho", "Bo", "Po", "So", "To", "Do", "Go", "On", "Of", "Or", "If", "Is", "It",
    "An", "Am", "At", "By", "My", "We", "Me", "Us", "Up", "OK", "AI", "PC", "TV",
    "VN", "US", "UK", "CH", "NH", "PH", "OH", "CO", "NO", "SO", "SI", "AC", "DC",
    "THPT", "GDPT", "LUMI", "HTML", "HTTP", "HTTPS", "JSON", "WIFI", "MQTT", "USB",
    "IPS", "LCD", "LED", "CPU", "RAM", "ROM", "NVS", "API", "RAG", "MCP", "TTS",
    "PIN", "URL", "VOV", "BBC", "MP3", "AAC", "WAV", "PDF", "STL", "CAD", "PLA",
}


def _num_to_vn(n_str: str) -> str:
    """Chuyển số nguyên dương (1..99) sang chữ đọc tiếng Việt tự nhiên."""
    try:
        n = int(n_str)
    except ValueError:
        return n_str
    ones = ["không", "một", "hai", "ba", "bốn", "năm", "sáu", "bảy", "tám", "chín"]
    if n < 10:
        return ones[n]
    if n < 20:
        u = n % 10
        if u == 0:
            return "mười"
        if u == 5:
            return "mười lăm"
        return f"mười {ones[u]}"
    if n < 100:
        t, u = divmod(n, 10)
        if u == 0:
            return f"{ones[t]} mươi"
        if u == 1:
            return f"{ones[t]} mươi mốt"
        if u == 5:
            return f"{ones[t]} mươi lăm"
        return f"{ones[t]} mươi {ones[u]}"
    return n_str


def _parse_single_chem_segment(seg: str) -> list[str] | None:
    """Phân tích 1 phân đoạn công thức hóa học (có thể chứa ngoặc, chỉ số, dấu phẩy R') -> danh sách âm đọc."""
    i = 0
    n = len(seg)
    parts: list[str] = []
    el_count = 0
    has_digit_or_paren = False

    while i < n:
        ch = seg[i]
        if ch == "(":
            # Tìm ngoặc đóng khớp
            depth = 1
            j = i + 1
            while j < n and depth > 0:
                if seg[j] == "(":
                    depth += 1
                elif seg[j] == ")":
                    depth -= 1
                j += 1
            if depth != 0:
                return None
            inner = seg[i + 1 : j - 1]
            inner_parts = _parse_single_chem_segment(inner)
            if not inner_parts:
                return None
            # Kiểm tra chỉ số ngay sau ngoặc đóng, vd (SO4)3 -> "... ba lần"
            k = j
            while k < n and seg[k].isdigit():
                k += 1
            mult = seg[j:k]
            group_text = " ".join(inner_parts)
            if mult:
                parts.append(f"{group_text} {_num_to_vn(mult)} lần")
                has_digit_or_paren = True
            else:
                parts.append(group_text)
            el_count += 2
            has_digit_or_paren = True
            i = k
            continue

        if ch == "'":
            if not parts:
                return None
            parts[-1] = parts[-1] + " phẩy"
            has_digit_or_paren = True
            i += 1
            continue

        # Khớp nguyên tố 2 ký tự trước
        if i + 1 < n and seg[i : i + 2] in _TWO_CHAR_ELS:
            el = seg[i : i + 2]
            i += 2
        elif ch in _ONE_CHAR_ELS:
            el = ch
            i += 1
        else:
            return None

        el_count += 1
        j = i
        while j < n and seg[j].isdigit():
            j += 1
        num = seg[i:j]
        i = j
        if num:
            has_digit_or_paren = True
            parts.append(f"{_ELEMENT_TO_VOICE[el]} {_num_to_vn(num)}")
        else:
            parts.append(_ELEMENT_TO_VOICE[el])

    if el_count == 0:
        return None
    if not has_digit_or_paren and el_count < 2:
        return None
    return parts


def _speak_any_chem_formula(token: str) -> str | None:
    """Chuyển BẤT KỲ công thức vô cơ/hữu cơ nào (kể cả có hệ số đầu, nối đơn/đôi/ba, ngoặc) sang văn nói."""
    if not token or token in _COMMON_NON_CHEM_WORDS:
        return None
    # Tách hệ số đứng đầu (vd: 2HCl -> coef="2", body="HCl")
    m = re.match(r"^(\d*)(.+)$", token)
    if not m:
        return None
    coef, body = m.group(1), m.group(2)
    if body in _COMMON_NON_CHEM_WORDS:
        return None
    # Bỏ qua nếu toàn chữ hoa dài giống từ viết tắt không có số/ngoặc/nối (vd: CO, NO đã chặn; tránh đụng từ lạ)
    if len(body) <= 2 and body.isalpha() and not coef:
        # Chỉ nhận 1 số công thức 2 chữ quen thuộc không trùng từ phổ thông
        if body not in ("HF", "HI", "KF", "KI"):
            return None

    # Tách theo dấu liên kết hóa học: =, ≡, -
    raw_pieces = re.split(r"([=≡\-])", body)
    if len(raw_pieces) == 1:
        # Không có dấu liên kết -> parse nguyên khối
        parsed = _parse_single_chem_segment(body)
        if not parsed:
            return None
        spoken = " ".join(parsed)
    else:
        spoken_chunks: list[str] = []
        for piece in raw_pieces:
            if piece == "=":
                spoken_chunks.append("nối đôi")
            elif piece == "≡":
                spoken_chunks.append("nối ba")
            elif piece == "-":
                spoken_chunks.append(",")
            else:
                if not piece:
                    return None
                parsed = _parse_single_chem_segment(piece)
                if not parsed:
                    return None
                spoken_chunks.append(" ".join(parsed))
        spoken = " ".join(spoken_chunks).replace(" , ", ", ")

    return f"{coef} {spoken}".strip() if coef else spoken


# Từ điển phiên âm danh pháp Hóa học GDPT 2018 sang cách đọc tự nhiên tiếng Việt cho TTS
_IUPAC_TO_VI_VOICE: list[tuple[str, str]] = [
    ("carboxylic acid", "a-xít các-bô-xy-lích"),
    ("axit carboxylic", "a-xít các-bô-xy-lích"),
    ("carboxylic", "các-bô-xy-lích"),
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
    ("stearin", "xti-a-rin"),
    ("palmitin", "pan-mi-tin"),
    ("olein", "ô-lê-in"),
]

_CHEM_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9À-ỹ])(\d*[A-Z\(][A-Za-z0-9\(\)'=≡\-]{1,40})(?![A-Za-z0-9À-ỹ])")

# Nạp toàn bộ 257 công thức -> Tên quốc tế IUPAC từ bảng danh pháp chuẩn THPT GDPT 2018
_FORMULA_TO_IUPAC: dict[str, str] = {}
for _cand_iupac in (
    Path(__file__).resolve().parent / "iupac_table.json",
    Path(__file__).resolve().parent.parent / "src" / "iupac_table.json",
):
    if _cand_iupac.exists():
        try:
            _loaded = json.loads(_cand_iupac.read_text(encoding="utf-8"))
            if isinstance(_loaded.get("formula_to_iupac"), dict):
                _FORMULA_TO_IUPAC = _loaded["formula_to_iupac"]
                break
        except Exception:
            pass


def _normalize_stem_for_voice(text: str | None, subject: str | None = None) -> str:
    """Chuyển công thức Hóa học sang TÊN QUỐC TẾ IUPAC (257 chất GDPT 2018 + fallback tổng quát)
    và chuyển ký hiệu Toán - Lý sang văn nói tự nhiên cho loa TTS.
    (Màn hình ESP32 sẽ tự động ánh xạ ngược Tên quốc tế -> Công thức phân tử Kiểu A!)
    """
    if not text:
        return ""
    s = text.translate(_SUBSCRIPT_MAP)

    # 1. Phản ứng & công thức Hóa học -> Ưu tiên đổi sang TÊN QUỐC TẾ IUPAC chuẩn GDPT 2018
    if subject in (None, "", "hoa"):
        s = re.sub(r"\s*(?:⇌|⇄|<=>|<->)\s*", " phản ứng thuận nghịch tạo thành ", s)
        s = re.sub(r"\s*(?:→|->|-->)\s*", " tạo thành ", s)
        s = re.sub(r"\bt\s*°", "đun nóng", s, flags=re.IGNORECASE)
        s = s.replace("↓", " kết tủa").replace("↑", " khí bay lên")

        def _replace_chem_tok(m: re.Match) -> str:
            tok = m.group(1)
            trail = ""
            while tok.endswith("-"):
                tok = tok[:-1]
                trail += "-"
            # Tách hệ số đứng đầu (vd: 2HCl -> coef="2", body="HCl")
            mc = re.match(r"^(\d*)(.+)$", tok)
            if mc:
                coef, body = mc.group(1), mc.group(2)
                # Ưu tiên khớp chính xác trong bảng 257 chất quốc tế GDPT 2018
                iupac = _FORMULA_TO_IUPAC.get(body) or _FORMULA_TO_IUPAC.get(body.replace("-", ""))
                if iupac:
                    return (f"{coef} {iupac}" if coef else iupac) + trail
            # Fallback cho công thức ngoài bảng 257 chất
            spoken = _speak_any_chem_formula(tok)
            return (spoken + trail) if spoken else m.group(0)

        s = _CHEM_TOKEN_RE.sub(_replace_chem_tok, s)
    else:
        s = re.sub(r"\s*(?:→|->)\s*", " tiến tới ", s)

    # 2. Ký hiệu Toán học, Hàm số & Đơn vị Vật lý sang văn nói tiếng Việt tự nhiên (để loa đọc mượt & LCD đổi lại chuẩn SGK)
    # 2a. Đơn vị phức hợp & tiền tố SI (dài trước ngắn sau)
    _unit_repls = [
        ("J/(kg·K)", " jun trên ki-lô-gam ken-vin"),
        ("J/(kg.K)", " jun trên ki-lô-gam ken-vin"),
        ("J/kg.K", " jun trên ki-lô-gam ken-vin"),
        ("J/(mol·K)", " jun trên mol ken-vin"),
        ("J/kg", " jun trên ki-lô-gam"),
        ("m/s²", " mét trên giây bình phương"),
        ("m/s^2", " mét trên giây bình phương"),
        ("cm/s²", " xăng-ti-mét trên giây bình phương"),
        ("cm/s^2", " xăng-ti-mét trên giây bình phương"),
        ("m/s", " mét trên giây"),
        ("cm/s", " xăng-ti-mét trên giây"),
        ("km/h", " ki-lô-mét trên giờ"),
        ("rad/s", " ra-đi-an trên giây"),
        ("kg/m³", " ki-lô-gam trên mét khối"),
        ("kg/m^3", " ki-lô-gam trên mét khối"),
        ("g/cm³", " gam trên xăng-ti-mét khối"),
        ("g/mol", " gam trên mol"),
        ("mol/L", " mol trên lít"),
        ("N/m²", " niu-tơn trên mét vuông"),
        ("N/m", " niu-tơn trên mét"),
        ("N·m", " niu-tơn mét"),
        ("N/C", " niu-tơn trên cu-lông"),
        ("V/m", " vôn trên mét"),
        ("W/m²", " oát trên mét vuông"),
        ("kW·h", " ki-lô-oát giờ"),
        ("kWh", " ki-lô-oát giờ"),
        ("MeV", " mê-ga ê-léc-trôn vôn"),
        ("keV", " ki-lô ê-léc-trôn vôn"),
        ("GeV", " gi-ga ê-léc-trôn vôn"),
        ("eV", " ê-léc-trôn vôn"),
        ("mmHg", " mi-li-mét thủy ngân"),
        ("kPa", " ki-lô pát-xcan"),
        ("atm", " át-mốt-phe"),
        ("μC", " mi-crô cu-lông"),
        ("nC", " na-nô cu-lông"),
        ("pC", " pi-cô cu-lông"),
        ("mC", " mi-li cu-lông"),
        ("μF", " mi-crô fa-ra"),
        ("nF", " na-nô fa-ra"),
        ("pF", " pi-cô fa-ra"),
        ("mF", " mi-li fa-ra"),
        ("mH", " mi-li hen-ry"),
        ("μH", " mi-crô hen-ry"),
        ("mA", " mi-li am-pe"),
        ("μA", " mi-crô am-pe"),
        ("kV", " ki-lô vôn"),
        ("mV", " mi-li vôn"),
        ("kΩ", " ki-lô ôm"),
        ("MΩ", " mê-ga ôm"),
        ("GHz", " gi-ga héc"),
        ("MHz", " mê-ga héc"),
        ("kHz", " ki-lô héc"),
        ("Hz", " héc"),
        ("MW", " mê-ga oát"),
        ("kW", " ki-lô oát"),
        ("mW", " mi-li oát"),
        ("MJ", " mê-ga jun"),
        ("kJ", " ki-lô jun"),
        ("mT", " mi-li tét-la"),
        ("Wb", " vê-be"),
        ("°C", " độ C"),
        ("°F", " độ F"),
    ]
    for sym, spoken in _unit_repls:
        s = s.replace(sym, spoken)

    # 2b. Hàm số, đạo hàm, lượng giác, logarit, tổ hợp, giai thừa
    s = re.sub(r"\bf''\s*\(\s*x\s*\)", "ép hai phẩy x ", s)
    s = re.sub(r"\bf'\s*\(\s*x\s*\)", "ép phẩy x ", s)
    s = re.sub(r"\bf\s*\(\s*x\s*\)", "ép x ", s)
    s = re.sub(r"\bg'\s*\(\s*x\s*\)", "gờ phẩy x ", s)
    s = re.sub(r"\bg\s*\(\s*x\s*\)", "gờ x ", s)
    s = re.sub(r"\by''", "y hai phẩy", s)
    s = re.sub(r"\by'", "y phẩy", s)
    s = re.sub(r"\bsin\^2\b|\bsin²", "sin bình phương", s)
    s = re.sub(r"\bcos\^2\b|\bcos²", "cốt bình phương", s)
    s = re.sub(r"\btan\^2\b|\btan²", "tang bình phương", s)
    s = re.sub(r"\bcot\^2\b|\bcot²", "cô-tang bình phương", s)
    s = re.sub(r"\bcos\s*\(([^)]+)\)", r"cốt mở ngoặc \1 đóng ngoặc", s)
    s = re.sub(r"\bsin\s*\(([^)]+)\)", r"sin mở ngoặc \1 đóng ngoặc", s)
    s = re.sub(r"\btan\s*\(([^)]+)\)", r"tang mở ngoặc \1 đóng ngoặc", s)
    s = re.sub(r"\bcot\s*\(([^)]+)\)", r"cô-tang mở ngoặc \1 đóng ngoặc", s)
    s = re.sub(r"\bcos\s+([a-zA-Zαβφ])", r"cốt \1", s)
    s = re.sub(r"\bcot\s+([a-zA-Zαβφ])", r"cô-tang \1", s)
    s = re.sub(r"\blog_([a-zA-Z0-9]+)\s*\(([^)]+)\)", r"lô-ga-rít cơ số \1 của \2", s)
    s = re.sub(r"\bln\s*\(([^)]+)\)", r"len của \1", s)
    s = re.sub(r"\blg\s*\(([^)]+)\)", r"lô-ga-rít thập phân của \1", s)
    s = re.sub(r"\b([a-zA-Z0-9])\s*!", r"\1 giai thừa", s)
    s = re.sub(r"\bdx\b", "đê x", s)
    s = re.sub(r"\bdt\b", "đê t", s)

    # 2c. Lũy thừa 10 khoa học (vd: 10^-19, ×10^-6, 10^8) & số mũ tổng quát
    s = re.sub(
        r"(?:×|\*|x)\s*10\^(-?)(\d+)",
        lambda m: f" nhân mười mũ {'trừ ' if m.group(1) else ''}{m.group(2)}",
        s,
    )
    s = re.sub(
        r"\b10\^(-?)(\d+)",
        lambda m: f"mười mũ {'trừ ' if m.group(1) else ''}{m.group(2)}",
        s,
    )
    s = re.sub(
        r"\^(-?)(\d+)",
        lambda m: (
            " bình phương"
            if (not m.group(1) and m.group(2) == "2")
            else (" lập phương" if (not m.group(1) and m.group(2) == "3") else f" mũ {'trừ ' if m.group(1) else ''}{_num_to_vn(m.group(2))}")
        ),
        s,
    )
    s = s.replace("²", " bình phương").replace("³", " lập phương")
    s = s.replace("∛", "căn bậc ba của ").replace("√", "căn bậc hai của ")
    s = s.replace("∫", "tích phân của ").replace("∑", "tổng xích-ma ")
    s = s.replace("±", " cộng trừ ").replace("≤", " nhỏ hơn hoặc bằng ").replace("≥", " lớn hơn hoặc bằng ")
    s = s.replace("≠", " khác ").replace("≈", " xấp xỉ ")
    s = s.replace("+∞", " dương vô cùng").replace("-∞", " âm vô cùng").replace("∞", " vô cùng")
    s = s.replace("∈ ℝ", " thuộc tập số thực").replace("∈ ℤ", " thuộc tập số nguyên").replace("∈ ℕ", " thuộc tập số tự nhiên")
    s = s.replace("∈", " thuộc ").replace("∅", " tập rỗng ").replace("∀", " với mọi ").replace("∃", " tồn tại ")
    s = s.replace("⇒", " suy ra ").replace("⇔", " tương đương ").replace("↔", " tương đương ")
    s = s.replace("⊥", " vuông góc ").replace("∥", " song song ").replace("//", " song song ")
    s = s.replace("△", "tam giác ").replace("∠", "góc ")
    s = s.replace("Δ", " đen-ta ").replace("ω", " ô-mê-ga ").replace("λ", " lam-đa ")
    s = s.replace("Φ", " từ thông phi ").replace("φ", " phi ")
    s = s.replace("α", " an-pha ").replace("β", " bê-ta ").replace("γ", " gam-ma ")
    s = s.replace("ε", " ép-xi-lon ").replace("σ", " xích-ma ").replace("θ", " thê-ta ").replace("η", " ê-ta ").replace("ρ", " rô ")
    s = s.replace("μ", " mi-crô ").replace("Ω", " ôm").replace("π", " pi ")
    # Đơn vị đơn sau số (vd: 220V -> 220 vôn, 50Hz -> 50 héc, 10Ω -> 10 ôm, 45° -> 45 độ)
    s = re.sub(r"(\d)\s*V\b", r"\1 vôn", s)
    s = re.sub(r"(\d)\s*A\b", r"\1 am-pe", s)
    s = re.sub(r"(\d)\s*W\b", r"\1 oát", s)
    s = re.sub(r"(\d)\s*J\b", r"\1 jun", s)
    s = re.sub(r"(\d)\s*N\b", r"\1 niu-tơn", s)
    s = re.sub(r"(\d)\s*Pa\b", r"\1 pát-xcan", s)
    s = re.sub(r"(\d)\s*T\b", r"\1 tét-la", s)
    if subject == "ly":
        s = re.sub(r"(\d)\s*C\b", r"\1 cu-lông", s)
    s = re.sub(r"(\d)\s*°(?!C|F)", r"\1 độ", s)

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

    if name == "tu_van_huong_nghiep_thpt":
        res = get_career_guidance(
            to_hop=str(args.get("to_hop") or ""),
            so_thich=str(args.get("so_thich") or ""),
            muc_tieu_diem=str(args.get("muc_tieu_diem") or ""),
            phuong_thuc=str(args.get("phuong_thuc") or ""),
            truong=str(args.get("truong") or ""),
        )
        return json.dumps(res, ensure_ascii=False)

    if name == "tro_choi_ai_la_trieu_phu":
        res = play_millionaire_quiz(
            action=str(args.get("action") or "bat_dau"),
            mon_hoc=str(args.get("mon_hoc") or "tong_hop"),
            dap_an=str(args.get("dap_an") or ""),
        )
        return json.dumps(res, ensure_ascii=False)

    if name == "xem_lich_van_nien":
        res = get_vietnam_calendar(str(args.get("ngay_duong") or ""))
        return json.dumps(res, ensure_ascii=False)

    if name == "tra_cuu_van_anh_thpt":
        res = lookup_literature_or_english(
            loai=str(args.get("loai") or "ngu_van"),
            tu_khoa=str(args.get("tu_khoa") or ""),
        )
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
                    "Với môn Hóa học: LUÔN đọc chất bằng TÊN QUỐC TẾ IUPAC chuẩn GDPT 2018 "
                    "(vd: hydrogen, sodium, sulfuric acid, sodium hydroxide, ethyl ethanoate, palmitic acid...), "
                    "KHÔNG viết công thức phân tử thô vào lời nói — màn hình LUMI sẽ tự động đổi tên quốc tế thành công thức chuẩn! "
                    "Toán và Lý đọc bằng chữ tự nhiên (bình phương, căn bậc hai, ô-mê-ga, lam-đa...)."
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
