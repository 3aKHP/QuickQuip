<!-- Generated from docs/dev/adr/0015-progressive-skill-loading.md; do not edit -->

---
status: Accepted
superseded_by: []
---

# ADR-0015：通过工具调用渐进加载 Skill 内容

- 记录日期：2026-10-23
- 原始决策日期：2026-09-15

## 背景

Skill 包含用途说明、完整指令、参考资料和可选脚本。全部内容常驻 system 会增加每轮输入，也会使文件变化影响稳定前缀；模型仍需要知道可用能力，并在需要时取得足够材料。

## 决定

系统提示中提供有界的 Skill 名称与描述清单。模型通过激活工具取得指令正文，正文作为工具结果追加到会话；参考资料通过专用读取与检索工具继续按需取得，脚本通过专用执行工具调用。

激活按作用域与正文内容哈希去重，状态保存在进程内存。目录为空或工具面关闭时按当前门控省略相应清单与工具暴露。

## 方案与理由

将完整正文放进 system 会让资料体积和变更持续影响前缀。清单提供发现入口，工具结果承载激活内容，可以复用工具预算、记录、过滤和回放规则。

方案也讨论过手动激活的消息注入形式。首期选择模型工具调用路径，手动激活入口留待独立设计，避免制造缺少工具声明配对的历史。

## 影响

Skill 描述决定发现机会，完整正文与资源按需占用预算。指令已激活时，模型仍需通过资源工具取得尚未读过的资料。

激活登记、可见历史窗口与上下文预算投影需要协同维护；运行时在后续请求前重新扫描磁盘目录以感知说明文件更新。

## 补充决定：激活登记随窗口失效（2026-09-26）

2026-09-26 合并的 PR #268 将内存中的激活登记与会话历史窗口绑定：纪元推进时清空激活登记，窗口读取锚点前移时同步清理已滑出可见窗口的激活记录。这样当早期激活正文滑出窗口后，模型再次调用激活工具即可重新取得完整指令正文，避免仅收到失去上下文依据的“已激活”提示。

## 后续演进：按可见回放派生去重与能力包静态下沉（v1.17.0）

- **模型侧去重按 Loop 动态派生（[PR #402](https://github.com/3aKHP/QuickQuip/pull/402)）**：为适配群级并发与多 Loop 共享读视图，模型侧 `activate_skill` 去重不再共享跨请求进程表，而是按单个 Agent Loop 从当次可见的回放历史动态派生（`visible_skill_activations`），仅在当前可见历史已包含同名同哈希激活正文时返回简短“已激活”提示；进程级 `SkillActivationState` 登记表仅保留用于 `/skill list` 展示。
- **能力包子模型预算内静态下沉（[PR #405](https://github.com/3aKHP/QuickQuip/pull/405)）**：只读能力包配置了关联 Skill 时，子模型请求不经工具渐进激活，而是在输入预算内将对应正文以 `<skill_sop>` 片段静态下沉注入系统提示，并同步接受敏感词过滤与主面冻结版本管理。

## 依据与相关契约

- [Skill 系统合并记录](https://github.com/3aKHP/QuickQuip/commit/065b435)
- [PR #268：激活登记与窗口失效](https://github.com/3aKHP/QuickQuip/pull/268)、[PR #402：群级并发与提交序回放](https://github.com/3aKHP/QuickQuip/pull/402)、[PR #405：能力包与主面冻结](https://github.com/3aKHP/QuickQuip/pull/405)
- [Skill 工具面](../../admin/skills.md#工具面)、[主面冻结与派发契约](../tool-discovery.md)
- [激活工具](../../../src/quickquip/llm/skills/tools/activate.py)、[激活状态](../../../src/quickquip/llm/skills/state.py)、[Skill 服务层](../../../src/quickquip/llm/service_parts/skills.py)、[能力包执行器](../../../src/quickquip/llm/capability_pack.py)
- [静态前缀与信封](0012-static-prefix-turn-envelope.md)、[脚本信任模型](0016-trusted-skill-execution.md)
