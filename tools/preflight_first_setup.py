#!/usr/bin/env python3
"""Credential-free preflight for first-time Telegram Media Downloader setup.

This script never opens tools/.linkbot.env, session files, database files,
password files, or QR/login data. It checks only executables, file metadata,
port availability, process names, and the static setup safety check. It does
not start tgdl-server, link_bot.py, or botnickctl.py and sends no Telegram or
network requests beyond local port bind checks.

The WebP encoder check reports ffmpeg libwebp / standalone cwebp availability
as PASS or a non-blocking WARN. Missing encoders never add a failure: the
server keeps its JPEG fallback for thumbnails and seekbar sprites.
"""
from __future__ import annotations

import os
import shutil
import socket
import stat
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = Path.home() / "Library" / "Application Support" / "BotnickTGDL"
BIN = ROOT / "core-service" / "tgdl-server"
SETUP = ROOT / "tools" / "SetupLinkBot.command"
START = ROOT / "tools" / "StartLinkBot.command"
STATIC_CHECK = ROOT / "tools" / "check_setup_static.py"
TEMPLATES = [
    ROOT / "tools" / "linkbot.env.example",
    ROOT / "tools" / "first-setup.env.example",
]
SECRET_PATHS = [
    ROOT / "tools" / ".linkbot.env",
    ROOT / "tools" / "linkbot-state.json",
    ROOT / "tools" / "linkbot.log",
]
PORTS = [37591, 3000]
BIN_DIRS = ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin")
WEBP_INSTALL_HINT = (
    "optional install: brew install webp (macOS) or "
    "sudo apt-get install webp (Debian/Ubuntu)"
)

failures: list[str] = []
warnings: list[str] = []


def ok(label: str, detail: str) -> None:
    print(f"PASS  {label}: {detail}")


def warn(label: str, detail: str) -> None:
    warnings.append(f"{label}: {detail}")
    print(f"WARN  {label}: {detail}")


def fail(label: str, detail: str) -> None:
    failures.append(f"{label}: {detail}")
    print(f"FAIL  {label}: {detail}")


def info(label: str, detail: str) -> None:
    print(f"INFO  {label}: {detail}")


def check_binary() -> None:
    if not BIN.is_file():
        fail("binary", f"missing {BIN}")
        return
    mode = stat.S_IMODE(BIN.stat().st_mode)
    if not os.access(BIN, os.X_OK):
        fail("binary", f"not executable: {BIN}")
        return
    try:
        result = subprocess.run(
            [str(BIN), "version"],
            check=True,
            capture_output=True,
            text=True,
            timeout=15,
        )
    except Exception as exc:  # pragma: no cover - diagnostic path
        fail("binary", f"version failed: {exc}")
        return
    ok("binary", f"{BIN} mode={oct(mode)} version={result.stdout.strip()}")


def check_tools() -> None:
    for name in ("ffmpeg", "ffprobe"):
        path = shutil.which(name)
        if not path:
            fail(name, "not found on PATH")
            continue
        try:
            result = subprocess.run(
                [path, "-version"], check=True, capture_output=True, text=True, timeout=15
            )
            first = result.stdout.splitlines()[0] if result.stdout else "version unknown"
            ok(name, f"{path} ({first})")
        except Exception as exc:  # pragma: no cover - diagnostic path
            fail(name, f"version failed: {exc}")


def _is_executable(path: str) -> bool:
    if not path:
        return False
    candidate = Path(path)
    return candidate.is_file() and os.access(candidate, os.X_OK)


def _resolve_binary(name: str, env_var: str) -> str:
    """Resolve a helper the way the server does, without printing env values."""
    configured = os.environ.get(env_var, "").strip()
    if configured:
        if _is_executable(configured):
            return configured
        if env_var == "CWEBP_PATH":
            # An explicit cwebp override must be usable; the server does not
            # silently fall back to another cwebp when CWEBP_PATH is invalid.
            return ""
    found = shutil.which(name)
    if found:
        return found
    for directory in BIN_DIRS:
        candidate = os.path.join(directory, name)
        if _is_executable(candidate):
            return candidate
    return ""


