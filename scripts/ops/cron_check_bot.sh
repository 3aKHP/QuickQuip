#!/bin/bash
# QuickQuip Bot health check for cron.
set -euo pipefail

REMOTE_DIR="${REMOTE_DIR:-/opt/QuickQuip}"

read_env_key() {
    local file="$1" key="$2"
    [ -f "$file" ] || return 0
    python3 - "$file" "$key" <<'PY'
import os, sys
path, wanted = sys.argv[1], sys.argv[2]
def parse(p, key):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(p, flags)
    with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as fh:
        value = ""
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].lstrip()
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() != key:
                continue
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                v = v[1:-1]
            elif " #" in v:
                v = v.split(" #", 1)[0].rstrip()
            value = v
        return value
try:
    print(parse(path, wanted), end="")
except OSError:
    pass
PY
}

SENDKEY="$(read_env_key "$REMOTE_DIR/prod/sendkey.env" SENDKEY)"
SERVER3_URL="$(read_env_key "$REMOTE_DIR/prod/sendkey.env" SERVER3_URL)"
if [ -z "${SENDKEY:-}" ] && [ -z "${SERVER3_URL:-}" ]; then
    echo "ERROR: neither SENDKEY nor SERVER3_URL set"
    exit 1
fi

_curl_post() {
    local target_url="$1" title="$2" desp="$3"
    python3 - "$target_url" "$title" "$desp" <<'PY' | curl --silent --show-error --fail --max-time 15 --config - -o /dev/null
import sys
def q(value):
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("\r", "").replace("\n", "\\n") + '"'
url, title, desp = sys.argv[1:4]
print(f"url = {q(url)}")
print('request = "POST"')
print(f"data-urlencode = {q('title=' + title)}")
print(f"data-urlencode = {q('desp=' + desp)}")
PY
}

_notify() {
    local title="$1" desp="$2"
    if [ -n "${SENDKEY:-}" ]; then
        _curl_post "https://sctapi.ftqq.com/${SENDKEY}.send" "$title" "$desp" || true
    fi
    if [ -n "${SERVER3_URL:-}" ]; then
        _curl_post "$SERVER3_URL" "$title" "$desp" || true
    fi
}

STATE_DIR="$REMOTE_DIR/.deploy"
if mkdir -p -m 700 "$STATE_DIR" 2>/dev/null && [ -w "$STATE_DIR" ] && [ ! -L "$STATE_DIR" ]; then
    FLAG_FILE="$STATE_DIR/bot-offline.flag"
    LOG_FILE="$STATE_DIR/bot-check.log"
else
    RUNTIME_FALLBACK="${XDG_RUNTIME_DIR:-$(mktemp -d)}"
    FLAG_FILE="$RUNTIME_FALLBACK/quickquip_bot_offline_flag"
    LOG_FILE="$RUNTIME_FALLBACK/quickquip_bot_check.log"
fi

log() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" >> "$LOG_FILE"
}

STATUS=$(REMOTE_DIR="$REMOTE_DIR" bash "$REMOTE_DIR/scripts/ops/check_bot.sh" status 2>/dev/null || echo UNKNOWN)
log "status=$STATUS"

case "$STATUS" in
    ONLINE)
        if [ -f "$FLAG_FILE" ]; then
            rm -f "$FLAG_FILE"
            log "Bot is back online"
        fi
        ;;
    OFFLINE)
        if [ ! -f "$FLAG_FILE" ]; then
            _notify "QuickQuip Bot offline" "The Bot container or its OneBot connection is offline. Check QuickQuip and the configured OneBot service. $(date '+%Y-%m-%d %H:%M:%S')"
            : > "$FLAG_FILE"
            chmod 600 "$FLAG_FILE" 2>/dev/null || true
            log "Bot offline, notification sent"
        fi
        ;;
    *)
        log "Status check inconclusive: $STATUS"
        ;;
esac
