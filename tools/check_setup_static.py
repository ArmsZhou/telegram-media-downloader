#!/usr/bin/env python3
"""Static safety checks for the local setup entrypoint.

This script only reads source text and file metadata. It never opens the local
configuration file and never starts the bot.
"""
from pathlib import Path
import os
import stat

ROOT = Path(__file__).resolve().parents[1]
setup = ROOT / "tools" / "SetupLinkBot.command"
start = ROOT / "tools" / "StartLinkBot.command"
gitignore = ROOT / ".gitignore"

setup_text = setup.read_text(encoding="utf-8")
assert setup_text.startswith("#!/bin/zsh\n")
assert "read -rs 'token?BotFather Token: '" in setup_text
assert "read -rs 'password?botnick dashboard password: '" in setup_text
assert "tools/.linkbot.env" in gitignore.read_text(encoding="utf-8")
for path in (setup, start):
    mode = stat.S_IMODE(path.stat().st_mode)
    assert mode == 0o700, f"{path} mode is {oct(mode)}, expected 0700"
print("setup static checks passed without reading any secret configuration")
