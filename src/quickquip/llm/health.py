from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import os
import sqlite3
import time
from typing import Any

from quickquip.common.paths import CONFIG_GENERATION_TOML, CONFIG_SENSITIVE_WORDS_TOML
from quickquip.common.sensitive_filter import SensitiveFilter
from quickquip.generation.config import load_generation_config
from quickquip.llm.config import LLMConfig, ProviderConfig
from quickquip.llm.search_policy import BUILTIN_SEARCH_MODES, resolve_search_mode
from quickquip.llm.config_document import resolve_model_provider
from quickquip.llm.settings import ResolvedGroupSettings

@dataclass(slots=True)
class HealthCheckItem:
    name: str
    status: str
    summary: str
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class HealthReport:
    status: str
    scope_key: str
    chat_type: str
    duration_ms: float
    items: list[HealthCheckItem]

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "scope_key": self.scope_key,
            "chat_type": self.chat_type,
            "duration_ms": self.duration_ms,
            "items": [
                {
                    "name": item.name,
                    "status": item.status,
                    "summary": item.summary,
                    "details": item.details,
                }
                for item in self.items
            ],
        }


def _overall_status(items: list[HealthCheckItem]) -> str:
    statuses = {item.status for item in items}
    if "error" in statuses:
        return "error"
    if "warn" in statuses:
        return "warn"
    return "ok"


def _env_state(env_name: str) -> str:
    if not env_name:
        return "missing-env-name"
    return "set" if os.getenv(env_name, "") else "missing"


def _check_sqlite(path: Path) -> tuple[str, str, dict[str, Any]]:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(path) as conn:
            conn.execute("SELECT 1").fetchone()
        return "ok", "SQLite 可读写", {"path": str(path), "exists": path.exists()}
    except Exception as exc:
        return "error", f"SQLite 检查失败：{exc}", {"path": str(path)}


async def _probe_provider(provider: ProviderConfig, model: str) -> tuple[bool, float, str]:
    from quickquip.llm.provider_health import probe_provider as _probe

    result = await _probe(provider, model=model)
    if result.status == "ok":
        return True, result.latency_ms or 0.0, ""
    return False, result.latency_ms or 0.0, result.error or "unknown"


