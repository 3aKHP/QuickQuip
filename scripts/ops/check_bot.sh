#!/bin/bash
# Read the QuickQuip container and its configured forward OneBot connection.
# Never passes secrets into the bot container; API calls run strictly on the host.
set -o pipefail

if [ "${1:-status}" != status ] || [ "$#" -gt 1 ]; then
    echo "Usage: $0 [status]" >&2
    exit 2
fi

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

command -v python3 >/dev/null 2>&1 || { echo UNKNOWN; exit 0; }
ONEBOT_STATUS_API_URL="$(read_env_key "$REMOTE_DIR/prod/sendkey.env" ONEBOT_STATUS_API_URL)"
if [ -z "${ONEBOT_STATUS_API_URL:-}" ]; then
    echo UNCONFIGURED
    exit 0
fi

export QUICKQUIP_ROOT="$REMOTE_DIR"
export QUICKQUIP_ENV_FILE="$REMOTE_DIR/.env"
if [ -n "${QUICKQUIP_OPS_RELEASE:-}" ]; then
    export QUICKQUIP_RELEASE="$QUICKQUIP_OPS_RELEASE"
    compose_file="$REMOTE_DIR/releases/$QUICKQUIP_RELEASE/prod/docker-compose.yml"
elif [ -L "$REMOTE_DIR/current" ]; then
    QUICKQUIP_RELEASE="$(basename "$(readlink "$REMOTE_DIR/current")")"
    export QUICKQUIP_RELEASE
    compose_file="$REMOTE_DIR/current/prod/docker-compose.yml"
else
    compose_file="$REMOTE_DIR/prod/docker-compose.yml"
fi

container=$(docker compose --env-file "$QUICKQUIP_ENV_FILE" -f "$compose_file" ps --all -q quickquip 2>/dev/null) ||
    { echo UNKNOWN; exit 0; }
if [ -z "$container" ]; then
    echo OFFLINE
    exit 0
fi
running=$(docker inspect --format '{{.State.Running}}' "$container" 2>/dev/null) ||
    { echo UNKNOWN; exit 0; }
if [ "$running" != true ]; then
    echo OFFLINE
    exit 0
fi

# Phase 1: zero-token socket check inside the container.
ws_probe=$(cat <<'PY'
import ipaddress
import json
import os
from pathlib import Path
import socket
import sys
from urllib.parse import urlsplit


def address(value):
    ip = ipaddress.ip_address(value)
    return getattr(ip, "ipv4_mapped", None) or ip


def established_peers():
    peers = set()
    for table in (Path("/proc/net/tcp"), Path("/proc/net/tcp6")):
        if not table.exists():
            continue
        for line in table.read_text().splitlines()[1:]:
            _, _, remote, state, *_ = line.split()
            if state == "01":  # Established
                raw_ip, port = remote.split(":")
                packed = b"".join(bytes.fromhex(raw_ip[i:i + 8])[::-1] for i in range(0, len(raw_ip), 8))
                peers.add((address(packed), int(port, 16)))
    return peers


def check(base):
    api = urlsplit(base)
    configured = os.getenv("ONEBOT_V11_WS_URLS") or os.getenv("ONEBOT_WS_URLS") or "[]"
    targets = [urlsplit(url) for url in json.loads(configured)]
    ports = {target.port or (443 if target.scheme == "wss" else 80)
             for target in targets if target.hostname == api.hostname}
    if not ports:
        return "UNKNOWN"
    peers = established_peers()
    ips = {address(info[4][0]) for info in socket.getaddrinfo(api.hostname, None, type=socket.SOCK_STREAM)}
    return "CONNECTED" if any((ip, port) in peers for ip in ips for port in ports) else "OFFLINE"


try:
    print(check(sys.argv[1]))
except (OSError, ValueError, KeyError, TypeError):
    print("UNKNOWN")
PY
)

ws_state=$(docker exec "$container" python -c "$ws_probe" "$ONEBOT_STATUS_API_URL" 2>/dev/null || echo UNKNOWN)
if [ "$ws_state" != CONNECTED ]; then
    case "$ws_state" in
        OFFLINE|UNKNOWN) echo "$ws_state" ;;
        *) echo UNKNOWN ;;
    esac
    exit 0
fi

# Phase 2: authenticated OneBot HTTP API check strictly on the host.
python3 - "$REMOTE_DIR/prod/sendkey.env" "$REMOTE_DIR/.env" <<'PY'
import json
import os
import re
import socket
import subprocess
import sys
from urllib.parse import urlsplit, urlunsplit
from urllib.request import ProxyHandler, Request, build_opener


def parse_env(path):
    values = {}
    if not os.path.isfile(path):
        return values
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return values
    with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].lstrip()
            if "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
                continue
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            elif " #" in val:
                val = val.split(" #", 1)[0].rstrip()
            values[key] = val
    return values


def resolve_host_url(base):
    parsed = urlsplit(base)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Unsupported OneBot status API URL")
    host = parsed.hostname
    try:
        socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
        return base, None
    except socket.gaierror:
        pass
    ip = ""
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", host):
        try:
            proc = subprocess.run(
                [
                    "docker", "inspect",
                    "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{\"\\n\"}}{{end}}",
                    host,
                ],
                capture_output=True,
                text=True,
                timeout=4,
            )
            if proc.returncode == 0:
                for line in proc.stdout.splitlines():
                    candidate = line.strip()
                    if candidate:
                        ip = candidate
                        break
        except (OSError, subprocess.SubprocessError):
            pass
    target_host = ip or "127.0.0.1"
    if ":" in target_host and not target_host.startswith("["):
        target_host = f"[{target_host}]"
    netloc = f"{target_host}:{parsed.port}" if parsed.port else target_host
    rewritten = urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))
    host_header = f"{host}:{parsed.port}" if parsed.port else host
    return rewritten, host_header


try:
    sendkey_env = parse_env(sys.argv[1])
    root_env = parse_env(sys.argv[2])
    base = sendkey_env.get("ONEBOT_STATUS_API_URL", "")
    token = (
        sendkey_env.get("ONEBOT_STATUS_API_TOKEN")
        or root_env.get("ONEBOT_V11_ACCESS_TOKEN")
        or root_env.get("ONEBOT_ACCESS_TOKEN")
        or ""
    )
    qq_account = root_env.get("QQ_ACCOUNT", "")
    target_url, host_header = resolve_host_url(base)
    opener = build_opener(ProxyHandler({}))

    def call(action):
        headers = {"Content-Type": "application/json"}
        if host_header:
            headers["Host"] = host_header
        if token:
            headers["Authorization"] = "Bearer " + token
        req = Request(target_url.rstrip("/") + "/" + action, data=b"{}", headers=headers)
        with opener.open(req, timeout=4) as response:
            result = json.load(response)
        if result.get("status") != "ok":
            raise ValueError("OneBot action failed")
        return result["data"]

    state = call("get_status")
    if state.get("online") is not True or state.get("good") is False:
        print("OFFLINE")
    else:
        expected_accounts = {
            item for item in re.split(r"[,\s]+", qq_account) if item.isdigit()
        }
        account = str(call("get_login_info").get("user_id", ""))
        print(
            "ONLINE"
            if account.isdigit() and (not expected_accounts or account in expected_accounts)
            else "OFFLINE"
        )
except (OSError, ValueError, KeyError, TypeError):
    print("UNKNOWN")
PY
