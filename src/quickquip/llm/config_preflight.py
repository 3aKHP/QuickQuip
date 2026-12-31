"""Local-only runtime prerequisites, shared by Bot application and deployment planning."""

import logging

from quickquip.common.runtime_environment import get as runtime_env_get
from quickquip.llm.config_document import resolve_model_provider, environment_references
from quickquip.llm.config_errors import ConfigError

logger = logging.getLogger(__name__)


def validate_runtime_configuration(
    config,
    document,
    *,
    environment=None,
    known_mcp_bindings=None,
    config_dir=None,
    skills_root=None,
    supplemental_skills_root=None,
    enforce_surface_budget: bool = True,
):
    if config.load_error:
        raise ConfigError("configuration_failed", "Configuration could not be compiled")
    from quickquip.llm.surface_plan import validate_surface_budget

    try:
        validate_surface_budget(
            config,
            known_mcp_bindings=known_mcp_bindings,
            config_dir=config_dir,
            skills_root=skills_root,
            supplemental_skills_root=supplemental_skills_root,
        )
    except ConfigError as exc:
        if enforce_surface_budget or exc.code != "surface_budget_exceeded":
            raise
        logger.warning(
            "已发布配置恢复时主面工具预算超限（%s），将按 Bot 启动兼容模式保留并记录告警",
            exc.message,
        )
    required_providers = set()
    required_models = set()

    def model(provider_id, selected, location):
        try:
            effective = resolve_model_provider(config, provider_id, selected)
            required_providers.add(provider_id)
            required_models.add((provider_id, effective.aliases.get(selected, selected)))
            return effective
        except ConfigError as exc:
            raise ConfigError(exc.code, exc.message, location, exc.details) from None

    default_id = config.runtime.default_provider or ""
    default_provider = config.providers.get(default_id)
    default_model = default_provider.default_model if default_provider else ""
    if config.runtime.enabled:
        model(default_id, default_model, "settings.runtime.default_provider")
    reports = ("daily_summary", "daily_briefing", "weekly_report", "monthly_report")
    if config.runtime.enabled or any(getattr(config, name).enabled for name in reports):
        if config.runtime.default_persona not in config.personas:
            raise ConfigError(
                "missing_persona",
                "Default persona file is missing",
                "settings.runtime.default_persona",
            )
    for name in reports:
        report = getattr(config, name)
        if not report.enabled:
            continue
        for index, entry in enumerate(report.model_cascade or ["@default"]):
            provider_id, selected = (
                (default_id, default_model) if entry == "@default" else entry.split("/", 1)
            )
            model(provider_id, selected, f"routes.{name}[{index}]")
    judge = config.quick_judge
    if judge.provider_id or judge.model:
        provider_id = judge.provider_id or default_id
        provider = config.providers.get(provider_id)
        selected = judge.model or (provider.default_model if provider else "")
        model(provider_id, selected, "settings.quick_judge")
    image = config.image_preprocessing
    if image.enabled:
        provider_id = image.provider_id
        provider = config.providers.get(provider_id)
        selected = image.model or (provider.default_model if provider else "")
        effective = model(provider_id, selected, "settings.image_preprocessing")
        wire = effective.aliases.get(selected, selected)
        if wire in effective.non_vision_models:
            raise ConfigError(
                "vision_required",
                "Image preprocessing requires a vision model",
                "settings.image_preprocessing.model",
            )
    stickers = config.stickers
    if stickers.vlm_provider_id:
        provider_id = stickers.vlm_provider_id
        provider = config.providers.get(provider_id)
        selected = stickers.vlm_model or (provider.default_model if provider else "")
        effective = model(provider_id, selected, "settings.stickers")
        wire = effective.aliases.get(selected, selected)
        if wire in effective.non_vision_models:
            raise ConfigError(
                "vision_required",
                "Stickers VLM requires a vision model",
                "settings.stickers.vlm_model",
            )
    history = config.group_history
    if history.investigation_provider_id:
        provider_id = history.investigation_provider_id
        provider = config.providers.get(provider_id)
        selected = history.investigation_model or (provider.default_model if provider else "")
        model(provider_id, selected, "settings.group_history")
    elif history.enabled and history.investigation_model and default_id:
        model(default_id, history.investigation_model, "settings.group_history")
    capabilities = config.capability_packs
    if capabilities.enabled:
        if capabilities.provider_id:
            provider_id = capabilities.provider_id
            provider = config.providers.get(provider_id)
            selected = capabilities.model or (provider.default_model if provider else "")
            model(provider_id, selected, "settings.capability_packs")
        elif capabilities.model and default_id:
            model(default_id, capabilities.model, "settings.capability_packs")
    subagents = config.subagents
    if subagents.enabled:
        if subagents.default_provider_id:
            provider_id = subagents.default_provider_id
            provider = config.providers.get(provider_id)
            selected = subagents.default_model or (provider.default_model if provider else "")
            model(provider_id, selected, "settings.subagents")
        for role_id, role_cfg in sorted(subagents.roles.items()):
            if not role_cfg.enabled:
                continue
            if role_cfg.provider_id:
                provider_id = role_cfg.provider_id
                provider = config.providers.get(provider_id)
                selected = role_cfg.model or (provider.default_model if provider else "")
                model(provider_id, selected, f"settings.subagents.roles.{role_id}")
    active_providers = [
        {
            **provider,
            "models": [
                m for m in provider["models"] if (provider["id"], m["model"]) in required_models
            ],
        }
        for provider in document["providers"]
        if provider["id"] in required_providers
    ]
    missing = [
        name
        for name in environment_references({"providers": active_providers})
        if not (runtime_env_get(name) if environment is None else environment.get(name))
    ]
    if missing:
        raise ConfigError(
            "missing_environment",
            "Required environment variables missing",
            details={"variables": sorted(set(missing))},
        )
