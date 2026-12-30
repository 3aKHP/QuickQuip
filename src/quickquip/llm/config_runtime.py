"""Bot-owned consumer of immutable configuration control operations."""
from __future__ import annotations

from quickquip.llm.epoch import create_epoch_id
from quickquip.llm.session import create_session_identity

import asyncio
import errno
from dataclasses import asdict, replace
from importlib.metadata import PackageNotFoundError, version
import json
import logging
from quickquip.common.runtime_environment import get as runtime_env_get
import time
import uuid

from quickquip.common.http_client import UnsafeUrlError
from quickquip.common.sanitize import sanitize_error_message
from quickquip.llm.config_document import (
    compile_document,
    environment_references,
    resolve_model_provider,
    sanitize_legacy_published_document,
)
from quickquip.llm.config_errors import ConfigError
from quickquip.llm.provider.scheduler import CallPriority, provider_call_priority
from quickquip.llm.provider_health import probe_provider, validate_probe_target_syntax
from quickquip.llm.sanitize import sanitize_trace_call_for_persistence
from quickquip.llm.usage import configuration_pricing

_MAX_INLINE_TRACE_CALLS = 20
_MAX_INLINE_TRACE_CALLS_BYTES = 64 * 1024
_COMPACT_SHORT_FIELD_BYTES = 256
_COMPACT_LONG_FIELD_BYTES = 1024


def _truncate_utf8(value: str, max_bytes: int) -> str:
    encoded = value.encode("utf-8")
    if len(encoded) <= max_bytes:
        return value
    if max_bytes <= 3:
        return encoded[:max_bytes].decode("utf-8", errors="ignore")
    return encoded[: max_bytes - 3].decode("utf-8", errors="ignore") + "..."


