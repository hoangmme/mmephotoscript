# -*- coding: utf-8 -*-
import os
import sys
import time
import socket
import requests
import json
from queue import Queue
from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler
from PIL import Image
import io
import threading
import shutil
import uuid
import re
import unicodedata
import subprocess
from urllib.parse import quote

# --- SINGLE-INSTANCE LOCK (SOCKET MUTEX) + IPC GỌI CỬA SỔ CŨ LÊN ---
# Cổng khoá vừa để chặn chạy trùng, vừa là kênh để lần chạy sau hỏi bản đang chạy:
# "cửa sổ terminal của bạn là cái nào?" rồi đưa cửa sổ đó lên trước màn hình.
LOCK_PORT = 49512
WINDOW_TITLE_PREFIX = "LL PHOTOBOOTH SYNC CLIENT"
CONSOLE_TITLE = WINDOW_TITLE_PREFIX
_lock_socket = None

# ---- Win32 helpers (chỉ dùng ctypes có sẵn, không cần pywin32) ----
_win32 = None

def _get_win32():
    """Khai báo kiểu tham số Win32 một lần (bắt buộc trên Python 64-bit để HWND không bị cắt)."""
    global _win32
    if _win32 is not None or os.name != 'nt':
        return _win32
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.WinDLL('user32', use_last_error=True)
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    HWND = wintypes.HWND
    kernel32.GetConsoleWindow.restype = HWND
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD
    kernel32.SetConsoleTitleW.argtypes = [wintypes.LPCWSTR]
    for name, args, res in [
        ("IsWindow", [HWND], wintypes.BOOL),
        ("IsWindowVisible", [HWND], wintypes.BOOL),
        ("IsIconic", [HWND], wintypes.BOOL),
        ("ShowWindow", [HWND, ctypes.c_int], wintypes.BOOL),
        ("SetForegroundWindow", [HWND], wintypes.BOOL),
        ("BringWindowToTop", [HWND], wintypes.BOOL),
        ("GetForegroundWindow", [], HWND),
        ("GetWindow", [HWND, wintypes.UINT], HWND),
        ("GetWindowThreadProcessId", [HWND, ctypes.POINTER(wintypes.DWORD)], wintypes.DWORD),
        ("AttachThreadInput", [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL], wintypes.BOOL),
        ("GetWindowTextLengthW", [HWND], ctypes.c_int),
        ("GetWindowTextW", [HWND, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int),
        ("keybd_event", [wintypes.BYTE, wintypes.BYTE, wintypes.DWORD, ctypes.c_void_p], None),
    ]:
        fn = getattr(user32, name)
        fn.argtypes = args
        fn.restype = res
    _win32 = (ctypes, wintypes, user32, kernel32)
    return _win32

def _get_console_hwnd():
    """HWND cửa sổ console của tiến trình hiện tại (0 nếu không có / không phải Windows)."""
    try:
        w = _get_win32()
        return (w[3].GetConsoleWindow() or 0) if w else 0
    except Exception:
        return 0

def _visible_console_window(hwnd):
    """Trả về cửa sổ thật người dùng nhìn thấy ứng với console hwnd.
    - CMD/PowerShell (conhost): chính là hwnd.
    - Windows Terminal: hwnd là cửa sổ giả (ẩn), cửa sổ thật là 'owner' của nó."""
    w = _get_win32()
    if not w or not hwnd:
        return 0
    user32 = w[2]
    if not user32.IsWindow(hwnd):
        return 0
    if not user32.IsWindowVisible(hwnd):
        owner = user32.GetWindow(hwnd, 4)  # GW_OWNER
        if owner and user32.IsWindowVisible(owner):
            return owner
    return hwnd

def _own_console_visible():
    """Lần chạy này có cửa sổ cho người dùng thấy không? (chạy ẩn qua run_hidden.vbs thì không)."""
    if os.name == 'nt':
        try:
            w = _get_win32()
            target = _visible_console_window(_get_console_hwnd())
            return bool(target and w[2].IsWindowVisible(target))
        except Exception:
            return False
    try:
        return sys.stdin is not None and sys.stdin.isatty()
    except Exception:
        return False

def set_console_title(title):
    """Đặt tiêu đề cửa sổ terminal để dễ nhận ra (và để tìm lại cửa sổ theo tiêu đề)."""
    if os.name == 'nt':
        try:
            _get_win32()[3].SetConsoleTitleW(title)
        except Exception:
            pass
    else:
        try:
            out = sys.__stdout__
            if out and out.isatty():
                out.write(f"\033]0;{title}\007")
                out.flush()
        except Exception:
            pass

def _find_windows_by_title(fragment, exclude=()):
    """Tìm các cửa sổ đang hiện có tiêu đề chứa `fragment` (dự phòng khi không lấy được HWND)."""
    w = _get_win32()
    if not w:
        return []
    ctypes, wintypes, user32, _ = w
    found = []
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _cb(hwnd, _lparam):
        try:
            length = user32.GetWindowTextLengthW(hwnd)
            if length and user32.IsWindowVisible(hwnd) and hwnd not in exclude:
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                if fragment in buf.value:
                    found.append(hwnd)
        except Exception:
            pass
        return True

    ctypes.windll.user32.EnumWindows(WNDENUMPROC(_cb), 0)
    return found

def _bring_window_to_front_windows(hwnd):
    """Bung cửa sổ (nếu đang thu nhỏ/ẩn) và đưa lên trước màn hình.
    Windows chặn 'cướp focus', nên gắn tạm luồng nhập liệu vào cửa sổ đang foreground (AttachThreadInput)."""
    w = _get_win32()
    if not w or not hwnd:
        return False
    _, _, user32, kernel32 = w
    if not user32.IsWindow(hwnd):
        return False

    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)   # SW_RESTORE
    elif not user32.IsWindowVisible(hwnd):
        user32.ShowWindow(hwnd, 5)   # SW_SHOW (cửa sổ đang bị ẩn do chạy ngầm qua VBS)

    def _try_focus():
        fg = user32.GetForegroundWindow()
        cur_tid = kernel32.GetCurrentThreadId()
        fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
        attached = False
        if fg_tid and fg_tid != cur_tid:
            attached = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
        try:
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
        finally:
            if attached:
                user32.AttachThreadInput(cur_tid, fg_tid, False)
        return user32.GetForegroundWindow() == hwnd

    if _try_focus():
        return True
    # Dự phòng: gõ phím Alt ảo để Windows cho phép đổi foreground. Chỉ làm khi cửa sổ của chính
    # lần chạy này đang ở trước, để không bấm nhầm Alt vào phần mềm chụp ảnh.
    if _own_console_visible():
        user32.keybd_event(0x12, 0, 0, None)   # VK_MENU down
        user32.keybd_event(0x12, 0, 2, None)   # VK_MENU up (KEYEVENTF_KEYUP)
        if _try_focus():
            return True
    # Không giành được focus thì ít nhất cửa sổ đã được bung ra / hiện lên
    return bool(user32.IsWindowVisible(hwnd))

def _bring_terminal_to_front_macos(pid):
    """macOS: tìm tab Terminal.app đang chạy PID cũ (theo tty) và đưa lên trước."""
    try:
        tty = subprocess.run(["ps", "-o", "tty=", "-p", str(int(pid))],
                             capture_output=True, text=True, timeout=3).stdout.strip()
        if not tty or tty.startswith("?"):
            return False
        tty_path = tty if tty.startswith("/dev/") else "/dev/" + tty
        script = f'''
if application "Terminal" is running then
  tell application "Terminal"
    repeat with w in windows
      repeat with t in tabs of w
        if tty of t is "{tty_path}" then
          set selected of t to true
          set index of w to 1
          activate
          return "ok"
        end if
      end repeat
    end repeat
  end tell
end if
return "notfound"
'''
        res = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=5)
        return res.stdout.strip() == "ok"
    except Exception:
        return False

def _serve_focus_requests(sock):
    """Bản đang chạy: trả lời lần chạy sau thông tin cửa sổ terminal của mình."""
    while True:
        try:
            conn, _ = sock.accept()
        except OSError:
            break
        try:
            with conn:
                conn.settimeout(2)
                req = conn.recv(64).strip()
                info = {"pid": os.getpid(), "hwnd": _get_console_hwnd() or 0, "title": CONSOLE_TITLE,
                        "version": globals().get("VERSION"),
                        "startedAt": globals().get("stats", {}).get("started_at")}
                conn.sendall(json.dumps(info).encode("utf-8"))
                # Chờ phía hỏi đóng kết nối trước: nếu bản đang chạy đóng trước, cổng khoá bị hệ điều hành
                # giữ (TIME_WAIT) ~30-60 giây sau khi tắt tool -> bật lại ngay thì bản mới tưởng đang có bản chạy.
                try:
                    conn.recv(1)
                except OSError:
                    pass
                if req == b"FOCUS":
                    _log = globals().get("log", print)
                    _log("[*] Có lần chạy mới -> đã đưa cửa sổ này lên trước. "
                         "Muốn ẩn thì THU NHỎ (minimize), ĐỪNG ĐÓNG: đóng cửa sổ sẽ dừng đồng bộ ảnh.")
        except Exception:
            pass

def _ask_instance(request, timeout=2):
    """Gửi 1 yêu cầu tới bản đang chạy qua cổng khoá, đọc câu trả lời JSON rồi TỰ ĐÓNG kết nối trước
    (để cổng khoá của bản đang chạy không bị giữ lại sau khi nó tắt). Trả về dict, hoặc None nếu
    kết nối được mà không có câu trả lời hợp lệ (bản cũ)."""
    with socket.create_connection(("127.0.0.1", LOCK_PORT), timeout=timeout) as c:
        c.settimeout(timeout)
        c.sendall(request + b"\n")
        buf = b""
        while True:
            try:
                part = c.recv(4096)
            except socket.timeout:
                break
            if not part:
                break
            buf += part
            try:
                return json.loads(buf.decode("utf-8"))
            except ValueError:
                continue
    try:
        return json.loads(buf.decode("utf-8")) if buf else None
    except ValueError:
        return None

def _focus_existing_instance():
    """Lần chạy sau: hỏi bản đang chạy rồi đưa cửa sổ terminal của nó lên trước. Trả về True nếu thành công."""
    try:
        info = _ask_instance(b"FOCUS", timeout=2) or {}
    except Exception:
        info = {}   # Bản cũ (chưa có IPC) không trả lời -> dùng tìm theo tiêu đề

    if os.name == 'nt':
        target = _visible_console_window(int(info.get("hwnd") or 0))
        if target and _bring_window_to_front_windows(target):
            return True
        own = _visible_console_window(_get_console_hwnd())
        for hwnd in _find_windows_by_title(WINDOW_TITLE_PREFIX, exclude=(own,)):
            if _bring_window_to_front_windows(hwnd):
                return True
        return False
    if sys.platform == 'darwin' and info.get("pid"):
        return _bring_terminal_to_front_macos(info["pid"])
    return False

def ensure_single_instance(port=LOCK_PORT):
    """Đảm bảo chỉ có duy nhất 1 tiến trình sync_client chạy ngầm.
    Tránh trường hợp người dùng click mở nhiều lần gây đơ máy và xung đột file.
    Lần chạy sau sẽ không chạy thêm mà đưa cửa sổ terminal của bản đang chạy lên trước màn hình."""
    global _lock_socket
    try:
        _lock_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if os.name != 'nt':
            # macOS/Linux: cho bind lại cổng còn kết nối cũ ở TIME_WAIT (vẫn KHÔNG cho 2 bản cùng lắng nghe).
            # Windows thì không: SO_REUSEADDR trên Windows cho phép 2 tiến trình cùng giữ cổng.
            _lock_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        _lock_socket.bind(("127.0.0.1", port))
        _lock_socket.listen(5)
    except (socket.error, OSError):
        try:
            _lock_socket.close()
        except Exception:
            pass
        print("\n[CẢNH BÁO] Đã có một tiến trình sync_client.py đang chạy trên máy này!")
        print("           Không khởi động thêm tiến trình mới để tránh quá tải và đơ máy.")
        # Chạy ẩn (Startup / mmephoto start) thì không bật cửa sổ đè lên phần mềm chụp ảnh
        if not _own_console_visible():
            sys.exit(0)
        if _focus_existing_instance():
            print("[OK] Đã đưa cửa sổ của tiến trình đang chạy lên trước màn hình.\n")
            time.sleep(1)
        else:
            print("[!] Không tìm thấy cửa sổ của tiến trình đang chạy (có thể đang chạy ngầm từ bản cũ).")
            print("    Dùng 'mmephoto stop' rồi chạy lại nếu muốn xem log trực tiếp.\n")
            time.sleep(4)
        sys.exit(0)
    threading.Thread(target=_serve_focus_requests, args=(_lock_socket,),
                     name="focus-ipc", daemon=True).start()

