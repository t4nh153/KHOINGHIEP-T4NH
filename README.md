# Hệ thống Backend Supabase - Gia sư AI Toán Lý Hóa THPT (Xiaozhi)

Thư mục này chứa toàn bộ cấu trúc Database **Supabase**, bộ lõi kết nối siêu nhẹ và công cụ bóc tách hàng loạt file **PDF nặng** đẩy lên đám mây.

## Bước 1: Tạo Project miễn phí trên Supabase (Chỉ mất 3 phút)

1. Truy cập [https://supabase.com](https://supabase.com), đăng nhập bằng GitHub và nhấn **New Project**.
2. Đặt tên project (ví dụ: `xiaozhi-gia-su-thpt`), đặt mật khẩu Database bất kỳ, chọn Region **Singapore (`Southeast Asia`)** để tốc độ về Việt Nam nhanh nhất (~30ms).
3. Sau khi project khởi tạo xong, nhìn thanh menu bên trái, bấm vào biểu tượng **SQL Editor**:
   * Mở file [`supabase/schema.sql`](./supabase/schema.sql), copy toàn bộ nội dung dán vào khung SQL Editor và bấm **Run** (để tạo 4 bảng + công cụ tìm kiếm AI `pgvector`).
   * Bấm dấu `+` tạo tab truy vấn mới, copy toàn bộ nội dung file [`supabase/seed_curriculum.sql`](./supabase/seed_curriculum.sql) dán vào và bấm **Run** (để nạp khung lộ trình chuẩn Toán - Lý - Hóa).
4. Lấy khóa kết nối: Vào **Project Settings** (biểu tượng bánh răng góc dưới trái) $\rightarrow$ chọn mục **API** (hoặc **API Keys**):
   * Copy **Project URL** (dạng `https://xxxx.supabase.co`).
   * Copy khóa **`service_role` (`secret`)**.

## Bước 2: Cài đặt trên máy tính cá nhân

1. Đổi tên (hoặc nhân bản) file `.env.example` thành `.env`, điền `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY` vừa lấy ở trên cùng với `GEMINI_API_KEY` (lấy tại [Google AI Studio](https://aistudio.google.com/apikey)).
2. Mở Terminal (PowerShell) tại thư mục dự án và cài đặt 3 thư viện siêu nhẹ:
   ```powershell
   pip install -r requirements.txt
   ```
3. Chạy thử kiểm tra kết nối:
   ```powershell
   python scripts/test_supabase.py
   ```
   Nếu màn hình hiện `=== TẤT CẢ HOẠT ĐỘNG HOÀN HẢO! ===` nghĩa là Server Supabase của bạn đã thông suốt 100%.

## Bước 3: Đưa kho file PDF và Word (.DOCX) nặng lên Supabase

Bạn gom các file `.pdf` và `.docx` (giáo án, chuyên đề, bài tập trộn chung trong cùng thư mục đều được) vào từng thư mục theo môn & lớp (ví dụ tạo thư mục `data_docs/toan_12`, `data_docs/ly_12`, `data_docs/hoa_12`), sau đó chạy lệnh:

```powershell
# Nạp toàn bộ PDF + DOCX Hóa lớp 12
python scripts/ingest_pdf.py --path data_docs/hoa_12 --subject hoa --grade 12

# Nạp toàn bộ PDF + DOCX Vật Lý lớp 12
python scripts/ingest_pdf.py --path data_docs/ly_12 --subject ly --grade 12

# Nạp toàn bộ PDF + DOCX Toán lớp 12
python scripts/ingest_pdf.py --path data_docs/toan_12 --subject toan --grade 12
```

* Công cụ tự động cắt mỗi lần **4 trang PDF** để đọc sạch công thức và lời giải, không bao giờ làm tràn RAM dù file PDF nặng hàng trăm MB.
* Tiến độ được lưu tự động trong `ingest_checkpoint.json` — nếu bạn tắt máy nghỉ ngơi, lần sau chạy lại lệnh trên nó sẽ tự động làm tiếp ngay trang đang dở!


---

## Bước 4: Đưa Server Hợp Nhất (MCP Gia sư + API Nhạc) lên Render.com & UptimeRobot

1. **Đẩy thư mục dự án này lên 1 GitHub Repository cá nhân** (nhờ có `.gitignore`, file `.env` bí mật của bạn sẽ không bị lộ lên GitHub).
2. **Tạo Web Service trên Render.com:**
   * Đăng nhập [https://render.com](https://render.com) $\rightarrow$ **New +** $\rightarrow$ **Web Service** $\rightarrow$ chọn repo GitHub vừa đẩy lên.
   * **Region:** `Singapore` | **Plan:** `Free`
   * **Build Command:** `pip install -r requirements.txt`
   * **Start Command:** `uvicorn main:app --host 0.0.0.0 --port $PORT`
   * Mục **Environment Variables**, thêm 4 biến (copy từ file `.env` của bạn):
     * `SUPABASE_URL`
     * `SUPABASE_SERVICE_ROLE_KEY`
     * `GEMINI_API_KEY`
     * `MCP_ENDPOINT`
3. **Cài đặt UptimeRobot đánh thức 24/24:**
   * Mở [https://uptimerobot.com](https://uptimerobot.com) $\rightarrow$ **Add New Monitor** $\rightarrow$ chọn `HTTP(s)`.
   * **URL:** `https://ten-app-cua-ban.onrender.com/health`
   * **Monitoring Interval:** `5 minutes`.
4. **Dán System Prompt cho Xiaozhi:**
   * Mở file [`SYSTEM_PROMPT_GIA_SU.md`](./SYSTEM_PROMPT_GIA_SU.md), copy nội dung dán vào phần cấu hình vai trò Agent trên `xiaozhi.me`.
5. **Kết nối tính năng phát nhạc cho Firmware `TienHuyIoT/xiaozhi-esp32_vietnam`:**
   * Trên mạch ESP32 (trong giao diện cấu hình Music Server URL hoặc trong code firmware), bạn trỏ địa chỉ server nhạc về chính địa chỉ Render vừa tạo: `https://ten-app-cua-ban.onrender.com` (Server đã tích hợp sẵn `/play?q=...`, `/redirect?q=...` và `/stream?m3u8=...`).
