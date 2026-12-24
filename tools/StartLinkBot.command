#!/bin/zsh
set -euo pipefail
cd "${0:A:h}/.."
config="tools/.linkbot.env"
[[ -r "$config" ]] || { print -u2 "Run tools/SetupLinkBot.command first."; exit 1; }
source "$config"
exec python3 tools/link_bot.py
