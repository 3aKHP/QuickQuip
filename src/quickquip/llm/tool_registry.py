from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from quickquip.llm.loop_budget import LoopBudgetExceeded
from quickquip.llm.session import ParentCancelled, SessionInvalidated
from quickquip.llm.tools import (
    LLMToolCall,
    LLMToolOutput,
    LLMToolResult,
    LLMToolSpec,
    ToolExecutionContext,
)
from quickquip.llm.token_estimate import estimate_tokens


def estimate_spec_tokens(spec: LLMToolSpec) -> int:
    """单个工具声明的体量估算：协议中立序列化（name+description+
    input_schema 紧凑 JSON）经同一字符级估算函数 ``estimate_tokens``
    核算。载荷形态与离线工具面盘点口径一致；与
    ``request_budget`` 的逐字段 repr 口径存在 ~10-20% 数值差，
    两处口径各自独立、不互换。"""
    payload = json.dumps(
        {
            "name": spec.name,
            "description": spec.description,
            "input_schema": spec.input_schema,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return estimate_tokens(payload)


class ToolValidationError(ValueError):
    pass


ToolHandlerOutput = str | LLMToolOutput
ToolHandler = Callable[
    [dict[str, Any], ToolExecutionContext],
    Awaitable[ToolHandlerOutput] | ToolHandlerOutput,
]


@dataclass(slots=True)
class RegisteredTool:
    spec: LLMToolSpec
    handler: ToolHandler
    source: str = "builtin"
    category: str = ""
    keywords: list[str] | None = None
    # 结果保留政策（ADR-0005）："bounded"（默认）或 "ephemeral"（正文不
    # 入业务持久层，tool_loop 据此把 retention 传给记录器）。
    result_retention: str = "bounded"
    # 持久化声明参数的脱敏器（ephemeral 工具必配）：入参为原始
    # arguments_json，返回可落库的白名单 JSON；None = 原样保留。
    redact_arguments: Callable[[str], str] | None = None
    invalid_arguments_content: str = ""


def _is_type_match(expected_type: str, value: Any) -> bool:
    if expected_type == "string":
        return isinstance(value, str)
    if expected_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected_type == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected_type == "boolean":
        return isinstance(value, bool)
    if expected_type == "array":
        return isinstance(value, list)
    if expected_type == "object":
        return isinstance(value, dict)
    return True


def validate_tool_arguments(schema: dict[str, Any], payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ToolValidationError("工具参数必须是对象")

    if schema.get("type") not in {None, "object"}:
        raise ToolValidationError("当前只支持 object 类型工具参数 schema")

    properties = schema.get("properties", {})
    required = schema.get("required", [])
    if not isinstance(properties, dict):
        properties = {}
    if not isinstance(required, list):
        required = []

    for key in required:
        if key not in payload:
            raise ToolValidationError(f"缺少必填字段：{key}")

    validated: dict[str, Any] = {}
    for key, value in payload.items():
        property_schema = properties.get(key, {})
        if not isinstance(property_schema, dict):
            property_schema = {}

        expected_type = property_schema.get("type")
        if isinstance(expected_type, str) and not _is_type_match(expected_type, value):
            raise ToolValidationError(f"字段 {key} 类型不匹配，应为 {expected_type}")

        enum_values = property_schema.get("enum")
        if isinstance(enum_values, list) and enum_values and value not in enum_values:
            raise ToolValidationError(f"字段 {key} 不在允许范围内：{enum_values}")

        validated[key] = value

    return validated


class ToolRegistry:
    def fork(self) -> ToolRegistry:
        """Freeze registered bindings for one task; later registrations stay local."""
        registry = ToolRegistry()
        registry._tools = dict(self._tools)
        return registry

    def __init__(self) -> None:
        self._tools: dict[str, RegisteredTool] = {}

    def register(
        self,
        spec: LLMToolSpec,
        handler: ToolHandler,
        *,
        source: str = "builtin",
        category: str = "",
        keywords: list[str] | None = None,
        result_retention: str = "bounded",
        redact_arguments: Callable[[str], str] | None = None,
        invalid_arguments_content: str = "",
    ) -> None:
        self._tools[spec.name] = RegisteredTool(
            spec=spec,
            handler=handler,
            source=source,
            category=category,
            keywords=list(keywords or []),
            result_retention=result_retention,
            redact_arguments=redact_arguments,
            invalid_arguments_content=invalid_arguments_content,
        )

    def retention_of(self, name: str) -> str:
        registered = self._tools.get(name)
        return registered.result_retention if registered else "bounded"

    def redacted_declaration(self, call: LLMToolCall) -> LLMToolCall:
        """返回用于持久化声明的调用副本：ephemeral 工具的参数换白名单
        JSON（当前请求内的协议配对仍用原参数，不受影响）。"""
        registered = self._tools.get(call.name)
        if registered is None or registered.redact_arguments is None:
            return call
        return LLMToolCall(
            id=call.id,
            name=call.name,
            arguments_json=registered.redact_arguments(call.arguments_json or "{}"),
        )

    def unregister(self, name: str) -> None:
        self._tools.pop(name, None)

    def unregister_by_source(self, prefix: str) -> None:
        for name in [name for name, tool in self._tools.items() if tool.source.startswith(prefix)]:
            self.unregister(name)

    def has_tool(self, name: str) -> bool:
        return name in self._tools

    def iter_registered(self) -> tuple[RegisteredTool, ...]:
        return tuple(self._tools.values())

    def list_specs(self, enabled_names: list[str] | None = None) -> list[LLMToolSpec]:
        if enabled_names is None:
            return [item.spec for item in self._tools.values()]
        enabled_set = {name.strip() for name in enabled_names if name.strip()}
        return [item.spec for item in self._tools.values() if item.spec.name in enabled_set]

    def get_specs(self, names: list[str]) -> list[LLMToolSpec]:
        specs: list[LLMToolSpec] = []
        seen: set[str] = set()
        for name in names:
            normalized = name.strip()
            if not normalized or normalized in seen:
                continue
            registered = self._tools.get(normalized)
            if registered is None:
                continue
            specs.append(registered.spec)
            seen.add(normalized)
        return specs

    async def execute(self, call: LLMToolCall, context: ToolExecutionContext) -> LLMToolResult:
        registered = self._tools.get(call.name)
        if registered is None:
            return LLMToolResult(
                call_id=call.id,
                name=call.name,
                content=f"未知工具：{call.name}",
                is_error=True,
            )

        try:
            raw_args = json.loads(call.arguments_json or "{}")
        except json.JSONDecodeError as exc:
            return LLMToolResult(
                call_id=call.id,
                name=call.name,
                content=registered.invalid_arguments_content or f"工具参数 JSON 解析失败：{exc}",
                is_error=True,
            )

        try:
            arguments = validate_tool_arguments(registered.spec.input_schema, raw_args)
        except ToolValidationError as exc:
            return LLMToolResult(
                call_id=call.id,
                name=call.name,
                content=registered.invalid_arguments_content or f"工具参数校验失败：{exc}",
                is_error=True,
            )

        try:
            result = registered.handler(arguments, context)
            if asyncio.iscoroutine(result):
                result = await result
        except (LoopBudgetExceeded, SessionInvalidated, ParentCancelled):
            raise
        except Exception as exc:
            return LLMToolResult(
                call_id=call.id,
                name=call.name,
                content=f"工具执行失败：{exc}",
                is_error=True,
            )

        if isinstance(result, LLMToolOutput):
            return LLMToolResult(
                call_id=call.id,
                name=call.name,
                content=result.content.strip(),
                images=list(result.images),
                is_error=result.is_error,
                search_metadata=result.search_metadata,
            )

        return LLMToolResult(
            call_id=call.id,
            name=call.name,
            content=str(result).strip(),
            is_error=False,
        )