def set_low_process_priority():
    """Hạ độ ưu tiên CPU trên Windows (BELOW_NORMAL) để không làm giật chuột hay đơ phần mềm chụp ảnh."""
    if os.name == 'nt':
        try:
            import ctypes
            # BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
            ctypes.windll.kernel32.SetPriorityClass(
                ctypes.windll.kernel32.GetCurrentProcess(),
                0x00004000
            )
        except Exception:
            pass

def disable_quick_edit():
    """Tắt chế độ QuickEdit của cửa sổ CMD. Khi bật, chỉ cần lỡ bấm chuột vào cửa sổ là Windows
    dừng mọi lệnh ghi ra màn hình (tiêu đề hiện 'Select') -> cả tool đứng im tới khi bấm Esc."""
    if os.name != 'nt':
        return
    try:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel32.GetStdHandle.restype = wintypes.HANDLE
        kernel32.GetStdHandle.argtypes = [wintypes.DWORD]
        kernel32.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        handle = kernel32.GetStdHandle(wintypes.DWORD(-10 & 0xFFFFFFFF))  # STD_INPUT_HANDLE
        mode = wintypes.DWORD()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            ENABLE_QUICK_EDIT_MODE = 0x0040
            ENABLE_EXTENDED_FLAGS = 0x0080
            kernel32.SetConsoleMode(handle, (mode.value & ~ENABLE_QUICK_EDIT_MODE) | ENABLE_EXTENDED_FLAGS)
    except Exception:
        pass

def _no_window_kwargs():
    """Chạy lệnh phụ (git, pip, powershell) không bật cửa sổ đen trên Windows."""
    return {"creationflags": 0x08000000} if os.name == 'nt' else {}

# --- PHIÊN BẢN & HẰNG SỐ ---
VERSION = "2.1.0"
CHILD_ENV = "MME_SYNC_CHILD"        # có biến này = đang là tiến trình đồng bộ (con của bộ giám sát)
EXIT_RESTART = 3                    # tiến trình con thoát mã này = "cập nhật code rồi chạy lại tôi"
MONITOR_INTERVAL = 30               # giây: tự kiểm tra sức khoẻ, ghi trạng thái, cập nhật tiêu đề cửa sổ
HEARTBEAT_INTERVAL = 60             # giây: báo server "máy này còn sống"
PRUNE_INTERVAL = 10 * 60            # giây: dọn file đã xoá khỏi danh sách đã upload
UPDATE_CHECK_INTERVAL = 6 * 3600    # giây: kiểm tra bản mới trên GitHub
UPDATE_IDLE_SECONDS = 10 * 60       # chỉ tự cập nhật khi đã rảnh (không có ảnh mới) chừng này giây
STUCK_BUSY_SECONDS = 15 * 60        # 1 file xử lý lâu hơn chừng này = luồng upload bị kẹt
STUCK_QUEUE_SECONDS = 10 * 60       # có file chờ mà chừng này giây không xử lý xong file nào = kẹt
STUCK_RESCAN_SECONDS = 5 * 60       # vòng quét lại thư mục không chạy chừng này giây = kẹt
FOLDER_NEW_WINDOW = 10 * 60         # thư mục mới xuất hiện: trong 10 phút đầu báo server là "thư mục mới"
# Chỉ đồng bộ ảnh trình duyệt hiển thị được. File RAW (.cr2/.nef/.arw/.raw...) KHÔNG upload:
# web không hiển thị được (ô ảnh hỏng) và server ký URL upload với kiểu image/jpeg.
IMAGE_EXTS = ('.jpg', '.jpeg', '.png', '.webp')
# Đuôi ảnh hay gặp nhưng không hỗ trợ: ghi log 1 lần để nhân viên biết vì sao ảnh không lên web
UNSUPPORTED_PHOTO_EXTS = ('.tif', '.tiff', '.heic', '.heif', '.bmp', '.gif', '.cr2', '.cr3', '.nef',
                          '.arw', '.raf', '.orf', '.rw2', '.dng', '.raw')

# --- CONFIGURATION ---
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

def set_base_dir(base_dir):
    """Thư mục cài đặt: chứa config, log, danh sách file đã upload, trạng thái (test dùng thư mục tạm)."""
    global BASE_DIR, CONFIG_FILE, LOG_FILE, PROCESSED_DB_FILE, SESSION_DB_FILE, STATUS_FILE
    BASE_DIR = base_dir
    CONFIG_FILE = os.path.join(base_dir, "config.json")
    LOG_FILE = os.path.join(base_dir, "sync_client.log")
    PROCESSED_DB_FILE = os.path.join(base_dir, "processed_files.json")
    SESSION_DB_FILE = os.path.join(base_dir, "session_folders.json")
    STATUS_FILE = os.path.join(base_dir, "sync_status.json")

set_base_dir(BASE_DIR)

default_config = {
    "server_url": "https://photo.llphotobooth.vn",
    "branch_id": "CN01",
    "room_id": "ROOM_01",
    "watch_folder": "./photos",
    "api_key": "YOUR_SECRET_API_KEY",
    "compress_quality": 80,
    "max_width": 1200
}

def load_config():
    if not os.path.exists(CONFIG_FILE):
        print("=== CÀI ĐẶT LẦN ĐẦU ===")
        server_url = "https://photo.llphotobooth.vn"
        setup_code = input("Nhập Mã Cài Đặt (Setup Code) do Admin cấp: ").strip()
        watch_folder = input("Nhập đường dẫn thư mục gốc (Nhấn Enter để dùng './photos'): ").strip()

        if not watch_folder: watch_folder = "./photos"

        print("\nĐang xác thực Mã Cài Đặt với Server...")
        try:
            res = requests.post(f"{server_url}/api/setup-room", json={"setupCode": setup_code})
            if res.status_code == 200:
                data = res.json()
                print(f"[OK] Xác thực thành công! Chi nhánh: {data['branchId']}")
                print(f"Các phòng thuộc chi nhánh: {', '.join(data.get('rooms', []))}")

                room_id = input("Bạn đang cài đặt máy này cho Phòng nào? (Nhập đúng Tên phòng ở trên): ").strip()
                if room_id not in data.get('rooms', []):
                    print("[LỖI] Tên phòng không hợp lệ!")
                    exit(1)

                # Tạo thư mục Archive (lưu trữ bản sao) tại thư mục CÀI ĐẶT
                archive_folder = os.path.join(BASE_DIR, data['branchId'], room_id)
                if not os.path.exists(archive_folder):
                    os.makedirs(archive_folder)

                print(f"[OK] Đã cấu hình theo dõi thư mục gốc: {watch_folder}")
                print(f"[OK] Ảnh gốc sẽ được copy sao lưu vào: {archive_folder}")

                config = {
                    "server_url": server_url,
                    "branch_id": data["branchId"],
                    "password": data["password"],
                    "room_id": room_id,
                    "watch_folder": watch_folder,
                    "compress_quality": 80,
                    "max_width": 1200
                }
            else:
                print(f"[LỖI] {res.json().get('error')}")
                print("Vui lòng chạy lại script và nhập đúng Mã Cài Đặt.")
                exit(1)
        except Exception as e:
            print(f"[LỖI] Không thể kết nối tới server: {e}")
            exit(1)

        with open(CONFIG_FILE, 'w', encoding='utf-8') as f:
            json.dump(config, f, indent=4)
        print(f"[*] Đã lưu cấu hình vào {CONFIG_FILE}.")
        return config

    with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
        return json.load(f)

# Giá trị mặc định để import module (test) không cần config; apply_config() đặt giá trị thật
SERVER_URL = ""
BRANCH_ID = ""
ROOM_ID = ""
WATCH_FOLDER = ""
PASSWORD = ""
QUALITY = 80
MAX_WIDTH = 1200
ARCHIVE_FOLDER = ""
UPLOAD_WORKERS = 3
RESCAN_INTERVAL = 30
AUTO_UPDATE = True
# Thư mục đã dùng cho 1 khách mà chừng này giờ sau lại có ảnh mới = khách khác dùng lại tên thư mục
SESSION_REUSE_SECONDS = 3 * 3600
WATCH_FOLDER_EXISTED = False

def apply_config(config):
    global SERVER_URL, BRANCH_ID, ROOM_ID, WATCH_FOLDER, PASSWORD, QUALITY, MAX_WIDTH, ARCHIVE_FOLDER
    global UPLOAD_WORKERS, RESCAN_INTERVAL, AUTO_UPDATE, SESSION_REUSE_SECONDS
    SERVER_URL = config["server_url"].rstrip('/')
    BRANCH_ID = config["branch_id"]
    ROOM_ID = config.get("room_id", "")
    WATCH_FOLDER = config["watch_folder"]
    # Đường dẫn tương đối tính theo thư mục cài đặt, không phụ thuộc thư mục đang đứng khi chạy
    if not os.path.isabs(WATCH_FOLDER):
        WATCH_FOLDER = os.path.normpath(os.path.join(BASE_DIR, WATCH_FOLDER))
    PASSWORD = config.get("password", "")
    QUALITY = config.get("compress_quality", 80)
    MAX_WIDTH = config.get("max_width", 1200)
    ARCHIVE_FOLDER = os.path.join(BASE_DIR, BRANCH_ID, ROOM_ID)
    # Số luồng upload song song (vừa đủ nhanh, không làm nghẽn mạng/CPU máy chụp)
    UPLOAD_WORKERS = max(1, int(config.get("upload_workers", 3)))
    # Chu kỳ quét lại thư mục (giây): bắt các file watchdog bỏ sót và thử lại file upload lỗi
    RESCAN_INTERVAL = max(10, int(config.get("rescan_interval", 30)))
    AUTO_UPDATE = bool(config.get("auto_update", True)) and os.environ.get("MME_SYNC_NO_UPDATE") != "1"
    SESSION_REUSE_SECONDS = max(1800, int(float(config.get("session_reuse_hours", 3)) * 3600))
    if config.get("update_url"):
        global UPDATE_URL
        UPDATE_URL = str(config["update_url"])

class _Tee:
    """Ghi log ra cả console và file (script chạy ẩn nên không xem được console).
    - Ghi ra console qua một luồng riêng: console bị kẹt (QuickEdit, cửa sổ bị chọn chữ) không làm
      đứng cả tool, log thừa thì bỏ bớt trên màn hình nhưng file log vẫn đủ.
    - File log quá 5MB thì đổi tên thành .old và mở file mới (chỉ bộ giám sát ghi file này)."""
    MAX_BYTES = 5 * 1024 * 1024

    def __init__(self, stream, path, colorize=False):
        self.stream = stream
        self.colorize = colorize
        self.path = path
        self.lock = threading.Lock()
        self.file = None
        self._writes = 0
        self._rotate_if_big()
        self._open()
        self._console = Queue(maxsize=2000)
        threading.Thread(target=self._console_loop, name="console-log", daemon=True).start()

    def _open(self):
        try:
            self.file = open(self.path, 'a', encoding='utf-8')
        except Exception:
            self.file = None

    def _rotate_if_big(self):
        try:
            if os.path.exists(self.path) and os.path.getsize(self.path) > self.MAX_BYTES:
                if self.file:
                    self.file.close()
                    self.file = None
                os.replace(self.path, self.path + ".old")
        except Exception:
            pass

    def _console_loop(self):
        while True:
            data = self._console.get()
            try:
                if self.colorize:
                    data = "\n".join(colorize_line(l) if l else l for l in data.split("\n"))
                if self.stream:
                    self.stream.write(data)
                    self.stream.flush()
            except Exception:
                pass

    def write(self, data):
        if self.stream:
            try:
                self._console.put_nowait(data)
            except Exception:
                pass
        with self.lock:
            self._writes += 1
            if self._writes % 500 == 0:
                self._rotate_if_big()
                if self.file is None:
                    self._open()
            if self.file:
                try:
                    self.file.write(data)
                    self.file.flush()
                except Exception:
                    pass

    def flush(self):
        pass

