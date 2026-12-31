"""LLM 身份域：共享身份模型 re-export + 当轮信封的身份编排。

信封编排（参与者归并、被艾特/提及成员档案采集）是纯投影：输入身份索引、
可选成员档案服务与当轮消息材料，输出 ``build_turn_envelope`` 消费的
``participants`` / ``mention_profiles`` 字段；确定性输出，同输入同字节。
"""
from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from quickquip.common.identity import IdentityEntry, IdentityIndex, IdentityMatch

if TYPE_CHECKING:
    from quickquip.profiles.service import ProfileService

__all__ = [
    "IdentityEntry",
    "IdentityIndex",
    "IdentityMatch",
    "collect_known_participants",
    "collect_mention_profiles",
]


# 正文/存量历史中以数字形态出现的 @ 提及（@QQ123456），以及信封档案条目数
# 上限（名字在前、QQ 作配对键，见 docs/dev/llm-module.md §5.5）
_AT_QQ_PATTERN = re.compile(r"@QQ(\d{5,12})")
_MENTION_PROFILE_LIMIT = 5
_MAX_PARTICIPANT_FACTS = 3
_MAX_MENTION_FACTS = 3


def _active_fact_texts(eff: Any, *, limit: int) -> list[str]:
    if eff is None:
        return []
    result: list[str] = []
    for fact in getattr(eff, "facts", ()) or ():
        if getattr(fact, "status", "") != "active":
            continue
        content = str(getattr(fact, "content", "") or "").strip()
        if content:
            result.append(content)
            if len(result) >= limit:
                break
    return result


def collect_known_participants(
    identities: IdentityIndex,
    *,
    user_id: int | str,
    sender_name: str,
    history: list[dict[str, str]],
    recent_messages: list[dict[str, str]] | None = None,
    quoted_sender_name: str = "",
    quoted_user_id: str = "",
    profile_service: ProfileService | None = None,
    group_id: str = "",
) -> list[dict[str, Any]]:
    """归并当轮信封的参与者（触发者、引用对象、现场补丁与 history 的 user 行）。"""
    participants: list[dict[str, Any]] = []
    seen_user_ids: set[str] = set()
    scope_for_profile = str(group_id or "").strip()

    def _push(
        raw_user_id: int | str | None,
        raw_sender_name: str = "",
        raw_canonical_name: str = "",
    ) -> None:
        user_key = str(raw_user_id or "").strip()
        if user_key and not user_key.isdigit():
            # 合成触发源（boredom_timer/scheduled_timer 等）不是群成员，
            # 不进信封参与者（触发者本人与 history 合成行两路都过滤）
            return
        sender_value = raw_sender_name.strip()
        canonical_value = raw_canonical_name.strip()
        if not user_key and not sender_value:
            return
        dedupe_key = user_key or f"name:{sender_value}"
        if dedupe_key in seen_user_ids:
            return
        seen_user_ids.add(dedupe_key)

        is_registered = False
        bio = ""
        aliases: list[str] = []
        facts: list[str] = []

        if user_key:
            identity = identities.resolve_user(user_key, sender_value)
            if identity.is_registered:
                is_registered = True
                canonical_value = identity.canonical_name or canonical_value
                sender_value = sender_value or identity.sender_name or user_key
                bio = identity.note
                aliases = list(identity.aliases[:6])
            if profile_service is not None and scope_for_profile:
                eff = profile_service.get_member_by_qq(
                    scope_for_profile,
                    user_key,
                    include_hidden=False,
                    include_inactive_facts=False,
                )
                if eff is not None and eff.status == "active":
                    is_registered = True
                    canonical_value = eff.canonical_name or canonical_value
                    bio = eff.bio
                    aliases = list(eff.aliases[:6])
                    facts = _active_fact_texts(eff, limit=_MAX_PARTICIPANT_FACTS)

        entry: dict[str, Any] = {
            "user_id": user_key,
            "sender_name": sender_value or user_key,
            "canonical_name": canonical_value,
            "is_registered": is_registered,
        }
        if bio:
            entry["bio"] = bio
        if aliases:
            entry["aliases"] = aliases
        if facts:
            entry["facts"] = facts
        participants.append(entry)

    _push(user_id, sender_name)
    if quoted_sender_name or quoted_user_id:
        _push(quoted_user_id, quoted_sender_name)
    for item in recent_messages or []:
        _push(item.get("user_id", ""), item.get("sender_name", ""), item.get("canonical_name", ""))
    for item in history:
        if item.get("role") != "user":
            continue
        _push(item.get("user_id", ""), item.get("sender_name", ""), item.get("canonical_name", ""))
    return participants


