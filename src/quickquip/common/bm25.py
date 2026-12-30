"""通用 CJK + ASCII 分词与本地 BM25 相关度排序。

由长期记忆检索与表情包检索共用；归属 ``common`` 层以避免业务域间环依赖。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Sequence
import math
import re
from typing import TypeVar

T = TypeVar("T")

_ASCII_TOKEN_RE = re.compile(r"[a-z0-9_]+")
_CJK_SPAN_RE = re.compile(r"[\u3400-\u9fff]+")


def tokenize_text(
    text: str,
    *,
    include_single_cjk: bool = False,
) -> list[str]:
    """提取 ASCII 词元与中文二元组；可选保留单字中文以支持单字情绪/梗词检索。

    当 ``include_single_cjk=False`` 时，保持长期记忆既有纯二元分词口径；
    当 ``include_single_cjk=True`` 时：
    - 长度为 1 的中文片段直接产出该单字（如「急」「乐」「典」「绷」「草」）；
    - 长度 >= 2 的中文片段产出全部相邻二元组并附带去重单字以兼容单字查询。
    """
    if not text:
        return []
    result = _ASCII_TOKEN_RE.findall(text.casefold())
    for part in _CJK_SPAN_RE.findall(text):
        length = len(part)
        if length == 1:
            if include_single_cjk:
                result.append(part)
            continue
        result.extend(part[i : i + 2] for i in range(length - 1))
        if include_single_cjk:
            result.extend(part)
    return result


def bm25_scores(
    documents: Sequence[Sequence[str]],
    query_tokens: Sequence[str],
    *,
    k1: float = 1.2,
    b: float = 0.75,
) -> list[float]:
    """计算一组已分词文档针对查询词元的 BM25 得分列表（与 ``documents`` 等长）。"""
    terms = set(query_tokens)
    if not terms or not documents:
        return [0.0] * len(documents)

    counters = [Counter(doc) for doc in documents]
    lengths = [sum(counter.values()) for counter in counters]
    doc_count = len(counters)
    average = max(1.0, sum(lengths) / doc_count)
    frequencies = Counter(term for counter in counters for term in terms if term in counter)

    scores: list[float] = []
    for counter, length in zip(counters, lengths):
        score = 0.0
        for term in terms:
            tf = counter[term]
            if not tf:
                continue
            df = frequencies[term]
            idf = math.log(1.0 + (doc_count - df + 0.5) / (df + 0.5))
            score += idf * tf * (k1 + 1.0) / (tf + k1 * (1.0 - b + b * length / average))
        scores.append(score)
    return scores


def rank_documents(
    items: Sequence[T],
    query: str,
    *,
    text_getter: Callable[[T], str],
    tie_breaker: Callable[[T], object],
    include_single_cjk: bool = False,
    max_query_chars: int = 4096,
) -> list[T]:
    """按 BM25 得分降序返回得分大于 0 的条目。"""
    query_tokens = tokenize_text(
        query[:max_query_chars],
        include_single_cjk=include_single_cjk,
    )
    if not query_tokens or not items:
        return []
    docs = [
        tokenize_text(text_getter(item), include_single_cjk=include_single_cjk)
        for item in items
    ]
    scores = bm25_scores(docs, query_tokens)
    scored = [
        (score, item)
        for score, item in zip(scores, items)
        if score > 0.0
    ]
    scored.sort(key=lambda pair: (-pair[0], tie_breaker(pair[1])))
    return [item for _, item in scored]


__all__ = [
    "bm25_scores",
    "rank_documents",
    "tokenize_text",
]
