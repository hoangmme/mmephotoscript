# PROJECT: LL Photobooth Sync Client | Tự động đồng bộ ảnh photobooth lên VPS

- **Strategic Decisions:**
  - [Reversible] Quản lý đơn tiến trình (Single-Instance) & IPC: Tiếp tục sử dụng Socket Mutex trên cổng localhost `127.0.0.1:49512`, bổ sung IPC server nhẹ để gửi PID, HWND giữa các instance.
  - [Reversible] Điều khiển cửa sổ Terminal: Dùng Win32 API thuần qua `ctypes` (`user32`, `kernel32`) trên Windows và AppleScript (`osascript`) trên macOS để tìm và đưa cửa sổ tiến trình cũ lên foreground khi chạy lần 2. Không cài thêm dependency ngoài (`pywin32`).

- **Operational Constraints:**
  - Máy client photobooth chạy Windows 10/11 (CMD, PowerShell, Windows Terminal, hoặc chạy ẩn qua VBS). Cần hỗ trợ tốt cả trường hợp cửa sổ đang bị Minimize hoặc đang ẩn.
  - Giữ script nhẹ và chạy mượt mà, không giật lag phần mềm chụp ảnh của booth.

- **Status:**
  - Done: Triển khai thành công tính năng "chạy lần 2 tự đưa cửa sổ terminal của instance cũ lên trước màn hình" trong `sync_client.py` (commit `9814b61`).
  - Done: Sửa lỗi `mmephoto stop` bị lặp vô tận trên Windows (commit `eb9fd83`): thêm `.gitattributes` ép CRLF cho file `.bat`, sửa lệnh PowerShell lọc theo tên tiến trình (`python.exe`/`wscript.exe`), và cách ly tiến trình `git pull` khi update.
  - Done (2026-11-27, nhánh `feat/sync-v2`, v2.0.0): sửa lỗi thư mục trùng tên khách cũ bị bỏ qua không log (vụ khách "Linh" ở Thảo Điền 19/11); bộ giám sát tự chạy lại + tự cập nhật bằng tải HTTPS từ raw.githubusercontent.com (máy booth KHÔNG có Git, tool được chép vào chứ không clone); tự phát hiện treo; tắt QuickEdit; `mmephoto restart/status` + shortcut desktop; heartbeat gửi server; test `tests/test_sync_client.py` (28 test, có test đầu-cuối với server giả).
  - Done (2026-11-27, v2.1.0): bảng điều khiển `sync_client.py --menu` (mmephoto.bat chỉ gọi sang): trạng thái có màu (ANSI, bật VT trên Windows), log tô màu, menu quay lại sau mỗi việc, hỏi lại trước khi tắt/đổi phòng, `--start/--stop/--restart` kiểm tra tool chạy thật; shortcut desktop đổi thành "Dong bo anh LL" mở menu. Cổng khoá 49512: phía hỏi đóng kết nối trước để bản đang chạy không bị giữ cổng (TIME_WAIT) sau khi tắt.
  - Current Focus: Thử bản 2.x trên 1 máy booth Windows thật (QuickEdit, shortcut, .bat restart/status chưa chạy thử trên Windows) rồi mới cập nhật hàng loạt. Phía server (repo mmephoto) làm sau: heartbeat, log upload/xoá phiên, đổi tên phiên khi `folderIsNew`.
  - Lưu ý: Instance chạy ẩn (VBS) sẽ được hiển thị khi chạy lần 2 -> đóng cửa sổ này sẽ dừng đồng bộ (đã bổ sung cảnh báo hướng dẫn nhân viên thu nhỏ/minimize thay vì đóng). Lần chạy ngầm thứ 2 (Startup/`mmephoto start`) không tự kích hoạt cửa sổ để tránh đè lên app chụp ảnh.

- **Flags (Drift/Critical/Entropy):**
  - Không có.

- **Cost/Impact Alerts:**
  - Không có (Thay đổi gói gọn trong hàm xử lý đơn tiến trình của `sync_client.py`, [Reversible], không thay đổi format config hay data).

- **Registry & Recovery:**
  - `sync_client.py`: Script đồng bộ ảnh client.
  - `mmephoto.bat`: Menu và lệnh CLI quản trị trên Windows.
  - `install.ps1`: Script cài đặt tự động PowerShell.
  - File riêng mỗi máy (đã .gitignore): `config.json`, `processed_files.json` (v2: {path: [size, mtime]}), `session_folders.json` (thư mục -> tên phiên), `sync_status.json`, `sync_client.log`.
