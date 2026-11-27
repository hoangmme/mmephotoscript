# -*- coding: utf-8 -*-
"""Test cho sync_client.py (chạy: python -m unittest discover -s tests -v).
Không cần mạng: phần upload được thay bằng hàm giả, test đầu-cuối dùng một server HTTP giả chạy cục bộ."""
import importlib.util
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from PIL import Image

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(REPO, "sync_client.py")


def load_module():
    spec = importlib.util.spec_from_file_location("sync_client_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def write_jpeg(path, color=(200, 50, 50), size=(64, 48), mtime=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    Image.new("RGB", size, color).save(path, "JPEG", quality=90)
    if mtime is not None:
        os.utime(path, (mtime, mtime))


class FakeResponse:
    def __init__(self, data, status=200):
        self._data = data
        self.status_code = status
        self.ok = 200 <= status < 300
        self.text = json.dumps(data)

    def json(self):
        return self._data


class Base(unittest.TestCase):
    def setUp(self):
        self.sc = load_module()
        self.tmp = tempfile.mkdtemp(prefix="mme-sync-")
        self.watch = os.path.join(self.tmp, "photos")
        os.makedirs(self.watch)
        self.sc.set_base_dir(self.tmp)
        self.sc.apply_config({"server_url": "http://server.test", "branch_id": "thaodien",
                              "room_id": "Selfbooth", "watch_folder": self.watch, "password": "pw"})
        self.sc.WATCH_FOLDER_EXISTED = True
        self.logs = []
        self.sc.log = lambda msg: self.logs.append(msg)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def path(self, *parts):
        return os.path.join(self.watch, *parts)


class ProcessedFilesTest(Base):
    def test_legacy_list_is_migrated_and_remembers_deleted_folders(self):
        kept = self.path("Linh", "01.jpg")
        write_jpeg(kept)
        gone = self.path("Mai", "02.jpg")
        with open(self.sc.PROCESSED_DB_FILE, "w", encoding="utf-8") as f:
            json.dump([kept, gone], f)

        files, legacy = self.sc.load_processed_files()
        self.assertIn(self.sc.norm_path(kept), files)
        self.assertNotIn(self.sc.norm_path(gone), files)
        self.assertEqual(len(legacy), 2)

        self.sc.processed_files = files
        self.assertTrue(self.sc.is_file_processed(kept))

        folders, fresh = self.sc.load_session_folders(legacy)
        self.assertTrue(fresh)
        linh = folders[self.sc.norm_path(self.path("Linh"))]
        self.assertEqual(linh["session"], "Linh")
        self.assertNotEqual(linh["ctime"], -1)
        mai = folders[self.sc.norm_path(self.path("Mai"))]
        self.assertEqual(mai["ctime"], -1)  # đã từng dùng, nay đã xoá

    def test_same_path_with_new_content_is_uploaded_again(self):
        f = self.path("Linh", "01.jpg")
        write_jpeg(f, mtime=1_700_000_000)
        self.sc.processed_files = {self.sc.norm_path(f): self.sc.file_fingerprint(f)}
        self.assertTrue(self.sc.is_file_processed(f))
        write_jpeg(f, color=(10, 200, 10), size=(80, 60), mtime=1_800_000_000)
        self.assertFalse(self.sc.is_file_processed(f))

    def test_new_format_round_trip(self):
        f = self.path("A", "01.jpg")
        write_jpeg(f)
        self.sc.mark_processed(self.sc.norm_path(f), self.sc.file_fingerprint(f))
        files, legacy = self.sc.load_processed_files()
        self.assertEqual(legacy, [])
        self.assertEqual(files[self.sc.norm_path(f)], self.sc.file_fingerprint(f))

    def test_prune_removes_deleted_files_only_inside_watch_folder(self):
        keep = self.path("A", "01.jpg")
        write_jpeg(keep)
        outside = os.path.join(self.tmp, "elsewhere", "x.jpg")
        self.sc.processed_files = {
            self.sc.norm_path(keep): self.sc.file_fingerprint(keep),
            self.sc.norm_path(self.path("A", "gone.jpg")): [1, 1],
            self.sc.norm_path(outside): [1, 1],
        }
        self.assertEqual(self.sc.prune_processed_files(), 1)
        self.assertIn(self.sc.norm_path(outside), self.sc.processed_files)
        self.assertIn(self.sc.norm_path(keep), self.sc.processed_files)

    def test_prune_skipped_when_watch_folder_was_missing(self):
        self.sc.WATCH_FOLDER_EXISTED = False
        self.sc.processed_files = {self.sc.norm_path(self.path("A", "gone.jpg")): [1, 1]}
        self.assertEqual(self.sc.prune_processed_files(), 0)


class SessionNamingTest(Base):
    def test_new_folder_keeps_its_name(self):
        write_jpeg(self.path("Linh", "01.jpg"))
        sid, key, is_new = self.sc.resolve_session(self.path("Linh", "01.jpg"))
        self.assertEqual(sid, "Linh")
        self.assertTrue(is_new)
        sid2, _, _ = self.sc.resolve_session(self.path("Linh", "02.jpg"))
        self.assertEqual(sid2, "Linh")

    def test_recreated_folder_with_same_name_gets_new_session(self):
        write_jpeg(self.path("Linh", "01.jpg"))
        key = self.sc.norm_path(self.path("Linh"))
        self.sc.session_folders = {key: {"name": "Linh", "session": "Linh", "ctime": -1,
                                         "last_upload": 0, "seen": 0, "new_until": 0}}
        sid, _, is_new = self.sc.resolve_session(self.path("Linh", "01.jpg"))
        self.assertTrue(sid.startswith("Linh_"), sid)
        self.assertTrue(is_new)
        self.assertTrue(any("trùng tên" in m for m in self.logs))
        # Các file sau của cùng thư mục dùng cùng tên mới
        sid2, _, _ = self.sc.resolve_session(self.path("Linh", "02.jpg"))
        self.assertEqual(sid2, sid)
        # Lưu xuống file để lần chạy sau vẫn nhớ
        with open(self.sc.SESSION_DB_FILE, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["folders"][key]["session"], sid)

    def test_folder_reused_hours_later_gets_new_session(self):
        write_jpeg(self.path("Linh", "01.jpg"))
        key = self.sc.norm_path(self.path("Linh"))
        ctime = self.sc.folder_created_time(self.path("Linh"))
        self.sc.session_folders = {key: {"name": "Linh", "session": "Linh", "ctime": ctime,
                                         "last_upload": time.time() - 4 * 3600, "seen": 0, "new_until": 0}}
        sid, _, _ = self.sc.resolve_session(self.path("Linh", "03.jpg"))
        self.assertTrue(sid.startswith("Linh_"), sid)

    def test_same_customer_continuing_keeps_session(self):
        write_jpeg(self.path("Linh", "01.jpg"))
        key = self.sc.norm_path(self.path("Linh"))
        ctime = self.sc.folder_created_time(self.path("Linh"))
        self.sc.session_folders = {key: {"name": "Linh", "session": "Linh", "ctime": ctime,
                                         "last_upload": time.time() - 600, "seen": 0, "new_until": 0}}
        sid, _, is_new = self.sc.resolve_session(self.path("Linh", "03.jpg"))
        self.assertEqual(sid, "Linh")
        self.assertFalse(is_new)

    def test_unique_session_id_avoids_collisions(self):
        day = time.strftime("%d%m")
        used = {"Linh", f"Linh_{day}", f"Linh_{day}_2"}
        self.assertEqual(self.sc.unique_session_id("Linh", used), f"Linh_{day}_3")

    def test_files_in_root_use_default_session(self):
        write_jpeg(self.path("loose.jpg"))
        self.assertEqual(self.sc.resolve_session(self.path("loose.jpg"))[0], "default")

    def test_path_through_symlink_maps_to_watch_folder(self):
        # Watchdog có thể báo đường dẫn thật (vd macOS /private/var, junction trên Windows) khác cách viết
        # thư mục chụp trong config -> vẫn ra đúng tên phiên và cùng khoá với vòng quét.
        real = os.path.join(self.tmp, "real-photos")
        os.makedirs(os.path.join(real, "Linh"))
        link = os.path.join(self.tmp, "link-photos")
        os.symlink(real, link)
        self.sc.WATCH_FOLDER = link
        f_real = os.path.join(real, "Linh", "01.jpg")
        write_jpeg(f_real)
        self.assertEqual(self.sc.folder_parts(f_real), ["Linh", "01.jpg"])
        self.assertEqual(self.sc.canonical_path(f_real), os.path.join(link, "Linh", "01.jpg"))
        self.assertEqual(self.sc.resolve_session(f_real)[0], "Linh")


class EnqueueTest(Base):
    def setUp(self):
        super().setUp()
        self.sc.processed_files = {}
        self.sc.session_folders = {}

    def test_unsupported_extension_is_logged_once(self):
        f = self.path("Linh", "01.tif")
        os.makedirs(os.path.dirname(f))
        open(f, "wb").write(b"x")
        self.assertFalse(self.sc.enqueue_file(f))
        self.assertFalse(self.sc.enqueue_file(f))
        hits = [m for m in self.logs if "01.tif" in m]
        self.assertEqual(len(hits), 1)
        self.assertIn("không được hỗ trợ", hits[0])

    def test_already_uploaded_file_logged_only_for_real_events(self):
        f = self.path("Linh", "01.jpg")
        write_jpeg(f)
        self.sc.processed_files = {self.sc.norm_path(f): self.sc.file_fingerprint(f)}
        self.assertFalse(self.sc.enqueue_file(f))  # vòng quét: im lặng
        self.assertEqual([m for m in self.logs if "01.jpg" in m], [])
        self.assertFalse(self.sc.enqueue_file(f, from_event=True))
        self.assertTrue(any("đã upload trước đó" in m for m in self.logs))

    def test_new_file_is_queued_with_session_and_folder(self):
        f = self.path("Linh", "01.jpg")
        write_jpeg(f)
        self.assertTrue(self.sc.enqueue_file(f))
        self.assertFalse(self.sc.enqueue_file(f))  # đã nằm trong hàng đợi
        item = self.sc.upload_queue.get_nowait()
        self.assertEqual(item[2], "Linh")
        self.assertEqual(item[4], self.sc.norm_path(self.path("Linh")))


class UploadTest(Base):
    def setUp(self):
        super().setUp()
        self.sc.processed_files = {}
        self.sc.session_folders = {}
        self.calls = []

    def fake_post(self, rename_to=None):
        def _post(url, payload, label, attempts=3, timeout=15):
            self.calls.append((url, payload))
            if url.endswith("/api/get-presigned-urls"):
                data = {"success": True, "urls": {n: f"http://r2.test/{n}" for n in payload["filenames"]}}
                if rename_to:
                    data["session"] = rename_to
                return FakeResponse(data)
            return FakeResponse({"success": True})
        return _post

    def test_upload_marks_processed_and_archives(self):
        f = self.path("Linh", "01.jpg")
        write_jpeg(f, mtime=time.time() - 60)
        sid, key, _ = self.sc.resolve_session(f)
        with mock.patch.object(self.sc, "post_json_with_retry", self.fake_post()), \
                mock.patch.object(self.sc, "upload_to_r2", return_value=True):
            self.assertTrue(self.sc.process_and_upload(f, "Selfbooth", sid, None, key))
        presign = self.calls[0][1]
        self.assertEqual(presign["session"], "Linh")
        self.assertTrue(presign["folderIsNew"])
        self.assertEqual(presign["clientVersion"], self.sc.VERSION)
        self.assertTrue(self.calls[1][0].endswith("/notify-r2-upload/thaodien/Selfbooth/Linh"))
        self.assertTrue(self.sc.is_file_processed(f))
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "thaodien", "Selfbooth", "Linh", "01.jpg")))
        self.assertEqual(self.sc.stats["uploaded"], 1)

    def test_server_rename_applies_to_whole_folder(self):
        f1, f2 = self.path("Linh", "01.jpg"), self.path("Linh", "02.jpg")
        write_jpeg(f1, mtime=time.time() - 60)
        write_jpeg(f2, mtime=time.time() - 60)
        sid, key, _ = self.sc.resolve_session(f1)
        with mock.patch.object(self.sc, "post_json_with_retry", self.fake_post("Linh_srv")), \
                mock.patch.object(self.sc, "upload_to_r2", return_value=True):
            self.assertTrue(self.sc.process_and_upload(f1, "Selfbooth", sid, None, key))
        self.assertTrue(self.calls[1][0].endswith("/Linh_srv"))
        self.assertTrue(any("server đổi thành" in m for m in self.logs))
        # File thứ 2 đã nằm trong hàng đợi với tên cũ -> vẫn gửi tên mới, không còn báo "thư mục mới"
        self.calls.clear()
        with mock.patch.object(self.sc, "post_json_with_retry", self.fake_post()), \
                mock.patch.object(self.sc, "upload_to_r2", return_value=True):
            self.assertTrue(self.sc.process_and_upload(f2, "Selfbooth", sid, None, key))
        self.assertEqual(self.calls[0][1]["session"], "Linh_srv")
        self.assertFalse(self.calls[0][1]["folderIsNew"])
        self.assertTrue(os.path.isdir(os.path.join(self.tmp, "thaodien", "Selfbooth", "Linh_srv")))

    def test_notify_failure_is_retried_later(self):
        f = self.path("Linh", "01.jpg")
        write_jpeg(f, mtime=time.time() - 60)
        sid, key, _ = self.sc.resolve_session(f)

        def post(url, payload, label, attempts=3, timeout=15):
            if url.endswith("/api/get-presigned-urls"):
                return FakeResponse({"urls": {n: "http://r2.test/x" for n in payload["filenames"]}})
            return None
        with mock.patch.object(self.sc, "post_json_with_retry", post), \
                mock.patch.object(self.sc, "upload_to_r2", return_value=True):
            self.assertFalse(self.sc.process_and_upload(f, "Selfbooth", sid, None, key))
        self.assertFalse(self.sc.is_file_processed(f))


