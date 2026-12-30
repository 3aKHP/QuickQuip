"""Markdown 记忆元数据与本地相关度计算。"""

from quickquip.common.bm25 import rank_documents, tokenize_text


BODY_LIMIT = 4096
TITLE_LIMIT = 64
DESCRIPTION_LIMIT = 160
DEFAULT_CAPACITY = 1000


def derive_metadata(content: str) -> tuple[str, str]:
    lines = [line.strip().lstrip("#").strip() for line in content.splitlines() if line.strip()]
    return (
        (next((line for line in lines if any(c.isalnum() for c in line)), "记忆"))[:TITLE_LIMIT],
        " ".join(lines)[:DESCRIPTION_LIMIT],
    )


def metadata(
    content: str,
    title: str | None = None,
    description: str | None = None,
    *,
    validate_body: bool = True,
) -> tuple[str, str]:
    if validate_body and (not content.strip() or len(content) > BODY_LIMIT):
        raise ValueError("记忆正文须为 1–4096 字符")
    derived_title, derived_description = derive_metadata(content)
    title = derived_title if title is None else title.strip()
    description = derived_description if description is None else description.strip()
    if not title or len(title) > TITLE_LIMIT or len(description) > DESCRIPTION_LIMIT:
        raise ValueError("标题须为 1–64 字符，描述最多 160 字符")
    return title, description


def tokens(text: str) -> list[str]:
    return tokenize_text(text, include_single_cjk=False)


def rank(items: list[dict], query: str) -> list[dict]:
    return rank_documents(
        items,
        query,
        text_getter=lambda item: " ".join(
            str(item.get(k, "")) for k in ("title", "description", "content_display")
        ),
        tie_breaker=lambda item: item["id"],
        include_single_cjk=False,
    )