def _is_matchable_literal_name(name: str) -> bool:
    cleaned = str(name or "").strip()
    if len(cleaned) < 2:
        return False
    if "*" in cleaned:
        return False
    if cleaned.isascii() and cleaned.isdigit():
        return False
    return True


def _longest_match_entries_in_texts(
    identities: IdentityIndex,
    texts: list[str],
    *,
    excluded_qqs: set[str],
    seen_entry_keys: set[str],
    remaining: int,
) -> list[IdentityEntry]:
    """正文 canonical_name / aliases 字面量最长匹配（含 0-QQ 成员）。

    按词长降序扫描，并对已命中区间占位防止长名命中后再滑落误匹配其子串短名。
    """
    if remaining <= 0 or not identities.entries:
        return []

    term_to_entries: dict[str, list[IdentityEntry]] = {}
    for entry in identities.entries:
        if not entry.canonical_name:
            continue
        if any(qq in excluded_qqs for qq in entry.qq_ids):
            continue
        for candidate in (entry.canonical_name, *entry.aliases):
            term = candidate.strip()
            if not _is_matchable_literal_name(term):
                continue
            bucket = term_to_entries.setdefault(term, [])
            if entry not in bucket:
                bucket.append(entry)

    if not term_to_entries:
        return []

    sorted_terms = sorted(term_to_entries.keys(), key=lambda t: (-len(t), t))
    matched: list[IdentityEntry] = []

    def _entry_key(entry: IdentityEntry) -> str:
        if entry.member_id:
            return f"id:{entry.member_id}"
        if entry.qq_ids:
            return f"qq:{entry.qq_ids[0]}"
        return f"name:{entry.canonical_name}"

    for raw_text in texts:
        if not raw_text or len(matched) >= remaining:
            break
        occupied = [False] * len(raw_text)
        for term in sorted_terms:
            if len(matched) >= remaining:
                break
            start = 0
            tlen = len(term)
            while True:
                idx = raw_text.find(term, start)
                if idx < 0:
                    break
                start = idx + 1
                if any(occupied[idx : idx + tlen]):
                    continue
                for pos in range(idx, idx + tlen):
                    occupied[pos] = True
                for entry in term_to_entries[term]:
                    key = _entry_key(entry)
                    if key in seen_entry_keys:
                        continue
                    seen_entry_keys.add(key)
                    matched.append(entry)
                    if len(matched) >= remaining:
                        break
                if len(matched) >= remaining:
                    break
    return matched