class HealthTest(Base):
    def setUp(self):
        super().setUp()
        self.sc.worker_busy.clear()
        while not self.sc.upload_queue.empty():
            self.sc.upload_queue.get_nowait()

    def test_healthy_when_idle(self):
        self.sc.worker_busy["upload-1"] = None
        self.assertIsNone(self.sc.check_health())

    def test_stuck_worker(self):
        self.sc.worker_busy["upload-1"] = (self.path("A", "01.jpg"), time.time() - 20 * 60)
        self.assertIn("kẹt ở file 01.jpg", self.sc.check_health())

    def test_queue_not_moving(self):
        now = time.time()
        self.sc.check_health(now - 3600)  # lúc này hàng đợi trống -> ghi nhận "rảnh"
        self.sc.upload_queue.put(("x", "r", "s", 0, None))
        self.sc.stats["last_progress_at"] = now - 3600
        self.assertIsNone(self.sc.check_health(now - 3600 + 60))
        self.assertIn("file chờ", self.sc.check_health(now))

    def test_rescan_loop_dead(self):
        self.sc.stats["last_rescan_at"] = time.time() - 10 * 60
        self.assertIn("vòng quét", self.sc.check_health())

    def test_dead_observer(self):
        self.sc.observer = mock.Mock(is_alive=mock.Mock(return_value=False))
        self.assertIn("watchdog", self.sc.check_health())

    def test_status_file_and_print(self):
        self.sc.write_status()
        with open(self.sc.LOG_FILE, "w", encoding="utf-8") as f:
            f.write("2026-11-27 10:00:00 [OK] [Linh/01.jpg] Hoàn tất.\n")
        out = io.StringIO()
        self.sc.print_status(out)
        text = out.getvalue()
        self.assertIn("ĐANG CHẠY BÌNH THƯỜNG", text)
        self.assertIn("[Linh/01.jpg] Hoàn tất.", text)

    def test_print_status_when_not_running(self):
        snap = self.sc.write_status()
        snap["updatedAt"] = time.time() - 3600
        self.sc._write_json_atomic(self.sc.STATUS_FILE, snap, backup=False)
        out = io.StringIO()
        self.sc.print_status(out)
        self.assertIn("KHÔNG CHẠY", out.getvalue())
        self.assertIn("Nhấn 2 để bật lại", out.getvalue())


