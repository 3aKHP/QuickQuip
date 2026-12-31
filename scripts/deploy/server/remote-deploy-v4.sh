#!/bin/bash
# Server-side release transaction. Drivers upload a private incoming directory.
set -Eeuo pipefail
umask 077
export PYTHONDONTWRITEBYTECODE=1

Root="${1:?deployment root required}"
Id="${2:?operation id required}"
Keep="${3:?retention count required}"
Action="${4:?action required}"
Target="${5:-}"
ConfigSync=${CONFIG_SYNC:-off}
SyncOperation=${SYNC_OPERATION:-}
SyncTargetDigest=${SYNC_TARGET_DIGEST:-}
ConfigSyncProtocol=${CONFIG_SYNC_PROTOCOL:-1}
[[ "$ConfigSyncProtocol" =~ ^[12]$ ]] || exit 2
MigrateStorage=${MIGRATE_STORAGE:-0}
[[ "$MigrateStorage" =~ ^[01]$ ]] || exit 2
[[ "$MigrateStorage" = 0 || ( "$ConfigSync" = off && "${SKIP_HEALTH:-0}" = 0 ) ]] || exit 2
[[ "$ConfigSync" =~ ^(auto|push|pull|off)$ ]] || exit 2
[[ -z "$SyncOperation" || "$SyncOperation" =~ ^[a-f0-9]{32}$ ]] || exit 2
[[ -z "$SyncTargetDigest" || "$SyncTargetDigest" =~ ^[a-f0-9]{64}$ ]] || exit 2
[[ "$Action" = status || "$Action" = rollback || "$ConfigSync" = off || -n "$SyncOperation" ]] || exit 2
[[ "$Root" =~ ^/[a-zA-Z0-9_./-]+$ && "$Root" != / && "$Root" != *'/../'* ]] || exit 2
[[ "$Id" =~ ^[0-9]{8}-[0-9]{6}-[a-f0-9]{12}$ ]] || exit 2
[[ "$Keep" =~ ^[0-9]+$ && "$Keep" -ge 2 && "$Keep" -le 100 ]] || exit 2
[[ "$Action" =~ ^(deploy|migrate|rollback|status|recover)$ ]] || exit 2
[[ -z "$Target" || "$Target" =~ ^[0-9]{8}-[0-9]{6}(-[a-f0-9]{12})?(-baseline)?$ ]] || exit 2

Root="$(realpath -m "$Root")"
[ "$Root" != / ] || exit 2
Incoming="$Root/.deploy/incoming/$Id"
StateTool="$Incoming/deploy-state.py"
Log="$Root/.deploy/$Id.log"
ExitFile="$Root/.deploy/$Id.exit"
step() { printf '[deploy] %s\n' "$*"; }
fail() { step "FAILED: $*" >&2; exit 1; }
deployment_hook() {
    local hook="$Root/prod/hooks/deployment.sh"
    [ -f "$hook" ] || return 0
    timeout --kill-after=5 30 bash "$hook" "$1" "$2" "$3" || step "private deployment hook failed; release result retained"
}
Python=""
for candidate in python3.13 python3.12 python3.11 python3; do
    if command -v "$candidate" >/dev/null && "$candidate" -c 'import sys; assert sys.version_info >= (3, 11, 8)' 2>/dev/null; then
        Python="$candidate"
        break
    fi
done
[ -n "$Python" ] || fail "Python >= 3.11.8 required on server"
if [ "${DETACH:-0}" = 1 ]; then
    exec 8>"$Incoming/start.lock"
    flock -n 8 || exit 1
    [ ! -e "$Incoming/started" ] || exit 0
    touch "$Incoming/started"
    "$Python" "$StateTool" durable "$Incoming" || fail "upload persistence failed"
    : > "$Log"
    ReceiptCode='import os,sys,tempfile
path=sys.argv[1]; parent=os.path.dirname(path)
fd, temporary=tempfile.mkstemp(dir=parent)
with os.fdopen(fd,"w") as stream:
    stream.write(sys.argv[2]+"\n"); stream.flush(); os.fsync(stream.fileno())
os.replace(temporary,path)
fd=os.open(parent,os.O_RDONLY|os.O_DIRECTORY)
try: os.fsync(fd)
finally: os.close(fd)'
    DETACH=0 EXIT_FILE="$ExitFile" DEPLOY_PYTHON="$Python" DEPLOY_RECEIPT_CODE="$ReceiptCode" setsid nohup bash -c \
        'bash "$0" "$@"; code=$?; "$DEPLOY_PYTHON" -c "$DEPLOY_RECEIPT_CODE" "$EXIT_FILE" "$code"' \
        "$0" "$@" >>"$Log" 2>&1 </dev/null 8>&- &
    exit 0
fi

export QUICKQUIP_ROOT="$Root"
export QUICKQUIP_ENV_FILE="$Root/.env"
Release="$Root/releases/$Id"
Backup="$Incoming/backup"
Prev=""
OriginalCurrent=""
PrevPrevious=""
Changed=0
Activated=0
Succeeded=0
Confirmed=0
SharedSudo=0
ServicesStopped=0
StorageBackup=""
RecoveryReady=0
TightenedDirModes=()

record_transaction() {
    local tightened_serialized=""
    if [ "${#TightenedDirModes[@]}" -gt 0 ]; then
        local IFS=","
        tightened_serialized="${TightenedDirModes[*]}"
    fi
    "$Python" "$StateTool" transaction "$Root" "$Id" \
        "$Prev" "$PrevPrevious" "$OriginalCurrent" "$Changed" "$Activated" \
        "$ServicesStopped" "$SyncOperation" "$SharedSudo" "$tightened_serialized"
}

shared_state() {
    if [ "$SharedSudo" = 1 ]; then
        sudo -n "$Python" "$StateTool" "$@"
    else
        "$Python" "$StateTool" "$@"
    fi
}
snapshot_shared() {
    local code=0
    shared_state snapshot "$Root" "$Incoming" "$Backup" || code=$?
    if [ "$code" = 3 ]; then
        rm -rf "$Backup"
        step "shared files require sudo; retrying snapshot with noninteractive sudo"
        SharedSudo=1
        record_transaction
        shared_state snapshot "$Root" "$Incoming" "$Backup"
    else
        return "$code"
    fi
}

