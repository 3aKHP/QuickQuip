from __future__ import annotations

import enum
from dataclasses import dataclass

from quickquip.llm.scope_types import GroupSettingsOverride


class DeliveryDomain(enum.StrEnum):
    """交付开关的写入域：中间轮正文 / 最终轮分段 / 两域同写。"""

    INTERMEDIATE = "intermediate"
    FINAL = "final"
    ALL = "all"


@dataclass(slots=True)
class ResolvedGroupSettings:
    enabled: bool
    memory_enabled: bool
    auto_memory_enabled: bool
    provider_id: str
    model: str
    persona_id: str
    trigger_prefix: str
    allow_prefix: bool
    allow_at: bool
    history_limit: int | None = None
    agent_delivery_intermediate_enabled: bool = False
    agent_delivery_final_enabled: bool = False
    # 生效请求档（scope 覆盖 ?? provider 配置档；"" = 模型默认档不发字段）
    reasoning_effort: str = ""
    # 原始 scope 覆盖（三态；None = 跟随 provider 配置档），供展示面区分
    reasoning_effort_override: str | None = None


def resolve_group_settings(store, config, group_id: int | str) -> ResolvedGroupSettings:
    overrides = store.get_group_settings(group_id) if store is not None else GroupSettingsOverride()
    provider_id = overrides.provider_id or config.runtime.default_provider or ""
    provider = config.providers.get(provider_id)
    model = overrides.model or (provider.default_model if provider else "")
    if provider is not None:
        model = provider.aliases.get(model, model)
    if provider is not None and model:
        from quickquip.llm.config_document import resolve_model_provider
        try:
            provider = resolve_model_provider(config, provider_id, model)
        except ValueError:
            pass

    return ResolvedGroupSettings(
        enabled=overrides.enabled if overrides.enabled is not None else config.runtime.enabled,
        memory_enabled=(
            overrides.memory_enabled
            if overrides.memory_enabled is not None
            else config.runtime.memory_enabled
        ),
        auto_memory_enabled=(
            overrides.auto_memory_enabled
            if overrides.auto_memory_enabled is not None
            else config.runtime.auto_memory_enabled
        ),
        agent_delivery_intermediate_enabled=(
            overrides.agent_delivery_intermediate_enabled
            if overrides.agent_delivery_intermediate_enabled is not None
            else config.runtime.agent_delivery_intermediate_enabled
        ),
        agent_delivery_final_enabled=(
            overrides.agent_delivery_final_enabled
            if overrides.agent_delivery_final_enabled is not None
            else config.runtime.agent_delivery_final_enabled
        ),
        provider_id=provider_id,
        model=model,
        persona_id=overrides.persona_id or config.runtime.default_persona or "",
        trigger_prefix=overrides.trigger_prefix or config.triggers.default_prefix,
        allow_prefix=(
            overrides.allow_prefix
            if overrides.allow_prefix is not None
            else config.triggers.allow_prefix
        ),
        allow_at=overrides.allow_at if overrides.allow_at is not None else config.triggers.allow_at,
        history_limit=overrides.history_limit,
        reasoning_effort=(
            overrides.reasoning_effort or (provider.reasoning_effort if provider else "")
        ),
        reasoning_effort_override=overrides.reasoning_effort,
    )
