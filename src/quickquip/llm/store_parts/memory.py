"""MemoryStoreMixin：长期记忆的增删改查 + 分词搜索。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import closing
import json
import sqlite3
import time
from typing import Any

from quickquip.common.record_content import plain, project, render, validate, references
from quickquip.common.record_storage import save_parts
from quickquip.common.record_search import RecordQuery

from quickquip.llm.store_parts._base import _utc_now
from quickquip.llm.store_parts.auto_dream import (
    decode_evidence_refs,
    encode_evidence_refs,
    single_line_truncate,
    sync_archive_uuid_in_tx,
    tombstone_sha256,
)
from quickquip.llm.memory_content import metadata, rank


class MemoryConflict(ValueError):
    """条目已被其他写入修改或删除，需要重新读取版本。"""


class AutoDreamFenceError(RuntimeError):
    """auto-dream 写事务围栏失效（archive_uuid 变更或 cleared_before_archive_id 推进）。"""


class AutoDreamMemoryTxError(ValueError):
    """auto-dream 记忆域原子写事务的受控业务拒收错误。"""

    def __init__(
        self, code: str, message: str, *, actual_version: int | None = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.actual_version = actual_version


def _check_auto_dream_fence_tx(
    conn: sqlite3.Connection,
    group_id: str,
    *,
    initial_archive_uuid: str,
    initial_cleared_before_archive_id: int,
    read_disk_archive_uuid: Callable[[], str] | None,
) -> int:
    """Verify ``archive_uuid`` and ``cleared_before_archive_id`` inside ``BEGIN IMMEDIATE``."""
    state_row = conn.execute(
        "SELECT archive_uuid, cleared_before_archive_id "
        "FROM auto_dream_state WHERE group_id = ?",
        (group_id,),
    ).fetchone()
    state_uuid = str(state_row["archive_uuid"] or "").strip() if state_row is not None else ""
    state_cleared = (
        int(state_row["cleared_before_archive_id"] or 0) if state_row is not None else 0
    )
    if initial_archive_uuid and state_uuid != initial_archive_uuid:
        raise AutoDreamFenceError("auto_dream_archive_uuid_changed")
    if state_cleared != int(initial_cleared_before_archive_id or 0):
        raise AutoDreamFenceError("auto_dream_cleared_watermark_advanced")
    if read_disk_archive_uuid is not None:
        disk_uuid = str(read_disk_archive_uuid() or "").strip()
        if initial_archive_uuid and disk_uuid != initial_archive_uuid:
            raise AutoDreamFenceError("auto_dream_disk_archive_uuid_changed")
    return state_cleared


def _is_group_scope(group_id: int | str) -> bool:
    return not str(group_id).strip().startswith("private:")


def merge_memory_evidence_refs(
    existing_refs: Sequence[str],
    incoming_refs: Sequence[str] | None,
    incoming_source_message_id: str | None,
    *,
    replace: bool = False,
) -> tuple[str | None, list[str]]:
    """Merge evidence refs and enforce non-empty ``source_message_id`` coverage invariant."""
    merged: list[str] = []
    seen: set[str] = set()

    def _add(raw: object) -> None:
        val = str(raw or "").strip()
        if val and val not in seen:
            seen.add(val)
            merged.append(val)

    if not replace:
        for item in existing_refs:
            _add(item)
    if incoming_refs is not None:
        for item in incoming_refs:
            _add(item)
    incoming_src = str(incoming_source_message_id or "").strip()
    if incoming_src:
        _add(incoming_src)

    if incoming_src:
        effective_src: str | None = incoming_src
    elif merged:
        effective_src = merged[0]
    else:
        effective_src = incoming_source_message_id
    return effective_src, merged


_merge_evidence_refs = merge_memory_evidence_refs


def _insert_tombstone_tx(
    conn: sqlite3.Connection,
    *,
    group_id: str,
    row: sqlite3.Row,
    deleted_by: str,
    ttl_days: int,
    now: float,
) -> None:
    content = str(row["content"] or "")
    sha = tombstone_sha256(content)
    title_hint = single_line_truncate(str(row["title"] or ""), 64)
    summary_hint = single_line_truncate(str(row["description"] or content), 80)
    expires_at = now + max(1, int(ttl_days)) * 86400.0
    conn.execute(
        """
        INSERT INTO memory_tombstones (
            group_id, content_sha256, title_hint, summary_hint,
            deleted_by, source_memory_id, created_at, expires_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            group_id,
            sha,
            title_hint,
            summary_hint,
            str(deleted_by or ""),
            int(row["id"]),
            now,
            expires_at,
        ),
    )


def _matches_entry(row, matcher, keyword):
    return (matcher.matches(dict(row), include_owner=True)
            or bool(keyword and keyword.casefold() in
                    (row['title'] + ' ' + row['description']).casefold()))


