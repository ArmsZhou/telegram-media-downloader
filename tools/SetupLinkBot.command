#!/bin/zsh
set -euo pipefail
cd "${0:A:h}/.."
umask 077
config="tools/.linkbot.env"
read -rs 'token?BotFather Token: '
read -r 'owner?Your numeric Telegram user ID: '
read -rs 'password?botnick dashboard password: '
printf '\n'
[[ "$owner" == <-> ]] || { print -u2 'Owner ID must be numeric'; exit 1; }
[[ -n "$token" && -n "$password" ]] || { print -u2 'Token and password are required'; exit 1; }
cat > "$config" <<EOF
export TGDL_BOT_TOKEN='${token//\047/\047\\\047\047}'
export TGDL_OWNER_ID='$owner'
export TGDL_DASHBOARD_PASSWORD='${password//\047/\047\\\047\047}'
export TGDL_TARGET_ID='-1002131289388'
export TGDL_DASHBOARD_URL='http://127.0.0.1:37591'
EOF
chmod 600 "$config"
print "Saved $config with owner-only permissions."
