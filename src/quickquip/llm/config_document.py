"""Strict JSON exchange, reference validation and runtime configuration compilation."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, replace
import json
import logging
from pathlib import Path
import re
from typing import Any, Literal, NotRequired, TypedDict, get_type_hints
from urllib.parse import urlsplit, parse_qsl

from quickquip.common.config_utils import expand_env_value
from quickquip.common.http_client import (
    DEFAULT_PROXY_SCHEMES,
    UnsafeUrlError,
    is_cloud_metadata_hostname,
    is_cloud_metadata_ip,
    validate_http_url,
)
from quickquip.common.paths import CONFIG_DIR
from quickquip.llm import config as c
from quickquip.llm.config_errors import ConfigError
from quickquip.llm.client_fingerprints.body_policy import validate_body_overrides
from quickquip.llm.client_fingerprints.body_bindings import (
    CACHE_AFFINITY_FIELD, validate_body_binding_overrides,
)
from quickquip.llm.client_fingerprints.claude_policy import (
    ClaudeBodyPolicy, validate_claude_overrides,
)
from quickquip.llm.client_fingerprints.identity import (
    normalize_device_id, normalize_gemini_install_id,
)
from quickquip.llm.client_fingerprints.gemini_policy import (
    GeminiBodyPolicy, validate_gemini_overrides,
)
from quickquip.llm.config_fields import (
    SETTINGS,
    PARAMETER_TYPES,
    check_fields,
    check_provider_concurrency,
    check_value,
    parameters,
    reject,
    metadata,
)
from quickquip.llm.personas import load_personas
from quickquip.llm.responses_capabilities import (
    normalize_responses_instructions_placeholder,
    prompt_override_conflict,
)
from quickquip.llm.skills.parser import MAX_NAME_LENGTH, SKILL_NAME_PATTERN
from quickquip.llm.client_fingerprints.catalog import (
    PROTOCOLS, get_catalog, FingerprintRuntime, header_value, resolve_profile,
    validate_provider_headers,
)

__all__ = [
    "ConfigError",
    "empty_document",
    "restore_runtime_defaults",
    "upgrade_document",
    "validate_document",
    "sanitize_legacy_published_document",
    "compile_document",
    "compile_published_document",
    "metadata",
    "dependencies",
    "resolve_model_provider",
    "effective_parameters",
    "environment_occurrences",
    "environment_name_occurrence",
    "environment_references",
]
FORMAT_VERSION = 3
ROUTES = ("daily_summary", "daily_briefing", "weekly_report", "monthly_report")
_VARIABLE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_CAPABILITY_PACK_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
_SUBAGENT_ROLE_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_OCCURRENCE_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
_SECRET_KEY = re.compile(
    r"(?:(?:.*[-_])?authorization|x-api-key|key|api[_-]?key|access[_-]?token|"
    r"refresh[_-]?token|token|password|secret|cookie|.*[_-](?:token|secret|password|key))$",
    re.I,
)
_CACHE_KEY_PATH = re.compile(
    r"providers\[\d+\]\.(?:models\[\d+\]\.)?parameters\.extra_body\."
    + re.escape(CACHE_AFFINITY_FIELD) + r"\Z",
)


def empty_document() -> dict:
    settings = {name: asdict(cls()) for name, cls in SETTINGS.items()}
    for name in ROUTES:
        settings[name].pop("model_cascade")
    settings["group_history"].pop("recalled_visible_to_llm", None)
    return {
        "format_version": FORMAT_VERSION,
        "providers": [],
        "style_profiles": {},
        "pricing": [],
        "routes": {name: [] for name in ROUTES},
        "settings": settings,
    }



def restore_runtime_defaults(document: dict) -> None:
    """Restore fields introduced after existing managed snapshots were written."""
    if not isinstance(document, dict):
        return
    settings = document.get("settings")
    if not isinstance(settings, dict):
        return
    runtime = settings.get("runtime")
    if isinstance(runtime, dict):
        runtime.setdefault("group_max_concurrency", c.RuntimeConfig().group_max_concurrency)
        runtime.setdefault(
            "animated_media_collage_enabled",
            c.RuntimeConfig().animated_media_collage_enabled,
        )
    group_history = settings.get("group_history")
    if isinstance(group_history, dict) and group_history.get("recalled_visible_to_llm") is True:
        group_history.pop("recalled_visible_to_llm", None)
    settings.setdefault("stickers", asdict(c.StickersConfig()))
    settings.setdefault("subagents", asdict(c.SubAgentsConfig()))
    settings.setdefault("member_profiles", asdict(c.MemberProfilesConfig()))
    auto_dream_defaults = asdict(c.AutoDreamConfig())
    auto_dream = settings.setdefault("auto_dream", auto_dream_defaults)
    if isinstance(auto_dream, dict):
        auto_dream.setdefault("auto_create_members", auto_dream_defaults["auto_create_members"])
        auto_dream.setdefault(
            "auto_create_min_messages", auto_dream_defaults["auto_create_min_messages"]
        )
        auto_dream.setdefault(
            "auto_create_max_per_run", auto_dream_defaults["auto_create_max_per_run"]
        )
    settings.setdefault("capability_packs", asdict(c.CapabilityPacksConfig()))


RETIRED_TOOL_FIELDS = (
    "discovery_mode", "discovery_min_tools", "discovery_min_schema_tokens",
    "discovery_search_limit", "discovery_max_loaded_tools", "always_loaded",
)
RETIRED_TOOL_NAMES = ("tool_search", "tool_list")
RENAMED_TOOL_NAMES: dict[str, str] = {"get_identity": "member_profile"}


class DocumentUpgradeChange(TypedDict):
    kind: Literal[
        "converted", "unknown_provider_dropped", "ambiguous_dropped", "superseded_dropped",
        "unmatched_dropped", "duplicate_dropped", "retired_field_dropped", "retired_tool_dropped",
        "tool_renamed", "empty_replace_lifted_to_append",
    ]
    field_path: str
    model: NotRequired[str]
    provider_id: NotRequired[str]
    target_model: NotRequired[str]
    tool: NotRequired[str]
    target_tool: NotRequired[str]
    candidates: NotRequired[list[str]]


TOOL_UPGRADE_KINDS = frozenset({
    "retired_field_dropped", "retired_tool_dropped", "tool_renamed",
    "empty_replace_lifted_to_append",
})


def _remap_renamed_tools(enabled: list[Any]) -> tuple[list[Any], list[tuple[str, str]]]:
    remapped: list[Any] = []
    seen: set[str] = set()
    renames: list[tuple[str, str]] = []
    for item in enabled:
        if isinstance(item, str) and item in RENAMED_TOOL_NAMES:
            target = RENAMED_TOOL_NAMES[item]
            renames.append((item, target))
            if target not in seen:
                seen.add(target)
                remapped.append(target)
            continue
        if isinstance(item, str):
            if item not in seen:
                seen.add(item)
                remapped.append(item)
        else:
            remapped.append(item)
    return remapped, renames


def upgrade_document(document: Any) -> tuple[Any, list[DocumentUpgradeChange]]:
    """Upgrade historical documents without changing their stored representation."""
    if not isinstance(document, dict) or type(document.get("format_version")) is not int:
        return document, []
    if document["format_version"] not in (1, 2):
        return document, []
    doc = deepcopy(document)
    changes = _upgrade_pricing(doc) if doc["format_version"] == 1 else []
    settings = doc.setdefault("settings", {})
    if isinstance(settings, dict):
        tools = settings.setdefault("tools", {})
        if isinstance(tools, dict):
            for key in RETIRED_TOOL_FIELDS:
                if key in tools:
                    del tools[key]
                    changes.append({
                        "kind": "retired_field_dropped", "field_path": f"settings.tools.{key}",
                    })
            enabled = tools.get("enabled", [])
            if tools.get("enabled_mode") == "replace" and enabled == []:
                tools["enabled_mode"] = "append"
                changes.append({
                    "kind": "empty_replace_lifted_to_append",
                    "field_path": "settings.tools.enabled_mode",
                })
            if isinstance(enabled, list):
                filtered = [name for name in enabled if name not in RETIRED_TOOL_NAMES]
                changes.extend(
                    {"kind": "retired_tool_dropped", "field_path": "settings.tools.enabled",
                     "tool": name}
                    for name in enabled if name in RETIRED_TOOL_NAMES
                )
                remapped, renames = _remap_renamed_tools(filtered)
                tools["enabled"] = remapped
                changes.extend(
                    {"kind": "tool_renamed", "field_path": "settings.tools.enabled",
                     "tool": old_name, "target_tool": new_name}
                    for old_name, new_name in renames
                )
            for key, value in asdict(c.ToolsConfig()).items():
                tools.setdefault(key, value)
        packs = settings.setdefault("capability_packs", asdict(c.CapabilityPacksConfig()))
        if isinstance(packs, dict) and isinstance(packs.get("packs"), list):
            for pack in packs["packs"]:
                if isinstance(pack, dict):
                    pack.setdefault("instructions", "")
                    pack.setdefault("skills", [])
    doc["format_version"] = FORMAT_VERSION
    return doc, changes


def _upgrade_pricing(doc: dict) -> list[DocumentUpgradeChange]:
    """Assign historical catch-all prices to a unique provider where possible."""
    doc["format_version"] = 2
    prices = doc.get("pricing", [])
    providers = doc.get("providers", [])
    if not isinstance(prices, list) or not isinstance(providers, list):
        return []
    configured: dict[str, set] = {}
    for provider in providers:
        if isinstance(provider, dict) and isinstance(provider.get("id"), str):
            models = provider.get("models", [])
            names = [m.get("model") for m in models if isinstance(m, dict)] if isinstance(
                models, list
            ) else []
            configured[provider["id"]] = {name for name in names if isinstance(name, str)}
    specific = {
        (entry["provider_id"], entry["model"]): entry
        for entry in prices
        if isinstance(entry, dict)
        and isinstance(entry.get("provider_id"), str)
        and isinstance(entry.get("model"), str)
    }

    def rates(entry):
        return {k: v for k, v in entry.items() if k not in ("provider_id", "model")}

    kept, changes = [], []
    for index, entry in enumerate(prices):
        model = entry.get("model") if isinstance(entry, dict) else None
        provider_id = entry.get("provider_id") if isinstance(model, str) else None
        if isinstance(provider_id, str) and provider_id not in configured:
            # Format 1 never checked the owner; format 2 rejects prices of unknown providers.
            changes.append({"field_path": f"pricing[{index}]", "model": model,
                            "provider_id": provider_id, "kind": "unknown_provider_dropped"})
            continue
        if not isinstance(model, str) or provider_id is not None:
            kept.append(entry)
            continue
        base = {"field_path": f"pricing[{index}]", "model": model}
        # A catch-all row priced both "<provider>/<model>" of that provider and every
        # provider configuring the literal name; each meaning maps to one owner at most.
        targets = []
        prefix, _, rest = model.partition("/")
        if rest and prefix in configured:
            targets.append((prefix, rest))
        owners = sorted(pid for pid, names in configured.items() if model in names)
        unpriced = [pid for pid in owners if (pid, model) not in specific]
        if len(unpriced) == 1:
            targets.append((unpriced[0], model))
        elif unpriced:
            changes.append({**base, "kind": "ambiguous_dropped", "candidates": unpriced})
        elif not targets:
            kind = "superseded_dropped" if owners else "unmatched_dropped"
            changes.append({**base, "kind": kind, "candidates": owners})
        for target in targets:
            if target in specific:
                same = rates(specific[target]) == rates(entry)
                kind = "duplicate_dropped" if same else "superseded_dropped"
                changes.append({**base, "kind": kind, "provider_id": target[0]})
            else:
                converted = {**entry, "provider_id": target[0], "model": target[1]}
                specific[target] = converted
                kept.append(converted)
                changes.append({**base, "kind": "converted", "provider_id": target[0],
                                "target_model": target[1]})
    doc["pricing"] = kept
    return changes


def _object(value: Any, path: str, allowed: set[str] | None = None) -> dict:
    if not isinstance(value, dict):
        reject(path, "需要对象")
    if allowed is not None:
        for key in value:
            if key not in allowed:
                reject(f"{path}.{key}", "未知字段")
    return value


def _list(value: Any, path: str) -> list:
    if not isinstance(value, list):
        reject(path, "需要数组")
    return value


def _text(value: Any, path: str, *, nonempty=False) -> str:
    if not isinstance(value, str) or (nonempty and not value.strip()):
        reject(path, "需要非空字符串" if nonempty else "需要字符串")
    if "\x00" in value:
        reject(path, "字符串包含非法字符")
    return value


def _secrets(value: Any, path: str = "") -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            location = f"{path}.{key}" if path else key
            # This declared JSON field is cache affinity, outside the credential namespace.
            cache_key = key == CACHE_AFFINITY_FIELD and _CACHE_KEY_PATH.fullmatch(location)
            if _SECRET_KEY.fullmatch(key) and child and not cache_key:
                if not isinstance(child, str) or not _REFERENCE.search(child):
                    reject(location, "认证值须迁入根目录 .env 并保存变量引用", "literal_secret")
                residual = _REFERENCE.sub("", child).strip()
                if residual.lower() not in ("", "bearer", "basic"):
                    reject(location, "认证字段只允许环境变量引用", "literal_secret")
            _secrets(child, location)
    elif isinstance(value, list):
        for i, child in enumerate(value):
            _secrets(child, f"{path}[{i}]")
    elif isinstance(value, str):
        try:
            parts = urlsplit(value)
        except ValueError:
            reject(path, "地址格式无效")
        if parts.scheme not in ("http", "https"):
            return
        if parts.username or parts.password:
            reject(path, "地址中的认证值须使用独立变量引用", "literal_secret")
        for key, child in parse_qsl(parts.query):
            if _SECRET_KEY.fullmatch(key) and child:
                if not _REFERENCE.search(child) or _REFERENCE.sub("", child).strip():
                    reject(path, "地址中的认证值须完全使用环境变量引用", "literal_secret")


def environment_occurrences(value: Any, *, path: str = "") -> list[dict]:
    """Project ``${NAME}`` interpolation occurrences without exposing source values.

    Only interpolation references are collected here. Fields that declare an
    environment variable *name* (such as a provider's ``api_key_env``) hold plain
    strings, not references; callers project those explicitly through
    :func:`environment_name_occurrence` so nested same-key literals inside request
    bodies or child environments are never mistaken for root environment lookups.
    """
    occurrences = []

    def visit(child: Any, location: str) -> None:
        if isinstance(child, dict):
            for key, item in child.items():
                visit(item, f"{location}.{key}" if location else str(key))
        elif isinstance(child, list):
            for index, item in enumerate(child):
                visit(item, f"{location}[{index}]")
        elif isinstance(child, str):
            for match in _OCCURRENCE_REFERENCE.finditer(child):
                name = match.group(1)
                occurrences.append({
                    "name": name,
                    "path": location,
                    "raw_expression": f"${{{name}}}",
                    "default_present": match.group(2) is not None,
                    "kind": "interpolation",
                })

    visit(value, path)
    return occurrences


def environment_name_occurrence(value: Any, path: str) -> dict | None:
    """Project a declared environment variable name with runtime whitespace rules."""
    if not isinstance(value, str):
        return None
    name = value.strip()
    if not _VARIABLE.fullmatch(name):
        return None
    return {
        "name": name,
        "path": path,
        "raw_expression": name,
        "default_present": False,
        "kind": "configured_name",
    }


def environment_references(doc: dict) -> list[str]:
    found = set()

    def visit(value: Any, *, at_root: bool = False, in_provider: bool = False) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                if in_provider and key == "responses_instructions_placeholder":
                    continue
                if (
                    in_provider
                    and key == "api_key_env"
                    and isinstance(child, str)
                    and child.strip()
                ):
                    found.add(child.strip())
                if at_root and key == "providers" and isinstance(child, list):
                    for provider in child:
                        visit(provider, in_provider=True)
                else:
                    visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)
        elif isinstance(value, str):
            found.update(_REFERENCE.findall(value))

    visit(doc, at_root=True)
    return sorted(found)


def _validate_configured_url(
    raw_url: str,
    path: str,
    *,
    allowed_schemes: tuple[str, ...] = ("http", "https"),
    allow_userinfo: bool = False,
    reject_query_fragment: bool = False,
) -> None:
    if not raw_url:
        return
    if any(ch in raw_url for ch in "\r\n\t\x00") or "\\" in raw_url:
        reject(path, "地址包含非法字符")
    candidate = raw_url.strip()
    if "${" in candidate:
        templated = _OCCURRENCE_REFERENCE.sub("envref", candidate)
        if reject_query_fragment and ("?" in templated or "#" in templated):
            reject(path, "渠道地址禁止包含查询参数或片段")
        if "://" in templated:
            scheme = templated.split("://", 1)[0].lower()
            if scheme not in {item.lower() for item in allowed_schemes}:
                reject(path, f"地址无效：URL scheme not allowed: {scheme}")
        return
    try:
        normalized = validate_http_url(
            candidate,
            allowed_schemes=allowed_schemes,
            allow_userinfo=allow_userinfo,
        )
    except UnsafeUrlError as exc:
        reject(path, f"地址无效：{exc}")
    if is_cloud_metadata_hostname(normalized.host) or is_cloud_metadata_ip(normalized.host):
        reject(path, "禁止指向云元数据地址")
    if reject_query_fragment and (normalized.query or normalized.fragment):
        reject(path, "渠道地址禁止包含查询参数或片段")


_MCP_BLOCKED_ENV_KEYS = frozenset({
    "LD_PRELOAD",
    "LD_LIBRARY_PATH",
    "DYLD_INSERT_LIBRARIES",
    "DYLD_LIBRARY_PATH",
    "PYTHONPATH",
    "BASH_ENV",
    "ENV",
})
_MCP_NO_ENV_EXPAND_BY_TRANSPORT: dict[str, tuple[str, ...]] = {
    "stdio": ("command", "cwd"),
    "docker": ("image", "docker_command", "network", "container_workdir", "cwd"),
}
_MCP_CONTROL_CHARS = ("\x00", "\r", "\n")
_PROVIDER_CREDENTIAL_FIELDS = (
    "protocol",
    "base_url",
    "api_key_env",
    "headers",
    "fallback_urls",
    "proxy",
    "auth_method",
    "client_fingerprint",
)


def _check_no_control_chars(value: str, path: str) -> None:
    if any(ch in value for ch in _MCP_CONTROL_CHARS):
        reject(path, "字段包含非法控制字符")


_PathSegment = tuple[str, str | int]
_PathTuple = tuple[_PathSegment, ...]


def _extract_env_ref_occurrences(
    value: Any, prefix: _PathTuple = ()
) -> list[tuple[_PathTuple, tuple[str, ...]]]:
    """Collect typed-path (path_tuple, ordered_expressions) pairs for ${VAR}/${VAR:-default}."""
    occurrences: list[tuple[_PathTuple, tuple[str, ...]]] = []
    if isinstance(value, str):
        matches = tuple(match.group(0) for match in _OCCURRENCE_REFERENCE.finditer(value))
        if matches:
            occurrences.append((prefix, matches))
    elif isinstance(value, list):
        for idx, elem in enumerate(value):
            occurrences.extend(
                _extract_env_ref_occurrences(elem, (*prefix, ("index", idx)))
            )
    elif isinstance(value, dict):
        for key in sorted(value.keys(), key=str):
            occurrences.extend(
                _extract_env_ref_occurrences(value[key], (*prefix, ("key", str(key))))
            )
    return occurrences


def _check_no_blocked_env_refs(value: Any, path: str) -> None:
    from quickquip.environment.store import ADMIN_ONLY_SECRETS, is_blocked_variable

    if isinstance(value, str):
        for match in _OCCURRENCE_REFERENCE.finditer(value):
            ref = match.group(1)
            if ref.upper() in ADMIN_ONLY_SECRETS or is_blocked_variable(ref):
                reject(path, f"MCP 配置禁止引用受保护系统变量 {ref}")
    elif isinstance(value, list):
        for idx, elem in enumerate(value):
            _check_no_blocked_env_refs(elem, f"{path}[{idx}]")
    elif isinstance(value, dict):
        for k, v in value.items():
            _check_no_blocked_env_refs(v, f"{path}.{k}")


def _expand_mcp_server_for_runtime(server: dict) -> dict:
    """Expand env refs in allowed MCP fields (never executable/container-isolation fields)."""
    expanded = deepcopy(server)
    for field_name in (
        "env",
        "headers",
        "mounts",
        "url",
        "args",
        "docker_args",
        "include_tools",
        "exclude_tools",
        "allowed_tools",
        "tool_prefix",
        "protocol_version",
        "supported_protocol_versions",
    ):
        if field_name in expanded:
            expanded[field_name] = expand_env_value(expanded[field_name])
    return expanded


def _resolve_style_profile_name(
    provider_params: dict[str, Any],
    model_params: dict[str, Any] | None = None,
) -> str:
    """Match runtime style_profile lookup exactly (no whitespace stripping)."""
    raw = (
        model_params.get("style_profile")
        if isinstance(model_params, dict) and model_params.get("style_profile") is not None
        else provider_params.get("style_profile")
    )
    return raw if isinstance(raw, str) else ""


def _effective_provider_env_refs(
    provider: dict, doc: dict | None
) -> list[tuple[_PathTuple, tuple[str, ...]]]:
    """Collect typed-path env refs for provider params, per-model effective params, and styles.

    Keying per-model parameters and inherited-or-overridden style profiles by stable
    `model["model"]` identity ensures swapping model names or removing a model's plain
    style override (activating an inherited provider style containing ${ENV}) is detected.
    """
    styles = doc.get("style_profiles") if isinstance(doc, dict) else None
    if not isinstance(styles, dict):
        styles = {}
    refs: list[tuple[_PathTuple, tuple[str, ...]]] = []

    raw_p_params = provider.get("parameters")
    p_params = raw_p_params if isinstance(raw_p_params, dict) else {}
    refs.extend(
        _extract_env_ref_occurrences(raw_p_params, (("section", "provider_parameters"),))
    )
    p_style = _resolve_style_profile_name(p_params)
    if p_style and p_style in styles:
        refs.extend(
            _extract_env_ref_occurrences(
                styles[p_style],
                (("section", "provider_style_profile"), ("style_profile", p_style)),
            )
        )

    for idx, model_entry in enumerate(provider.get("models") or []):
        if not isinstance(model_entry, dict):
            refs.extend(
                _extract_env_ref_occurrences(
                    model_entry, (("section", "model_raw"), ("index", idx))
                )
            )
            continue
        model_id = str(model_entry.get("model") or "")
        model_prefix: _PathTuple = (("section", "model"), ("model", model_id))
        # Capture any non-parameter fields carrying env refs under the stable model identity.
        for key in sorted(model_entry.keys(), key=str):
            if key == "parameters":
                continue
            refs.extend(
                _extract_env_ref_occurrences(
                    model_entry[key], (*model_prefix, ("field", str(key)))
                )
            )
        raw_m_params = model_entry.get("parameters")
        m_params = raw_m_params if isinstance(raw_m_params, dict) else {}
        # Compute effective parameter map for this model (provider defaults + non-None overrides).
        effective_params: dict[str, Any] = {
            k: v for k, v in p_params.items() if v is not None
        }
        for k, v in m_params.items():
            if v is not None:
                effective_params[k] = v
        refs.extend(
            _extract_env_ref_occurrences(
                effective_params, (*model_prefix, ("section", "effective_parameters"))
            )
        )
        # Resolve effective style_profile (model override or inherited provider style).
        effective_style = _resolve_style_profile_name(p_params, m_params)
        if effective_style and effective_style in styles:
            refs.extend(
                _extract_env_ref_occurrences(
                    styles[effective_style],
                    (
                        *model_prefix,
                        ("section", "effective_style_profile"),
                        ("style_profile", effective_style),
                    ),
                )
            )
    return sorted(refs, key=lambda item: item[0])


def provider_credential_delivery_fingerprint(
    provider: dict | None, doc: dict | None = None
) -> dict | None:
    if not isinstance(provider, dict):
        return None
    fp: dict[str, Any] = {k: provider.get(k) for k in _PROVIDER_CREDENTIAL_FIELDS}
    # Normalize default client_fingerprint so omitted vs explicit "default" match.
    fp["client_fingerprint"] = (
        str(provider.get("client_fingerprint") or "default").strip() or "default"
    )
    # Resolve effective auth transport (e.g. Gemini header vs URL query).
    try:
        profile = resolve_profile(
            fp["client_fingerprint"],
            str(provider.get("protocol") or ""),
            None,
        )
        proto_fp = profile.for_protocol(str(provider.get("protocol") or ""))
        fp["_api_key_transport"] = getattr(proto_fp, "api_key_transport", None)
    except Exception:
        fp["_api_key_transport"] = None
    # Capture typed-path ${VAR}/${VAR:-default} refs across parameters, effective models, styles.
    fp["_param_env_refs"] = _effective_provider_env_refs(provider, doc)
    return fp


def provider_touches_credential_delivery(
    before_provider: dict | None,
    after_provider: dict | None,
    *,
    before_doc: dict | None = None,
    after_doc: dict | None = None,
) -> bool:
    return provider_credential_delivery_fingerprint(
        before_provider, before_doc
    ) != provider_credential_delivery_fingerprint(after_provider, after_doc)


def document_touches_sensitive_diff(before_doc: dict, after_doc: dict) -> bool:
    """Return True if changes alter MCP, provider credentials, or location-aware ${ENV} refs."""
    before_mcp = (before_doc.get("settings") or {}).get("mcp")
    after_mcp = (after_doc.get("settings") or {}).get("mcp")
    if before_mcp != after_mcp:
        return True
    if _extract_env_ref_occurrences(
        before_doc.get("style_profiles"), (("section", "style_profiles"),)
    ) != _extract_env_ref_occurrences(
        after_doc.get("style_profiles"), (("section", "style_profiles"),)
    ):
        return True
    before_providers = {
        p["id"]: provider_credential_delivery_fingerprint(p, before_doc)
        for p in before_doc.get("providers", [])
        if isinstance(p, dict) and "id" in p
    }
    after_providers = {
        p["id"]: provider_credential_delivery_fingerprint(p, after_doc)
        for p in after_doc.get("providers", [])
        if isinstance(p, dict) and "id" in p
    }
    return before_providers != after_providers


def _validate_mcp(raw: dict) -> dict:
    _object(raw, "settings.mcp", {"enabled", "servers"})
    check_value(raw.get("enabled", False), bool, "settings.mcp.enabled", "enabled")
    result = {"enabled": raw.get("enabled", False), "servers": []}
    seen = set()
    for i, server in enumerate(_list(raw.get("servers", []), "settings.mcp.servers")):
        path = f"settings.mcp.servers[{i}]"
        check_fields(server, c.MCPServerConfig, path)
        ident = _text(server.get("id"), path + ".id", nonempty=True)
        if ident in seen:
            reject(path + ".id", "MCP ID 重复")
        seen.add(ident)
        item = asdict(c.MCPServerConfig(**server))
        for key in ("transport", "negotiation", "pull_policy"):
            check_value(item[key], str, path + "." + key, "mcp." + key)
        for str_key in (
            "command",
            "cwd",
            "url",
            "image",
            "docker_command",
            "network",
            "container_workdir",
        ):
            val = item.get(str_key)
            if isinstance(val, str):
                _check_no_control_chars(val, f"{path}.{str_key}")
        for list_key in ("args", "docker_args", "mounts"):
            for idx, elem in enumerate(item.get(list_key) or []):
                if isinstance(elem, str):
                    _check_no_control_chars(elem, f"{path}.{list_key}[{idx}]")
        for map_key in ("env", "headers"):
            mapping = item.get(map_key) or {}
            for k, v in mapping.items():
                _check_no_control_chars(k, f"{path}.{map_key}.{k}")
                _check_no_control_chars(v, f"{path}.{map_key}.{k}")
                if map_key == "env":
                    if not _VARIABLE.fullmatch(k):
                        reject(f"{path}.env.{k}", "MCP 环境变量名格式无效")
                    if k.upper() in _MCP_BLOCKED_ENV_KEYS:
                        reject(f"{path}.env.{k}", f"MCP 禁止覆盖受保护运行变量 {k}")
        if result["enabled"] and item["enabled"]:
            _check_no_blocked_env_refs(item, path)
            active_no_expand = _MCP_NO_ENV_EXPAND_BY_TRANSPORT.get(item["transport"], ())
            for no_expand_key in active_no_expand:
                val = item.get(no_expand_key)
                if isinstance(val, str) and _OCCURRENCE_REFERENCE.search(val):
                    reject(
                        f"{path}.{no_expand_key}",
                        f"字段 {no_expand_key} 不支持环境变量展开",
                    )
            if item["transport"] == "stdio" and not item["command"].strip():
                reject(f"{path}.command", "启用 stdio MCP 时 command 不能为空")
            if item["transport"] == "docker":
                image_val = item["image"].strip()
                if not image_val or image_val.startswith("-"):
                    reject(f"{path}.image", "启用 docker MCP 时 image 必须非空且不能以 '-' 开头")
                dc_val = item["docker_command"].strip()
                if not dc_val or dc_val.startswith("-"):
                    reject(
                        f"{path}.docker_command",
                        "启用 docker MCP 时 docker_command 必须非空且不能以 '-' 开头",
                    )
        if item["url"]:
            _validate_configured_url(item["url"], path + ".url")
        if item["negotiation"] != "legacy":
            if item["transport"] != "http" or not item["supported_protocol_versions"]:
                reject(path, "auto/modern 协商需要 HTTP 与支持的协议版本")
        result["servers"].append(item)
    return result


def parse_capability_packs(raw: Any) -> c.CapabilityPacksConfig:
    path = "settings.capability_packs"
    _object(raw, path)
    options = {key: value for key, value in raw.items() if key != "packs"}
    check_fields(options, c.CapabilityPacksConfig, path)
    packs = []
    seen = set()
    claimed: set[tuple[str, str]] = set()
    for i, entry in enumerate(_list(raw.get("packs", []), f"{path}.packs")):
        location = f"{path}.packs[{i}]"
        check_fields(entry, c.CapabilityPackConfig, location)
        pack = c.CapabilityPackConfig(**entry)
        if not _CAPABILITY_PACK_ID.fullmatch(pack.id) or pack.id in seen:
            reject(location + ".id", "能力包 ID 须唯一且符合 [a-z0-9][a-z0-9_-]{0,31}")
        seen.add(pack.id)
        _text(pack.mcp_server_id, location + ".mcp_server_id", nonempty=True)
        check_value(pack.max_tools, int, location + ".max_tools", "capability_packs.pack.max_tools")
        allowed = pack.allowed_tools
        if (pack.enabled and not allowed) or any(not name.strip() for name in allowed):
            reject(location + ".allowed_tools", "启用的能力包须配置只读工具白名单，名单不得含空项")
        if len(allowed) > pack.max_tools:
            reject(location + ".allowed_tools", "工具白名单超出 max_tools")
        selectors = {(pack.mcp_server_id, name.strip()) for name in allowed}
        if claimed & selectors:
            reject(location + ".allowed_tools", "同一 MCP 工具只能归属一个能力包")
        claimed.update(selectors)
        if len(pack.instructions) > 4000:
            reject(location + ".instructions", "说明最多 4000 字符")
        if len(pack.skills) > 64 or len(set(pack.skills)) != len(pack.skills) or any(
            len(name) > MAX_NAME_LENGTH or not SKILL_NAME_PATTERN.fullmatch(name)
            for name in pack.skills
        ):
            reject(location + ".skills", "技能名须有效且唯一，最多 64 项")
        packs.append(pack)
    return c.CapabilityPacksConfig(**options, packs=packs)


def parse_subagents(raw: Any) -> c.SubAgentsConfig:
    path = "settings.subagents"
    _object(raw, path)
    options = {key: value for key, value in raw.items() if key != "roles"}
    check_fields(options, c.SubAgentsConfig, path, exclude=("roles",))
    roles_raw = _object(raw.get("roles", {}), f"{path}.roles")
    role_annotations = get_type_hints(c.SubAgentRoleConfig)
    roles: dict[str, c.SubAgentRoleConfig] = {}
    for role_id, role_entry in roles_raw.items():
        if not isinstance(role_id, str) or not _SUBAGENT_ROLE_ID.fullmatch(role_id):
            reject(
                f"{path}.roles.{role_id}",
                "SubAgent 角色 ID 须符合 ^[a-z0-9][a-z0-9_-]{0,31}$",
            )
        location = f"{path}.roles.{role_id}"
        _object(role_entry, location, set(role_annotations))
        for key, value in role_entry.items():
            check_value(
                value,
                role_annotations[key],
                f"{location}.{key}",
                f"subagents.role.{key}",
            )
        roles[role_id] = c.SubAgentRoleConfig(**role_entry)
    return c.SubAgentsConfig(**options, roles=roles)


def _validate_prompt_placement(provider: dict, path: str) -> None:
    if provider["protocol"] != "openai_responses":
        return
    base = provider["parameters"]
    placement = base.get("responses_system_prompt_placement") or "instructions"
    body = base.get("extra_body") or {}
    if key := prompt_override_conflict(placement, body):
        reject(f"{path}.parameters.extra_body.{key}", "developer_input 模式禁止覆盖此字段")
    for i, model in enumerate(provider["models"]):
        params = model["parameters"]
        effective = params.get("responses_system_prompt_placement") or placement
        # An explicit empty object replaces the provider's entire extra_body.
        inherit = params.get("extra_body") is None
        if key := prompt_override_conflict(effective, body if inherit else params["extra_body"]):
            location = path if inherit else f"{path}.models[{i}]"
            reject(
                f"{location}.parameters.extra_body.{key}",
                f"模型 {model['model']} 使用 developer_input，禁止覆盖此字段",
            )


def validate_document(
    document: Any,
    *,
    config_dir: Path | None = None,
    skills_root: Path | str | None = None,
    check_skills_filesystem: bool = True,
) -> dict:
    """Normalize a complete replacement; no secret expansion or silent clamping."""
    allowed = {"format_version", "providers", "style_profiles", "pricing", "routes", "settings"}
    _object(document, "", allowed)
    document, _ = upgrade_document(document)
    version = document.get("format_version")
    if type(version) is not int or version != FORMAT_VERSION:
        reject("format_version", "不支持的配置交换格式", "unsupported_format")
    _secrets(document)
    # Enforce JSON and reject NaN, unserializable objects and deep non-string key coercion.
    try:
        doc = json.loads(json.dumps(document, ensure_ascii=False, allow_nan=False))
    except (ValueError, TypeError, RecursionError):
        reject("", "配置须为合法 JSON")
    output = empty_document()
    styles = _object(doc.get("style_profiles", {}), "style_profiles")
    for key, value in styles.items():
        _text(key, "style_profiles", nonempty=True)
        _text(value, f"style_profiles.{key}")
    output["style_profiles"] = styles
    providers = _list(doc.get("providers", []), "providers")
    ids = set()
    models = {}
    for i, raw in enumerate(providers):
        path = f"providers[{i}]"
        _object(
            raw,
            path,
            {
                "id",
                "protocol",
                "base_url",
                "api_key_env",
                "default_model",
                "enabled",
                "client_fingerprint",
                "headers",
                "fallback_urls",
                "max_concurrency",
                "responses_capability_pack_cache",
                "responses_hosted_search",
                "responses_image_generation",
                "responses_web_run_token_budget",
                "responses_instructions_placeholder",
                "proxy",
                "auth_method",
                "parameters",
                "models",
                "aliases",
            },
        )
        ident = _text(raw.get("id"), path + ".id", nonempty=True)
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", ident) or ident in ids:
            reject(path + ".id", "渠道 ID 须唯一且仅含字母、数字、点、下划线及连字符")
        ids.add(ident)
        if raw.get("protocol") not in PROTOCOLS:
            reject(path + ".protocol", "不支持的协议")
        for key in ("base_url", "api_key_env", "default_model"):
            _text(raw.get(key), path + "." + key, nonempty=True)
        if not _VARIABLE.fullmatch(raw["api_key_env"]):
            reject(path + ".api_key_env", "需要环境变量名称")
        if raw.get("auth_method", "api_key") not in ("api_key", "bearer"):
            reject(path + ".auth_method", "认证方式无效")
        base = {
            "enabled": True,
            "client_fingerprint": "default",
            "headers": {},
            "fallback_urls": [],
            "max_concurrency": None,
            "proxy": "",
            "auth_method": "api_key",
            "aliases": [],
            "parameters": {},
        }
        base.update(raw)
        check_value(base["enabled"], bool, path + ".enabled", "enabled")
        check_value(base["headers"], dict[str, str], path + ".headers", "headers")
        _text(base["client_fingerprint"], path + ".client_fingerprint", nonempty=True)
        profile = resolve_profile(base["client_fingerprint"], base["protocol"],
                                  Path(config_dir) if config_dir is not None else CONFIG_DIR)
        cache = base.get("responses_capability_pack_cache", False)
        cache_path = path + ".responses_capability_pack_cache"
        check_value(cache, bool, cache_path, "responses_capability_pack_cache")
        if cache and (base["protocol"] != "openai_responses" or not profile.supports_pack_cache):
            reject(cache_path, "能力包缓存复用需要 Responses 和内置 Codex 或协议默认指纹")
        if not cache:
            base.pop("responses_capability_pack_cache", None)
        hosted_search = base.get("responses_hosted_search", True)
        hosted_path = path + ".responses_hosted_search"
        check_value(hosted_search, bool, hosted_path, "responses_hosted_search")
        if not hosted_search and base["protocol"] != "openai_responses":
            reject(hosted_path, "关闭 Responses 托管搜索仅适用于 openai_responses 协议")
        if hosted_search:
            base.pop("responses_hosted_search", None)
        image_generation = base.get("responses_image_generation", True)
        image_path = path + ".responses_image_generation"
        check_value(image_generation, bool, image_path, "responses_image_generation")
        if not image_generation and base["protocol"] != "openai_responses":
            reject(image_path, "关闭 Responses 托管生图仅适用于 openai_responses 协议")
        if image_generation:
            base.pop("responses_image_generation", None)
        web_run_budget = base.get("responses_web_run_token_budget")
        web_run_budget_path = path + ".responses_web_run_token_budget"
        check_value(
            web_run_budget, int | None, web_run_budget_path, "responses_web_run_token_budget",
        )
        if web_run_budget is not None and base["protocol"] != "openai_responses":
            reject(web_run_budget_path, "web.run 回填预算仅适用于 openai_responses 协议")
        if web_run_budget is None:
            base.pop("responses_web_run_token_budget", None)
        placeholder_path = path + ".responses_instructions_placeholder"
        try:
            placeholder = normalize_responses_instructions_placeholder(
                base.get("responses_instructions_placeholder"),
                protocol=base["protocol"],
            )
        except ValueError as exc:
            reject(placeholder_path, str(exc))
        if placeholder:
            base["responses_instructions_placeholder"] = placeholder
        else:
            base.pop("responses_instructions_placeholder", None)
        validate_provider_headers(base["headers"], path + ".headers", profile=profile,
                                  protocol=base["protocol"])
        check_value(base["fallback_urls"], list[str], path + ".fallback_urls", "fallback_urls")
        _validate_configured_url(
            base["base_url"], path + ".base_url", reject_query_fragment=True
        )
        for fb_idx, fb_url in enumerate(base["fallback_urls"]):
            _validate_configured_url(
                fb_url, f"{path}.fallback_urls[{fb_idx}]", reject_query_fragment=True
            )
        check_provider_concurrency(base["max_concurrency"], path + ".max_concurrency")
        _text(base["proxy"], path + ".proxy")
        if base["proxy"]:
            _validate_configured_url(
                base["proxy"],
                path + ".proxy",
                allowed_schemes=DEFAULT_PROXY_SCHEMES,
                allow_userinfo=True,
            )
        parameters(base["parameters"], path + ".parameters")
        validate_body_binding_overrides(
            profile.for_protocol(base["protocol"]).body_bindings,
            base["parameters"].get("extra_body") or {}, path + ".parameters.extra_body",
        )
        body_policy = profile.for_protocol(base["protocol"]).body
        if isinstance(body_policy, ClaudeBodyPolicy):
            validate_claude_overrides(body_policy, base["parameters"].get("extra_body") or {},
                                      path + ".parameters.extra_body")
        elif isinstance(body_policy, GeminiBodyPolicy):
            validate_gemini_overrides(base["parameters"].get("extra_body") or {},
                                      path + ".parameters.extra_body")
        elif body_policy is not None:
            validate_body_overrides(base["parameters"].get("extra_body") or {},
                                    path + ".parameters.extra_body")
        names = set()
        entries = []
        for j, entry in enumerate(_list(raw.get("models", []), path + ".models")):
            location = f"{path}.models[{j}]"
            _object(entry, location, {"model", "enabled", "vision", "context_window", "parameters"})
            name = _text(entry.get("model"), location + ".model", nonempty=True)
            if name in names:
                reject(location + ".model", "模型名重复")
            names.add(name)
            model = {"enabled": True, "vision": True, "context_window": None, "parameters": {}}
            model.update(entry)
            for key in ("enabled", "vision"):
                check_value(model[key], bool, location + "." + key, key)
            capacity = model["context_window"]
            if capacity is not None and (type(capacity) is not int or capacity < 1024):
                reject(location + ".context_window", "模型容量须为至少 1024 的整数或 null")
            parameters(model["parameters"], location + ".parameters")
            validate_body_binding_overrides(
                profile.for_protocol(base["protocol"]).body_bindings,
                model["parameters"].get("extra_body") or {}, location + ".parameters.extra_body",
            )
            if isinstance(body_policy, ClaudeBodyPolicy):
                validate_claude_overrides(body_policy, model["parameters"].get("extra_body") or {},
                                          location + ".parameters.extra_body")
            elif isinstance(body_policy, GeminiBodyPolicy):
                validate_gemini_overrides(model["parameters"].get("extra_body") or {},
                                          location + ".parameters.extra_body")
            elif body_policy is not None:
                validate_body_overrides(model["parameters"].get("extra_body") or {},
                                        location + ".parameters.extra_body")
            entries.append(model)
        base["models"] = entries
        _validate_prompt_placement(base, path)
        models[ident] = names
        if base["default_model"] not in names:
            reject(path + ".default_model", "默认模型不存在", "dependency_conflict")
        aliases = set()
        for j, alias in enumerate(_list(base["aliases"], path + ".aliases")):
            location = f"{path}.aliases[{j}]"
            _object(alias, location, {"alias", "model"})
            name = _text(alias.get("alias"), location + ".alias", nonempty=True)
            if name in aliases or name in names:
                reject(location + ".alias", "别名重复或与模型名冲突")
            aliases.add(name)
            if alias.get("model") not in names:
                reject(location + ".model", "别名目标不存在", "dependency_conflict")
        for request in [base["parameters"], *[m["parameters"] for m in entries]]:
            style = request.get("style_profile")
            if style and style not in styles:
                reject(path + ".parameters.style_profile", "风格引用不存在", "dependency_conflict")
        output["providers"].append(base)
    raw_settings = _object(doc.get("settings", {}), "settings", set(SETTINGS))
    for name, cls in SETTINGS.items():
        raw = raw_settings.get(name, {})
        if name == "mcp":
            output["settings"][name] = _validate_mcp(raw)
        elif name == "capability_packs":
            output["settings"][name] = asdict(parse_capability_packs(raw))
        elif name == "subagents":
            output["settings"][name] = asdict(parse_subagents(raw))
        else:
            resolved_skills_root = (
                (
                    Path(skills_root)
                    if skills_root is not None
                    else (Path(config_dir).parent / "skills" if config_dir is not None else None)
                )
                if name == "skills"
                else None
            )
            check_fields(
                raw,
                cls,
                "settings." + name,
                exclude=("model_cascade",),
                skills_root=resolved_skills_root,
                check_skills_filesystem=check_skills_filesystem,
            )
            output["settings"][name].update(raw)
            if (
                name == "group_history"
                and output["settings"]["group_history"].get("recalled_visible_to_llm", True) is True
            ):
                output["settings"]["group_history"].pop("recalled_visible_to_llm", None)
    rt = output["settings"]["runtime"]
    header_value(rt["client_cluster"], "settings.runtime.client_cluster")
    rt["claude_code_device_id"] = normalize_device_id(rt["claude_code_device_id"])
    rt["gemini_cli_install_id"] = normalize_gemini_install_id(rt["gemini_cli_install_id"])
    if rt["default_provider"] is not None and rt["default_provider"] not in ids:
        reject("settings.runtime.default_provider", "默认渠道不存在", "dependency_conflict")
    if rt["enabled"] and not providers:
        reject("settings.runtime.enabled", "启用 LLM 需要至少一个渠道")
    if rt["reply_split_threshold_chars"] > rt["reply_chunk_max_chars"]:
        reject("settings.runtime.reply_split_threshold_chars", "拆分阈值不能超过分段上限")
    routes = _object(doc.get("routes", {}), "routes", set(ROUTES))
    for name in ROUTES:
        output["routes"][name] = _list(routes.get(name, []), "routes." + name)
        for j, entry in enumerate(output["routes"][name]):
            location = f"routes.{name}[{j}]"
            if entry == "@default":
                continue
            _reference(entry, models, location)
    for name in ("quick_judge", "image_preprocessing"):
        selection = output["settings"][name]
        if selection["provider_id"]:
            _reference(
                {"provider_id": selection["provider_id"], "model": selection["model"]},
                models,
                "settings." + name,
                allow_default=True,
            )
        elif selection["model"]:
            reject("settings." + name + ".provider_id", "指定模型需要渠道")
    # #72 调查执行器引用（R11）：显式 provider 必须存在；同时填 provider/model
    # 时引用必须可解析（仅 model 跟随父渠道在运行时解析，此处不校验）。
    investigation = output["settings"]["group_history"]
    if investigation["investigation_provider_id"]:
        if investigation["investigation_provider_id"] not in ids:
            reject(
                "settings.group_history.investigation_provider_id",
                "调查执行器引用的渠道不存在",
                "dependency_conflict",
            )
        if investigation["investigation_model"]:
            _reference(
                {
                    "provider_id": investigation["investigation_provider_id"],
                    "model": investigation["investigation_model"],
                },
                models,
                "settings.group_history",
                allow_default=True,
            )
    # 表情包旁路/后台打标 VLM 路由校验：禁止空 provider_id + 非空 model，
    # 且显式指向的模型（或该渠道默认模型）必须具备视觉能力。
    stickers_cfg = output["settings"]["stickers"]
    if stickers_cfg["vlm_provider_id"]:
        _reference(
            {
                "provider_id": stickers_cfg["vlm_provider_id"],
                "model": stickers_cfg["vlm_model"],
            },
            models,
            "settings.stickers",
            allow_default=True,
        )
        vlm_provider = next(
            (p for p in output["providers"] if p["id"] == stickers_cfg["vlm_provider_id"]),
            None,
        )
        if vlm_provider is not None:
            target_model_name = stickers_cfg["vlm_model"] or vlm_provider["default_model"]
            target_entry = next(
                (m for m in vlm_provider["models"] if m["model"] == target_model_name),
                None,
            )
            if target_entry is not None and not target_entry.get("vision", True):
                reject(
                    "settings.stickers.vlm_model",
                    "表情包打标 VLM 须选择具备视觉能力的模型",
                    "vision_required",
                )
    elif stickers_cfg["vlm_model"]:
        reject("settings.stickers.vlm_provider_id", "指定模型需要渠道")
    subagents_cfg = output["settings"]["subagents"]
    if subagents_cfg["default_provider_id"]:
        _reference(
            {
                "provider_id": subagents_cfg["default_provider_id"],
                "model": subagents_cfg["default_model"],
            },
            models,
            "settings.subagents",
            allow_default=True,
        )
    elif subagents_cfg["default_model"]:
        reject("settings.subagents.default_provider_id", "指定模型需要渠道")
    for role_id, role_cfg in subagents_cfg["roles"].items():
        role_path = f"settings.subagents.roles.{role_id}"
        if role_cfg["provider_id"]:
            _reference(
                {
                    "provider_id": role_cfg["provider_id"],
                    "model": role_cfg["model"],
                },
                models,
                role_path,
                allow_default=True,
            )
        elif role_cfg["model"]:
            reject(f"{role_path}.provider_id", "指定模型需要渠道")
    capabilities = output["settings"]["capability_packs"]
    pinned = output["settings"]["tools"]["pinned_packs"]
    if len(set(pinned)) != len(pinned) or set(pinned) - {p["id"] for p in capabilities["packs"]}:
        reject("settings.tools.pinned_packs", "固定到主面的能力包须存在且不能重复")
    if set(output["settings"]["tools"]["enabled"]) & set(RETIRED_TOOL_NAMES):
        reject("settings.tools.enabled", "工具列表包含已退役的工具")
    for old_name, new_name in RENAMED_TOOL_NAMES.items():
        if old_name in output["settings"]["tools"]["enabled"]:
            reject(
                "settings.tools.enabled",
                f"工具 {old_name} 已更名为 {new_name}，请改用 {new_name}",
            )
    if capabilities["provider_id"]:
        _reference(
            {key: capabilities[key] for key in ("provider_id", "model")},
            models,
            "settings.capability_packs",
            allow_default=True,
        )
    if capabilities["enabled"]:
        server_ids = {server["id"] for server in output["settings"]["mcp"]["servers"]}
        for i, pack in enumerate(capabilities["packs"]):
            if pack["enabled"] and pack["mcp_server_id"] not in server_ids:
                reject(
                    f"settings.capability_packs.packs[{i}].mcp_server_id",
                    "能力包引用的 MCP 服务器不存在",
                    "dependency_conflict",
                )
    seen_prices = set()
    for i, entry in enumerate(_list(doc.get("pricing", []), "pricing")):
        location = f"pricing[{i}]"
        _object(entry, location, {"provider_id", "model", *asdict(c.PricingRates())})
        _text(entry.get("model"), location + ".model", nonempty=True)
        provider = _text(entry.get("provider_id"), location + ".provider_id", nonempty=True)
        if provider not in ids:
            reject(location + ".provider_id", "价格规则引用的渠道不存在", "dependency_conflict")
        price_id = (provider, entry["model"])
        if price_id in seen_prices:
            reject(location, "价格规则重复")
        seen_prices.add(price_id)
        rates = {k: v for k, v in entry.items() if k not in ("provider_id", "model")}
        check_fields(rates, c.PricingRates, location)
        for key, value in rates.items():
            if key.endswith("per_mtok") and value is not None and value < 0:
                reject(location + "." + key, "价格须为非负数或 null")
        output["pricing"].append(
            {"provider_id": provider, "model": entry["model"], **asdict(c.PricingRates(**rates))}
        )
    _validate_epoch_graph(output)
    return output


def _reference(entry: Any, models: dict, path: str, *, allow_default=False) -> None:
    _object(entry, path, {"provider_id", "model"})
    provider, model = entry.get("provider_id"), entry.get("model")
    if provider not in models or (
        model not in models[provider] and not (allow_default and model == "")
    ):
        reject(path, "渠道或模型引用不存在", "dependency_conflict", {"reference": entry})


def _validate_epoch_graph(doc: dict) -> None:
    runtime = c.RuntimeConfig(**doc["settings"]["runtime"])
    config = c.LLMConfig(runtime=runtime)
    pairs = c._EPOCH_OVERRIDE_PAIRS
    from quickquip.llm.epoch import EpochParams

    def valid(overrides: dict, path: str) -> None:
        values = {
            p: overrides.get(k) if overrides.get(k) is not None else getattr(runtime, k)
            for k, p in pairs
        }
        if not c._epoch_params_valid(EpochParams(**values)):
            reject(path, "纪元参数须满足 0 < cold_target < cold_trigger ≤ hot_target < cap")

    valid({}, "settings.runtime")
    del config
    for provider in doc["providers"]:
        valid(provider["parameters"], f"providers.{provider['id']}.parameters")
        for model in provider["models"]:
            merged = {k: v for k, v in provider["parameters"].items() if v is not None}
            merged.update({k: v for k, v in model["parameters"].items() if v is not None})
            valid(merged, f"providers.{provider['id']}.models.{model['model']}.parameters")


def dependencies(document: dict) -> list[dict]:
    """List config edges using public identities, including disabled features."""
    edges = []

    def edge(path: str, provider: str, model: str | None = None) -> None:
        target = {"provider_id": provider}
        if model:
            target["model"] = model
        edges.append({"field_path": path, "target": target})

    rt = document["settings"]["runtime"]
    if rt["default_provider"]:
        edge("settings.runtime.default_provider", rt["default_provider"])
    for name, entries in document["routes"].items():
        for i, entry in enumerate(entries):
            if entry != "@default":
                edge(f"routes.{name}[{i}]", entry["provider_id"], entry["model"])
    for name in ("quick_judge", "image_preprocessing"):
        s = document["settings"][name]
        if s["provider_id"]:
            edge("settings." + name, s["provider_id"], s["model"])
    history = document["settings"]["group_history"]
    if history["investigation_provider_id"]:
        edge(
            "settings.group_history",
            history["investigation_provider_id"],
            history["investigation_model"] or None,
        )
    stickers_cfg = document["settings"].get("stickers", {})
    if stickers_cfg.get("vlm_provider_id"):
        edge(
            "settings.stickers",
            stickers_cfg["vlm_provider_id"],
            stickers_cfg.get("vlm_model") or None,
        )
    subagents_cfg = document["settings"].get("subagents", {})
    if subagents_cfg.get("default_provider_id"):
        edge(
            "settings.subagents",
            subagents_cfg["default_provider_id"],
            subagents_cfg.get("default_model") or None,
        )
    for role_id, role_cfg in sorted((subagents_cfg.get("roles") or {}).items()):
        if isinstance(role_cfg, dict) and role_cfg.get("provider_id"):
            edge(
                f"settings.subagents.roles.{role_id}",
                role_cfg["provider_id"],
                role_cfg.get("model") or None,
            )
    capabilities = document["settings"].get("capability_packs", {})
    if capabilities.get("provider_id"):
        edge("settings.capability_packs", capabilities["provider_id"], capabilities.get("model"))
    for provider in document["providers"]:
        pid = provider["id"]
        edge(f"providers.{pid}.default_model", pid, provider["default_model"])
        for alias in provider["aliases"]:
            edge(f"providers.{pid}.aliases.{alias['alias']}", pid, alias["model"])
        for location, params in [
            (f"providers.{pid}.parameters", provider["parameters"]),
            *[
                (f"providers.{pid}.models.{m['model']}.parameters", m["parameters"])
                for m in provider["models"]
            ],
        ]:
            if params.get("style_profile"):
                edges.append(
                    {
                        "field_path": location + ".style_profile",
                        "target": {"style_profile": params["style_profile"]},
                    }
                )
    return edges


logger = logging.getLogger(__name__)


def compile_document(
    document: dict,
    config_dir: Path | str | None = None,
    revision=0,
    *,
    skills_root: Path | str | None = None,
    check_skills_filesystem: bool = True,
) -> c.LLMConfig:
    doc = validate_document(
        document,
        config_dir=config_dir,
        skills_root=skills_root,
        check_skills_filesystem=check_skills_filesystem,
    )
    directory = Path(config_dir) if config_dir is not None else CONFIG_DIR
    get_catalog(directory)
    config = c.LLMConfig(revision=revision, source_path=directory / "managed/config.db")
    for name, cls in SETTINGS.items():
        if name == "mcp":
            mcp = doc["settings"][name]
            config.mcp = c.MCPConfig(
                enabled=mcp["enabled"],
                servers=[
                    c.MCPServerConfig(
                        **(
                            _expand_mcp_server_for_runtime(s)
                            if mcp["enabled"] and s["enabled"]
                            else deepcopy(s)
                        )
                    )
                    for s in mcp["servers"]
                ],
            )
        elif name == "capability_packs":
            raw = doc["settings"][name].copy()
            packs = [c.CapabilityPackConfig(**pack) for pack in raw.pop("packs")]
            config.capability_packs = c.CapabilityPacksConfig(**raw, packs=packs)
        elif name == "subagents":
            raw = deepcopy(doc["settings"][name])
            roles = {
                role_id: c.SubAgentRoleConfig(**role_data)
                for role_id, role_data in raw.pop("roles", {}).items()
            }
            config.subagents = c.SubAgentsConfig(**raw, roles=roles)
        else:
            setattr(config, name, cls(**deepcopy(doc["settings"][name])))
    config.personas = load_personas(directory / "personas")
    config.style_profiles = deepcopy(expand_env_value(doc["style_profiles"]))
    for raw in doc["providers"]:
        fixed = {
            k: expand_env_value(raw[k])
            for k in (
                "id",
                "protocol",
                "base_url",
                "api_key_env",
                "default_model",
                "enabled",
                "client_fingerprint",
                "headers",
                "fallback_urls",
                "max_concurrency",
                "proxy",
                "auth_method",
            )
        }
        values = {k: expand_env_value(v) for k, v in raw["parameters"].items() if v is not None}
        profile = values.pop("style_profile", "")
        append = values.get("style_overrides", "")
        fixed["responses_capability_pack_cache"] = raw.get("responses_capability_pack_cache", False)
        fixed["responses_hosted_search"] = raw.get("responses_hosted_search", True)
        fixed["responses_image_generation"] = raw.get("responses_image_generation", True)
        fixed["responses_web_run_token_budget"] = raw.get("responses_web_run_token_budget")
        fixed["responses_instructions_placeholder"] = (
            raw.get("responses_instructions_placeholder") or ""
        )
        fixed.update(values)
        provider = c.ProviderConfig(**fixed, models=[m["model"] for m in raw["models"]])
        provider.header_templates = deepcopy(raw["headers"])
        provider.fingerprint_runtime = FingerprintRuntime(
            resolve_profile(provider.client_fingerprint, provider.protocol, directory),
            config.runtime.client_cluster, directory.parent / "data",
            config.runtime.claude_code_device_id, config.runtime.gemini_cli_install_id,
        )
        provider.model_parameters = {m["model"]: deepcopy(m["parameters"]) for m in raw["models"]}
        provider.model_enabled = {m["model"]: m["enabled"] for m in raw["models"]}
        provider.non_vision_models = [m["model"] for m in raw["models"] if not m["vision"]]
        provider.model_context_windows = {
            m["model"]: m["context_window"]
            for m in raw["models"]
            if m["context_window"] is not None
        }
        provider.aliases = {a["alias"]: a["model"] for a in raw["aliases"]}
        provider.style_profile, provider.style_append = profile, append
        provider.style_overrides = _style(config, profile, append)
        for key in ("retry_max_attempts", "retry_base_delay", "retry_jitter"):
            if raw["parameters"].get(key) is None:
                setattr(provider, key, getattr(config.runtime, key))
        config.providers[provider.id] = provider
    if config.runtime.default_provider is None and config.providers:
        config.runtime.default_provider = next(
            (p.id for p in config.providers.values() if p.enabled), next(iter(config.providers))
        )
    if config.runtime.default_persona is None and config.personas:
        config.runtime.default_persona = next(iter(config.personas))
    for name in ROUTES:
        getattr(config, name).model_cascade = [
            "@default" if e == "@default" else f"{e['provider_id']}/{e['model']}"
            for e in doc["routes"][name]
        ]
    for price in doc["pricing"]:
        rates = c.PricingRates(
            **{k: v for k, v in price.items() if k not in ("provider_id", "model")}
        )
        config.pricing_references[(price["provider_id"], price["model"])] = rates
    return config


_PUBLISHED_MCP_SERVER_PATH_RE = re.compile(r"^settings\.mcp\.servers\[(\d+)\](?:\.|$)")


def sanitize_legacy_published_document(
    document: dict,
    *,
    config_dir: Path | str | None = None,
    skills_root: Path | str | None = None,
    check_skills_filesystem: bool = False,
) -> dict:
    """Validate an already-accepted/published snapshot, degrading legacy-incompatible entries.

    Published configurations written by older versions may contain a
    ``skills.catalog_dir`` outside the controlled ``skills/`` root, a dangling
    symlink, or an enabled MCP server relying on deprecated execution-field
    interpolation or newly disallowed fields. Disabling (or dropping if still
    structurally invalid) only the offending entries avoids breaking boot,
    reload, provider inspection, backup restore, and ``qqsync`` recovery until
    the operator updates and republishes the configuration.
    """
    working_document = deepcopy(document)
    if isinstance(working_document, dict):
        tools_section = (working_document.get("settings") or {}).get("tools")
        if isinstance(tools_section, dict) and isinstance(tools_section.get("enabled"), list):
            remapped, renames = _remap_renamed_tools(tools_section["enabled"])
            if renames:
                tools_section["enabled"] = remapped
                for old_name, new_name in renames:
                    logger.warning(
                        "已发布配置中的工具 %s 已更名为 %s，已自动重映射去重启动；"
                        "请更新配置并重新发布",
                        old_name,
                        new_name,
                    )
    mcp_servers = (
        working_document.get("settings", {}).get("mcp", {}).get("servers")
        if isinstance(working_document, dict)
        else None
    )
    max_attempts = (len(mcp_servers) * 2 if isinstance(mcp_servers, list) else 0) + 3
    for _ in range(max_attempts):
        try:
            return validate_document(
                working_document,
                config_dir=config_dir,
                skills_root=skills_root,
                check_skills_filesystem=check_skills_filesystem,
            )
        except ConfigError as exc:
            if exc.field_path == "settings.skills.catalog_dir":
                logger.warning(
                    "已发布配置中的 skills.catalog_dir 无效（%s），将以禁用 Skill 降级启动",
                    exc.message,
                )
                skills_section = working_document.setdefault("settings", {}).setdefault(
                    "skills", {}
                )
                skills_section["enabled"] = False
                skills_section["catalog_dir"] = ""
                continue
            mcp_match = _PUBLISHED_MCP_SERVER_PATH_RE.match(exc.field_path or "")
            if mcp_match:
                idx = int(mcp_match.group(1))
                servers = (
                    working_document.setdefault("settings", {})
                    .setdefault("mcp", {})
                    .get("servers")
                )
                if isinstance(servers, list) and 0 <= idx < len(servers):
                    entry = servers[idx]
                    srv_id = (
                        entry.get("id")
                        if isinstance(entry, dict) and entry.get("id")
                        else f"#{idx}"
                    )
                    if isinstance(entry, dict) and entry.get("enabled", True):
                        logger.warning(
                            "已发布配置中的 MCP 服务 %s（%s）不符合当前安全校验规则（%s），"
                            "将以禁用该服务降级启动；请更新配置并重新发布",
                            srv_id,
                            exc.field_path,
                            exc.message,
                        )
                        entry["enabled"] = False
                        continue
                    logger.warning(
                        "已发布配置中的 MCP 服务 %s（%s）结构无效（%s），"
                        "已在本次运行态降级跳过该条目；请更新配置并重新发布",
                        srv_id,
                        exc.field_path,
                        exc.message,
                    )
                    popped = servers.pop(idx)
                    popped_id = popped.get("id") if isinstance(popped, dict) else None
                    if (
                        isinstance(popped_id, str)
                        and popped_id
                        and not any(
                            isinstance(s, dict) and s.get("id") == popped_id for s in servers
                        )
                    ):
                        cap_packs = (
                            working_document.get("settings", {})
                            .get("capability_packs", {})
                            .get("packs")
                        )
                        if isinstance(cap_packs, list):
                            for pack in cap_packs:
                                if (
                                    isinstance(pack, dict)
                                    and pack.get("enabled", True)
                                    and pack.get("mcp_server_id") == popped_id
                                ):
                                    logger.warning(
                                        "已发布配置中的能力包 %s 依赖被降级跳过的 MCP 服务 %s，"
                                        "已同步禁用该能力包",
                                        pack.get("id") or "<unknown>",
                                        popped_id,
                                    )
                                    pack["enabled"] = False
                    continue
            raise
    return validate_document(
        working_document,
        config_dir=config_dir,
        skills_root=skills_root,
        check_skills_filesystem=check_skills_filesystem,
    )


def compile_published_document(
    document: dict,
    *,
    config_dir: Path | str | None = None,
    revision=0,
) -> c.LLMConfig:
    """Compile a published snapshot, degrading legacy-incompatible skills or MCP entries."""
    sanitized = sanitize_legacy_published_document(
        document,
        config_dir=config_dir,
        check_skills_filesystem=False,
    )
    return compile_document(
        sanitized,
        config_dir=config_dir,
        revision=revision,
        check_skills_filesystem=False,
    )


def _style(config: c.LLMConfig, profile: str, append: str) -> str:
    shared = config.style_profiles.get(profile, "")
    return shared + ("\n" + append if shared and append else append)


def resolve_model_provider(
    config: c.LLMConfig, provider_id: str, model: str, overrides: dict | None = None
) -> c.ProviderConfig:
    provider = config.providers.get(provider_id)
    if provider is None:
        reject("provider_id", "渠道不存在", "dependency_conflict")
    wire = provider.aliases.get(model, model or provider.default_model)
    if wire not in provider.models:
        reject("model", "模型不存在", "dependency_conflict")
    if not provider.enabled or not provider.model_enabled.get(wire, True):
        reject("model", "渠道或模型已停用", "disabled_model")
    changes = {
        k: expand_env_value(v)
        for k, v in provider.model_parameters.get(wire, {}).items()
        if v is not None
    }
    if overrides:
        parameters(overrides, "overrides")
        changes.update({k: v for k, v in overrides.items() if v is not None})
    profile = changes.pop("style_profile", provider.style_profile)
    append = changes.pop(
        "style_overrides",
        provider.style_append if provider.style_append is not None else provider.style_overrides,
    )
    if "style_overrides" not in changes:
        changes["style_overrides"] = _style(config, profile, append)
    changes.update(style_profile=profile, style_append=append)
    result = replace(provider, **changes)
    return result


def effective_parameters(
    document: dict, provider_id: str, model: str, *, config_dir: Path | None = None,
) -> dict:
    """Return unexpanded values and source for UI; never expose resolved credentials."""
    doc = sanitize_legacy_published_document(
        document, config_dir=config_dir, check_skills_filesystem=False
    )
    provider = next((p for p in doc["providers"] if p["id"] == provider_id), None)
    if provider is None:
        reject("provider_id", "渠道不存在", "dependency_conflict")
    entry = next((m for m in provider["models"] if m["model"] == model), None)
    if entry is None:
        reject("model", "模型不存在", "dependency_conflict")
    defaults = c.ProviderConfig("", "", "", "", "", [])
    output = {}
    for key in PARAMETER_TYPES:
        value = getattr(defaults, key, "")
        source = "builtin"
        if (
            key.startswith("epoch_")
            or key.startswith("retry_")
            or key in ("request_input_token_budget", "agent_replay_loop_tokens")
        ):
            value = doc["settings"]["runtime"][key]
            source = "runtime"
        configured = {
            "provider": provider["parameters"].get(key),
            "model": entry["parameters"].get(key),
        }
        for layer, params in (("provider", provider["parameters"]), ("model", entry["parameters"])):
            if params.get(key) is not None:
                value, source = params[key], layer
        output[key] = {"configured": configured, "value": value, "source": source}
    from quickquip.llm.context_windows import resolve_context_window

    # Capacity lookup uses explicit windows and the existing model family registry.
    provider_config = c.ProviderConfig("", "", "", "", "", [])
    if entry["context_window"] is not None:
        provider_config.model_context_windows[model] = entry["context_window"]
    capacity = resolve_context_window(provider_config.model_context_windows, model)
    output["context_window"] = {
        "configured": entry["context_window"],
        "value": capacity,
        "source": "model"
        if entry["context_window"] is not None
        else "automatic"
        if capacity
        else "unknown",
    }
    return output