def _ffmpeg_has_libwebp(ffmpeg: str) -> tuple[bool, str]:
    try:
        result = subprocess.run(
            [ffmpeg, "-hide_banner", "-encoders"],
            check=True,
            capture_output=True,
            text=True,
            timeout=15,
        )
    except Exception as exc:  # pragma: no cover - diagnostic path
        return False, f"could not probe ffmpeg encoders: {exc}"
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[1] == "libwebp":
            return True, ""
    return False, ""


def check_webp_encoder() -> None:
    """Report whether thumbnails/seekbar sprites can encode WebP; JPEG is safe fallback."""
    ffmpeg = _resolve_binary("ffmpeg", "FFMPEG_PATH")
    cwebp = _resolve_binary("cwebp", "CWEBP_PATH")
    libwebp = False
    probe_error = ""
    if ffmpeg:
        libwebp, probe_error = _ffmpeg_has_libwebp(ffmpeg)

    if ffmpeg and libwebp:
        if cwebp:
            ok("webp encoder", f"ffmpeg includes libwebp ({ffmpeg}); cwebp also available at {cwebp}")
        else:
            ok("webp encoder", f"ffmpeg includes libwebp ({ffmpeg})")
        return
    if ffmpeg and cwebp:
        ok("webp encoder", f"cwebp available at {cwebp}; ffmpeg lacks libwebp")
        return

    if not ffmpeg:
        detail = "ffmpeg not found; video thumbnails and seekbar sprites will fall back to JPEG"
        if cwebp:
            detail += f" (cwebp found at {cwebp}, but ffmpeg is required to decode frames)"
    elif probe_error:
        detail = f"{probe_error} and cwebp is not installed; video thumbnails and seekbar sprites will fall back to JPEG"
    else:
        detail = "ffmpeg lacks libwebp and cwebp is not installed; video thumbnails and seekbar sprites will fall back to JPEG"
    warn("webp encoder", f"{detail} ({WEBP_INSTALL_HINT})")


def check_permissions_and_templates() -> None:
    for path in (SETUP, START):
        if not path.is_file():
            fail(path.name, "missing")
            continue
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode != 0o700:
            fail(path.name, f"mode is {oct(mode)}, expected 0o700")
        else:
            ok(path.name, f"mode={oct(mode)}")
    for path in TEMPLATES:
        if not path.is_file():
            fail(path.name, "template missing")
        else:
            ok(path.name, "secret-free template present")


def check_static() -> None:
    if not STATIC_CHECK.is_file():
        fail("static check", f"missing {STATIC_CHECK}")
        return
    try:
        result = subprocess.run(
            [sys.executable, str(STATIC_CHECK)],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except Exception as exc:
        fail("static check", str(exc))
        return
    ok("static check", result.stdout.strip() or "passed")


def check_local_state() -> None:
    if RUNTIME.exists():
        warn("runtime root", f"already exists: {RUNTIME} (preflight expected absent before first setup)")
    else:
        info("runtime root", f"missing as expected: {RUNTIME}")
    for path in SECRET_PATHS:
        if path.exists():
            mode = stat.S_IMODE(path.stat().st_mode)
            warn("local secret/config path", f"present: {path} mode={oct(mode)} (contents not read)")
        else:
            info("local secret/config path", f"absent: {path}")
    try:
        result = subprocess.run(
            ["pgrep", "-fl", "tgdl-server|link_bot.py|botnickctl.py"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        lines = [line for line in result.stdout.splitlines() if line.strip()]
        if lines:
            warn("processes", "found possible bot processes:\n  " + "\n  ".join(lines))
        else:
            ok("processes", "no tgdl-server/link_bot.py/botnickctl.py processes")
    except Exception as exc:  # pragma: no cover - diagnostic path
        warn("processes", f"could not run pgrep: {exc}")


def check_ports() -> None:
    for port in PORTS:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", port))
            ok(f"port {port}", "free on 127.0.0.1")
        except OSError as exc:
            fail(f"port {port}", f"in use or unavailable on 127.0.0.1: {exc}")
        finally:
            sock.close()


def main() -> int:
    print("Credential-free first-setup preflight (no secrets read; no bot started)")
    check_binary()
    check_tools()
    check_webp_encoder()
    check_permissions_and_templates()
    check_static()
    check_local_state()
    check_ports()
    print()
    if failures:
        print(f"RESULT: FAILED ({len(failures)} required check(s) failed, {len(warnings)} warning(s))")
        return 1
    print(f"RESULT: PASSED ({len(warnings)} warning(s))")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