def log(msg):
    # Ghi cả dòng trong 1 lần write: print() ghi nội dung và "\n" riêng nên 3 luồng upload làm log dính dòng
    try:
        sys.stdout.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
        sys.stdout.flush()
    except Exception:
        pass

# --- AN TOÀN ĐƯỜNG DẪN ---
def norm_path(path):
    return os.path.normcase(os.path.abspath(path))

def nfc(name):
    # Chuẩn hoá Unicode NFC: cùng một tên tiếng Việt gõ bằng bảng mã "dựng sẵn" hay "tổ hợp"
    # vẫn ra đúng một phiên trên server (server so sánh tên phiên theo từng byte)
    return unicodedata.normalize('NFC', name)

def is_inside_folder(child_path, parent_path):
    """Kiểm tra child_path có nằm trong parent_path không (chuẩn hóa an toàn trên Windows/Linux)."""
    try:
        child = norm_path(child_path)
        parent = norm_path(parent_path)
        return os.path.commonpath([child, parent]) == parent
    except Exception:
        return False

def _read_json(path, backup=True):
    for p in ((path, path + ".bak") if backup else (path,)):
        if not os.path.exists(p):
            continue
        try:
            with open(p, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception as e:
            print(f"[CẢNH BÁO] Không đọc được {p}: {e}")
    return None

def _write_json_atomic(path, data, backup=True):
    """Ghi atomic (file tạm + replace) để file không bao giờ bị hỏng giữa chừng."""
    tmp_path = path + ".tmp"
    try:
        with open(tmp_path, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=1, ensure_ascii=False, sort_keys=True)
        if backup and os.path.exists(path):
            shutil.copyfile(path, path + ".bak")
        os.replace(tmp_path, path)
    except Exception as e:
        print(f"[CẢNH BÁO] Không thể lưu {os.path.basename(path)}: {e}")

# --- DANH SÁCH FILE ĐÃ UPLOAD ---
# Nhớ theo đường dẫn + kích thước + giờ sửa. Trước bản 2.0 chỉ nhớ đường dẫn, nên thư mục mới trùng tên
# thư mục cũ (vd khách "Linh" hôm trước và hôm nay) với file cùng tên 01.jpg... bị bỏ qua, không ảnh nào lên web.
processed_files = {}            # norm_path -> [kích thước, mtime]
processed_files_lock = threading.Lock()

def file_fingerprint(path):
    st = os.stat(path)
    return [st.st_size, int(st.st_mtime)]

def load_processed_files():
    """Trả về (dict file đã upload, danh sách đường dẫn kiểu cũ nếu vừa chuyển từ định dạng < 2.0)."""
    data = _read_json(PROCESSED_DB_FILE)
    if isinstance(data, dict) and isinstance(data.get("files"), dict):
        return {norm_path(k): v for k, v in data["files"].items()}, []
    if isinstance(data, list):
        # Định dạng cũ chỉ có đường dẫn: file còn trên máy thì lấy dấu vân tay hiện tại (coi như đã upload,
        # đúng như bản cũ), file đã xoá thì bỏ. Đường dẫn cũ vẫn được trả về để nhận ra thư mục đã từng dùng.
        files, legacy = {}, []
        for p in data:
            np_ = norm_path(p)
            legacy.append(np_)
            try:
                files[np_] = file_fingerprint(np_)
            except OSError:
                pass
        return files, legacy
    return {}, []

def save_processed_files():
    """Phải gọi khi đang giữ processed_files_lock."""
    _write_json_atomic(PROCESSED_DB_FILE, {"version": 2, "files": processed_files})

def is_file_processed(file_path):
    """Đã upload đúng nội dung này chưa. File cùng đường dẫn nhưng khác kích thước/giờ sửa = file mới."""
    abs_path = norm_path(file_path)
    with processed_files_lock:
        fp = processed_files.get(abs_path)
    if fp is None:
        return False
    try:
        return list(file_fingerprint(abs_path)) == list(fp)
    except OSError:
        return True  # File đã biến mất: không còn gì để làm

def mark_processed(abs_path, fingerprint):
    with processed_files_lock:
        processed_files[abs_path] = list(fingerprint)
        save_processed_files()

def prune_processed_files():
    """Bỏ các file đã bị xoá khỏi máy khỏi danh sách đã xử lý, để file này không phình mãi theo thời gian.
    Chỉ dọn file nằm trong thư mục chụp, và chỉ khi thư mục chụp có sẵn từ trước khi script chạy
    (ổ ngoài/ổ mạng chưa kết nối -> thư mục rỗng -> không được xoá nhầm cả danh sách)."""
    if not WATCH_FOLDER_EXISTED or not os.path.isdir(WATCH_FOLDER):
        return 0
    with processed_files_lock:
        missing = [p for p in processed_files
                   if is_inside_folder(p, WATCH_FOLDER) and not os.path.exists(p)]
        if missing:
            for p in missing:
                processed_files.pop(p, None)
            save_processed_files()
    return len(missing)

# --- THƯ MỤC KHÁCH -> TÊN PHIÊN TRÊN WEB ---
# Mỗi thư mục con trong thư mục chụp là 1 khách (1 phiên). Tool nhớ thư mục nào đã gửi lên với tên phiên nào.
# Thư mục bị xoá rồi tạo lại cùng tên, hoặc để lâu rồi dùng lại cho khách khác -> gửi lên với tên phiên mới
# (vd "Linh_2711") thay vì đè lên ảnh của khách cũ trên web.
session_folders = {}            # norm_path(thư mục) -> {name, session, ctime, last_upload, new_until}
session_db_lock = threading.Lock()
MAX_SESSION_RECORDS = 3000

def folder_created_time(path):
    """Thời điểm thư mục được tạo. Windows: st_birthtime (Python 3.12+) hoặc st_ctime; macOS: st_birthtime.
    Linux không có -> None (khi đó chỉ dựa vào thời gian không dùng để nhận ra khách mới)."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    birth = getattr(st, 'st_birthtime', None)
    if birth:
        return float(birth)
    if os.name == 'nt':
        return float(st.st_ctime)
    return None

def save_session_folders():
    """Phải gọi khi đang giữ session_db_lock."""
    if len(session_folders) > MAX_SESSION_RECORDS:
        oldest = sorted(session_folders, key=lambda k: session_folders[k].get("seen", 0))
        for k in oldest[:len(session_folders) - MAX_SESSION_RECORDS]:
            session_folders.pop(k, None)
    _write_json_atomic(SESSION_DB_FILE, {"version": 1, "folders": session_folders})

def folder_parts(file_path):
    """Các phần đường dẫn của file tính từ thư mục chụp. Đường dẫn watchdog báo có thể khác cách viết
    của thư mục chụp (ổ ánh xạ, junction/symlink, macOS /var -> /private/var) -> so lại bằng đường dẫn
    thật, nếu không tên phiên sẽ thành '..' (ảnh lên web sai phiên)."""
    try:
        rel = os.path.relpath(file_path, WATCH_FOLDER)
    except ValueError:  # Windows: khác ổ đĩa
        rel = os.pardir
    if rel == os.pardir or rel.startswith(os.pardir + os.sep):
        try:
            rel = os.path.relpath(os.path.realpath(file_path), os.path.realpath(WATCH_FOLDER))
        except (ValueError, OSError):
            pass
    return os.path.normpath(rel).split(os.sep)

def canonical_path(file_path):
    """Viết lại đường dẫn file theo đúng thư mục chụp trong config, để file do watchdog báo và file do
    vòng quét tìm thấy luôn cùng một khoá (không thì tắt/bật lại tool sẽ upload lại ảnh cũ)."""
    if not WATCH_FOLDER:
        return file_path
    parts = folder_parts(file_path)
    if not parts or parts[0] == os.pardir or os.path.isabs(parts[0]):
        return file_path
    return os.path.join(WATCH_FOLDER, *parts)

def load_session_folders(legacy_paths=()):
    """Đọc danh sách thư mục đã gửi lên. Lần đầu chạy bản 2.0 (chưa có file): ghi nhận các thư mục đang có
    là phiên đang dùng (giữ nguyên tên), và các thư mục đã từng upload nhưng nay đã xoá là "đã dùng"
    (ctime = -1) -> tạo lại cùng tên sẽ được đặt tên phiên mới."""
    data = _read_json(SESSION_DB_FILE)
    if isinstance(data, dict) and isinstance(data.get("folders"), dict):
        return data["folders"], False
    now = time.time()
    folders = {}
    if WATCH_FOLDER and os.path.isdir(WATCH_FOLDER):
        for entry in os.scandir(WATCH_FOLDER):
            if entry.is_dir() and not is_inside_folder(entry.path, ARCHIVE_FOLDER):
                name = nfc(entry.name)
                folders[norm_path(entry.path)] = {"name": name, "session": name,
                                                  "ctime": folder_created_time(entry.path),
                                                  "last_upload": now, "seen": now, "new_until": 0}
    for p in legacy_paths:
        if not WATCH_FOLDER or not is_inside_folder(p, WATCH_FOLDER):
            continue
        parts = folder_parts(p)
        if len(parts) < 2:
            continue
        key = norm_path(os.path.join(WATCH_FOLDER, parts[0]))
        if key not in folders:
            name = nfc(parts[0])
            folders[key] = {"name": name, "session": name, "ctime": -1,
                            "last_upload": 0, "seen": 0, "new_until": 0}
    return folders, True

def unique_session_id(name, used):
    base = f"{name}_{time.strftime('%d%m')}"
    candidate, n = base, 2
    while candidate in used:
        candidate = f"{base}_{n}"
        n += 1
    return candidate

def folder_key_for(file_path):
    """(khoá thư mục, tên thư mục gốc) của file; (None, None) nếu file nằm thẳng trong thư mục chụp."""
    parts = folder_parts(file_path)
    if len(parts) < 2:
        return None, None
    return norm_path(os.path.join(WATCH_FOLDER, parts[0])), parts[0]

def resolve_session(file_path):
    """Tên phiên trên web cho file này -> (session_id, khoá thư mục, thư mục mới xuất hiện hay không)."""
    key, raw_name = folder_key_for(file_path)
    if key is None:
        return "default", None, False
    name = nfc(raw_name)
    ctime = folder_created_time(os.path.join(WATCH_FOLDER, raw_name))
    now = time.time()
    with session_db_lock:
        rec = session_folders.get(key)
        reason = None
        if rec is not None:
            old_ctime = rec.get("ctime")
            same_folder = ctime is None or (old_ctime is not None and abs(old_ctime - ctime) < 2)
            last_upload = rec.get("last_upload") or 0
            reused = bool(last_upload) and now - last_upload > SESSION_REUSE_SECONDS
            if same_folder and not reused:
                return rec["session"], key, now < rec.get("new_until", 0)
            reason = ("thư mục được tạo lại" if not same_folder
                      else f"thư mục để {int((now - last_upload) / 3600)} giờ rồi mới có ảnh mới")
        used = {r.get("session") for r in session_folders.values()}
        session_id = name if (rec is None and name not in used) else unique_session_id(name, used)
        if session_id != name:
            log(f"[!] Thư mục \"{name}\" trùng tên một khách đã upload trước đó"
                f"{' (' + reason + ')' if reason else ''}. Ảnh sẽ lên web với tên phiên mới: \"{session_id}\".")
        session_folders[key] = {"name": name, "session": session_id, "ctime": ctime,
                                "last_upload": 0, "seen": now, "new_until": now + FOLDER_NEW_WINDOW}
        save_session_folders()
        return session_id, key, True

def current_session(folder_key, fallback):
    """Tên phiên hiện tại của thư mục (có thể vừa bị server đổi), dùng khi file đã nằm trong hàng đợi."""
    if folder_key is None:
        return fallback, False
    with session_db_lock:
        rec = session_folders.get(folder_key)
        if not rec:
            return fallback, False
        return rec["session"], time.time() < rec.get("new_until", 0)

def remap_session(folder_key, session_id):
    """Server báo tên phiên này đã thuộc về khách trước -> dùng tên server đưa cho cả thư mục."""
    if folder_key is None:
        return
    with session_db_lock:
        rec = session_folders.get(folder_key)
        if rec:
            rec["session"] = session_id
            rec["new_until"] = 0
            save_session_folders()

def touch_folder_upload(folder_key):
    if folder_key is None:
        return
    with session_db_lock:
        rec = session_folders.get(folder_key)
        if rec:
            rec["last_upload"] = rec["seen"] = time.time()
            # Không lưu file ở đây (mỗi ảnh 1 lần ghi là thừa); vòng giám sát lưu định kỳ

def wait_for_file_stable(file_path, stable_seconds=2.0, poll_interval=0.5, max_wait=120):
    """Chờ file ghi xong hoàn toàn trước khi đọc."""
    filename = os.path.basename(file_path)
    try:
        st = os.stat(file_path)
        # Trên Windows, st_ctime là thời điểm TẠO file. Khi copy file, mtime được giữ nguyên
        # từ file gốc (cũ) nhưng ctime là lúc copy -> phải dùng cả hai, nếu không sẽ đọc file đang copy dở.
        last_change = max(st.st_mtime, st.st_ctime)
        if st.st_size > 0 and (time.time() - last_change) >= stable_seconds:
            return True
    except OSError:
        return False

    start = time.time()
    last_sig = None
    stable_since = None

    while time.time() - start < max_wait:
        try:
            st = os.stat(file_path)
            sig = (st.st_size, st.st_mtime)
        except OSError:
            if not os.path.exists(file_path):
                return False
            time.sleep(poll_interval)
            continue

        if sig == last_sig and st.st_size > 0:
            if stable_since is None:
                stable_since = time.time()
            elif time.time() - stable_since >= stable_seconds:
                return True
        else:
            stable_since = None
            last_sig = sig

        time.sleep(poll_interval)

    log(f"    [CẢNH BÁO] {filename}: chờ quá {max_wait}s mà file chưa ghi xong.")
    return False

# --- TRẠNG THÁI (cho tiêu đề cửa sổ, mmephoto status, heartbeat) ---
stats_lock = threading.Lock()
stats = {
    "started_at": time.time(),
    "uploaded": 0,
    "last_upload_at": None,
    "last_error": None,
    "last_error_at": None,
    "net_down_since": None,
    "last_progress_at": time.time(),   # lần gần nhất 1 luồng upload xử lý xong 1 file (thành công hay lỗi)
    "idle_seen_at": time.time(),       # lần gần nhất thấy hàng đợi trống
    "last_file_seen_at": 0,            # lần gần nhất có file mới vào hàng đợi
    "last_rescan_at": time.time(),
}
worker_busy = {}                       # tên luồng -> (file, thời điểm bắt đầu) | None

def note_error(msg, network=False):
    with stats_lock:
        stats["last_error"] = msg[:300]
        stats["last_error_at"] = time.time()
        if network and not stats["net_down_since"]:
            stats["net_down_since"] = time.time()

def note_upload_ok(desc=None):
    with stats_lock:
        stats["uploaded"] += 1
        stats["last_upload_file"] = desc
        stats["last_upload_at"] = time.time()
        stats["net_down_since"] = None

# --- HTTP ---
_thread_local = threading.local()

def http():
    """Mỗi luồng một Session riêng để tái sử dụng kết nối (keep-alive), nhanh hơn tạo kết nối mới mỗi request."""
    s = getattr(_thread_local, "session", None)
    if s is None:
        s = requests.Session()
        _thread_local.session = s
    return s

def url_segment(value):
    """Mã hoá 1 đoạn đường dẫn URL. Tên thư mục có '#', '?', '%' mà không mã hoá sẽ làm URL bị cắt
    (vd 'khach #3' thành 'khach ') -> ảnh lên R2 nhưng server ghi nhận sai phiên, web hiện ảnh hỏng."""
    return quote(str(value), safe='')

def server_headers():
    return {'Authorization': f"Bearer {PASSWORD}"} if PASSWORD else {}

def post_json_with_retry(url, payload, label, attempts=3, timeout=15):
    """POST tới server, retry khi lỗi mạng / HTTP 5xx / 429. Trả về response hoặc None."""
    for attempt in range(1, attempts + 1):
        try:
            r = http().post(url, json=payload, headers=server_headers(), timeout=timeout)
            if r.ok:
                return r
            log(f"    [LỖI] {label}: HTTP {r.status_code} (lần {attempt}/{attempts}): {r.text[:200]}")
            note_error(f"{label}: HTTP {r.status_code}")
            if r.status_code < 500 and r.status_code != 429:
                return None  # Lỗi 4xx (sai dữ liệu) thì thử lại cũng vô ích
        except requests.exceptions.RequestException as e:
            log(f"    [LỖI] {label}: lỗi mạng (lần {attempt}/{attempts}): {e}")
            note_error(f"{label}: lỗi mạng: {e}", network=True)
        if attempt < attempts:
            time.sleep(2 * attempt)
    return None

def upload_to_r2(put_url, filename, data=None, file_path=None, content_type='application/octet-stream'):
    """PUT lên R2 qua pre-signed URL. Nếu truyền file_path thì stream thẳng từ ổ cứng, không nạp cả file vào RAM.
    Không gửi header Authorization (sẽ làm hỏng chữ ký của pre-signed URL)."""
    if not put_url:
        log(f"    [LỖI R2] {filename}: server không trả về URL upload.")
        note_error(f"{filename}: server không trả về URL upload")
        return False
    for attempt in range(1, 4):
        try:
            if file_path:
                with open(file_path, 'rb') as f:
                    r = http().put(put_url, data=f, headers={'Content-Type': content_type}, timeout=(10, 120))
            else:
                r = http().put(put_url, data=data, headers={'Content-Type': content_type}, timeout=(10, 120))
            if r.ok:
                return True
            log(f"    [LỖI R2] {filename}: HTTP {r.status_code} (lần {attempt}/3): {r.text[:200]}")
            note_error(f"R2 {filename}: HTTP {r.status_code}")
        except (requests.exceptions.RequestException, OSError) as e:
            log(f"    [LỖI R2] {filename}: lỗi mạng (lần {attempt}/3): {e}")
            note_error(f"R2 {filename}: lỗi mạng: {e}", network=True)
        if attempt < 3:
            time.sleep(2 * attempt)
    return False

def make_thumbnail(file_path):
    from PIL import ImageOps
    with Image.open(file_path) as img:
        # Với JPEG: giải mã thẳng ở 1/2, 1/4... độ phân giải (vẫn >= MAX_WIDTH mỗi chiều)
        # thay vì giải mã đủ 24MP rồi mới thu nhỏ -> nhanh ~3 lần, đỡ CPU máy chụp
        img.draft('RGB', (MAX_WIDTH, MAX_WIDTH))
        try:
            img = ImageOps.exif_transpose(img)
        except Exception:
            pass
        # Đảm bảo hệ màu RGB/RGBA để tương thích với WebP
        if img.mode not in ('RGB', 'RGBA'):
            img = img.convert('RGB')
        if img.width > MAX_WIDTH:
            new_h = int(img.height * MAX_WIDTH / float(img.width))
            resample_filter = getattr(getattr(Image, 'Resampling', Image), 'BICUBIC', Image.BICUBIC)
            img = img.resize((MAX_WIDTH, new_h), resample_filter)
        thumb_io = io.BytesIO()
        # method=3: cân bằng giữa tốc độ nén và CPU
        img.save(thumb_io, format="WEBP", quality=QUALITY, method=3)
        return thumb_io.getvalue()

def process_and_upload(file_path, room_id, session_id, seq=None, folder_key=None):
    """Trả về True nếu file đã được xử lý xong (hoặc không cần xử lý nữa), False nếu cần thử lại sau.
    session_id là tên phiên lúc xếp hàng (cũng là khoá giữ thứ tự ảnh); tên gửi lên server lấy lại
    từ danh sách thư mục vì server có thể vừa đổi tên phiên cho cả thư mục."""
    abs_path = norm_path(file_path)
    if is_file_processed(file_path):
        return True

    filename = os.path.basename(file_path)
    send_session, folder_new = current_session(folder_key, session_id)
    tag = f"[{send_session}/{filename}]"
    log(f"[>] {tag} Phát hiện file — đang kiểm tra ghi file...")

    # ── BƯỚC 1: Chờ file ghi xong ──
    if not wait_for_file_stable(file_path):
        if not os.path.exists(file_path):
            log(f"    {tag} File đã biến mất. Bỏ qua.")
            return True
        return False

    try:
        fingerprint = file_fingerprint(file_path)
    except OSError:
        return not os.path.exists(file_path)
    file_size_kb = fingerprint[0] / 1024

    ext = os.path.splitext(filename)[1].lower()
    mime_type = {'.png': 'image/png', '.webp': 'image/webp',
                 '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg'}.get(ext, 'application/octet-stream')

    # ── BƯỚC 2: Tạo thumbnail ──
    thumb_bytes = None
    thumb_name = f"{os.path.splitext(filename)[0]}_thumb.webp"
    if not filename.startswith('00_frame') and ext in ('.jpg', '.jpeg', '.png', '.webp'):
        try:
            thumb_bytes = make_thumbnail(file_path)
        except Exception as e:
            log(f"    [CẢNH BÁO] {tag} Không thể tạo thumbnail: {e}")

    # ── BƯỚC 3: Xin pre-signed URL ──
    # folderIsNew: thư mục vừa xuất hiện -> server (bản mới) đổi tên phiên nếu tên này đã thuộc về khách
    # trước và trả về trong "session". Server cũ bỏ qua 2 trường này.
    filenames_to_request = [filename] + ([thumb_name] if thumb_bytes else [])
    res = post_json_with_retry(f"{SERVER_URL}/api/get-presigned-urls", {
        "branch": BRANCH_ID,
        "room": room_id,
        "session": send_session,
        "filenames": filenames_to_request,
        "folderIsNew": bool(folder_new),
        "clientVersion": VERSION,
    }, f"{tag} Lấy URL chữ ký")
    if res is None:
        return False
    try:
        body = res.json() or {}
        urls_data = body.get('urls', {}) or {}
    except ValueError:
        log(f"    [LỖI] {tag} Server trả về dữ liệu không hợp lệ: {res.text[:200]}")
        return False
    server_session = body.get('session')
    if isinstance(server_session, str) and server_session and server_session != send_session:
        log(f"[!] {tag} Tên phiên \"{send_session}\" đã thuộc về khách trước trên web -> "
            f"server đổi thành \"{server_session}\" cho cả thư mục.")
        remap_session(folder_key, server_session)
        send_session = server_session
        tag = f"[{send_session}/{filename}]"

    # ── BƯỚC 4: Upload lên R2 ──
    log(f"    {tag} Đang đẩy ảnh gốc ({file_size_kb:.0f} KB) lên R2...")
    if not upload_to_r2(urls_data.get(filename), filename, file_path=file_path, content_type=mime_type):
        return False

    thumb_ok = False
    if thumb_bytes and urls_data.get(thumb_name):
        thumb_ok = upload_to_r2(urls_data.get(thumb_name), thumb_name, data=thumb_bytes, content_type='image/webp')
        if not thumb_ok:
            log(f"    [CẢNH BÁO] {tag} Upload thumbnail thất bại (ảnh gốc vẫn OK).")

    # ── BƯỚC 5: Báo server. Nếu server không ghi nhận, ảnh sẽ KHÔNG hiện trên web -> phải thử lại ──
    if seq is not None:
        order_wait_turn(session_id, seq)  # giữ đúng thứ tự ảnh trên web
    notify_url = f"{SERVER_URL}/api/notify-r2-upload/{url_segment(BRANCH_ID)}/{url_segment(room_id)}/{url_segment(send_session)}"
    if post_json_with_retry(notify_url, {"filename": filename}, f"{tag} Thông báo server") is None:
        return False
    if thumb_ok:
        post_json_with_retry(notify_url, {"filename": thumb_name}, f"{tag} Thông báo thumbnail")

    # ── BƯỚC 6: Lưu bản sao ảnh gốc sang Archive ──
    try:
        session_archive_dir = os.path.join(ARCHIVE_FOLDER, send_session)
        os.makedirs(session_archive_dir, exist_ok=True)
        shutil.copy2(file_path, os.path.join(session_archive_dir, filename))
    except Exception as e:
        log(f"    [CẢNH BÁO] {tag} Không thể lưu bản sao: {e}")

    # Chỉ đánh dấu hoàn thành khi đã upload + server ghi nhận thành công. Lưu dấu vân tay LÚC ĐỌC file:
    # nếu file bị ghi đè trong lúc upload thì lần quét sau thấy khác và upload lại.
    mark_processed(abs_path, fingerprint)
    touch_folder_upload(folder_key)
    note_upload_ok(f"{send_session}/{filename}")
    log(f"    [OK] {tag} Đã lên web.")
    return True

# --- GIỮ ĐÚNG THỨ TỰ ẢNH ---
# Upload lên R2 chạy song song (nhanh), nhưng bước báo server (quyết định thứ tự ảnh trên web)
# chạy theo đúng thứ tự file được phát hiện trong từng phiên. Không có bước này, 3 luồng song song
# làm ảnh hiện lộn xộn (01, 03, 02...). Chờ tối đa ORDER_WAIT giây để 1 file lỗi không chặn cả phiên.
ORDER_WAIT = 60
_order_cv = threading.Condition()
_order_next_seq = {}     # session -> số thứ tự sẽ cấp tiếp
_order_pending = {}      # session -> các số thứ tự chưa xong

def order_ticket(session_id):
    with _order_cv:
        seq = _order_next_seq.get(session_id, 0)
        _order_next_seq[session_id] = seq + 1
        _order_pending.setdefault(session_id, set()).add(seq)
        return seq

def order_wait_turn(session_id, seq):
    deadline = time.time() + ORDER_WAIT
    with _order_cv:
        while True:
            pending = _order_pending.get(session_id, set())
            if not any(s < seq for s in pending):
                return
            remaining = deadline - time.time()
            if remaining <= 0:
                return
            _order_cv.wait(timeout=min(remaining, 1.0))

def order_done(session_id, seq):
    with _order_cv:
        _order_pending.get(session_id, set()).discard(seq)
        _order_cv.notify_all()

# --- HÀNG ĐỢI + NHIỀU WORKER ---
upload_queue = Queue()
# File đang nằm trong hàng đợi hoặc đang upload (chống xếp hàng trùng)
queued_files = set()
# File upload lỗi: abs_path -> (số lần lỗi, thời điểm được thử lại)
failed_files = {}
queue_state_lock = threading.Lock()
_skip_logged = set()
_skip_lock = threading.Lock()

def log_skip_once(abs_path, reason):
    """Ghi log 1 lần cho mỗi file bị bỏ qua, để nhìn log là biết vì sao ảnh không lên web."""
    with _skip_lock:
        if abs_path in _skip_logged:
            return
        if len(_skip_logged) > 20000:
            _skip_logged.clear()
        _skip_logged.add(abs_path)
    log(f"[-] Bỏ qua {os.path.basename(os.path.dirname(abs_path))}/{os.path.basename(abs_path)}: {reason}")

def enqueue_file(file_path, from_event=False):
    """Thêm file vào hàng đợi nếu chưa xử lý, chưa nằm trong hàng đợi và không đang trong thời gian chờ thử lại.
    from_event: gọi từ watchdog (có thao tác thật trên file) -> ghi log khi bỏ qua. Vòng quét định kỳ
    gọi với False để không ghi log lặp lại cho hàng nghìn file cũ."""
    file_path = canonical_path(file_path)
    ext = os.path.splitext(file_path)[1].lower()
    abs_path = norm_path(file_path)
    if ext not in IMAGE_EXTS:
        if ext in UNSUPPORTED_PHOTO_EXTS:
            log_skip_once(abs_path, f"đuôi {ext} không được hỗ trợ (chỉ nhận {', '.join(IMAGE_EXTS)}). "
                                    "Hãy xuất ảnh dạng JPG.")
        return False
    if is_inside_folder(abs_path, ARCHIVE_FOLDER):
        if from_event:
            log_skip_once(abs_path, "nằm trong thư mục sao lưu của tool (không phải thư mục chụp).")
        return False
    if is_file_processed(abs_path):
        if from_event:
            log_skip_once(abs_path, "đã upload trước đó, nội dung không đổi.")
        return False
    with queue_state_lock:
        if abs_path in queued_files:
            return False
        fail = failed_files.get(abs_path)
        if fail and time.time() < fail[1]:
            return False
        queued_files.add(abs_path)
        # Cấp số thứ tự và xếp hàng trong cùng một khoá: watchdog và luồng quét định kỳ có thể cùng thêm
        # file của một phiên; nếu tách rời, file số lớn có thể vào hàng trước file số nhỏ.
        session_id, folder_key, _ = resolve_session(file_path)
        upload_queue.put((file_path, ROOM_ID, session_id, order_ticket(session_id), folder_key))
    with stats_lock:
        stats["last_file_seen_at"] = time.time()
    return True

def worker_loop():
    name = threading.current_thread().name
    while True:
        item = upload_queue.get()
        if item is None:
            break
        file_path, room_id, session_id, seq, folder_key = item
        abs_path = norm_path(file_path)
        worker_busy[name] = (file_path, time.time())
        ok = False
        try:
            ok = process_and_upload(file_path, room_id, session_id, seq, folder_key)
        except Exception as e:
            log(f"    [LỖI] Xử lý thất bại {file_path}: {e}")
            note_error(f"Xử lý thất bại {os.path.basename(file_path)}: {e}")
        finally:
            worker_busy[name] = None
            with stats_lock:
                stats["last_progress_at"] = time.time()
            order_done(session_id, seq)
            with queue_state_lock:
                queued_files.discard(abs_path)
                if ok:
                    failed_files.pop(abs_path, None)
                else:
                    # Backoff tăng dần: 15s, 30s, 60s ... tối đa 5 phút. Lần quét định kỳ sau sẽ tự thử lại.
                    count = failed_files.get(abs_path, (0, 0))[0] + 1
                    delay = min(15 * (2 ** (count - 1)), 300)
                    failed_files[abs_path] = (count, time.time() + delay)
                    log(f"    [THỬ LẠI] {os.path.basename(file_path)}: lỗi lần {count}, sẽ thử lại sau {delay}s.")
            upload_queue.task_done()

def natural_key(name):
    """'ảnh_2' đứng trước 'ảnh_10' (so số theo giá trị, không theo từng ký tự)."""
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r'(\d+)', name)]

def capture_order_key(file_path):
    """Thứ tự chụp = thời điểm ảnh được ghi (mtime). Chép file sang thư mục khác vẫn giữ mtime gốc
    của máy ảnh. Trùng thời điểm (chụp liên tiếp trong cùng 1 giây) thì xếp theo số trong tên file."""
    try:
        mtime = int(os.path.getmtime(file_path))
    except OSError:
        mtime = 0
    return (mtime, natural_key(os.path.basename(file_path)))

def scan_existing_files(verbose=True):
    if verbose:
        log(f"[*] Đang quét tất cả thư mục & thư mục con trong {WATCH_FOLDER}...")
    found = []
    for root, dirs, files in os.walk(WATCH_FOLDER):
        if is_inside_folder(root, ARCHIVE_FOLDER):
            dirs[:] = []
            continue
        found.extend(os.path.join(root, f) for f in files)

    # Xếp theo thư mục khách, rồi theo thứ tự chụp. Không sắp theo chữ cái: tên kiểu "_1, _2 ... _10"
    # sẽ ra "_1, _10, _11 ... _2".
    found.sort(key=lambda p: (folder_key_for(p)[0] or "", capture_order_key(p)))
    count_queued = 0
    for file_path in found:
        if enqueue_file(file_path):
            count_queued += 1
    with stats_lock:
        stats["last_rescan_at"] = time.time()

    if count_queued > 0:
        log(f"[*] Đã thêm {count_queued} file cần đồng bộ vào hàng đợi.")
    elif verbose:
        log(f"[*] Không có file mới nào cần xử lý trong {WATCH_FOLDER}.")

def rescan_loop():
    """Watchdog trên Windows có thể RỚT sự kiện khi nhiều file được ghi/copy cùng lúc (tràn buffer).
    Quét lại định kỳ đảm bảo không file nào bị bỏ sót, đồng thời thử lại các file upload lỗi."""
    while True:
        time.sleep(RESCAN_INTERVAL)
        try:
            scan_existing_files(verbose=False)
        except Exception as e:
            log(f"[LỖI] Quét định kỳ thất bại: {e}")
            with stats_lock:
                stats["last_rescan_at"] = time.time()  # vòng quét vẫn sống, chỉ lần này lỗi

class PhotoHandler(FileSystemEventHandler):
    def on_created(self, event):
        if not event.is_directory:
            enqueue_file(event.src_path, from_event=True)

    def on_modified(self, event):
        if not event.is_directory:
            enqueue_file(event.src_path, from_event=True)

    def on_moved(self, event):
        if not event.is_directory:
            enqueue_file(event.dest_path, from_event=True)

# --- TỰ GIÁM SÁT: TRẠNG THÁI, TIÊU ĐỀ CỬA SỔ, PHÁT HIỆN KẸT ---
observer = None

def status_snapshot(now=None):
    now = now or time.time()
    busy = [(os.path.basename(b[0]), int(now - b[1])) for b in list(worker_busy.values()) if b]
    with stats_lock:
        s = dict(stats)
    with queue_state_lock:
        failed = len(failed_files)
    net_down = bool(s["net_down_since"]) and now - s["net_down_since"] > 30
    pending = upload_queue.qsize()
    state = "LỖI MẠNG" if net_down else ("ĐANG TẢI" if pending or busy else "OK")
    return {
        "version": VERSION,
        "state": state,
        "branch": BRANCH_ID,
        "room": ROOM_ID,
        "pid": os.getpid(),
        "host": socket.gethostname(),
        "startedAt": s["started_at"],
        "uptimeSec": int(now - s["started_at"]),
        "queue": pending,
        "busy": len(busy),
        "busyFiles": [f"{name} ({sec}s)" for name, sec in busy],
        "failed": failed,
        "uploaded": s["uploaded"],
        "lastUploadAt": s["last_upload_at"],
        "lastUploadFile": s.get("last_upload_file"),
        "supervisorPid": os.getppid(),
        "lastError": s["last_error"],
        "lastErrorAt": s["last_error_at"],
        "netDownSince": s["net_down_since"],
        "watchFolder": WATCH_FOLDER,
        "watchFolderOk": os.path.isdir(WATCH_FOLDER),
        "updatedAt": now,
    }

def write_status(extra=None):
    snap = status_snapshot()
    if extra:
        snap.update(extra)
    _write_json_atomic(STATUS_FILE, snap, backup=False)
    return snap

def check_health(now=None):
    """Lý do cần tự khởi động lại, hoặc None nếu mọi thứ vẫn chạy."""
    now = now or time.time()
    for name, busy in list(worker_busy.items()):
        if busy and now - busy[1] > STUCK_BUSY_SECONDS:
            return (f"luồng {name} kẹt ở file {os.path.basename(busy[0])} "
                    f"quá {int((now - busy[1]) / 60)} phút")
    pending = upload_queue.qsize()
    busy_count = sum(1 for b in list(worker_busy.values()) if b)
    with stats_lock:
        if pending == 0 and busy_count == 0:
            stats["idle_seen_at"] = now
        since = max(stats["last_progress_at"], stats["idle_seen_at"])
        last_rescan = stats["last_rescan_at"]
    if pending > 0 and now - since > STUCK_QUEUE_SECONDS:
        return f"có {pending} file chờ nhưng {int((now - since) / 60)} phút không xử lý xong file nào"
    if now - last_rescan > max(STUCK_RESCAN_SECONDS, RESCAN_INTERVAL * 3):
        return f"vòng quét lại thư mục đứng {int((now - last_rescan) / 60)} phút"
    if observer is not None and not observer.is_alive():
        return "bộ theo dõi thư mục (watchdog) đã dừng"
    return None

def restart_process(reason):
    """Thoát với mã EXIT_RESTART: bộ giám sát cập nhật code (nếu có) rồi chạy lại tiến trình đồng bộ."""
    log(f"[TỰ KHỞI ĐỘNG LẠI] {reason}")
    try:
        write_status({"state": "ĐANG KHỞI ĐỘNG LẠI", "restartReason": reason})
        sys.stdout.flush()
    except Exception:
        pass
    os._exit(EXIT_RESTART)

def update_title(snap):
    set_console_title(f"{WINDOW_TITLE_PREFIX} v{VERSION} - {BRANCH_ID}/{ROOM_ID} - "
                      f"{snap['state']} - chờ {snap['queue'] + snap['busy']}")

def update_available():
    """Có bản mới trên GitHub chưa (chỉ tải về so sánh, không đổi file nào)."""
    if not AUTO_UPDATE:
        return False
    try:
        return bool(download_update(apply=False))
    except Exception:
        return False

def monitor_loop():
    last_prune = last_update_check = time.time()
    while True:
        time.sleep(MONITOR_INTERVAL)
        try:
            now = time.time()
            snap = write_status()
            update_title(snap)
            with session_db_lock:
                save_session_folders()
            reason = check_health(now)
            if reason:
                restart_process(reason)
            if now - last_prune > PRUNE_INTERVAL:
                last_prune = now
                removed = prune_processed_files()
                if removed:
                    log(f"[*] Đã dọn {removed} file không còn trên máy khỏi danh sách đã upload.")
            idle = (snap["queue"] == 0 and snap["busy"] == 0
                    and now - stats["last_file_seen_at"] > UPDATE_IDLE_SECONDS)
            if idle and now - last_update_check > UPDATE_CHECK_INTERVAL:
                last_update_check = now
                if update_available():
                    restart_process("có bản cập nhật mới trên GitHub (đang rảnh, không có ảnh mới)")
        except Exception as e:
            log(f"[LỖI] Vòng giám sát: {e}")

def heartbeat_loop():
    """Báo server máy này còn sống mỗi phút. Server chưa hỗ trợ (404) thì im lặng thử lại sau 1 giờ.
    Server có thể trả lệnh "restart"/"update" để khởi động lại tool từ xa."""
    told_unsupported = False
    url = f"{SERVER_URL}/api/sync-heartbeat"
    while True:
        wait = HEARTBEAT_INTERVAL
        try:
            r = http().post(url, json=status_snapshot(), headers=server_headers(), timeout=10)
            if r.status_code == 404:
                if not told_unsupported:
                    log("[i] Server chưa hỗ trợ heartbeat (bỏ qua, thử lại sau 1 giờ).")
                    told_unsupported = True
                wait = 3600
            elif r.ok:
                try:
                    command = (r.json() or {}).get("command")
                except ValueError:
                    command = None
                if command in ("restart", "update"):
                    restart_process(f"server yêu cầu {command}")
        except Exception:
            pass
        time.sleep(wait)

def run_sync():
    """Tiến trình đồng bộ: theo dõi thư mục, upload, tự giám sát."""
    global WATCH_FOLDER_EXISTED, observer, processed_files, session_folders
    # Thư mục chụp có sẵn từ trước hay vừa được tạo mới (ổ ngoài/ổ mạng chưa kết nối -> tạo rỗng).
    # Chỉ dọn danh sách file đã upload khi thư mục có sẵn, tránh xoá nhầm cả danh sách rồi tải lại toàn bộ ảnh.
    WATCH_FOLDER_EXISTED = os.path.isdir(WATCH_FOLDER)
    if not os.path.exists(WATCH_FOLDER):
        os.makedirs(WATCH_FOLDER)
        log(f"[*] Đã tạo thư mục theo dõi: {WATCH_FOLDER}")

    print(f"==================================================")
    print(f" LL PHOTOBOOTH - PC SYNC CLIENT v{VERSION}")
    print(f" Chi nhánh: {BRANCH_ID}")
    print(f" Phòng: {ROOM_ID}")
    print(f" Thư mục theo dõi: {WATCH_FOLDER}")
    print(f" Máy chủ: {SERVER_URL}")
    print(f"==================================================\n", flush=True)

    files, legacy = load_processed_files()
    with processed_files_lock:
        processed_files = files
        if legacy:
            save_processed_files()
    if legacy:
        log(f"[*] Đã chuyển danh sách {len(legacy)} file đã upload sang định dạng mới (nhớ cả kích thước, giờ sửa).")
    folders, fresh = load_session_folders(legacy)
    with session_db_lock:
        session_folders = folders
        if fresh:
            save_session_folders()
    # Ghi trạng thái ngay (trước khi quét thư mục, có thể lâu) để "mmephoto status/restart" thấy tool đã chạy
    write_status()

    # 1. Hạ độ ưu tiên CPU để máy tính không bị đơ giật ứng dụng chụp ảnh
    set_low_process_priority()

    # 2. Khởi chạy các worker upload song song
    for i in range(UPLOAD_WORKERS):
        name = f"upload-{i+1}"
        worker_busy[name] = None
        threading.Thread(target=worker_loop, name=name, daemon=True).start()

    # 3. Theo dõi thư mục ảnh mới (bật TRƯỚC khi quét để không lọt file tạo ra trong lúc quét)
    observer = Observer()
    observer.schedule(PhotoHandler(), path=WATCH_FOLDER, recursive=True)
    observer.start()

    # 4. Quét các file đã có sẵn + quét lại định kỳ + tự giám sát + báo server
    removed = prune_processed_files()
    if removed:
        log(f"[*] Đã dọn {removed} file không còn trên máy khỏi danh sách đã upload.")
    scan_existing_files()
    threading.Thread(target=rescan_loop, name="rescan", daemon=True).start()
    threading.Thread(target=monitor_loop, name="monitor", daemon=True).start()
    threading.Thread(target=heartbeat_loop, name="heartbeat", daemon=True).start()
    update_title(write_status())

    log(f"[*] Đang lắng nghe ảnh mới tại {WATCH_FOLDER} ({UPLOAD_WORKERS} luồng upload, quét lại mỗi {RESCAN_INTERVAL}s)...")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        observer.stop()
    observer.join(timeout=5)
    sys.exit(0)

def child_main():
    # Bộ giám sát đã có config (lần đầu nó hỏi thông tin phòng) và giữ khoá 1 tiến trình
    apply_config(load_config())
    run_sync()

# --- BỘ GIÁM SÁT: TỰ CẬP NHẬT + TỰ CHẠY LẠI KHI LỖI ---
# Tải thẳng file từ GitHub qua HTTPS: máy booth KHÔNG cần cài Git (nhiều máy được chép thư mục tool vào,
# không clone). Đổi nguồn bằng "update_url" trong config.json.
UPDATE_URL = "https://raw.githubusercontent.com/hoangmme/mmephotoscript/main/"
UPDATE_FILES = ("sync_client.py", "mmephoto.bat", "requirements.txt")

def _fetch_update_file(name, timeout=30):
    url = UPDATE_URL.rstrip("/") + "/" + name
    r = requests.get(url, timeout=timeout, headers={"Cache-Control": "no-cache"})
    r.raise_for_status()
    return r.content

def download_update(apply=True, fetch=None):
    """So file trên GitHub với file trên máy. apply=True thì ghi đè file khác (ghi file tạm rồi đổi tên,
    không bao giờ để file dở dang). Trả về danh sách file khác/đã thay. Lỗi mạng -> ném lỗi."""
    fetch = fetch or _fetch_update_file
    incoming = {}
    for name in UPDATE_FILES:
        data = fetch(name)
        if name.endswith(".bat"):
            # GitHub trả về xuống dòng LF; file .bat chạy bằng LF bị lệch dòng trên Windows -> đổi về CRLF
            data = re.sub(rb"\r?\n", b"\r\n", data)
        if name.endswith(".py"):
            # Bản tải về bị cắt/hỏng thì không thay (tool phải luôn chạy được)
            compile(data, name, "exec")
            if b'\nVERSION = "' not in data:
                raise ValueError(f"{name} tải về không phải tool đồng bộ")
        incoming[name] = data
    changed = []
    for name, data in incoming.items():
        path = os.path.join(BASE_DIR, name)
        try:
            with open(path, "rb") as f:
                if f.read() == data:
                    continue
        except OSError:
            pass
        changed.append(name)
        if apply:
            tmp = path + ".new"
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, path)
    return changed

def auto_update(force=False):
    """Tải bản mới trước mỗi lần chạy tiến trình đồng bộ. Lỗi (mất mạng, GitHub chậm...) thì vẫn chạy
    bản hiện có: cập nhật không bao giờ được làm tool ngừng chạy."""
    if not AUTO_UPDATE and not force:
        return False
    try:
        changed = download_update(apply=True)
    except Exception as e:
        log(f"[CẬP NHẬT] Không kiểm tra được bản mới, vẫn chạy bản hiện tại: {e}")
        return False
    if not changed:
        return False
    log(f"[CẬP NHẬT] Đã tải bản mới: {', '.join(changed)}.")
    if "requirements.txt" in changed:
        log("[CẬP NHẬT] Đang cài thư viện Python mới...")
        try:
            p = subprocess.run([sys.executable, "-m", "pip", "install", "-q", "-r", "requirements.txt"],
                               cwd=BASE_DIR, capture_output=True, text=True, timeout=300, **_no_window_kwargs())
            if p.returncode != 0:
                log(f"[CẬP NHẬT] Cài thư viện lỗi: {(p.stderr or p.stdout).strip()[-300:]}")
        except (OSError, subprocess.SubprocessError) as e:
            log(f"[CẬP NHẬT] Cài thư viện lỗi: {e}")
    return True

def _pump_output(stream):
    """Chuyển log của tiến trình đồng bộ ra console + file log (chỉ bộ giám sát ghi file log)."""
    for raw in iter(stream.readline, b''):
        try:
            sys.stdout.write(raw.decode('utf-8', 'replace'))
        except Exception:
            pass

def supervise(cmd, update=auto_update, sleep=time.sleep, max_runs=None):
    """Chạy tiến trình đồng bộ và chạy lại khi nó dừng:
    - mã 0: dừng hẳn (Ctrl+C); mã EXIT_RESTART: tự yêu cầu (kẹt, có bản mới) -> chạy lại ngay;
    - mã khác (crash): chạy lại sau 5s, crash liên tục (5 lần/5 phút) thì chờ 60s."""
    crashes = []
    runs = 0
    while max_runs is None or runs < max_runs:
        runs += 1
        update()
        env = dict(os.environ, **{CHILD_ENV: "1", "PYTHONIOENCODING": "utf-8"})
        try:
            proc = subprocess.Popen(cmd, cwd=BASE_DIR, env=env,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        except OSError as e:
            log(f"[LỖI] Không chạy được tiến trình đồng bộ: {e}. Thử lại sau 30s.")
            sleep(30)
            continue
        pump = threading.Thread(target=_pump_output, args=(proc.stdout,), name="child-log", daemon=True)
        pump.start()
        try:
            code = proc.wait()
        except KeyboardInterrupt:
            try:
                proc.wait(timeout=10)
            except Exception:
                proc.kill()
            log("[*] Đã dừng đồng bộ ảnh.")
            return 0
        pump.join(timeout=5)
        if code == 0:
            log("[*] Tiến trình đồng bộ đã dừng.")
            return 0
        if code == EXIT_RESTART:
            log("[*] Đang chạy lại tiến trình đồng bộ...")
            sleep(2)
            continue
        now = time.time()
        crashes = [t for t in crashes if now - t < 300] + [now]
        delay = 5 if len(crashes) < 5 else 60
        log(f"[LỖI] Tiến trình đồng bộ dừng bất ngờ (mã {code}). Tự chạy lại sau {delay}s.")
        sleep(delay)
    return None

SHORTCUT_NAME = "Dong bo anh LL.lnk"
OLD_SHORTCUT_NAMES = ("Khoi dong lai Dong bo anh LL.lnk",)

def ensure_desktop_shortcut():
    """Biểu tượng trên màn hình: nhân viên bấm đúp mở bảng điều khiển (trạng thái + bật/tắt/khởi động lại)."""
    if os.name != 'nt':
        return
    def _q(s):
        return s.replace("'", "''")
    bat = os.path.join(BASE_DIR, "mmephoto.bat")
    if not os.path.exists(bat):
        return
    arguments = f'/c ""{bat}""'
    remove_old = "".join(
        f"$o=Join-Path $d '{_q(n)}';if(Test-Path -LiteralPath $o){{Remove-Item -LiteralPath $o -Force}};"
        for n in OLD_SHORTCUT_NAMES)
    ps = ("$d=[Environment]::GetFolderPath('Desktop');"
          + remove_old +
          f"$p=Join-Path $d '{_q(SHORTCUT_NAME)}';"
          "$s=(New-Object -ComObject WScript.Shell).CreateShortcut($p);"
          "$s.TargetPath=$env:ComSpec;"
          f"$s.Arguments='{_q(arguments)}';"
          f"$s.WorkingDirectory='{_q(BASE_DIR)}';"
          "$s.IconLocation='shell32.dll,238';"
          "$s.Description='Bang dieu khien dong bo anh LL Photobooth';"
          "$s.Save()")

    def _run():
        try:
            subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
                           capture_output=True, timeout=30, **_no_window_kwargs())
        except Exception:
            pass
    threading.Thread(target=_run, name="shortcut", daemon=True).start()

def supervisor_main():
    # Khóa đơn tiến trình NGAY ĐẦU (trước khi đọc config / ghi log): lần chạy sau chỉ
    # đưa cửa sổ của bản đang chạy lên trước rồi thoát, không đụng gì tới file.
    global CONSOLE_TITLE
    ensure_single_instance()
    config = load_config()  # lần đầu: hỏi Mã Cài Đặt, phòng, thư mục (cần QuickEdit để dán mã)
    apply_config(config)
    CONSOLE_TITLE = f"{WINDOW_TITLE_PREFIX} - {BRANCH_ID} / {ROOM_ID}"
    set_console_title(CONSOLE_TITLE)
    disable_quick_edit()
    colored = enable_color()
    sys.stdout = _Tee(sys.stdout, LOG_FILE, colorize=colored)
    sys.stderr = sys.stdout
    log(f"[*] LL Photobooth Sync v{VERSION}: bộ giám sát khởi động (tự cập nhật, tự chạy lại khi lỗi).")
    ensure_desktop_shortcut()
    supervise([sys.executable, "-u", os.path.abspath(__file__)])
    sys.exit(0)

def pid_alive(pid):
    """Tiến trình còn chạy không. Windows: KHÔNG dùng os.kill(pid, 0) (trên Windows lệnh đó tắt luôn tiến trình)."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == 'nt':
        try:
            import ctypes
            from ctypes import wintypes
            kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                return False
            try:
                code = wintypes.DWORD()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return False
                return code.value == 259  # STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return True  # không kiểm tra được thì tin vào thời gian cập nhật
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False

# ===================================================================================================
# GIAO DIỆN CHO NHÂN VIÊN: màu sắc, trạng thái, bảng điều khiển (mmephoto / biểu tượng "Dong bo anh LL")
# ===================================================================================================
_COLOR = False
C = {"reset": "\033[0m", "dim": "\033[90m", "bold": "\033[1m", "green": "\033[92m", "yellow": "\033[93m",
     "red": "\033[91m", "cyan": "\033[96m", "white": "\033[97m",
     "bg_green": "\033[42;30m", "bg_yellow": "\033[43;30m", "bg_red": "\033[41;97m"}

def enable_color(stream=None):
    """Bật màu cho console (mã ANSI). Windows 10+: phải bật chế độ VT cho cửa sổ CMD.
    Không phải màn hình (bị chuyển hướng ra file/pipe), NO_COLOR, hoặc Windows cũ -> không màu."""
    global _COLOR
    stream = stream or sys.__stdout__
    _COLOR = False
    if os.environ.get("NO_COLOR"):
        return False
    try:
        if not stream or not stream.isatty():
            return False
    except Exception:
        return False
    if os.name == 'nt':
        try:
            import ctypes
            from ctypes import wintypes
            kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
            kernel32.GetStdHandle.restype = wintypes.HANDLE
            kernel32.GetStdHandle.argtypes = [wintypes.DWORD]
            kernel32.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            kernel32.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            handle = kernel32.GetStdHandle(wintypes.DWORD(-11 & 0xFFFFFFFF))  # STD_OUTPUT_HANDLE
            mode = wintypes.DWORD()
            if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                return False
            if not kernel32.SetConsoleMode(handle, mode.value | 0x0004):  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
                return False
        except Exception:
            return False
    _COLOR = True
    return True

def paint(text, *styles):
    if not _COLOR or not styles:
        return text
    return "".join(C[s] for s in styles) + text + C["reset"]

# Loại dòng log -> màu. Thứ tự quan trọng: thẻ đầu tiên khớp quyết định màu cả dòng.
LOG_STYLES = (
    ("[OK]", "green"),
    ("[LỖI", "red"),
    ("[TỰ KHỞI ĐỘNG LẠI]", "yellow"),
    ("[THỬ LẠI]", "yellow"),
    ("[CẢNH BÁO]", "yellow"),
    ("[-] Bỏ qua", "yellow"),
    ("[!]", "cyan"),
    ("[CẬP NHẬT]", "cyan"),
)
_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} (\d{2}:\d{2}:\d{2}) )(.*)$")

