#!/bin/bash
# QuickQuip Bot health check for cron.
set -euo pipefail

REMOTE_DIR="${REMOTE_DIR:-/opt/QuickQuip}"
SENDKEY_FILE="$REMOTE_DIR/prod/sendkey.env"

_has_notify_config() {
    [ -f "$SENDKEY_FILE" ] || return 1
    python3 - "$SENDKEY_FILE" <<'PY'
import os, sys
_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", "\\": "\\", '"': '"'}
def parse_value(raw_val, is_literal):
    v = raw_val.lstrip()
    if not v:
        return ""
    if v[0] == '"':
        out = []
        i = 1
        while i < len(v):
            ch = v[i]
            if ch == "\\" and i + 1 < len(v):
                nxt = v[i + 1]
                out.append(_ESCAPES.get(nxt, "\\" + nxt))
                i += 2
                continue
            if ch == '"':
                result = "".join(out)
                return result.replace("$$", "$") if is_literal else result
            out.append(ch)
            i += 1
        return v
    if v[0] == "'":
        end = v.find("'", 1)
        if end != -1:
            result = v[1:end]
            return result.replace("$$", "$") if is_literal else result
        return v
    if v.startswith("#"):
        return ""
    for i, ch in enumerate(v):
        if ch == "#" and i > 0 and v[i - 1].isspace():
            v = v[:i].rstrip()
            break
    else:
        v = v.rstrip()
    return v.replace("$$", "$") if is_literal else v
def parse_keys(path):
    values = {}
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return values
    with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            line = raw.rstrip("\r\n")
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if stripped.startswith("export "):
                stripped = stripped[7:].lstrip()
            if "=" not in stripped:
                continue
            k, v = stripped.split("=", 1)
            k = k.strip()
            if k in ("SENDKEY", "SERVER3_URL"):
                is_literal = "quickquip:literal" in v and "#" in v
                values[k] = parse_value(v, is_literal)
    return values
vals = parse_keys(sys.argv[1])
sys.exit(0 if vals.get("SENDKEY") or vals.get("SERVER3_URL") else 1)
PY
}

if ! _has_notify_config; then
    echo "ERROR: neither SENDKEY nor SERVER3_URL set"
    exit 1
fi

_send_target() {
    local target_kind="$1" title="$2" desp="$3"
    python3 - "$SENDKEY_FILE" "$target_kind" "$title" "$desp" <<'PY'
import json, os, subprocess, sys
_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", "\\": "\\", '"': '"'}
def parse_value(raw_val, is_literal):
    v = raw_val.lstrip()
    if not v:
        return ""
    if v[0] == '"':
        out = []
        i = 1
        while i < len(v):
            ch = v[i]
            if ch == "\\" and i + 1 < len(v):
                nxt = v[i + 1]
                out.append(_ESCAPES.get(nxt, "\\" + nxt))
                i += 2
                continue
            if ch == '"':
                result = "".join(out)
                return result.replace("$$", "$") if is_literal else result
            out.append(ch)
            i += 1
        return v
    if v[0] == "'":
        end = v.find("'", 1)
        if end != -1:
            result = v[1:end]
            return result.replace("$$", "$") if is_literal else result
        return v
    if v.startswith("#"):
        return ""
    for i, ch in enumerate(v):
        if ch == "#" and i > 0 and v[i - 1].isspace():
            v = v[:i].rstrip()
            break
    else:
        v = v.rstrip()
    return v.replace("$$", "$") if is_literal else v
def parse_keys(path):
    values = {}
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return values
    with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            line = raw.rstrip("\r\n")
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if stripped.startswith("export "):
                stripped = stripped[7:].lstrip()
            if "=" not in stripped:
                continue
            k, v = stripped.split("=", 1)
            k = k.strip()
            if k in ("SENDKEY", "SERVER3_URL"):
                is_literal = "quickquip:literal" in v and "#" in v
                values[k] = parse_value(v, is_literal)
    return values
def q(value):
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("\r", "").replace("\n", "\\n") + '"'
path, kind, title, desp = sys.argv[1:5]
vals = parse_keys(path)
if kind == "sendkey":
    key = vals.get("SENDKEY", "")
    url = f"https://sctapi.ftqq.com/{key}.send" if key else ""
elif kind == "server3":
    url = vals.get("SERVER3_URL", "")
else:
    url = ""
if url:
    cfg = "\n".join([
        f"url = {q(url)}",
        'request = "POST"',
        f"data-urlencode = {q('title=' + title)}",
        f"data-urlencode = {q('desp=' + desp)}",
    ]) + "\n"
    proc = subprocess.run(
        [
            "curl",
            "--silent",
            "--show-error",
            "--fail",
            "--max-time",
            "15",
            "--config",
            "-",
            "--write-out",
            "\n%{http_code}",
        ],
        input=cfg,
        text=True,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        if proc.stderr:
            sys.stderr.write(proc.stderr)
        sys.exit(1)
    body, _, code_str = proc.stdout.rpartition("\n")
    try:
        status_code = int(code_str.strip())
    except ValueError:
        sys.exit(1)
    if not (200 <= status_code < 300):
        sys.stderr.write(f"notify {kind} failed with HTTP {status_code}\n")
        sys.exit(1)
    stripped_body = body.strip()
    if stripped_body:
        try:
            payload = json.loads(stripped_body)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict):
            code = payload.get("code")
            if isinstance(code, int) and not isinstance(code, bool) and code != 0:
                sys.stderr.write(f"notify {kind} rejected by provider (code={code})\n")
                sys.exit(1)
            errno_val = payload.get("errno")
            if isinstance(errno_val, int) and not isinstance(errno_val, bool) and errno_val != 0:
                sys.stderr.write(f"notify {kind} rejected by provider (errno={errno_val})\n")
                sys.exit(1)
    sys.exit(0)
sys.exit(1)
PY
}