class SuperviseTest(Base):
    def test_restarts_after_crash_and_on_request_then_stops(self):
        counter = os.path.join(self.tmp, "runs.txt")
        child = os.path.join(self.tmp, "child.py")
        with open(child, "w", encoding="utf-8") as f:
            f.write(
                "import os, sys\n"
                f"p = {counter!r}\n"
                "n = int(open(p).read()) if os.path.exists(p) else 0\n"
                "open(p, 'w').write(str(n + 1))\n"
                "print('chạy lần', n + 1, os.environ.get('MME_SYNC_CHILD'))\n"
                "sys.exit([1, 3, 0][n])\n")
        updates, sleeps = [], []
        out = io.StringIO()
        with mock.patch.object(sys, "stdout", out):
            code = self.sc.supervise([sys.executable, child], update=lambda: updates.append(1),
                                     sleep=sleeps.append, max_runs=10)
        self.assertEqual(code, 0)
        self.assertEqual(open(counter).read(), "3")
        self.assertEqual(len(updates), 3)          # cập nhật trước mỗi lần chạy
        self.assertEqual(sleeps, [5, 2])            # crash -> 5s, tự yêu cầu -> 2s
        self.assertIn("chạy lần 1 1", out.getvalue())  # log của tiến trình con đi qua bộ giám sát
        self.assertTrue(any("dừng bất ngờ" in m for m in self.logs))


