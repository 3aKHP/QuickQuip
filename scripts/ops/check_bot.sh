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
    container_tz="${QUICKQUIP_STORAGE_LOG_TZ:-}"
    if command -v docker >/dev/null 2>&1 && [ -f "$compose_file" ]; then
        container=$(docker compose --env-file "$QUICKQUIP_ENV_FILE" -f "$compose_file" ps --all -q quickquip 2>/dev/null || true)
        if [ -n "$container" ]; then
            container_user=$(docker inspect --format '{{.Config.User}}' "$container" 2>/dev/null || true)
            container_started_at=$(docker inspect --format '{{.State.StartedAt}}' "$container" 2>/dev/null || true)
            if [ -z "$container_tz" ]; then
                container_tz=$(docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$container" 2>/dev/null | sed -n 's/^TZ=//p' | head -n 1 || true)
            fi
        fi
    fi
    if [ -z "$container_tz" ] && [ -f "$QUICKQUIP_ENV_FILE" ]; then
        container_tz="$(read_env_key "$QUICKQUIP_ENV_FILE" TZ)"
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
    python3 - "$REMOTE_DIR" "$app_uid" "$app_gid" "$container_started_at" "$container_tz" <<'PY' || echo "UNKNOWN: storage check failed"
from datetime import datetime, timezone
import errno
import json
import os
from pathlib import Path
import re
import stat
import sys
import time
try:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment]
    ZoneInfoNotFoundError = Exception  # type: ignore[assignment,misc]

root = Path(sys.argv[1])
try:
    app_uid = int(sys.argv[2])
    app_gid = int(sys.argv[3])
except ValueError:
    print("UNKNOWN")
    sys.exit(0)
started_at_raw = sys.argv[4].strip() if len(sys.argv) > 4 else ""
container_tz_name = sys.argv[5].strip() if len(sys.argv) > 5 else ""
try:
    window_minutes = max(1, int(os.environ.get("QUICKQUIP_STORAGE_LOG_WINDOW_MINUTES", "15")))
except ValueError:
    window_minutes = 15

SQLITE_MAGIC = b"SQLite format 3\x00"
KNOWN_BUSINESS_DBS = frozenset(
    {
        "data/audit.db",
        "data/chat_archive.db",
        "data/config_runtime.db",
        "data/daily_summaries.db",
        "data/game_economy.db",
        "data/llm.db",
        "data/llm_trace.db",
        "data/llm_usage.db",
        "data/member_profiles.db",
        "data/niuniu.db",
        "data/offline_messages.db",
        "data/period_reports.db",
        "data/quotes.db",
        "data/stickers.db",
        "data/tieba/pool.db",
        "data/web_admin_actions.db",
        "data/web_admin_sessions.db",
        "config/managed/config.db",
    }
)
LOG_FILE_RE = re.compile(r"^quickquip_(\d{4})-(\d{2})-(\d{2})\.log$")
FULL_TS_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)"
)
SHORT_TS_RE = re.compile(r"^(\d{2}-\d{2} \d{2}:\d{2}:\d{2})")
READONLY_MARKER = "attempt to write a readonly database"
MAX_FUTURE_SKEW_SECONDS = 300


def _resolve_log_tz(tz_name: str):
    if tz_name and ZoneInfo is not None:
        try:
            return ZoneInfo(tz_name)
        except (ZoneInfoNotFoundError, ValueError, OSError):
            pass
    return datetime.now().astimezone().tzinfo


log_tz = _resolve_log_tz(container_tz_name)


def parse_iso_epoch(value: str, *, default_tz=timezone.utc) -> float | None:
    if not value:
        return None
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    # Normalize compact UTC offset like +0800 -> +08:00
    normalized = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", normalized)
    # Truncate sub-microsecond Docker timestamps (nanoseconds) for Python 3.11+
    normalized = re.sub(r"(\.\d{6})\d+", r"\1", normalized)
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=default_tz)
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


