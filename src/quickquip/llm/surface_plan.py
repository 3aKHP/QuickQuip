"""Compile the declarations and execution bindings that a chat turn owns."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING

from quickquip.llm.config import LLMConfig, ProviderConfig
from quickquip.llm.history_tools import HISTORY_TOOLS
from quickquip.llm.sticker_tools import STICKER_TOOL_NAMES
from quickquip.llm.mcp.types import MCPToolBinding
from quickquip.llm.search_policy import BUILTIN_SEARCH_MODES, SearchMode, resolve_search_mode
from quickquip.llm.service_parts.constants import (
    ACTIVATE_SKILL_TOOL_NAME,
    DEFAULT_ENABLED_TOOLS,
    PRIVATE_UNAVAILABLE_TOOLS,
    READ_SKILL_RESOURCE_TOOL_NAME,
    RUN_SKILL_SCRIPT_TOOL_NAME,
    SEARCH_SKILL_RESOURCES_TOOL_NAME,
    SEARCH_TOOL_NAME,
    USE_CAPABILITY_TOOL_NAME,
)
from quickquip.llm.token_estimate import estimate_tokens
from quickquip.llm.tools import LLMToolSpec

if TYPE_CHECKING:
    from quickquip.llm.skills import LoadedSkill
    from quickquip.llm.tool_registry import ToolRegistry

_SKILL_TOOLS = frozenset(
    {
        ACTIVATE_SKILL_TOOL_NAME,
        READ_SKILL_RESOURCE_TOOL_NAME,
        RUN_SKILL_SCRIPT_TOOL_NAME,
        SEARCH_SKILL_RESOURCES_TOOL_NAME,
    }
)
_PROTOCOL_TOOL_LIMIT = 128


def text_digest(value: str) -> str:
    return sha256(value.encode("utf-8")).hexdigest()


def _canonical(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True, slots=True)
class MCPBindingFingerprint:
    alias: str
    server_id: str
    tool_name: str
    schema_sha256: str
    generation: int

    @classmethod
    def from_binding(cls, binding: MCPToolBinding) -> MCPBindingFingerprint:
        return cls(
            binding.alias,
            binding.server_id,
            binding.tool_name,
            text_digest(_canonical(binding.input_schema))[:16],
            binding.generation,
        )


@dataclass(frozen=True, slots=True)
class SkillSOPSnapshot:
    name: str
    body_sha256: str
    injected_sha256: str
    rendered_block: str


@dataclass(frozen=True, slots=True)
class PackSurfaceSnapshot:
    pack_id: str
    mcp_server_id: str
    description: str
    instructions: str
    bound_skills: tuple[SkillSOPSnapshot, ...]
    binding_fingerprints: tuple[MCPBindingFingerprint, ...]
    pinned_to_main: bool


@dataclass(frozen=True, slots=True)
class SurfacePlan:
    tool_specs: tuple[LLMToolSpec, ...]
    tool_names: frozenset[str]
    capability_catalog_packs: tuple[PackSurfaceSnapshot, ...]
    skills_catalog_block: str
    activate_skill_enum: tuple[str, ...]
    activate_skill_versions: tuple[tuple[str, str], ...]
    search_mode: SearchMode
    builtin_search_active: bool
    protocol: str
    responses_profile: str
    effective_function_count: int
    effective_hosted_tool_count: int
    estimated_schema_tokens: int
    mcp_bindings: Mapping[str, MCPBindingFingerprint]
    pack_snapshots: Mapping[str, PackSurfaceSnapshot]
    warnings: tuple[str, ...]
    skipped_groups: tuple[str, ...]
    fingerprint: str
    allow_tool_calls: bool

    def __post_init__(self):
        object.__setattr__(self, "tool_specs", tuple(deepcopy(self.tool_specs)))
        object.__setattr__(self, "mcp_bindings", MappingProxyType(dict(self.mcp_bindings)))
        object.__setattr__(self, "pack_snapshots", MappingProxyType(dict(self.pack_snapshots)))

    @property
    def admitted_count(self) -> int:
        return self.effective_function_count + self.effective_hosted_tool_count


@dataclass(frozen=True, slots=True)
class ProtocolToolMeasure:
    function_count: int
    hosted_tool_count: int
    schema_tokens: int
    wire_json: str

    @property
    def tool_count(self) -> int:
        return self.function_count + self.hosted_tool_count


def measure_protocol_tools(
    specs: Sequence[LLMToolSpec],
    provider: ProviderConfig,
    search_mode: SearchMode,
    *,
    tools_allowed: bool = True,
    model: str = "",
) -> ProtocolToolMeasure:
    """Use the adapter serializers and the same profile projections as the HTTP path."""
    from quickquip.llm.client_fingerprints.assembly import selected_profile
    from quickquip.llm.client_fingerprints.body_policy import ChatBodyPolicy, project_chat_body
    from quickquip.llm.client_fingerprints.claude_policy import (
        ClaudeBodyPolicy,
        project_claude_body,
    )
    from quickquip.llm.client_fingerprints.gemini_policy import (
        GeminiBodyPolicy,
        project_gemini_body,
    )
    from quickquip.llm.provider.claude import serialize_claude_tools
    from quickquip.llm.provider.gemini import serialize_gemini_tools
    from quickquip.llm.provider.openai import serialize_openai_tools
    from quickquip.llm.provider.openai_responses.profiles import resolve_profile
    from quickquip.llm.provider.openai_responses.request import serialize_responses_tools

    protocol = provider.protocol
    policy = selected_profile(provider).for_protocol(protocol).body
    builtin = search_mode in BUILTIN_SEARCH_MODES
    wire = []
    functions = 0
    if protocol == "gemini":
        wire = serialize_gemini_tools(specs, policy, builtin)
        if isinstance(policy, GeminiBodyPolicy):
            wire = project_gemini_body(policy, {"tools": wire})["tools"]
        functions = sum(len(group.get("functionDeclarations", ())) for group in wire)
        hosted = sum("functionDeclarations" not in group for group in wire)
    elif protocol == "claude":
        wire = serialize_claude_tools(specs, provider, builtin)
        if isinstance(policy, ClaudeBodyPolicy):
            wire = project_claude_body(
                policy,
                {"system": [], "tools": wire},
                user_id=None,
                use_cache=provider.prompt_caching,
                cache_ttl=provider.cache_ttl,
                stream=False,
            )["tools"]
        functions = sum("input_schema" in declaration for declaration in wire)
        hosted = len(wire) - functions
    elif protocol == "openai_responses":
        if tools_allowed:
            from quickquip.llm.provider.owner import resolve_wire_model

            raw_model = model or provider.default_model
            effective_model = provider.aliases.get(raw_model, raw_model)
            wire = serialize_responses_tools(
                specs,
                resolve_profile(provider.responses_profile),
                builtin_search=builtin,
                allow_hosted_tools=True,
                image_generation=provider.responses_image_generation,
                wire_model=resolve_wire_model(provider, effective_model),
            )
        functions = sum(
            len(tool["tools"]) if tool["type"] == "namespace" else int(tool["type"] == "function")
            for tool in wire
        )
        hosted = sum(tool["type"] not in {"namespace", "function"} for tool in wire)
    else:
        wire = serialize_openai_tools(specs)
        if isinstance(policy, ChatBodyPolicy) and wire:
            wire = project_chat_body(
                policy,
                {"model": model or provider.default_model, "tools": wire, "tool_choice": "auto"},
                url=provider.base_url.rstrip("/") + "/chat/completions",
                provider=provider.id,
                stream=False,
                overrides={},
            )["tools"]
        functions, hosted = len(wire), 0
    serialized = json.dumps(
        wire,
        ensure_ascii=False,
        separators=(",", ":") if policy is not None else None,
    )
    return ProtocolToolMeasure(
        functions, hosted, estimate_tokens(serialized) if wire else 0, serialized
    )


@dataclass(frozen=True, slots=True)
class SurfaceCandidates:
    groups: tuple[tuple[str, tuple[LLMToolSpec, ...]], ...]
    bindings: Mapping[str, MCPBindingFingerprint]
    packs: tuple[PackSurfaceSnapshot, ...]
    skill_versions: tuple[tuple[str, str], ...]
    skills_catalog_block: str
    provider: ProviderConfig
    model: str
    search_mode: SearchMode
    allow_tool_calls: bool
    max_tools: int
    max_schema_tokens: int
    measured: ProtocolToolMeasure
    warnings: tuple[str, ...]
    overlapping_aliases: tuple[str, ...]

    def measure(self, specs: Sequence[LLMToolSpec]) -> ProtocolToolMeasure:
        return measure_protocol_tools(
            specs,
            self.provider,
            self.search_mode,
            tools_allowed=self.allow_tool_calls,
            model=self.model,
        )

    def fits(self, measure: ProtocolToolMeasure) -> bool:
        return (
            measure.tool_count <= self.max_tools and measure.schema_tokens <= self.max_schema_tokens
        )


def measure_surface_candidates(
    config: LLMConfig,
    registry: ToolRegistry,
    provider: ProviderConfig,
    *,
    model: str = "",
    chat_type: str = "group",
    history_enabled: bool = False,
    stickers_enabled: bool = False,
    mcp_bindings: Mapping[str, MCPToolBinding] | None = None,
    skills: Mapping[str, LoadedSkill] | None = None,
    installed_skill_names: frozenset[str] = frozenset(),
    blocked_skill_names: frozenset[str] = frozenset(),
    skills_catalog_block: str = "",
    declared_skill_names: Sequence[str] = (),
) -> SurfaceCandidates:
    from quickquip.llm.capability_pack import (
        matches_pack_tool,
        resolve_pack_bindings,
        snapshot_pack_text,
    )

    replace = config.tools.enabled_mode == "replace"
    explicit = list(dict.fromkeys(name.strip() for name in config.tools.enabled if name.strip()))
    strict_empty = replace and not explicit
    allow_tools = config.runtime.tool_calling_enabled and not strict_empty
    mode = resolve_search_mode(
        provider,
        tools_allowed=allow_tools,
        local_search_enabled=config.auto_search.enabled,
    )
    if (
        strict_empty
        or (mode == "responses_standalone" and replace and "web_run" not in explicit)
        or (mode == "local" and replace and SEARCH_TOOL_NAME not in explicit)
    ):
        mode = "none"
    bindings = mcp_bindings or {}
    servers = {server.id: server for server in config.mcp.servers if server.enabled}
    active_packs = [
        pack
        for pack in config.capability_packs.packs
        if config.capability_packs.enabled and pack.enabled
    ]
    reachable = (
        allow_tools
        and bool(active_packs)
        and registry.has_tool(USE_CAPABILITY_TOOL_NAME)
        and (not replace or USE_CAPABILITY_TOOL_NAME in explicit)
    )
    names = (
        explicit
        if replace
        else [
            *DEFAULT_ENABLED_TOOLS,
            *sorted(bindings),
            *explicit,
            *([USE_CAPABILITY_TOOL_NAME] if reachable else []),
            *(["web_run"] if mode == "responses_standalone" else []),
        ]
    )
    excluded = set()
    if not config.skills.enabled or not (skills or declared_skill_names):
        excluded.update(_SKILL_TOOLS)
    if chat_type == "private":
        excluded.update(PRIVATE_UNAVAILABLE_TOOLS)
    if not history_enabled or chat_type == "private":
        excluded.update(HISTORY_TOOLS)
    if not stickers_enabled:
        excluded.update(STICKER_TOOL_NAMES)
    if mode != "local":
        excluded.add(SEARCH_TOOL_NAME)
    if mode != "responses_standalone":
        excluded.add("web_run")
    if not reachable:
        excluded.add(USE_CAPABILITY_TOOL_NAME)
    specs = (
        registry.get_specs([name for name in names if name not in excluded]) if allow_tools else []
    )
    specs_by_name = {spec.name: spec for spec in specs}

    configured_memberships = defaultdict(list)
    all_packs = config.capability_packs.packs
    for binding in bindings.values():
        server = servers.get(binding.server_id)
        for pack in all_packs:
            if matches_pack_tool(pack, binding, server):
                configured_memberships[binding.alias].append(pack.id)
    overlapping = tuple(
        sorted(alias for alias, owners in configured_memberships.items() if len(owners) > 1)
    )
    active_ids = {pack.id for pack in active_packs}
    ambiguous_active = {
        alias
        for alias in overlapping
        if len(active_ids.intersection(configured_memberships[alias])) > 1
    }
    warnings = [f"overlapping_pack_binding:{alias}" for alias in overlapping]
    owned = set(ambiguous_active)
    pinned = {}
    snapshots = []
    for pack in sorted(active_packs, key=lambda item: item.id):
        is_pinned = pack.id in config.tools.pinned_packs
        try:
            members = resolve_pack_bindings(
                bindings, pack, config.tools, servers.get(pack.mcp_server_id)
            )
        except ValueError:
            warnings.append(f"pack_tool_limit:{pack.id}")
            # Keep a configured pin or hidden pack from spilling into the default MCP surface.
            if is_pinned or (reachable and pack.hide_from_main):
                owned.update(
                    alias for alias, owners in configured_memberships.items() if pack.id in owners
                )
            continue
        members = [member for member in members if member.alias not in ambiguous_active]
        if is_pinned or (reachable and pack.hide_from_main):
            owned.update(member.alias for member in members)
        if is_pinned:
            pinned[pack.id] = tuple(
                specs_by_name[b.alias] for b in members if b.alias in specs_by_name
            )
        if reachable and members:
            instructions, bound_skills, diagnostics = snapshot_pack_text(
                pack,
                (skills or {}) if config.skills.enabled else {},
                installed_skill_names,
                blocked_skill_names,
                skills_enabled=config.skills.enabled,
            )
            warnings.extend(diagnostics)
            snapshots.append(
                PackSurfaceSnapshot(
                    pack.id,
                    pack.mcp_server_id,
                    pack.description,
                    instructions,
                    bound_skills,
                    tuple(MCPBindingFingerprint.from_binding(b) for b in members),
                    is_pinned,
                )
            )

    core = tuple(spec for spec in specs if spec.name not in bindings)
    unpacked = defaultdict(list)
    for spec in specs:
        if spec.name in bindings and spec.name not in owned:
            unpacked[bindings[spec.name].server_id].append(spec)
    groups = (
        ("core_builtins", core),
        *(
            (f"pinned_pack:{pid}", pinned[pid])
            for pid in config.tools.pinned_packs
            if pinned.get(pid)
        ),
        *((f"mcp_server:{sid}", tuple(unpacked[sid])) for sid in sorted(unpacked)),
    )
    activation_visible = ACTIVATE_SKILL_TOOL_NAME in specs_by_name
    skill_versions = (
        tuple((name, skill.body_sha256) for name, skill in sorted((skills or {}).items()))
        if activation_visible
        else ()
    )
    measured = measure_protocol_tools(
        [spec for _, group in groups for spec in group],
        provider,
        mode,
        tools_allowed=allow_tools,
        model=model,
    )
    return SurfaceCandidates(
        groups,
        {alias: MCPBindingFingerprint.from_binding(b) for alias, b in bindings.items()},
        tuple(snapshots),
        skill_versions,
        skills_catalog_block if activation_visible else "",
        provider,
        model,
        mode,
        allow_tools,
        min(_PROTOCOL_TOOL_LIMIT, config.tools.max_main_tools),
        config.tools.max_main_schema_tokens,
        measured,
        tuple(warnings),
        overlapping,
    )


def admit_surface_plan(candidates: SurfaceCandidates) -> SurfacePlan:
    """Admit core, then whole pinned packs and whole servers in priority order."""
    _, core = candidates.groups[0]
    admitted = list(core)
    measured = candidates.measure(admitted)
    warnings, skipped = list(candidates.warnings), []
    if not candidates.fits(measured):
        warnings.append("surface_budget_exceeded:core_builtins")
    for name, group in candidates.groups[1:]:
        projected = candidates.measure([*admitted, *group])
        if candidates.fits(projected):
            admitted.extend(group)
            measured = projected
        else:
            skipped.append(name)
            warnings.append(
                f"surface_budget_exceeded:{name}:{projected.tool_count}:{projected.schema_tokens}"
            )
    bindings = {
        spec.name: candidates.bindings[spec.name]
        for spec in admitted
        if spec.name in candidates.bindings
    }
    packs = tuple(
        PackSurfaceSnapshot(
            p.pack_id,
            p.mcp_server_id,
            p.description,
            p.instructions,
            p.bound_skills,
            p.binding_fingerprints,
            p.pinned_to_main and any(b.alias in bindings for b in p.binding_fingerprints),
        )
        for p in candidates.packs
    )
    mode = candidates.search_mode
    provider = candidates.provider
    fingerprint = text_digest(
        _canonical(
            (
                [(spec.name, spec.description, spec.input_schema) for spec in admitted],
                (provider.protocol, provider.responses_profile, mode, measured.wire_json),
                [asdict(bindings[alias]) for alias in sorted(bindings)],
                candidates.skill_versions,
                candidates.skills_catalog_block,
                [
                    (
                        p.pack_id,
                        p.description,
                        p.instructions,
                        [(s.name, s.body_sha256, s.injected_sha256) for s in p.bound_skills],
                        [asdict(b) for b in p.binding_fingerprints],
                        p.pinned_to_main,
                    )
                    for p in packs
                ],
            )
        )
    )[:24]
    return SurfacePlan(
        tuple(admitted),
        frozenset(spec.name for spec in admitted),
        packs,
        candidates.skills_catalog_block,
        tuple(name for name, _ in candidates.skill_versions),
        candidates.skill_versions,
        mode,
        mode in BUILTIN_SEARCH_MODES,
        provider.protocol,
        provider.responses_profile,
        measured.function_count,
        measured.hosted_tool_count,
        measured.schema_tokens,
        bindings,
        {p.pack_id: p for p in packs},
        tuple(warnings),
        tuple(skipped),
        fingerprint,
        candidates.allow_tool_calls,
    )


def validate_surface_budget(
    config: LLMConfig,
    *,
    known_mcp_bindings: Mapping[str, MCPToolBinding] | None = None,
    skill_names: Sequence[str] | None = None,
    config_dir: Path | None = None,
    skills_root: Path | None = None,
    supplemental_skills_root: Path | None = None,
) -> None:
    from quickquip.llm.config_document import resolve_model_provider
    from quickquip.llm.config_errors import ConfigError
    from quickquip.llm.service_parts.tools import builtin_surface_registry
    from quickquip.llm.skills import (
        build_activate_skill_spec,
        build_catalog,
        resolve_catalog_dir,
        scan_skills,
        READ_SKILL_RESOURCE_SPEC,
        RUN_SKILL_SCRIPT_SPEC,
        SEARCH_SKILL_RESOURCES_SPEC,
    )

    if not config.runtime.tool_calling_enabled:
        return
    registry = builtin_surface_registry(config)
    bindings = known_mcp_bindings or {}
    for binding in bindings.values():
        registry.register(mcp_tool_spec(binding), None)
    catalog = {}
    if config.skills.enabled:
        try:
            effective_skills_root = (
                Path(skills_root)
                if skills_root is not None
                else (config_dir.parent / "skills" if config_dir is not None else None)
            )
            root = resolve_catalog_dir(
                config.skills.catalog_dir,
                skills_root=effective_skills_root,
            )
        except ValueError as exc:
            raise ConfigError("invalid_field", str(exc), "settings.skills.catalog_dir") from None
        scanned = list(scan_skills(root)) if skill_names is None else []
        if (
            skill_names is None
            and supplemental_skills_root is not None
            and Path(supplemental_skills_root) != effective_skills_root
        ):
            extra_base = Path(supplemental_skills_root)
            if extra_base.is_dir():
                try:
                    extra_root = resolve_catalog_dir(
                        config.skills.catalog_dir,
                        skills_root=extra_base,
                    )
                except ValueError:
                    extra_root = None
                if extra_root is not None and extra_root.is_dir():
                    existing_names = {item.name for item in scanned}
                    for item in scan_skills(extra_root):
                        if item.name not in existing_names:
                            scanned.append(item)
                            existing_names.add(item.name)
        catalog = build_catalog(
            scanned,
            budget_bytes=config.skills.catalog_max_bytes,
        ).by_name
        names = list(catalog) if skill_names is None else sorted(set(skill_names))
        if names:
            for spec in (
                build_activate_skill_spec(names),
                READ_SKILL_RESOURCE_SPEC,
                RUN_SKILL_SCRIPT_SPEC,
                SEARCH_SKILL_RESOURCES_SPEC,
            ):
                registry.register(spec, None)
    providers = [
        (resolve_model_provider(config, provider.id, model), model)
        for provider in config.providers.values()
        if provider.enabled
        for model in provider.models
        if provider.model_enabled.get(model, True)
    ]
    if not providers:
        providers = [(ProviderConfig("surface-preflight", "openai", "", "", "", []), "")]
    for provider, model in providers:
        candidates = measure_surface_candidates(
            config,
            registry,
            provider,
            model=model,
            history_enabled=True,
            stickers_enabled=True,
            mcp_bindings=bindings,
            skills=catalog,
            installed_skill_names=frozenset(catalog),
            declared_skill_names=skill_names or (),
        )
        if candidates.overlapping_aliases:
            raise ConfigError(
                "invalid_field",
                "同一 MCP 工具只能归属一个能力包",
                "settings.capability_packs.packs",
                {"aliases": candidates.overlapping_aliases},
            )
        if not candidates.fits(candidates.measured):
            details = []
            for source, specs in candidates.groups:
                measure = candidates.measure(specs)
                details.append(
                    {
                        "source": source,
                        "tool_count": measure.tool_count,
                        "schema_tokens": measure.schema_tokens,
                    }
                )
            raise ConfigError(
                "surface_budget_exceeded",
                "主面工具超出预算。可调高上限或将 MCP 工具归入能力包。",
                "settings.tools",
                {
                    "provider": provider.id,
                    "model": model,
                    "sources": details,
                    "tool_count": candidates.measured.tool_count,
                    "schema_tokens": candidates.measured.schema_tokens,
                },
            )


def mcp_tool_spec(binding: MCPToolBinding) -> LLMToolSpec:
    return LLMToolSpec(
        binding.alias,
        f"[MCP/{binding.server_id}] {binding.description}",
        binding.input_schema,
    )


def render_capability_catalog(packs: Sequence[PackSurfaceSnapshot]) -> str:
    if not packs:
        return ""
    entries = [
        f"- {pack.pack_id}（{len(pack.binding_fingerprints)} 个只读工具）："
        + " ".join(pack.description.splitlines())
        for pack in packs
    ]
    return "\n".join(
        [
            "<capability_catalog>",
            *entries,
            "</capability_catalog>",
            "调用 use_capability(pack=..., task=...) 时，把前文指代写明为具体名称与查询目标。",
        ]
    )