class DisplayTest(Base):
    def test_colorize_only_when_color_enabled(self):
        line = "2026-11-27 20:17:54     [OK] [Linh/01.jpg] Đã lên web."
        self.sc._COLOR = False
        self.assertEqual(self.sc.colorize_line(line), line)
        self.sc._COLOR = True
        out = self.sc.colorize_line(line, short_time=True)
        self.assertIn("\033[92m", out)       # xanh lá
        self.assertIn("20:17:54", out)
        self.assertNotIn("2026-11-27", out)
        self.assertIn("\033[91m", self.sc.colorize_line("2026-11-27 20:18:05     [LỖI R2] 01.jpg: lỗi mạng"))
        self.assertIn("\033[93m", self.sc.colorize_line("2026-11-27 20:18:05 [-] Bỏ qua Linh/01.tif: đuôi"))
        self.sc._COLOR = False

    def test_ago(self):
        now = 1_800_000_000
        self.assertEqual(self.sc.ago(None, now), "chưa có")
        self.assertEqual(self.sc.ago(now - 3, now), "vừa xong")
        self.assertEqual(self.sc.ago(now - 45, now), "45 giây trước")
        self.assertEqual(self.sc.ago(now - 125, now), "2 phút trước")
        self.assertEqual(self.sc.ago(now - 7300, now), "2 giờ trước")

    def status(self, **over):
        snap = {"pid": os.getpid(), "updatedAt": time.time(), "state": "OK", "queue": 0, "busy": 0,
                "failed": 0, "watchFolderOk": True, "version": "2.1.0", "branch": "thaodien", "room": "Selfbooth"}
        snap.update(over)
        self.sc._write_json_atomic(self.sc.STATUS_FILE, snap, backup=False)

    def test_states(self):
        with mock.patch.object(self.sc, "query_supervisor", return_value=None):
            self.assertEqual(self.sc.gather_state()[0], "red")          # chưa từng chạy
            self.status()
            self.assertEqual(self.sc.gather_state()[1], "ĐANG CHẠY BÌNH THƯỜNG")
            self.status(queue=3, busy=2)
            self.assertEqual(self.sc.gather_state()[1], "ĐANG TẢI 5 ẢNH")
            self.status(state="LỖI MẠNG")
            self.assertEqual(self.sc.gather_state()[0], "red")
            self.status(watchFolderOk=False)
            self.assertIn("THƯ MỤC", self.sc.gather_state()[1])
            self.status(updatedAt=time.time() - 600)
            self.assertIn("KHÔNG CHẠY", self.sc.gather_state()[1])
        with mock.patch.object(self.sc, "query_supervisor", return_value={"old": True}):
            self.status(updatedAt=time.time() - 600)
            self.assertEqual(self.sc.gather_state()[1], "ĐANG CHẠY BẢN CŨ")
        with mock.patch.object(self.sc, "query_supervisor",
                               return_value={"version": "2.1.0", "startedAt": time.time() - 600}):
            self.assertIn("KẸT", self.sc.gather_state()[1])

    def test_render_has_banner_and_log(self):
        self.status(lastUploadAt=time.time() - 120, lastUploadFile="Linh/40.jpg")
        with open(self.sc.LOG_FILE, "w", encoding="utf-8") as f:
            f.write("2026-11-27 20:17:54     [OK] [Linh/40.jpg] Đã lên web.\n")
        with mock.patch.object(self.sc, "query_supervisor", return_value=None):
            lines, color = self.sc.render_status(log_lines=5)
        text = "\n".join(lines)
        self.assertEqual(color, "green")
        self.assertIn("● ĐANG CHẠY BÌNH THƯỜNG", text)
        self.assertIn("2 phút trước (Linh/40.jpg)", text)
        self.assertIn("20:17:54 [OK]", text.replace("     ", " "))