def read_header_nofollow(path: Path) -> tuple[bytes | None, int | None]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        return None, exc.errno
    try:
        return os.read(fd, 100), None
    except OSError as exc:
        return None, exc.errno
    finally:
        os.close(fd)


def is_valid_sqlite_header(header: bytes, file_size: int) -> bool:
    if len(header) < 100 or header[:16] != SQLITE_MAGIC:
        return False
    page_size = int.from_bytes(header[16:18], "big")
    if page_size == 1:
        effective_page_size = 65536
    elif 512 <= page_size <= 32768 and (page_size & (page_size - 1)) == 0:
        effective_page_size = page_size
    else:
        return False
    if file_size < effective_page_size:
        return False
    if header[18] not in (1, 2) or header[19] not in (1, 2):
        return False
    if header[21] != 64 or header[22] != 32 or header[23] != 32:
        return False
    return True


def read_bytes_nofollow(path: Path, max_bytes: int = 65536) -> tuple[bytes | None, bool]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None, False
    try:
        st_obj = os.fstat(fd)
        if not stat.S_ISREG(st_obj.st_mode):
            return None, False
        data = os.read(fd, max_bytes + 1)
        if len(data) > max_bytes:
            return None, True
        return data, False
    except OSError:
        return None, False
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
incomplete_reasons: list[str] = []
inspected_dbs = 0
checked_wal_dirs: set[Path] = set()
checked_unwritable_dirs: set[Path] = set()

if not root.is_dir() or root.is_symlink():
    incomplete_reasons.append(f"deployment root unavailable ({root})")
