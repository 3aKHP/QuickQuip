<!-- Generated from docs/dev/adr/0004-agent-execution-replay-delivery.md; do not edit -->

---
status: Accepted
superseded_by: []
---

# ADR-0004：分离执行记录、历史投影与消息交付

- 记录日期：2026-10-23
- 原始决策日期：2026-09-05

## 背景

一次工具调用交互会产生多个模型响应，每个响应可以包含正文和工具声明。正文又可能拆成多条 QQ 消息，发送过程还可能出现部分成功、失败或回执未知。仅保存最终回复，或按成功发送片段恢复模型历史，都会丢失生成过程及其边界。

## 决定

执行记录保存已提交的模型响应、工具调用与执行状态；历史投影按目标协议与预算生成请求表达；交付记录保存计划发送的内容、实际尝试和回执。三者通过稳定 ID 关联。

一次外部触发建立 Agent Loop，每个完整模型响应形成 Turn，同一 Turn 的正文可以划分为多个 Chunk。交付还可包含工具媒体和主机通知。持久化先提交 Turn、工具声明和交付计划，再启动相应外部操作。

## 方案与理由

沿用仅保存末轮正文的历史入口，无法覆盖工具过程中的普通正文。把已发送片段直接作为模型历史，又会让平台拆分参数改变模型轮次和重放内容。因此，已确认方案分别保留生成事实、投影表达和交付结果。

发送回执未知（如网络超时但消息可能已投递）的片段记录为独立的不确定状态，并立即中止当前 Loop 的后续轮次，防止在送达情况不明时重复调用工具或重发消息；后续异常恢复按已落库的执行事实收尾，工具执行与消息外发各自维护独立的幂等依据。

## 影响

模型正文能够追溯到 Turn 和交付记录；修改拆分参数时，模型轮次与工具配对保持自己的语义。引用、撤回、取消与历史回放可以沿关联 ID 处理。

实现需要维护跨表事务、`generation` 写入校验、交付状态流转与异常收尾，使模型生成完成、工具执行结束与平台确认送达各阶段的状态都能准确落库并支持排障。

## 后续演进

2026-12-11 合并的 [PR #402](https://github.com/3aKHP/QuickQuip/pull/402) 允许同群多个 Agent Loop 并发打开：SQLite 移除单作用域唯一未关闭 Loop 约束，并在 Loop 首次关闭的事务中分配全局递增的 `commit_seq`，使跨轮历史回放与保留期回收按完整关闭单元的提交序推进，同时保护在途未关闭行。消息外发层按作用域以单个 Turn 批次为粒度串行发送，回执按精确的助手行 ID 回填，并在发送前复核模型与人格绑定是否有效。

## 依据与相关契约

- [PR #213：Agent Loop 记录、重放与交付](https://github.com/3aKHP/QuickQuip/pull/213)、[PR #402：群级并发与提交序回放](https://github.com/3aKHP/QuickQuip/pull/402)
- [执行记录类型与状态](../../../src/quickquip/llm/agent_records.py)
- [存储与事务](../../../src/quickquip/llm/store_parts/agent_records.py)、[发布序列](../../../src/quickquip/llm/store_parts/publication.py)、[运行时交付](../../../src/quickquip/llm/service_parts/agent_runtime.py)
- [当前取消与执行边界](../llm-module.md#11-执行记录的请求边界)
- [原生回放资格与降级](0013-native-replay-compatibility.md)
- [执行与交付术语](../../glossary.md#agent-loop)