def collect_mention_profiles(
    identities: IdentityIndex,
    *,
    mentioned_qq_ids: list[str],
    prompt: str,
    quoted_text: str,
    forward_text: str,
    history: list[dict[str, object]],
    scene_patch: list[dict[str, str]] | None,
    current_user_id: str,
    quoted_user_id: str,
    profile_service: ProfileService | None = None,
    group_id: str = "",
) -> list[dict[str, Any]]:
    """收集被艾特或正文提及但未在窗口内发言的登记成员档案（信封注入用）。

    候选三路共用 ``_MENTION_PROFILE_LIMIT = 5``：
    1. 入口结构化采集的 ``mentioned_qq_ids``（当前消息，精确）
    2. 对 prompt/引用/转发/history/现场文本扫 ``@QQ 数字``（覆盖存量形态）
    3. 对上述文本按 ``canonical_name`` / ``aliases`` 做字面量最长匹配
       （len >= 2、非纯数字、无 ``*``、含 0-QQ 成员，承接旧词表称呼消歧）
    """
    visible: set[str] = set()
    for uid in (current_user_id, quoted_user_id):
        uid = str(uid or "").strip()
        if uid:
            visible.add(uid)
    for item in history or []:
        uid = str(item.get("user_id") or "").strip()
        if uid:
            visible.add(uid)
    for item in scene_patch or []:
        uid = str(item.get("user_id") or "").strip()
        if uid:
            visible.add(uid)

    candidates: list[str] = []

    def _push(qq: str) -> None:
        normalized = str(qq or "").strip()
        if normalized and normalized.isdigit() and normalized not in candidates:
            candidates.append(normalized)

    for qq in mentioned_qq_ids:
        _push(str(qq))
    scan_texts = [prompt, quoted_text, forward_text]
    for item in history or []:
        scan_texts.append(str(item.get("raw_content") or item.get("content") or ""))
    for item in scene_patch or []:
        scan_texts.append(str(item.get("text") or ""))
    for text in scan_texts:
        for match in _AT_QQ_PATTERN.finditer(text):
            _push(match.group(1))

    scope_for_profile = str(group_id or "").strip()
    profiles: list[dict[str, Any]] = []
    seen_entry_keys: set[str] = set()

    def _build_profile_dict(
        *,
        canonical_name: str,
        user_id: str,
        aliases: tuple[str, ...] | list[str],
        note: str,
        member_id: str = "",
    ) -> dict[str, Any]:
        eff = None
        if profile_service is not None and scope_for_profile:
            if member_id:
                eff = profile_service.get_member(
                    scope_for_profile,
                    member_id,
                    include_hidden=False,
                    include_inactive_facts=False,
                )
            elif user_id:
                eff = profile_service.get_member_by_qq(
                    scope_for_profile,
                    user_id,
                    include_hidden=False,
                    include_inactive_facts=False,
                )
        final_name = eff.canonical_name if eff is not None else canonical_name
        final_aliases = eff.aliases[:6] if eff is not None else tuple(aliases)[:6]
        final_note = eff.bio if eff is not None else note
        facts = _active_fact_texts(eff, limit=_MAX_MENTION_FACTS)
        record: dict[str, Any] = {
            "canonical_name": final_name,
            "user_id": user_id,
            "aliases": "、".join(final_aliases),
            "note": final_note,
        }
        if facts:
            record["facts"] = facts
        return record

    for qq in candidates:
        if qq in visible:
            continue
        match = identities.resolve_user(qq)
        if not match.is_registered or not match.canonical_name:
            continue
        entry = identities.by_qq.get(qq)
        entry_key = (
            f"id:{entry.member_id}"
            if (entry is not None and entry.member_id)
            else f"qq:{entry.qq_ids[0]}" if (entry is not None and entry.qq_ids) else f"qq:{qq}"
        )
        if entry_key in seen_entry_keys:
            continue
        seen_entry_keys.add(entry_key)
        profiles.append(
            _build_profile_dict(
                canonical_name=match.canonical_name,
                user_id=qq,
                aliases=match.aliases,
                note=match.note,
                member_id=entry.member_id if entry is not None else "",
            )
        )
        if len(profiles) >= _MENTION_PROFILE_LIMIT:
            break

    # 通道 3：正文 canonical_name / aliases 字面量最长匹配（含 0-QQ 成员）
    remaining = _MENTION_PROFILE_LIMIT - len(profiles)
    if remaining > 0:
        literal_entries = _longest_match_entries_in_texts(
            identities,
            scan_texts,
            excluded_qqs=visible,
            seen_entry_keys=seen_entry_keys,
            remaining=remaining,
        )
        for entry in literal_entries:
            primary_qq = entry.qq_ids[0] if entry.qq_ids else ""
            profiles.append(
                _build_profile_dict(
                    canonical_name=entry.canonical_name,
                    user_id=primary_qq,
                    aliases=entry.aliases,
                    note=entry.note,
                    member_id=entry.member_id,
                )
            )
            if len(profiles) >= _MENTION_PROFILE_LIMIT:
                break

    return profiles
