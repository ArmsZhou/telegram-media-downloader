import io
import json
import os
import re
import stat
import tempfile
from pathlib import Path
import threading
import time
import unittest
from unittest.mock import patch

import link_bot
from link_bot import BOT_COMMANDS, BusinessJsonlLogger, Config, JsonHttp, LinkBotError, LinkTransfer, LocalServiceUnavailable, NetworkError, ProgressReporter, TelegramApiError, TelegramBotApi, TgdlApi, handle_command, log_event, parse_message_link, _safe_log_text
import urllib.error

_ISOLATED_LOG_DIR = None
_ORIGINAL_LOG_PATH = None


def setUpModule():
    global _ISOLATED_LOG_DIR, _ORIGINAL_LOG_PATH
    _ORIGINAL_LOG_PATH = link_bot.LOG_PATH
    _ISOLATED_LOG_DIR = tempfile.TemporaryDirectory(prefix="linkbot-test-")
    link_bot.LOG_PATH = Path(_ISOLATED_LOG_DIR.name) / "linkbot.log"


def tearDownModule():
    link_bot.LOG_PATH = _ORIGINAL_LOG_PATH
    _ISOLATED_LOG_DIR.cleanup()


class LogIsolationTests(unittest.TestCase):
    def test_default_log_path_is_isolated_from_production(self):
        production = Path(link_bot.__file__).with_name("linkbot.log")
        self.assertNotEqual(link_bot.LOG_PATH, production)
        self.assertIsNotNone(_ISOLATED_LOG_DIR)
        self.assertEqual(link_bot.LOG_PATH.parent, Path(_ISOLATED_LOG_DIR.name))
        log_event("isolation probe")
        self.assertIn("isolation probe", link_bot.LOG_PATH.read_text(encoding="utf-8"))


class BusinessJsonlLoggerTests(unittest.TestCase):
    def test_album_number_is_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "events.jsonl"
            BusinessJsonlLogger(path).emit(task_id="t", phase="download", status="progress", album_id="-100123456789")
            row = json.loads(path.read_text())
            self.assertEqual(row["album_id"], "-100123456789")
            self.assertEqual(_safe_log_text("-100123456789"), "-[redacted-number]")
    def test_default_path_is_user_library_path(self):
        logger = BusinessJsonlLogger()
        self.assertEqual(str(logger.path), str(Path.home() / "Library/Application Support/BotnickTGDL/logs/botnick.jsonl"))

    def test_complete_fields_and_redaction(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "botnick.jsonl"
            logger = BusinessJsonlLogger(path, max_bytes=10000)
            logger.emit(task_id="task-1", phase="download", status="progress", album_id="g1",
                        filename="/private/phone/13800138000\nsecret.mp4", bytes_current=4,
                        bytes_total=8, bytes_per_sec=2, done_count=0, total_count=1,
                        error="bot123:SECRET 13800138000 code 123456 https://x.test/?token=SECRET very long body")
            row = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(set(row), {"ts", "task_id", "album_id", "phase", "filename", "bytes_current", "bytes_total", "bytes_per_sec", "done_count", "total_count", "status", "error"})
            self.assertNotIn("SECRET", path.read_text(encoding="utf-8"))
            self.assertNotIn("13800138000", path.read_text(encoding="utf-8"))
            self.assertNotIn("123456", path.read_text(encoding="utf-8"))
            self.assertNotIn("/private/phone", row["filename"])

    def test_download_upload_final_events_and_rotation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "botnick.jsonl"
            logger = BusinessJsonlLogger(path, max_bytes=1024, backups=3)
            logger.emit(task_id="t", phase="download", status="progress", bytes_current=1, bytes_total=2)
            time.sleep(1.01)
            logger.emit(task_id="t", phase="upload", status="progress", done_count=1, total_count=1)
            logger.emit(task_id="t", phase="final", status="ok", done_count=1, total_count=1)
            for index in range(20):
                logger.emit(task_id="x" + str(index), phase="final", status="failed", error="failure")
            self.assertTrue(path.exists())
            self.assertTrue((Path(directory) / "botnick.jsonl.1").exists())

    def test_write_failure_is_swallowed(self):
        logger = BusinessJsonlLogger(Path("/dev/null/impossible.jsonl"))
        logger.emit(task_id="t", phase="final", status="failed", error="x")

    def test_log_event_redacts_and_flattens_sensitive_text(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "linkbot.log"
            with patch("link_bot.LOG_PATH", path):
                log_event("poll error HTTP 500: bad/path bot123:SECRET 13800138000 https://x.test/?token=SECRET\nsecond line")
                log_event("x" * 300)
            lines = path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 2)
            self.assertIn("poll error HTTP 500: bad/path", lines[0])
            self.assertIn("[redacted-token]", lines[0])
            self.assertIn("[redacted-number]", lines[0])
            self.assertIn("[redacted-url]", lines[0])
            self.assertNotIn("SECRET", lines[0])
            self.assertNotIn("13800138000", lines[0])
            self.assertIn("second line", lines[0])
            self.assertLessEqual(len(lines[1].split(" ", 2)[2]), 240)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)


