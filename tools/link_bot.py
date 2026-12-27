#!/usr/bin/env python3
"""Private Telegram link bot for a local tgdl-server instance.

The bot only accepts private messages from OWNER_ID. It delegates Telegram account
work to the local botnick HTTP API and never handles a Telegram user session.
"""
from __future__ import annotations

import dataclasses
import hashlib
import hmac
import http.client
import socket
import json
import os
import queue
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import datetime
import uuid
from http.cookiejar import CookieJar
from typing import Any, Callable
from pathlib import Path


LINK_RE = re.compile(r"^https?://(?:t\.me|telegram\.me)/([^?#]+?)/?(?:\?.*)?$")
LOG_PATH = Path(__file__).with_name("linkbot.log")
STATE_PATH = Path(__file__).with_name("linkbot-state.json")
SAFE_DEBUG_ENV = "TGDL_SAFE_DEBUG"
LOG_HMAC_KEY_ENV = "TGDL_LOG_HMAC_KEY"
LOG_HASH_PREFIX = "h1_"
# A transfer may legitimately take longer than this while it continues to
# make progress.  Tests override these constants with a short interval.
DOWNLOAD_INACTIVITY_TIMEOUT = 120.0
UPLOAD_INACTIVITY_TIMEOUT = 120.0


def _safe_debug_hash_key() -> bytes | None:
    if os.environ.get(SAFE_DEBUG_ENV, "").strip().lower() not in {"1", "true"}:
        return None
    key = os.environ.get(LOG_HMAC_KEY_ENV, "").strip()
    return key.encode("utf-8") if len(key) >= 32 else None