def colorize_line(line, short_time=False):
    """Tô màu 1 dòng log: giờ màu xám, nội dung theo loại ([OK] xanh, [LỖI] đỏ, bỏ qua vàng...)."""
    m = _TS_RE.match(line)
    ts, body = ((m.group(2) if short_time else m.group(1).rstrip()), m.group(3)) if m else ("", line)
    if short_time:
        body = body.strip()
    style = next((s for tag, s in LOG_STYLES if tag in body), None)
    body_out = paint(body, style) if style else body
    return (paint(ts, "dim") + " " + body_out) if ts else body_out

def ago(ts, now=None):
    """'vừa xong', '2 phút trước', '3 giờ trước'... dễ đọc hơn ngày giờ đầy đủ."""
    if not ts:
        return "chưa có"
    sec = int((now or time.time()) - ts)
    if sec < 10:
        return "vừa xong"
    if sec < 60:
        return f"{sec} giây trước"
    if sec < 3600:
        return f"{sec // 60} phút trước"
    if sec < 86400:
        return f"{sec // 3600} giờ trước"
    return time.strftime('%d/%m %H:%M', time.localtime(ts))

def query_supervisor(timeout=1.5):
    """Hỏi bộ giám sát (cổng khoá 127.0.0.1:49512) còn sống không. Trả về thông tin hoặc None.
    Bản cũ (< 2.0) không trả lời gì nhưng vẫn giữ cổng -> {"old": True}."""
    try:
        info = _ask_instance(b"INFO", timeout=timeout)
    except OSError:
        return None  # không ai giữ cổng = không chạy
    # Kết nối được mà không có câu trả lời hợp lệ = bản cũ (< 2.0) đang giữ cổng
    return info if isinstance(info, dict) and info else {"old": True}

