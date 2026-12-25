"""Task leases over published configuration and MCP resource generations."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field
from functools import wraps
from weakref import WeakSet

from quickquip.llm.config import CapabilityPacksConfig, LLMConfig, MCPConfig, ToolsConfig
from quickquip.llm.mcp import MCPClientManager
from quickquip.llm.mcp.types import server_allows_tool
from quickquip.llm.service_parts.scope_gate import PASSIVE_TRIGGER_KINDS
from quickquip.llm.provider.scheduler import apply_provider_limits
from quickquip.llm.tool_registry import ToolRegistry


@dataclass(frozen=True, slots=True)
class LiveToolAuthorization:
    revision: int
    tools_allowed: bool
    skills_enabled: bool
    tools: ToolsConfig
    capabilities: CapabilityPacksConfig
    mcp: MCPConfig
    manager: MCPClientManager

    @classmethod
    def capture(cls, config: LLMConfig, manager: MCPClientManager):
        return cls(
            config.revision, config.runtime.tool_calling_enabled, config.skills.enabled,
            deepcopy(config.tools),
            deepcopy(config.capability_packs), deepcopy(config.mcp), manager,
        )

    @property
    def replaces_tools(self) -> bool:
        return self.tools.enabled_mode == "replace"

    def allows_alias(self, alias: str) -> bool:
        return not self.replaces_tools or any(name.strip() == alias for name in self.tools.enabled)

    def pack_enabled(self, pack_id: str, trigger_kind) -> bool:
        from quickquip.llm.agent_records import TriggerKind
        from quickquip.llm.capability_pack import USE_CAPABILITY_TOOL_NAME

        blocked_triggers = PASSIVE_TRIGGER_KINDS | {TriggerKind.SCHEDULED_LLM}
        return (
            self.tools_allowed and self.mcp.enabled and self.capabilities.enabled
            and self.allows_alias(USE_CAPABILITY_TOOL_NAME)
            and (self.capabilities.allow_passive or trigger_kind not in blocked_triggers)
            and any(pack.id == pack_id and pack.enabled for pack in self.capabilities.packs)
        )

    def binding(self, manager, fingerprint, *, pack_id=None, trigger_kind=None):
        from quickquip.llm.capability_pack import USE_CAPABILITY_TOOL_NAME, matches_pack_tool
        from quickquip.llm.surface_plan import MCPBindingFingerprint

        if (fingerprint is None or manager is not self.manager or not self.tools_allowed
                or not self.mcp.enabled or not self.allows_alias(fingerprint.alias)):
            return None
        binding = manager.get_binding(fingerprint.alias)
        if binding is None or MCPBindingFingerprint.from_binding(binding) != fingerprint:
            return None
        server = next((s for s in self.mcp.servers if s.id == binding.server_id), None)
        if server is None or not server_allows_tool(server, binding.tool_name):
            return None
        owners = [
            pack for pack in self.capabilities.packs
            if self.capabilities.enabled and pack.enabled
            and matches_pack_tool(pack, binding, server)
        ]
        if len(owners) > 1:
            return None
        owner = owners[0] if owners else None
        if pack_id is not None:
            if (not self.pack_enabled(pack_id, trigger_kind)
                    or owner is None or owner.id != pack_id):
                return None
        elif (owner is not None and owner.hide_from_main
              and owner.id not in self.tools.pinned_packs
              and self.allows_alias(USE_CAPABILITY_TOOL_NAME)):
            return None
        return binding


@dataclass(eq=False)
class RuntimeResources:
    manager: MCPClientManager
    registry: ToolRegistry
    mcp_names: set[str] = field(default_factory=set)
    dirty: bool = True
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    startup_task: asyncio.Task | None = None
    leases: int = 0
    retired: bool = False
    closing: bool = False
    closed: bool = False
    drained: asyncio.Event = field(default_factory=asyncio.Event)

    def __post_init__(self):
        self.drained.set()


@dataclass(eq=False)
class RuntimeSnapshot:
    config: LLMConfig
    resources: RuntimeResources
    image_preprocessor: object = None
    _scheduler_loops: WeakSet[asyncio.AbstractEventLoop] = field(
        default_factory=WeakSet, init=False, repr=False,
    )

    def apply_provider_limits(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # Startup can build the configuration before the bot loop exists.
            return
        if loop not in self._scheduler_loops:
            apply_provider_limits({p.id: p.max_concurrency for p in self.config.providers.values()})
            self._scheduler_loops.add(loop)


@dataclass
class TaskToolBindings:
    owner: object
    registry: ToolRegistry
    skills: dict
    skill_tools_registered: bool
    skill_registered_names: list[str]


_TASK_TOOLS: ContextVar[TaskToolBindings | None] = ContextVar("quickquip_task_tools", default=None)


_LEASE: ContextVar[tuple[object, RuntimeSnapshot] | None] = ContextVar(
    "quickquip_configuration_lease", default=None
)
_REQUEST_PROVIDER: ContextVar[tuple[object, object] | None] = ContextVar(
    "quickquip_request_provider", default=None
)


def current_snapshot(owner) -> RuntimeSnapshot | None:
    lease = _LEASE.get()
    return lease[1] if lease is not None and lease[0] is owner else None


def snapshot_entry(method):
    """Pin all service reads through nested tools and asynchronous billing."""
    @wraps(method)
    async def wrapped(self, *args, **kwargs):
        async with self.configuration_lease():
            return await method(self, *args, **kwargs)
    return wrapped


def chat_model_entry(method):
    @wraps(method)
    async def wrapped(self, request, **kwargs):
        async with self.configuration_lease():
            if self.config.load_error or self.store is None:
                return await method(self, request, **kwargs)
            from quickquip.llm.config_document import resolve_model_provider
            settings = self.get_chat_settings(request.chat_id, chat_type=request.chat_type)
            try:
                provider = resolve_model_provider(self.config, settings.provider_id, settings.model)
            except ValueError:
                provider = None
            token = _REQUEST_PROVIDER.set((self, provider))
            try:
                return await method(self, request, **kwargs)
            finally:
                _REQUEST_PROVIDER.reset(token)
    return wrapped


def leased_service(get_service):
    """Adapter/job entry with an injected service getter."""
    def decorate(function):
        @wraps(function)
        async def wrapped(*args, **kwargs):
            service = get_service(*args, **kwargs)
            if hasattr(service, "configuration_lease"):
                async with service.configuration_lease():
                    return await function(*args, **kwargs)
            return await function(*args, **kwargs)
        return wrapped
    return decorate


class RuntimeSnapshotMixin:
    def effective_request_provider(self, provider_id):
        entry = _REQUEST_PROVIDER.get()
        if entry is not None and entry[0] is self:
            provider = entry[1]
            if provider is not None and provider.id == provider_id:
                return provider
        return self.config.providers.get(provider_id)

    def _init_configuration_leases(self):
        self._configuration_gate = asyncio.Lock()
        self._configuration_stopping = False
        self._configuration_fenced = False
        self._configuration_boot_check = None
        self._retired_resources: set[RuntimeResources] = set()
        self._resource_cleanup_tasks: set[asyncio.Task] = set()
        self._runtime_snapshot = RuntimeSnapshot(
            self._config, RuntimeResources(self._mcp_manager, self._tool_registry),
            self._image_preprocessor,
        )
        self._live_auth = LiveToolAuthorization.capture(self._config, self._mcp_manager)
        self._bind_mcp_status_owner(self._mcp_manager)

    def _bind_mcp_status_owner(self, manager):
        manager.is_status_owner = lambda: self._live_auth.manager is manager

    def is_live_pack_enabled(self, pack_id, trigger_kind):
        return self._live_auth.pack_enabled(pack_id, trigger_kind)

    def authorized_mcp_binding(self, manager, fingerprint, **scope):
        return self._live_auth.binding(manager, fingerprint, **scope)

    def _snapshot(self):
        return current_snapshot(self) or getattr(self, "_runtime_snapshot", None)

    @property
    def config(self):
        if current_snapshot(self) is None:
            checker = getattr(self, "_configuration_boot_check", None)
            if checker is not None:
                try:
                    checker()
                except Exception:
                    self.fence_configuration_runtime()
                    raise
        snapshot = self._snapshot()
        return snapshot.config if snapshot is not None else self._config

    @config.setter
    def config(self, value):
        # Assignment creates a new view; active leases keep their old view.
        snapshot = getattr(self, "_runtime_snapshot", None)
        self._config = value
        if snapshot is not None:
            self._runtime_snapshot = RuntimeSnapshot(
                value, snapshot.resources, snapshot.image_preprocessor
            )
            self._live_auth = LiveToolAuthorization.capture(value, snapshot.resources.manager)
            self._runtime_snapshot.apply_provider_limits()
            self._scope_gate.update_group_limit(value.runtime.group_max_concurrency)

    @property
    def mcp_manager(self):
        snapshot = self._snapshot()
        return snapshot.resources.manager if snapshot is not None else self._mcp_manager

    @mcp_manager.setter
    def mcp_manager(self, value):
        self._mcp_manager = value
        snapshot = self._snapshot()
        if snapshot is not None:
            snapshot.resources.manager = value
            if snapshot is self._runtime_snapshot:
                self._live_auth = LiveToolAuthorization.capture(snapshot.config, value)
                self._bind_mcp_status_owner(value)

    @property
    def tool_registry(self):
        binding = _TASK_TOOLS.get()
        if binding is not None and binding.owner is self:
            return binding.registry
        snapshot = self._snapshot()
        return snapshot.resources.registry if snapshot is not None else self._tool_registry

    @tool_registry.setter
    def tool_registry(self, value):
        self._tool_registry = value
        snapshot = self._snapshot()
        if snapshot is not None:
            snapshot.resources.registry = value

    @property
    def image_preprocessor(self):
        snapshot = self._snapshot()
        return snapshot.image_preprocessor if snapshot is not None else self._image_preprocessor

    @image_preprocessor.setter
    def image_preprocessor(self, value):
        self._image_preprocessor = value
        snapshot = self._snapshot()
        if snapshot is not None:
            snapshot.image_preprocessor = value

    @contextmanager
    def configuration_view(self, snapshot):
        """Prepare resources or scheduler descriptions with an explicit view."""
        from quickquip.common.runtime_environment import credential_scope

        with credential_scope():
            previous = current_snapshot(self)
            token = _LEASE.set((self, snapshot))
            tools_token = _TASK_TOOLS.set(None) if previous is not snapshot else None
            try:
                yield snapshot
            finally:
                _LEASE.reset(token)
                if tools_token is not None:
                    _TASK_TOOLS.reset(tools_token)

    @contextmanager
    def isolated_tool_registry(self):
        token = _TASK_TOOLS.set(TaskToolBindings(
            self, self.tool_registry.fork(), {}, False, [],
        ))
        try:
            yield
        finally:
            _TASK_TOOLS.reset(token)

    @asynccontextmanager
    async def configuration_lease(self):
        # Lightweight degraded/test hosts retain the same entry contract.
        if not hasattr(self, "_runtime_snapshot"):
            from quickquip.llm.usage import configuration_pricing
            with configuration_pricing(self.config):
                yield self.config
            return
        async with self._configuration_gate:
            if self._configuration_fenced and current_snapshot(self) is None:
                from quickquip.llm.config_errors import ConfigError
                raise ConfigError(
                    "runtime_superseded", "A newer bot boot owns configuration control"
                )
            if self._configuration_stopping and current_snapshot(self) is None:
                raise RuntimeError("LLM configuration runtime is shutting down")
            if current_snapshot(self) is None and self._configuration_boot_check is not None:
                try:
                    self._configuration_boot_check()
                except Exception:
                    self.fence_configuration_runtime()
                    raise
            self._runtime_snapshot.apply_provider_limits()
            snapshot = current_snapshot(self) or self._runtime_snapshot
            snapshot.resources.leases += 1
            snapshot.resources.drained.clear()
        from quickquip.llm.usage import configuration_pricing
        try:
            with self.configuration_view(snapshot), configuration_pricing(snapshot.config):
                existing = _TASK_TOOLS.get()
                tools_token = None
                if existing is None or existing.owner is not self:
                    tools_token = _TASK_TOOLS.set(TaskToolBindings(
                        self, snapshot.resources.registry.fork(),
                        dict(getattr(self, "_initial_skill_catalog", {})),
                        getattr(self, "_initial_skill_registered", False),
                        list(getattr(self, "_initial_skill_names", [])),
                    ))
                try:
                    yield snapshot.config
                finally:
                    if tools_token is not None:
                        _TASK_TOOLS.reset(tools_token)
        finally:
            snapshot.resources.leases -= 1
            if snapshot.resources.leases == 0:
                snapshot.resources.drained.set()
            self._release_retired(snapshot.resources)

    def _release_retired(self, resources):
        if (
            resources.retired
            and resources.leases == 0
            and not resources.closing
            and not resources.closed
        ):
            resources.closing = True
            task = asyncio.create_task(self._close_resources(resources))
            self._resource_cleanup_tasks.add(task)
            task.add_done_callback(self._resource_cleanup_tasks.discard)

    def create_configuration_task(self, coroutine):
        """Reserve the parent lease before scheduling a background child."""
        snapshot = self._snapshot()
        if snapshot is None:
            return asyncio.create_task(coroutine)
        snapshot.resources.leases += 1
        snapshot.resources.drained.clear()
        tools = _TASK_TOOLS.get()

        async def run():
            from quickquip.llm.usage import configuration_pricing
            try:
                with self.configuration_view(snapshot), configuration_pricing(snapshot.config):
                    token = _TASK_TOOLS.set(tools)
                    try:
                        return await coroutine
                    finally:
                        _TASK_TOOLS.reset(token)
            finally:
                snapshot.resources.leases -= 1
                if snapshot.resources.leases == 0:
                    snapshot.resources.drained.set()
                self._release_retired(snapshot.resources)
        return asyncio.create_task(run())

    async def _close_resources(self, resources):
        import logging

        try:
            startup_task = resources.startup_task
            if startup_task is not None and not startup_task.done():
                startup_task.cancel()
                try:
                    await asyncio.wait_for(
                        asyncio.gather(startup_task, return_exceptions=True),
                        timeout=0.5,
                    )
                except asyncio.TimeoutError:
                    logging.getLogger(__name__).warning(
                        "startup_task did not finish promptly during resource close; detaching"
                    )
            await resources.manager.aclose()
        finally:
            resources.closed = True
            self._retired_resources.discard(resources)

    def prepare_configuration(self, config, *, force_mcp=False):
        old = self._runtime_snapshot
        resources = old.resources
        if force_mcp or old.config.mcp != config.mcp:
            resources = RuntimeResources(MCPClientManager(), ToolRegistry())
            self._bind_mcp_status_owner(resources.manager)
        snapshot = RuntimeSnapshot(config, resources)
        with self.configuration_view(snapshot):
            if resources is not old.resources:
                self._register_builtin_tools()
                self.register_skill_tools()
            self.rebuild_image_preprocessor()
        return snapshot

    def activate_configuration(self, snapshot):
        old = self._runtime_snapshot
        self._runtime_snapshot = snapshot
        self._config = snapshot.config
        self._live_auth = LiveToolAuthorization.capture(snapshot.config, snapshot.resources.manager)
        snapshot.resources.manager.surface_status = {}
        snapshot.resources.manager.write_status_file()
        snapshot.apply_provider_limits()
        self._scope_gate.update_group_limit(snapshot.config.runtime.group_max_concurrency)
        if old.resources is not snapshot.resources:
            old.resources.retired = True
            self._retired_resources.add(old.resources)
            self._release_retired(old.resources)

    def fence_configuration_runtime(self):
        """Stop new work; tasks with a pre-existing lease may finish."""
        self._configuration_fenced = True
        self._configuration_stopping = True

    async def drain_configuration_resources(self, *, timeout: float | None = None):
        import logging

        logger = logging.getLogger(__name__)
        self._configuration_stopping = True
        generations = {*self._retired_resources}
        if self._runtime_snapshot is not None:
            generations.add(self._runtime_snapshot.resources)

        # Phase 1: wait for active leases to drain (bounded when timeout is set).
        wait_all = asyncio.gather(*(resources.drained.wait() for resources in generations))
        if timeout is None:
            await wait_all
        else:
            try:
                await asyncio.wait_for(wait_all, timeout=timeout)
            except asyncio.TimeoutError:
                logger.warning(
                    "drain_configuration_resources timed out waiting for active leases; "
                    "proceeding with resource teardown"
                )

        # Re-snapshot generations in case a retirement happened while draining.
        generations = {*generations, *self._retired_resources}
        if self._runtime_snapshot is not None:
            generations.add(self._runtime_snapshot.resources)

        # Phase 2: cancel ONLY pending startup_tasks (with a short bounded wait) so any
        # in-flight _resource_cleanup_tasks unblock promptly into manager.aclose()
        # instead of being cancelled themselves.
        startup_tasks: list[asyncio.Task] = []
        for resources in generations:
            if resources.startup_task is not None and not resources.startup_task.done():
                resources.startup_task.cancel()
                startup_tasks.append(resources.startup_task)
        if startup_tasks:
            if timeout is None:
                await asyncio.gather(*startup_tasks, return_exceptions=True)
            else:
                try:
                    await asyncio.wait_for(
                        asyncio.gather(*startup_tasks, return_exceptions=True),
                        timeout=0.5,
                    )
                except asyncio.TimeoutError:
                    logger.warning(
                        "drain_configuration_resources detached %d uncooperative startup tasks",
                        len(startup_tasks),
                    )

        # Phase 3: await both active cleanup tasks and new closes for every generation
        # not already closing/closed under a dedicated bounded teardown budget.
        async def _close_one(resources) -> None:
            try:
                await resources.manager.aclose()
            finally:
                resources.closed = True
                self._retired_resources.discard(resources)

        tasks_to_await: list = list(self._resource_cleanup_tasks)
        for resources in generations:
            if not resources.closing and not resources.closed:
                resources.closing = True
                tasks_to_await.append(_close_one(resources))
        if not tasks_to_await:
            return
        if timeout is None:
            await asyncio.gather(*tasks_to_await, return_exceptions=True)
            return
        teardown_budget = max(2.0, min(timeout, 3.0))
        try:
            await asyncio.wait_for(
                asyncio.gather(*tasks_to_await, return_exceptions=True),
                timeout=teardown_budget,
            )
        except asyncio.TimeoutError:
            logger.warning(
                "drain_configuration_resources timed out closing MCP managers"
            )


def _resource_property(name):
    def get(self):
        snapshot = self._snapshot()
        if snapshot is not None:
            return getattr(snapshot.resources, name)
        return getattr(self, "_initial_" + name)

    def set_(self, value):
        snapshot = self._snapshot()
        if snapshot is not None:
            setattr(snapshot.resources, name, value)
        else:
            setattr(self, "_initial_" + name, value)
    return property(get, set_)


for _attribute, _field in {
    "_mcp_tool_names": "mcp_names", "_mcp_dirty": "dirty", "_mcp_lock": "lock",
    "_mcp_startup_task": "startup_task",
}.items():
    setattr(RuntimeSnapshotMixin, _attribute, _resource_property(_field))


def _task_tools_property(field, initial):
    def get(self):
        binding = _TASK_TOOLS.get()
        if binding is not None and binding.owner is self:
            return getattr(binding, field)
        return getattr(self, initial)

    def set_(self, value):
        binding = _TASK_TOOLS.get()
        if binding is not None and binding.owner is self:
            setattr(binding, field, value)
        else:
            setattr(self, initial, value)
    return property(get, set_)


for _attribute, _field, _initial in (
    ("_skills_catalog_by_name", "skills", "_initial_skill_catalog"),
    ("_skill_tools_registered", "skill_tools_registered", "_initial_skill_registered"),
    ("_skill_registered_names", "skill_registered_names", "_initial_skill_names"),
):
    setattr(RuntimeSnapshotMixin, _attribute, _task_tools_property(_field, _initial))
