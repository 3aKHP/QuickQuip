"""Shared archive-UUID & cleared-watermark fence helper for auto-dream runs."""

from __future__ import annotations

from dataclasses import dataclass

from quickquip.chat.archive import ChatArchive
from quickquip.llm.session import ParentCancelled
from quickquip.llm.store import LLMStore


@dataclass(frozen=True, slots=True)
class AutoDreamFence:
    """Immutable snapshot of archive identity and cleared watermark captured at run start."""

    group_id: str
    initial_archive_uuid: str
    initial_cleared_before_archive_id: int


def check_auto_dream_fence(
    store: LLMStore,
    chat_archive: ChatArchive,
    group_id: str,
    initial_archive_uuid: str,
    initial_cleared_before_archive_id: int,
) -> int:
    """Verify ``archive_uuid`` and ``cleared_before_archive_id`` against store and disk.

    Returns the verified ``cleared_before_archive_id`` watermark, or raises
    :class:`ParentCancelled` if the archive was replaced or ``/forget_all`` advanced it.
    """
    gid = str(group_id).strip()
    state = store.get_auto_dream_state(gid)
    state_uuid = str(state["archive_uuid"] or "").strip() if state is not None else ""
    state_cleared = int(state["cleared_before_archive_id"] or 0) if state is not None else 0
    if initial_archive_uuid and state_uuid != initial_archive_uuid:
        raise ParentCancelled("auto_dream_archive_uuid_changed")
    if state_cleared != int(initial_cleared_before_archive_id or 0):
        raise ParentCancelled("auto_dream_cleared_watermark_advanced")
    disk_uuid = str(chat_archive.read_archive_uuid() or "").strip()
    if initial_archive_uuid and disk_uuid != initial_archive_uuid:
        raise ParentCancelled("auto_dream_disk_archive_uuid_changed")
    return state_cleared


def assert_auto_dream_fence(
    store: LLMStore,
    chat_archive: ChatArchive,
    fence: AutoDreamFence,
) -> int:
    """Convenience wrapper accepting an :class:`AutoDreamFence` value object."""
    return check_auto_dream_fence(
        store,
        chat_archive,
        fence.group_id,
        fence.initial_archive_uuid,
        fence.initial_cleared_before_archive_id,
    )


__all__ = [
    "AutoDreamFence",
    "assert_auto_dream_fence",
    "check_auto_dream_fence",
]
