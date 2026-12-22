<!-- Generated from docs/dev/tool-discovery.md; do not edit -->

# LLM 主面冻结与派发契约

主面编译将本轮可用的工具声明、只读能力包目录（`<capability_catalog>`）、Skill 目录及版本、联网搜索模式与 MCP 执行绑定固定为不可变的 `SurfacePlan`。同一轮请求的工具循环、预算降级重装与上游审核剥离重试均复用该计划，不再在循环中途动态增删工具。管理员操作入口见[主面工具与能力包配置](../admin/tool-discovery.md)。

## 编译与准入预算

`src/quickquip/llm/surface_plan.py` 按以下顺序组装主面并执行协议侧预算检查：

1. **候选过滤与严格空名单**：先从完整 `ToolRegistry` 解析本轮候选工具，结合 `settings.tools.enabled` 与 `enabled_mode` 筛选。`enabled_mode = "replace"` 且 `enabled = []` 构成严格空名单，关闭主面全部工具声明（包含 `use_capability` 与 `web_run`），不会回退到默认集合；在 `replace` 模式下需使用能力包委派时须显式列入 `use_capability`。
2. **分组与实测计量**：候选拆分为内置工具、固定到主面的能力包（`pinned_packs`）与直挂 MCP 服务三类。在线请求与离线配置预检共用同一套 `measure_protocol_tools()` 计量路径，按实际生效的渠道协议、模型与客户端指纹投影调用协议序列化器，统计实际下发的函数声明数、托管工具数（如原生搜索与托管生图）与 Schema 估算 token 数。
3. **协议硬顶与逐组准入**：所有协议共享单请求 128 枚工具硬顶（`_PROTOCOL_TOOL_LIMIT = 128`，含函数与托管工具），并叠加 `settings.tools.max_main_tools` 与 `settings.tools.max_main_schema_tokens` 预算。运行时优先保留内置工具，再按顺序逐组准入固定能力包与直挂 MCP 服务；固定能力包因预算不足被跳过时，其成员工具继续留在对应能力包的委派面，不丢失调用入口。

## 冻结与实时授权

进入会话时先捕获当前历史发布水位；异步预处理（识图、语录／记忆准备等）结束后，`EpochManager.bind_surface()` 在同步代码段中将编译完成的 `SurfacePlan` 绑定到当前纪元。只要 `SurfacePlan.fingerprint` 发生变化，纪元即保留既有历史锚点、轮换纪元 UUID 并记录 `surface` 事件。失去共享历史所有权的请求改用独立只读视图，不改写共享纪元状态；诊断告警（`warnings`）与被跳过的分组（`skipped_groups`）不参与指纹哈希计算。

每个准入的 MCP 工具在计划内以不可变的 `MCPBindingFingerprint` 记录五元组指纹：`alias`、`server_id`、`tool_name`、`schema_sha256`（规范化 JSON Schema 的 16 位十六进制摘要）与 `generation`（服务列举代际）。无论是主模型的直接 MCP 工具调用，还是能力包私有子循环中的工具调用，在真正派发给 `MCPClientManager.execute()` 前都会核对冻结指纹与当前实时授权是否一致：

- 当远端服务推送 `notifications/tools/list_changed` 通知、发生连接失效或配置热应用替换了对应绑定时，旧列举代际立即失效；在途调用在派发前被原子拦截并返回 `{"error":"binding_revoked"}`（能力包子任务同步以 `binding_revoked` 终止）。
- 服务完成重新列举并建立新绑定后，新进入的请求编译新主面即可恢复调用。配置热应用与重连后的实时授权判定独立于在途请求持有的旧资源租约，确保已被撤权的工具无法借旧租约继续执行。

持久化历史保留当时的工具名与调用结果配对；回放已关闭的旧 Loop 时，历史调用仅作为对话消息序列化，当前工具循环始终只执行本轮 `SurfacePlan` 声明且通过授权检查的工具。

## 能力包执行契约

`src/quickquip/llm/capability_pack.py` 提供 `use_capability(pack, task, context?)` 工具，将已审核的只读 MCP 工具组下沉至专用模型执行，把繁杂的工具探索留在私有子循环中，只向主对话返回有界报告与证据：

- **工具隔离**：子循环仅注册目标能力包在 `allowed_tools`（受 `settings.tools` 的 `replace` 模式约束且不超过 `pack.max_tools`）中匹配到的同服务 MCP 工具，强制关闭托管工具（`allow_hosted_tools = False`），并禁止嵌套注册 `use_capability`、`investigate_group_history`、Skill 工具、写／删记忆、定时消息与 `draw_svg`。
- **提示与 Skill 下沉**：能力包在编译主面时冻结经过敏感词检查的 `instructions` 与绑定 Skill 的 `<skill_sop>` 正文快照（`soft` 命中就地脱敏，`block` 命中跳过该条目并记录告警）；执行前再按子模型输入预算裁剪，避免单包指令挤占调用上下文。
- **预算与父会话联动**：每次委派受 `max_tool_calls`、`max_model_calls`、`timeout_seconds`、`report_max_tokens` 与子模型输入窗口共同约束，并与外层被动唤醒预算及父会话取消看门狗联动。工具调用触及上限后追加收口提示，允许子模型基于已有资料生成最终报告；若在途发生 MCP 撤权则立即以 `binding_revoked` 终止。
- **证据回传与缓存亲和**：成功工具结果按单条预算摘录为文本证据，并最多收集 2 张校验后的内联图片（`_MAX_EVIDENCE_IMAGES = 2`）回传给主模型推理（禁止通过子任务直接外发群图）。当子模型渠道启用 `responses_capability_pack_cache` 时，请求按会话作用域、能力包 ID 与冻结绑定指纹列表计算跨任务前缀缓存键，详见[请求指纹与协议转换实现](client-fingerprints.md#codex-profilecodex--openai-responses-默认)与 [ADR-0033](adr/0033-pack-cache-affinity.md)。
- **目录渲染与搜索协同**：`render_capability_catalog()` 只输出纯净的 `<capability_catalog>` 列表与 `use_capability` 调用参数提醒，不包含无条件的反联网搜索指令；宿主联网搜索通道与能力包的优先级规则由 `prompting.py` 基于冻结 `SurfacePlan`（生效 `search_mode`、准入 `tool_specs` 与能力包目录）静态派生并紧跟 `</capability_catalog>` 输出，确保跨轮前缀字节稳定且随主面指纹联动（路由细则见 [LLM 模块说明](llm-module.md#67-联网搜索路由契约)）。

## 验收入口

- `tests/unit/llm/`：覆盖主面预算准入、Format v2→v3 配置迁移、纪元主面绑定与 MCP 列举代际撤权。
- `tests/integration/test_capability_pack.py`：覆盖四类协议工具声明计量、能力包子任务证据回传与在途 `binding_revoked` 拦截。