async def build_health_report(
    *,
    config: LLMConfig,
    settings: ResolvedGroupSettings,
    scope_key: str,
    chat_type: str,
    db_path: Path,
    vocab_path: Path,
    identity_path: Path,
    tool_names: list[str],
    mcp_status_summary: str,
    mcp_enabled: bool,
    mcp_tool_count: int,
    recent_buffer_bound: bool,
    stats_bound: bool,
    rule_switch_bound: bool,
    include_generation: bool = True,
    generation_config_path: Path = CONFIG_GENERATION_TOML,
    probe_provider: bool = False,
    image_preprocessor_bound: bool = False,
    sensitive_filter: SensitiveFilter | None = None,
    sensitive_filter_path: Path = CONFIG_SENSITIVE_WORDS_TOML,
    surface_details: dict | None = None,
    mcp_surface_details: dict | None = None,
) -> HealthReport:
    started = time.monotonic()
    items: list[HealthCheckItem] = []

    if config.load_error:
        items.append(HealthCheckItem("llm_config", "error", config.load_error))
    else:
        items.append(
            HealthCheckItem(
                "llm_config",
                "ok",
                "LLM 配置已加载",
                {
                    "providers": len(config.providers),
                    "personas": len(config.personas),
                    "runtime_enabled": config.runtime.enabled,
                },
            )
        )

    provider = config.providers.get(settings.provider_id)
    if provider is not None and provider.enabled:
        try:
            provider = resolve_model_provider(config, provider.id, settings.model)
        except ValueError:
            pass
    if provider is None:
        items.append(
            HealthCheckItem(
                "provider",
                "error",
                f"当前 provider 不存在：{settings.provider_id}",
                {"provider_id": settings.provider_id, "model": settings.model},
            )
        )
    elif not provider.enabled:
        items.append(
            HealthCheckItem(
                "provider",
                "warn",
                f"{provider.id} / {settings.model}；已禁用（enabled = false），群聊调用将被拒绝",
                {
                    "provider_id": provider.id,
                    "protocol": provider.protocol,
                    "model": settings.model,
                    "enabled": False,
                },
            )
        )
    else:
        model_ok = settings.model in provider.models or settings.model in provider.aliases
        wire_model = provider.aliases.get(settings.model, settings.model)
        model_enabled = provider.model_enabled.get(wire_model, True)
        env_status = _env_state(provider.api_key_env)
        status = "ok" if model_ok and model_enabled and env_status == "set" else "warn"
        summary_parts = [f"{provider.id} / {settings.model}"]
        if not model_ok:
            summary_parts.append("模型未在 provider 中声明")
        elif not model_enabled:
            summary_parts.append("当前模型已停用")
        if env_status != "set":
            summary_parts.append(f"环境变量 {provider.api_key_env or '(未配置)'} 未设置")
        details: dict[str, Any] = {
            "provider_id": provider.id,
            "protocol": provider.protocol,
            "model": settings.model,
            "model_declared": model_ok,
            "model_enabled": model_enabled,
            "api_key_env": provider.api_key_env,
            "api_key_status": env_status,
            "timeout_seconds": provider.timeout_seconds,
        }
        if probe_provider and env_status == "set" and model_ok and model_enabled:
            reachable, probe_ms, error_type = await _probe_provider(provider, settings.model)
            details["provider_reachable"] = reachable
            details["probe_latency_ms"] = probe_ms
            if not reachable:
                details["probe_error_type"] = error_type
                summary_parts.append(f"连接探测失败（{error_type}，{probe_ms}ms）")
                status = "error"
            else:
                summary_parts.append(f"连接探测正常（{probe_ms}ms）")
        items.append(
            HealthCheckItem(
                "provider",
                status,
                "；".join(summary_parts),
                details,
            )
        )

    persona_status = "ok" if settings.persona_id in config.personas else "warn"
    items.append(
        HealthCheckItem(
            "persona",
            persona_status,
            f"当前人格：{settings.persona_id}",
            {"persona_id": settings.persona_id, "declared": settings.persona_id in config.personas},
        )
    )

    db_status, db_summary, db_details = _check_sqlite(db_path)
    items.append(HealthCheckItem("database", db_status, db_summary, db_details))

    resource_details = {
        "vocab_path": str(vocab_path),
        "vocab_exists": vocab_path.exists(),
        "identity_path": str(identity_path),
        "identity_exists": identity_path.exists(),
    }
    resource_status = "ok" if vocab_path.exists() and identity_path.exists() else "warn"
    items.append(
        HealthCheckItem(
            "knowledge_files",
            resource_status,
            "资料库文件可用" if resource_status == "ok" else "资料库文件缺失或不完整",
            resource_details,
        )
    )

    enabled_tool_count = (surface_details or {}).get("admitted_count", len(tool_names))
    tool_status = "warn" if (surface_details or {}).get("warnings") else "ok"
    items.append(
        HealthCheckItem(
            "tools",
            tool_status,
            f"工具调用 {'开启' if config.runtime.tool_calling_enabled else '关闭'}，"
            f"可用工具 {enabled_tool_count} 个",
            {"enabled": config.runtime.tool_calling_enabled, "tools": tool_names,
             **(surface_details or {})},
        )
    )

    items.append(
        HealthCheckItem(
            "mcp",
            "ok" if not mcp_enabled or mcp_tool_count else "warn",
            mcp_status_summary,
            {"enabled": mcp_enabled, "tool_count": mcp_tool_count, **(mcp_surface_details or {})},
        )
    )

    search_env = os.getenv("SEARXNG_BASE_URL", "").strip()
    # 与同一报告区分 enabled/disabled 的口径一致：被禁用的 provider 不能
    # 提供内置搜索覆盖，否则 SearXNG 缺失时误判 ok。
    from quickquip.llm.responses_capabilities import RESPONSES_HOSTED_TOOLS

    hosted_search_disabled = bool(
        provider is not None
        and provider.enabled
        and provider.protocol == "openai_responses"
        and "web_search" in RESPONSES_HOSTED_TOOLS.get(provider.responses_profile, ())
        and not provider.responses_hosted_search
    )
    search_mode = (resolve_search_mode(
        provider, tools_allowed=config.runtime.tool_calling_enabled,
        local_search_enabled=config.auto_search.enabled,
    ) if provider is not None and provider.enabled else "none")
    builtin_covered = search_mode in BUILTIN_SEARCH_MODES
    search_needed = (
        (config.auto_search.enabled and not hosted_search_disabled)
        or "search_web" in tool_names
    )
    if search_mode == "responses_standalone":
        search_status = "warn"
        search_summary = "已选择独立搜索；推理探测不验证 alpha/search，请单独验收搜索端点"
    elif hosted_search_disabled:
        search_status = "ok"
        search_summary = "当前 provider 已显式关闭 Responses 托管搜索"
    elif search_env:
        search_status = "ok"
        search_summary = "搜索后端已配置"
    elif builtin_covered:
        # 存在开启内置搜索的 provider 时，联网检索由其服务端 grounding 覆盖，
        # SearXNG 缺失不再是该路径的阻断项。
        search_status = "ok"
        search_summary = "SearXNG 未配置，联网检索由当前 provider 原生搜索覆盖"
    elif search_needed:
        search_status = "warn"
        search_summary = "搜索后端未配置"
    else:
        search_status = "ok"
        search_summary = "搜索后端未配置"
    items.append(
        HealthCheckItem(
            "search",
            search_status,
            search_summary,
            {
                "mode": search_mode,
                "needed": search_needed,
                "base_url_configured": bool(search_env),
                "builtin_search_covered": builtin_covered,
                "hosted_search_disabled": hosted_search_disabled,
                **({"endpoint_probe": "not_run", "requires_namespace": True}
                   if search_mode == "responses_standalone" else {}),
            },
        )
    )

    img_cfg = config.image_preprocessing
    img_provider = config.providers.get(img_cfg.provider_id) if img_cfg.provider_id else None
    img_model = img_cfg.model or (img_provider.default_model if img_provider else "")
    image_model_declared_non_vision = bool(
        img_provider and img_model in img_provider.non_vision_models
    )
    if not img_cfg.enabled:
        image_status = "ok"
        image_summary = "图片预处理未启用"
    elif img_provider is None:
        image_status = "warn"
        image_summary = f"图片预处理 provider 不存在：{img_cfg.provider_id}"
    elif image_model_declared_non_vision:
        image_status = "warn"
        image_summary = f"图片预处理模型被标记为非视觉模型：{img_model}"
    elif not image_preprocessor_bound:
        image_status = "warn"
        image_summary = "图片预处理已配置但运行时未绑定"
    else:
        image_status = "ok"
        image_summary = f"图片预处理已绑定：{img_cfg.provider_id} / {img_model}"
    items.append(
        HealthCheckItem(
            "image_preprocessing",
            image_status,
            image_summary,
            {
                "enabled": img_cfg.enabled,
                "provider_id": img_cfg.provider_id,
                "provider_declared": img_provider is not None,
                "model": img_model,
                "model_declared_non_vision": image_model_declared_non_vision,
                "runtime_bound": image_preprocessor_bound,
            },
        )
    )

    # Sensitive-word filter visibility.
    # Summary stays terse and `details` deliberately omits the config file
    # path. `format_health_report(verbose=True)` happily prints whatever
    # is in `details` — and `/llm health verbose` posts that back into the
    # group chat, so leaking a filesystem path there would defeat the
    # whole "deploy-time word list, never disclosed publicly" stance.
    # Web Admin exposes only aggregate status through its own
    # /api/sensitive-filter/status endpoint.
    if sensitive_filter is None:
        sf_status = "warn"
        sf_summary = "敏感词过滤：未绑定"
        sf_details: dict[str, Any] = {"bound": False}
    elif not sensitive_filter.is_loaded:
        # File missing or empty: filter quietly passes everything. That's a
        # compliance gap worth flagging, but not an error — deployer may
        # simply not have populated the list yet.
        sf_status = "warn"
        sf_summary = "敏感词过滤：未配置"
        sf_details = {
            "bound": True,
            "loaded": False,
            "config_exists": sensitive_filter_path.exists(),
        }
    else:
        sf_status = "ok"
        sf_summary = "敏感词过滤：已启用"
        stats = sensitive_filter.stats
        sf_details = {
            "bound": True,
            "loaded": True,
            "config_exists": True,
            "total": stats["total"],
            "block": stats["block"],
            "soft": stats["soft"],
        }
    items.append(HealthCheckItem("sensitive_filter", sf_status, sf_summary, sf_details))

    if include_generation:
        generation = load_generation_config(generation_config_path)
        if generation.load_error:
            items.append(HealthCheckItem("generation", "warn", generation.load_error))
        else:
            items.append(
                HealthCheckItem(
                    "generation",
                    "ok",
                    "生成配置已加载",
                    {
                        "image_models": len(generation.image.models),
                        "audio_models": len(generation.audio.models),
                        "music_models": len(generation.music.models),
                    },
                )
            )

    bindings_ok = recent_buffer_bound and (
        chat_type == "private" or (stats_bound and rule_switch_bound)
    )
    items.append(
        HealthCheckItem(
            "runtime_bindings",
            "ok" if bindings_ok else "warn",
            "运行时依赖已绑定" if bindings_ok else "部分运行时依赖未绑定",
            {
                "recent_message_buffer": recent_buffer_bound,
                "stats_tracker": stats_bound,
                "rule_switch": rule_switch_bound,
            },
        )
    )

    elapsed_ms = round((time.monotonic() - started) * 1000, 1)
    return HealthReport(
        status=_overall_status(items),
        scope_key=scope_key,
        chat_type=chat_type,
        duration_ms=elapsed_ms,
        items=items,
    )


