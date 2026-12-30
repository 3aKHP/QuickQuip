#!/usr/bin/env python3
"""QuickQuip host metrics collector, intended for cron on the Docker host.

Collects optional host data for the host-healthcheck Skill: process count,
full disk usage and temperatures when sensors exist. Each run atomically
writes <root>/data/host_metrics/host_metrics.json, which the quickquip
container reads through its data/ bind mount while keeping <root>/data/
free of host group-write permissions.

Install (crontab -e on the host):

    * * * * * /usr/bin/python3 /opt/QuickQuip/scripts/ops/host_metrics_collector.py

QUICKQUIP_ROOT defaults to /opt/QuickQuip (the deployment root whose data/ is
bind-mounted into the container); set it as a crontab environment line when the
deployment root differs. Append a shell redirect to keep a log if wanted.
Pure Python 3 standard library.
"""
from __future__ import annotations

import errno
import json
import os
import secrets
import stat
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = "quickquip.host-metrics/1"
DEPLOY_ROOT = Path(os.environ.get("QUICKQUIP_ROOT", "/opt/QuickQuip"))
OUTPUT_REL_PARTS = ("data", "host_metrics")
OUTPUT_NAME = "host_metrics.json"
OUTPUT = DEPLOY_ROOT.joinpath(*OUTPUT_REL_PARTS, OUTPUT_NAME)

PSEUDO_FS_TYPES = {
    "autofs",
    "bpf",
    "cgroup",
    "cgroup2",
    "configfs",
    "debugfs",
    "devpts",
    "devtmpfs",
    "efivarfs",
    "fusectl",
    "hugetlbfs",
    "mqueue",
    "nsfs",
    "overlay",
    "proc",
    "pstore",
    "ramfs",
    "securityfs",
    "squashfs",
    "sysfs",
    "tmpfs",
    "tracefs",
}


def collect_processes() -> int | None:
    try:
        return sum(1 for entry in os.listdir("/proc") if entry.isdigit())
    except OSError:
        return None


def collect_disks() -> list[dict]:
    try:
        lines = Path("/proc/mounts").read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    disks = []
    seen_devices = set()
    for line in lines:
        fields = line.split()
        if len(fields) < 3 or fields[2] in PSEUDO_FS_TYPES:
            continue
        device, mount_point = fields[0], fields[1].replace("\\040", " ")
        if not device.startswith("/"):
            continue
        try:
            st_dev = os.stat(mount_point).st_dev
            usage = os.statvfs(mount_point)
        except OSError:
            continue
        if st_dev in seen_devices:
            continue
        seen_devices.add(st_dev)
        block_size = usage.f_frsize or usage.f_bsize
        total = usage.f_blocks * block_size
        used = total - usage.f_bfree * block_size
        available = usage.f_bavail * block_size
        disks.append(
            {
                "mount": mount_point,
                "filesystem": device,
                "total_bytes": total,
                "used_bytes": used,
                "available_bytes": available,
                "used_percent": round(used / total * 100, 1) if total else None,
            }
        )
    return disks


def collect_temperatures() -> list[dict]:
    temperatures = []
    for zone in sorted(Path("/sys/class/thermal").glob("thermal_zone*")):
        try:
            raw = (zone / "temp").read_text(encoding="utf-8").strip()
        except OSError:
            continue
        try:
            label = (zone / "type").read_text(encoding="utf-8").strip()
        except OSError:
            label = zone.name
        try:
            millidegree = int(raw)
        except ValueError:
            continue
        temperatures.append({"zone": label, "celsius": round(millidegree / 1000, 1)})
    return temperatures


def _open_output_dir_fd() -> int:
    try:
        current_fd = os.open(
            DEPLOY_ROOT, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        )
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise ValueError("host metrics root must be a real directory") from exc
        raise
    try:
        for part in OUTPUT_REL_PARTS:
            try:
                next_fd = os.open(
                    part,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                    dir_fd=current_fd,
                )
            except FileNotFoundError:
                os.mkdir(part, 0o755, dir_fd=current_fd)
                next_fd = os.open(
                    part,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                    dir_fd=current_fd,
                )
                try:
                    if hasattr(os, "fchmod"):
                        os.fchmod(next_fd, 0o755)
                    os.fsync(current_fd)
                except BaseException:
                    os.close(next_fd)
                    raise
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise ValueError(
                        "host metrics output path must not traverse symlinks"
                    ) from exc
                raise
            os.close(current_fd)
            current_fd = next_fd
        return current_fd
    except BaseException:
        try:
            os.close(current_fd)
        except OSError:
            pass
        raise


def main() -> int:
    now = time.time()
    payload = {
        "schema": SCHEMA,
        "collected_at": datetime.fromtimestamp(now, tz=timezone.utc).isoformat(
            timespec="seconds"
        ),
        "collected_at_epoch": round(now, 3),
    }
    processes = collect_processes()
    if processes is not None:
        payload["processes"] = processes
    disks = collect_disks()
    if disks:
        payload["disks"] = disks
    temperatures = collect_temperatures()
    if temperatures:
        payload["temperatures"] = temperatures
    content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    if (
        os.name != "nt"
        and hasattr(os, "O_NOFOLLOW")
        and hasattr(os, "O_DIRECTORY")
        and os.open in os.supports_dir_fd
        and os.mkdir in os.supports_dir_fd
        and os.unlink in os.supports_dir_fd
        and os.stat in os.supports_dir_fd
    ):
        parent_fd = _open_output_dir_fd()
        temp_name = None
        try:
            try:
                existing = os.stat(OUTPUT_NAME, dir_fd=parent_fd, follow_symlinks=False)
                if stat.S_ISLNK(existing.st_mode):
                    raise ValueError("host metrics output must not be a symlink")
            except FileNotFoundError:
                pass
            for _ in range(16):
                candidate = f".host_metrics.{secrets.token_hex(8)}"
                try:
                    fd = os.open(
                        candidate,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                        0o644,
                        dir_fd=parent_fd,
                    )
                    temp_name = candidate
                    break
                except FileExistsError:
                    continue
            if temp_name is None:
                raise OSError("failed to allocate unique temporary file")
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
                if hasattr(os, "fchmod"):
                    os.fchmod(handle.fileno(), 0o644)
            os.replace(temp_name, OUTPUT_NAME, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            temp_name = None
            os.fsync(parent_fd)
        finally:
            if temp_name is not None:
                try:
                    os.unlink(temp_name, dir_fd=parent_fd)
                except OSError:
                    pass
            os.close(parent_fd)
        return 0
    if (
        DEPLOY_ROOT.is_symlink()
        or (DEPLOY_ROOT / "data").is_symlink()
        or OUTPUT.parent.is_symlink()
        or OUTPUT.is_symlink()
    ):
        raise ValueError("host metrics output must not be a symlink")
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".host_metrics.", dir=OUTPUT.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o644)
        os.replace(temporary, OUTPUT)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