class MemoryStoreMixin:
    """记忆存储域。依赖 _StoreBase 的 _connect / _unavailable / _safe_load_tags。"""

    def add_memory(
        self,
        group_id: int | str,
        content: str,
        *,
        scope: str = "group",
        user_id: int | str | None = None,
        tags: list[str] | None = None,
        source: str = "manual",
        confidence: float = 1.0,
        content_parts: dict | None = None,
        title: str | None = None,
        description: str | None = None,
        source_role: str = "unknown",
        max_items: int = 1000,
        source_user_id: str | None = None,
        source_message_id: str | None = None,
        writer: str = "command",
        owner_user_id: str = "",
        origin_role: str | None = None,
        origin_group_id: str = "",
        max_items_per_owner: int | None = None,
        evidence_refs: Sequence[str] | None = None,
        clear_tombstone: bool = False,
    ) -> int:
        if self._unavailable:
            raise RuntimeError("LLM存储 数据库不可用")
        body = validate(content_parts) if content_parts is not None else plain(content)
        if content_parts is not None:
            content = render(body)
        if scope != "group":
            raise ValueError("记忆按群或私聊保存，不支持成员限定范围")
        title, description = metadata(content, title, description)
        effective_owner = str(owner_user_id or "")
        effective_origin_role = str(source_role if origin_role is None else origin_role)
        effective_origin_group = str(origin_group_id or group_id)
        effective_src_mid, normalized_refs = _merge_evidence_refs(
            (), evidence_refs, source_message_id
        )
        refs_json = encode_evidence_refs(normalized_refs)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            count = conn.execute("SELECT count(*) FROM memories WHERE group_id=?",
                                 (str(group_id),)).fetchone()[0]
            if count >= max_items:
                raise ValueError(f"记忆容量已满：{count}/{max_items}，请覆写或删除已有条目")
            if max_items_per_owner is not None and effective_owner:
                owner_count = conn.execute(
                    "SELECT count(*) FROM memories WHERE group_id=? AND owner_user_id=?",
                    (str(group_id), effective_owner),
                ).fetchone()[0]
                if owner_count >= max_items_per_owner:
                    raise ValueError(
                        f"你在当前群写入的记忆已达上限：{owner_count}/{max_items_per_owner}，"
                        "请覆写或删除已有条目"
                    )
            cursor = conn.execute(
                "\n"
                "                INSERT INTO memories (group_id, user_id, scope, content, "
                "tags_json, source, confidence, created_at, updated_at)\n"
                "                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)\n"
                "                ",
                (
                    str(group_id),
                    None if user_id is None else str(user_id),
                    scope,
                    content,
                    json.dumps(tags or [], ensure_ascii=False),
                    source,
                    confidence,
                    _utc_now(),
                    _utc_now(),
                ),
            )
            conn.execute(
                "UPDATE memories SET title=?, description=?, source_role=?, "
                "source_user_id=?, source_message_id=?, writer=?, "
                "owner_user_id=?, origin_role=?, origin_group_id=?, "
                "evidence_refs_json=? WHERE id=?",
                (
                    title,
                    description,
                    source_role,
                    source_user_id,
                    effective_src_mid,
                    writer,
                    effective_owner,
                    effective_origin_role,
                    effective_origin_group,
                    refs_json,
                    cursor.lastrowid,
                ),
            )
            save_parts(conn, "memories", int(cursor.lastrowid), group_id, body)
            if clear_tombstone and _is_group_scope(group_id):
                conn.execute(
                    "DELETE FROM memory_tombstones WHERE group_id = ? AND content_sha256 = ?",
                    (str(group_id), tombstone_sha256(content)),
                )
            return int(cursor.lastrowid)

    def list_memories(
        self,
        group_id: int | str,
        *,
        limit: int | None = 10,
        keyword: str | None = None,
        offset: int = 0,
    ) -> list[dict[str, object]]:
        if self._unavailable:
            raise RuntimeError("LLM存储 数据库不可用")
        if limit is not None and limit <= 0:
            return []
        snapshot = self.identity_repository.snapshot(group_id)
        matcher = RecordQuery(keyword, snapshot)
        with self._connect() as conn:
            sql = "SELECT * FROM memories WHERE group_id=? ORDER BY id DESC"
            params = (str(group_id),)
            if not keyword:
                sql += " LIMIT ? OFFSET ?"
                params += (-1 if limit is None else int(limit), int(offset))
            rows = conn.execute(sql, params)
            result = []
            for row in rows:
                if _matches_entry(row, matcher, keyword):
                    if keyword and offset > 0:
                        offset -= 1
                        continue
                    result.append(self._memory_row(row, snapshot))
                    if limit is not None and len(result) >= limit:
                        break
            return result

    def _memory_row(self, row, snapshot):
        item = project(row, snapshot)
        item["tags"] = self._safe_load_tags(item.pop("tags_json"))
        item["evidence_refs"] = decode_evidence_refs(item.get("evidence_refs_json"))
        return item

    def read_memory(self, group_id, memory_id):
        if self._unavailable:
            raise RuntimeError("LLM存储 数据库不可用")
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM memories WHERE group_id=? AND id=?",
                               (str(group_id), memory_id)).fetchone()
            if row is None:
                raise ValueError("记忆不存在")
            return self._memory_row(row, self.identity_repository.snapshot(group_id))

    def update_memory(self, group_id, memory_id, *, version, content=None,
                      title=None, description=None, content_parts=None, tags=None,
                      confidence=None, provenance=None,
                      evidence_refs: Sequence[str] | None = None,
                      replace_evidence_refs: bool = False):
        if self._unavailable:
            raise RuntimeError("LLM存储 数据库不可用")
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM memories WHERE group_id=? AND id=?",
                               (str(group_id), memory_id)).fetchone()
            if row is None or row['version'] != version:
                raise MemoryConflict("记忆已修改或删除，请重新读取")
            changed = content is not None or content_parts is not None
            body = validate(content_parts) if content_parts is not None else None
            content = render(body) if body is not None else (
                row['content'] if content is None else content)
            title, description = metadata(
                content, title if title is not None else (None if changed else row['title']),
                description if description is not None else (
                    None if changed else row['description']),
                validate_body=changed)
            conn.execute("UPDATE memories SET content=?, title=?, description=?, "
                         "tags_json=?, confidence=?, version=version+1, updated_at=? "
                         "WHERE id=? AND group_id=?",
                         (content, title, description,
                          row['tags_json'] if tags is None else json.dumps(
                              tags, ensure_ascii=False),
                          row['confidence'] if confidence is None else confidence,
                          _utc_now(), memory_id, str(group_id)))
            existing_refs = decode_evidence_refs(row["evidence_refs_json"])
            existing_src_mid = str(row["source_message_id"] or "").strip()
            if existing_src_mid and existing_src_mid not in existing_refs:
                existing_refs.insert(0, existing_src_mid)
            if provenance is not None:
                new_source_role = provenance.get("source_role", "unknown")
                new_owner = (
                    str(provenance["owner_user_id"])
                    if "owner_user_id" in provenance and provenance["owner_user_id"] is not None
                    else row["owner_user_id"]
                )
                new_origin_role = (
                    str(provenance["origin_role"])
                    if "origin_role" in provenance and provenance["origin_role"] is not None
                    else row["origin_role"]
                )
                new_origin_group = (
                    str(provenance["origin_group_id"])
                    if "origin_group_id" in provenance and provenance["origin_group_id"] is not None
                    else row["origin_group_id"]
                )
                incoming_refs = (
                    evidence_refs
                    if evidence_refs is not None
                    else provenance.get("evidence_refs")
                )
                effective_src_mid, merged_refs = _merge_evidence_refs(
                    existing_refs,
                    incoming_refs,
                    provenance.get("source_message_id"),
                    replace=replace_evidence_refs,
                )
                conn.execute(
                    "UPDATE memories SET source_role=?, source_user_id=?, "
                    "source_message_id=?, writer=?, owner_user_id=?, origin_role=?, "
                    "origin_group_id=?, evidence_refs_json=? WHERE id=?",
                    (
                        new_source_role,
                        provenance.get("source_user_id"),
                        effective_src_mid,
                        provenance["writer"],
                        new_owner,
                        new_origin_role,
                        new_origin_group,
                        encode_evidence_refs(merged_refs),
                        memory_id,
                    ),
                )
            elif evidence_refs is not None:
                effective_src_mid, merged_refs = _merge_evidence_refs(
                    existing_refs,
                    evidence_refs,
                    row["source_message_id"],
                    replace=replace_evidence_refs,
                )
                conn.execute(
                    "UPDATE memories SET source_message_id=?, evidence_refs_json=? WHERE id=?",
                    (effective_src_mid, encode_evidence_refs(merged_refs), memory_id),
                )
            if changed:
                save_parts(conn, "memories", memory_id, group_id, body or plain(content))
            result = conn.execute("SELECT * FROM memories WHERE id=?", (memory_id,)).fetchone()
            return self._memory_row(result, self.identity_repository.snapshot(group_id))

    def delete_memory(
        self,
        group_id,
        memory_id,
        *,
        version,
        record_tombstone: bool = True,
        deleted_by: str = "",
        tombstone_ttl_days: int = 90,
    ):
        if self._unavailable:
            raise RuntimeError("LLM存储 数据库不可用")
        gid = str(group_id)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM memories WHERE group_id=? AND id=? AND version=?",
                (gid, memory_id, version),
            ).fetchone()
            if row is None:
                raise MemoryConflict("记忆已修改或删除，请重新读取")
            if record_tombstone and _is_group_scope(gid):
                _insert_tombstone_tx(
                    conn,
                    group_id=gid,
                    row=row,
                    deleted_by=deleted_by,
                    ttl_days=tombstone_ttl_days,
                    now=time.time(),
                )
            cursor = conn.execute(
                "DELETE FROM memories WHERE group_id=? AND id=? AND version=?",
                (gid, memory_id, version),
            )
            if not cursor.rowcount:
                raise MemoryConflict("记忆已修改或删除，请重新读取")
        return 1

    def search_memories(self, group_id, *, query, limit: int | None):
        items = self.list_memories(group_id, limit=None)
        if not query.strip():
            return items[:limit]
        ranked = rank(items, query)
        snapshot = self.identity_repository.snapshot(group_id)
        matcher = RecordQuery(query, snapshot)
        ids = {item['id'] for item in ranked}
        ranked.extend(item for item in items if item['id'] not in ids
                      and _matches_entry(item, matcher, query))
        return ranked[:limit]

    def memories_about_member(self, group_id, member_id, *, limit):
        """人物志材料：经身份快照展开目标成员本群全部活跃 QQ，聚合主副号记忆。"""
        if limit <= 0:
            return []
        member = str(member_id or "").strip()
        if not member:
            return []
        snapshot = self.identity_repository.snapshot(group_id)
        target_qqs: set[str] = {member}
        entry = snapshot.index.by_qq.get(member)
        if entry is None:
            entry = next(
                (item for item in snapshot.index.entries if item.member_id == member),
                None,
            )
        if entry is not None:
            for qq in entry.qq_ids:
                if snapshot.index.by_qq.get(qq) is entry:
                    target_qqs.add(qq)
        selected = []
        for item in self.list_memories(group_id, limit=None):
            if (
                str(item.get("user_id") or "") in target_qqs
                or bool(target_qqs & references(item["content_parts"]))
            ):
                selected.append(item)
                if len(selected) >= limit:
                    break
        return selected

    def delete_memories(
        self,
        group_id,
        keyword,
        *,
        literal=False,
        actor_user_id: str | None = None,
        actor_role=None,
        return_skipped: bool = False,
        record_tombstone: bool = True,
        deleted_by: str = "command",
        tombstone_ttl_days: int = 90,
    ):
        from quickquip.common.admins import ActorRole, can_mutate_sticky_item

        if self._unavailable:
            raise RuntimeError("LLM存储 数据库不可用")
        gid = str(group_id)
        snapshot = self.identity_repository.snapshot(group_id)
        if not keyword.strip():
            raise ValueError("删除关键词不能为空；清空请使用 /forget_all")
        if not literal and snapshot.ambiguous_query(keyword):
            resolution = snapshot.resolve_query(keyword)
            labels: list[str] = []
            for entry in resolution.entries:
                if entry.qq_ids:
                    labels.append(f"{entry.canonical_name}（{'/'.join(entry.qq_ids)}）")
                else:
                    labels.append(f"{entry.canonical_name}（未绑定 QQ）")
            for qq in sorted(resolution.unregistered_qqs):
                labels.append(f"{snapshot.name(qq)}（{qq}）")
            choices = "、".join(labels)
            raise ValueError(f"成员存在歧义：{choices}。请使用 QQ 或 #编号")

        def _can_delete(row) -> bool:
            if actor_role is None:
                return True
            return can_mutate_sticky_item(
                actor_user_id=str(actor_user_id or ""),
                actor_role=actor_role,
                owner_user_id=str(row["owner_user_id"] or ""),
                origin_role=str(row["origin_role"] or ""),
                legacy_min_role=ActorRole.GROUP_ADMIN,
                origin="web" if row["writer"] == "web" else "",
            )

        write_tombstones = record_tombstone and _is_group_scope(gid)
        now = time.time()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not literal and keyword.startswith("#") and keyword[1:].isdigit():
                target_id = int(keyword[1:])
                row = conn.execute(
                    "SELECT * FROM memories WHERE group_id=? AND id=?",
                    (gid, target_id),
                ).fetchone()
                if row is None:
                    return (0, 0) if return_skipped else 0
                if not _can_delete(row):
                    raise ValueError("无权修改或删除该记忆条目")
                if write_tombstones:
                    _insert_tombstone_tx(
                        conn,
                        group_id=gid,
                        row=row,
                        deleted_by=deleted_by,
                        ttl_days=tombstone_ttl_days,
                        now=now,
                    )
                deleted = conn.execute(
                    "DELETE FROM memories WHERE group_id=? AND id=?",
                    (gid, target_id),
                ).rowcount
                return (deleted, 0) if return_skipped else deleted
            matcher = RecordQuery(keyword, snapshot)
            rows = conn.execute(
                "SELECT * FROM memories WHERE group_id=?", (gid,)
            ).fetchall()
            matched = [
                row for row in rows
                if (
                    keyword.casefold() in row['content'].casefold()
                    if literal
                    else _matches_entry(row, matcher, keyword)
                )
            ]
            allowed_rows = [row for row in matched if _can_delete(row)]
            skipped = len(matched) - len(allowed_rows)
            if allowed_rows:
                if write_tombstones:
                    for row in allowed_rows:
                        _insert_tombstone_tx(
                            conn,
                            group_id=gid,
                            row=row,
                            deleted_by=deleted_by,
                            ttl_days=tombstone_ttl_days,
                            now=now,
                        )
                conn.executemany(
                    "DELETE FROM memories WHERE id=?",
                    [(row["id"],) for row in allowed_rows],
                )
            return (len(allowed_rows), skipped) if return_skipped else len(allowed_rows)

    def clear_memories(
        self,
        group_id: int | str,
        *,
        actor_user_id: str | None = None,
        actor_role=None,
        return_skipped: bool = False,
        archive_head: tuple[str, int] | None = None,
    ):
        from quickquip.common.admins import ActorRole, can_mutate_sticky_item

        if self._unavailable:
            raise RuntimeError("LLM存储 数据库不可用")
        gid = str(group_id)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if actor_role is None:
                cursor = conn.execute(
                    "DELETE FROM memories WHERE group_id = ?",
                    (gid,),
                )
                deleted = int(cursor.rowcount)
                skipped = 0
            else:
                rows = conn.execute(
                    "SELECT * FROM memories WHERE group_id = ?",
                    (gid,),
                ).fetchall()
                allowed_ids = [
                    row["id"]
                    for row in rows
                    if can_mutate_sticky_item(
                        actor_user_id=str(actor_user_id or ""),
                        actor_role=actor_role,
                        owner_user_id=str(row["owner_user_id"] or ""),
                        origin_role=str(row["origin_role"] or ""),
                        legacy_min_role=ActorRole.GROUP_ADMIN,
                        origin="web" if row["writer"] == "web" else "",
                    )
                ]
                skipped = len(rows) - len(allowed_ids)
                if allowed_ids:
                    conn.executemany("DELETE FROM memories WHERE id=?", [(i,) for i in allowed_ids])
                deleted = len(allowed_ids)

            if archive_head is not None and _is_group_scope(gid):
                cur_uuid, max_row_id = archive_head
                cur_uuid = str(cur_uuid or "").strip()
                max_id = max(0, int(max_row_id or 0))
                if cur_uuid:
                    ts = time.time()
                    sync_archive_uuid_in_tx(conn, gid, cur_uuid, max_id, ts)
                    conn.execute(
                        """
                        UPDATE auto_dream_state
                        SET cleared_before_archive_id = MAX(cleared_before_archive_id, ?),
                            last_archive_id = MAX(last_archive_id, ?),
                            updated_at = ?
                        WHERE group_id = ?
                        """,
                        (max_id, max_id, ts, gid),
                    )
            return (deleted, skipped) if return_skipped else deleted

    def recall_memories_by_message_id(
        self, group_id: int | str, message_id: int | str
    ) -> dict[str, int]:
        """撤回联动清理 ``writer IN ('auto_dream', 'model')`` 的群记忆（design-spec §5.4 第 3 点）。

        - 先取 ``BEGIN IMMEDIATE`` 线性化；
        - 两条参数化 SQL（走 ``idx_memories_recall``）合集 + Python 精确成员核验；
        - 未命中立即 ``ROLLBACK``（0 WAL 帧写入）；
        - 单源直删（不写墓碑），多源剔除该证据并递增 ``version``；
        - 跳过 ``private:*`` 与 ``writer IN ('web', 'command', 'legacy')``。
        """
        gid = str(group_id or "").strip()
        mid = str(message_id or "").strip()
        if not gid or not mid or not _is_group_scope(gid) or self._unavailable:
            return {"deleted": 0, "updated": 0}

        ref_needle = json.dumps(mid, ensure_ascii=False)
        deleted = 0
        updated = 0
        with closing(self._connect()) as conn:
            conn.isolation_level = None
            conn.execute("BEGIN IMMEDIATE")
            try:
                direct_rows = conn.execute(
                    """
                    SELECT id, source_message_id, evidence_refs_json
                    FROM memories
                    WHERE group_id = ?
                      AND source_message_id = ?
                      AND source_message_id != ''
                      AND writer IN ('auto_dream', 'model')
                    """,
                    (gid, mid),
                ).fetchall()
                multi_rows = conn.execute(
                    """
                    SELECT id, source_message_id, evidence_refs_json
                    FROM memories
                    WHERE group_id = ?
                      AND source_message_id IS NOT NULL
                      AND source_message_id != ''
                      AND writer IN ('auto_dream', 'model')
                      AND instr(evidence_refs_json, ?) > 0
                    """,
                    (gid, ref_needle),
                ).fetchall()
                candidates: dict[int, sqlite3.Row] = {int(r["id"]): r for r in direct_rows}
                for r in multi_rows:
                    candidates.setdefault(int(r["id"]), r)

                exact_matches: list[tuple[int, list[str]]] = []
                for mem_id, row in candidates.items():
                    refs = decode_evidence_refs(row["evidence_refs_json"])
                    src_mid = str(row["source_message_id"] or "").strip()
                    if src_mid and src_mid not in refs:
                        refs.insert(0, src_mid)
                    if mid not in refs:
                        continue
                    remaining = [ref for ref in refs if ref != mid]
                    exact_matches.append((mem_id, remaining))

                if not exact_matches:
                    conn.execute("ROLLBACK")
                    return {"deleted": 0, "updated": 0}

                now_iso = _utc_now()
                for mem_id, remaining in exact_matches:
                    if not remaining:
                        conn.execute(
                            "DELETE FROM memories WHERE id = ? AND group_id = ?",
                            (mem_id, gid),
                        )
                        deleted += 1
                    else:
                        conn.execute(
                            """
                            UPDATE memories
                            SET source_message_id = ?,
                                evidence_refs_json = ?,
                                version = version + 1,
                                updated_at = ?
                            WHERE id = ? AND group_id = ?
                            """,
                            (
                                remaining[0],
                                encode_evidence_refs(remaining),
                                now_iso,
                                mem_id,
                                gid,
                            ),
                        )
                        updated += 1
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        return {"deleted": deleted, "updated": updated}

    def revert_memory_mutation(
        self,
        group_id: int | str,
        *,
        action: str,
        memory_id: int,
        expected_version: int,
        before_snapshot: dict[str, Any] | None = None,
        restored_evidence_refs: Sequence[str] | None = None,
        before_commit_check: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """回滚单条 ``memories`` 变更的专用事务原语（design-spec §7）。

        跳过容量上限与 ``memory_tombstones`` 拦截；``create`` 逆向直删不写墓碑。
        """
        if self._unavailable:
            raise RuntimeError("LLM存储 数据库不可用")
        gid = str(group_id)
        now_iso = _utc_now()
        with closing(self._connect()) as conn:
            conn.isolation_level = None
            conn.execute("BEGIN IMMEDIATE")
            try:
                if before_commit_check is not None:
                    before_commit_check()

                if action == "create":
                    row = conn.execute(
                        "SELECT id, version, writer FROM memories WHERE group_id = ? AND id = ?",
                        (gid, int(memory_id)),
                    ).fetchone()
                    if (
                        row is None
                        or int(row["version"]) != int(expected_version)
                        or str(row["writer"]) != "auto_dream"
                    ):
                        raise MemoryConflict("记忆已被外部修改或删除，无法回滚新建动作")
                    cur = conn.execute(
                        "DELETE FROM memories WHERE group_id = ? AND id = ? AND version = ?",
                        (gid, int(memory_id), int(expected_version)),
                    )
                    if cur.rowcount == 0:
                        raise MemoryConflict("记忆已被并发修改，回滚中止")
                    conn.execute("COMMIT")
                    return {"action": "deleted", "id": int(memory_id)}

                if action == "update":
                    if before_snapshot is None:
                        raise ValueError("before_snapshot is required to revert update")
                    row = conn.execute(
                        "SELECT * FROM memories WHERE group_id = ? AND id = ?",
                        (gid, int(memory_id)),
                    ).fetchone()
                    if row is None or int(row["version"]) != int(expected_version):
                        raise MemoryConflict("记忆已被外部修改或删除，无法回滚更新动作")
                    content = str(before_snapshot["content"])
                    raw_parts = before_snapshot.get("content_parts")
                    if raw_parts is None and before_snapshot.get("content_parts_json"):
                        try:
                            raw_parts = json.loads(str(before_snapshot["content_parts_json"]))
                        except (ValueError, TypeError):
                            raw_parts = None
                    body = validate(raw_parts) if raw_parts is not None else plain(content)
                    tags_val = before_snapshot.get("tags")
                    if tags_val is not None:
                        tags_json = json.dumps(list(tags_val), ensure_ascii=False)
                    else:
                        tags_json = str(before_snapshot.get("tags_json") or "[]")
                    if restored_evidence_refs is not None:
                        refs_list = list(restored_evidence_refs)
                        src_mid_in = refs_list[0] if refs_list else ""
                    else:
                        raw_refs = before_snapshot.get("evidence_refs")
                        if raw_refs is not None:
                            refs_list = list(raw_refs)
                        else:
                            refs_list = decode_evidence_refs(
                                before_snapshot.get("evidence_refs_json")
                            )
                        src_mid_in = before_snapshot.get("source_message_id")
                    effective_src_mid, normalized_refs = _merge_evidence_refs(
                        (), refs_list, src_mid_in, replace=True
                    )
                    new_version = int(row["version"]) + 1
                    cur = conn.execute(
                        """
                        UPDATE memories SET
                            content = ?,
                            title = ?,
                            description = ?,
                            tags_json = ?,
                            source = ?,
                            confidence = ?,
                            source_role = ?,
                            source_user_id = ?,
                            source_message_id = ?,
                            writer = ?,
                            owner_user_id = ?,
                            origin_role = ?,
                            origin_group_id = ?,
                            evidence_refs_json = ?,
                            version = ?,
                            updated_at = ?
                        WHERE id = ? AND group_id = ? AND version = ?
                        """,
                        (
                            content,
                            str(before_snapshot.get("title") or ""),
                            str(before_snapshot.get("description") or ""),
                            tags_json,
                            str(before_snapshot.get("source") or row["source"]),
                            float(before_snapshot.get("confidence", row["confidence"])),
                            str(before_snapshot.get("source_role") or "unknown"),
                            before_snapshot.get("source_user_id"),
                            effective_src_mid,
                            str(before_snapshot.get("writer") or row["writer"]),
                            str(before_snapshot.get("owner_user_id") or ""),
                            str(before_snapshot.get("origin_role") or "unknown"),
                            str(before_snapshot.get("origin_group_id") or gid),
                            encode_evidence_refs(normalized_refs),
                            new_version,
                            now_iso,
                            int(memory_id),
                            gid,
                            int(expected_version),
                        ),
                    )
                    if cur.rowcount == 0:
                        raise MemoryConflict("记忆已被并发修改，回滚中止")
                    save_parts(conn, "memories", int(memory_id), gid, body)
                    conn.execute("COMMIT")
                    return {"action": "restored", "id": int(memory_id), "version": new_version}

                if action == "delete":
                    if before_snapshot is None:
                        raise ValueError("before_snapshot is required to revert delete")
                    content = str(before_snapshot["content"])
                    raw_parts = before_snapshot.get("content_parts")
                    if raw_parts is None and before_snapshot.get("content_parts_json"):
                        try:
                            raw_parts = json.loads(str(before_snapshot["content_parts_json"]))
                        except (ValueError, TypeError):
                            raw_parts = None
                    body = validate(raw_parts) if raw_parts is not None else plain(content)
                    tags_val = before_snapshot.get("tags")
                    if tags_val is not None:
                        tags_json = json.dumps(list(tags_val), ensure_ascii=False)
                    else:
                        tags_json = str(before_snapshot.get("tags_json") or "[]")
                    if restored_evidence_refs is not None:
                        refs_list = list(restored_evidence_refs)
                        src_mid_in = refs_list[0] if refs_list else ""
                    else:
                        raw_refs = before_snapshot.get("evidence_refs")
                        if raw_refs is not None:
                            refs_list = list(raw_refs)
                        else:
                            refs_list = decode_evidence_refs(
                                before_snapshot.get("evidence_refs_json")
                            )
                        src_mid_in = before_snapshot.get("source_message_id")
                    effective_src_mid, normalized_refs = _merge_evidence_refs(
                        (), refs_list, src_mid_in, replace=True
                    )
                    orig_id = int(before_snapshot.get("id") or memory_id)
                    new_version = int(before_snapshot.get("version") or expected_version or 1) + 1
                    created_at = str(before_snapshot.get("created_at") or now_iso)
                    occupied = conn.execute(
                        "SELECT 1 FROM memories WHERE id = ?",
                        (orig_id,),
                    ).fetchone()
                    remapped = occupied is not None
                    if not remapped:
                        conn.execute(
                            """
                            INSERT INTO memories (
                                id, group_id, user_id, scope, content, tags_json,
                                source, confidence, created_at, updated_at,
                                title, description, version, source_role,
                                source_user_id, source_message_id, writer,
                                owner_user_id, origin_role, origin_group_id,
                                evidence_refs_json
                            )
                            VALUES (
                                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                            )
                            """,
                            (
                                orig_id,
                                gid,
                                before_snapshot.get("user_id"),
                                str(before_snapshot.get("scope") or "group"),
                                content,
                                tags_json,
                                str(before_snapshot.get("source") or "manual"),
                                float(before_snapshot.get("confidence", 1.0)),
                                created_at,
                                now_iso,
                                str(before_snapshot.get("title") or ""),
                                str(before_snapshot.get("description") or ""),
                                new_version,
                                str(before_snapshot.get("source_role") or "unknown"),
                                before_snapshot.get("source_user_id"),
                                effective_src_mid,
                                str(before_snapshot.get("writer") or "model"),
                                str(before_snapshot.get("owner_user_id") or ""),
                                str(before_snapshot.get("origin_role") or "unknown"),
                                str(before_snapshot.get("origin_group_id") or gid),
                                encode_evidence_refs(normalized_refs),
                            ),
                        )
                        restored_id = orig_id
                    else:
                        cur = conn.execute(
                            """
                            INSERT INTO memories (
                                group_id, user_id, scope, content, tags_json,
                                source, confidence, created_at, updated_at,
                                title, description, version, source_role,
                                source_user_id, source_message_id, writer,
                                owner_user_id, origin_role, origin_group_id,
                                evidence_refs_json
                            )
                            VALUES (
                                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                            )
                            """,
                            (
                                gid,
                                before_snapshot.get("user_id"),
                                str(before_snapshot.get("scope") or "group"),
                                content,
                                tags_json,
                                str(before_snapshot.get("source") or "manual"),
                                float(before_snapshot.get("confidence", 1.0)),
                                created_at,
                                now_iso,
                                str(before_snapshot.get("title") or ""),
                                str(before_snapshot.get("description") or ""),
                                new_version,
                                str(before_snapshot.get("source_role") or "unknown"),
                                before_snapshot.get("source_user_id"),
                                effective_src_mid,
                                str(before_snapshot.get("writer") or "model"),
                                str(before_snapshot.get("owner_user_id") or ""),
                                str(before_snapshot.get("origin_role") or "unknown"),
                                str(before_snapshot.get("origin_group_id") or gid),
                                encode_evidence_refs(normalized_refs),
                            ),
                        )
                        restored_id = int(cur.lastrowid)
                    save_parts(conn, "memories", restored_id, gid, body)
                    conn.execute("COMMIT")
                    return {
                        "action": "recreated",
                        "id": restored_id,
                        "version": new_version,
                        "remapped": remapped,
                    }

                raise ValueError(f"Unsupported revert action: {action!r}")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def auto_dream_write_memory_tx(
        self,
        group_id: int | str,
        *,
        run_id: str,
        seq: int,
        content: str | None = None,
        content_parts: dict[str, Any] | None = None,
        title: str | None = None,
        description: str | None = None,
        memory_id: int | None = None,
        expected_version: int | None = None,
        max_items: int = 1000,
        new_platform_refs: Sequence[str] = (),
        raw_evidence_refs: Sequence[str] = (),
        evidence_row_ids: Sequence[int] = (),
        reason: str = "",
        initial_archive_uuid: str = "",
        initial_cleared_before_archive_id: int = 0,
        read_disk_archive_uuid: Callable[[], str] | None = None,
        is_recalled: Callable[[str], bool] | None = None,
        is_mutable: Callable[[dict[str, Any]], bool] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """6-step linearized auto-dream memory create/update + mutation ledger in one tx."""
        if self._unavailable:
            raise RuntimeError("LLM存储 数据库不可用")
        gid = str(group_id)
        ts = time.time() if now is None else float(now)
        now_iso = _utc_now()
        is_update = memory_id is not None
        action = "update" if is_update else "create"
        has_parts = content_parts is not None
        body = validate(content_parts) if has_parts else plain(str(content or ""))
        rendered_content = render(body) if has_parts else str(content or "")
        final_title, final_desc = metadata(rendered_content, title, description)
        snapshot = self.identity_repository.snapshot(gid)
        platform_refs = [str(r).strip() for r in new_platform_refs if str(r).strip()]
        raw_refs = [str(r).strip() for r in raw_evidence_refs if str(r).strip()]
        clean_reason = single_line_truncate(reason, 120)

        with closing(self._connect()) as conn:
            conn.isolation_level = None
            conn.execute("BEGIN IMMEDIATE")
            try:
                # 1. Fence & watermark check
                state_cleared = _check_auto_dream_fence_tx(
                    conn,
                    gid,
                    initial_archive_uuid=initial_archive_uuid,
                    initial_cleared_before_archive_id=initial_cleared_before_archive_id,
                    read_disk_archive_uuid=read_disk_archive_uuid,
                )
                if any(int(rid) <= state_cleared for rid in evidence_row_ids):
                    raise AutoDreamMemoryTxError(
                        "watermark_blocked", "证据位于清空水位之下，禁止写入"
                    )

                # 2. In-lock recall check (linearized with recall_handler BEGIN IMMEDIATE)
                if is_recalled is not None:
                    for mid in platform_refs:
                        if is_recalled(mid):
                            raise AutoDreamMemoryTxError(
                                "source_recalled", f"证据消息 {mid} 在落库前已被撤回"
                            )

                # 3. Tombstone check
                tombstone_hit = conn.execute(
                    """
                    SELECT 1 FROM memory_tombstones
                    WHERE group_id = ? AND content_sha256 = ? AND expires_at > ?
                    LIMIT 1
                    """,
                    (gid, tombstone_sha256(rendered_content), ts),
                ).fetchone()
                if tombstone_hit is not None:
                    raise AutoDreamMemoryTxError(
                        "tombstone_blocked", "内容命中近期遗忘墓碑，禁止重新写入"
                    )

                # 4 & 5. Permission matrix + optimistic lock + memories & refs mutation
                before_json: str | None = None
                if not is_update:
                    count = conn.execute(
                        "SELECT COUNT(*) FROM memories WHERE group_id = ?", (gid,)
                    ).fetchone()[0]
                    if int(count) >= int(max_items):
                        raise AutoDreamMemoryTxError(
                            "capacity_full", f"记忆容量已满：{count}/{max_items}"
                        )
                    primary_mid, normalized_refs = _merge_evidence_refs((), platform_refs, None)
                    cur = conn.execute(
                        """
                        INSERT INTO memories (
                            group_id, user_id, scope, content, tags_json,
                            source, confidence, created_at, updated_at,
                            title, description, version, source_role,
                            source_user_id, source_message_id, writer,
                            owner_user_id, origin_role, origin_group_id,
                            evidence_refs_json
                        )
                        VALUES (?, NULL, 'group', ?, '[]', 'dream', 1.0, ?, ?,
                                ?, ?, 1, 'MEMBER', NULL, ?, 'auto_dream',
                                '', 'MEMBER', ?, ?)
                        """,
                        (
                            gid,
                            rendered_content,
                            now_iso,
                            now_iso,
                            final_title,
                            final_desc,
                            primary_mid or "",
                            gid,
                            encode_evidence_refs(normalized_refs),
                        ),
                    )
                    target_id = int(cur.lastrowid)
                    save_parts(conn, "memories", target_id, gid, body)
                else:
                    assert memory_id is not None and expected_version is not None
                    row = conn.execute(
                        "SELECT * FROM memories WHERE group_id = ? AND id = ?",
                        (gid, int(memory_id)),
                    ).fetchone()
                    if row is None:
                        raise AutoDreamMemoryTxError(
                            "not_found", f"记忆 #{memory_id} 不存在或已被删除"
                        )
                    before_item = self._memory_row(row, snapshot)
                    if is_mutable is not None and not is_mutable(before_item):
                        raise AutoDreamMemoryTxError(
                            "permission_denied", "该记忆条目受只读保护，auto-dream 禁止修改"
                        )
                    if int(row["version"]) != int(expected_version):
                        raise AutoDreamMemoryTxError(
                            "version_conflict",
                            "记忆已被其他写入修改，已跳过",
                            actual_version=int(row["version"]),
                        )
                    if references(before_item["content_parts"]) and not has_parts:
                        raise AutoDreamMemoryTxError(
                            "validation_error",
                            "原条目包含明确艾特，请基于 read_memory 返回的 content_parts 编辑",
                        )
                    existing_refs = decode_evidence_refs(row["evidence_refs_json"])
                    existing_src = str(row["source_message_id"] or "").strip()
                    if existing_src and existing_src not in existing_refs:
                        existing_refs.insert(0, existing_src)
                    surviving_refs = [
                        r for r in existing_refs if is_recalled is None or not is_recalled(r)
                    ]
                    if existing_refs and not surviving_refs and not platform_refs:
                        raise AutoDreamMemoryTxError(
                            "source_recalled", "原记忆的证据消息已全部撤回，中止更新"
                        )
                    primary_mid, merged_refs = _merge_evidence_refs(
                        surviving_refs,
                        platform_refs,
                        platform_refs[0] if platform_refs else None,
                    )
                    before_json = json.dumps(before_item, ensure_ascii=False)
                    cur = conn.execute(
                        """
                        UPDATE memories
                        SET content = ?,
                            title = ?,
                            description = ?,
                            source_role = 'MEMBER',
                            source_message_id = ?,
                            writer = 'auto_dream',
                            owner_user_id = ?,
                            origin_role = ?,
                            origin_group_id = ?,
                            evidence_refs_json = ?,
                            version = version + 1,
                            updated_at = ?
                        WHERE id = ? AND group_id = ? AND version = ?
                        """,
                        (
                            rendered_content,
                            final_title,
                            final_desc,
                            primary_mid or "",
                            str(row["owner_user_id"] or ""),
                            str(row["origin_role"] or "MEMBER"),
                            str(row["origin_group_id"] or gid),
                            encode_evidence_refs(merged_refs),
                            now_iso,
                            int(memory_id),
                            gid,
                            int(expected_version),
                        ),
                    )
                    if cur.rowcount == 0:
                        raise AutoDreamMemoryTxError(
                            "version_conflict", "记忆已被并发修改，已跳过"
                        )
                    target_id = int(memory_id)
                    save_parts(conn, "memories", target_id, gid, body)

                after_row = conn.execute(
                    "SELECT * FROM memories WHERE id = ?", (target_id,)
                ).fetchone()
                assert after_row is not None
                after_item = self._memory_row(after_row, snapshot)

                # 6. Same-transaction Mutation Ledger row (applied=1)
                conn.execute(
                    """
                    INSERT INTO auto_dream_mutations (
                        run_id, seq, group_id, target_domain, action, target_id,
                        member_id, before_json, after_json, evidence_refs_json,
                        reason, dry_run, applied, created_at
                    )
                    VALUES (?, ?, ?, 'memory', ?, ?, '', ?, ?, ?, ?, 0, 1, ?)
                    """,
                    (
                        str(run_id),
                        int(seq),
                        gid,
                        action,
                        str(target_id),
                        before_json,
                        json.dumps(after_item, ensure_ascii=False),
                        encode_evidence_refs(raw_refs),
                        clean_reason,
                        ts,
                    ),
                )
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        return {"id": target_id, "version": int(after_item["version"]), "action": action}

    def auto_dream_delete_memory_tx(
        self,
        group_id: int | str,
        *,
        run_id: str,
        seq: int,
        memory_id: int,
        expected_version: int,
        reason: str = "",
        initial_archive_uuid: str = "",
        initial_cleared_before_archive_id: int = 0,
        read_disk_archive_uuid: Callable[[], str] | None = None,
        is_mutable: Callable[[dict[str, Any]], bool] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Linearized auto-dream memory delete + mutation ledger in one BEGIN IMMEDIATE tx."""
        if self._unavailable:
            raise RuntimeError("LLM存储 数据库不可用")
        gid = str(group_id)
        ts = time.time() if now is None else float(now)
        snapshot = self.identity_repository.snapshot(gid)
        clean_reason = single_line_truncate(reason, 120)

        with closing(self._connect()) as conn:
            conn.isolation_level = None
            conn.execute("BEGIN IMMEDIATE")
            try:
                _check_auto_dream_fence_tx(
                    conn,
                    gid,
                    initial_archive_uuid=initial_archive_uuid,
                    initial_cleared_before_archive_id=initial_cleared_before_archive_id,
                    read_disk_archive_uuid=read_disk_archive_uuid,
                )
                row = conn.execute(
                    "SELECT * FROM memories WHERE group_id = ? AND id = ?",
                    (gid, int(memory_id)),
                ).fetchone()
                if row is None:
                    raise AutoDreamMemoryTxError(
                        "not_found", f"记忆 #{memory_id} 不存在或已被删除"
                    )
                before_item = self._memory_row(row, snapshot)
                if is_mutable is not None and not is_mutable(before_item):
                    raise AutoDreamMemoryTxError(
                        "permission_denied", "该记忆条目受只读保护，auto-dream 禁止删除"
                    )
                if int(row["version"]) != int(expected_version):
                    raise AutoDreamMemoryTxError(
                        "version_conflict",
                        "记忆已被其他写入修改，已跳过删除",
                        actual_version=int(row["version"]),
                    )
                cur = conn.execute(
                    "DELETE FROM memories WHERE group_id = ? AND id = ? AND version = ?",
                    (gid, int(memory_id), int(expected_version)),
                )
                if cur.rowcount == 0:
                    raise AutoDreamMemoryTxError(
                        "version_conflict", "记忆已被并发修改，已跳过删除"
                    )
                conn.execute(
                    """
                    INSERT INTO auto_dream_mutations (
                        run_id, seq, group_id, target_domain, action, target_id,
                        member_id, before_json, after_json, evidence_refs_json,
                        reason, dry_run, applied, created_at
                    )
                    VALUES (?, ?, ?, 'memory', 'delete', ?, '', ?, NULL, '[]', ?, 0, 1, ?)
                    """,
                    (
                        str(run_id),
                        int(seq),
                        gid,
                        str(int(memory_id)),
                        json.dumps(before_item, ensure_ascii=False),
                        clean_reason,
                        ts,
                    ),
                )
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        return {"deleted": 1, "id": int(memory_id)}

    def count_memories(self, group_id: int | str) -> int:
        if self._unavailable:
            raise RuntimeError("LLM存储 数据库不可用")
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS total
                FROM memories
                WHERE group_id = ?
                """,
                (str(group_id),),
            ).fetchone()
        return int(row["total"]) if row is not None else 0