def gather_state(now=None):
    """Tình trạng tool cho màn hình: (màu, tiêu đề, gợi ý việc cần làm, dữ liệu trạng thái)."""
    now = now or time.time()
    data = _read_json(STATUS_FILE, backup=False)
    data = data if isinstance(data, dict) else {}
    sup = query_supervisor()
    child_ok = bool(data) and now - (data.get("updatedAt") or 0) < 120 and pid_alive(data.get("pid"))
    if not sup and not child_ok:
        stopped = data.get("updatedAt")
        hint = "Nhấn 2 để bật lại." + (f" (Dừng từ {ago(stopped, now)})" if stopped else "")
        return "red", "KHÔNG CHẠY - ẢNH SẼ KHÔNG LÊN WEB", hint, data
    if not child_ok:
        if sup and (sup.get("old") or "version" not in sup):
            return "yellow", "ĐANG CHẠY BẢN CŨ", "Nhấn 5 để cập nhật lên bản mới.", data
        if sup and now - (sup.get("startedAt") or now) < 90:
            return "yellow", "ĐANG KHỞI ĐỘNG...", "Chờ vài giây.", data
        return "red", "BỊ KẸT - KHÔNG BÁO TRẠNG THÁI", "Nhấn 2 để khởi động lại.", data
    if not data.get("watchFolderOk", True):
        return "red", "KHÔNG THẤY THƯ MỤC CHỤP", f"Kiểm tra ổ/thư mục: {data.get('watchFolder')}", data
    if data.get("state") == "LỖI MẠNG":
        return "red", "LỖI MẠNG - ẢNH ĐANG CHỜ GỬI LẠI", "Kiểm tra mạng/Wi-Fi của máy. Tool tự gửi lại khi có mạng.", data
    pending = (data.get("queue") or 0) + (data.get("busy") or 0)
    if pending:
        return "yellow", f"ĐANG TẢI {pending} ẢNH", "Ảnh đang được đẩy lên web.", data
    return "green", "ĐANG CHẠY BÌNH THƯỜNG", "", data