release_id() { readlink "$Root/$1" 2>/dev/null | sed 's|^releases/||' || true; }
set_link() {
    local name="$1" value="$2" temp="$Root/.${1}-$Id-$RANDOM-$RANDOM"
    if [ -z "$value" ]; then
        rm -f "$Root/$name" || return 1
    else
        ln -s "releases/$value" "$temp" && mv -Tf "$temp" "$Root/$name" || return 1
    fi
    "$Python" -c 'import os,sys; fd=os.open(sys.argv[1],os.O_RDONLY|os.O_DIRECTORY); os.fsync(fd); os.close(fd)' "$Root"
}
# Seed (only when $Root/skills is missing) and merge (on every call) the
# shared skill catalog at the deployment root, beside data/. $1 = release id
# whose skills/ directory provides the merge content. Seeding prefers the
# previous current release (the catalog most recently active on this host)
# or starts empty. The merge is non-destructive: repository-added
# skills land in the catalog while existing files (including Web Admin
# installs and edits) are kept and deletions never propagate. Must run before
# any compose up, which would auto-create an empty root-owned directory.
runtime_app_owner() {
    local candidate_release="${1:-}"
    if [ -n "${QUICKQUIP_APP_UID:-}" ] && [ -n "${QUICKQUIP_APP_GID:-}" ]; then
        printf '%s:%s' "$QUICKQUIP_APP_UID" "$QUICKQUIP_APP_GID"
        return 0
    fi
    if [ -n "$candidate_release" ] && [ -f "$Root/releases/$candidate_release/prod/docker-compose.yml" ]; then
        local compose_user=""
        compose_user="$(compose "$candidate_release" config --format json 2>/dev/null \
            | "$Python" -c 'import json, re, sys
try:
    data = json.load(sys.stdin)
    user = str(((data.get("services") or {}).get("web-admin") or {}).get("user") or "").strip()
    if re.fullmatch(r"[0-9]+:[0-9]+", user):
        print(user, end="")
except (ValueError, TypeError, AttributeError):
    pass' 2>/dev/null || true)"
        if [[ "$compose_user" =~ ^[0-9]+:[0-9]+$ ]]; then
            printf '%s' "$compose_user"
            return 0
        fi
    fi
    if [ -d "$Root/data" ] && [ ! -L "$Root/data" ]; then
        local data_owner data_uid
        data_owner="$(stat -c '%u:%g' "$Root/data" 2>/dev/null || true)"
        data_uid="${data_owner%%:*}"
        if [ -n "$data_uid" ] && [ "$data_uid" != 0 ] && [[ "$data_owner" =~ ^[0-9]+:[0-9]+$ ]]; then
            printf '%s' "$data_owner"
            return 0
        fi
    fi
    printf '%s:%s' "$(id -u)" "$(id -g)"
}
compose_mounts_target() {
    local release="$1" target="$2"
    compose "$release" config --format json 2>/dev/null \
        | "$Python" -c 'import json, sys
target = sys.argv[1]
try:
    data = json.load(sys.stdin)
    for svc in (data.get("services") or {}).values():
        for vol in (svc or {}).get("volumes") or []:
            if isinstance(vol, dict) and vol.get("target") == target:
                sys.exit(0)
except (ValueError, TypeError, AttributeError):
    pass
sys.exit(1)' "$target"
}
ensure_shared_skills_dir() {
    if [ ! -d "$Root/skills" ]; then
        if [ -n "$OriginalCurrent" ] && [ -d "$Root/releases/$OriginalCurrent/skills" ]; then
            cp -a "$Root/releases/$OriginalCurrent/skills" "$Root/skills"
            step "seeded shared skills/ from previous release $OriginalCurrent"
        else
            mkdir -p "$Root/skills"
            step "created empty shared skills/ directory"
        fi
    fi
}
prepare_runtime_dirs() {
    local target_owner="$1" release="$2" deploy_owner data_existed=0 config_existed=0 managed_existed=0
    deploy_owner="$(id -u):$(id -g)"
    [ -d "$Root/data" ] && data_existed=1
    [ -d "$Root/config" ] && config_existed=1
    [ -d "$Root/config/managed" ] && managed_existed=1
    local dirs=("$Root/data" "$Root/data/config-sync" "$Root/data/environment" "$Root/data/host_metrics" "$Root/config/managed")
    local align_dirs=("$Root/data/config-sync" "$Root/data/environment" "$Root/config/managed" "$Root/skills")
    if [ "$data_existed" = 0 ]; then
        align_dirs=("$Root/data" "${align_dirs[@]}")
    fi
    if compose_mounts_target "$release" "/run/quickquip-web"; then
        dirs+=("$Root/run/web")
        align_dirs+=("$Root/run/web")
    fi
    local dir
    for dir in "${dirs[@]}"; do
        if [ ! -e "$dir" ]; then
            if mkdir -p "$dir" 2>/dev/null; then
                :
            elif [ "${QUICKQUIP_DEPLOY_SKIP_CHOWN:-0}" != 1 ] && sudo -n true 2>/dev/null; then
                sudo -n mkdir -p "$dir" || fail "failed creating runtime directory $dir"
            else
                fail "failed creating runtime directory $dir"
            fi
        fi
    done
    local created_traversable=()
    [ "$data_existed" = 0 ] && created_traversable+=("$Root/data")
    [ "$config_existed" = 0 ] && created_traversable+=("$Root/config")
    [ "$managed_existed" = 0 ] && created_traversable+=("$Root/config/managed")
    for dir in "${created_traversable[@]}"; do
        if [ -d "$dir" ] && [ ! -L "$dir" ]; then
            if chmod 0755 "$dir" 2>/dev/null; then
                :
            elif [ "${QUICKQUIP_DEPLOY_SKIP_CHOWN:-0}" != 1 ] && sudo -n true 2>/dev/null; then
                sudo -n chmod 0755 "$dir" \
                    || fail "failed setting mode 0755 on $dir; run: sudo chmod 0755 $dir"
            else
                fail "failed setting mode 0755 on $dir; run: sudo chmod 0755 $dir"
            fi
        fi
    done
    if [ -d "$Root/data/host_metrics" ] && [ ! -L "$Root/data/host_metrics" ]; then
        local hm_owner
        hm_owner="$(stat -c '%u:%g' "$Root/data/host_metrics" 2>/dev/null || true)"
        if [ "$hm_owner" != "$deploy_owner" ] && [ "${QUICKQUIP_DEPLOY_SKIP_CHOWN:-0}" != 1 ]; then
            sudo -n chown "$deploy_owner" "$Root/data/host_metrics" \
                || fail "host_metrics directory ownership alignment failed; run: sudo chown $deploy_owner $Root/data/host_metrics"
        fi
        if chmod 0755 "$Root/data/host_metrics" 2>/dev/null; then
            :
        elif [ "${QUICKQUIP_DEPLOY_SKIP_CHOWN:-0}" != 1 ] && sudo -n true 2>/dev/null; then
            sudo -n chmod 0755 "$Root/data/host_metrics" \
                || fail "failed setting mode 0755 on $Root/data/host_metrics; run: sudo chmod 0755 $Root/data/host_metrics"
        fi
    fi
    ensure_shared_skills_dir
    for dir in "$Root/data/config-sync" "$Root/data/environment"; do
        if [ -d "$dir" ] && [ ! -L "$dir" ]; then
            if chmod 2770 "$dir" 2>/dev/null; then
                :
            elif [ "${QUICKQUIP_DEPLOY_SKIP_CHOWN:-0}" != 1 ] && [ "$target_owner" != "$deploy_owner" ]; then
                sudo -n chmod 2770 "$dir" \
                    || fail "failed setting mode 2770 on $dir; run: sudo chmod 2770 $dir"
            fi
        fi
    done
    if [ "$target_owner" != "$deploy_owner" ] && [ "${QUICKQUIP_DEPLOY_SKIP_CHOWN:-0}" != 1 ]; then
        local mismatched=() current_owner
        for dir in "${align_dirs[@]}"; do
            [ -d "$dir" ] && [ ! -L "$dir" ] || continue
            current_owner="$(stat -c '%u:%g' "$dir" 2>/dev/null || true)"
            if [ "$current_owner" != "$target_owner" ]; then
                mismatched+=("$dir")
            fi
        done
        if [ "${#mismatched[@]}" -gt 0 ]; then
            sudo -n chown "$target_owner" "${mismatched[@]}" \
                || fail "runtime directory ownership alignment failed; run: sudo chown $target_owner ${mismatched[*]}"
            sudo -n chmod 2770 "$Root/data/config-sync" "$Root/data/environment" \
                || fail "shared coordination directory mode alignment failed; run: sudo chmod 2770 $Root/data/config-sync $Root/data/environment"
            step "aligned runtime directory ownership to $target_owner"
        fi
    fi
    local target_uid="${target_owner%%:*}" tightened=() dir_uid dir_mode
    if [ "$target_uid" != 0 ]; then
        for dir in "$Root/data" "$Root/config/managed"; do
            [ -d "$dir" ] && [ ! -L "$dir" ] || continue
            dir_uid="$(stat -c '%u' "$dir" 2>/dev/null || true)"
            dir_mode="$(stat -c '%a' "$dir" 2>/dev/null || true)"
            if [ "$dir_uid" = "$target_uid" ] && [ -n "$dir_mode" ] && (( (8#$dir_mode & 8#022) != 0 )); then
                TightenedDirModes+=("$dir:$dir_mode")
                if declare -F record_transaction >/dev/null 2>&1; then
                    record_transaction
                fi
                if chmod go-w "$dir" 2>/dev/null; then
                    tightened+=("$dir")
                elif [ "${QUICKQUIP_DEPLOY_SKIP_CHOWN:-0}" != 1 ]; then
                    if sudo -n chmod go-w "$dir"; then
                        tightened+=("$dir")
                    else
                        unset 'TightenedDirModes[-1]'
                        if declare -F record_transaction >/dev/null 2>&1; then
                            record_transaction
                        fi
                        fail "failed tightening SQLite directory mode on $dir; run: sudo chmod go-w $dir"
                    fi
                else
                    unset 'TightenedDirModes[-1]'
                    if declare -F record_transaction >/dev/null 2>&1; then
                        record_transaction
                    fi
                fi
            fi
        done
        if [ "${#tightened[@]}" -gt 0 ]; then
            step "tightened SQLite directory permissions (go-w): ${tightened[*]}"
        fi
    fi
}
cleanup_root_socket_volumes() {
    local release="$1" target_owner="$2" deploy_owner project="" vol_suffix vol mp owner_uid
    deploy_owner="$(id -u):$(id -g)"
    if [ "$target_owner" = "$deploy_owner" ] || [ "${QUICKQUIP_DEPLOY_SKIP_CHOWN:-0}" = 1 ]; then
        return 0
    fi
    if [ -f "$Incoming/candidate-compose.json" ]; then
        project="$("$Python" -c 'import json, sys
try:
    data = json.load(open(sys.argv[1]))
    print(data.get("name") or "", end="")
except (OSError, ValueError, TypeError):
    pass' "$Incoming/candidate-compose.json" 2>/dev/null || true)"
    fi
    [ -n "$project" ] || return 0
    local root_vols=()
    for vol_suffix in environment-control environment-write; do
        vol="${project}_${vol_suffix}"
        mp="$(docker volume inspect -f '{{.Mountpoint}}' "$vol" 2>/dev/null || true)"
        [ -n "$mp" ] || continue
        owner_uid="$(stat -c '%u' "$mp" 2>/dev/null || sudo -n stat -c '%u' "$mp" 2>/dev/null || true)"
        if [ "$owner_uid" = 0 ]; then
            root_vols+=("$vol")
        fi
    done
    if [ "${#root_vols[@]}" -gt 0 ]; then
        if [ -n "$Prev" ]; then
            compose "$Prev" rm -f -s env-agent quickquip web-admin >/dev/null 2>&1 || true
        fi
        for vol in "${root_vols[@]}"; do
            if docker volume rm "$vol" >/dev/null 2>&1; then
                step "recreated legacy root-owned ephemeral socket volume $vol"
            else
                local fix_image
                fix_image="$(compose_service_image "$release" web-admin)"
                [ -n "$fix_image" ] || fix_image="quickquip-app:$release"
                docker run --rm --network none --user 0:0 --entrypoint sh \
                    -v "${vol}:/mnt/sock" \
                    "$fix_image" \
                    -c 'rm -f /mnt/sock/control.sock /mnt/sock/control.sock.lock && chown "$1" /mnt/sock && chmod 2770 /mnt/sock' \
                    _ "$target_owner" >/dev/null 2>&1 \
                    && step "aligned legacy root-owned ephemeral socket volume $vol to $target_owner" \
                    || step "could not remove ephemeral socket volume $vol; remove manually if env-agent hits EACCES"
            fi
        done
    fi
}
sync_shared_skills() {
    local release="$1" target_owner
    target_owner="$(runtime_app_owner "$release")"
    ensure_shared_skills_dir
    if [ -d "$Root/releases/$release/skills" ]; then
        # The web-admin container may run as non-root; preserve its runtime
        # ownership (or deploy user when running root/legacy) across deploys.
        if cp -an "$Root/releases/$release/skills/." "$Root/skills/" 2>/dev/null; then
            step "merged release $release skills/ into shared catalog (existing files kept)"
        elif sudo -n true 2>/dev/null; then
            sudo -n cp -an "$Root/releases/$release/skills/." "$Root/skills/" \
                || fail "shared skills/ merge failed even with sudo"
            sudo -n chown -R "$target_owner" "$Root/skills" \
                || fail "shared skills/ ownership restore failed"
            step "merged release $release skills/ with sudo; catalog ownership restored"
        else
            fail "shared skills/ merge failed: permission denied; fix with: sudo chown -R $(id -u):$(id -g) $Root/skills"
        fi
    fi
}
compose() {
    local release="$1"; shift
    QUICKQUIP_RELEASE="$release" docker compose --env-file "$QUICKQUIP_ENV_FILE" \
        -f "$Root/releases/$release/prod/docker-compose.yml" "$@"
}
sync_rpc() {
    local release="$1"; shift
    if [ "$ConfigSyncProtocol" = 2 ]; then
        local action="${1:-}" digest_args=() helper_image="" worker_release="$release" cand_image=""
        if [ -n "$SyncTargetDigest" ] && [[ "$action" = bind-deployment || "$action" = stage || "$action" = candidate-commit ]]; then
            digest_args=(--target-digest "$SyncTargetDigest")
        fi
        # During rollback/recovery to an older release ($Prev), run the candidate's ($Id)
        # deployment worker code when its release tree and image are available, targeting
        # --application-release "$release" so rollback inherits the latest recovery fixes.
        if [[ "$action" = recover || "$action" = recovery-verified ]] \
            && [ -n "${Id:-}" ] && [ "$Id" != "$release" ] \
            && [ -d "$Root/releases/$Id/src" ] \
            && [ -f "$Root/releases/$Id/prod/docker-compose.yml" ]; then
            cand_image="$(compose_service_image "$Id" web-admin)"
            cand_image="${cand_image:-quickquip-app:$Id}"
            if docker image inspect "$cand_image" >/dev/null 2>&1; then
                worker_release="$Id"
            fi
        fi
        helper_image="$(compose_service_image "$worker_release" web-admin)"
        helper_image="${helper_image:-quickquip-app:$worker_release}"
        docker run --rm -i --network none --user 0:0 --entrypoint python \
            -v "$Root:/qqsync-host" \
            -v "$Root/releases/$worker_release/src:/app/src:ro" \
            -e PYTHONPATH=/app/src \
            -e PYTHONDONTWRITEBYTECODE=1 \
            -e QUICKQUIP_SYNC_UID="$(id -u)" \
            -e QUICKQUIP_SYNC_GID="$(id -g)" \
            "$helper_image" \
            -m quickquip.config_sync.deployment_worker "$@" "${digest_args[@]}" \
            --root /qqsync-host --application-release "$release"
    else
        compose "$release" run --rm --no-deps -T web-admin \
            python -m quickquip.config_sync.rpc "$@"
    fi
}
compose_service_image() {
    local release="$1" svc="$2"
    compose "$release" config --format json 2>/dev/null \
        | "$Python" -c 'import json, sys
try:
    data = json.load(sys.stdin)
    spec = (data.get("services") or {}).get(sys.argv[1])
    image = spec.get("image") if isinstance(spec, dict) else ""
    if isinstance(image, str) and image.strip():
        print(image.strip(), end="")
except (ValueError, TypeError, AttributeError):
    pass' "$svc" 2>/dev/null || true
}
compose_has_service() {
    local release="$1" svc="$2"
    compose "$release" config --format json 2>/dev/null \
        | "$Python" -c 'import json,sys
try:
    data = json.load(sys.stdin)
    sys.exit(0 if sys.argv[1] in (data.get("services") or {}) else 1)
except (ValueError, TypeError, AttributeError):
    sys.exit(1)' "$svc"
}
compose_service_has_build() {
    local release="$1" svc="$2"
    compose "$release" config --format json 2>/dev/null \
        | "$Python" -c 'import json,sys
try:
    data = json.load(sys.stdin)
    spec = (data.get("services") or {}).get(sys.argv[1])
    sys.exit(0 if isinstance(spec, dict) and "build" in spec else 1)
except (ValueError, TypeError, AttributeError):
    sys.exit(1)' "$svc"
}
release_services() {
    local release="$1" svcs=(quickquip web-admin) svc
    for svc in env-agent egress-proxy; do
        if compose_has_service "$release" "$svc"; then
            svcs+=("$svc")
        fi
    done
    printf '%s\n' "${svcs[@]}"
}
verify_release() {
    local release="$1" image images
    [ -f "$Root/releases/$release/prod/docker-compose.yml" ] || return 1
    compose "$release" config --quiet || return 1
    images="$(compose "$release" config --images)" || return 1
    [ -n "$images" ] || return 1
    while IFS= read -r image; do
        docker image inspect "$image" >/dev/null || return 1
    done <<< "$images"
}
up() {
    local svcs=()
    mapfile -t svcs < <(release_services "$1")
    compose "$1" up -d --no-build --pull never --force-recreate "${svcs[@]}"
}
# Copy configuration assets into fresh inodes; existing candidate assets have priority.
copy_configuration_assets() {
    local mode="$1" source="$2" destination="$3" code=0 program uid gid
    uid="$(id -u)"; gid="$(id -g)"
    program="$(cat <<'PY'
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile

mode, source, destination, uid, gid = sys.argv[1:]
uid, gid = int(uid), int(gid)

def directory(path):
    if path.is_symlink():
        raise ValueError("configuration destination is a symlink")
    if not path.exists():
        directory(path.parent)
        path.mkdir(mode=0o755)
        if os.geteuid() == 0:
            os.chown(path, uid, gid)

def copy_file(source, target, replace=False):
    if not replace and os.path.lexists(target):
        return
    descriptor = os.open(source, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError("configuration source is not a regular file")
        directory(target.parent)
        temporary_fd, name = tempfile.mkstemp(prefix=".configuration-copy-", dir=target.parent)
        temporary = Path(name)
        try:
            with os.fdopen(temporary_fd, "wb") as output, os.fdopen(descriptor, "rb") as input:
                descriptor = None
                shutil.copyfileobj(input, output)
                output.flush()
                os.fchmod(output.fileno(), stat.S_IMODE(metadata.st_mode))
                if os.geteuid() == 0:
                    os.fchown(output.fileno(), uid, gid)
                os.fsync(output.fileno())
            os.utime(temporary, ns=(metadata.st_atime_ns, metadata.st_mtime_ns))
            if replace:
                os.replace(temporary, target)
            else:
                try:
                    os.link(temporary, target)
                except FileExistsError:
                    pass
        finally:
            temporary.unlink(missing_ok=True)
    finally:
        if descriptor is not None:
            os.close(descriptor)

def copy_personas(source, target):
    with os.scandir(source) as entries:
        for entry in entries:
            original, copied = Path(entry.path), target / entry.name
            if mode == "migrated":
                if (entry.name.startswith("migrated-") and entry.name.endswith(".toml")
                        and entry.is_file(follow_symlinks=False)):
                    copy_file(original, copied)
            elif entry.is_dir(follow_symlinks=False):
                directory(copied)
                copy_personas(original, copied)
            else:
                copy_file(original, copied)

try:
    if mode in ("migrated", "personas", "tree"):
        copy_personas(Path(source), Path(destination))
    else:
        copy_file(Path(source), Path(destination), replace=mode == "replace")
except PermissionError:
    sys.exit(3)
except (OSError, ValueError) as error:
    print(f"configuration asset copy failed ({type(error).__name__})", file=sys.stderr)
    sys.exit(1)
PY
)"
    "$Python" -c "$program" "$mode" "$source" "$destination" "$uid" "$gid" || code=$?
    if [ "$code" = 3 ]; then
        step "configuration assets require noninteractive sudo for copying"
        sudo -n "$Python" -c "$program" "$mode" "$source" "$destination" "$uid" "$gid" \
            || fail "configuration asset copy failed with sudo; activation stopped"
    elif [ "$code" != 0 ]; then
        fail "configuration asset copy failed; activation stopped"
    fi
}
align_mutable_release_ownership() {
    local release="$1" target_owner="$2" deploy_owner mutable_dir
    deploy_owner="$(id -u):$(id -g)"
    if [ "$target_owner" != "$deploy_owner" ] && [ "${QUICKQUIP_DEPLOY_SKIP_CHOWN:-0}" != 1 ]; then
        for mutable_dir in config llm_about; do
            if [ -d "$Root/releases/$release/$mutable_dir" ]; then
                sudo -n chown -R "$target_owner" "$Root/releases/$release/$mutable_dir" 2>/dev/null \
                    || fail "failed to align runtime ownership for $mutable_dir to $target_owner"
            fi
        done
    fi
}
# Preserve legacy llm_about/**/identities.yaml as read-only migration seeds across upgrades.
# Never overwrites files already in the candidate release and never mutates the previous release.
preserve_legacy_identity_seeds() {
    local source_dir="$1" destination_dir="$2" target_owner="${3:-}" code=0 program uid gid
    uid="$(id -u)"; gid="$(id -g)"
    if [ "${QUICKQUIP_DEPLOY_SKIP_CHOWN:-0}" != 1 ] && [[ "$target_owner" =~ ^([0-9]+):([0-9]+)$ ]]; then
        uid="${BASH_REMATCH[1]}"
        gid="${BASH_REMATCH[2]}"
    fi
    program="$(cat <<'PY'
import errno
import os
from pathlib import Path
import secrets
import shutil
import stat
import sys

source_root, dest_root, uid, gid = sys.argv[1:]
uid, gid = int(uid), int(gid)
src_path = Path(source_root)
dst_path = Path(dest_root)

if not os.path.lexists(src_path):
    sys.exit(0)

def open_dir_nofollow(path, *, dir_fd=None):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        return os.open(path, flags, dir_fd=dir_fd)
    except PermissionError:
        raise
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise ValueError(f"symlink or non-directory in llm_about path: {path}") from exc
        raise

def ensure_dir_path(path):
    if os.path.lexists(path):
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise ValueError(f"destination path is not a real directory: {path}")
        return
    ensure_dir_path(path.parent)
    os.mkdir(path, 0o755)
    os.chmod(path, 0o755)
    if os.geteuid() == 0:
        os.chown(path, uid, gid)

def open_or_create_subdir(parent_fd, name):
    try:
        return open_dir_nofollow(name, dir_fd=parent_fd)
    except FileNotFoundError:
        os.mkdir(name, 0o755, dir_fd=parent_fd)
        fd = open_dir_nofollow(name, dir_fd=parent_fd)
        try:
            os.fchmod(fd, 0o755)
            if os.geteuid() == 0:
                os.fchown(fd, uid, gid)
            os.fsync(parent_fd)
            return fd
        except BaseException:
            os.close(fd)
            raise

def open_regular_nofollow(name, *, dir_fd):
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
    except FileNotFoundError:
        return None, None
    except PermissionError:
        raise
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise ValueError(f"symlink not permitted for identity seed: {name}") from exc
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"identity seed is not a regular file: {name}")
        return fd, st
    except BaseException:
        os.close(fd)
        raise

def copy_seed_noclobber(src_fd, src_st, dst_dir_fd):
    try:
        dst_st = os.stat("identities.yaml", dir_fd=dst_dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        dst_st = None
    if dst_st is not None:
        if stat.S_ISLNK(dst_st.st_mode):
            raise ValueError("destination identities.yaml is a symlink")
        if not stat.S_ISREG(dst_st.st_mode):
            raise ValueError("destination identities.yaml is not a regular file")
        return False
    tmp_name = None
    for _ in range(16):
        candidate = f".identities-seed-{secrets.token_hex(8)}"
        try:
            out_fd = os.open(
                candidate,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=dst_dir_fd,
            )
            tmp_name = candidate
            break
        except FileExistsError:
            continue
    if tmp_name is None:
        raise OSError("failed to allocate temporary seed file")
    try:
        mode = (stat.S_IMODE(src_st.st_mode) & 0o664) | 0o600
        with os.fdopen(out_fd, "wb") as output, os.fdopen(os.dup(src_fd), "rb") as source:
            shutil.copyfileobj(source, output)
            output.flush()
            os.fchmod(output.fileno(), mode)
            if os.geteuid() == 0:
                os.fchown(output.fileno(), uid, gid)
            os.fsync(output.fileno())
        try:
            os.link(tmp_name, "identities.yaml", src_dir_fd=dst_dir_fd, dst_dir_fd=dst_dir_fd)
            copied = True
        except FileExistsError:
            copied = False
        os.fsync(dst_dir_fd)
        return copied
    finally:
        try:
            os.unlink(tmp_name, dir_fd=dst_dir_fd)
        except OSError:
            pass

try:
    src_root_fd = open_dir_nofollow(src_path)
    seeds = []
    try:
        fd, st = open_regular_nofollow("identities.yaml", dir_fd=src_root_fd)
        if fd is not None:
            seeds.append((None, fd, st))
        for name in sorted(os.listdir(src_root_fd)):
            if not name.isdigit():
                continue
            try:
                entry_st = os.stat(name, dir_fd=src_root_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(entry_st.st_mode):
                raise ValueError(f"group llm_about directory is a symlink: {name}")
            if not stat.S_ISDIR(entry_st.st_mode):
                continue
            group_fd = open_dir_nofollow(name, dir_fd=src_root_fd)
            try:
                gfd, gst = open_regular_nofollow("identities.yaml", dir_fd=group_fd)
                if gfd is not None:
                    seeds.append((name, gfd, gst))
            finally:
                os.close(group_fd)
    except BaseException:
        for _, fd, _ in seeds:
            os.close(fd)
        raise
    finally:
        os.close(src_root_fd)

    if not seeds:
        sys.exit(0)

    try:
        ensure_dir_path(dst_path)
        dst_root_fd = open_dir_nofollow(dst_path)
        try:
            for group_name, sfd, sst in seeds:
                if group_name is None:
                    copy_seed_noclobber(sfd, sst, dst_root_fd)
                else:
                    dst_group_fd = open_or_create_subdir(dst_root_fd, group_name)
                    try:
                        copy_seed_noclobber(sfd, sst, dst_group_fd)
                    finally:
                        os.close(dst_group_fd)
        finally:
            os.close(dst_root_fd)
    finally:
        for _, fd, _ in seeds:
            os.close(fd)
except PermissionError:
    sys.exit(3)
except (OSError, ValueError) as error:
    print(f"legacy identity seed preservation failed ({error})", file=sys.stderr)
    sys.exit(1)
PY
)"
    "$Python" -c "$program" "$source_dir" "$destination_dir" "$uid" "$gid" || code=$?
    if [ "$code" = 3 ]; then
        step "legacy identity seed preservation requires noninteractive sudo"
        sudo -n "$Python" -c "$program" "$source_dir" "$destination_dir" "$uid" "$gid" \
            || fail "legacy identity seed preservation failed with sudo; activation stopped"
    elif [ "$code" != 0 ]; then
        fail "legacy identity seed preservation failed; activation stopped"
    fi
}
# Candidate code owns initialization; existing DB is kept across releases.
initialize_configuration() {
    local release="$1" source=""
    [ -f "$Root/releases/$release/src/quickquip/llm/config_cli.py" ] || return 0
    if [ ! -f "$Root/config/managed/config.db" ] && [ ! -f "$Root/data/llm_config.db" ]; then
        if [ -n "$Prev" ] && [ -f "$Root/releases/$Prev/config/llm.toml" ]; then
            source="$Root/releases/$Prev/config/llm.toml"
        elif [ -f "$Root/config/llm.toml" ]; then
            source="$Root/config/llm.toml"
        fi
        if [ -n "$source" ]; then
            mkdir -p "$Root/releases/$release/config"
            copy_configuration_assets replace "$source" "$Root/releases/$release/config/llm.toml"
            local source_config candidate_config
            source_config="$(dirname "$source")"
            candidate_config="$Root/releases/$release/config"
            if [ -d "$candidate_config/personas" ]; then
                mv "$candidate_config/personas" "$candidate_config/.llm-upgrade-personas" 2>/dev/null \
                    || { [ "${QUICKQUIP_DEPLOY_SKIP_CHOWN:-0}" != 1 ] \
                        && sudo -n mv "$candidate_config/personas" "$candidate_config/.llm-upgrade-personas"; } \
                    || fail "failed moving candidate personas aside for first migration"
            fi
            if [ -d "$source_config/personas" ]; then
                copy_configuration_assets personas "$source_config/personas" "$candidate_config/personas"
            fi
            if [ -f "$candidate_config/generation.toml" ]; then
                mv "$candidate_config/generation.toml" "$candidate_config/.llm-upgrade-generation.toml" 2>/dev/null \
                    || { [ "${QUICKQUIP_DEPLOY_SKIP_CHOWN:-0}" != 1 ] \
                        && sudo -n mv "$candidate_config/generation.toml" "$candidate_config/.llm-upgrade-generation.toml"; } \
                    || fail "failed moving candidate generation.toml aside for first migration"
            fi
            if [ -f "$source_config/generation.toml" ]; then
                copy_configuration_assets file "$source_config/generation.toml" "$candidate_config/generation.toml"
            fi
            step "legacy configuration selected from server for first migration"
        fi
    fi
    if [ -n "$Prev" ] && [ -z "$SyncOperation" ]; then
        local previous_config="$Root/releases/$Prev/config" candidate_config="$Root/releases/$release/config"
        if [ -d "$previous_config/personas" ]; then
            copy_configuration_assets migrated "$previous_config/personas" "$candidate_config/personas"
        fi
        if [ -d "$previous_config/client_profiles" ]; then
            copy_configuration_assets tree "$previous_config/client_profiles" "$candidate_config/client_profiles"
        fi
        if [ -f "$previous_config/generation.toml" ] && [ ! -f "$candidate_config/generation.toml" ]; then
            copy_configuration_assets file "$previous_config/generation.toml" "$candidate_config/generation.toml"
        fi
    fi
    align_mutable_release_ownership "$release" "${TargetAppOwner:-$(runtime_app_owner "$release")}"
    compose "$release" run --rm --no-deps web-admin python -m quickquip.llm.config_cli init \
        >/dev/null || fail "configuration initialization failed; inspect migration report in data/"
    step "configuration schema initialized; production database retained"
}
configuration_health() {
    local release="$1"
    [ -f "$Root/releases/$release/src/quickquip/llm/config_cli.py" ] || return 0
    local container started
    container="$(compose "$release" ps -q quickquip)" || return 1
    started="$(docker inspect -f '{{.State.StartedAt}}' "$container")" || return 1
    started="$("$Python" -c 'from datetime import datetime; import sys; print(datetime.fromisoformat(sys.argv[1].replace("Z", "+00:00")).timestamp())' "$started")" || return 1
    # Read the stable status payload so older releases remain valid rollback targets.
    compose "$release" exec -T web-admin python -m quickquip.llm.config_cli status --require-loaded 2>/dev/null \
        | "$Python" -c 'import json,sys; status=json.load(sys.stdin); sys.exit(0 if status["bot"]["heartbeat_at"] >= float(sys.argv[1]) else 1)' \
            "$started" >/dev/null 2>&1
}
connection_health() {
    local release="$1" status=UNCONFIGURED check_script="" api_url=""
    if [ -f "$Root/prod/sendkey.env" ]; then
        api_url="$("$Python" - "$Root/prod/sendkey.env" ONEBOT_STATUS_API_URL <<'PY'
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
)" || api_url=""
    fi
    if [ -n "$api_url" ]; then
        if [ -n "${Incoming:-}" ] && [ -f "$Incoming/shared/scripts/ops/check_bot.sh" ]; then
            check_script="$Incoming/shared/scripts/ops/check_bot.sh"
        elif [ -f "$Root/scripts/ops/check_bot.sh" ] && grep -q 'ONEBOT_STATUS_API_URL' "$Root/scripts/ops/check_bot.sh"; then
            check_script="$Root/scripts/ops/check_bot.sh"
        fi
        if [ -n "$check_script" ]; then
            status="$(REMOTE_DIR="$Root" QUICKQUIP_OPS_RELEASE="$release" \
                bash "$check_script" status)" || return 1
        fi
    fi
    case "$status" in
        ONLINE) return 0 ;;
        UNCONFIGURED)
            compose "$release" logs --tail 500 quickquip 2>&1 | grep -E 'Bot [0-9]+ connected' >/dev/null ;;
        *) return 1 ;;
    esac
}