class SafeDebugLoggingTests(unittest.TestCase):
    KEY = "a" * 64

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.log_path = Path(self.directory.name) / "linkbot.log"

    def write_logs(self, texts, env):
        with patch.dict(os.environ, env, clear=True), patch("link_bot.LOG_PATH", self.log_path):
            for text in texts:
                log_event(text)
        return self.log_path.read_text(encoding="utf-8").splitlines()

    def debug_env(self, **overrides):
        env = {"TGDL_SAFE_DEBUG": "1", "TGDL_LOG_HMAC_KEY": self.KEY}
        env.update(overrides)
        return env

    def test_safe_debug_defaults_off_without_hash(self):
        line = self.write_logs([
            "token bot123:SECRET password=hunter2 https://x.test/?token=SECRET 13800138000"
        ], {})[0]
        self.assertIn("[redacted-token]", line)
        self.assertIn("[redacted-secret]", line)
        self.assertIn("[redacted-url]", line)
        self.assertIn("[redacted-number]", line)
        self.assertNotIn("h1_", line)
        for secret in ("SECRET", "hunter2", "13800138000"):
            self.assertNotIn(secret, line)
        self.assertEqual(_safe_log_text("/private/phone/secret.mp4"), "secret.mp4")
        self.assertEqual(stat.S_IMODE(self.log_path.stat().st_mode), 0o600)

    def test_safe_debug_requires_explicit_enable_value(self):
        for value in ("", "0", "false", "yes"):
            with self.subTest(value=value):
                self.log_path.unlink(missing_ok=True)
                line = self.write_logs(["bot123:SECRET"], {"TGDL_SAFE_DEBUG": value, "TGDL_LOG_HMAC_KEY": self.KEY})[0]
                self.assertIn("[redacted-token]", line)
                self.assertNotIn("h1_", line)

    def test_safe_debug_without_salt_fails_closed(self):
        line = self.write_logs(["bot123:SECRET"], {"TGDL_SAFE_DEBUG": "1"})[0]
        self.assertIn("[redacted-token]", line)
        self.assertNotIn("h1_", line)
        self.assertNotIn("SECRET", line)

    def test_safe_debug_correlates_same_input_and_separates_different_inputs(self):
        lines = self.write_logs(
            ["token bot123:SECRET", "token bot123:SECRET", "token bot999:OTHER"],
            self.debug_env(),
        )
        tags = re.findall(r"\[redacted-token:(h1_[0-9a-f]{32})\]", "\n".join(lines))
        self.assertEqual(len(tags), 3)
        self.assertEqual(tags[0], tags[1])
        self.assertNotEqual(tags[0], tags[2])
        joined = "\n".join(lines)
        for secret in ("SECRET", "OTHER", "bot123", "bot999"):
            self.assertNotIn(secret, joined)
        self.assertEqual(stat.S_IMODE(self.log_path.stat().st_mode), 0o600)

    def test_safe_debug_hashes_all_redacted_kinds_without_plaintext(self):
        line = self.write_logs(
            ["bot123:SECRET https://x.test/?token=SECRET 13800138000 password=hunter2"],
            self.debug_env(),
        )[0]
        for placeholder in ("[redacted-token:h1_", "[redacted-url:h1_", "[redacted-number:h1_", "[redacted-secret:h1_"):
            self.assertIn(placeholder, line)
        self.assertEqual(len(re.findall(r"h1_[0-9a-f]{32}", line)), 4)
        for secret in ("SECRET", "hunter2", "13800138000"):
            self.assertNotIn(secret, line)
        self.assertEqual(_safe_log_text("/private/phone/clip.mp4"), "clip.mp4")

    def test_safe_debug_redacts_quoted_secret_with_spaces(self):
        line = self.write_logs(["password='hunter two' token=abc123"], self.debug_env())[0]
        self.assertEqual(len(re.findall(r"\[redacted-secret:h1_[0-9a-f]{32}\]", line)), 2)
        for secret in ("hunter", "two", "abc123"):
            self.assertNotIn(secret, line)

    def test_safe_debug_hash_depends_on_install_salt(self):
        first = re.search(r"h1_[0-9a-f]{32}", self.write_logs(["bot123:SECRET"], self.debug_env())[0]).group(0)
        self.log_path.unlink()
        second = re.search(r"h1_[0-9a-f]{32}", self.write_logs(["bot123:SECRET"], self.debug_env(TGDL_LOG_HMAC_KEY="b" * 64))[0]).group(0)
        self.assertNotEqual(first, second)


class FakeTgdl:
    def __init__(self, grouped_count=1, rows=None):
        self.grouped_count = grouped_count
        self.rows = rows or [{"id": 9, "group_id": "-100123", "message_id": 44}]
        self.submitted = []
        self.forwarded = []
        self.albums = []
        self.download_polls = 0

    def submit_url(self, url):
        self.submitted.append(url)
        return {"ok": True, "groupedCount": self.grouped_count}

    def downloads(self):
        self.download_polls += 1
        if self.download_polls < 2:
            return []
        return self.rows

    def enqueue_forward(self, download_ids, destination):
        self.forwarded.append((list(download_ids), destination))
        return {"success": True, "queued": len(download_ids)}

    def forward_group(self, download_ids, destination, timeout, progress=None, file_names=None, on_progress_state=None):
        self.albums.append((list(download_ids), destination, timeout))
        if on_progress_state is not None:
            on_progress_state({"filename": (file_names or [None])[0], "bytes_current": 10,
                               "bytes_total": 10, "bytes_per_sec": 10,
                               "done_count": len(download_ids), "total_count": len(download_ids)})
        return {"success": True, "count": len(download_ids), "method": "upload_album"}

    def forward_queue(self):
        states = []
        for row in self.rows:
            states.append({
                "messageId": row.get("messageId", row.get("message_id")),
                "destinationStates": [{"settings": {"destinationGroupId": "-100999"}, "status": "forwarded"}],
            })
        return {"items": states}