_notify() {
    local title="$1" desp="$2" sent=0
    if _send_target sendkey "$title" "$desp"; then sent=1; fi
    if _send_target server3 "$title" "$desp"; then sent=1; fi
    [ "$sent" = 1 ]
}

STATE_DIR="$REMOTE_DIR/.deploy"
if mkdir -p -m 700 "$STATE_DIR" 2>/dev/null && [ -w "$STATE_DIR" ] && [ ! -L "$STATE_DIR" ]; then
    FLAG_FILE="$STATE_DIR/bot-offline.flag"
    STORAGE_FLAG_FILE="$STATE_DIR/storage-degraded.flag"
    LOG_FILE="$STATE_DIR/bot-check.log"
else
    RUNTIME_FALLBACK="${XDG_RUNTIME_DIR:-${HOME:-/tmp}/.cache/quickquip-ops-$(id -u)}"
    mkdir -p -m 700 "$RUNTIME_FALLBACK"
    if [ -L "$RUNTIME_FALLBACK" ] || [ ! -O "$RUNTIME_FALLBACK" ]; then
        echo "ERROR: unsafe ops runtime state directory: $RUNTIME_FALLBACK" >&2
        exit 1
    fi
    FLAG_FILE="$RUNTIME_FALLBACK/quickquip_bot_offline_flag"
    STORAGE_FLAG_FILE="$RUNTIME_FALLBACK/quickquip_storage_degraded_flag"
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
            if _notify "QuickQuip Bot offline" "The Bot container or its OneBot connection is offline. Check QuickQuip and the configured OneBot service. $(date '+%Y-%m-%d %H:%M:%S')"; then
                : > "$FLAG_FILE"
                chmod 600 "$FLAG_FILE" 2>/dev/null || true
                log "Bot offline, notification sent"
            else
                log "Bot offline, notification delivery failed; will retry next run"
            fi
        fi
        ;;
    *)
        log "Status check inconclusive: $STATUS"
        ;;
esac

STORAGE_STATUS=$(REMOTE_DIR="$REMOTE_DIR" bash "$REMOTE_DIR/scripts/ops/check_bot.sh" storage 2>/dev/null || echo UNKNOWN)
log "storage=$STORAGE_STATUS"

case "$STORAGE_STATUS" in
    OK)
        if [ -f "$STORAGE_FLAG_FILE" ]; then
            rm -f "$STORAGE_FLAG_FILE"
            log "Storage health recovered"
        fi
        ;;
    DEGRADED*)
        if [ ! -f "$STORAGE_FLAG_FILE" ]; then
            if _notify "QuickQuip storage degraded" "$STORAGE_STATUS ($(date '+%Y-%m-%d %H:%M:%S'))"; then
                : > "$STORAGE_FLAG_FILE"
                chmod 600 "$STORAGE_FLAG_FILE" 2>/dev/null || true
                log "Storage degraded, notification sent"
            else
                log "Storage degraded, notification delivery failed; will retry next run"
            fi
        fi
        ;;
    *)
        log "Storage check inconclusive: $STORAGE_STATUS"
        ;;
esac
