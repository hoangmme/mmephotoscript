# LL Photobooth - Sync Client

Bộ công cụ đồng bộ ảnh tự động (Sync Client) dành riêng cho các máy chụp hình (Client PC) của hệ thống LL Photobooth.

Repository này chứa các script cực nhẹ (chỉ bao gồm logic đồng bộ ảnh, không chứa giao diện Web) nhằm tối ưu tài nguyên cho máy chụp.

## 🚀 Tính Năng Chính
- **Tự động theo dõi thư mục (Watch Folder):** Phát hiện ảnh mới ngay khi phần mềm chụp hình (DSLR Booth, v.v.) vừa lưu file.
- **File Stability Check:** Chỉ bắt đầu xử lý khi file ảnh đã được ghi hoàn tất xuống ổ cứng (chống lỗi file do chưa lưu xong).
- **Nén & Tối ưu:** Tự động nén ảnh gốc sang định dạng `WebP` ngay trên RAM để tối ưu tốc độ mạng.
- **Đồng bộ thời gian thực:** Upload ảnh siêu tốc lên VPS.
- **Chạy ngầm (Background Service):** Khởi động cùng Windows, chạy ẩn không gây vướng víu giao diện cho khách.

---

## 🛠 Hướng Dẫn Cài Đặt (Cho máy Client)

Mở cửa sổ **PowerShell** (nhấn chuột phải vào Start chọn Windows PowerShell) và chạy dòng lệnh sau để cài đặt tự động:

```powershell
Set-ExecutionPolicy Bypass -Scope Process -Force; iex ((New-Object System.Net.WebClient).DownloadString('https://raw.githubusercontent.com/hoangmme/mmephotoscript/main/install.ps1'))
```

## ⌨️ Cẩm Nang Lệnh (CLI)

Bấm đúp biểu tượng **"Dong bo anh LL"** trên màn hình (hoặc gõ `mmephoto`) để mở **bảng điều khiển**: trạng thái có màu ở đầu (xanh = bình thường, vàng = đang tải ảnh, đỏ = không chạy/lỗi mạng kèm việc cần làm), chọn số để làm, làm xong quay lại menu.

| Phím | Việc |
|---|---|
| 1 | Xem trạng thái + log có màu, tự làm mới mỗi 3 giây |
| 2 | Khởi động lại đồng bộ (khi nghi bị treo) |
| 3 | Bật (kiểm tra tool đã chạy thật) |
| 4 | Tắt (hỏi lại trước) |
| 5 | Cập nhật bản mới |
| 9 | Quản trị: cài chạy cùng Windows, đổi phòng, mở thư mục/log |
| 0 | Thoát menu (tool vẫn chạy ngầm) |

Lệnh gõ trực tiếp vẫn dùng được: `mmephoto status`, `restart`, `start`, `stop`, `update`, `install`, `setup`, `reset`, `help`.

---

## 🆘 Hướng dẫn cho nhân viên khi ảnh không lên web

1. Đợi khoảng **1 phút** (tool quét lại thư mục mỗi 30 giây).
2. Bấm đúp biểu tượng **"Dong bo anh LL"** trên màn hình desktop:
   - Dải màu **xanh** "ĐANG CHẠY BÌNH THƯỜNG": tool ổn, xem "Ảnh gần nhất" để đối chiếu với web.
   - Dải màu **đỏ**: làm theo dòng chữ đỏ ngay bên dưới (thường là nhấn **2** để khởi động lại).
   - Vẫn không được: nhấn 1, chụp màn hình gửi quản lý.
3. Khi cửa sổ log của tool đang mở: **thu nhỏ (minimize), đừng đóng**. Bấm chuột vào trong cửa sổ không còn làm tool đứng nữa (bản 2.0 đã tắt chế độ QuickEdit).
4. Mẹo đặt tên thư mục khách: thêm ngày giờ, ví dụ `2711_2015_linh`, để không trùng tên khách cũ.

## 🔧 Cơ chế tự vận hành (bản 2.0)

- **Bộ giám sát:** `python sync_client.py` chạy một tiến trình giám sát, nó chạy tiến trình đồng bộ bên dưới. Tiến trình đồng bộ bị lỗi/tắt bất ngờ thì 5 giây sau tự chạy lại (lỗi liên tục thì 60 giây). Chỉ `mmephoto stop` mới tắt hẳn.
- **Tự cập nhật (không cần Git):** mỗi lần chạy tiến trình đồng bộ, bộ giám sát tải `sync_client.py`, `mmephoto.bat`, `requirements.txt` từ GitHub qua HTTPS và thay file nào khác (bản tải về hỏng thì không thay; mất mạng thì vẫn chạy bản đang có). Trong lúc chạy, cứ 6 giờ kiểm tra bản mới, chỉ khởi động lại để cập nhật khi đã 10 phút không có ảnh mới. Tắt bằng `"auto_update": false`, đổi nguồn bằng `"update_url"` trong `config.json`. Riêng phần code của bộ giám sát chỉ đổi khi khởi động lại máy hoặc chạy `mmephoto update`.
- **Tự phát hiện treo:** 1 file xử lý quá 15 phút, hàng chờ 10 phút không nhúc nhích, vòng quét lại thư mục ngừng, hoặc bộ theo dõi thư mục chết → tự khởi động lại và ghi lý do vào log.
- **Thư mục trùng tên khách cũ:** tool nhớ từng thư mục đã gửi lên với tên phiên nào (`session_folders.json`). Thư mục bị xoá rồi tạo lại cùng tên, hoặc để quá 3 giờ (`session_reuse_hours`) rồi lại có ảnh mới, sẽ lên web với tên phiên mới, ví dụ `Linh_2711`, thay vì bị bỏ qua hoặc đè ảnh khách cũ.
- **Nhớ file theo nội dung:** `processed_files.json` lưu đường dẫn + kích thước + giờ sửa. File cùng tên nhưng nội dung mới sẽ được upload lại. Danh sách được dọn file đã xoá mỗi 10 phút.
- **Log bỏ qua file:** ảnh có đuôi không hỗ trợ (`.tif`, `.heic`, RAW...) hoặc đã upload rồi đều có 1 dòng `[-] Bỏ qua ...` kèm lý do.
- **Trạng thái:** `sync_status.json` (cho bảng điều khiển và `mmephoto status`), tiêu đề cửa sổ (`OK` / `ĐANG TẢI` / `LỖI MẠNG` + số file chờ), và heartbeat mỗi phút gửi lên server (`/api/sync-heartbeat`, server chưa hỗ trợ thì bỏ qua).

## 🧪 Test

```bash
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
```