health() {
    local release="$1" deadline bad container service svcs=()
    mapfile -t svcs < <(release_services "$release")
    deadline=$((SECONDS + ${DEPLOY_HEALTH_TIMEOUT:-150}))
    while :; do
        bad=0
        for service in "${svcs[@]}"; do
            container="$(compose "$release" ps -q "$service")" || return 1
            [ -n "$container" ] && [ "$(docker inspect -f '{{.State.Running}}' "$container")" = true ] || bad=1
        done
        if [ "$bad" = 0 ] \
            && connection_health "$release" \
            && compose "$release" exec -T web-admin python -c \
                'import http.client, os, socket, urllib.request
def _probe_host():
    try:
        from quickquip.app.web.settings import get_web_admin_allowed_hosts
        allowed = list(get_web_admin_allowed_hosts())
    except Exception:
        return "localhost"
    if not allowed or "localhost" in allowed or "*" in allowed:
        return "localhost"
    first = allowed[0]
    if first.startswith("*."):
        return "probe." + first[2:]
    return first
probe_host = _probe_host()
uds = os.getenv("WEB_ADMIN_UDS", "").strip()
if uds:
    class _UnixConn(http.client.HTTPConnection):
        def connect(self):
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(self.timeout)
            sock.connect(uds)
            self.sock = sock
    conn = _UnixConn(probe_host, timeout=5)
    conn.request("GET", "/ops/", headers={"Host": probe_host})
    resp = conn.getresponse()
    resp.read()
    conn.close()
    assert 200 <= resp.status < 400
else:
    host = "[::1]" if ":" in os.getenv("WEB_ADMIN_HOST", "") else "127.0.0.1"
    port = os.getenv("WEB_ADMIN_PORT", "5104")
    req = urllib.request.Request(f"http://{host}:{port}/ops/", headers={"Host": probe_host})
    urllib.request.urlopen(req, timeout=5).close()' >/dev/null 2>&1; then
            if ! configuration_health "$release"; then
                [ "$SECONDS" -lt "$deadline" ] || break
                sleep 5
                continue
            fi
            step "health PASS: $release"
            return 0
        fi
        [ "$SECONDS" -lt "$deadline" ] || break
        sleep 5
    done
    step "health FAILED: $release"
    compose "$release" logs --tail 30 quickquip web-admin || true
    return 1
}
finish() {
    local code=$? restored=1
    trap - EXIT INT TERM
    if [ "$Action" = recover ] && [ "$RecoveryReady" = 0 ]; then
        step "recovery journal invalid; preserve transaction files"
        exit 2
    fi
    export QUICKQUIP_ENV_FILE="$Root/.env"
    if [ -f "${StateTool:-}" ] && "$Python" "$StateTool" is-committed "$Root" "$Id"; then
        Succeeded=1
    fi
    if [ "$Succeeded" = 0 ] && [ -n "$StorageBackup" ]; then
        ServicesStopped=1
        compose "$Id" stop quickquip web-admin || exit 2
        compose "$Id" run --rm --no-deps web-admin python -m quickquip.llm.config_cli \
            migrate-storage --services-stopped --rollback "$StorageBackup" \
            || { step "STORAGE RECOVERY FAILED; keep migration backup"; exit 2; }
    fi
    if [ "$Succeeded" = 0 ] && [ -n "$SyncOperation" ] && [ "$Changed" = 1 ] \
        && [ "$ConfigSyncProtocol" = 2 ]; then
        ServicesStopped=1
        QUICKQUIP_ENV_FILE="$Incoming/shared/.env" compose "$Id" stop quickquip web-admin || exit 2
        shared_state restore "$Root" "$Backup" || exit 2
    fi
    if [ "$Succeeded" = 0 ] && [ -n "$SyncOperation" ]; then
        if [ "$Activated" = 1 ]; then
            RecoveryRelease="$Id"
            if [ "$ConfigSyncProtocol" = 2 ]; then RecoveryRelease="$Prev"; fi
            if [ "$ConfigSyncProtocol" != 2 ]; then
                compose "$Id" stop quickquip web-admin || exit 2
            fi
            if ! sync_rpc "$RecoveryRelease" recover --operation "$SyncOperation" --services-stopped; then
                step "CONFIG RECOVERY FAILED; preserve operation $SyncOperation and $Incoming"
                exit 2
            fi
        elif [ -n "$Prev" ]; then
            RecoveryArgs=()
            if [ "$Action" = recover ] || [ "$ServicesStopped" = 1 ]; then
                ServicesStopped=1
                compose "$Prev" stop quickquip web-admin || exit 2
                RecoveryArgs=(--services-stopped)
            fi
            if ! sync_rpc "$Prev" recover --operation "$SyncOperation" "${RecoveryArgs[@]}"; then
                step "CONFIG RECOVERY FAILED; preserve operation $SyncOperation and $Incoming"
                exit 2
            fi
        fi
    fi
    local mode_restored=1
    if [ "$Succeeded" = 0 ] && [ "${#TightenedDirModes[@]}" -gt 0 ]; then
        local entry orig_dir orig_mode cur_mode
        for entry in "${TightenedDirModes[@]}"; do
            orig_mode="${entry##*:}"
            orig_dir="${entry%:*}"
            [ -d "$orig_dir" ] && [ ! -L "$orig_dir" ] || continue
            cur_mode="$(stat -c '%a' "$orig_dir" 2>/dev/null || true)"
            if [[ "$cur_mode" =~ ^[0-7]{3,4}$ ]] && (( 8#$cur_mode == 8#$orig_mode )); then
                continue
            fi
            if ! chmod "$orig_mode" "$orig_dir" 2>/dev/null; then
                if [ "${QUICKQUIP_DEPLOY_SKIP_CHOWN:-0}" != 1 ]; then
                    if ! sudo -n chmod "$orig_mode" "$orig_dir" 2>/dev/null; then
                        step "failed restoring mode $orig_mode on $orig_dir"
                        mode_restored=0
                    fi
                else
                    step "failed restoring mode $orig_mode on $orig_dir"
                    mode_restored=0
                fi
            fi
        done
    fi
    if [ "$Succeeded" = 0 ] && [ "$Changed" = 1 ]; then
        step "restoring shared files and previous release: ${Prev:-none}"
        shared_state restore "$Root" "$Backup" || restored=0
        if [ "$Activated" = 1 ]; then
            set_link current "$Prev" || restored=0
        else
            set_link current "$OriginalCurrent" || restored=0
        fi
        set_link previous "$PrevPrevious" || restored=0
        if [ "$Activated" = 1 ]; then
            if [ -n "$Prev" ]; then
                if ! verify_release "$Prev" || ! up "$Prev" || ! health "$Prev"; then restored=0; fi
            else
                step "no previous release exists; manual recovery required"
                restored=0
            fi
        fi
        if [ "$restored" = 1 ]; then
            if [ "$mode_restored" = 1 ]; then
                step "RECOVERY SUCCEEDED; requested action failed"
            fi
        else
            step "RECOVERY FAILED; containers may be unavailable; preserve $Incoming"
            exit 2
        fi
    fi
    if [ "$Succeeded" = 0 ] && [ "$ServicesStopped" = 1 ] && [ "$Activated" = 0 ] && [ -n "$Prev" ]; then
        up "$Prev" && health "$Prev" || { step "RECOVERY FAILED: previous services unavailable"; exit 2; }
    fi
    if [ "$Succeeded" = 0 ] && [ "$mode_restored" = 0 ]; then
        step "RECOVERY FAILED: could not restore pre-existing directory permissions; preserve $Incoming"
        exit 2
    fi
    if [ "$Succeeded" = 0 ] && [ -n "$SyncOperation" ] && [ -n "$Prev" ]; then
        sync_rpc "$Prev" recovery-verified --operation "$SyncOperation" || { step "CONFIG RECOVERY UNVERIFIED"; exit 2; }
    fi
    if [ "$Succeeded" = 1 ] && [ "$Confirmed" = 0 ]; then
        step "release committed; configuration confirmation pending; retain $Incoming"
        exit 1
    fi
    # Recovery material is retained until confirmation or verified restoration.
    if [ "$SharedSudo" = 1 ]; then
        sudo -n rm -rf "$Backup" || step "cleanup pending: $Backup"
    fi
    rm -rf "$Incoming" || step "cleanup pending: $Incoming"
    exit "$code"
}
trap finish EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

if [ "$Action" = status ]; then
    step "current: $(release_id current); previous: $(release_id previous)"
    Current="$(release_id current)"
    if [ -n "$Current" ]; then
        compose "$Current" ps -a
    elif [ -f "$Root/prod/docker-compose.yml" ]; then
        docker compose --env-file "$Root/.env" -f "$Root/prod/docker-compose.yml" ps -a
    fi
    exit 0
fi
exec 9>"$Root/.deploy/lock"
flock -n 9 || fail "another deployment is active; retry after it finishes"
mkdir -p "$Root/releases"
Prev="$(release_id current)"
OriginalCurrent="$Prev"
PrevPrevious="$(release_id previous)"
if [ "$Action" = recover ]; then
    Saved="$("$Python" "$StateTool" read-transaction "$Root" "$Id")" || fail "recovery journal unavailable"
    mapfile -t Fields <<<"$Saved"
    RecordedSyncOp="${Fields[6]}"
    [ "$RecordedSyncOp" = "_" ] && RecordedSyncOp=""
    [ "$RecordedSyncOp" = "$SyncOperation" ] || fail "recovery operation mismatch"
    Prev=${Fields[0]#_}
    PrevPrevious=${Fields[1]#_}
    OriginalCurrent=${Fields[2]#_}
    Current="$(release_id current)"
    [[ "$Current" = "$Id" || "$Current" = "$Prev" ]] || fail "another release replaced the interrupted operation"
    Changed=${Fields[3]}
    SharedSudo=${Fields[7]}
    TightenedDirModes=()
    if [ "${#Fields[@]}" -ge 9 ] && [ -n "${Fields[8]}" ] && [ "${Fields[8]}" != "_" ]; then
        IFS="," read -r -a TightenedDirModes <<<"${Fields[8]}"
    fi
    Activated=0
    [ "$Current" != "$Id" ] || Activated=1
    ServicesStopped=1
    RecoveryReady=1
    step "recovering interrupted deployment $Id"
    exit 1
fi
record_transaction
if [ -n "$SyncOperation" ]; then
    sync_rpc "$Prev" bind-deployment --operation "$SyncOperation" --release "$Id" || fail "configuration deployment binding failed"
fi

if [ "$Action" = rollback ]; then
    Target="${Target:-$PrevPrevious}"
    [[ "$Target" =~ ^[0-9]{8}-[0-9]{6}(-[a-f0-9]{12})?(-baseline)?$ ]] || fail "no valid previous release"
    [ "$Target" != "$Prev" ] || fail "target is already current"
    verify_release "$Prev" || fail "current release cannot be used for recovery"
    verify_release "$Target" || fail "rollback target or image missing"
    if [ -f "$Root/config/managed/config.db" ] && [ ! -f "$Root/releases/$Target/src/quickquip/configuration/paths.py" ]; then
        fail "restore the storage migration backup before rolling back to this release"
    fi
    compose "$Prev" run --rm --no-deps web-admin python -c \
        'from pathlib import Path; import sys; sys.exit(1 if Path("/app/data/config-sync/maintenance.json").exists() else 0)' \
        || fail "finish configuration synchronization before rollback"
    if [ -f "$Root/releases/$Target/src/quickquip/config_sync/rpc.py" ]; then
        printf '{"source":"published"}' | compose "$Target" run --rm --no-deps -T web-admin \
            python -m quickquip.config_sync.rpc read >/dev/null || fail "rollback configuration incompatible"
    fi
    RollbackVersion=""
    if [ -f "$Root/releases/$Target/pyproject.toml" ]; then
        RollbackVersion="$(sed -n 's/^version = "\(.*\)"$/\1/p' "$Root/releases/$Target/pyproject.toml" | head -1)"
    fi
    RollbackVersion="${RollbackVersion:-unknown}"
    # Empty shared snapshot: manual rollback retains the current environment.
    mkdir -p "$Incoming/shared"
    mkdir -m 700 "$Backup"
    printf '[]\n' > "$Backup/index.json"
    ServicesStopped=1
    record_transaction
    compose "$Prev" stop || fail "could not stop current services before rollback"
    Changed=1
    record_transaction
    set_link current "$Target"
    Activated=1
    record_transaction
    SkillLayout="$(compose "$Target" config --format json | "$Python" "$StateTool" skill-layout "$Root")" \
        || fail "rollback Skill mount layout could not be resolved"
    if [ "$SkillLayout" = shared ]; then
        sync_shared_skills "$Target"
    else
        step "rollback target does not use shared skills; shared catalog retained"
    fi
    up "$Target" || fail "rollback startup failed"
    health "$Target" || fail "rollback health failed"
    set_link previous "$Prev"
    record_transaction
    "$Python" "$StateTool" commit "$Root" "$Id"
    Succeeded=1
    Confirmed=1
    step "rollback complete: $Target ($RollbackVersion) (current credentials and data retained)"
    deployment_hook rollback "$RollbackVersion" "$Target"
    exit 0
fi

if [ -f "$Incoming/release.tar.gz" ]; then
    "$Python" "$StateTool" extract "$Incoming/release.tar.gz" "$Incoming/tree"
fi
"$Python" "$StateTool" validate "$Incoming/tree"
if [ "${ENV_SOURCE:-local}" = server ]; then
    [ -f "$Root/.env" ] || fail "server environment unavailable; first deployment requires --env local"
    copy_configuration_assets replace "$Root/.env" "$Incoming/shared/.env"
fi
[ -f "$Incoming/shared/.env" ] || fail "staged environment missing"
if [ "$Action" = migrate ]; then
    [ -z "$Prev" ] || fail "already migrated"
    [ -f "$Root/.env" ] || fail "flat layout .env missing"
    Baseline="$Id-baseline"
    "$Python" "$StateTool" baseline "$Root" "$Root/releases/$Baseline"
    verify_release "$Baseline" || fail "baseline verification failed"
    # Existing containers retain their original bind mounts until first activation.
    Prev="$Baseline"
elif [ -z "$Prev" ] && [ -f "$Root/prod/docker-compose.yml" ]; then
    fail "flat deployment detected; use --migrate first"
fi
[ -z "$Prev" ] || verify_release "$Prev" || fail "previous release lacks a usable image; repair it before deploying"
[ ! -e "$Release" ] || fail "release id already exists"
mkdir -m 700 "$Release"
LinkDest=()
[ -z "$Prev" ] || LinkDest=(--link-dest="$Root/releases/$Prev/")
rsync -ar --chmod=D755,F644 --exclude=__pycache__ --exclude='*.pyc' \
    --exclude='*.egg-info' --exclude='*.dist-info' --exclude='*.pyo' \
    --exclude=.pytest_cache --exclude=.mypy_cache --exclude=.ruff_cache \
    --exclude=/config/ --exclude=/llm_about/ \
    "${LinkDest[@]}" "$Incoming/tree/" "$Release/"
# Copy mutable configuration trees without cross-release hardlinks so edits in release N never mutate N-1.
MutableChmod="D755,F644"
if [ -n "${QUICKQUIP_APP_GID:-}" ] && [ "$(id -g)" = "${QUICKQUIP_APP_GID}" ]; then
    MutableChmod="D775,F664"
fi
for mutable_dir in config llm_about; do
    if [ -d "$Incoming/tree/$mutable_dir" ]; then
        rsync -ar --chmod="$MutableChmod" --exclude=__pycache__ --exclude='*.pyc' \
            --exclude='*.egg-info' --exclude='*.dist-info' --exclude='*.pyo' \
            "$Incoming/tree/$mutable_dir/" "$Release/$mutable_dir/"
    fi
done
chmod 700 "$Release"
mkdir -p "$Release/config/managed"
if [ -n "$SyncOperation" ] && [ "$ConfigSyncProtocol" = 2 ]; then
    sync_rpc "$Prev" stage --operation "$SyncOperation" --release "$Id" || fail "configuration stage failed"
fi
export QUICKQUIP_ENV_FILE="$Incoming/shared/.env"
# Existing Compose files can keep their original build.dockerfile setting.
# Generate this release artifact from the tracked source, including after pull.
if [ -f "$Release/docker/Dockerfile.prod" ]; then
    cp --remove-destination -- "$Release/docker/Dockerfile.prod" "$Release/prod/Dockerfile"
fi
compose "$Id" config --quiet
# Resolved values stay within the private transaction and never enter the release.
compose "$Id" config --format json > "$Incoming/candidate-compose.json"
"$Python" -c 'import json, posixpath, sys
from pathlib import PurePosixPath
data = json.load(sys.stdin)
svc = (data.get("services") or {}).get("web-admin") or {}
env = svc.get("environment")
if isinstance(env, dict):
    raw = env.get("PYTHONPATH")
    if raw is not None:
        if not isinstance(raw, str) or not raw or any(ch in raw for ch in ("\x00", "\r", "\n")):
            sys.exit("invalid candidate web-admin PYTHONPATH")
        for part in raw.split(":"):
            if not part or part != part.strip():
                sys.exit("candidate web-admin PYTHONPATH contains empty or whitespace-padded entry")
            norm = PurePosixPath(posixpath.normpath(part))
            if not norm.is_absolute() or str(norm) == "/":
                sys.exit("candidate web-admin PYTHONPATH entries must be absolute paths")
' < "$Incoming/candidate-compose.json" || fail "candidate web-admin PYTHONPATH validation failed"
if "$Python" -c 'import json,sys; sys.exit("llbot" not in json.load(sys.stdin)["services"])' < "$Incoming/candidate-compose.json"; then
    llbot_image="$(compose_service_image "$Id" llbot)"
    if [ -n "$llbot_image" ] && ! docker image inspect "$llbot_image" >/dev/null 2>&1; then
        pulled=0
        for attempt in 1 2 3; do
            if compose "$Id" pull llbot; then pulled=1; break; fi
            sleep 10
        done
        [ "$pulled" = 1 ] || fail "LLBot pull failed before activation"
    fi
fi
BuildServices=(quickquip)
if compose_service_has_build "$Id" egress-proxy; then
    BuildServices+=(egress-proxy)
fi
compose "$Id" build "${BuildServices[@]}"
# Version identity: deployed pyproject version + the server-side build
# timestamp captured when the image build finishes (e.g.
# 1.15.3-dev.2+build.20260909.065235). It is echoed into the transaction
# log lines below; if you maintain a private ops-trail tool, this is the
# hook point to record "$VersionId" with it.
BuildStamp="$(date +%Y%m%d.%H%M%S)"
VersionId="${DEPLOY_VERSION:-unknown}+build.$BuildStamp"
step "image built: quickquip-app:$Id ($VersionId)"
TargetAppOwner="$(runtime_app_owner "$Id")"
prepare_runtime_dirs "$TargetAppOwner" "$Id"
if [ -n "$SyncOperation" ]; then
    if [ "$ConfigSyncProtocol" != 2 ]; then
        sync_rpc "$Id" stage --operation "$SyncOperation" --release "$Id" || fail "configuration stage failed"
    fi
elif [ -n "$Prev" ] && [ -f "$Release/src/quickquip/config_sync/rpc.py" ]; then
    compose "$Id" run --rm --no-deps web-admin python -m quickquip.config_sync.rpc idle \
        || fail "finish or recover pending configuration synchronization first"
    ServicesStopped=1
    compose "$Prev" stop quickquip web-admin || fail "could not pause configuration writers"
    PreserveImage="$(compose_service_image "$Id" web-admin)"
    PreserveImage="${PreserveImage:-quickquip-app:$Id}"
    PreserveDataArgs=()
    if [ -d "$Root/data" ]; then
        PreserveDataArgs=(-v "$Root/data:/app/data:ro")
    fi
    docker run --rm -i --network none --user 0:0 --entrypoint python \
        -v "$Root/releases/$Prev:/sync-previous:ro" \
        -v "$Release/config:/app/config" \
        -v "$Release/llm_about:/app/llm_about" \
        -v "$Release/src:/app/src:ro" \
        "${PreserveDataArgs[@]}" \
        -e PYTHONPATH=/app/src \
        -e PYTHONDONTWRITEBYTECODE=1 \
        "$PreserveImage" \
        -m quickquip.config_sync.rpc preserve --root /app || fail "server configuration preservation failed"
    if [ -f "$Root/releases/$Prev/docker/searxng/settings.yml" ]; then
        copy_configuration_assets replace "$Root/releases/$Prev/docker/searxng/settings.yml" \
            "$Release/docker/searxng/settings.yml"
    fi
fi
if [ -n "$Prev" ]; then
    preserve_legacy_identity_seeds "$Root/releases/$Prev/llm_about" "$Release/llm_about" "$TargetAppOwner"
fi
if [ "$MigrateStorage" = 1 ] || [ ! -f "$Release/src/quickquip/llm/config_cli.py" ]; then
    align_mutable_release_ownership "$Id" "$TargetAppOwner"
fi
if [ "$MigrateStorage" = 1 ]; then
    ServicesStopped=1
    if [ -n "$Prev" ]; then
        compose "$Prev" stop quickquip web-admin || fail "could not stop storage consumers"
    fi
    compose "$Id" run --rm --no-deps web-admin python -m quickquip.llm.config_cli \
        migrate-storage --services-stopped > "$Incoming/storage-migration.json" \
        || fail "storage migration failed; original storage restored"
    StorageBackup="$("$Python" -c 'import json,sys; r=json.load(open(sys.argv[1])); print(r["backup"] if r.get("changed", False) else "")' "$Incoming/storage-migration.json")"
    step "storage migration complete; local backup retained"
fi
initialize_configuration "$Id"
DurableCode=0
"$Python" "$StateTool" durable "$Release" || DurableCode=$?
if [ "$DurableCode" = 3 ]; then
    sudo -n "$Python" "$StateTool" durable "$Release" || fail "candidate persistence failed"
elif [ "$DurableCode" != 0 ]; then
    fail "candidate persistence failed"
fi
if [ -n "$Prev" ] && [ "$ServicesStopped" = 0 ]; then
    ServicesStopped=1
    record_transaction
    compose "$Prev" stop quickquip web-admin || fail "could not stop previous services before updating shared state"
fi
snapshot_shared
Changed=1
record_transaction
shared_state apply "$Root" "$Incoming" "$Backup"
export QUICKQUIP_ENV_FILE="$Root/.env"
if [ -n "$SyncOperation" ]; then
    if [ "$ConfigSyncProtocol" = 2 ]; then
        sync_rpc "$Id" candidate-commit --operation "$SyncOperation" || fail "offline configuration publication failed"
    else
        sync_rpc "$Id" restart-fence --operation "$SyncOperation" || fail "could not fence previous bot heartbeat"
    fi
fi
Activated=1
record_transaction
set_link current "$Id"
# Must run before any compose up; see sync_shared_skills.
sync_shared_skills "$Id"
cleanup_root_socket_volumes "$Id" "$TargetAppOwner"
up "$Id" || fail "deployment startup failed"
if [ "${SKIP_HEALTH:-0}" = 1 ]; then
    step "health explicitly skipped; release is UNVERIFIED"
else
    health "$Id" || fail "deployment health failed"
fi
if [ -n "$SyncOperation" ]; then
    [ "${SKIP_HEALTH:-0}" = 0 ] || fail "synchronization requires health verification"
    if [ "$ConfigSyncProtocol" != 2 ]; then
        sync_rpc "$Id" candidate-commit --operation "$SyncOperation" || fail "configuration commit failed"
    fi
    sync_rpc "$Id" wait --operation "$SyncOperation" || fail "configuration application failed"
fi
set_link previous "$Prev"
"$Python" "$StateTool" commit "$Root" "$Id"
Succeeded=1
if [ -n "$SyncOperation" ] && [ "$ConfigSyncProtocol" = 2 ]; then
    sync_rpc "$Id" confirm --operation "$SyncOperation" || fail "release committed; configuration confirmation pending"
fi
Confirmed=1
step "release complete: $Id ($VersionId)"
deployment_hook "$Action" "$VersionId" "$Id"
# Only collect completed deployments; never remove current, previous or baselines.
touch "$Release/.complete" || step "cleanup pending: completion marker $Release"
CurrentRelease="$(release_id current)"
PreviousRelease="$(release_id previous)"
ValidReleases=()
while IFS= read -r -d '' marker; do
    rel_dir="${marker%/.complete}"
    stale="${rel_dir##*/}"
    [[ "$stale" =~ ^[0-9]{8}-[0-9]{6}-[a-f0-9]{12}$ ]] || continue
    target="$Root/releases/$stale"
    [ "$rel_dir" = "$target" ] && [ -d "$target" ] && [ ! -L "$target" ] || continue
    ValidReleases+=("$stale")
done < <(find "$Root/releases" -mindepth 2 -maxdepth 2 -name .complete -print0)
count=0
if [ "${#ValidReleases[@]}" -gt 0 ]; then
    while IFS= read -r -d '' stale; do
        count=$((count + 1))
        [ "$count" -gt "$Keep" ] || continue
        [ "$stale" != "$Id" ] && [ "$stale" != "$Prev" ] \
            && [ "$stale" != "$CurrentRelease" ] && [ "$stale" != "$PreviousRelease" ] || continue
        target="$Root/releases/$stale"
        [ -d "$target" ] && [ ! -L "$target" ] || continue
        rm -rf -- "$target" \
            || sudo -n rm -rf -- "$target" \
            || { step "cleanup pending: $target"; continue; }
        docker rmi "quickquip-app:$stale" "quickquip-egress-proxy:$stale" >/dev/null 2>&1 || true
    done < <(printf '%s\0' "${ValidReleases[@]}" | LC_ALL=C sort -zr)
fi