class LinkBotTests(unittest.TestCase):
    def test_process_single_emits_upload_progress_and_final(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "events.jsonl"
            logger = BusinessJsonlLogger(path)
            tgdl = FakeTgdl(rows=[{"id": 9, "group_id": "-100123", "message_id": 44, "name": "single.mp4", "size": 7}])
            transfer = LinkTransfer(Config("token", 1, "password", target_id="-100999", poll_seconds=0), tgdl, logger)
            transfer.process("https://t.me/channel/44")
            rows = [json.loads(line) for line in path.read_text().splitlines()]
            self.assertTrue(any(row["phase"] == "download" for row in rows))
            self.assertTrue(any(row["phase"] == "upload" for row in rows))
            finals = [row for row in rows if row["phase"] == "final"]
            self.assertEqual(len(finals), 1)
            self.assertEqual((finals[0]["done_count"], finals[0]["total_count"]), (1, 1))
            self.assertIsNone(finals[0]["album_id"])
            self.assertEqual(finals[0]["filename"], "single.mp4")
            self.assertEqual((finals[0]["bytes_current"], finals[0]["bytes_total"]), (7, 7))
            upload = [row for row in rows if row["phase"] == "upload"]
            self.assertTrue(upload)
            self.assertEqual((upload[-1]["done_count"], upload[-1]["total_count"]), (1, 1))

    def test_process_album_logs_upload_fields_and_counts(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "events.jsonl"
            rows = [{"id": 9, "group_id": "-100123", "message_id": 43, "name": "a.mp4", "size": 7},
                    {"id": 10, "group_id": "-100123", "message_id": 44, "name": "b.mp4", "size": 8}]
            logger = BusinessJsonlLogger(path)
            transfer = LinkTransfer(Config("token", 1, "password", target_id="-100999", poll_seconds=0), FakeTgdl(2, rows), logger)
            transfer.process("https://t.me/channel/44")
            events = [json.loads(line) for line in path.read_text().splitlines()]
            upload = [row for row in events if row["phase"] == "upload" and row["status"] == "progress"]
            self.assertTrue(upload)
            row = upload[-1]
            for field in ("bytes_current", "bytes_total", "bytes_per_sec", "filename"):
                self.assertIsNotNone(row[field])
            self.assertEqual((row["done_count"], row["total_count"]), (2, 2))
            self.assertEqual(row["album_id"], "-100123")
            finals = [row for row in events if row["phase"] == "final"]
            self.assertEqual(len(finals), 1)
            self.assertEqual((finals[0]["status"], finals[0]["done_count"], finals[0]["total_count"]), ("ok", 2, 2))
            self.assertEqual(finals[0]["album_id"], "-100123")
            self.assertTrue(finals[0]["filename"])
            self.assertEqual(finals[0]["bytes_total"], 15)
            self.assertEqual(len({row["task_id"] for row in finals}), 1)

    def test_process_album_failure_logs_one_redacted_final_with_partial_count(self):
        class FailingAlbum(FakeTgdl):
            def forward_group(self, *args, **kwargs):
                callback = kwargs.get("on_progress_state") or args[-1]
                callback({"filename": "secret.mp4", "bytes_current": 1, "bytes_total": 2,
                          "bytes_per_sec": 1, "done_count": 1, "total_count": 2})
                return {"success": False}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "events.jsonl"
            rows = [{"id": 9, "group_id": "-100123", "message_id": 43}, {"id": 10, "group_id": "-100123", "message_id": 44}]
            transfer = LinkTransfer(Config("token", 1, "password", target_id="-100999", poll_seconds=0), FailingAlbum(2, rows), BusinessJsonlLogger(path))
            with self.assertRaises(LinkBotError):
                transfer.process("https://t.me/channel/44")
            finals = [json.loads(line) for line in path.read_text().splitlines() if json.loads(line)["phase"] == "final"]
            self.assertEqual(len(finals), 1)
            self.assertEqual(finals[0]["status"], "failed")
            self.assertEqual((finals[0]["done_count"], finals[0]["total_count"]), (1, 2))
            self.assertEqual(finals[0]["album_id"], "-100123")
            self.assertNotIn("123456", finals[0]["error"] or "")
            self.assertFalse(any(row["status"] == "ok" for row in finals))

    def test_bot_progress_message_uses_send_and_edit(self):
        api = TelegramBotApi("test-token")
        calls = []

        def fake_call(method, payload=None, timeout=40):
            calls.append((method, payload, timeout))
            if method == "sendMessage":
                return {"message_id": 17}
            return True

        api.call = fake_call
        self.assertEqual(api.send(1, "正在下载 0/1 个媒体。"), 17)
        api.edit(1, 17, "下载完成 1/1，准备转存。")
        self.assertEqual([call[0] for call in calls], ["sendMessage", "editMessageText"])
        self.assertEqual(calls[1][1]["message_id"], 17)

    def test_command_menu_is_owner_scoped(self):
        api = TelegramBotApi("test-token")
        calls = []
        api.call = lambda method, payload=None, timeout=40: calls.append((method, payload)) or True
        api.set_commands(123)
        self.assertEqual(calls[0][0], "setMyCommands")
        self.assertEqual(calls[0][1]["scope"], {"type": "chat", "chat_id": 123})
        self.assertEqual([item["command"] for item in calls[0][1]["commands"]], [name for name, _ in BOT_COMMANDS])

    def test_commands_have_chinese_responses(self):
        cfg = Config("token", 123, "password", target_id="-100999")
        tgdl = type("Status", (), {"downloads": lambda self: [], "queue_snapshot": lambda self: {}})()
        self.assertIn("欢迎使用", handle_command("/start", cfg, tgdl, False))
        self.assertIn("/status", handle_command("/help", cfg, tgdl, False))
        self.assertIn("本人私聊", handle_command("/ping@my_bot", cfg, tgdl, False))
        self.assertIn("没有正在处理", handle_command("/cancel", cfg, tgdl, False))
        self.assertIn("目标频道", handle_command("/manage", cfg, tgdl, False))
        self.assertIn("当前有任务", handle_command("/cancel", cfg, tgdl, True))

    def test_clear_is_blocked_while_busy(self):
        cfg = Config("token", 123, "password")
        tgdl = type("Status", (), {"clear_downloads": lambda self: (_ for _ in ()).throw(AssertionError("must not clear"))})()
        self.assertIn("不能清理", handle_command("/clear", cfg, tgdl, True))

    def test_clear_queues_media_deletion_and_keeps_session(self):
        cfg = Config("token", 123, "password")
        calls = []
        class ClearApi:
            def clear_downloads(self):
                calls.append("clear")
                return 2
        response = handle_command("/clear", cfg, ClearApi(), False)
        self.assertEqual(calls, ["clear"])
        self.assertIn("媒体文件、缩略图和记录", response)
        self.assertIn("配置与 Telegram 登录会话已保留", response)

    def test_clear_downloads_uses_safe_bulk_delete_batches(self):
        api = TgdlApi.__new__(TgdlApi)
        api.ensure_login = lambda: None
        api.downloads = lambda: [{"id": 3}, {"id": 4}, {"id": "bad"}]
        calls = []
        api.request = lambda method, path, payload=None, timeout=30: calls.append((method, path, payload)) or {"success": True}
        self.assertEqual(api.clear_downloads(), 2)
        self.assertEqual(calls, [("POST", "/api/downloads/bulk-delete", {"ids": [3, 4]})])

    def test_network_error_is_wrapped_for_polling_loop(self):
        http = JsonHttp("https://example.invalid")

        class FailingOpener:
            def open(self, request, timeout=30):
                raise urllib.error.URLError("TLS handshake failed")

        http.opener = FailingOpener()
        with self.assertRaisesRegex(LinkBotError, "本机 botnick 服务不可用"):
            http.request("GET", "/health")

    def test_http_error_keeps_telegram_description(self):
        http = JsonHttp("https://api.telegram.org")
        response = io.BytesIO(b'{"ok":false,"description":"Bad Request: message is not modified"}')

        class FailingOpener:
            def open(self, request, timeout=30):
                raise urllib.error.HTTPError(request.full_url, 400, "Bad Request", {}, response)

        http.opener = FailingOpener()
        with self.assertRaisesRegex(LinkBotError, "message is not modified"):
            http.request("POST", "/bot/test/editMessageText", {})

    def test_telegram_api_error_keeps_description(self):
        api = TelegramBotApi("test-token")
        api.request = lambda *args, **kwargs: {"ok": False, "description": "Bad Request: message to edit not found"}
        with self.assertRaisesRegex(LinkBotError, "message to edit not found"):
            api.call("editMessageText", {"chat_id": 1, "message_id": 2, "text": "x"})


    def test_telegram_transport_failure_is_not_local_service_error(self):
        api = TelegramBotApi("test-token")

        class FailingOpener:
            def open(self, request, timeout=30):
                raise urllib.error.URLError("DNS failure")

        api.opener = FailingOpener()
        with self.assertRaisesRegex(NetworkError, "Telegram Bot API"):
            api.call("sendMessage", {"chat_id": 1, "text": "x"})

    def test_initial_timeout_does_not_retry_ambiguous_send(self):
        class FakeBot:
            def __init__(self): self.sends = 0
            def send(self, chat_id, text):
                self.sends += 1
                raise NetworkError("网络请求超时")
            def edit(self, *args): raise AssertionError("edit must not run")
        bot = FakeBot()
        reporter = ProgressReporter(bot, 1)
        self.assertFalse(reporter.start("开始"))
        self.assertFalse(reporter.update("完成", force=True))
        self.assertEqual(bot.sends, 1)

    def test_edit_api_failure_replaces_once_without_overwriting_success(self):
        class FakeBot:
            def __init__(self): self.calls = []; self.next_id = 8
            def send(self, chat_id, text): self.calls.append(("send", text)); return self.next_id
            def edit(self, chat_id, message_id, text):
                self.calls.append(("edit", message_id, text))
                raise TelegramApiError("Telegram Bot API 请求失败：message to edit not found")
        bot = FakeBot()
        reporter = ProgressReporter(bot, 1)
        self.assertTrue(reporter.start("开始"))
        self.assertFalse(reporter.update("完成", force=True))
        self.assertEqual([c[0] for c in bot.calls], ["send", "edit", "send"])
        self.assertEqual(reporter.progress_id, 8)

    def test_edit_timeout_does_not_send_duplicate_replacement(self):
        class FakeBot:
            def __init__(self): self.calls = []
            def send(self, chat_id, text): self.calls.append("send"); return 7
            def edit(self, chat_id, message_id, text):
                self.calls.append("edit")
                raise NetworkError("网络请求超时")
        bot = FakeBot()
        reporter = ProgressReporter(bot, 1)
        reporter.start("开始")
        self.assertFalse(reporter.update("完成", force=True))
        self.assertEqual(bot.calls, ["send", "edit"])

    def test_edit_timeout_recovers_after_backoff_without_duplicate_message(self):
        class FlakyBot:
            def __init__(self):
                self.calls = []
                self.fail_next = True
            def send(self, chat_id, text):
                self.calls.append(("send", text))
                return 7
            def edit(self, chat_id, message_id, text):
                self.calls.append(("edit", message_id, text))
                if self.fail_next:
                    self.fail_next = False
                    raise NetworkError("Telegram Bot API network failure")
        bot = FlakyBot()
        reporter = ProgressReporter(bot, 1)
        clock = [100.0]
        with patch("link_bot.time.monotonic", side_effect=lambda: clock[0]):
            self.assertTrue(reporter.start("开始"))
            self.assertFalse(reporter.update("下载中"))
            self.assertEqual(reporter.network_failures, 1)
            self.assertFalse(reporter.locked)
            self.assertEqual(reporter.progress_id, 7)
            # Inside the backoff window updates are skipped without network I/O.
            clock[0] = 100.5
            self.assertFalse(reporter.update("下载中 2"))
            self.assertEqual(len([c for c in bot.calls if c[0] == "edit"]), 1)
            # Once the bounded backoff expires, the same message is edited again.
            clock[0] = 101.1
            self.assertTrue(reporter.update("下载中 2"))
            self.assertEqual(reporter.network_failures, 0)
            # The final result also updates even if it arrives inside a backoff window.
            self.assertTrue(reporter.update("转存成功", force=True))
        edits = [c for c in bot.calls if c[0] == "edit"]
        self.assertEqual([c[1] for c in edits], [7, 7, 7])
        self.assertEqual(len([c for c in bot.calls if c[0] == "send"]), 1)
        self.assertEqual(reporter.progress_id, 7)

    def test_edit_timeout_backoff_is_bounded_and_final_force_bypasses_wait(self):
        class DownBot:
            def __init__(self):
                self.sends = 0
                self.edits = 0
                self.fail = True
            def send(self, chat_id, text):
                self.sends += 1
                return 5
            def edit(self, chat_id, message_id, text):
                self.edits += 1
                if self.fail:
                    raise NetworkError("Telegram Bot API network failure")
        bot = DownBot()
        reporter = ProgressReporter(bot, 1)
        clock = [10.0]
        with patch("link_bot.time.monotonic", side_effect=lambda: clock[0]):
            reporter.start("开始")
            self.assertFalse(reporter.update("一"))
            self.assertAlmostEqual(reporter.network_retry_at, 11.0)
            clock[0] = 11.0
            self.assertFalse(reporter.update("二"))
            self.assertAlmostEqual(reporter.network_retry_at, 13.0)
            # Final force ignores the pending backoff, still edits the same id,
            # and never sends a replacement for an unknown edit outcome.
            clock[0] = 11.2
            bot.fail = False
            self.assertTrue(reporter.update("完成", force=True))
        self.assertEqual(bot.sends, 1)
        self.assertEqual(bot.edits, 3)
        self.assertEqual(reporter.progress_id, 5)
        self.assertFalse(reporter.locked)

    def test_concurrent_updates_serialize_replacement(self):
        class SlowBot:
            def __init__(self):
                self.calls = []
                self.sends = 0
                self.edits = 0
                self.active = 0
                self.max_active = 0
                self.guard = threading.Lock()
            def _enter(self):
                with self.guard:
                    self.active += 1
                    self.max_active = max(self.max_active, self.active)
            def _leave(self):
                with self.guard:
                    self.active -= 1
            def send(self, chat_id, text):
                self._enter()
                try:
                    time.sleep(0.01)
                    self.sends += 1
                    self.calls.append("send")
                    return 20
                finally:
                    self._leave()
            def edit(self, chat_id, message_id, text):
                self._enter()
                try:
                    time.sleep(0.02)
                    self.edits += 1
                    self.calls.append(("edit", message_id))
                    if self.edits == 1:
                        raise TelegramApiError("Telegram Bot API 请求失败：message to edit not found")
                finally:
                    self._leave()
        bot = SlowBot()
        reporter = ProgressReporter(bot, 1)
        reporter.progress_id = 1
        results = []
        threads = [threading.Thread(target=lambda text=text: results.append(reporter.update(text, force=True)))
                   for text in ("一", "二")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(2)
        self.assertEqual(bot.sends, 1)
        self.assertEqual(bot.max_active, 1)
        self.assertEqual(reporter.progress_id, 20)
        self.assertFalse(reporter.locked)
        self.assertEqual(len(results), 2)

    def test_parse_public(self):
        link = parse_message_link("https://t.me/example/44")
        self.assertEqual(link.chat_ref, "@example")
        self.assertEqual(link.message_id, 44)
        self.assertIsNone(link.numeric_chat_id)

    def test_parse_private_channel(self):
        link = parse_message_link("https://t.me/c/123/44")
        self.assertEqual(link.chat_ref, "-100123")
        self.assertEqual(link.numeric_chat_id, "-100123")

    def test_reject_non_message(self):
        with self.assertRaises(LinkBotError):
            parse_message_link("https://t.me/example")

    def test_process_download_then_forward(self):
        fake = FakeTgdl()
        cfg = Config("token", 1, "password", target_id="-100999", poll_seconds=0, download_timeout=1)
        progress = []
        result = LinkTransfer(cfg, fake).process("https://t.me/c/123/44", progress.append)
        self.assertEqual(result, "转存成功，共 1 个媒体。")
        self.assertEqual(fake.submitted, ["https://t.me/c/123/44"])
        self.assertEqual(fake.forwarded, [([9], "-100999")])
        self.assertTrue(any("下载完成" in text for text in progress))
        self.assertTrue(any("转存成功" in text for text in progress))

    def test_wait_forward_keeps_waiting_while_backend_is_processing(self):
        class SlowForwardApi(FakeTgdl):
            def __init__(self):
                super().__init__()
                self.calls = 0

            def forward_queue(self):
                self.calls += 1
                if self.calls == 1:
                    return {"items": [{"messageId": 44, "status": "processing", "destinationStates": []}]}
                return super().forward_queue()

        fake = SlowForwardApi()
        cfg = Config("token", 1, "password", target_id="-100999", poll_seconds=0, download_timeout=1)
        result = LinkTransfer(cfg, fake)._wait_forward(parse_message_link("https://t.me/c/123/44"), [44], time.monotonic())
        self.assertEqual(result, "转存成功，共 1 个媒体。")

    def test_process_media_group_forwards_all_new_members(self):
        fake = FakeTgdl(grouped_count=3, rows=[
            {"id": 9, "group_id": "-100123", "message_id": 42},
            {"id": 10, "group_id": "-100123", "message_id": 43},
            {"id": 11, "group_id": "-100123", "message_id": 44},
        ])
        cfg = Config("token", 1, "password", target_id="-100999", poll_seconds=0, download_timeout=1)
        result = LinkTransfer(cfg, fake).process("https://t.me/c/123/44")
        self.assertEqual(result, "✅ 转存成功，已保持相册分组，共 3 个媒体。")
        self.assertEqual(fake.albums[0][:2], ([9, 10, 11], "-100999"))

    def test_rejects_album_larger_than_telegram_limit(self):
        fake = FakeTgdl(grouped_count=11)
        cfg = Config("token", 1, "password", target_id="-100999", poll_seconds=0, download_timeout=1)
        with self.assertRaisesRegex(LinkBotError, "10 项限制"):
            LinkTransfer(cfg, fake).process("https://t.me/c/123/44")
        self.assertEqual(fake.forwarded, [])
        self.assertEqual(fake.albums, [])

    def test_media_group_does_not_mix_other_chat(self):
        fake = FakeTgdl(grouped_count=2, rows=[
            {"id": 9, "group_id": "-100123", "message_id": 43},
            {"id": 10, "group_id": "-100999", "message_id": 44},
        ])
        cfg = Config("token", 1, "password", target_id="-100999", poll_seconds=0, download_timeout=0.01)
        with patch("link_bot.DOWNLOAD_INACTIVITY_TIMEOUT", 0.01):
            with self.assertRaises(LinkBotError):
                LinkTransfer(cfg, fake).process("https://t.me/c/123/44")
        self.assertEqual(fake.forwarded, [])

    def test_process_real_api_camel_case_download_fields(self):
        fake = FakeTgdl(grouped_count=2, rows=[
            {"id": 9, "groupId": "-100123", "messageId": 43},
            {"id": 10, "groupId": "-100123", "messageId": 44},
        ])
        cfg = Config("token", 1, "password", target_id="-100999", poll_seconds=0, download_timeout=1)
        result = LinkTransfer(cfg, fake).process("https://t.me/c/123/44")
        self.assertEqual(result, "✅ 转存成功，已保持相册分组，共 2 个媒体。")
        self.assertEqual(fake.albums[0][:2], ([9, 10], "-100999"))

    def test_media_group_entry_without_media_row(self):
        fake = FakeTgdl(grouped_count=5, rows=[
            {"id": 20, "groupId": "-100123", "messageId": 8345},
            {"id": 21, "groupId": "-100123", "messageId": 8346},
            {"id": 22, "groupId": "-100123", "messageId": 8347},
            {"id": 23, "groupId": "-100123", "messageId": 8348},
            {"id": 24, "groupId": "-100123", "messageId": 8349},
        ])
        cfg = Config("token", 1, "password", target_id="-100999", poll_seconds=0, download_timeout=1)
        result = LinkTransfer(cfg, fake).process("https://t.me/c/123/8344")
        self.assertEqual(result, "✅ 转存成功，已保持相册分组，共 5 个媒体。")
        self.assertEqual(fake.albums[0][:2], ([20, 21, 22, 23, 24], "-100999"))

    def test_download_wait_allows_progress_after_initial_poll(self):
        class ProgressTgdl(FakeTgdl):
            def downloads(self):
                self.download_polls += 1
                if self.download_polls == 1:
                    return []
                return [{"id": 9, "group_id": "-100123", "message_id": 44, "size": 100}]

        transfer = LinkTransfer(Config("token", 1, "password", poll_seconds=0), ProgressTgdl())
        with patch("link_bot.DOWNLOAD_INACTIVITY_TIMEOUT", 0.05):
            rows = transfer._find_downloads(parse_message_link("https://t.me/c/123/44"), set(), 1, time.monotonic())
        self.assertEqual([row["id"] for row in rows], [9])

    def test_download_wait_uses_active_queue_progress(self):
        class ActiveDownloadTgdl(FakeTgdl):
            def __init__(self):
                super().__init__(rows=[{"id": 9, "group_id": "-100123", "message_id": 44, "size": 100}])
                self.active_polls = 0

            def downloads(self):
                self.download_polls += 1
                return self.rows if self.download_polls >= 4 else []

            def queue_snapshot(self):
                self.active_polls += 1
                if self.active_polls <= 3:
                    return {"active": [{"groupId": "-100123", "messageId": 44, "fileName": "big-video.m4v", "received": self.active_polls * 10, "total": 100, "progress": self.active_polls * 10}]}
                return {"active": []}

        progress = []
        transfer = LinkTransfer(Config("token", 1, "password", poll_seconds=0), ActiveDownloadTgdl())
        with patch("link_bot.DOWNLOAD_INACTIVITY_TIMEOUT", 0.01):
            rows = transfer._find_downloads(parse_message_link("https://t.me/c/123/44"), set(), 1, time.monotonic(), progress.append)
        self.assertEqual([row["id"] for row in rows], [9])
        self.assertTrue(any("总进度" in text and "/s" in text for text in progress))
        self.assertTrue(any("big-video.m4v" in text for text in progress))

    def test_download_wait_fails_after_inactivity(self):
        class EmptyTgdl(FakeTgdl):
            def __init__(self):
                super().__init__(rows=[{"id": 0}])

            def downloads(self):
                self.download_polls += 1
                return []

        transfer = LinkTransfer(Config("token", 1, "password", poll_seconds=0), EmptyTgdl())
        with patch("link_bot.DOWNLOAD_INACTIVITY_TIMEOUT", 0.01):
            rows = transfer._find_downloads(parse_message_link("https://t.me/c/123/44"), set(), 1, time.monotonic())
        self.assertEqual(rows, [])

    def test_upload_wait_allows_status_progress_within_window(self):
        api = TgdlApi.__new__(TgdlApi)
        api.ensure_login = lambda: None
        release_submit = threading.Event()
        status_calls = []

        def request(method, path, payload=None, timeout=30):
            if method == "POST":
                release_submit.wait(1)
                return {"success": True, "count": 1}
            status_calls.append(len(status_calls))
            if len(status_calls) >= 3:
                release_submit.set()
            return {"current": len(status_calls), "uploaded": len(status_calls) * 10, "bytes": 100, "totalBytes": 100}

        api.request = request
        with patch("link_bot.time.sleep", return_value=None), patch("link_bot.UPLOAD_INACTIVITY_TIMEOUT", 0.2):
            result = api.forward_group([9], "-100999", 2)
        self.assertTrue(result["success"])
        self.assertGreaterEqual(len(status_calls), 1)

    def test_upload_state_callback_contains_transfer_fields(self):
        api = TgdlApi.__new__(TgdlApi)
        api.ensure_login = lambda: None
        release_submit = threading.Event()
        states = []
        def request(method, path, payload=None, timeout=30):
            if method == "POST":
                release_submit.wait(1)
                return {"success": True, "count": 1}
            release_submit.set()
            return {"current": 1, "uploaded": 50, "bytes": 100, "totalBytes": 100, "stage": "uploading"}
        api.request = request
        with patch("link_bot.time.sleep", return_value=None):
            api.forward_group([9], "-100999", 2, file_names=["clip.mp4"], on_progress_state=states.append)
        self.assertTrue(states)
        self.assertEqual(states[0]["filename"], "clip.mp4")
        self.assertEqual(states[0]["bytes_current"], 50)

    def test_upload_state_callback_exception_does_not_abort_upload(self):
        api = TgdlApi.__new__(TgdlApi)
        api.ensure_login = lambda: None
        release_submit = threading.Event()
        def request(method, path, payload=None, timeout=30):
            if method == "POST":
                release_submit.wait(1)
                return {"success": True, "count": 1}
            release_submit.set()
            return {"current": 1, "uploaded": 50, "bytes": 100, "totalBytes": 100, "stage": "uploading"}
        api.request = request
        def broken(_state):
            raise TypeError("callback failure")
        with patch("link_bot.time.sleep", return_value=None):
            result = api.forward_group([9], "-100999", 2, file_names=["clip.mp4"], on_progress_state=broken)
        self.assertTrue(result["success"])

    def test_upload_budget_is_not_capped_at_thirty_minutes(self):
        fake = FakeTgdl(grouped_count=2, rows=[
            {"id": 9, "group_id": "-100123", "message_id": 43, "size": 1_000_000_000},
            {"id": 10, "group_id": "-100123", "message_id": 44, "size": 1_000_000_000},
        ])
        cfg = Config("token", 1, "password", target_id="-100999", poll_seconds=0, download_timeout=1)
        result = LinkTransfer(cfg, fake).process("https://t.me/c/123/44")
        self.assertIn("转存成功", result)
        self.assertGreater(fake.albums[0][2], 1800.0)

    def test_upload_wait_fails_after_inactivity(self):
        api = TgdlApi.__new__(TgdlApi)
        api.ensure_login = lambda: None
        release_submit = threading.Event()

        def request(method, path, payload=None, timeout=30):
            if method == "POST":
                release_submit.wait(2)
                return {"success": True, "count": 1}
            return {"current": 0, "uploaded": 0, "bytes": 100, "totalBytes": 100}

        api.request = request
        with patch("link_bot.UPLOAD_INACTIVITY_TIMEOUT", 0.0):
            with self.assertRaisesRegex(LinkBotError, "连续 2 分钟没有进展"):
                api.forward_group([9], "-100999", 2)


class ReliabilityBoundaryTests(unittest.TestCase):
    def response(self, status=200, body=b'{}', error=None):
        class R:
            def __init__(self): self.status=status
            def __enter__(self): return self
            def __exit__(self,*args): return False
            def read(self):
                if error: raise error
                return body
        return R()
    def api_http(self, status, body):
        api = TelegramBotApi('test-token'); api.opener = type('O', (), {'open': lambda _, req, timeout=30: self.response(status, body)})()
        return api
    def test_http_boundaries_are_network_unknown(self):
        for status, body in [(500,b'{"error":"x"}'),(408,b'{"error":"x"}'),(200,b'<html>'),(200,b''),(200,b'   ')]:
            with self.subTest(status=status, body=body):
                with self.assertRaises(NetworkError): self.api_http(status, body).call('sendMessage', {})
    def test_read_exceptions_are_network_unknown(self):
        import http.client, socket
        for error in (socket.timeout(), UnicodeDecodeError('utf8', b'\xff', 0, 1, 'bad'), http.client.IncompleteRead(b'x')):
            with self.subTest(error=type(error).__name__):
                api=TelegramBotApi('x'); api.opener=type('O',(),{'open':lambda _,r,timeout=30:self.response(error=error)})()
                with self.assertRaises(NetworkError): api.call('sendMessage', {})
    def test_invalid_send_result_does_not_retry(self):
        for result in ('bad', {'x': 1}, {'message_id': 'bad'}):
            api=TelegramBotApi('x'); api.request=lambda *a, result=result, **k: {'ok':True,'result':result}
            with self.assertRaises(NetworkError): api.send(1,'x')
    def test_repeated_edit_timeout_never_sends_replacement(self):
        class B:
            def __init__(self): self.calls = []
            def send(self, *a): self.calls.append("send"); return 9
            def edit(self, *a): self.calls.append("edit"); raise NetworkError("timeout")
        b = B(); r = ProgressReporter(b, 1); r.progress_id = 1
        self.assertFalse(r.update("一", True))
        self.assertFalse(r.update("二", True))
        self.assertEqual(b.calls, ["edit", "edit"])
        self.assertFalse(r.locked)
        self.assertEqual(r.progress_id, 1)

    def test_replacement_unknown_locks_and_nonwhitelist_does_not_replace(self):
        class B:
            def __init__(self, err): self.c=[]; self.err=err
            def send(self,*a): self.c.append('send'); raise NetworkError('timeout')
            def edit(self,*a): self.c.append('edit'); raise self.err
        b=B(TelegramApiError('message to edit not found')); r=ProgressReporter(b,1); r.progress_id=1; r.update('x',True); r.update('y',True); self.assertEqual(b.c,['edit','send'])
        b=B(TelegramApiError('Too Many Requests')); r=ProgressReporter(b,1); r.progress_id=1; r.update('x',True); self.assertEqual(b.c,['edit'])

    def test_fail_sends_once_after_explicit_initial_failure(self):
        class B:
            def __init__(self): self.calls=[]
            def send(self,*a): self.calls.append("send"); return 4
            def edit(self,*a): self.calls.append("edit")
        b=B(); r=ProgressReporter(b,1); self.assertTrue(r.fail("错误")); self.assertEqual(b.calls,["send"]); r.fail("再次"); self.assertEqual(b.calls,["send"])

    def test_fail_does_not_send_after_unknown_initial(self):
        class B:
            def send(self,*a): raise NetworkError("timeout")
            def edit(self,*a): raise AssertionError()
        b=B(); r=ProgressReporter(b,1); r.start("开始"); r.fail("错误"); r.update("错误",True)

    def test_fallback_unknown_or_api_failure_locks(self):
        for error in (NetworkError("timeout"), TelegramApiError("bad request")):
            class B:
                def __init__(self): self.calls=0
                def send(self,*a): self.calls+=1; raise error
                def edit(self,*a): raise AssertionError()
            b=B(); r=ProgressReporter(b,1); r.fail("错误"); r.fail("再次"); r.update("再次",True); self.assertEqual(b.calls,1)

    def test_replacement_success_then_second_replace_is_blocked(self):
        class B:
            def __init__(self): self.sends=0; self.edits=0
            def send(self,*a): self.sends+=1; return 9
            def edit(self,*a): self.edits+=1; raise TelegramApiError("message to edit not found")
        b=B(); r=ProgressReporter(b,1); r.progress_id=1; r.update("a",True); r.update("b",True); self.assertEqual(b.sends,1)

    def test_response_read_connection_reset_is_network_error(self):
        api = TelegramBotApi("x")
        api.opener = type("O", (), {"open": lambda _, req, timeout=30: self.response(error=ConnectionResetError("reset"))})()
        with self.assertRaisesRegex(NetworkError, "ConnectionResetError"):
            api.call("sendMessage", {})

    def test_local_response_read_connection_reset_is_local_unavailable(self):
        api = JsonHttp("http://127.0.0.1:3000")
        api.opener = type("O", (), {"open": lambda _, req, timeout=30: self.response(error=ConnectionResetError("reset"))})()
        with self.assertRaises(LocalServiceUnavailable):
            api.request("GET", "/health")

    def test_http_error_classification(self):
        import urllib.error
        def check(code, body, error_type):
            api=TelegramBotApi("x")
            def opener(req, timeout=30):
                raise urllib.error.HTTPError(req.full_url, code, "x", {}, io.BytesIO(body))
            api.opener=type("O",(),{"open":staticmethod(opener)})()
            with self.assertRaises(error_type): api.call("sendMessage", {})
        check(500,b'{"error":"x"}',NetworkError); check(408,b'{"error":"x"}',NetworkError)
        check(400,b'{"ok":false,"description":"bad"}',TelegramApiError); check(400,b'<html>',NetworkError)

if __name__ == "__main__":
    unittest.main()