def _log_hash_tag(key: bytes | None, kind: str, value: str) -> str:
    if key is None:
        return ""
    digest = hmac.new(key, f"{kind}\0{value}".encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    return f":{LOG_HASH_PREFIX}{digest}"


_LOG_REDACT_RE = re.compile(
    r"(?P<url>https?://[^\s?]+(?:\?[^\s]*)?)"
    r"|(?P<token>bot\d+:[A-Za-z0-9_-]+)"
    r"|(?P<secret>\b(?:password|passwd|pwd|secret|token)\s*[=:]\s*"
    r"(?:\"(?P<secret_dq>[^\"]*)\"|'(?P<secret_sq>[^']*)'|(?P<secret_value>[^\s'\",}]+)))"
    r"|(?P<number>\b\d{6,}\b)",
    re.I,
)


def _safe_log_text(value: Any, limit: int = 160, *, basename: bool = True) -> str | None:
    """Remove paths, control characters and common credentials from log text."""
    if value is None:
        return None
    text = str(value).replace("\\", "/")
    hash_key = _safe_debug_hash_key()

    def redact(match: re.Match[str]) -> str:
        if match.group("url"):
            kind, raw = "url", match.group(0)
        elif match.group("token"):
            kind, raw = "token", match.group(0)
        elif match.group("secret"):
            kind = "secret"
            raw = next(
                value
                for value in (match.group("secret_dq"), match.group("secret_sq"), match.group("secret_value"))
                if value is not None
            )
        else:
            kind, raw = "number", match.group(0)
        return f"[redacted-{kind}{_log_hash_tag(hash_key, kind, raw)}]"

    text = _LOG_REDACT_RE.sub(redact, text)
    if basename:
        text = text.rsplit("/", 1)[-1]
    text = re.sub(r"[\x00-\x1f\x7f]", " ", text).strip()
    return text[:limit] or None


def _safe_album_id(value: Any, limit: int = 64) -> str | None:
    """Keep album identifiers intact while removing control characters."""
    if value is None:
        return None
    text = re.sub(r"[\x00-\x1f\x7f]", " ", str(value)).strip()
    return text[:limit] or None


class BusinessJsonlLogger:
    """Best-effort, bounded JSONL logger for transfer business events."""
    def __init__(self, path: str | Path | None = None, max_bytes: int = 2 * 1024 * 1024, backups: int = 3):
        self.path = Path(path) if path is not None else Path.home() / "Library" / "Application Support" / "BotnickTGDL" / "logs" / "botnick.jsonl"
        self.max_bytes, self.backups = max(1024, int(max_bytes)), max(0, int(backups))
        self._lock = threading.Lock()
        self._last_progress: dict[tuple[str, str], float] = {}

    def emit(self, *, task_id: str, phase: str, status: str, album_id: Any = None,
             filename: Any = None, bytes_current: Any = None, bytes_total: Any = None,
             bytes_per_sec: Any = None, done_count: Any = None, total_count: Any = None,
             error: Any = None) -> None:
        try:
            now = time.monotonic()
            if status == "progress":
                key = (str(task_id), phase)
                with self._lock:
                    previous = self._last_progress.get(key)
                    if previous is not None and now - previous < 1.0:
                        return
                    self._last_progress[key] = now
            row = {
                "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "task_id": str(task_id), "album_id": _safe_album_id(album_id), "phase": phase,
                "filename": _safe_log_text(filename), "bytes_current": _int_or_none(bytes_current),
                "bytes_total": _int_or_none(bytes_total), "bytes_per_sec": _number_or_none(bytes_per_sec),
                "done_count": _int_or_none(done_count), "total_count": _int_or_none(total_count),
                "status": status, "error": _safe_log_text(error),
            }
            encoded = (json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
            with self._lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                if self.path.exists() and self.path.stat().st_size + len(encoded) > self.max_bytes:
                    for index in range(self.backups, 0, -1):
                        source = self.path.with_name(self.path.name + (f".{index - 1}" if index > 1 else ""))
                        target = self.path.with_name(self.path.name + f".{index}")
                        if source.exists():
                            source.replace(target)
                with self.path.open("ab") as handle:
                    handle.write(encoded)
        except Exception:
            pass


def _int_or_none(value: Any) -> int | None:
    try:
        return None if value is None or value == "" else int(value)
    except (TypeError, ValueError):
        return None


def _number_or_none(value: Any) -> float | int | None:
    try:
        return None if value is None or value == "" else float(value)
    except (TypeError, ValueError):
        return None

# Telegram shows these entries in the bot command menu. Keep descriptions short
# enough for mobile clients while making the private, owner-only scope clear.
BOT_COMMANDS = (
    ("start", "开始使用转存 Bot"),
    ("help", "查看帮助和支持的命令"),
    ("status", "查看下载与转存状态"),
    ("ping", "检查 Bot 是否在线"),
    ("cancel", "取消当前任务"),
    ("settings", "查看设置与管理入口"),
    ("manage", "打开管理入口"),
    ("clear", "清理媒体与下载记录"),
)


def log_event(text: str) -> None:
    """Append a short, non-secret diagnostic line for local troubleshooting."""
    line = _safe_log_text(text, limit=240, basename=False)
    if not line:
        return
    try:
        with LOG_PATH.open("a", encoding="utf-8") as handle:
            handle.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {line}\n")
        os.chmod(LOG_PATH, 0o600)
    except OSError:
        pass


def load_completed_links() -> set[str]:
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        return {str(value) for value in data.get("completed", [])}
    except (OSError, ValueError, TypeError):
        return set()


def save_completed_links(values: set[str]) -> None:
    try:
        temporary = STATE_PATH.with_suffix(".tmp")
        temporary.write_text(json.dumps({"completed": sorted(values)}, ensure_ascii=False), encoding="utf-8")
        os.chmod(temporary, 0o600)
        temporary.replace(STATE_PATH)
        os.chmod(STATE_PATH, 0o600)
    except OSError:
        pass


def human_bytes(value: int) -> str:
    amount = float(max(0, value))
    for unit in ("B", "KB", "MB", "GB"):
        if amount < 1024 or unit == "GB":
            return f"{amount:.1f} {unit}" if unit != "B" else f"{int(amount)} B"
        amount /= 1024
    return f"{amount:.1f} GB"


def display_name(value: str, limit: int = 64) -> str:
    name = str(value or "当前媒体").replace("\n", " ").strip()
    if len(name) <= limit:
        return name
    return name[: limit - 1] + "…"


class LinkBotError(RuntimeError):
    pass


class TelegramApiError(LinkBotError):
    """Telegram accepted the request but returned an API-level failure."""


class NetworkError(LinkBotError):
    """The request outcome is unknown because transport failed or timed out."""


class LocalServiceUnavailable(LinkBotError):
    """The local tgdl service could not be reached."""


def _int_field(row: dict[str, Any], *names: str) -> int | None:
    """Read an integer field from either the API or test spelling."""
    for name in names:
        value = row.get(name)
        if value is None or value == "":
            continue
        try:
            return int(value)
        except (TypeError, ValueError):
            continue
    return None


def _text_field(row: dict[str, Any], *names: str) -> str:
    for name in names:
        value = row.get(name)
        if value is not None:
            return str(value)
    return ""


@dataclasses.dataclass(frozen=True)
class MessageLink:
    raw: str
    chat_ref: str
    message_id: int
    numeric_chat_id: str | None


def parse_message_link(raw: str) -> MessageLink:
    value = raw.strip()
    parsed = urllib.parse.urlparse(value)
    if parsed.scheme not in {"http", "https"} or parsed.netloc.lower() not in {"t.me", "telegram.me"}:
        raise LinkBotError("请发送一条 t.me 或 telegram.me 消息链接。")
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) == 3 and parts[0].lower() == "c":
        if not parts[1].isdigit() or not parts[2].isdigit():
            raise LinkBotError("消息链接格式无效。")
        if int(parts[2]) <= 0:
            raise LinkBotError("消息号无效。")
        return MessageLink(value, f"-100{parts[1]}", int(parts[2]), f"-100{parts[1]}")
    if len(parts) == 2 and parts[0] and parts[1].isdigit():
        if int(parts[1]) <= 0 or parts[0].lower() in {"joinchat", "addlist"}:
            raise LinkBotError("消息链接格式无效。")
        return MessageLink(value, "@" + parts[0].lstrip("@"), int(parts[1]), None)
    raise LinkBotError("请发送一条公开或 /c/ 消息链接。")


class JsonHttp:
    def __init__(self, base_url: str):
        self.base = base_url.rstrip("/")
        self.cookies = CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cookies))

    def request(self, method: str, path: str, payload: Any = None, timeout: float = 30) -> Any:
        body = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=body, headers=headers, method=method)
        try:
            with self.opener.open(req, timeout=timeout) as resp:
                status = int(getattr(resp, "status", 200))
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            try:
                raw = exc.read()
                data = json.loads(raw.decode("utf-8"))
                if not isinstance(data, dict) or not data:
                    raise ValueError("invalid JSON object")
            except Exception as parse_exc:
                raise NetworkError(f"HTTP {exc.code}: invalid error response ({type(parse_exc).__name__})") from exc
            if exc.code >= 500 or exc.code == 408:
                raise NetworkError(f"HTTP {exc.code}: {data}") from exc
            raise LinkBotError(f"HTTP {exc.code}: {data}") from exc
        except (UnicodeDecodeError, json.JSONDecodeError, http.client.HTTPException, socket.timeout, TimeoutError) as exc:
            raise NetworkError(f"HTTP transport failed: {type(exc).__name__}") from exc
        except urllib.error.URLError as exc:
            reason = exc.reason
            if isinstance(reason, (socket.timeout, TimeoutError)) or "timed out" in str(reason).lower():
                raise NetworkError("HTTP transport timed out") from exc
            if self.base.startswith("https://api.telegram.org"):
                raise NetworkError("Telegram Bot API network failure") from exc
            raise LocalServiceUnavailable("本机 botnick 服务不可用。") from exc
        except OSError as exc:
            if self.base.startswith("https://api.telegram.org"):
                raise NetworkError(f"HTTP transport failed: {type(exc).__name__}") from exc
            raise LocalServiceUnavailable("本机 botnick 服务不可用。") from exc
        try:
            text = raw.decode("utf-8")
            data = json.loads(text)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise NetworkError(f"HTTP {status}: invalid JSON response ({type(exc).__name__})") from exc
        if not isinstance(data, dict) or not data:
            raise NetworkError(f"HTTP {status}: response is not a JSON object")
        if status >= 500 or status == 408:
            raise NetworkError(f"HTTP {status}: {data}")
        if status >= 400:
            raise LinkBotError(f"HTTP {status}: {data}")
        return data


