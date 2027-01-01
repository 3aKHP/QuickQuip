"""Host-side ``hr1.<uuid8>.<row_id>`` evidence resolver and verification (design-spec §5.3)."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from typing import Any

from quickquip.chat.archive import ChatArchive
from quickquip.chat.history_query import HistoryQueryService
from quickquip.llm.auto_dream.config import MAX_EVIDENCE_REFS
from quickquip.llm.auto_dream.models import (
    EvidenceResolutionError,
    ResolvedEvidence,
    ResolvedEvidenceRow,
)


class EvidenceResolver:
    """Deterministic host verifier for ``hr1.<uuid8>.<row_id>`` archive citations."""

    def __init__(
        self,
        *,
        group_id: int | str,
        chat_archive: ChatArchive,
        history_query: HistoryQueryService,
        cleared_before_archive_id: int = 0,
        initial_archive_uuid: str = "",
        bot_self_id: str = "",
        recall_checker: Any = None,
    ) -> None:
        self.group_id = str(group_id).strip()
        self.chat_archive = chat_archive
        self.history_query = history_query
        self.cleared_before_archive_id = max(0, int(cleared_before_archive_id or 0))
        self.initial_archive_uuid = str(initial_archive_uuid or "").strip()
        self.bot_self_id = str(bot_self_id or "").strip()
        self.recall_checker = recall_checker

    def resolve(
        self,
        raw_refs: Sequence[str] | None,
        *,
        target_qq_ids: Collection[str] | None = None,
        require_self_authored: bool = False,
        reject_bot_only: bool = True,
        max_refs: int = MAX_EVIDENCE_REFS,
    ) -> ResolvedEvidence:
        """Decode and verify a list of ``hr1.<uuid8>.<row_id>`` citations.

        Raises :class:`EvidenceResolutionError` with deterministic error codes:
        - ``invalid_evidence_ref``: empty/malformed/cross-group/missing/archive-swapped
        - ``source_recalled``: row recalled in archive or live recall checker
        - ``watermark_blocked``: row_id <= cleared_before_archive_id
        - ``bot_only_evidence``: all cited rows authored by bot_self_id
        - ``self_authored_evidence_required``: Decision 3 / cold-start self-authored gate failed
        """
        if not isinstance(raw_refs, Sequence) or isinstance(raw_refs, (str, bytes)):
            raise EvidenceResolutionError(
                "invalid_evidence_ref", "evidence_refs 必须是非空字符串数组"
            )

        deduped_refs: list[str] = []
        seen_refs: set[str] = set()
        for item in raw_refs:
            if not isinstance(item, str) or isinstance(item, bool):
                raise EvidenceResolutionError(
                    "invalid_evidence_ref", "evidence_refs 元素必须为字符串"
                )
            ref = item.strip()
            if not ref:
                raise EvidenceResolutionError(
                    "invalid_evidence_ref", "evidence_refs 禁止包含空字符串"
                )
            if ref not in seen_refs:
                seen_refs.add(ref)
                deduped_refs.append(ref)

        if not deduped_refs:
            raise EvidenceResolutionError("invalid_evidence_ref", "至少需要提供 1 条 hr1. 证据引用")
        if len(deduped_refs) > max_refs:
            raise EvidenceResolutionError(
                "invalid_evidence_ref",
                f"evidence_refs 最多允许 {max_refs} 条",
            )

        active_uuid = self.chat_archive.read_archive_uuid()
        if self.initial_archive_uuid and active_uuid != self.initial_archive_uuid:
            raise EvidenceResolutionError(
                "invalid_evidence_ref",
                "归档库已切换，原证据引用失效",
            )

        decoded_pairs: list[tuple[str, int]] = []
        for ref in deduped_refs:
            row_id = self.history_query.decode_ref(ref)
            if row_id is None:
                raise EvidenceResolutionError(
                    "invalid_evidence_ref",
                    f"无效或已失效的归档引用：{ref}",
                )
            decoded_pairs.append((ref, row_id))

        rows = self.chat_archive.fetch_rows_by_ids(
            self.group_id,
            [row_id for _, row_id in decoded_pairs],
            include_recalled=True,
        )
        rows_by_id = {int(row["row_id"]): row for row in rows}

        resolved_rows: list[ResolvedEvidenceRow] = []
        for ref, row_id in decoded_pairs:
            row = rows_by_id.get(row_id)
            if row is None or str(row.get("group_id") or "") != self.group_id:
                raise EvidenceResolutionError(
                    "invalid_evidence_ref",
                    f"证据引用 {ref} 不存在或不属于当前群",
                )
            if row_id <= self.cleared_before_archive_id:
                raise EvidenceResolutionError(
                    "watermark_blocked",
                    f"证据引用 {ref} 位于清空水位之下，禁止引用",
                )
            mid = str(row.get("message_id") or "").strip()
            if bool(row.get("recalled")):
                raise EvidenceResolutionError(
                    "source_recalled",
                    f"证据消息 {ref} 已被撤回",
                )
            if mid and self.recall_checker is not None:
                if self.recall_checker.is_recalled(self.group_id, mid):
                    raise EvidenceResolutionError(
                        "source_recalled",
                        f"证据消息 {ref} 已被撤回",
                    )
            resolved_rows.append(
                ResolvedEvidenceRow(
                    ref=ref,
                    row_id=row_id,
                    group_id=self.group_id,
                    user_id=str(row.get("user_id") or "").strip(),
                    sender_name=str(row.get("sender_name") or "").strip(),
                    message_id=mid,
                    ts=float(row.get("ts") or 0.0),
                    text=str(row.get("text") or ""),
                )
            )

        if reject_bot_only and self.bot_self_id:
            if all(r.user_id == self.bot_self_id for r in resolved_rows):
                raise EvidenceResolutionError(
                    "bot_only_evidence",
                    "禁止仅引用 Bot 自身发言作为唯一证据",
                )

        target_qq_set = {str(q).strip() for q in (target_qq_ids or ()) if str(q).strip()}
        all_self_authored = bool(target_qq_set) and all(
            bool(r.user_id) and r.user_id in target_qq_set for r in resolved_rows
        )
        if require_self_authored and not all_self_authored:
            raise EvidenceResolutionError(
                "self_authored_evidence_required",
                "高权成员或冷启保守模式下，个人事实仅允许采信目标成员本人亲口发言作为证据",
            )

        # G4: store canonical platform message_id (fallback to hr1.* only when mid is missing)
        platform_ids: list[str] = []
        seen_pids: set[str] = set()
        for r in resolved_rows:
            mapped = r.message_id if r.message_id else r.ref
            if mapped and mapped not in seen_pids:
                seen_pids.add(mapped)
                platform_ids.append(mapped)

        return ResolvedEvidence(
            raw_refs=tuple(deduped_refs),
            rows=tuple(resolved_rows),
            platform_message_ids=tuple(platform_ids),
            primary_message_id=platform_ids[0] if platform_ids else "",
            all_self_authored=all_self_authored,
        )


__all__ = ["EvidenceResolver"]
