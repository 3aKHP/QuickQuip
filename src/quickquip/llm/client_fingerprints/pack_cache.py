"""Derive Responses cache affinity from authorized scope and the serialized static prefix."""
from __future__ import annotations

from hashlib import sha256
import json
from typing import TYPE_CHECKING
from uuid import UUID

from quickquip.llm.provider.owner import endpoint_fingerprint

if TYPE_CHECKING:
    from quickquip.llm.surface_plan import MCPBindingFingerprint


def _digest(parts: tuple) -> bytes:
    # Preserve wire order, including properties within tool schemas.
    return sha256(json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode()).digest()


def pack_scope(chat_type: str, scope: str, pack: str,
               bindings: list[MCPBindingFingerprint]) -> str | None:
    if not (chat_type and scope and pack and bindings):
        return None
    grants = sorted((b.alias, b.server_id, b.tool_name, b.schema_sha256, b.generation)
                    for b in bindings)
    return _digest((chat_type, scope, pack, grants)).hex()


def cache_uuid(scope: str, provider: str, url: str, placement: str, payload: dict) -> str | None:
    model = payload.get("model")
    tools = payload.get("tools")
    prompt = payload.get("instructions")
    if placement == "developer_input":
        items = payload.get("input")
        if not items or not isinstance(items[0], dict) or items[0].get("role") != "developer":
            return None
        prompt = items[0].get("content")
    elif placement != "instructions":
        return None
    if not (scope and provider and url and model and isinstance(prompt, str) and prompt and tools):
        return None
    digest = _digest((
        "quickquip.capability-pack-cache.v1", scope, provider, endpoint_fingerprint(url),
        model, placement, prompt, tools,
    ))
    # UUIDv8, RFC 9562 custom payload. Set version and variant explicitly on Python 3.11.
    raw = bytearray(digest[:16])
    raw[6] = 0x80 | (raw[6] & 0x0f)
    raw[8] = 0x80 | (raw[8] & 0x3f)
    return str(UUID(bytes=bytes(raw)))
