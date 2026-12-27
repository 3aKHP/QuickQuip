#!/bin/bash
# Read the QuickQuip container and its configured forward OneBot connection.
# Never passes secrets into the bot container; API calls run strictly on the host.
set -o pipefail

ACTION="${1:-status}"
if { [ "$ACTION" != status ] && [ "$ACTION" != storage ]; } || [ "$#" -gt 1 ]; then
    echo "Usage: $0 [status|storage]" >&2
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

if [ "$ACTION" = storage ]; then
    container_user=""
    container_started_at=""
    if command -v docker >/dev/null 2>&1 && [ -f "$compose_file" ]; then
        container=$(docker compose --env-file "$QUICKQUIP_ENV_FILE" -f "$compose_file" ps --all -q quickquip 2>/dev/null || true)
        if [ -n "$container" ]; then
            container_user=$(docker inspect --format '{{.Config.User}}' "$container" 2>/dev/null || true)
            container_started_at=$(docker inspect --format '{{.State.StartedAt}}' "$container" 2>/dev/null || true)
        fi
    fi
    app_uid="${QUICKQUIP_STORAGE_APP_UID:-}"
    app_gid="${QUICKQUIP_STORAGE_APP_GID:-}"
    if [ -z "$app_uid" ] && [[ "$container_user" =~ ^([0-9]+):([0-9]+)$ ]]; then
        app_uid="${BASH_REMATCH[1]}"
        app_gid="${BASH_REMATCH[2]}"
    elif [ -z "$app_uid" ] && [[ "$container_user" =~ ^([0-9]+)$ ]]; then
        app_uid="${BASH_REMATCH[1]}"
    fi
    if [ -z "$app_uid" ]; then
        app_uid="$(read_env_key "$REMOTE_DIR/.env" QUICKQUIP_APP_UID)"
    fi
    if [ -z "$app_gid" ]; then
        app_gid="$(read_env_key "$REMOTE_DIR/.env" QUICKQUIP_APP_GID)"
    fi
    app_uid="${app_uid:-10001}"
    app_gid="${app_gid:-$app_uid}"
    python3 - "$REMOTE_DIR" "$app_uid" "$app_gid" "$container_started_at" <<'PY'
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import stat
import sys
import time

root = Path(sys.argv[1])
try:
    app_uid = int(sys.argv[2])
    app_gid = int(sys.argv[3])
except ValueError:
    print("UNKNOWN")
    sys.exit(0)
started_at_raw = sys.argv[4].strip() if len(sys.argv) > 4 else ""
try:
    window_minutes = max(1, int(os.environ.get("QUICKQUIP_STORAGE_LOG_WINDOW_MINUTES", "15")))
except ValueError:
    window_minutes = 15

SQLITE_MAGIC = b"SQLite format 3\x00"
LOG_FILE_RE = re.compile(r"^quickquip_(\d{4})-(\d{2})-(\d{2})\.log$")
FULL_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})")
SHORT_TS_RE = re.compile(r"^(\d{2}-\d{2} \d{2}:\d{2}:\d{2})")
READONLY_MARKER = "attempt to write a readonly database"


def parse_iso_epoch(value: str) -> float | None:
    if not value:
        return None
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    # Truncate sub-microsecond Docker timestamps (nanoseconds) for Python 3.11+
    normalized = re.sub(r"(\.\d{6})\d+", r"\1", normalized)
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def can_access(st_obj, uid: int, gid: int, *, r: bool = False, w: bool = False, x: bool = False) -> bool:
    if uid == 0:
        return True
    mode = stat.S_IMODE(st_obj.st_mode)
    if st_obj.st_uid == uid:
        shift = 6
    elif st_obj.st_gid == gid:
        shift = 3
    else:
        shift = 0
    bits = (mode >> shift) & 0o7
    if r and not (bits & 0o4):
        return False
    if w and not (bits & 0o2):
        return False
    if x and not (bits & 0o1):
        return False
    return True


def read_header_nofollow(path: Path) -> bytes | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        return os.read(fd, 20)
    except OSError:
        return None
    finally:
        os.close(fd)


def read_tail_nofollow(path: Path, max_bytes: int = 262144) -> str | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        st_obj = os.fstat(fd)
        if not stat.S_ISREG(st_obj.st_mode):
            return None
        if st_obj.st_size > max_bytes:
            os.lseek(fd, st_obj.st_size - max_bytes, os.SEEK_SET)
        data = os.read(fd, max_bytes)
        return data.decode("utf-8", errors="replace")
    except OSError:
        return None
    finally:
        os.close(fd)


