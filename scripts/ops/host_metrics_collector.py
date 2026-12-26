#!/usr/bin/env python3
"""QuickQuip host metrics collector, intended for cron on the Docker host.

Collects optional host data for the host-healthcheck Skill: process count,
full disk usage and temperatures when sensors exist. Each run atomically
writes <root>/data/host_metrics.json, which the quickquip container reads
through its data/ bind mount.

Install (crontab -e on the host):

    * * * * * /usr/bin/python3 /opt/QuickQuip/scripts/ops/host_metrics_collector.py

QUICKQUIP_ROOT defaults to /opt/QuickQuip (the deployment root whose data/ is
bind-mounted into the container); set it as a crontab environment line when the
deployment root differs. Append a shell redirect to keep a log if wanted.
Pure Python 3 standard library.
"""
from __future__ import annotations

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
OUTPUT = DEPLOY_ROOT / "data" / "host_metrics.json"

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
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    if (
        os.name != "nt"
        and hasattr(os, "O_NOFOLLOW")
        and hasattr(os, "O_DIRECTORY")
        and os.open in os.supports_dir_fd
        and os.unlink in os.supports_dir_fd
        and os.stat in os.supports_dir_fd
    ):
        parent_fd = os.open(OUTPUT.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        temp_name = None
        try:
            try:
                existing = os.stat(OUTPUT.name, dir_fd=parent_fd, follow_symlinks=False)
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
            os.replace(temp_name, OUTPUT.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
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
    if OUTPUT.parent.is_symlink() or OUTPUT.is_symlink():
        raise ValueError("host metrics output must not be a symlink")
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
