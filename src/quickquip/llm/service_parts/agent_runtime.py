"""Agent Loop 运行时记录与交付（§5.3/§6）：service 接入层。

一次外部触发 = 一个 Loop。每个完整模型响应形成一个 Turn：清理正文 →
原子提交（Turn + 工具声明 + 交付计划）→ 按序发送文字 Chunk → 依模型
原顺序执行工具 batch → 关闭。D3：首个 failed/unknown 交付即终止后续
发送、工具启动与生成。

上线开关（§6.3，两域独立）：中间轮开关关闭时非最终正文标记
``suppressed_by_policy``；最终轮开关关闭时最终正文由适配层按现有单次
交付方式发送。任一域开启即激活 sink 逐 Turn 交付。
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

import json

from quickquip.llm.agent_records import (
    AGENT_RECORD_VERSION,
    DeliveryKind,
    DeliveryPlanItem,
    DeliveryReceipt,
    DeliveryStatus,
    DeliverySummary,
    MAX_NATIVE_STATE_BYTES,
    NativeOmissionReason,
    LoopStatus,
    TextPolicy,
    ToolDeclarationRecord,
    ToolExecutionStatus,
    ToolResultRecord,
    ToolSkipReason,
    TurnOutputStatus,
    TurnResponseRecord,
    new_agent_id,
)
from quickquip.llm.delivery import SplitLimitError, SplitParams, plan_text_chunks
from quickquip.llm.provider import LLMResponse
from quickquip.llm.reply_presentation import PreparedReply, prepare_reply
from quickquip.llm.search_summary import build_search_summary
from quickquip.common.sensitive_filter import ScanResult
from quickquip.llm.store_parts.agent_records import (
    LoopHandle,
    LoopNotWritable,
    LoopRecordBudgetExceeded,
    ScopeGenerationMismatch,
    TurnRecord,
)
from quickquip.llm.tools import LLMToolResult

if TYPE_CHECKING:
    from quickquip.llm.store import LLMStore

logger = logging.getLogger(__name__)


class DeliverySink(Protocol):
    """交付出口（§5.1）：接收稳定 delivery ID 与冻结 payload，返回回执。"""

    async def __call__(self, delivery_id: str, payload: dict[str, Any]) -> DeliveryReceipt: ...


def _dumps_compact(payload) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


class DeliveryAborted(RuntimeError):
    """D3 终止信号：后续生成、工具启动与交付全部停止。"""


@dataclass(slots=True)
class RecorderConfig:
    # 与配置键/设置解析/Web 字段同词根，跨层比对与全局搜索同一命名。
    agent_delivery_intermediate_enabled: bool = False
    agent_delivery_final_enabled: bool = False
    reply_split_threshold_chars: int = 800
    reply_chunk_max_chars: int = 1200
    reply_max_chunks_per_loop: int = 64

    def split_params(self) -> SplitParams:
        params = SplitParams(
            threshold=self.reply_split_threshold_chars,
            chunk_max=self.reply_chunk_max_chars,
        )
        params.validate()
        return params


class TurnRecorder:
    """单 Loop 的记录器：由 service 持有，tool_loop 通过钩子驱动。

    每个记录器独立维护该 Loop 的提交与交付状态，写入时复核会话代次。
    """

    def __init__(
        self,
        *,
        store: "LLMStore",
        handle: LoopHandle,
        config: RecorderConfig,
        sink: DeliverySink | None,
        sensitive_scan: Callable[[str], ScanResult] | None = None,
        check_current: Callable[[], None] | None = None,
    ):
        self._store = store
        self._handle = handle
        self._config = config
        self._sink = (
            sink
            if (
                config.agent_delivery_intermediate_enabled
                or config.agent_delivery_final_enabled
            )
            else None
        )
        self._sensitive_scan = sensitive_scan
        self._check_current = check_current
        self._delivery_count = 0
        self._delivery_stats = {"sent": 0, "failed": 0, "unknown": 0, "skipped": 0, "suppressed": 0}
        self._final_turn_record: TurnRecord | None = None
        self._final_preparation: tuple[LLMResponse, PreparedReply] | None = None
        self._terminal_reason: str | None = None
        # 待发状态显式声明：on_turn 写入、deliver_turn 消费后清空。
        self._pending_record: TurnRecord | None = None
        self._pending_text: str = ""
        self._pending_plan: dict[str, DeliveryPlanItem] = {}
        self._pending_suppressed_ids: set[str] = set()
        self.last_execution_ids: tuple[str, ...] = ()

    @property
    def handle(self) -> LoopHandle:
        return self._handle

    @property
    def final_turn_record(self) -> TurnRecord | None:
        return self._final_turn_record

    @property
    def terminal_reason(self) -> str | None:
        return self._terminal_reason

    def mark_interrupted(self, reason: str) -> None:
        """记录未完成 Loop 的领域终止原因，由 service 在收尾时关闭。"""
        self._terminal_reason = reason

    def prepared_for(self, response: LLMResponse) -> PreparedReply | None:
        if self._final_preparation is not None and self._final_preparation[0] is response:
            return self._final_preparation[1]
        return None

    def _scrubbed_reply(self, response: LLMResponse) -> PreparedReply:
        return prepare_reply(
            response, sensitive_scan=self._sensitive_scan, scope_key=self._handle.scope_key,
        )

    def _safe_search_summary(
        self,
        prepared: PreparedReply,
        *,
        native_state_omission: NativeOmissionReason | None,
    ) -> dict[str, Any] | None:
        if prepared.search_query_blocked or native_state_omission is not None:
            return None
        summary = build_search_summary(prepared.web_search)
        if summary is None:
            return None
        if self._sensitive_scan is not None:
            for query in summary["queries"]:
                if self._sensitive_scan(query).blocked:
                    return None
        return summary

    def _plan_deliveries(
        self, turn_id: str, prepared: PreparedReply, *, is_final: bool
    ) -> tuple[list[DeliveryPlanItem], set[str]]:
        """规划交付项并单独返回抑制项 ID——抑制判定的唯一归属者。"""
        policy = self._config
        text = prepared.text
        projection = prepared.display
        items: list[DeliveryPlanItem] = []
        if not text:
            return items, set()
        if is_final:
            if not policy.agent_delivery_final_enabled:
                # 最终轮关闭：最终正文沿现有单次交付，交付记录由 receipt
                # 回填阶段写入。
                return items, set()
        elif not policy.agent_delivery_intermediate_enabled:
            # 中间轮关闭：非最终正文只记 suppressed（§6.3）。
            item = DeliveryPlanItem(
                delivery_id=new_agent_id("dlv"), kind=DeliveryKind.TEXT_CHUNK,
                turn_id=turn_id, chunk_index=0, source_start=0, source_end=len(text),
            )
            items.append(item)
            self._delivery_stats["suppressed"] += 1
            return items, {item.delivery_id}
        if self._sink is None:
            raise RuntimeError("交付开关开启但缺少 DeliverySink（编程错误）")
        if not projection.text:
            item = DeliveryPlanItem(
                delivery_id=new_agent_id("dlv"), kind=DeliveryKind.TEXT_CHUNK,
                turn_id=turn_id, chunk_index=0, source_start=0, source_end=len(text),
                display_text="",
            )
            self._delivery_stats["suppressed"] += 1
            return [item], {item.delivery_id}
        try:
            chunks, limit_reason = plan_text_chunks(
                projection.text,
                policy.split_params(),
                reserved_delivery_slots=self._delivery_count,
                max_chunks=policy.reply_max_chunks_per_loop,
            )
        except SplitLimitError:
            # §6.1.5：单个 grapheme 超限——拒绝该交付计划并明确终止，
            # 不让内部 ValueError 以「LLM 调用异常」面世。
            self._terminal_reason = "split_limit"
            raise DeliveryAborted("split_limit") from None
        if limit_reason == "delivery_limit":
            self._terminal_reason = "delivery_limit"
            return [], set()
        for chunk in chunks:
            items.append(
                DeliveryPlanItem(
                    delivery_id=new_agent_id("dlv"),
                    kind=DeliveryKind.TEXT_CHUNK,
                    turn_id=turn_id,
                    chunk_index=chunk.chunk_index,
                    source_start=projection.boundary(chunk.start),
                    source_end=projection.boundary(chunk.end),
                    display_text=projection.text[chunk.start:chunk.end],
                )
            )
        return items, set()

    def on_turn(
        self,
        response: LLMResponse,
        *,
        declared_calls: list,
        executable_calls: list,
        has_more_rounds: bool,
        native_state_omission: NativeOmissionReason | None = None,
    ) -> dict[str, str]:
        """完整响应到达后的原子提交（§5.3.4-5）。

        ``declared_calls`` = 响应声明的全部调用（含超出执行预算的），
        ``executable_calls`` = 本轮实际执行子集；差集由 ``on_tool_skipped``
        记 not_executed。预算/字节触顶抛 ``DeliveryAborted``；文字交付由
        ``deliver_turn`` 在工具执行前单独驱动（§5.3.6）。

        ``native_state_omission`` 由调用方强制省略原生副本（ephemeral
        工具触达后的 Loop：原生块可能携带临时载荷，§8.2）。
        """
        self.last_execution_ids = ()
        prepared = self._scrubbed_reply(response)
        text = prepared.text
        is_final = not executable_calls or not has_more_rounds
        turn_id = new_agent_id("turn")
        output_status = (
            TurnOutputStatus.VISIBLE if text else
            (TurnOutputStatus.NO_VISIBLE_OUTPUT if is_final else TurnOutputStatus.EMPTY)
        )
        declarations = [
            ToolDeclarationRecord(
                execution_id=new_agent_id("exec"),
                call_index=index,
                provider_call_id=call.id,
                tool_name=call.name,
                arguments_json=call.arguments_json,
                arguments_omission_reason=None,
            )
            for index, call in enumerate(declared_calls)
        ]
        execution_ids = {d.provider_call_id: d.execution_id for d in declarations}
        parts: list[dict[str, Any]] = []
        if text:
            parts.append({"type": "text_ref", "start": 0, "end": len(text), "origin": "model"})
        for declaration in declarations:
            parts.append({"type": "tool_ref", "execution_id": declaration.execution_id})
        native_state = None
        native_omission = None
        if native_state_omission is not None:
            # 强制省略（ephemeral 触达后的 Loop）：优先于尺寸判定，
            # 原生副本整体不入业务持久层。
            native_omission = native_state_omission
        elif response.native_blocks and (
            prepared.search_filtered or prepared.text_policy == TextPolicy.REPLACED_BY_FILTER
        ):
            native_omission = NativeOmissionReason.SENSITIVE_BLOCK
        elif response.native_blocks:
            candidate = {
                "version": AGENT_RECORD_VERSION,
                "owner": _owner_payload(response.owner),
                "blocks": response.native_blocks,
            }
            encoded = _dumps_compact(candidate)
            if len(encoded.encode("utf-8")) > MAX_NATIVE_STATE_BYTES:
                # 存储契约预检（§2 MAX_NATIVE_STATE_BYTES）：超限省略原生
                # 副本、保留通用事实，而不是让提交抛错炸掉整条回复。
                native_omission = NativeOmissionReason.SIZE_LIMIT
                logger.warning(
                    "native state exceeds %d bytes; omitting blocks for turn %s",
                    MAX_NATIVE_STATE_BYTES, turn_id,
                )
            else:
                native_state = candidate
        search_summary = self._safe_search_summary(
            prepared,
            native_state_omission=native_state_omission,
        )
        plan, suppressed_ids = self._plan_deliveries(turn_id, prepared, is_final=is_final)
        record = self._store.commit_turn(
            self._handle,
            TurnResponseRecord(
                text=text,
                text_policy=prepared.text_policy,
                output_status=output_status,
                finish_reason=response.finish_reason,
                parts=tuple(parts),
                native_state=native_state,
                native_omission_reason=native_omission,
                owner=_owner_payload(response.owner),
                presentation=(prepared.presentation if native_state_omission is None else None),
                search_summary=search_summary,
            ),
            declarations,
            plan,
            turn_id=turn_id,
        )
        if is_final or not has_more_rounds:
            self._final_turn_record = record
            self._final_preparation = (response, prepared)
        # 抑制项落 planned 即收敛为 suppressed；抑制清单由 _plan_deliveries
        # 单一产出，deliver_turn 不得经 sink 发出抑制正文。
        for delivery_id in suppressed_ids:
            self._store.suppress_delivery(self._handle, delivery_id)
        if self._terminal_reason == "delivery_limit":
            raise DeliveryAborted("delivery_limit")
        self._pending_record = record
        self._pending_text = text
        self._pending_plan = {item.delivery_id: item for item in plan}
        self._pending_suppressed_ids = set(suppressed_ids)
        self.last_execution_ids = tuple(d.execution_id for d in declarations)
        return execution_ids

    async def deliver_turn(self) -> None:
        """提交后的文字 Chunk 交付（§5.3.6）：先于所属工具执行。"""
        record = self._pending_record
        text = self._pending_text
        plan = self._pending_plan
        suppressed_ids = self._pending_suppressed_ids
        self._pending_record = None
        self._pending_text = ""
        self._pending_plan = {}
        self._pending_suppressed_ids = set()
        # sink 为 None 即两域全关（构造时判定）；最终轮关闭的 Turn 计划为空，
        # 循环体自然跳过。
        if record is None or self._sink is None:
            return
        if not plan or len(suppressed_ids) == len(plan):
            return
        batch = getattr(type(self._sink), "turn_batch", None)
        delivery = batch(self._sink, self._check_current) if batch else nullcontext(self._sink)
        async with delivery as send:
            for delivery_id in record.delivery_ids:
                if self._terminal_reason is not None:
                    break
                if delivery_id in suppressed_ids:
                    # 中间轮关闭的 suppressed 项不进入 sink：防止把抑制正文发出。
                    continue
                item = plan.get(delivery_id)
                chunk_text = (
                    item.display_text if item is not None and item.display_text is not None
                    else text[item.source_start:item.source_end] if item is not None else text
                )
                # 范围恒等要求段落分隔换行归前段（§6.1），段尾空白只属于显示层：
                # 发送前 rstrip；剥离后为空的纯空白段按策略抑制，不发送空消息。
                chunk_text = chunk_text.rstrip()
                if not chunk_text:
                    self._store.suppress_delivery(self._handle, delivery_id)
                    self._delivery_stats["suppressed"] += 1
                    continue
                if self._check_current is not None:
                    self._check_current()
                attempt = self._store.start_delivery(self._handle, delivery_id)
                receipt = await send(delivery_id, {"text": chunk_text})
                if receipt.status == DeliveryStatus.SENT and receipt.message_id:
                    self._store.set_first_chunk_message_id(
                        record.message_row_id, receipt.message_id,
                    )
                self._store.finish_delivery(attempt, receipt)
                self._delivery_stats[str(receipt.status)] = (
                    self._delivery_stats.get(str(receipt.status), 0) + 1
                )
                self._delivery_count += 1
                if receipt.status in (DeliveryStatus.FAILED, DeliveryStatus.UNKNOWN):
                    # D3：终止当前 Loop 后续生成、工具启动和交付。
                    self._terminal_reason = f"delivery_{receipt.status}"
                    raise DeliveryAborted(self._terminal_reason)

    def on_tool_started(self, execution_id: str) -> None:
        try:
            self._store.mark_tool_started(self._handle, execution_id)
        except LoopRecordBudgetExceeded as exc:
            raise DeliveryAborted(str(exc)) from exc

    def on_tool_finished(
        self,
        execution_id: str,
        result: LLMToolResult | None,
        *,
        is_error: bool = False,
        retention: str = "bounded",
        media: tuple[dict[str, Any], ...] = (),
    ) -> None:
        if result is not None:
            content_bytes = len(result.content.encode("utf-8"))
            failed = is_error or result.is_error
            self._store.finish_tool(
                self._handle,
                execution_id,
                ToolResultRecord(
                    content=result.content,
                    search_metadata=result.search_metadata,
                    is_error=failed,
                    original_bytes=content_bytes,
                    # 重放按 status 区分 error 语义（§7.2 冻结表达）：
                    # is_error 只进 result_json 会让 functionResponse 丢失
                    # 原链路的 is_error 标记。
                    status=ToolExecutionStatus.FAILED if failed else ToolExecutionStatus.SUCCEEDED,
                ),
                result_retention=retention,
                outbound_media=media,
            )
        # not_executed 终态由 on_tool_skipped 显式写入。

    def on_tool_skipped(self, execution_id: str, reason: ToolSkipReason) -> None:
        self._store.finish_tool(
            self._handle, execution_id, None,
            status=ToolExecutionStatus.NOT_EXECUTED, skip_reason=reason,
        )

    def close(
        self,
        status: LoopStatus,
        reason: str | None,
        *,
        final_compat_text: str | None = None,
    ) -> None:
        try:
            final_turn_id = (
                self._final_turn_record.turn_id
                if (final_compat_text and self._final_turn_record is not None)
                else None
            )
            if final_turn_id and final_compat_text:
                self._store.close_loop(
                    self._handle,
                    status,
                    reason or self._terminal_reason,
                    final_turn_id=final_turn_id,
                    final_compat_text=final_compat_text,
                )
            else:
                self._store.close_loop(
                    self._handle, status, reason or self._terminal_reason
                )
        except (LoopNotWritable, ScopeGenerationMismatch):
            logger.info(
                "close_loop skipped for deleted or superseded loop=%s",
                self._handle.loop_id,
            )
        except Exception:
            logger.exception("close_loop 失败 loop=%s", self._handle.loop_id)

    def summary(self) -> DeliverySummary:
        return DeliverySummary(
            total=self._delivery_count + self._delivery_stats["suppressed"],
            **{k: v for k, v in self._delivery_stats.items()},
        )


def _owner_payload(owner) -> dict[str, Any] | None:
    if owner is None:
        return None
    payload = {
        "provider_id": owner.provider_id,
        "protocol": owner.protocol,
        "wire_model": owner.wire_model,
        "display_model": owner.display_model,
        "endpoint_fingerprint": owner.endpoint_fingerprint,
        "profile_fingerprint": owner.profile_fingerprint,
    }
    # 密文来源档（生成时的 wire 思考档位）：非身份字段，仅随记录落库供
    # 回放投影的 per-effort 计量；owner_matches 不感知。
    extra = getattr(owner, "extra", None)
    if isinstance(extra, dict):
        effort = extra.get("effort")
        if isinstance(effort, str) and effort:
            payload["effort"] = effort
    return payload