# Health items whose `details` are operator-only and must NOT be rendered
# back into chat, even when `/llm health verbose` is invoked. The chat-side
# response would otherwise expose deployment-time facts that the project
# treats as compliance-sensitive (filter coverage stats, etc.). Web Admin
# reads these items' details directly from `HealthReport.as_dict()` and
# bypasses the formatter, so it's unaffected.
_CHAT_DETAIL_REDACTED_ITEMS = frozenset({"sensitive_filter"})
_CHAT_DETAIL_REDACTED_KEYS = frozenset({
    "path",
    "vocab_path",
    "identity_path",
    "api_key_env",
})


def format_health_report(report: HealthReport, *, verbose: bool = False) -> str:
    icon = {"ok": "✅", "warn": "⚠️", "error": "❌"}.get(report.status, "ℹ️")
    lines = [f"{icon} LLM 健康检查：{report.status.upper()}（{report.duration_ms}ms）"]
    for item in report.items:
        item_icon = {"ok": "✅", "warn": "⚠️", "error": "❌"}.get(item.status, "ℹ️")
        lines.append(f"{item_icon} {item.name}：{item.summary}")
        if verbose and item.details and item.name not in _CHAT_DETAIL_REDACTED_ITEMS:
            for key, value in item.details.items():
                if key in _CHAT_DETAIL_REDACTED_KEYS:
                    continue
                lines.append(f"  - {key}: {value}")
    return "\n".join(lines)