def render_status(now=None, log_lines=0, width=58):
    """Các dòng màn hình trạng thái (đã tô màu nếu bật màu)."""
    now = now or time.time()
    color, title, hint, data = gather_state(now)
    lines = []
    lines.append(paint(f"  LL PHOTOBOOTH - ĐỒNG BỘ ẢNH   v{data.get('version') or VERSION}", "white", "bold"))
    lines.append(paint(f"  {data.get('branch') or BRANCH_ID or '?'} / {data.get('room') or ROOM_ID or '?'}", "dim"))
    banner = f"  ● {title}"
    lines.append(" " + paint(banner.ljust(width), "bg_" + color))
    if hint:
        lines.append("  " + paint("→ " + hint, color))
    if data:
        last = data.get("lastUploadAt")
        last_file = data.get("lastUploadFile")
        lines.append(f"  Ảnh gần nhất  : {paint(ago(last, now), 'white')}"
                     + (paint(f" ({last_file})", "dim") if last_file else ""))
        pending = (data.get("queue") or 0) + (data.get("busy") or 0)
        failed = data.get("failed") or 0
        lines.append(f"  Đang chờ      : {paint(str(pending) + ' ảnh', 'yellow' if pending else 'green')}"
                     f"     Lỗi chờ thử lại: {paint(str(failed), 'red' if failed else 'green')}")
        if data.get("lastError") and now - (data.get("lastErrorAt") or 0) < 3600:
            lines.append(f"  Lỗi gần nhất  : {paint(ago(data.get('lastErrorAt'), now), 'red')} "
                         + paint(str(data.get("lastError"))[:80], "dim"))
        if data.get("restartReason"):
            lines.append(paint(f"  Lần tự khởi động lại gần nhất: {data.get('restartReason')}", "dim"))
    if log_lines:
        lines.append("")
        lines.append(paint("─── log gần nhất " + "─" * (width - 16), "dim"))
        try:
            with open(LOG_FILE, 'r', encoding='utf-8', errors='replace') as f:
                tail = [l.rstrip("\n") for l in f.readlines()[-log_lines:]]
            for l in tail:
                if l.strip():
                    lines.append(colorize_line(l, short_time=True))
        except OSError:
            lines.append(paint("(chưa có file log)", "dim"))
    return lines, color

