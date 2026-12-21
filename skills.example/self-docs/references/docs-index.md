<!-- Generated from docs/index.md; do not edit -->

<p align="center">
  <img src="assets/brand-mark.svg" width="64" alt="QuickQuip" />
</p>

# QuickQuip 文档导航

QuickQuip 是一套基于 NoneBot2 + OneBot V11 的熟人群聊基础设施，在透明可控的自托管底座之上，提供确定性群聊互动与按需触发的多模型 AI 能力。

本文档目录帮你按角色快速找到需要的信息。

## 共同参考

| 文件 | 说明 |
|------|------|
| [glossary.md](glossary.md) | 项目术语表——部署、配置、会话、执行、历史与扩展能力的统一名称和定义 |

---

## 用户手册（群友阅读）

| 文件 | 说明 |
|------|------|
| [user/group-commands.md](user/group-commands.md) | 群内指令速查——AI 对话、联网搜索、故障机器人转写、贴吧搬运、每日总结等全部命令，含常见问题 |
| [user/group-games.md](user/group-games.md) | 群内游戏指南——数字炸弹、21点、俄罗斯轮盘、牛牛大作战玩法和命令速查 |
| [user/llm-tool-discovery.md](user/llm-tool-discovery.md) | 会话工具与群聊历史——AI 可直接调用的工具、只读能力包委派与本群聊天记录按需检索 |
| [user/llm-skills.md](user/llm-skills.md) | AI Skill 扩展能力说明——Skill 是什么、`/skill list` 查看已装技能与官方预置包体验 |
| [user/private-commands.md](user/private-commands.md) | 私聊指令速查——会话管理、AI 配置、记忆管理，群聊 vs 私聊功能对比 |
| [user/three-kingdoms-memes.md](user/three-kingdoms-memes.md) | 新三国梗触发指南——内置电视剧彩蛋的触发词、语境条件和限流说明 |

## 管理手册（部署者/管理员阅读）

| 文件 | 说明 |
|------|------|
| [admin/onebot-adapters.md](admin/onebot-adapters.md) | OneBot V11 接入、功能要求、旧部署迁移与公开兼容记录 |
| [admin/installation.md](admin/installation.md) | 安装与部署方式——本地／云端、源码／Docker 两个维度的定义、前提与四种组合的教程入口 |
| [admin/deployment.md](admin/deployment.md) | 云端 Docker 部署指南——服务器选型、Docker Compose 编排、OneBot 接入、贴吧登录态、Web Admin 反代、日常维护与排障 |
| [admin/storage-migration.md](admin/storage-migration.md) | 配置与运行存储停服迁移、生产升级及回退 |
| [admin/config-sync.md](admin/config-sync.md) | qqsync 的本地生效、单向推送回流、字段冲突与恢复 |
| [admin/config-workspace.md](admin/config-workspace.md) | qqconf 的展开、编辑、只读预览、打包与恢复 |
| [admin/llm-configuration.md](admin/llm-configuration.md) | LLM 数据库配置管理——迁移、草稿保存与应用、JSON 交换、备份恢复及 1.16.1 回退 |
| [admin/client-fingerprints.md](admin/client-fingerprints.md) | 请求指纹 Profile——品牌 UA、安装与纪元身份及模板配置 |
| [admin/configuration.md](admin/configuration.md) | 完整配置参考——`.env` 环境变量、LLM 配置数据库、`generation.toml`、`awakening.toml`、`chat_rules.toml`、`games.toml`、`tieba.toml`、`sensitive_words.toml`、`personas/` 所有可配项 |
| [admin/environment.md](admin/environment.md) | 环境变量管理——根 `.env` 变量的新增、覆写、删除、凭据热更新与 `env-agent` 接入 |
| [admin/tool-discovery.md](admin/tool-discovery.md) | 配置主面工具、能力包和 MCP 准入预算 |
| [admin/mcp-servers.md](admin/mcp-servers.md) | MCP Server 接入指南——本地 echo 首次练习、transport 选择、接入清单与排障 |
| [admin/skills.md](admin/skills.md) | Skill 系统部署与安全模型——`skills/` 目录约定、脚本执行隔离、资源上限与预置 Skill |
| [admin/game-config.md](admin/game-config.md) | 游戏系统管理——结束对局、停用方式、参数配置、数据维护与排障 |
| [admin/sensitive-filter.md](admin/sensitive-filter.md) | 敏感词过滤器——词表配置、接入点、日志与测试方法 |
| [admin/migration-napcat-to-llbot.md](admin/migration-napcat-to-llbot.md) | NapCat → LLBot 历史迁移记录——当时的风控背景、迁移步骤与回退思路 |
| [admin/memory.md](admin/memory.md) | 长期记忆的启用、群指令、管理页编辑、容量与升级 |
| [admin/web-admin.md](admin/web-admin.md) | Web 管理后台——鉴权结构、Session 管理、反向代理配置、日志/Trace/各标签页功能列表 |
| [admin/record-identities.md](admin/record-identities.md) | 记录身份迁移与验收——记忆/语录/留言的成员引用结构、启动自动迁移说明与历史回填（预览/写入）操作指引 |
| [admin/global-admins.md](admin/global-admins.md) | 全局管理员——跨群只认 QQ 号的管理身份、`admins.toml` 配置与热重载、权限关系与审计留痕 |