class TelegramBotApi(JsonHttp):
    def __init__(self, token: str):
        super().__init__(f"https://api.telegram.org/bot{token}")

    def call(self, method: str, payload: Any | None = None, timeout: float = 40) -> Any:
        try:
            result = self.request("POST", f"/{method}", payload or {}, timeout=timeout)
        except NetworkError:
            raise
        except LinkBotError as exc:
            raise TelegramApiError(f"Telegram Bot API 请求失败：{exc}") from exc
        if result.get("ok") is not True:
            raise TelegramApiError(f"Telegram Bot API 请求失败：{result}")
        return result.get("result")

    def send(self, chat_id: int, text: str) -> int | None:
        result = self.call("sendMessage", {"chat_id": chat_id, "text": text}, timeout=30)
        if not isinstance(result, dict) or isinstance(result.get("message_id"), bool) or not isinstance(result.get("message_id"), int):
            raise NetworkError("Telegram sendMessage returned an invalid result")
        return result["message_id"]

    def edit(self, chat_id: int, message_id: int, text: str) -> None:
        result = self.call("editMessageText", {"chat_id": chat_id, "message_id": message_id, "text": text}, timeout=30)
        if not (isinstance(result, dict) or result is True):
            raise NetworkError("Telegram editMessageText returned an invalid result")

    def set_commands(self, chat_id: int | None = None) -> None:
        """Register the owner-facing menu without exposing credentials."""
        payload: dict[str, Any] = {
            "commands": [{"command": command, "description": description} for command, description in BOT_COMMANDS],
        }
        if chat_id is not None:
            payload["scope"] = {"type": "chat", "chat_id": chat_id}
        self.call("setMyCommands", payload, timeout=30)