class UpdateTest(Base):
    def files(self, **over):
        src = {"sync_client.py": b'print("moi")\nVERSION = "9.9.9"\n',
               "mmephoto.bat": b"@echo off\necho moi\n",
               "requirements.txt": b"requests\n"}
        src.update(over)
        return lambda name: src[name]

    def test_downloads_changed_files_and_converts_bat_to_crlf(self):
        with open(os.path.join(self.tmp, "requirements.txt"), "wb") as f:
            f.write(b"requests\n")
        changed = self.sc.download_update(apply=True, fetch=self.files())
        self.assertEqual(sorted(changed), ["mmephoto.bat", "sync_client.py"])
        with open(os.path.join(self.tmp, "mmephoto.bat"), "rb") as f:
            self.assertEqual(f.read(), b"@echo off\r\necho moi\r\n")
        # Lần 2: đã giống -> không thay gì
        self.assertEqual(self.sc.download_update(apply=True, fetch=self.files()), [])

    def test_check_only_does_not_write(self):
        self.assertEqual(len(self.sc.download_update(apply=False, fetch=self.files())), 3)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "sync_client.py")))

    def test_broken_download_is_not_applied(self):
        bad = self.files(**{"sync_client.py": b'VERSION = "9"\ndef broken(:\n'})
        with self.assertRaises(SyntaxError):
            self.sc.download_update(apply=True, fetch=bad)
        self.assertEqual(os.listdir(self.tmp), ["photos"])
        not_tool = self.files(**{"sync_client.py": b"x = 1\n"})
        with self.assertRaises(ValueError):
            self.sc.download_update(apply=True, fetch=not_tool)

    def test_auto_update_survives_network_error(self):
        with mock.patch.object(self.sc, "_fetch_update_file", side_effect=OSError("mất mạng")):
            self.assertFalse(self.sc.auto_update(force=True))
        self.assertTrue(any("vẫn chạy bản hiện tại" in m for m in self.logs))

    def test_real_repo_file_passes_validation(self):
        with open(SCRIPT, "rb") as f:
            data = f.read()
        compile(data, "sync_client.py", "exec")
        self.assertIn(b'\nVERSION = "', data)