## 开发手册（开发者阅读）

| 文件 | 说明 |
|------|------|
| [dev/README.md](dev/README.md) | 开发文档索引——公共/私有边界、文档职责和维护规则 |
| [dev/documenting.md](dev/documenting.md) | 全仓公开文档规范——读者与职责、事实与证据、文风、操作示例、维护与审查 |
| [dev/style.md](dev/style.md) | 代码规范与架构原则——职责边界、禁止的上帝结构、输入/状态/测试契约 |
| [dev/testing.md](dev/testing.md) | 测试纪律——保护目标、准入、断言、反模式与删留依据 |
| [../tests/release/README.md](../tests/release/README.md) | CI 发行物跨版本验收套件——基于 `v1.16.3`（最后一代单库 `schema 3` 基线）验证 Windows 发行包与 Docker 镜像的存储迁移、回退与启动探活 |
| [dev/branching.md](dev/branching.md) | 分支模型、变更分级与发布流程——六级变更门禁、两级代码评审、Bot Review 非门禁契约、release 与 hotfix |
| [dev/workflow.md](dev/workflow.md) | 受托推进与并发执行规范——SLD 权限体系（SHIP／LAND／DEPLOY）、部署前 CR、SubAgent 并行开发、多 PR 连续推进与依赖审计飘红处置 |
| [dev/versioning.md](dev/versioning.md) | 版本号约定——三段式版本、主题更新系列、dev 批次与发布候选规则 |
| [dev/architecture.md](dev/architecture.md) | 项目架构与结构——三层架构、依赖方向、组合根、目录用途与数据边界 |
| [dev/adr/README.md](dev/adr/README.md) | 架构决策索引——重要选择的背景、理由、状态、替代关系与编写模板 |
| [../frontend/README.md](../frontend/README.md) | Web Admin 前端模块入口——技术栈、目录约定、开发命令、测试双栈与部署形态 |
| [dev/record-identities.md](dev/record-identities.md) | 记录正文与成员身份契约——正文片段结构、身份分层缓存及展示与检索规则 |
| [dev/game-framework.md](dev/game-framework.md) | 游戏框架开发指南——BaseGame 接口、economy API、Session 模式 vs RPG 模式、扩展新游戏步骤 |
| [dev/llm-configuration-api.md](dev/llm-configuration-api.md) | LLM 配置 API——修订冲突、任务状态、参数 metadata 与前端接口契约 |
| [dev/configuration-storage.md](dev/configuration-storage.md) | 配置、发布执行、作用域与定时任务的存储归属和事务 |
| [dev/config-workspace.md](dev/config-workspace.md) | qqconf 工作副本格式、值编码、合并与事务契约 |
| [dev/llm-configuration-frontend.md](dev/llm-configuration-frontend.md) | LLM 配置前端交付——页面任务、保存与应用、字段继承、接口接线和设计验收 |
| [dev/client-fingerprints.md](dev/client-fingerprints.md) | 请求指纹实现——各协议模板的请求身份、Header 与 Body 转换规则 |
| [dev/web-admin.md](dev/web-admin.md) | Web Admin 实现——后台会话、动作队列与存储机制 |
| [dev/llm-module.md](dev/llm-module.md) | LLM 模块详解——触发规则、上下文边界、人格注入设计、配置说明、群内命令、部署注意事项 |
| [dev/mcp-integration.md](dev/mcp-integration.md) | MCP 集成约定——transport 选择、协议协商、部署职责与工具结果处理 |
| [dev/regex-tutorial.md](dev/regex-tutorial.md) | 正则表达式教程——运行第一个练习、上线一条回复规则，再学习基础语法到进阶特性 |
| [dev/skill-tutorial.md](dev/skill-tutorial.md) | Skill 编写教程——从零开始写自己的 Skill：规范速查、安装激活、无脚本与带脚本实战 |
| [dev/mcp-tutorial.md](dev/mcp-tutorial.md) | MCP 概念教程——协议概念、QuickQuip 接入模型、四种 transport 实例与配置全解 |
| [dev/tool-discovery.md](dev/tool-discovery.md) | 主面冻结与派发契约——主面工具计划、预算裁切、能力包委派、MCP 绑定与校验约束 |
| [dev/sts-formula.md](dev/sts-formula.md) | STS 公式化回复模块——杀戮尖塔词表、card_le / 故障化 / turmfluch 公式的识别与生成链路 |

---

## 其他项目文档

| 文件 | 说明 |
|------|------|
| [../README.md](../README.md) | 项目入口——功能亮点与快速开始 |
| [../ROADMAP.md](../ROADMAP.md) | 演进路线——候选计划、待调研问题与中长期方向 |
| [../CHANGELOG.md](../CHANGELOG.md) | 变更记录——按 Keep a Changelog 规范维护 |