else:
    scan_specs = (
        (root / "data", True),
        (root / "data" / "tieba", False),
        (root / "config" / "managed", False),
    )
    for scan_dir, required in scan_specs:
        try:
            parent_st = scan_dir.lstat()
        except FileNotFoundError:
            if required:
                incomplete_reasons.append(f"required dir missing ({rel(scan_dir)})")
            continue
        except OSError as exc:
            incomplete_reasons.append(f"dir stat failed ({rel(scan_dir)}: {exc.strerror or exc})")
            continue
        if stat.S_ISLNK(parent_st.st_mode):
            issues.append(f"symlink storage dir {rel(scan_dir)}")
            continue
        if not stat.S_ISDIR(parent_st.st_mode):
            if required:
                incomplete_reasons.append(f"required dir not a directory ({rel(scan_dir)})")
            continue
        try:
            entries = sorted(scan_dir.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            incomplete_reasons.append(f"dir unreadable ({rel(scan_dir)}: {exc.strerror or exc})")
            continue
        for entry in entries:
            if not entry.name.endswith(".db"):
                continue
            try:
                db_st = entry.lstat()
            except FileNotFoundError:
                continue
            except OSError as exc:
                incomplete_reasons.append(f"db stat failed ({rel(entry)}: {exc.strerror or exc})")
                continue
            if stat.S_ISLNK(db_st.st_mode):
                issues.append(f"symlink db {rel(entry)}")
                continue
            if not stat.S_ISREG(db_st.st_mode):
                continue
            header, header_errno = read_header_nofollow(entry)
            has_sidecars = any(
                Path(str(entry) + suffix).exists() or Path(str(entry) + suffix).is_symlink()
                for suffix in ("-wal", "-shm", "-journal")
            )
            journal_mode_known = True
            if header is not None:
                if not is_valid_sqlite_header(header, db_st.st_size):
                    if rel(entry) in KNOWN_BUSINESS_DBS:
                        incomplete_reasons.append(f"invalid SQLite header ({rel(entry)})")
                    continue
                is_wal = header[18:20] == b"\x02\x02"
            elif has_sidecars:
                is_wal = (
                    Path(str(entry) + "-wal").exists()
                    or Path(str(entry) + "-shm").exists()
                )
            else:
                parent_mode = stat.S_IMODE(parent_st.st_mode)
                # Non-root host checks cannot read 0600 app-owned DBs (e.g. llm_trace.db,
                # llm_usage.db) when sidecars are absent. If the DB is owned by app_uid
                # with mode 0600, app-accessible, and its parent dir already blocks
                # group/other write, the WAL parent-dir risk cannot apply even if WAL.
                nonroot_private_db = (
                    header_errno == errno.EACCES
                    and os.geteuid() != 0
                    and db_st.st_uid == app_uid
                    and db_st.st_uid != os.geteuid()
                    and stat.S_IMODE(db_st.st_mode) == 0o600
                    and can_access(db_st, app_uid, app_gid, r=True, w=True)
                    and (parent_mode & 0o022) == 0
                )
                is_wal = False
                if not nonroot_private_db:
                    journal_mode_known = False
                    incomplete_reasons.append(f"db header unreadable ({rel(entry)})")
            if journal_mode_known:
                inspected_dbs += 1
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
                except OSError as exc:
                    incomplete_reasons.append(
                        f"sidecar stat failed ({rel(sidecar)}: {exc.strerror or exc})"
                    )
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
    stickers_root = root / "data" / "stickers"
    for st_dir in (
        stickers_root,
        stickers_root / "originals",
        stickers_root / "previews",
        stickers_root / "thumbs",
    ):
        try:
            st_dir_stat = st_dir.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            incomplete_reasons.append(
                f"dir stat failed ({rel(st_dir)}: {exc.strerror or exc})"
            )
            continue
        if stat.S_ISLNK(st_dir_stat.st_mode):
            issues.append(f"symlink storage dir {rel(st_dir)}")
            continue
        if not stat.S_ISDIR(st_dir_stat.st_mode):
            issues.append(f"storage path not a directory {rel(st_dir)}")
            continue
        if not can_access(st_dir_stat, app_uid, app_gid, w=True, x=True):
            issues.append(
                f"dir {rel(st_dir)} not writable by {app_uid}:{app_gid} "
                f"(owner {st_dir_stat.st_uid}:{st_dir_stat.st_gid} mode {stat.S_IMODE(st_dir_stat.st_mode):04o})"
            )

    status_file = root / "data" / "chat_archive_status.json"
    try:
        status_st = status_file.lstat()
    except FileNotFoundError:
        status_st = None
    except OSError as exc:
        status_st = None
        incomplete_reasons.append(f"archive status unreadable ({exc.strerror or exc})")
    if status_st is not None:
        if stat.S_ISLNK(status_st.st_mode):
            issues.append("symlink chat_archive_status.json")
        elif not stat.S_ISREG(status_st.st_mode):
            incomplete_reasons.append("chat_archive_status.json not a regular file")
        else:
            raw_bytes, too_large = read_bytes_nofollow(status_file, max_bytes=65536)
            if too_large:
                incomplete_reasons.append("chat_archive_status.json malformed")
            elif raw_bytes is None:
                incomplete_reasons.append("chat_archive_status.json unreadable")
            elif not raw_bytes.strip():
                incomplete_reasons.append("chat_archive_status.json malformed")
            else:
                def _reject_json_constant(token: str) -> None:
                    raise ValueError(f"invalid JSON constant: {token}")

                try:
                    archive_status = json.loads(
                        raw_bytes.decode("utf-8"),
                        parse_constant=_reject_json_constant,
                    )
                except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError):
                    archive_status = None
                if not isinstance(archive_status, dict):
                    incomplete_reasons.append("chat_archive_status.json malformed")
                else:
                    write_degraded = archive_status.get("write_degraded")
                    updated_raw = archive_status.get("updated_at")
                    updated_epoch = (
                        parse_iso_epoch(updated_raw)
                        if isinstance(updated_raw, str)
                        else None
                    )
                    schema_valid = (
                        isinstance(write_degraded, bool)
                        and isinstance(updated_raw, str)
                        and updated_epoch is not None
                    )
                    if schema_valid:
                        for ckey in (
                            "write_failures",
                            "consecutive_write_failures",
                            "recall_write_failures",
                        ):
                            if ckey in archive_status:
                                cval = archive_status[ckey]
                                if not isinstance(cval, int) or isinstance(cval, bool) or cval < 0:
                                    schema_valid = False
                                    break
                    if schema_valid:
                        for skey in (
                            "last_write_error",
                            "last_write_error_at",
                            "last_write_ok_at",
                        ):
                            sval = archive_status.get(skey)
                            if sval is not None and not isinstance(sval, str):
                                schema_valid = False
                                break
                    if schema_valid:
                        pid_val = archive_status.get("pid")
                        if pid_val is not None and (
                            not isinstance(pid_val, int)
                            or isinstance(pid_val, bool)
                            or pid_val <= 0
                        ):
                            schema_valid = False
                    if write_degraded is True:
                        has_subsecond = (
                            isinstance(updated_raw, str)
                            and re.search(r":\d{2}\.\d+", updated_raw) is not None
                        )
                        stale_before_restart = (
                            schema_valid
                            and started_epoch is not None
                            and updated_epoch is not None
                            and (
                                updated_epoch < started_epoch
                                if has_subsecond
                                else (updated_epoch + 1.0) <= started_epoch
                            )
                        )
                        if not stale_before_restart:
                            consec = archive_status.get("consecutive_write_failures", 0)
                            err = str(archive_status.get("last_write_error") or "unknown").replace("\n", " ")[:120]
                            issues.append(
                                f"chat_archive write_degraded (consecutive={consec}, error={err})"
                            )
                    elif not schema_valid:
                        incomplete_reasons.append("chat_archive_status.json malformed")

    logs_dir = root / "data" / "logs"
    try:
        logs_st = logs_dir.lstat()
    except FileNotFoundError:
        logs_st = None
    except OSError as exc:
        logs_st = None
        incomplete_reasons.append(f"logs dir unreadable ({exc.strerror or exc})")
    if logs_st is not None and stat.S_ISDIR(logs_st.st_mode) and not stat.S_ISLNK(logs_st.st_mode):
        now_epoch = time.time()
        cutoff = now_epoch - window_minutes * 60
        max_allowed = now_epoch + MAX_FUTURE_SKEW_SECONDS
        log_files = []
        try:
            for child in logs_dir.iterdir():
                m = LOG_FILE_RE.match(child.name)
                if m and not child.is_symlink():
                    log_files.append((child.name, int(m.group(1)), child))
        except OSError as exc:
            incomplete_reasons.append(f"logs dir unreadable ({exc.strerror or exc})")
            log_files = []
        log_files.sort(key=lambda item: item[0], reverse=True)
        readonly_hits = 0
        for _, file_year, log_path in log_files[:2]:
            tail = read_tail_nofollow(log_path)
            if tail is None:
                incomplete_reasons.append(f"log unreadable ({rel(log_path)})")
                continue
            if not tail:
                continue
            for line in tail.splitlines():
                if READONLY_MARKER not in line.lower():
                    continue
                line_epoch = None
                m_full = FULL_TS_RE.match(line)
                if m_full:
                    line_epoch = parse_iso_epoch(m_full.group(1), default_tz=log_tz)
                else:
                    m_short = SHORT_TS_RE.match(line)
                    if m_short:
                        try:
                            dt = datetime.strptime(
                                f"{file_year}-{m_short.group(1)}", "%Y-%m-%d %H:%M:%S"
                            ).replace(tzinfo=log_tz)
                            line_epoch = dt.timestamp()
                        except ValueError:
                            line_epoch = None
                if line_epoch is not None and cutoff <= line_epoch <= max_allowed:
                    readonly_hits += 1
        if readonly_hits > 0:
            issues.append(
                f"recent readonly SQLite errors in logs ({readonly_hits} hits in last {window_minutes}m)"
            )

if issues:
    print("DEGRADED: " + "; ".join(issues[:6]))
elif incomplete_reasons:
    print("UNKNOWN: " + "; ".join(incomplete_reasons[:4]))
elif inspected_dbs == 0:
    print("UNKNOWN: no SQLite databases inspected")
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
