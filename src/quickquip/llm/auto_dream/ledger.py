"""Thread-safe Run mutation sequence allocator, skip counters, and two-step intent ledger."""

from __future__ import annotations

from collections.abc import Callable, Sequence
import threading
import time

from quickquip.llm.store import LLMStore


class AutoDreamRunLedger:
    """Tracks monotonic mutation seq, skip/commit counters, and two-step fact intents."""

    def __init__(
        self,
        *,
        run_id: str,
        group_id: str,
        store: LLMStore,
        dry_run: bool = False,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self.run_id = str(run_id)
        self.group_id = str(group_id).strip()
        self.store = store
        self.dry_run = bool(dry_run)
        self._now_fn = now_fn
        self._lock = threading.Lock()
        self._seq = 0
        self.memory_created = 0
        self.memory_updated = 0
        self.memory_deleted = 0
        self.member_created = 0
        self.fact_created = 0
        self.fact_updated = 0
        self.fact_retired = 0
        self.skipped_conflict = 0
        self.skipped_tombstone = 0
        self.skipped_recalled = 0

    @property
    def create_member_count(self) -> int:
        with self._lock:
            return self.member_created

    def next_seq(self) -> int:
        with self._lock:
            self._seq += 1
            return self._seq

    def peek_next_seq(self) -> int:
        with self._lock:
            return self._seq + 1

    def record_skip(self, kind: str) -> None:
        with self._lock:
            if kind == "conflict":
                self.skipped_conflict += 1
            elif kind == "tombstone":
                self.skipped_tombstone += 1
            elif kind == "recalled":
                self.skipped_recalled += 1

    def record_memory_committed(self, action: str) -> None:
        with self._lock:
            if action == "create":
                self.memory_created += 1
            elif action == "update":
                self.memory_updated += 1
            elif action == "delete":
                self.memory_deleted += 1

    def record_dry_run_mutation(
        self,
        *,
        target_domain: str,
        action: str,
        target_id: str,
        member_id: str = "",
        before_json: str | None = None,
        after_json: str | None = None,
        evidence_refs: Sequence[str] = (),
        reason: str = "",
    ) -> int:
        seq = self.next_seq()
        mut_id = self.store.create_auto_dream_mutation(
            run_id=self.run_id,
            seq=seq,
            group_id=self.group_id,
            target_domain=target_domain,
            action=action,
            target_id=target_id,
            member_id=member_id,
            before_json=before_json,
            after_json=after_json,
            evidence_refs=evidence_refs,
            reason=reason,
            dry_run=True,
            applied=False,
            created_at=self._now_fn(),
        )
        with self._lock:
            if target_domain == "memory":
                if action == "create":
                    self.memory_created += 1
                elif action == "update":
                    self.memory_updated += 1
                elif action == "delete":
                    self.memory_deleted += 1
            elif target_domain == "member_fact":
                if action == "create":
                    self.fact_created += 1
                elif action == "update":
                    self.fact_updated += 1
                elif action == "retire":
                    self.fact_retired += 1
            elif target_domain == "member":
                if action == "create":
                    self.member_created += 1
        return mut_id

    def begin_member_mutation(
        self,
        *,
        evidence_refs: Sequence[str],
        reason: str,
    ) -> int:
        seq = self.next_seq()
        return self.store.create_auto_dream_mutation(
            run_id=self.run_id,
            seq=seq,
            group_id=self.group_id,
            target_domain="member",
            action="create",
            target_id="pending",
            member_id="",
            before_json=None,
            after_json=None,
            evidence_refs=evidence_refs,
            reason=reason,
            dry_run=False,
            applied=False,
            created_at=self._now_fn(),
        )

    def confirm_member_mutation(
        self,
        mutation_id: int,
        *,
        member_id: str,
        after_json: str,
    ) -> None:
        self.store.confirm_auto_dream_mutation(
            mutation_id,
            target_id=member_id,
            member_id=member_id,
            after_json=after_json,
        )
        with self._lock:
            self.member_created += 1

    def abort_member_mutation(self, mutation_id: int) -> None:
        try:
            self.store.delete_auto_dream_mutation(mutation_id)
        except Exception:
            pass

    def begin_fact_mutation(
        self,
        *,
        action: str,
        target_id: str,
        member_id: str,
        before_json: str | None,
        evidence_refs: Sequence[str],
        reason: str,
    ) -> int:
        seq = self.next_seq()
        return self.store.create_auto_dream_mutation(
            run_id=self.run_id,
            seq=seq,
            group_id=self.group_id,
            target_domain="member_fact",
            action=action,
            target_id=target_id,
            member_id=member_id,
            before_json=before_json,
            after_json=None,
            evidence_refs=evidence_refs,
            reason=reason,
            dry_run=False,
            applied=False,
            created_at=self._now_fn(),
        )

    def confirm_fact_mutation(
        self,
        mutation_id: int,
        *,
        action: str,
        target_id: str,
        after_json: str,
    ) -> None:
        self.store.confirm_auto_dream_mutation(
            mutation_id,
            target_id=target_id,
            after_json=after_json,
        )
        with self._lock:
            if action == "create":
                self.fact_created += 1
            elif action == "update":
                self.fact_updated += 1
            elif action == "retire":
                self.fact_retired += 1

    def abort_fact_mutation(self, mutation_id: int) -> None:
        try:
            self.store.delete_auto_dream_mutation(mutation_id)
        except Exception:
            pass

    def counts_dict(self) -> dict[str, int]:
        with self._lock:
            return {
                "memory_created": self.memory_created,
                "memory_updated": self.memory_updated,
                "memory_deleted": self.memory_deleted,
                "member_created": self.member_created,
                "fact_created": self.fact_created,
                "fact_updated": self.fact_updated,
                "fact_retired": self.fact_retired,
                "skipped_conflict": self.skipped_conflict,
                "skipped_tombstone": self.skipped_tombstone,
                "skipped_recalled": self.skipped_recalled,
            }


__all__ = ["AutoDreamRunLedger"]