def rel(path: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return str(path)


issues: list[str] = []
checked_wal_dirs: set[Path] = set()
checked_unwritable_dirs: set[Path] = set()

for scan_dir in (root / "data", root / "data" / "tieba", root / "config" / "managed"):
    if not scan_dir.is_dir() or scan_dir.is_symlink():
        continue
    try:
        parent_st = scan_dir.lstat()
    except OSError:
        continue
    try:
        entries = sorted(scan_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        continue
    for entry in entries:
        if not entry.name.endswith(".db"):
            continue
        try:
            db_st = entry.lstat()
        except OSError:
            continue
        if stat.S_ISLNK(db_st.st_mode):
            issues.append(f"symlink db {rel(entry)}")
            continue
        if not stat.S_ISREG(db_st.st_mode):
            continue
        header = read_header_nofollow(entry)
        has_sidecars = any(
            Path(str(entry) + suffix).exists() or Path(str(entry) + suffix).is_symlink()
            for suffix in ("-wal", "-shm", "-journal")
        )
        if header is not None:
            if len(header) < 20 or header[:16] != SQLITE_MAGIC:
                continue
            is_wal = header[18:20] == b"\x02\x02"
        elif has_sidecars:
            is_wal = (
                Path(str(entry) + "-wal").exists()
                or Path(str(entry) + "-shm").exists()
            )
        else:
            is_wal = False
        if scan_dir not in checked_unwritable_dirs and not can_access(
            parent_st, app_uid, app_gid, w=True, x=True
        ):
            checked_unwritable_dirs.add(scan_dir)
            issues.append(
                f"dir {rel(scan_dir)} not writable by {app_uid}:{app_gid} "
                f"(owner {parent_st.st_uid}:{parent_st.st_gid} mode {stat.S_IMODE(parent_st.st_mode):04o})"
            )
        if not can_access(db_st, app_uid, app_gid, r=True, w=True):
            issues.append(
                f"{rel(entry)} not writable by {app_uid}:{app_gid} "
                f"(owner {db_st.st_uid}:{db_st.st_gid} mode {stat.S_IMODE(db_st.st_mode):04o})"
            )
        if is_wal and app_uid != 0 and scan_dir not in checked_wal_dirs:
            checked_wal_dirs.add(scan_dir)
            parent_mode = stat.S_IMODE(parent_st.st_mode)
            if parent_mode & 0o022:
                issues.append(
                    f"WAL parent dir {rel(scan_dir)} allows group/other write "
                    f"(mode {parent_mode:04o})"
                )
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(str(entry) + suffix)
            try:
                sc_st = sidecar.lstat()
            except FileNotFoundError:
                continue
            except OSError:
                continue
            if stat.S_ISLNK(sc_st.st_mode):
                issues.append(f"symlink sidecar {rel(sidecar)}")
                continue
            if not can_access(sc_st, app_uid, app_gid, r=True, w=True):
                issues.append(
                    f"sidecar {rel(sidecar)} not writable by {app_uid}:{app_gid} "
                    f"(owner {sc_st.st_uid}:{sc_st.st_gid} mode {stat.S_IMODE(sc_st.st_mode):04o})"
                )
            elif app_uid != 0 and sc_st.st_uid != app_uid:
                issues.append(
                    f"cross-UID sidecar {rel(sidecar)} "
                    f"(owner {sc_st.st_uid}:{sc_st.st_gid}, expected uid {app_uid})"
                )

started_epoch = parse_iso_epoch(started_at_raw)
status_file = root / "data" / "chat_archive_status.json"
if status_file.exists() and not status_file.is_symlink():
    raw_status = read_tail_nofollow(status_file, max_bytes=65536)
    if raw_status:
        try:
            archive_status = json.loads(raw_status)
        except json.JSONDecodeError:
            archive_status = None
        if isinstance(archive_status, dict) and archive_status.get("write_degraded") is True:
            updated_epoch = parse_iso_epoch(str(archive_status.get("updated_at") or ""))
            stale_before_restart = (
                started_epoch is not None
                and updated_epoch is not None
                and updated_epoch < started_epoch
            )
            if not stale_before_restart:
                consec = archive_status.get("consecutive_write_failures", 0)
                err = str(archive_status.get("last_write_error") or "unknown").replace("\n", " ")[:120]
                issues.append(
                    f"chat_archive write_degraded (consecutive={consec}, error={err})"
                )

logs_dir = root / "data" / "logs"
if logs_dir.is_dir() and not logs_dir.is_symlink():
    now_epoch = time.time()
    cutoff = now_epoch - window_minutes * 60
    log_files = []
    try:
        for child in logs_dir.iterdir():
            m = LOG_FILE_RE.match(child.name)
            if m and not child.is_symlink():
                log_files.append((child.name, int(m.group(1)), child))
    except OSError:
        log_files = []
    log_files.sort(key=lambda item: item[0], reverse=True)
    readonly_hits = 0
    for _, file_year, log_path in log_files[:2]:
        tail = read_tail_nofollow(log_path)
        if not tail:
            continue
        for line in tail.splitlines():
            if READONLY_MARKER not in line.lower():
                continue
            line_epoch = None
            m_full = FULL_TS_RE.match(line)
            if m_full:
                try:
                    dt = datetime.strptime(m_full.group(1).replace("T", " "), "%Y-%m-%d %H:%M:%S")
                    line_epoch = dt.timestamp()
                except ValueError:
                    line_epoch = None
            else:
                m_short = SHORT_TS_RE.match(line)
                if m_short:
                    try:
                        dt = datetime.strptime(f"{file_year}-{m_short.group(1)}", "%Y-%m-%d %H:%M:%S")
                        line_epoch = dt.timestamp()
                    except ValueError:
                        line_epoch = None
            if line_epoch is not None and line_epoch >= cutoff:
                readonly_hits += 1
    if readonly_hits > 0:
        issues.append(
            f"recent readonly SQLite errors in logs ({readonly_hits} hits in last {window_minutes}m)"
        )

if issues:
    print("DEGRADED: " + "; ".join(issues[:6]))
else:
    print("OK")
PY
    exit 0
fi

ONEBOT_STATUS_API_URL="$(read_env_key "$REMOTE_DIR/prod/sendkey.env" ONEBOT_STATUS_API_URL)"
if [ -z "${ONEBOT_STATUS_API_URL:-}" ]; then
    echo UNCONFIGURED
    exit 0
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