def print_status(out=None, log_lines=20):
    """mmephoto status: tình trạng có màu + log gần nhất."""
    out = out or sys.stdout
    lines, _ = render_status(log_lines=log_lines)
    out.write("\n".join(lines) + "\n")

# ----- thao tác bật/tắt -----
def _kill_ps_filter():
    # Tắt mọi tiến trình đồng bộ (cả bản cũ chạy qua run_hidden.vbs), TRỪ bảng điều khiển/lệnh xem trạng thái
    return ("Get-CimInstance Win32_Process | Where-Object { ($_.Name -match '^(python|pythonw|wscript)\\.exe$') "
            "-and ($_.CommandLine -match 'sync_client\\.py|run_hidden\\.vbs') "
            "-and ($_.CommandLine -notmatch '--(menu|status|update|restart|stop|start)') "
            f"-and ($_.ProcessId -ne {os.getpid()}) }} | "
            "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }")

def stop_tool(wait=10):
    """Tắt tool đang chạy ngầm. Trả về True nếu đã tắt hẳn."""
    if os.name == 'nt':
        try:
            subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", _kill_ps_filter()],
                           capture_output=True, timeout=30, **_no_window_kwargs())
        except Exception:
            pass
    else:
        import signal
        data = _read_json(STATUS_FILE, backup=False) or {}
        sup = query_supervisor() or {}
        for pid in (sup.get("pid"), data.get("supervisorPid"), data.get("pid")):
            try:
                if pid and int(pid) != os.getpid():
                    os.kill(int(pid), signal.SIGTERM)
            except (OSError, ValueError, TypeError):
                pass
    end = time.time() + wait
    while time.time() < end:
        data = _read_json(STATUS_FILE, backup=False) or {}
        if query_supervisor(timeout=0.5) is None and not pid_alive(data.get("pid")):
            return True
        time.sleep(0.5)
    return False

