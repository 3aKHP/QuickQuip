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
def parse(p, key):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(p, flags)
    with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as fh:
        value = ""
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
            if k.strip() != key:
                continue
            is_literal = "quickquip:literal" in v and "#" in v
            value = parse_value(v, is_literal)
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
python3 - "$REMOTE_DIR/prod/sendkey.env" "$REMOTE_DIR/.env" "$container" <<'PY'
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
from urllib.parse import urlsplit, urlunsplit
from urllib.request import ProxyHandler, Request, build_opener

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
            line = raw.rstrip("\r\n")
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if stripped.startswith("export "):
                stripped = stripped[7:].lstrip()
            if "=" not in stripped:
                continue
            key, val = stripped.split("=", 1)
            key = key.strip()
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
                continue
            is_literal = "quickquip:literal" in val and "#" in val
            values[key] = parse_value(val, is_literal)
    return values


def _is_ip_or_localhost(host):
    if host.lower() == "localhost":
        return True
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _docker_container_ip(host, bot_container):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", host):
        return ""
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
                    return candidate
    except (OSError, subprocess.SubprocessError):
        pass
    if not bot_container:
        return ""
    try:
        net_proc = subprocess.run(
            ["docker", "inspect", "-f", "{{json .NetworkSettings.Networks}}", bot_container],
            capture_output=True,
            text=True,
            timeout=4,
        )
        if net_proc.returncode != 0:
            return ""
        networks = json.loads(net_proc.stdout or "{}")
        if not isinstance(networks, dict):
            return ""
        for net_name in networks:
            ps_proc = subprocess.run(
                ["docker", "ps", "--filter", f"network={net_name}", "-q"],
                capture_output=True,
                text=True,
                timeout=4,
            )
            if ps_proc.returncode != 0:
                continue
            ids = [cid.strip() for cid in ps_proc.stdout.splitlines() if cid.strip()]
            if not ids:
                continue
            insp = subprocess.run(
                ["docker", "inspect", *ids],
                capture_output=True,
                text=True,
                timeout=4,
            )
            if insp.returncode != 0:
                continue
            for item in json.loads(insp.stdout or "[]"):
                net_info = (item.get("NetworkSettings", {}).get("Networks") or {}).get(net_name) or {}
                aliases = net_info.get("Aliases") or []
                labels = (item.get("Config") or {}).get("Labels") or {}
                service = labels.get("com.docker.compose.service", "")
                name = (item.get("Name") or "").lstrip("/")
                if host in aliases or host == service or host == name:
                    ip = (net_info.get("IPAddress") or "").strip()
                    if ip:
                        return ip
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        pass
    return ""


def resolve_host_url(base, bot_container=""):
    parsed = urlsplit(base)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Unsupported OneBot status API URL")
    host = parsed.hostname
    if _is_ip_or_localhost(host):
        return base, None
    ip = _docker_container_ip(host, bot_container)
    if not ip:
        try:
            socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
            return base, None
        except socket.gaierror:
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
    bot_container = sys.argv[3] if len(sys.argv) > 3 else ""
    base = sendkey_env.get("ONEBOT_STATUS_API_URL", "")
    token = (
        sendkey_env.get("ONEBOT_STATUS_API_TOKEN")
        or root_env.get("ONEBOT_V11_ACCESS_TOKEN")
        or root_env.get("ONEBOT_ACCESS_TOKEN")
        or ""
    )
    qq_account = root_env.get("QQ_ACCOUNT", "")
    target_url, host_header = resolve_host_url(base, bot_container)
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
