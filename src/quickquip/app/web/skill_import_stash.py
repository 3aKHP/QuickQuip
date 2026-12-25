"""Skill 导入 stash：inspect 载荷落盘、TTL 与容量治理、原子消费与清理。

两阶段安装的中间态载体：inspect 把归一化后的载荷原子落到
``<stash_dir>/<token>/tree/`` 并写 ``meta.json``（kind/source_url/
created_at/candidates_manifest）；confirm 通过 ``claim_stash`` 原子改名
消费 token，成功后删除，冲突/可重试校验失败时原位恢复。token 目录
TTL 30 分钟，配额受 ``MAX_STASH_COUNT`` 与 ``MAX_STASH_TOTAL_BYTES``
约束；目录操作统一受 ``.stash.lock`` 串行化。本模块刻意不认识
``skill_import.IngestEntry``（避免环形依赖），条目按 ``path``/``data``
属性协议读写。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Protocol

from fastapi import HTTPException
from filelock import FileLock

from quickquip.llm.skills.catalog import SKILL_FILE_NAME, assert_safe_relative_path
from quickquip.llm.skills.parser import parse_skill_bytes

STASH_TTL_SECONDS = 30 * 60
MAX_STASH_COUNT = 16
MAX_STASH_TOTAL_BYTES = 128 * 1024 * 1024

_LOCK_NAME = ".stash.lock"
_TMP_PREFIX = ".tmp-"
_CLAIMING_PREFIX = ".claiming-"
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]+$")


class StashEntryLike(Protocol):
    """stash 读写条目的最小结构（``skill_import.IngestEntry`` 天然满足）。"""

    path: str
    data: bytes


def _stash_lock(base: Path) -> FileLock:
    return FileLock(str(base / _LOCK_NAME))


def _read_meta(stash_dir: Path) -> dict[str, Any]:
    meta_path = stash_dir / "meta.json"
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _stash_created(stash_dir: Path) -> float:
    meta = _read_meta(stash_dir)
    created = meta.get("created_at")
    if isinstance(created, (int, float)):
        return float(created)
    try:
        return stash_dir.stat().st_mtime
    except OSError:
        return 0.0


def _dir_size_bytes(path: Path) -> int:
    total = 0
    for directory, dirnames, filenames in os.walk(path, followlinks=False):
        dirnames.sort()
        for filename in sorted(filenames):
            full = Path(directory) / filename
            try:
                if not full.is_symlink() and full.is_file():
                    total += full.stat().st_size
            except OSError:
                continue
    return total


def compute_candidate_sha256(entries: Iterable[tuple[str, bytes]], root: str) -> str:
    """对指定候选根下按相对路径排序的 ``(path, data)`` 计算长度前缀 SHA-256。"""
    prefix = f"{root}/" if root else ""
    members = sorted(
        (path, data)
        for path, data in entries
        if path.startswith(prefix)
    )
    digest = hashlib.sha256()
    for path, data in members:
        encoded_path = path.encode("utf-8")
        digest.update(len(encoded_path).to_bytes(4, "big"))
        digest.update(encoded_path)
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    return digest.hexdigest()


def build_candidates_manifest(
    entries: Iterable[tuple[str, bytes]],
) -> dict[str, dict[str, str | None]]:
    """从载荷条目构建 ``{root: {"name": name, "sha256": hex}}`` 完整性清单。"""
    entry_list = list(entries)
    roots = sorted({
        path[: -len(SKILL_FILE_NAME)].rstrip("/")
        for path, _ in entry_list
        if path == SKILL_FILE_NAME or path.endswith(f"/{SKILL_FILE_NAME}")
    })
    manifest: dict[str, dict[str, str | None]] = {}
    for root in roots:
        prefix = f"{root}/" if root else ""
        skill_data = next(
            (data for path, data in entry_list if path == f"{prefix}{SKILL_FILE_NAME}"),
            None,
        )
        name: str | None = None
        if skill_data is not None:
            parsed = parse_skill_bytes(skill_data)
            if parsed.ok and parsed.metadata is not None:
                name = parsed.metadata.name
        manifest[root] = {
            "name": name,
            "sha256": compute_candidate_sha256(entry_list, root),
        }
    return manifest


def _cleanup_stash_unlocked(base: Path, *, now: float | None = None) -> None:
    if not base.is_dir():
        return
    cutoff = (now if now is not None else time.time()) - STASH_TTL_SECONDS
    try:
        children = list(base.iterdir())
    except OSError:
        return
    for child in children:
        if not child.is_dir():
            continue
        if child.name.startswith((_TMP_PREFIX, _CLAIMING_PREFIX)):
            try:
                stale = child.stat().st_mtime < cutoff
            except OSError:
                continue
            if stale:
                shutil.rmtree(child, ignore_errors=True)
            continue
        if not _TOKEN_RE.fullmatch(child.name):
            continue
        if _stash_created(child) < cutoff:
            shutil.rmtree(child, ignore_errors=True)


def cleanup_stash(base: Path, *, now: float | None = None) -> None:
    """惰性清理过期 stash 与陈旧临时/认领目录（TTL 30 分钟）。"""
    if not base.is_dir():
        return
    with _stash_lock(base):
        _cleanup_stash_unlocked(base, now=now)


def _evict_for_capacity(base: Path, incoming_bytes: int, *, now: float) -> None:
    if incoming_bytes > MAX_STASH_TOTAL_BYTES:
        raise HTTPException(status_code=507, detail="import stash capacity exceeded")
    active: list[tuple[float, str, Path, int]] = []
    claiming_count = 0
    claiming_bytes = 0
    try:
        children = list(base.iterdir())
    except OSError:
        children = []
    for child in children:
        if not child.is_dir():
            continue
        if child.name.startswith(_CLAIMING_PREFIX):
            claiming_count += 1
            claiming_bytes += _dir_size_bytes(child)
            continue
        if not _TOKEN_RE.fullmatch(child.name):
            continue
        active.append((_stash_created(child), child.name, child, _dir_size_bytes(child)))
    active.sort(key=lambda item: (item[0], item[1]))
    total_bytes = claiming_bytes + sum(item[3] for item in active)
    while active and (
        len(active) + claiming_count >= MAX_STASH_COUNT
        or total_bytes + incoming_bytes > MAX_STASH_TOTAL_BYTES
    ):
        _, _, victim, victim_bytes = active.pop(0)
        shutil.rmtree(victim, ignore_errors=True)
        total_bytes -= victim_bytes
    if (
        len(active) + claiming_count >= MAX_STASH_COUNT
        or total_bytes + incoming_bytes > MAX_STASH_TOTAL_BYTES
    ):
        raise HTTPException(status_code=507, detail="import stash capacity exceeded")


def stash_payload(
    base: Path,
    entries: Iterable[StashEntryLike],
    *,
    kind: str,
    source_url: str = "",
    candidates_manifest: dict[str, dict[str, str | None]] | None = None,
) -> str:
    """把原始载荷原子落到 ``<base>/<token>/tree/`` 并写 meta.json，返回 token。"""
    entry_list = list(entries)
    incoming_bytes = sum(len(entry.data) for entry in entry_list)
    if incoming_bytes > MAX_STASH_TOTAL_BYTES:
        raise HTTPException(status_code=507, detail="import stash capacity exceeded")
    if candidates_manifest is None:
        candidates_manifest = build_candidates_manifest(
            (entry.path, entry.data) for entry in entry_list
        )
    base.mkdir(parents=True, exist_ok=True)
    with _stash_lock(base):
        now = time.time()
        _cleanup_stash_unlocked(base, now=now)
        _evict_for_capacity(base, incoming_bytes, now=now)
        token = secrets.token_urlsafe(16)
        while os.path.lexists(base / token):
            token = secrets.token_urlsafe(16)
        tmp_dir = base / f"{_TMP_PREFIX}{secrets.token_hex(8)}"
        tree = tmp_dir / "tree"
        try:
            tree.mkdir(parents=True)
            for entry in entry_list:
                # 摄取侧已逐项校验；落盘前复检防回归。
                assert_safe_relative_path(entry.path)
                target = tree.joinpath(*entry.path.split("/"))
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(entry.data)
            meta = {
                "kind": kind,
                "source_url": source_url,
                "created_at": now,
                "candidates_manifest": candidates_manifest,
            }
            (tmp_dir / "meta.json").write_text(
                json.dumps(meta, ensure_ascii=False), encoding="utf-8"
            )
            os.rename(tmp_dir, base / token)
        except Exception:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise
    return token


def read_stash_entries_from_dir(stash_dir: Path) -> list[tuple[str, bytes]]:
    """从指定的 stash 目录（含 ``.claiming-*`` 暂存态）读取全部载荷文件。"""
    tree = stash_dir / "tree"
    if not tree.is_dir():
        return []
    entries: list[tuple[str, bytes]] = []
    for directory, dirnames, filenames in os.walk(tree):
        dirnames.sort()
        for filename in sorted(filenames):
            absolute = Path(directory) / filename
            entries.append((absolute.relative_to(tree).as_posix(), absolute.read_bytes()))
    return entries


def claim_stash(base: Path, token: str) -> tuple[Path, dict[str, Any]]:
    """原子认领一个 stash 会话，将其改名至 ``.claiming-*`` 以防并发双装。"""
    if not _TOKEN_RE.fullmatch(token):
        raise HTTPException(status_code=404, detail="import session not found or expired")
    if not base.is_dir():
        raise HTTPException(status_code=404, detail="import session not found or expired")
    with _stash_lock(base):
        _cleanup_stash_unlocked(base)
        stash_dir = base / token
        if not stash_dir.is_dir():
            claiming_prefix = f"{_CLAIMING_PREFIX}{token}-"
            try:
                in_flight = any(
                    child.is_dir() and child.name.startswith(claiming_prefix)
                    for child in base.iterdir()
                )
            except OSError:
                in_flight = False
            if in_flight:
                raise HTTPException(
                    status_code=409,
                    detail="import session is already being installed",
                )
            raise HTTPException(status_code=404, detail="import session not found or expired")
        if time.time() - _stash_created(stash_dir) > STASH_TTL_SECONDS:
            shutil.rmtree(stash_dir, ignore_errors=True)
            raise HTTPException(status_code=404, detail="import session expired")
        meta = _read_meta(stash_dir)
        claimed = base / f"{_CLAIMING_PREFIX}{token}-{secrets.token_hex(6)}"
        try:
            os.rename(stash_dir, claimed)
        except FileNotFoundError:
            raise HTTPException(
                status_code=404, detail="import session not found or expired"
            ) from None
        return claimed, meta


def release_claimed_stash(
    base: Path, token: str, claimed_dir: Path, *, restore: bool
) -> None:
    """结束一次 stash 认领：成功或不可重试时删除；可重试失败时原位恢复。"""
    if not restore:
        shutil.rmtree(claimed_dir, ignore_errors=True)
        return
    if not _TOKEN_RE.fullmatch(token):
        shutil.rmtree(claimed_dir, ignore_errors=True)
        return
    base.mkdir(parents=True, exist_ok=True)
    with _stash_lock(base):
        target = base / token
        if not os.path.lexists(target) and claimed_dir.is_dir():
            try:
                os.rename(claimed_dir, target)
            except OSError:
                shutil.rmtree(claimed_dir, ignore_errors=True)
        else:
            shutil.rmtree(claimed_dir, ignore_errors=True)


def load_stash_entries(base: Path, token: str) -> list[tuple[str, bytes]]:
    """取回 stash 载荷（``(相对路径, 字节)`` 列表）；token 形态非法、
    不存在或过期一律 404。"""
    if not _TOKEN_RE.fullmatch(token):
        raise HTTPException(status_code=404, detail="import session not found or expired")
    if not base.is_dir():
        raise HTTPException(status_code=404, detail="import session not found or expired")
    with _stash_lock(base):
        stash_dir = base / token
        if not stash_dir.is_dir():
            raise HTTPException(status_code=404, detail="import session not found or expired")
        if time.time() - _stash_created(stash_dir) > STASH_TTL_SECONDS:
            shutil.rmtree(stash_dir, ignore_errors=True)
            raise HTTPException(status_code=404, detail="import session expired")
        return read_stash_entries_from_dir(stash_dir)


def drop_stash(base: Path, token: str) -> None:
    if not _TOKEN_RE.fullmatch(token) or not base.is_dir():
        return
    with _stash_lock(base):
        shutil.rmtree(base / token, ignore_errors=True)