# --------------------------------------------------------------------------- đầu-cuối
class FakeServer:
    """Server giả: presigned URL, PUT ảnh, notify, heartbeat. Ghi lại mọi notify."""

    def __init__(self, heartbeat=False):
        self.notified = []
        self.heartbeats = []
        self.put_count = 0
        self.heartbeat = heartbeat
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _json(self, code, data):
                body = json.dumps(data).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _body(self):
                n = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(n)

            def do_POST(self):
                data = json.loads(self._body() or b"{}")
                if self.path == "/api/get-presigned-urls":
                    base = f"http://127.0.0.1:{server.port}/r2/"
                    self._json(200, {"success": True, "urls": {n: base + n for n in data["filenames"]}})
                elif self.path.startswith("/api/notify-r2-upload/"):
                    from urllib.parse import unquote
                    session = unquote(self.path.rsplit("/", 1)[1])
                    server.notified.append((session, data["filename"]))
                    self._json(200, {"success": True})
                elif self.path == "/api/sync-heartbeat" and server.heartbeat:
                    server.heartbeats.append(data)
                    self._json(200, {"ok": True})
                else:
                    self._json(404, {"error": "not found"})

            def do_PUT(self):
                self._body()
                server.put_count += 1
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def originals(self, session=None):
        return [(s, f) for s, f in self.notified if not f.endswith("_thumb.webp") and (session is None or s == session)]

    def close(self):
        self.httpd.shutdown()


