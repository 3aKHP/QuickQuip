"""MCP lifecycle mixin: client sync, background startup, shutdown, tool re-registration.

Extracted from ``tools.py`` (v1.12.1 P9) so the MCP connection lifecycle —
dirty tracking, the background startup task, shutdown drain, and re-registering
MCP tool aliases into the tool registry — has a single owner, separate from
builtin tool declarations and tool handlers.

MRO contract: McpLifecycleMixin reads only host-owned public attributes —
``self.mcp_manager``, ``self.config``, ``self.tool_registry`` (all initialised
in ``LLMService.__init__``) — plus its own ``self._mcp_*`` state, initialised
by ``_init_mcp_lifecycle()``.
It never reaches into another mixin's private state; other mixins and the host
must go through the public interface (``ensure_mcp_ready`` / ``startup`` /
``shutdown`` / ``reload_mcp`` / ``start_mcp_background`` for lifecycle actions,
``mcp_tool_names`` / ``is_mcp_dirty`` / ``is_mcp_initializing`` for read-only
state, ``mark_mcp_dirty`` for invalidation) instead of touching
``self._mcp_*``.
"""
from __future__ import annotations

import asyncio
import logging

from quickquip.llm.tools import LLMToolOutput

logger = logging.getLogger(__name__)


class McpLifecycleMixin:
    def _init_mcp_lifecycle(self) -> None:
        self._mcp_tool_names: set[str] = set()
        self._mcp_dirty = True
        self._mcp_lock = asyncio.Lock()
        self._mcp_startup_task: asyncio.Task[None] | None = None

    # ── public narrow interface over ``self._mcp_*`` ─────────────────
    # Tests pin the private names (they write ``svc._mcp_dirty`` /
    # ``host._mcp_tool_names`` directly), so the private attributes stay;
    # these accessors read them live.

    @property
    def mcp_tool_names(self) -> frozenset[str]:
        """Read-only view of the MCP tool aliases currently in the registry."""
        return frozenset(self._mcp_tool_names)

    def is_mcp_dirty(self) -> bool:
        return self._mcp_dirty or self.mcp_manager.needs_refresh

    def mark_mcp_dirty(self) -> None:
        self._mcp_dirty = True

    def is_mcp_initializing(self) -> bool:
        # Delegates through ``self`` so instance-level monkeypatching of
        # ``_is_mcp_initializing`` (pinned by tests) keeps working.
        return self._is_mcp_initializing()

    def _clear_mcp_tools(self) -> None:
        self.tool_registry.unregister_by_source("mcp:")
        self._mcp_tool_names.clear()

    def _register_mcp_tools(self) -> None:
        from quickquip.llm.surface_plan import mcp_tool_spec

        self._clear_mcp_tools()
        manager = self.mcp_manager
        if not self.config.mcp.enabled:
            return
        for binding in manager.bindings.values():
            async def handler(arguments, context, *, alias=binding.alias):
                plan = context.surface_plan
                frozen = plan.mcp_bindings.get(alias) if plan else None
                if self.authorized_mcp_binding(manager, frozen) is None:
                    return LLMToolOutput('{"error":"binding_revoked"}', is_error=True)
                return await manager.execute(alias, arguments, context)

            self.tool_registry.register(
                mcp_tool_spec(binding), handler, source=f"mcp:{binding.server_id}",
            )
            self._mcp_tool_names.add(binding.alias)

    def record_mcp_surface(
        self,
        plan,
        *,
        chat_type,
        history_enabled,
        stickers_enabled=False,
        provider_id,
        model,
    ):
        manager = self.mcp_manager
        live = self._live_auth
        if live.manager is not manager or self._runtime_snapshot.config is not self.config:
            return
        surface = {
            "revision": live.revision, "chat_type": chat_type, "provider": provider_id,
            "model": model, "history_enabled": history_enabled,
            "stickers_enabled": stickers_enabled,
            "admitted_count": plan.admitted_count,
            "mcp_admitted_count": len(plan.mcp_bindings),
            "estimated_schema_tokens": plan.estimated_schema_tokens,
            "admitted_aliases": sorted(plan.mcp_bindings),
            "active_pack_count": len(plan.capability_catalog_packs),
            "skipped_groups": list(plan.skipped_groups), "warnings": list(plan.warnings),
        }
        if manager.surface_status == surface:
            return
        for warning in plan.warnings:
            if warning == "surface_budget_exceeded:core_builtins":
                logger.error("Main tool surface exceeds budget for core tools (%s/%s)",
                             provider_id, model)
            else:
                logger.warning("Main tool surface (%s/%s): %s", provider_id, model, warning)
        manager.surface_status = surface
        manager.write_status_file()

    async def ensure_mcp_ready(self, force: bool = False, force_pull: bool = False) -> None:
        pulled_config = None
        pull_errors = None
        if force_pull and (force or self.is_mcp_dirty()) and self.config.mcp.enabled:
            pulled_config = self.config.mcp
            pull_errors = await self.mcp_manager.pull_docker_images(pulled_config)
        async with self._mcp_lock:
            if not force and not self.is_mcp_dirty():
                self._register_mcp_tools()
                return
            manager = self.mcp_manager
            same_config = pulled_config is not None and self.config.mcp == pulled_config
            sync_kwargs: dict[str, object] = {"force_pull": force_pull}
            if same_config:
                sync_kwargs["pre_pulled"] = True
                if pull_errors:
                    sync_kwargs["pull_errors"] = pull_errors
            if force and manager.needs_refresh:
                await manager.sync(self.config.mcp, force=True, **sync_kwargs)
            else:
                await manager.sync(self.config.mcp, **sync_kwargs)
            self._register_mcp_tools()
            self._mcp_dirty = False

    def _is_mcp_initializing(self) -> bool:
        return self._mcp_startup_task is not None and not self._mcp_startup_task.done()

    async def _run_mcp_startup(self, force: bool, force_pull: bool = False) -> None:
        try:
            await self.ensure_mcp_ready(force=force, force_pull=force_pull)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("MCP background startup failed")
        finally:
            self._mcp_startup_task = None

    def start_mcp_background(self, force: bool = False, force_pull: bool = False) -> None:
        if self._is_mcp_initializing():
            return
        self._mcp_startup_task = asyncio.create_task(
            self._run_mcp_startup(force=force, force_pull=force_pull),
            name="quickquip-mcp-startup",
        )

    async def startup(self, *, background: bool = False) -> None:
        if self.config.load_error:
            return
        if background:
            self.start_mcp_background(force=True)
            return
        await self.ensure_mcp_ready(force=True)

    async def shutdown(self, *, timeout: float | None = None) -> None:
        if hasattr(self, "_runtime_snapshot"):
            await self.drain_configuration_resources(timeout=timeout)
            return

        # Phase 1: cancel and await any background startup task.
        startup_task = self._mcp_startup_task
        if startup_task is not None:
            startup_task.cancel()
            try:
                if timeout is None:
                    await asyncio.gather(startup_task, return_exceptions=True)
                else:
                    await asyncio.wait_for(
                        asyncio.gather(startup_task, return_exceptions=True),
                        timeout=timeout,
                    )
            except asyncio.TimeoutError:
                logger.warning("MCP startup task cancellation timed out during shutdown")
            finally:
                self._mcp_startup_task = None

        # Phase 2: unconditionally close the MCP manager under its own bounded budget.
        if timeout is None:
            await self.mcp_manager.aclose()
            return
        teardown_budget = max(2.0, min(timeout, 3.0))
        try:
            await asyncio.wait_for(self.mcp_manager.aclose(), timeout=teardown_budget)
        except asyncio.TimeoutError:
            logger.warning("MCP manager aclose timed out during shutdown")

    async def reload_mcp(self, *, background: bool = False) -> None:
        """重连所有 MCP 服务器，对 docker transport 强制 pull 最新镜像。"""
        if hasattr(self, "_runtime_snapshot"):
            base = self._runtime_snapshot
            base.resources.manager.invalidate_all_tools()
            snapshot = self.prepare_configuration(base.config, force_mcp=True)
            try:
                if not background:
                    with self.configuration_view(snapshot):
                        await self.ensure_mcp_ready(force=True, force_pull=True)
                async with self._configuration_gate:
                    if self._runtime_snapshot is not base:
                        raise RuntimeError(
                            "Configuration changed during MCP preparation; retry reload"
                        )
                    self.activate_configuration(snapshot)
                if background:
                    with self.configuration_view(snapshot):
                        self.start_mcp_background(force=True, force_pull=True)
            except BaseException:
                if snapshot is not self._runtime_snapshot:
                    await self._close_resources(snapshot.resources)
                raise
            return
        self.mcp_manager.invalidate_all_tools()
        self._mcp_dirty = True
        if background:
            self.start_mcp_background(force=True, force_pull=True)
            return
        await self.ensure_mcp_ready(force=True, force_pull=True)