def _compact_trace_entry(entry: dict) -> dict:
    """Build a strictly byte-bounded summary when even one trace entry exceeds budget."""
    short_str_fields = (
        "id",
        "call_id",
        "provider",
        "provider_id",
        "model",
        "method",
        "state",
        "error_type",
    )
    long_str_fields = ("url", "error", "error_message")
    numeric_fields = (
        "request_bytes",
        "response_status",
        "response_bytes",
        "response_raw_bytes",
        "duration_ms",
    )
    compact: dict = {}
    for key in short_str_fields:
        if key not in entry or entry[key] is None:
            continue
        val = entry[key]
        if isinstance(val, str):
            compact[key] = _truncate_utf8(val, _COMPACT_SHORT_FIELD_BYTES)
        elif isinstance(val, (int, float, bool)):
            compact[key] = val
    for key in long_str_fields:
        if key not in entry or entry[key] is None:
            continue
        val = entry[key]
        if isinstance(val, str):
            compact[key] = _truncate_utf8(val, _COMPACT_LONG_FIELD_BYTES)
    for key in numeric_fields:
        if key in entry and isinstance(entry[key], (int, float, bool)):
            compact[key] = entry[key]
    compact["truncated"] = True
    try:
        encoded_len = len(
            json.dumps(compact, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        )
    except (TypeError, ValueError):
        encoded_len = _MAX_INLINE_TRACE_CALLS_BYTES + 1
    if 2 + encoded_len <= _MAX_INLINE_TRACE_CALLS_BYTES:
        return compact
    minimal: dict = {"truncated": True}
    for key in ("id", "call_id", "state"):
        val = entry.get(key)
        if isinstance(val, str):
            minimal[key] = _truncate_utf8(val, 128)
        elif isinstance(val, bool):
            minimal[key] = val
        elif isinstance(val, int) and abs(val) < 10**18:
            minimal[key] = val
        elif isinstance(val, float) and val == val and abs(val) < 1e18:
            minimal[key] = val
    return minimal


def _cap_trace_calls(trace_calls: list[dict]) -> list[dict]:
    """Bound inline trace_calls stored inside config_operations.result."""
    capped: list[dict] = []
    total_bytes = 2  # "[]"
    for entry in trace_calls[:_MAX_INLINE_TRACE_CALLS]:
        try:
            encoded = json.dumps(entry, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            encoded_len = len(encoded)
        except (TypeError, ValueError):
            continue
        sep = 1 if capped else 0
        if total_bytes + sep + encoded_len > _MAX_INLINE_TRACE_CALLS_BYTES:
            if not capped:
                capped.append(_compact_trace_entry(entry))
            break
        capped.append(entry)
        total_bytes += sep + encoded_len
    return capped

logger = logging.getLogger(__name__)


def initialize_for_bot(service, legacy_path=None, *, wait_seconds=20, sleep=time.sleep):
    """A read-only bot waits for a writable Web/CLI initializer to prepare assets."""
    try:
        service.initialize(legacy_path)
    except OSError as exc:
        if not isinstance(exc, PermissionError) and exc.errno != errno.EROFS:
            raise
        deadline = time.monotonic() + wait_seconds
        while time.monotonic() < deadline:
            if service.path.exists():
                try:
                    service.store.verify()
                    return service.read("published")
                except ConfigError as pending:
                    if pending.code != "unsupported_schema" or not isinstance(
                        pending.details, dict,
                    ):
                        raise
                    if pending.details.get("actual") != 1:
                        raise
            sleep(min(0.25, max(0, deadline - time.monotonic())))
        raise ConfigError(
            "migration_required",
            "Writable Web/CLI initialization must prepare configuration assets",
        ) from None
    return service.read("published")


class ConfigRuntimeWorker:
    """Prepare outside transactions, fence publication, then confirm actual load."""

    def __init__(self, service, runtime, *, compiler=compile_document, schedules=None):
        self.service = service
        self.runtime = runtime
        self.compiler = compiler
        self.schedules = schedules
        self.boot_id = uuid.uuid4().hex
        self._tick_lock = asyncio.Lock()
        try:
            self.application_version = version("quickquip")
        except PackageNotFoundError:
            self.application_version = "unknown"
        initial_config = runtime.config
        self.boot_id = service.register_bot_boot(
            self.boot_id, initial_config.revision, application_version=self.application_version
        )
        runtime._configuration_boot_check = lambda: service.assert_bot_boot(self.boot_id)
        # Once registration fences older boots, the published pointer stays stable until
        # this worker begins consuming operations. A startup paused before registration
        # must refresh the pointer rather than accepting new work with an older snapshot.
        published = service.read("published")
        if published["revision"] != runtime.config.revision:
            current = runtime.config
            config = self._compile(published["document"], revision=published["revision"])
            snapshot = runtime.prepare_configuration(config)
            if schedules is not None:
                with runtime.configuration_view(snapshot):
                    schedules(current, config)
            runtime.activate_configuration(snapshot)
            if snapshot.resources.dirty:
                with runtime.configuration_view(snapshot):
                    runtime.start_mcp_background()

    def _compile(self, document, *, revision):
        if self.compiler is compile_document:
            return self.compiler(
                document,
                revision=revision,
                config_dir=self.service.config_dir,
                skills_root=getattr(self.service, "skills_root", None),
            )
        return self.compiler(
            document,
            revision=revision,
            config_dir=self.service.config_dir,
        )

    def _capture_runtime_component_snapshot(self) -> dict:
        """Capture event-loop-owned runtime & MCP status into an immutable snapshot."""
        runtime = self.runtime
        statuses = tuple(
            (s.id, bool(s.enabled), bool(s.connected), s.failure_kind)
            for s in runtime.mcp_manager.get_statuses()
        )
        return {
            "revision": runtime.config.revision,
            "core_ready": bool(not runtime.config.load_error and runtime.storage_available),
            "is_preparing": bool(runtime.is_mcp_initializing() or runtime.is_mcp_dirty()),
            "statuses": statuses,
        }

    def _build_components_from_snapshot(self, snapshot: dict) -> dict:
        """Pure SQLite/env component assembly safe to run on a worker thread."""
        required = set(environment_references(self.service.read("published")["document"]))
        try:
            draft_doc = self.service.read("draft")["document"]
            required.update(environment_references(draft_doc))
        except Exception as exc:
            logger.warning(
                "Skipping draft environment references during component report: %s",
                type(exc).__name__,
            )
        statuses = snapshot["statuses"]
        is_preparing = snapshot["is_preparing"]
        return {
            "environment": [{"name": name, "configured": bool(runtime_env_get(name))}
                            for name in sorted(required)],
            "core": {"state": "ready" if snapshot["core_ready"] else "failed"},
            "mcp": {
                "state": "preparing" if is_preparing else (
                    "degraded"
                    if any(enabled and not connected for _, enabled, connected, _ in statuses)
                    else "ready"
                ),
                "servers": [{"id": server_id, "connected": connected,
                             "failure_code": failure_code}
                            for server_id, _, connected, failure_code in statuses],
            },
        }

    def components(self):
        return self._build_components_from_snapshot(self._capture_runtime_component_snapshot())

    def _report_with_snapshot(self, snapshot: dict) -> None:
        try:
            self.service.report_bot(
                self.boot_id,
                snapshot["revision"],
                self._build_components_from_snapshot(snapshot),
                application_version=self.application_version,
            )
        except ConfigError as exc:
            if exc.code == "runtime_superseded":
                self.runtime.fence_configuration_runtime()
            raise

    def report(self):
        self._report_with_snapshot(self._capture_runtime_component_snapshot())

    def _verify(self, operation):
        self.service.assert_bot_boot(self.boot_id)
        with self.service.execution.connect() as conn:
            self.service.tasks.assert_claim(conn, operation["id"], operation["claim_token"])

    def _known_surface_bindings(self, config):
        current = self.runtime._runtime_snapshot
        if not config.mcp.enabled or not current.config.mcp.enabled:
            return {}
        previous = {server.id: server for server in current.config.mcp.servers}
        unchanged = {
            server.id for server in config.mcp.servers
            if server.enabled and previous.get(server.id) == server
        }
        return {
            alias: binding for alias, binding in current.resources.manager.bindings.items()
            if binding.server_id in unchanged
        }

    @staticmethod
    def _surface_binding_versions(bindings):
        from quickquip.llm.surface_plan import MCPBindingFingerprint

        return {alias: MCPBindingFingerprint.from_binding(binding)
                for alias, binding in bindings.items()}

    def _validate_local(self, config, document, *, known_bindings=None):
        from quickquip.llm.config_preflight import validate_runtime_configuration

        bindings = (
            dict(known_bindings)
            if known_bindings is not None
            else self._known_surface_bindings(config)
        )
        validate_runtime_configuration(
            config,
            document,
            known_mcp_bindings=bindings,
            config_dir=self.service.config_dir,
            skills_root=getattr(self.service, "skills_root", None),
        )
        return self._surface_binding_versions(bindings)

    def _validate_overrides(self, document):
        self.service.validate_group_overrides(document)

    async def _renew(self, operation):
        while True:
            await asyncio.sleep(5)
            await asyncio.to_thread(self.service.assert_bot_boot, self.boot_id)
            await asyncio.to_thread(
                self.service.tasks.heartbeat, operation["id"], operation["claim_token"]
            )
            await self._async_report()

    async def _async_report(self) -> None:
        if type(self).report is not ConfigRuntimeWorker.report or (
            "report" in self.__dict__
        ):
            # Preserve direct monkeypatches on worker.report.
            await asyncio.to_thread(self.report)
            return
        snapshot = self._capture_runtime_component_snapshot()
        await asyncio.to_thread(self._report_with_snapshot, snapshot)

    async def _async_components(self) -> dict:
        if type(self).components is not ConfigRuntimeWorker.components or (
            "components" in self.__dict__
        ):
            return await asyncio.to_thread(self.components)
        snapshot = self._capture_runtime_component_snapshot()
        return await asyncio.to_thread(self._build_components_from_snapshot, snapshot)

    async def _probe(self, operation, config):
        session = create_session_identity()
        epoch_id = create_epoch_id()
        payload = operation["payload"]
        published_doc = await asyncio.to_thread(self.service.read, "published")
        published_rev = (published_doc or {}).get("revision")
        is_draft = (
            payload.get("source") == "draft"
            or operation.get("target_revision") != published_rev
        )
        provider = resolve_model_provider(config, payload["provider_id"], payload["model"])
        with configuration_pricing(config):
            if "user_prompt" in payload:
                try:
                    validate_probe_target_syntax(provider)
                except UnsafeUrlError as exc:
                    raise ConfigError(
                        "unsafe_url",
                        f"Probe target rejected: {sanitize_error_message(str(exc), limit=120)}",
                        "providers",
                    ) from exc
                from quickquip.llm.provider import (
                    LLMProviderError,
                    LLMRequest,
                    RetryPolicy,
                    build_provider_client,
                )
                from quickquip.llm.tools import LLMConversationMessage
                client = build_provider_client(
                    replace(
                        provider, fallback_urls=[], stream_enabled=payload.get("stream", False)
                    ),
                    retry_policy=RetryPolicy.disabled(), single_dispatch=True,
                )
                request = LLMRequest(
                    session=session,
                    epoch_id=epoch_id,
                    model=payload["model"], system_prompt=payload.get("system_prompt", ""),
                    messages=[LLMConversationMessage(role="user", content=payload["user_prompt"])],
                    max_output_tokens=payload.get("max_output_tokens", 512),
                    temperature=provider.temperature, tools=[], allow_tool_calls=False,
                )
                from quickquip.llm.provider import collect_trace_calls, trace_store
                from quickquip.llm.provider.trace import get_captured_trace_call, is_trace_enabled
                from quickquip.llm.usage import usage_scope

                started = time.monotonic()
                probe_timeout = max(30.0, min(provider.timeout_seconds, 120.0))
                persist_trace = (not is_draft) and is_trace_enabled()
                in_memory_trace = not persist_trace
                try:
                    with (
                        provider_call_priority(CallPriority.BACKGROUND),
                        usage_scope("diagnostics"),
                        collect_trace_calls(
                            force=True, in_memory=in_memory_trace
                        ) as trace_call_ids,
                    ):
                        response = await asyncio.wait_for(
                            client.complete(request), timeout=probe_timeout
                        )
                        raw_trace_calls = [
                            detail
                            for call_id in trace_call_ids
                            if (
                                detail := (
                                    get_captured_trace_call(call_id)
                                    if in_memory_trace
                                    else trace_store.get_call(call_id)
                                )
                            )
                            is not None
                        ]
                except LLMProviderError as exc:
                    if is_draft:
                        status_label = f"HTTP {exc.status_code}" if exc.status_code else "error"
                        raise ConfigError(
                            "probe_failed",
                            f"Draft probe failed ({status_label})",
                            "providers",
                        ) from exc
                    raise
                duration_ms = round((time.monotonic() - started) * 1000, 1)
                trace_calls = []
                for detail in raw_trace_calls:
                    sanitized = sanitize_trace_call_for_persistence(detail)
                    if is_draft:
                        sanitized.pop("response_raw_text", None)
                        if int(sanitized.get("response_status") or 0) >= 400:
                            sanitized["response_text"] = sanitize_error_message(
                                str(sanitized.get("response_text", "")), limit=200
                            )
                    trace_calls.append(sanitized)
                trace_calls = _cap_trace_calls(trace_calls)
                return {"revision": config.revision, "may_be_billable": True,
                        "automatic_retries": False, "text": response.text,
                        "model": response.model, "input_tokens": response.input_tokens,
                        "output_tokens": response.output_tokens,
                        "finish_reason": response.finish_reason,
                        "thinking_blocks": response.thinking_blocks,
                        "duration_ms": duration_ms,
                        "trace_call_ids": list(trace_call_ids) if persist_trace else [],
                        "trace_calls": trace_calls}
            from quickquip.llm.provider import collect_trace_calls

            with collect_trace_calls(force=False, in_memory=is_draft):
                result = await probe_provider(provider, model=payload["model"])
        return {"probe": asdict(result), "revision": operation["target_revision"],
                "may_be_billable": True, "automatic_retries": False}

    async def _apply(self, operation, config, document):
        await asyncio.to_thread(self._verify, operation)
        if type(self)._validate_local is not ConfigRuntimeWorker._validate_local or (
            "_validate_local" in self.__dict__
        ):
            known_bindings = await asyncio.to_thread(self._validate_local, config, document)
        else:
            captured_bindings = self._known_surface_bindings(config)
            known_bindings = await asyncio.to_thread(
                self._validate_local,
                config,
                document,
                known_bindings=captured_bindings,
            )
        snapshot = self.runtime.prepare_configuration(config)
        old_config = self.runtime.config
        rollback = None
        published = False
        try:
            await asyncio.to_thread(
                self.service.tasks.update_stage,
                operation["id"],
                operation["claim_token"],
                "switching",
            )
            async with self.runtime._configuration_gate:
                current_bindings = self._surface_binding_versions(
                    self._known_surface_bindings(config),
                )
                if current_bindings != known_bindings:
                    raise ConfigError(
                        "surface_changed", "MCP 工具清单在校验期间变化，请重新应用配置",
                        "settings.mcp",
                    )
                # Shared reference lock excludes concurrent group overrides across processes.
                if self.schedules is not None:
                    with self.runtime.configuration_view(snapshot):
                        rollback = self.schedules(old_config, config)

                def _publish_sync() -> None:
                    self.service.publish(
                        operation["id"],
                        operation["claim_token"],
                        before_publish=lambda: self._validate_overrides(document),
                        boot_id=self.boot_id,
                    )
                    # Record commit on the worker thread immediately so cancellation
                    # while awaiting cannot trigger rollback or mark the op failed.
                    operation["_published"] = True

                loop = asyncio.get_running_loop()
                publish_future = loop.run_in_executor(None, _publish_sync)
                try:
                    await asyncio.shield(publish_future)
                except asyncio.CancelledError:
                    await asyncio.gather(publish_future, return_exceptions=True)
                    if operation.get("_published"):
                        published = True
                        self.runtime.activate_configuration(snapshot)
                    raise
                if operation.get("_published"):
                    published = True
                self.runtime.activate_configuration(snapshot)
            with self.runtime.configuration_view(snapshot):
                if snapshot.resources.dirty:
                    self.runtime.start_mcp_background()
            try:
                await asyncio.to_thread(self._verify, operation)
                await self._async_report()
            except ConfigError as exc:
                if exc.code == "runtime_superseded":
                    self.runtime.fence_configuration_runtime()
                logger.warning(
                    "Post-publish verification/report failed for %s: %s",
                    operation["id"], exc.code,
                )
            except Exception as exc:
                logger.warning(
                    "Post-publish verification/report failed for %s: %s",
                    operation["id"], type(exc).__name__,
                )
        except BaseException as exc:
            if isinstance(exc, ConfigError) and exc.code == "runtime_superseded":
                self.runtime.fence_configuration_runtime()
            if operation.get("_published"):
                published = True
            if (
                rollback is not None
                and not published
                and snapshot is not self.runtime._runtime_snapshot
            ):
                rollback()
            if not published and snapshot is not self.runtime._runtime_snapshot:
                if snapshot.resources is not self.runtime._runtime_snapshot.resources:
                    await self.runtime._close_resources(snapshot.resources)
            raise
        try:
            components = await self._async_components()
        except Exception as exc:
            logger.warning(
                "Post-publish component snapshot failed for %s: %s",
                operation["id"], type(exc).__name__,
            )
            components = None
        result = {"loaded_revision": config.revision}
        if components is not None:
            result["components"] = components
        return result

    async def tick(self):
        """Called every five seconds by the bot adapter; Web never executes this."""
        if self._tick_lock.locked():
            return
        async with self._tick_lock:
            self.runtime._runtime_snapshot.apply_provider_limits()
            await self._async_report()
            operation = await asyncio.to_thread(
                self.service.tasks.claim, self.boot_id, boot_id=self.boot_id
            )
            if operation is None:
                return
            heartbeat = asyncio.create_task(self._renew(operation))
            try:
                target = await asyncio.to_thread(
                    self.service.read_execution, operation["target_revision"]
                )
                await asyncio.to_thread(self._verify, operation)
                target_doc = target["document"]
                skills_root = getattr(self.service, "skills_root", None)
                if (
                    operation["kind"] == "probe"
                    and (operation.get("payload") or {}).get("source") != "draft"
                ):
                    target_doc = sanitize_legacy_published_document(
                        target_doc,
                        config_dir=self.service.config_dir,
                        skills_root=skills_root,
                        check_skills_filesystem=True,
                    )
                config = self._compile(target_doc, revision=target["revision"])
                execution = asyncio.create_task(
                    self._apply(operation, config, target["document"])
                    if operation["kind"] == "apply"
                    else self._probe(operation, config)
                )
                done, _ = await asyncio.wait(
                    {execution, heartbeat}, return_when=asyncio.FIRST_COMPLETED
                )
                if heartbeat in done:
                    execution.cancel()
                    await asyncio.gather(execution, return_exceptions=True)
                    heartbeat.result()
                result = await execution
                await asyncio.to_thread(self._verify, operation)
                await asyncio.to_thread(
                    self.service.tasks.finish,
                    operation["id"],
                    operation["claim_token"],
                    result=result,
                )
            except asyncio.CancelledError:
                # Leave the fenced lease for restart recovery; probes are never replayed.
                if "execution" in locals():
                    execution.cancel()
                    await asyncio.gather(execution, return_exceptions=True)
                raise
            except Exception as exc:
                if isinstance(exc, ConfigError) and exc.code == "runtime_superseded":
                    self.runtime.fence_configuration_runtime()
                    return
                if operation.get("_published"):
                    logger.warning(
                        "Post-publish finish/verify failed for %s; not marking failed: %s",
                        operation["id"],
                        type(exc).__name__,
                    )
                    return
                error = exc.as_dict() if isinstance(exc, ConfigError) else {
                    "code": "configuration_failed", "message": "Configuration operation failed",
                    "field_path": "", "details": {"exception_type": type(exc).__name__},
                }
                try:
                    await asyncio.to_thread(
                        self.service.tasks.finish,
                        operation["id"],
                        operation["claim_token"],
                        status="failed",
                        error=error,
                    )
                except ConfigError:
                    logger.warning("Configuration operation ownership expired")
            finally:
                heartbeat.cancel()
                await asyncio.gather(heartbeat, return_exceptions=True)