def port_free(port):
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


@unittest.skipUnless(port_free(49512), "cổng khoá 49512 đang bận (tool thật đang chạy trên máy này?)")
class EndToEndTest(unittest.TestCase):
    """Chạy tool thật (bộ giám sát + tiến trình đồng bộ) với server giả, dựng lại vụ thư mục "Linh"."""

    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="mme-e2e-")
        shutil.copy(SCRIPT, os.path.join(self.home, "sync_client.py"))
        self.watch = os.path.join(self.home, "photos")
        os.makedirs(self.watch)
        self.server = FakeServer(heartbeat=True)
        with open(os.path.join(self.home, "config.json"), "w", encoding="utf-8") as f:
            json.dump({"server_url": f"http://127.0.0.1:{self.server.port}", "branch_id": "thaodien",
                       "room_id": "Selfbooth", "watch_folder": self.watch, "password": "pw",
                       "rescan_interval": 10}, f)
        self.proc = None

    def tearDown(self):
        self.stop()
        self.server.close()
        shutil.rmtree(self.home, ignore_errors=True)

    def start(self):
        env = dict(os.environ, MME_SYNC_NO_UPDATE="1")
        env.pop("MME_SYNC_CHILD", None)
        self.proc = subprocess.Popen([sys.executable, "sync_client.py"], cwd=self.home, env=env,
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, start_new_session=True)

    def stop(self):
        if self.proc and self.proc.poll() is None:
            import signal
            os.killpg(self.proc.pid, signal.SIGINT)
            try:
                self.proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                os.killpg(self.proc.pid, signal.SIGKILL)
                self.proc.wait()
        self.proc = None
        for _ in range(50):
            if port_free(49512):
                break
            time.sleep(0.1)

    def wait_for(self, cond, timeout=40, what=""):
        end = time.time() + timeout
        while time.time() < end:
            if cond():
                return
            time.sleep(0.2)
        log = ""
        try:
            log = open(os.path.join(self.home, "sync_client.log"), encoding="utf-8").read()[-3000:]
        except OSError:
            pass
        self.fail(f"hết giờ chờ: {what}\n--- log ---\n{log}")

    def shoot(self, folder, n, color):
        old = time.time() - 30  # ảnh đã ghi xong (không phải chờ ổn định)
        for i in range(1, n + 1):
            write_jpeg(os.path.join(self.watch, folder, f"{i:02d}.jpg"), color=color, mtime=old + i)

    def test_linh_incident_old_processed_list_and_recreated_folder(self):
        # Danh sách kiểu cũ (bản < 2.0): khách "Linh" hôm trước, thư mục đã bị xoá
        legacy = [os.path.join(self.watch, "Linh", f"{i:02d}.jpg") for i in range(1, 4)]
        with open(os.path.join(self.home, "processed_files.json"), "w", encoding="utf-8") as f:
            json.dump(legacy, f)

        self.start()
        self.wait_for(lambda: os.path.exists(os.path.join(self.home, "sync_status.json")) or
                      os.path.exists(os.path.join(self.home, "session_folders.json")), what="tool khởi động")
        time.sleep(1)
        # Hôm nay khách mới cũng tên "Linh", app xuất ra đúng 01.jpg, 02.jpg, 03.jpg
        self.shoot("Linh", 3, (10, 120, 200))
        self.wait_for(lambda: len(self.server.originals()) == 3, what="3 ảnh của Linh lên server")
        sessions = {s for s, _ in self.server.originals()}
        self.assertEqual(len(sessions), 1)
        new_session = sessions.pop()
        self.assertTrue(new_session.startswith("Linh_"), repr(new_session) + open(os.path.join(self.home, "sync_client.log"), encoding="utf-8").read()[-2500:])  # không đè lên khách Linh cũ
        self.assertEqual([f for _, f in self.server.originals()], ["01.jpg", "02.jpg", "03.jpg"])

        # Tiếp: tool tắt/bật lại (vd khởi động lại máy) -> không upload lại
        self.stop()
        self.start()
        time.sleep(4)
        self.assertEqual(len(self.server.originals()), 3)

        # Khách sau xoá thư mục, tạo lại "Linh" lần nữa -> lại một phiên mới, khác phiên vừa rồi
        shutil.rmtree(os.path.join(self.watch, "Linh"))
        time.sleep(2.5)  # thời điểm tạo thư mục phải khác (so sánh lệch >= 2 giây)
        self.shoot("Linh", 2, (240, 240, 20))
        self.wait_for(lambda: len(self.server.originals()) == 5, what="2 ảnh của khách Linh thứ 3")
        third = {s for s, _ in self.server.originals()[3:]}
        self.assertEqual(len(third), 1)
        self.assertNotIn(new_session, third)
        self.assertNotIn("Linh", third)

    def test_supervisor_restarts_killed_child_and_sends_heartbeat(self):
        self.start()
        status = os.path.join(self.home, "sync_status.json")
        self.wait_for(lambda: os.path.exists(status), what="file trạng thái")
        child_pid = json.load(open(status, encoding="utf-8"))["pid"]
        self.assertNotEqual(child_pid, self.proc.pid)
        self.wait_for(lambda: len(self.server.heartbeats) >= 1, what="heartbeat đầu tiên")
        hb = self.server.heartbeats[0]
        self.assertEqual((hb["branch"], hb["room"]), ("thaodien", "Selfbooth"))
        self.assertIn("version", hb)

        import signal
        os.kill(child_pid, signal.SIGKILL)  # giả lập tiến trình đồng bộ chết bất ngờ

        def restarted():
            try:
                return json.load(open(status, encoding="utf-8"))["pid"] != child_pid
            except (OSError, ValueError):
                return False
        self.wait_for(restarted, timeout=30, what="bộ giám sát chạy lại tiến trình đồng bộ")
        # Vẫn upload bình thường sau khi chạy lại
        self.shoot("Khach2", 2, (0, 0, 0))
        self.wait_for(lambda: len(self.server.originals("Khach2")) == 2, what="ảnh sau khi chạy lại")
        log = open(os.path.join(self.home, "sync_client.log"), encoding="utf-8").read()
        self.assertIn("dừng bất ngờ", log)

        out = subprocess.run([sys.executable, "sync_client.py", "--status"], cwd=self.home,
                             capture_output=True, text=True, timeout=20,
                             env=dict(os.environ, PYTHONIOENCODING="utf-8")).stdout
        self.assertRegex(out, "ĐANG (CHẠY|TẢI)")

    def run_menu(self, keys, timeout=90):
        env = dict(os.environ, MME_SYNC_NO_UPDATE="1", NO_COLOR="1")
        return subprocess.run([sys.executable, "sync_client.py", "--menu"], cwd=self.home, input=keys,
                              capture_output=True, text=True, timeout=timeout, env=env)

    def test_menu_start_stop_and_returns_to_menu(self):
        r = self.run_menu("0\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("KHÔNG CHẠY", r.stdout)
        self.assertIn("Khởi động lại đồng bộ", r.stdout)

        # 3 = Bật -> chờ tool chạy thật -> quay lại menu (menu hiện lần 2) -> 0 thoát
        r = self.run_menu("3\n\n0\n")
        self.assertIn("Đã bật", r.stdout, r.stdout[-2000:])
        self.assertEqual(r.stdout.count("Chọn số:"), 2)
        self.assertIn("ĐANG CHẠY BÌNH THƯỜNG", r.stdout.split("Chọn số:")[1])
        self.assertIsNotNone(json.load(open(os.path.join(self.home, "sync_status.json"), encoding="utf-8")))

        # 4 = Tắt, hỏi lại "k" -> không tắt
        r = self.run_menu("4\nk\n0\n")
        self.assertNotIn("Đã tắt", r.stdout)
        self.assertTrue(port_free(49512) is False)

        # 4 = Tắt, đồng ý -> tắt hẳn
        r = self.run_menu("4\nc\n\n0\n")
        self.assertIn("Đã tắt", r.stdout, r.stdout[-2000:])
        self.wait_for(lambda: port_free(49512), timeout=10, what="tool tắt hẳn")


if __name__ == "__main__":
    unittest.main()