def start_tool():
    """Bật tool chạy ngầm (giống lúc khởi động máy)."""
    script = os.path.abspath(__file__)
    if os.name == 'nt':
        vbs = os.path.join(BASE_DIR, "run_hidden.vbs")
        if os.path.exists(vbs):
            subprocess.Popen(["wscript.exe", vbs], cwd=BASE_DIR)
        else:
            subprocess.Popen(f'start "" /min "{sys.executable}" "{script}"', cwd=BASE_DIR, shell=True)
    else:
        env = dict(os.environ)
        env.pop(CHILD_ENV, None)
        subprocess.Popen([sys.executable, script], cwd=BASE_DIR, env=env, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)

def wait_running(since, timeout=45, out=None):
    """Chờ tool báo trạng thái mới (sau thời điểm since). Có chấm chạy để biết đang chờ chứ không treo."""
    out = out or sys.stdout
    end = time.time() + timeout
    while time.time() < end:
        data = _read_json(STATUS_FILE, backup=False) or {}
        if (data.get("updatedAt") or 0) >= since and pid_alive(data.get("pid")):
            out.write("\n")
            return True
        out.write(".")
        out.flush()
        time.sleep(1)
    out.write("\n")
    return False

def action_restart(out=None, start_only=False):
    out = out or sys.stdout
    def p(s=""):
        out.write(s + "\n")
        out.flush()
    if start_only and gather_state()[0] != "red":
        p(paint("  Tool đang chạy rồi, không cần bật thêm.", "green"))
        return True
    if not start_only:
        p("  Đang tắt tool cũ...")
        if not stop_tool():
            p(paint("  Không tắt được tool cũ (vẫn thử bật lại).", "yellow"))
    p("  Đang bật tool")
    since = time.time()
    start_tool()
    out.write("  Đang chờ tool báo đã chạy")
    out.flush()
    ok = wait_running(since, out=out)
    if ok:
        p(paint("  ✓ Đã bật. Tool chạy ngầm, cửa sổ này đóng được, ảnh vẫn lên web bình thường.", "green"))
    else:
        p(paint("  ✗ Chưa thấy tool chạy sau 45 giây. Chụp màn hình này gửi quản lý.", "red"))
        p(paint("    Mở log: chọn 9 → 4.", "dim"))
    return ok

def action_stop(out=None):
    out = out or sys.stdout
    ok = stop_tool()
    out.write((paint("  Đã tắt. Ảnh sẽ KHÔNG lên web cho tới khi bật lại (nhấn 3).", "yellow") if ok
               else paint("  Không tắt được hẳn. Thử lại hoặc khởi động lại máy.", "red")) + "\n")
    return ok

def action_update(out=None):
    out = out or sys.stdout
    out.write("  Đang kiểm tra bản mới trên GitHub...\n")
    out.flush()
    changed = auto_update(force=True)
    if not changed:
        out.write(paint("  Đã là bản mới nhất (hoặc không tải được, xem dòng phía trên).", "green") + "\n")
        return False
    out.write(paint("  Đã tải bản mới. Khởi động lại tool để dùng bản mới...", "cyan") + "\n")
    action_restart(out)
    return True

# ----- bảng điều khiển -----
def _clear():
    if os.name == 'nt':
        os.system("cls")
    else:
        sys.stdout.write("\033[2J\033[H" if _COLOR else "\n" * 2)

def _getkey():
    """Đọc 1 phím (Windows không cần Enter). Hết dữ liệu vào (stdin đóng) -> '0' (thoát)."""
    if os.name == 'nt' and sys.stdin and sys.stdin.isatty():
        import msvcrt
        ch = msvcrt.getwch()
        if ch in ("\x00", "\xe0"):  # phím đặc biệt (mũi tên, F1...): bỏ byte thứ 2
            msvcrt.getwch()
            return ""
        return ch
    line = sys.stdin.readline()
    if not line:
        return "0"
    return line.strip()[:1]

def _key_pressed_within(seconds):
    if os.name == 'nt' and sys.stdin and sys.stdin.isatty():
        import msvcrt
        end = time.time() + seconds
        while time.time() < end:
            if msvcrt.kbhit():
                msvcrt.getwch()
                return True
            time.sleep(0.1)
        return False
    import select
    try:
        r, _, _ = select.select([sys.stdin], [], [], seconds)
    except (OSError, ValueError):
        time.sleep(seconds)
        return True
    if r:
        sys.stdin.readline()
        return True
    return False

def _pause(msg="Nhấn phím bất kỳ để quay về menu..."):
    sys.stdout.write("\n" + paint("  " + msg, "dim") + "\n")
    sys.stdout.flush()
    _getkey()

def _confirm(question):
    sys.stdout.write("  " + paint(question, "yellow") + " (C = có / K = không): ")
    sys.stdout.flush()
    ans = _getkey().lower()
    sys.stdout.write(ans + "\n")
    return ans in ("c", "y")

def live_status():
    """Màn trạng thái tự làm mới mỗi 3 giây cho tới khi bấm phím."""
    while True:
        _clear()
        lines, _ = render_status(log_lines=15)
        sys.stdout.write("\n".join(lines) + "\n\n")
        sys.stdout.write(paint(f"  Tự làm mới mỗi 3 giây (lúc {time.strftime('%H:%M:%S')}). "
                               "Nhấn phím bất kỳ để quay về menu.", "dim") + "\n")
        sys.stdout.flush()
        if _key_pressed_within(3):
            return

MENU = (
    ("1", "Xem trạng thái + log (tự làm mới)"),
    ("2", "Khởi động lại đồng bộ"),
    ("3", "Bật"),
    ("4", "Tắt"),
    ("5", "Cập nhật bản mới"),
)

def admin_menu():
    while True:
        _clear()
        sys.stdout.write(paint("  QUẢN TRỊ (dành cho quản lý)", "white", "bold") + "\n\n")
        sys.stdout.write("  1  Cài lại chạy cùng Windows + thư viện Python\n")
        sys.stdout.write("  2  Đổi phòng / đăng ký lại máy (xoá cấu hình)\n")
        sys.stdout.write("  3  Mở thư mục tool\n")
        sys.stdout.write("  4  Mở file log\n")
        sys.stdout.write(paint("  0  Quay lại", "dim") + "\n\n  Chọn số: ")
        sys.stdout.flush()
        k = _getkey()
        sys.stdout.write(k + "\n")
        bat = os.path.join(BASE_DIR, "mmephoto.bat")
        if k == "1":
            if os.name == 'nt':
                subprocess.call(["cmd", "/c", bat, "install"], cwd=BASE_DIR)
            _pause()
        elif k == "2":
            if _confirm("Xoá cấu hình phòng hiện tại và đăng ký lại? Tool sẽ tắt cho tới khi đăng ký xong."):
                stop_tool()
                if os.path.exists(CONFIG_FILE):
                    os.remove(CONFIG_FILE)
                if os.name == 'nt':
                    subprocess.Popen(f'start "Dang ky phong" cmd /k ""{sys.executable}" "{os.path.abspath(__file__)}""',
                                     cwd=BASE_DIR, shell=True)
                sys.stdout.write(paint("  Đã mở cửa sổ đăng ký phòng mới.", "cyan") + "\n")
                _pause()
        elif k == "3":
            if os.name == 'nt':
                subprocess.Popen(["explorer", BASE_DIR])
        elif k == "4":
            if os.name == 'nt':
                subprocess.Popen(["notepad", LOG_FILE])
        elif k in ("0", "\x1b", "\r", "\n", ""):
            return

def menu_main():
    """Bảng điều khiển: trạng thái có màu ở đầu, chọn số, làm xong quay lại menu (không tự đóng)."""
    enable_color()
    if os.path.exists(CONFIG_FILE):
        try:
            apply_config(load_config())
        except Exception:
            pass
    set_console_title("LL PHOTOBOOTH - BANG DIEU KHIEN DONG BO ANH")
    while True:
        _clear()
        lines, _ = render_status(log_lines=0)
        sys.stdout.write("\n".join(lines) + "\n\n")
        for key, label in MENU:
            sys.stdout.write(f"  {paint(key, 'white', 'bold')}  {label}\n")
        sys.stdout.write(paint("  9  Quản trị (cài đặt, đổi phòng, mở log)", "dim") + "\n")
        sys.stdout.write(paint("  0  Thoát (tool vẫn chạy ngầm)", "dim") + "\n\n  Chọn số: ")
        sys.stdout.flush()
        k = _getkey()
        sys.stdout.write(k + "\n")
        if k == "1":
            live_status()
        elif k == "2":
            action_restart()
            _pause()
        elif k == "3":
            action_restart(start_only=True)
            _pause()
        elif k == "4":
            if _confirm("Tắt đồng bộ? Ảnh sẽ KHÔNG lên web cho tới khi bật lại."):
                action_stop()
                _pause()
        elif k == "5":
            changed = action_update()
            if changed:
                _pause("Đã cập nhật. Nhấn phím bất kỳ để mở lại menu (bản mới).")
                return 10  # .bat mở lại menu bằng code mới
            _pause()
        elif k == "9":
            admin_menu()
        elif k == "0":
            color, title, _, _ = gather_state()
            if color == "red":
                sys.stdout.write(paint(f"  Lưu ý: {title}. Nhấn 2 trong menu để bật lại.", "red") + "\n")
                time.sleep(2)
            return 0

def _cli_init():
    enable_color()
    if os.path.exists(CONFIG_FILE):
        try:
            apply_config(load_config())
        except Exception:
            pass

if __name__ == "__main__":
    if "--menu" in sys.argv:
        sys.exit(menu_main())
    if "--status" in sys.argv:
        _cli_init()
        print_status()
        sys.exit(0)
    if "--restart" in sys.argv or "--start" in sys.argv:
        # mmephoto restart / start: làm xong hiện trạng thái để biết chắc tool đã chạy
        _cli_init()
        action_restart(start_only="--start" in sys.argv)
        print()
        print_status(log_lines=8)
        if "--pause" in sys.argv:
            _pause("Nhấn phím bất kỳ để đóng cửa sổ này.")
        sys.exit(0)
    if "--stop" in sys.argv:
        _cli_init()
        action_stop()
        sys.exit(0)
    if "--update" in sys.argv:
        # mmephoto update: tải bản mới ngay (không cần Git), rồi .bat bật lại tool
        _cli_init()
        if not auto_update(force=True):
            log("[CẬP NHẬT] Không có gì để cập nhật (đã là bản mới nhất, hoặc không tải được).")
        sys.exit(0)
    if os.environ.get(CHILD_ENV) == "1":
        child_main()
    else:
        supervisor_main()