class TgdlApi(JsonHttp):
    def __init__(self, base_url: str, password: str):
        super().__init__(base_url)
        self.password = password
        self.logged_in = False
        self.login_lock = threading.Lock()

    def ensure_login(self) -> None:
        if self.logged_in:
            return
        with self.login_lock:
            if self.logged_in:
                return
            result = self.request("POST", "/api/login", {"password": self.password}, timeout=30)
            if result.get("success") is not True or result.get("role") != "admin":
                raise LinkBotError("botnick 面板登录失败。")
            self.logged_in = True

    def submit_url(self, url: str) -> dict[str, Any]:
        self.ensure_login()
        result = self.request("POST", "/api/download/url", {"url": url}, timeout=60)
        rows = result.get("results") or []
        if not rows or not rows[0].get("ok"):
            raise LinkBotError(str(rows[0].get("error", "botnick 未受理这条链接")) if rows else "botnick 未返回受理结果")
        return rows[0]

    def downloads(self) -> list[dict[str, Any]]:
        self.ensure_login()
        return list((self.request("GET", "/api/downloads/all?limit=500", timeout=30).get("files") or []))

    def queue_snapshot(self) -> dict[str, Any]:
        self.ensure_login()
        return self.request("GET", "/api/queue/snapshot", timeout=30)

    def enqueue_forward(self, download_ids: list[int], destination: str) -> dict[str, Any]:
        self.ensure_login()
        return self.request("POST", "/api/forward-queue", {"ids": download_ids, "destination": destination}, timeout=30)

    def forward_group(self, download_ids: list[int], destination: str, timeout: float, progress: Callable[[str], None] | None = None, file_names: list[str] | None = None, on_progress_state: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
        """Send a downloaded media group as one Telegram album."""
        self.ensure_login()
        progress_id = str(time.time_ns())
        result: dict[str, Any] = {}
        failure: list[BaseException] = []

        def submit() -> None:
            try:
                result.update(self.request(
                    "POST",
                    "/api/forward-queue/group",
                    {"ids": download_ids, "destination": destination, "progressId": progress_id},
                    timeout=max(60.0, timeout),
                ))
            except BaseException as exc:  # surfaced below in the caller thread
                failure.append(exc)

        worker = threading.Thread(target=submit, name="tgdl-album-submit", daemon=True)
        worker.start()
        started = time.monotonic()
        last_status = ""
        last_bytes = 0
        last_media = 0
        last_progress = started
        last_time = started
        stalled = False
        names = [display_name(name) for name in (file_names or [])]
        if len(names) < len(download_ids):
            names.extend(f"媒体 {index + 1}" for index in range(len(names), len(download_ids)))
        # The POST has its own size-aware socket timeout.  Do not cancel a
        # healthy large album merely because Telegram has not emitted a new
        # byte in the last two minutes.  Small requests retain the short
        # inactivity guard used for genuinely stalled operations.
        while worker.is_alive():
            if (UPLOAD_INACTIVITY_TIMEOUT <= 0 or timeout <= UPLOAD_INACTIVITY_TIMEOUT) and time.monotonic() - last_progress >= UPLOAD_INACTIVITY_TIMEOUT:
                stalled = True
                break
            try:
                state = self.request("GET", "/api/forward-queue/group/status?progressId=" + urllib.parse.quote(progress_id), timeout=10)
                current = int(state.get("current") or 0)
                total = int(state.get("total") or len(download_ids))
                uploaded = int(state.get("uploaded") or 0)
                size = int(state.get("bytes") or 0)
                completed_bytes = int(state.get("completedBytes") or 0)
                total_bytes = int(state.get("totalBytes") or 0)
                stage = str(state.get("stage") or "uploading")
                aggregate = completed_bytes + uploaded
                previous_bytes = last_bytes
                if aggregate > last_bytes or current > last_media:
                    last_bytes = max(last_bytes, aggregate)
                    last_media = max(last_media, current)
                    last_progress = time.monotonic()
                if stage == "uploading" and current > 0 and size > 0:
                    now = time.monotonic()
                    elapsed = max(0.001, now - last_time)
                    speed = max(0, aggregate - previous_bytes) / elapsed
                    last_time = now
                    if total_bytes > 0:
                        percent = aggregate * 100 // total_bytes
                    else:
                        percent = uploaded * 100 // size
                    lines = [f"📤 上传相册 · {min(current, total)}/{total} 个媒体 · {human_bytes(int(speed))}/s"]
                    for index, name in enumerate(names[:total], start=1):
                        if index < current:
                            lines.append(f"✅ {name} · 已完成")
                        elif index == current:
                            current_percent = uploaded * 100 // size
                            lines.append(f"⬆️ {name} · {current_percent}% · {human_bytes(uploaded)}/{human_bytes(size)}")
                        else:
                            lines.append(f"⏳ {name} · 等待上传")
                    lines.append(f"总进度 {human_bytes(aggregate)}/{human_bytes(total_bytes)}（{percent}%）")
                    text = "\n".join(lines)
                    if on_progress_state is not None:
                        try:
                            index = current - 1
                            filename = names[index] if 0 <= index < len(names) else None
                            on_progress_state({
                                "filename": filename, "bytes_current": aggregate,
                                "bytes_total": total_bytes, "bytes_per_sec": speed,
                                "done_count": min(current, total), "total_count": total,
                            })
                        except Exception:
                            pass
                elif stage == "fallback":
                    text = f"⚠️ Telegram 拒绝成组发送，正在逐个上传 {current}/{total} 个媒体。"
                elif stage == "complete":
                    text = f"✅ 整组上传完成 {total}/{total}，正在确认频道回执。"
                else:
                    text = f"📤 正在准备整组上传 {current}/{total} 个媒体。"
                if text != last_status and progress is not None:
                    progress(text)
                    last_status = text
            except LinkBotError:
                pass
            time.sleep(2.0)
        worker.join(timeout=1.0)
        if failure:
            raise failure[0]
        if worker.is_alive():
            if stalled:
                raise LinkBotError("整组转存连续 2 分钟没有进展。")
            raise LinkBotError("整组转存等待超时。")
        return result

    def forward_queue(self) -> dict[str, Any]:
        self.ensure_login()
        return self.request("GET", "/api/forward-queue?page=1", timeout=30)

    def clear_downloads(self) -> int:
        """Queue safe bulk deletion of media, thumbnails, and catalogue rows.

        The bulk-delete endpoint only removes referenced media assets and rows.
        It never touches dashboard configuration or Telegram account sessions.
        """
        self.ensure_login()
        rows = self.downloads()
        ids = [int(row["id"]) for row in rows if str(row.get("id", "")).isdigit() and int(row["id"]) > 0]
        for start in range(0, len(ids), 2000):
            batch = ids[start:start + 2000]
            self.request("POST", "/api/downloads/bulk-delete", {"ids": batch}, timeout=30)
        return len(ids)


@dataclasses.dataclass(frozen=True)
class Config:
    bot_token: str
    owner_id: int
    dashboard_password: str
    target_id: str = "-1002131289388"
    dashboard_url: str = "http://127.0.0.1:37591"
    poll_seconds: float = 2.0
    download_timeout: float = 300.0

    @classmethod
    def from_env(cls) -> "Config":
        def need(name: str) -> str:
            value = os.environ.get(name, "").strip()
            if not value:
                raise LinkBotError(f"缺少配置 {name}。")
            return value
        return cls(
            bot_token=need("TGDL_BOT_TOKEN"),
            owner_id=int(need("TGDL_OWNER_ID")),
            dashboard_password=need("TGDL_DASHBOARD_PASSWORD"),
            target_id=os.environ.get("TGDL_TARGET_ID", cls.target_id).strip(),
            dashboard_url=os.environ.get("TGDL_DASHBOARD_URL", cls.dashboard_url).strip(),
            poll_seconds=float(os.environ.get("TGDL_POLL_SECONDS", cls.poll_seconds)),
            download_timeout=float(os.environ.get("TGDL_DOWNLOAD_TIMEOUT", cls.download_timeout)),
        )


class LinkTransfer:
    def __init__(self, config: Config, tgdl: TgdlApi, business_logger: BusinessJsonlLogger | None = None):
        self.config = config
        self.tgdl = tgdl
        self.business_logger = business_logger

    def process(self, raw_url: str, progress: Callable[[str], None] | None = None) -> str:
        task_id = str(uuid.uuid4())
        self._task_id = task_id
        self._total_count = 1
        self._completed_count = 0
        self._album_identifier = None
        self._last_filename = None
        self._total_bytes = None
        try:
            result = self._process(raw_url, progress)
            self._emit("final", "ok", album_id=self._album_identifier, filename=self._last_filename,
                       bytes_current=self._total_bytes, bytes_total=self._total_bytes,
                       done_count=self._total_count, total_count=self._total_count)
            return result
        except Exception as exc:
            self._emit("final", "failed", album_id=self._album_identifier, filename=self._last_filename,
                       bytes_current=self._total_bytes, bytes_total=self._total_bytes, error=exc,
                       done_count=self._completed_count, total_count=self._total_count)
            raise

    def _process(self, raw_url: str, progress: Callable[[str], None] | None = None) -> str:
        link = parse_message_link(raw_url)
        started = time.monotonic()
        # Snapshot catalog IDs before submitting. This keeps an unrelated
        # completion from being selected when the server is already busy.
        before = {record_id for row in self.tgdl.downloads() if (record_id := _int_field(row, "id")) is not None}
        accepted = self.tgdl.submit_url(link.raw)
        grouped_count = int(accepted.get("groupedCount") or 1)
        self._total_count = grouped_count
        self._album_identifier = accepted.get("groupedId")
        if grouped_count > 10:
            raise LinkBotError("这组媒体超过 Telegram 相册的 10 项限制，已停止转存。")
        grouped_message_ids = {
            int(value)
            for value in (accepted.get("groupedMessageIds") or [])
            if str(value).isdigit() and int(value) > 0
        }
        self._report(progress, f"📥 下载相册 · 0/{grouped_count} 个媒体。")
        self._emit("download", "progress", album_id=accepted.get("groupedId"), done_count=0, total_count=grouped_count)
        rows = self._find_downloads(link, before, grouped_count, started, progress, grouped_message_ids, self._album_identifier)
        if not rows:
            raise LinkBotError("下载完成但没有找到新的媒体记录。")
        if grouped_count > 1 and self._album_identifier is None:
            self._album_identifier = self._album_id(rows)
        self._last_filename = _text_field(rows[-1], "name", "fileName", "file_name") or None
        self._total_bytes = sum(_int_field(row, "size", "fileSize", "file_size") or 0 for row in rows) or None
        self._report(progress, f"下载完成 {len(rows)}/{grouped_count}，准备转存。")
        ids = [int(row.get("id", 0)) for row in rows]
        if any(item <= 0 for item in ids):
            raise LinkBotError("botnick 返回的下载记录无效。")
        message_ids = [_int_field(row, "messageId", "message_id") for row in rows]
        if any(message_id is None or message_id <= 0 for message_id in message_ids):
            raise LinkBotError("botnick 返回的下载记录缺少消息号。")
        group_forward = getattr(self.tgdl, "forward_group", None)
        if grouped_count > 1 and callable(group_forward):
            self._report(progress, f"正在转存整组 0/{len(rows)} 个媒体。")
            total_bytes = self._total_bytes or 0
            # Large videos need a longer HTTP context. Keep a bounded but
            # size-aware budget so the server is not canceled mid-upload.
            # Match the server-side album budget.  The previous throughput
            # estimate could expire the HTTP request while a large video was
            # still uploading, which surfaced as context canceled.
            upload_timeout = max(self.config.download_timeout + 120, total_bytes / 16_384.0 + 120.0)
            file_names = [_text_field(row, "name", "fileName", "file_name") for row in rows]
            status_callback = lambda status: self._report(progress, status)
            def state_callback(state: dict[str, Any]) -> None:
                self._completed_count = max(self._completed_count, min(int(state.get("done_count") or 0), len(rows)))
                if state.get("filename"):
                    self._last_filename = state["filename"]
                self._emit("upload", "progress", album_id=self._album_identifier or self._album_id(rows), **state)
            result = self.tgdl.forward_group(ids, self.config.target_id, upload_timeout, status_callback, file_names, state_callback)
            if result.get("success") is not True or int(result.get("count") or 0) != len(rows):
                raise LinkBotError("整组转存未完成。")
            self._completed_count = len(rows)
            if result.get("method") == "upload_album_fallback":
                result_text = f"⚠️ Telegram 拒绝原始相册，已按兼容媒体类型分组并补发成功，共 {len(rows)} 个媒体。"
            else:
                result_text = f"✅ 转存成功，已保持相册分组，共 {len(rows)} 个媒体。"
            self._report(progress, result_text)
            return result_text
        self.tgdl.enqueue_forward(ids, self.config.target_id)
        result = self._wait_forward(link, [message_id for message_id in message_ids if message_id is not None], started, progress)
        self._completed_count = len(rows)
        self._report(progress, result)
        return result

    @staticmethod
    def _report(progress: Callable[[str], None] | None, text: str) -> None:
        if progress is not None:
            progress(text)

    @staticmethod
    def _album_id(rows: list[dict[str, Any]]) -> Any:
        for row in rows:
            for name in ("grouped_id", "groupedId", "groupId", "group_id"):
                if row.get(name) is not None:
                    return row.get(name)
        return None

    def _emit(self, phase: str, status: str, **fields: Any) -> None:
        logger = self.business_logger
        if logger is not None:
            logger.emit(task_id=getattr(self, "_task_id", "unknown"), phase=phase, status=status, **fields)

    def _find_downloads(self, link: MessageLink, before: set[int], grouped_count: int, started: float, progress: Callable[[str], None] | None = None, grouped_message_ids: set[int] | None = None, album_id: Any = None) -> list[dict[str, Any]]:
        last_count = -1
        last_progress = time.monotonic()
        best_count = 0
        best_bytes = 0
        last_active_signature: tuple[Any, ...] | None = None
        last_download_bytes = 0
        last_download_time = time.monotonic()
        queue_snapshot = getattr(self.tgdl, "queue_snapshot", None)
        while True:
            rows = self.tgdl.downloads()
            candidates: list[dict[str, Any]] = []
            existing_group: list[dict[str, Any]] = []
            for row in rows:
                record_id = _int_field(row, "id")
                message_id = _int_field(row, "messageId", "message_id")
                if record_id is None or message_id is None:
                    continue
                if grouped_message_ids and message_id in grouped_message_ids:
                    if not link.numeric_chat_id or _text_field(row, "groupId", "group_id") == link.numeric_chat_id:
                        existing_group.append(row)
                if record_id in before or message_id <= 0:
                    continue
                if grouped_message_ids and message_id not in grouped_message_ids:
                    continue
                if link.numeric_chat_id and _text_field(row, "groupId", "group_id") != link.numeric_chat_id:
                    continue
                # Public usernames are resolved to numeric group IDs by tgdl.
                # A small message-ID window prevents unrelated fresh downloads
                # from being folded into this request.
                if not link.numeric_chat_id and abs(message_id - link.message_id) > 10:
                    continue
                candidates.append(row)
            candidates.sort(key=lambda item: _int_field(item, "messageId", "message_id") or 0)
            downloaded_bytes = 0
            for row in candidates:
                value = _int_field(row, "completedBytes", "downloadedBytes", "bytesDownloaded", "downloaded_bytes")
                if value is None and _text_field(row, "status").lower() in {"completed", "complete", "downloaded", "success"}:
                    value = _int_field(row, "size", "fileSize", "file_size")
                downloaded_bytes += max(0, value or 0)
            if len(candidates) > best_count or downloaded_bytes > best_bytes:
                best_count = max(best_count, len(candidates))
                best_bytes = max(best_bytes, downloaded_bytes)
                last_progress = time.monotonic()
            if callable(queue_snapshot):
                try:
                    active_rows = list((queue_snapshot().get("active") or []))
                    matched_active = []
                    for item in active_rows:
                        item_message_id = _int_field(item, "messageId", "message_id")
                        item_group_id = _text_field(item, "groupId", "group_id")
                        matches_group = bool(link.numeric_chat_id and item_group_id == link.numeric_chat_id)
                        matches_message = bool(grouped_message_ids and item_message_id in grouped_message_ids)
                        matches_public_window = bool(
                            not link.numeric_chat_id
                            and item_message_id is not None
                            and abs(item_message_id - link.message_id) <= 10
                        )
                        if not (matches_group or matches_message or matches_public_window):
                            continue
                        matched_active.append((
                            item_message_id,
                            _int_field(item, "received", "downloadedBytes", "downloaded_bytes"),
                            _int_field(item, "total", "size", "fileSize", "file_size"),
                            _int_field(item, "progress"),
                            _text_field(item, "fileName", "file_name", "name"),
                            _text_field(item, "status"),
                        ))
                    active_signature = tuple(sorted(matched_active, key=repr))
                    if active_signature and active_signature != last_active_signature:
                        last_active_signature = active_signature
                        now = time.monotonic()
                        last_progress = now
                        active_bytes = sum(value[1] or 0 for value in matched_active)
                        active_total = sum(value[2] or 0 for value in matched_active)
                        aggregate_bytes = downloaded_bytes + active_bytes
                        elapsed = max(0.001, now - last_download_time)
                        speed = max(0, aggregate_bytes - last_download_bytes) / elapsed
                        last_download_bytes = aggregate_bytes
                        last_download_time = now
                        if active_total > 0:
                            total_bytes = downloaded_bytes + active_total
                            percent = min(100, aggregate_bytes * 100 // total_bytes) if total_bytes else 0
                            current_name = next((value[4] for value in matched_active if value[4]), "当前媒体")
                            lines = [f"📥 下载相册 · {min(len(candidates) + 1, grouped_count)}/{grouped_count} 个媒体 · {human_bytes(int(speed))}/s"]
                            for row in candidates:
                                lines.append(f"✅ {display_name(_text_field(row, 'name', 'fileName', 'file_name'))} · 已完成")
                            for value in matched_active:
                                active_name = display_name(value[4] or "当前媒体")
                                active_received = value[1] or 0
                                active_size = value[2] or 0
                                active_percent = min(100, active_received * 100 // active_size) if active_size else 0
                                lines.append(f"⬇️ {active_name} · {active_percent}% · {human_bytes(active_received)}/{human_bytes(active_size)}")
                            remaining = max(0, grouped_count - len(candidates) - len(matched_active))
                            for index in range(remaining):
                                lines.append(f"⏳ 媒体 {len(candidates) + len(matched_active) + index + 1} · 等待下载")
                            lines.append(f"总进度 {human_bytes(aggregate_bytes)}/{human_bytes(total_bytes)}（{percent}%）")
                            self._report(
                                progress,
                                "\n".join(lines),
                            )
                            self._emit(
                                "download", "progress", album_id=album_id,
                                filename=current_name, bytes_current=aggregate_bytes,
                                bytes_total=total_bytes, bytes_per_sec=speed,
                                done_count=len(candidates), total_count=grouped_count,
                            )
                except LinkBotError:
                    pass
            # A retry can point at a group that was downloaded successfully by
            # an earlier run but never uploaded. Reuse those exact records
            # instead of waiting forever for new rows after botnick dedupes the
            # URL request.
            if grouped_message_ids and len(existing_group) >= grouped_count:
                existing_group.sort(key=lambda item: _int_field(item, "messageId", "message_id") or 0)
                complete = existing_group[:grouped_count]
                if all(
                    not _text_field(row, "status")
                    or _text_field(row, "status").lower() in {"completed", "complete", "downloaded", "success"}
                    for row in complete
                ):
                    return complete
            if len(candidates) != last_count:
                last_count = len(candidates)
                self._report(progress, f"📥 下载相册 · {min(last_count, grouped_count)}/{grouped_count} 个媒体。")
            linked_present = any(
                (_int_field(row, "messageId", "message_id") or 0) == link.message_id
                for row in candidates
            )
            if grouped_count <= 1:
                if linked_present:
                    return candidates[:1]
            else:
                # A grouped URL may point at a text or service entry without
                # media. In that case the linked message has no downloads row,
                # while its media siblings do. Group candidates by source chat
                # so the group can be accepted without requiring the entry row.
                by_group: dict[str, list[dict[str, Any]]] = {}
                for row in candidates:
                    group_id = _text_field(row, "groupId", "group_id")
                    if group_id:
                        by_group.setdefault(group_id, []).append(row)
                qualifying = [
                    sorted(group_rows, key=lambda item: _int_field(item, "messageId", "message_id") or 0)
                    for group_rows in by_group.values()
                    if len(group_rows) >= grouped_count and all(
                        not _text_field(row, "status")
                        or _text_field(row, "status").lower() in {"completed", "complete", "downloaded", "success"}
                        for row in group_rows
                    )
                ]
                if len(qualifying) == 1:
                    return qualifying[0][:grouped_count]
            if time.monotonic() - last_progress >= DOWNLOAD_INACTIVITY_TIMEOUT:
                return []
            time.sleep(self.config.poll_seconds)

    def _wait_forward(self, link: MessageLink, message_ids: list[int], started: float, progress: Callable[[str], None] | None = None) -> str:
        wanted = set(message_ids)
        settled: dict[int, str] = {}
        last_progress = time.monotonic()
        last_settled_count = 0
        while True:
            queue = self.tgdl.forward_queue()
            items = list(queue.get("items") or []) + list(queue.get("recent") or [])
            active_count = 0
            for item in items:
                message_id = int(item.get("messageId") or 0)
                if message_id not in wanted:
                    continue
                item_status = str(item.get("status") or "").lower()
                if item_status in {"pending", "processing"} and message_id not in settled:
                    active_count += 1
                destination_states = item.get("destinationStates") or []
                for state in destination_states:
                    settings = state.get("settings") or {}
                    destination = str(settings.get("destinationGroupId") or settings.get("destination") or "")
                    if destination.lstrip("+") != self.config.target_id.lstrip("+"):
                        continue
                    status = state.get("status") or item.get("status")
                    if status == "forwarded":
                        settled[message_id] = "sent"
                    elif status in {"failed", "uncertain"}:
                        reason = state.get("reason") or item.get("reason") or "未知原因"
                        settled[message_id] = f"failed:{reason}"
            if len(settled) == len(wanted):
                self._completed_count = len(settled)
                self._emit("upload", "progress", album_id=None, done_count=len(settled), total_count=len(wanted))
                failures = [value for value in settled.values() if value.startswith("failed:")]
                if failures:
                    raise LinkBotError(f"整组转存部分失败：{len(failures)}/{len(wanted)}。{failures[0][8:]}")
                return f"转存成功，共 {len(wanted)} 个媒体。"
            if len(settled) > last_settled_count:
                last_settled_count = len(settled)
                last_progress = time.monotonic()
            if active_count:
                last_progress = time.monotonic()
                self._report(progress, f"正在转存 {len(settled)}/{len(wanted)} 个媒体，后台仍在上传。")
            else:
                self._report(progress, f"正在转存 {len(settled)}/{len(wanted)} 个媒体。")
            self._completed_count = len(settled)
            self._emit("upload", "progress", album_id=None, done_count=len(settled), total_count=len(wanted))
            if time.monotonic() - last_progress >= UPLOAD_INACTIVITY_TIMEOUT:
                raise LinkBotError(f"转存连续 2 分钟没有进展，已确认 {len(settled)}/{len(wanted)} 个媒体。")
            time.sleep(self.config.poll_seconds)


HELP_TEXT = """可用命令：
/start  开始使用
/help   查看帮助
/status 查看下载与转存状态
/ping   检查 Bot 是否在线
/cancel 取消当前任务
/settings 查看目标频道与管理入口
/manage  打开管理入口
/clear   删除媒体、缩略图和下载记录

发送 t.me 或 telegram.me 的消息链接即可开始转存。多条链接会按顺序排队，Bot 只接受本人的私聊。"""


def _command_name(text: str) -> str:
    """Normalize a Telegram command, including an optional @bot suffix."""
    return text.strip().split(maxsplit=1)[0].split("@", 1)[0].lower()


def handle_command(command: str, config: Config, tgdl: TgdlApi, busy: bool, queued: int = 0) -> str | None:
    """Return a user-facing response for a supported command."""
    name = _command_name(command)
    if name == "/start":
        return "欢迎使用私聊转存 Bot。发送 Telegram 消息链接即可下载并转存到目标频道。\n\n" + HELP_TEXT
    if name == "/help":
        return HELP_TEXT
    if name == "/ping":
        return "在线，已确认本人私聊。"
    if name == "/cancel":
        if busy:
            return "当前有任务正在处理。请等待本条任务结束后再发送新的链接。"
        return "当前没有正在处理的任务。"
    if name == "/clear":
        if busy:
            return "当前有下载或转存任务正在处理，为避免破坏任务，暂不能清理。"
        try:
            count = tgdl.clear_downloads()
            return f"已提交安全清理：{count} 条下载记录对应的媒体文件、缩略图和记录将被删除。配置与 Telegram 登录会话已保留。"
        except LinkBotError as exc:
            return f"清理未完成，未改动配置或登录会话：{exc}"
    if name in {"/settings", "/manage"}:
        return (
            "当前设置\n"
            f"目标频道：{config.target_id}\n"
            "访问范围：仅限 OWNER_ID 的私聊\n"
            "管理入口：修改 tools/.linkbot.env 后重启 Bot。"
        )
    if name == "/status":
        if busy:
            prefix = "当前有任务正在处理。"
        else:
            prefix = "当前空闲。"
        try:
            downloads = len(tgdl.downloads())
            queue = tgdl.queue_snapshot()
            active = len(queue.get("active") or [])
            pending = len(queue.get("pending") or queue.get("queued") or [])
            return f"{prefix}\nBot 待处理：{queued} 条\n下载记录：{downloads} 条\n下载中：{active} 条\n后台队列等待：{pending} 条"
        except LinkBotError as exc:
            return f"{prefix}\n暂时无法读取 botnick 状态：{exc}"
    return None


REPLACEABLE_EDIT_ERRORS = (
    "message to edit not found",  # Telegram confirms the old message is gone.
    "message can't be edited",  # Telegram confirms this message is immutable.
    "message_id_invalid",  # Telegram confirms the referenced id is invalid.
)


PROGRESS_UPDATE_MIN_INTERVAL = 2.0
PROGRESS_NETWORK_RETRY_BASE = 1.0
PROGRESS_NETWORK_RETRY_MAX = 30.0


class ProgressReporter:
    """Own the progress message lifecycle and avoid retries with unknown delivery.

    A transport failure while editing an existing message leaves the message
    id valid, so it is retried with bounded exponential backoff instead of
    permanently locking the reporter. We never send a replacement message for
    an unknown edit outcome because that could duplicate the progress entry.
    Only an unknown replacement/fallback send (where no message id is known)
    is terminal.
    """

    def __init__(self, bot: TelegramBotApi, chat_id: int):
        self.bot = bot
        self.chat_id = chat_id
        self.progress_id: int | None = None
        self.last_progress = 0.0
        self.last_progress_text: str | None = None
        self.initial_delivery_unknown = False
        self.fallback_attempted = False
        self.replacement_used = False
        self.locked = False
        self.network_failures = 0
        self.network_retry_at = 0.0
        # Serialize send/edit/replacement decisions: concurrent callers must not
        # race into duplicate sends or overlapping edits of the same message.
        self._lock = threading.RLock()

    def _reset_network_retry(self) -> None:
        self.network_failures = 0
        self.network_retry_at = 0.0

    def _record_network_failure(self) -> None:
        self.network_failures += 1
        exponent = min(self.network_failures - 1, 6)
        delay = min(PROGRESS_NETWORK_RETRY_MAX, PROGRESS_NETWORK_RETRY_BASE * (2 ** exponent))
        self.network_retry_at = time.monotonic() + delay

    def start(self, text: str) -> bool:
        with self._lock:
            try:
                message_id = self.bot.send(self.chat_id, text)
            except NetworkError as exc:
                # A timeout can mean Telegram received the message. Never retry
                # it automatically because that can create a duplicate entry.
                self.initial_delivery_unknown = True
                log_event("initial progress send outcome unknown " + str(exc))
                return False
            except LinkBotError as exc:
                log_event("initial progress send failed " + str(exc))
                return False
            self.progress_id = message_id
            self.last_progress_text = text
            self._reset_network_retry()
            return message_id is not None

    def fail(self, status: str) -> bool:
        """Send the single allowed fallback, with a terminal attempt marker."""
        with self._lock:
            if self.fallback_attempted or self.initial_delivery_unknown or self.locked:
                return False
            return self.update(status, force=True)

    def update(self, status: str, force: bool = False) -> bool:
        with self._lock:
            if force:
                log_event("final " + status)
            if self.locked:
                return False
            if self.progress_id is None:
                if force and not self.initial_delivery_unknown and not self.fallback_attempted:
                    self.fallback_attempted = True
                    try:
                        replacement = self.bot.send(self.chat_id, status)
                    except LinkBotError as exc:
                        self.locked = True
                        log_event("progress send failed " + str(exc))
                        return False
                    if replacement is None:
                        self.locked = True
                        return False
                    self.progress_id = replacement
                    self.last_progress = time.monotonic()
                    self.last_progress_text = status
                    self._reset_network_retry()
                    return True
                return False
            now = time.monotonic()
            if not force:
                if self.network_failures and now < self.network_retry_at:
                    return False
                if now - self.last_progress < PROGRESS_UPDATE_MIN_INTERVAL:
                    return True
            if status == self.last_progress_text and not self.network_failures:
                self.last_progress = now
                return True
            try:
                self.bot.edit(self.chat_id, self.progress_id, status)
            except TelegramApiError as exc:
                if "message is not modified" in str(exc).lower():
                    self.last_progress = now
                    self.last_progress_text = status
                    self._reset_network_retry()
                    return True
                if self.replacement_used or not any(item in str(exc).lower() for item in REPLACEABLE_EDIT_ERRORS):
                    log_event("edit not replaceable " + str(exc))
                    return False
                self.replacement_used = True
                self.fallback_attempted = True
                # This whitelist proves that the old message cannot be edited.
                try:
                    replacement = self.bot.send(self.chat_id, status)
                except LinkBotError as send_exc:
                    self.locked = True
                    log_event("progress replacement failed " + str(send_exc))
                    return False
                if replacement is not None:
                    self.progress_id = replacement
                    self.last_progress = now
                    self.last_progress_text = status
                    self._reset_network_retry()
                    log_event("progress replacement sent")
                else:
                    self.locked = True
                return False
            except NetworkError as exc:
                # Edit delivery is unknown after a transport failure, but the
                # message id is still valid. Retry editing the same message
                # after a bounded backoff; never send a replacement here.
                self._record_network_failure()
                log_event("edit outcome unknown; will retry " + str(exc))
                return False
            self.last_progress = now
            self.last_progress_text = status
            self._reset_network_retry()
            return True


def run() -> None:
    config = Config.from_env()
    bot = TelegramBotApi(config.bot_token)
    tgdl = TgdlApi(config.dashboard_url, config.dashboard_password)
    transfer = LinkTransfer(config, tgdl, BusinessJsonlLogger())
    offset = 0
    pending: queue.Queue[tuple[str, str]] = queue.Queue()
    state_lock = threading.Lock()
    active = False
    inflight_links: set[str] = set()
    completed_links = load_completed_links()
    def safe_send(text: str) -> int | None:
        try:
            message_id = bot.send(config.owner_id, text)
            log_event("send ok")
            return message_id
        except LinkBotError as exc:
            # Telegram API 网络抖动 must not stop the long-polling process.
            log_event("send failed " + str(exc))
            return None

    try:
        bot.set_commands(config.owner_id)
        log_event("command menu registered")
    except LinkBotError as exc:
        # Menu registration is helpful but must not prevent local transfers.
        log_event("command menu registration failed " + str(exc))
    safe_send("转存 Bot 已启动，只接受本人的私聊链接。多条链接会按顺序排队，发送 /help 查看命令。")

    def process_one(text: str, link_key: str) -> None:
        nonlocal active
        with state_lock:
            active = True
        reporter = ProgressReporter(bot, config.owner_id)
        try:
            reporter.start("已开始处理队列任务，正在下载并转存。")

            def update_progress(status: str, force: bool = False) -> bool:
                return reporter.update(status, force=force)

            result = transfer.process(text, update_progress)
            if link_key:
                with state_lock:
                    completed_links.add(link_key)
                    inflight_links.discard(link_key)
                    save_completed_links(completed_links)
            update_progress(result, force=True)
        except (LinkBotError, ValueError) as exc:
            log_event("transfer error " + str(exc))
            with state_lock:
                inflight_links.discard(link_key)
            reporter.fail(f"转存失败：{exc}")
        finally:
            with state_lock:
                active = False
            pending.task_done()

    def worker() -> None:
        while True:
            text, link_key = pending.get()
            process_one(text, link_key)

    threading.Thread(target=worker, name="link-transfer-worker", daemon=True).start()
    while True:
        try:
            updates = bot.call("getUpdates", {"offset": offset, "timeout": 25, "allowed_updates": ["message"]}, timeout=35)
        except LinkBotError as exc:
            log_event("poll error " + str(exc))
            time.sleep(min(30.0, max(2.0, config.poll_seconds * 2)))
            continue
        for update in updates or []:
            offset = max(offset, int(update.get("update_id", 0)) + 1)
            message = update.get("message") or {}
            chat = message.get("chat") or {}
            if chat.get("type") != "private" or int(chat.get("id", 0)) != config.owner_id:
                continue
            text = str(message.get("text", "")).strip()
            log_event("received update=" + str(update.get("update_id", "?")) + " kind=" + ("command" if text.startswith("/") else "link" if text else "other"))
            if text.startswith("/"):
                with state_lock:
                    busy = bool(inflight_links)
                response = handle_command(text, config, tgdl, busy, pending.qsize())
                if response is not None:
                    safe_send(response)
                else:
                    safe_send("未识别的命令。发送 /help 查看可用命令。")
                continue
            if not text:
                continue
            try:
                parsed_link = parse_message_link(text)
                link_key = f"{parsed_link.chat_ref}:{parsed_link.message_id}:{config.target_id}"
            except LinkBotError:
                link_key = ""
            with state_lock:
                already_completed = bool(link_key and link_key in completed_links)
            if already_completed:
                safe_send("这条链接已完成转存，已跳过重复请求。")
                log_event("duplicate skipped")
                continue
            if not link_key:
                safe_send("请发送一条有效的 t.me 或 telegram.me 消息链接。")
                continue
            with state_lock:
                already_queued = link_key in inflight_links
                if not already_queued:
                    inflight_links.add(link_key)
                    position = len(inflight_links)
            if already_queued:
                safe_send("这条链接已经在队列中，已跳过重复请求。")
                continue
            pending.put((text, link_key))
            if position == 1:
                safe_send("已加入队列，马上开始处理。")
            else:
                safe_send(f"已加入队列，前面还有 {position - 1} 条任务。")


if __name__ == "__main__":
    run()
