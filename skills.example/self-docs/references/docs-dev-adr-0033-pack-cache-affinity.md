<!-- Generated from docs/dev/adr/0033-pack-cache-affinity.md; do not edit -->

---
status: Accepted
superseded_by: []
---

# ADR-0033：Responses 能力包独立投影缓存标识

- 记录日期：2026-12-17
- 原始决策日期：2026-12-17

## 背景

同一能力包反复查询不同资料时，工具声明和系统提示常常保持稳定。每次查询都要独立管理消息、工具授权、证据、预算和取消状态。

## 决定

渠道显式开启能力包缓存复用时，内置 Codex 指纹及引用它的内置协议默认指纹在发送前为 `session-id` 和 `prompt_cache_key` 投影同一个缓存 UUID。业务 Session、Epoch、`thread-id` 和 `x-client-request-id` 继续按任务创建。

## 方案与理由

[#415 的合成实验](https://github.com/3aKHP/QuickQuip/issues/415)中，仅固定请求体键未能稳定复用前缀。固定会话头和请求体键后，保留独立线程标识的方案与同时固定线程标识的方案命中率接近。上游实现各异，因此由管理员按渠道启用。

## 影响

能力包入口把会话类型与范围、包 ID、有效 MCP 绑定身份及代次摘要随请求传递。物理请求装配时再纳入渠道、端点指纹、实际模型、提示位置、最终系统提示和有序工具声明，用带版本域的 SHA-256 摘要生成 UUIDv8。系统提示包含预算内实际注入的说明和 Skill。查询和工具结果不直接参与摘要，查询占用预算导致提示裁剪变化时会换键。

重试到同一端点且静态内容相同时沿用原键。授权检查仍在每次工具执行前进行。自定义指纹及覆盖内置文件的引用链保留各自的投影规则。

## 依据与相关契约

- [PR #418：能力包跨任务前缀缓存复用](https://github.com/3aKHP/QuickQuip/pull/418)
- [客户端指纹 Profile](0014-client-fingerprint-profiles.md)、[业务 Session 身份](0002-business-session-identity.md)
- [请求指纹开发契约](../client-fingerprints.md)、[主面冻结与派发契约](../tool-discovery.md)、[渠道指纹管理](../../admin/client-fingerprints.md)
- [缓存键派生实现](../../../src/quickquip/llm/client_fingerprints/pack_cache.py)、[请求投影组装](../../../src/quickquip/llm/client_fingerprints/assembly.py)、[能力包执行器](../../../src/quickquip/llm/capability_pack.py)
