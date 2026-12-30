"""表情包候选召回：CJK 单字+二元 BM25、子串加分、同图冷却降权与时间轮换。"""

from __future__ import annotations

from collections.abc import Sequence
import hashlib
import time

from quickquip.common.bm25 import bm25_scores, tokenize_text
from quickquip.stickers.models import StickerCandidate, StickerRecord

_ROTATION_BUCKET_SECONDS = 1800.0


def _sticker_search_text(record: StickerRecord) -> str:
    parts = [
        record.label,
        record.emotion,
        " ".join(record.tags),
        record.desc,
        record.use_when,
    ]
    return " ".join(part for part in parts if part)


def _rotation_jitter(scope_key: str, sticker_id: int, now: float) -> float:
    bucket = int(now // _ROTATION_BUCKET_SECONDS)
    digest = hashlib.blake2b(
        f"{scope_key}:{sticker_id}:{bucket}".encode("utf-8"),
        digest_size=4,
    ).digest()
    return int.from_bytes(digest, "big") / float(0xFFFFFFFF)


def search_stickers(
    records: Sequence[StickerRecord],
    *,
    query: str = "",
    emotion: str = "",
    limit: int = 8,
) -> list[StickerCandidate]:
    """显式检索本会话可见表情（支持单字中文如「急」「乐」「典」「绷」「草」）。"""
    limit = max(1, int(limit))
    if not records:
        return []

    clean_query = query.strip()
    clean_emotion = emotion.strip()
    if not clean_query and not clean_emotion:
        ordered = sorted(
            records,
            key=lambda r: (-(r.use_count), -(r.updated_at), r.id),
        )
        return [StickerCandidate(record=r, score=1.0) for r in ordered[:limit]]

    combined_query = f"{clean_query} {clean_emotion}".strip()
    q_tokens = tokenize_text(combined_query[:1024], include_single_cjk=True)
    docs = [
        tokenize_text(_sticker_search_text(r), include_single_cjk=True)
        for r in records
    ]
    scores = bm25_scores(docs, q_tokens) if q_tokens else [0.0] * len(records)

    q_fold = clean_query.casefold()
    emo_fold = clean_emotion.casefold()

    candidates: list[StickerCandidate] = []
    for record, base_score in zip(records, scores):
        score = base_score
        if q_fold:
            if q_fold == record.label.casefold():
                score += 6.0
            elif q_fold in record.label.casefold():
                score += 3.0
            if any(q_fold == tag.casefold() for tag in record.tags):
                score += 4.0
            elif any(q_fold in tag.casefold() for tag in record.tags):
                score += 1.5
            if q_fold in record.desc.casefold() or q_fold in record.use_when.casefold():
                score += 1.0
        if emo_fold:
            rec_emo = record.emotion.casefold()
            if emo_fold == rec_emo:
                score += 4.0
            elif emo_fold in rec_emo or any(emo_fold in tag.casefold() for tag in record.tags):
                score += 2.0
        if score > 0.0:
            candidates.append(StickerCandidate(record=record, score=score))

    candidates.sort(key=lambda c: (-c.score, -c.record.use_count, c.record.id))
    return candidates[:limit]


def recall_envelope_candidates(
    records: Sequence[StickerRecord],
    *,
    scope_key: str,
    query: str,
    limit: int = 6,
    same_sticker_cooldown_seconds: float = 1800.0,
    now: float | None = None,
) -> list[StickerCandidate]:
    """为 Turn Envelope 召回有界候选池（叠加近期同图冷却排除/降权与半小时时间轮换）。"""
    limit = max(0, int(limit))
    if limit == 0 or not records:
        return []
    ts = time.time() if now is None else now

    # 排除仍在同图冷却窗内的表情，避免模型反复刷同一张梗图
    eligible = [
        r
        for r in records
        if r.last_used_at is None
        or same_sticker_cooldown_seconds <= 0
        or (ts - r.last_used_at) >= same_sticker_cooldown_seconds
    ]
    if not eligible:
        return []

    ranked = search_stickers(eligible, query=query, limit=max(limit * 3, 12))
    if ranked:
        scored = [
            StickerCandidate(
                record=c.record,
                score=c.score + 0.15 * _rotation_jitter(scope_key, c.record.id, ts),
            )
            for c in ranked
        ]
        scored.sort(key=lambda c: (-c.score, c.record.id))
        return scored[:limit]

    # 无关键词命中时，用时间轮换兜底少量高频/新图供氛围选择
    fallback = sorted(
        eligible,
        key=lambda r: (
            -(0.3 * min(r.use_count, 20) + _rotation_jitter(scope_key, r.id, ts)),
            r.id,
        ),
    )
    return [StickerCandidate(record=r, score=0.1) for r in fallback[:limit]]


def suggest_similar_labels(
    records: Sequence[StickerRecord],
    raw_query: str,
    *,
    limit: int = 3,
) -> list[str]:
    """send_sticker 未命中时返回最多 3 个近似候选对外标签。"""
    hits = search_stickers(records, query=raw_query, limit=limit)
    return [hit.record.display_label for hit in hits]


__all__ = [
    "recall_envelope_candidates",
    "search_stickers",
    "suggest_similar_labels",
]
