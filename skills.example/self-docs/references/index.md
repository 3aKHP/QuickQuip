<!-- Generated index; do not edit. Run: python scripts/ci/sync_self_docs_references.py -->

# QuickQuip 文档索引

与部署版本对齐的公开文档快照，是 self-docs Skill 的路由总表与检索兜底索引。

## 路由指引

- 群友命令、玩法、梗触发 → 用户文档（`docs-user-*`）。
- 部署、配置、运维、报错排查 → 管理文档（`docs-admin-*`）。
- 架构、模块契约、开发约定 → 开发文档（`docs-dev-*`）。
- 项目概念与名称 → 术语表（`docs-glossary.md`）；设计理由与取舍 → ADR。
- ADR 按状态与替代关系阅读；Accepted 表示方案获接受，当前实现与操作以相应现行契约为准。
- 项目概览与安装 → `root-readme.md`；版本行为变更 → `root-changelog.md`；计划功能 → `root-roadmap.md`。
- 每条列出该页标题与关键词；`search_skill_resources` 未命中时按关键词挑页，用 `read_skill_resource` 阅读。
- 文档未覆盖的问题如实说明缺失，不要凭训练记忆编造。

## Root 文档

- `CHANGELOG.md` → `references/root-changelog.md` — Changelog ｜ 关键词：1.17.5、egress-proxy、1.17.6、1.17.4、scripts/deploy/server/remote-deploy-v4.sh、docker compose config --format json、services.<name>.image、config --images <service> | head -n 1、config_sync、rpc preserve
- `CLAUDE.md` → `references/root-claude.md` — CLAUDE.md — AI 协作者说明 ｜ 关键词：docs/dev/documenting.md、docs/dev/、docs/admin/、docs/user/、prod.example/、scripts/deploy/、scripts/ops/、prod/、.venv、uv venv
- `CODE_OF_CONDUCT.md` → `references/root-code_of_conduct.md` — RFC 325799 — QuickQuip Code of Conduct ｜ 关键词：∀t: Reading(t) → Reading(t)、submit(x) → (User(x) ↔ User(x))、|P| ∈ {0, 1} → ∀p ∈ P: Civil(p, air)、Comply(x) → ¬Violate(x)、Disagree(x) → (C ≡ C)、P(reply) + P(¬reply) = 1
- `CONTRIBUTING.md` → `references/root-contributing.md` — Contributing to QuickQuip ｜ 关键词：docs/dev/README.md、docs/dev/branching.md、docs/dev/workflow.md、style.md、testing.md、documenting.md、src/、python、pre-push、.node-version
- `README.md` → `references/root-readme.md` — QuickQuip — QQ 群聊妙语机器人 ｜ 关键词：qqconf、qqsync、regex_context、llm_context、config/presets/three_kingdoms.toml、/turmfluch、/roll、/choose、/fortune、/vote
- `ROADMAP.md` → `references/root-roadmap.md` — ROADMAP ｜ 关键词：roadmap、memo、CHANGELOG.md、README.md、docs/、qqconf、/tts、src/quickquip/adapters/nonebot/
- `SECURITY.md` → `references/root-security.md` — 安全策略 / Security Policy ｜ 关键词：dev、-dev.N、-rc.N、issue-seal、cccp1945@vip.qq.com、[QuickQuip security]

## 文档导航

- `docs/index.md` → `references/docs-index.md` — QuickQuip 文档导航 ｜ 关键词：/skill list、.env、generation.toml、awakening.toml、chat_rules.toml、games.toml、tieba.toml、sensitive_words.toml、personas/、env-agent

## 项目术语

- `docs/glossary.md` → `references/docs-glossary.md` — QuickQuip 项目术语表 ｜ 关键词：provider_id、model、(provider_id, model)、.config-workspace/、unpack、refresh、pack、.config-staging/、.env、push

## 用户文档（群友）

- `docs/user/group-commands.md` → `references/docs-user-group-commands.md` — QuickQuip 群内指令速查 ｜ 关键词：/ai 你的问题、/search 关键词、/roll 2d6、/ai、/ai 你觉得今天适合熬夜吗、@机器人 这句话是什么意思、/search news 关键词、/search finance 关键词、/search news OpenAI 最新模型、/defectify
- `docs/user/group-games.md` → `references/docs-user-group-games.md` — QuickQuip 群内游戏指南 ｜ 关键词：config/games.toml、/game start 数字炸弹、/game start 21点 200、/game start 俄罗斯轮盘 200、/注册牛牛、/签到、/金币、/金币排行、/game list、/game stop
- `docs/user/llm-skills.md` → `references/docs-user-llm-skills.md` — AI Skill 扩展能力说明 ｜ 关键词：/ai、/skill list、/ai 你的 /quote 命令怎么用？、/ai 你支持什么配置？、/ai 这个报错是什么意思？、/ai 服务器现在负载高吗？、/ai 内存还剩多少？磁盘快满了吗？、/ai 机器人怎么有点卡，是不是内存不足？
- `docs/user/llm-tool-discovery.md` → `references/docs-user-llm-tool-discovery.md` — 会话工具与群聊历史 ｜ 关键词：/ai 搜一下 Python 3.13 的官方发布公告、/ai 查查群里有没有关于阿桃喜欢什么的记忆、/llm mcp、draw_svg、/ai 用 GitHub 工具列出 3aKHP/QuickQuip 当前仍开放的 issue、/ai 用 draw_svg 画一张架构草图、/skill list、/llm history on、[已撤回]、/llm recalled off
- `docs/user/private-commands.md` → `references/docs-user-private-commands.md` — QuickQuip 私聊指令速查 ｜ 关键词：/ai、config/admins.toml、/start_session、/end_session、/resume_session、<尖括号>、[方括号]、/resume_session [N]、/sessions、/delete_session N
- `docs/user/three-kingdoms-memes.md` → `references/docs-user-three-kingdoms-memes.md` — 新三国梗触发指南 ｜ 关键词：config/presets/three_kingdoms.toml、config/chat_rules.toml

## 管理文档（部署与运维）

- `docs/admin/client-fingerprints.md` → `references/docs-admin-client-fingerprints.md` — 请求指纹 Profile ｜ 关键词：client_fingerprint、default、opencode2、codex、claude-code、gemini-cli、quickquip、system、legacy-gemini、?key=
- `docs/admin/config-sync.md` → `references/docs-admin-config-sync.md` — 用 qqsync 同步和部署配置 ｜ 关键词：qqsync、qqsync refresh、qqsync push、qqsync pull、qqconf、.env、qqconf unpack、qqconf pack、QUICKQUIP_DEPLOY_LOCATION、local
- `docs/admin/config-workspace.md` → `references/docs-admin-config-workspace.md` — 用 qqconf 编辑本地配置 ｜ 关键词：config/managed/config.db、.env、qqconf、.config-workspace/、unpack、refresh、pack、python -m quickquip.config_workspace、--root /path/to/QuickQuip、--workspace /path/to/workspace
- `docs/admin/configuration.md` → `references/docs-admin-configuration.md` — QuickQuip 配置参考 ｜ 关键词：.env、config/managed/config.db、qqconf pack、local、cloud、qqsync push、generation.toml、awakening.toml、chat_rules.toml、DRIVER
- `docs/admin/deployment.md` → `references/docs-admin-deployment.md` — QuickQuip 云端 Docker 部署指南 ｜ 关键词：deploy-v4、local、cloud、source、docker、prod.example/、prod/、scripts/deploy/、scripts/ops/、.env
- `docs/admin/environment.md` → `references/docs-admin-environment.md` — 管理环境变量 ｜ 关键词：.env、PYTHONPATH、QUICKQUIP_DEPLOY_*、QUICKQUIP_ENV_MANAGEMENT_ENABLED=false、env-agent、data/environment/、QUICKQUIP_ENV_MANAGEMENT_ENABLED=true、docker-compose.example.yml、prod.example/docker-compose.yml、prod/docker-compose.yml
- `docs/admin/game-config.md` → `references/docs-admin-game-config.md` — 游戏系统管理 ｜ 关键词：config/games.toml、/game list、/game stop、/rules、/disable <rule_name>、/enable <rule_name>、config/games.toml.example、[economy]、sign_base_gold、10
- `docs/admin/global-admins.md` → `references/docs-admin-global-admins.md` — 全局管理员 ｜ 关键词：/llm reload、/llm probe、/llm mcp reload、/llm health verbose、/reload_rules、/reload_personas、config/admins.toml、config/admins.toml.example、ADMIN_TRACE、registry_loaded
- `docs/admin/installation.md` → `references/docs-admin-installation.md` — 安装与部署方式 ｜ 关键词：.env、QUICKQUIP_DEPLOY_LOCATION、QUICKQUIP_DEPLOY_RUNTIME、start.bat、ONEBOT_WS_URLS、3001、ONEBOT_ACCESS_TOKEN、QuickQuip-*-windows-x64.zip、python\python.exe、tar -xf
- `docs/admin/llm-configuration.md` → `references/docs-admin-llm-configuration.md` — LLM 配置数据库操作指南 ｜ 关键词：config/managed/config.db、config/llm.json.example、config/personas.example/、config/personas/、quickquip-default、.env、up -d、my-provider、OPENAI_API_KEY、gpt-4o
- `docs/admin/mcp-servers.md` → `references/docs-admin-mcp-servers.md` — MCP Server 接入指南 ｜ 关键词：py、echo_server.py、Uvicorn running on http://127.0.0.1:8017、http://127.0.0.1:8017/mcp、legacy、2025-03-26、127.0.0.1、127.0.0.1:8017、host.docker.internal、echo_lab
- `docs/admin/memory.md` → `references/docs-admin-memory.md` — 管理长期记忆 ｜ 关键词：settings.runtime.memory_enabled、/llm memory on、settings.runtime.tool_calling_enabled、list_memories、read_memory、write_memory、delete_memory、enabled_mode = "replace"、/remember 正文、/remember --id 42 新正文
- `docs/admin/migration-napcat-to-llbot.md` → `references/docs-admin-migration-napcat-to-llbot.md` — NapCat → LLBot 迁移指南 ｜ 关键词：mlikiowa/napcat-docker、initialencounter/llonebot:v7.12.14-7.3.2-45758、docker-compose.example.yml、docker-compose.yml、.env、entrypoint、/bin/sh -c、user@server、http://127.0.0.1:3080、ws-reverse
- `docs/admin/onebot-adapters.md` → `references/docs-admin-onebot-adapters.md` — 接入 OneBot V11 协议端 ｜ 关键词：.env、ONEBOT_ACCESS_TOKEN、ONEBOT_WS_URLS、3001、127.0.0.1、ONEBOT_WS_URLS=[]、ws://<Bot 可达地址>:8080/onebot/v11/ws、.env.example、DRIVER=~fastapi+~websockets、8080
- `docs/admin/record-identities.md` → `references/docs-admin-record-identities.md` — 记录身份迁移与验收 ｜ 关键词：requirements.txt、--preview-limit 0、--apply、--database、memories、quotes、offline_messages、all、data/llm.db、data/quotes.db
- `docs/admin/sensitive-filter.md` → `references/docs-admin-sensitive-filter.md` — 敏感词过滤部署与维护 ｜ 关键词：config/sensitive_words.toml、words、block、soft、instructions、[内容已屏蔽]、/llm reload、/llm health verbose、sensitive_filter、GET /ops/api/sensitive-filter/status
- `docs/admin/skills.md` → `references/docs-admin-skills.md` — Skill 系统（`skills/`） ｜ 关键词：skills/、description、SKILL.md、references/、scripts/、.py、.sh、self-docs、host-healthcheck、settings.skills.catalog_dir
- `docs/admin/storage-migration.md` → `references/docs-admin-storage-migration.md` — 将配置与运行数据分开存储（存储迁移指南） ｜ 关键词：1.16.3、schema 3、1.16.4、data/llm_config.db、migration_required、init、start.bat、config/managed/config.db、data/config_runtime.db、config/managed/scheduled_messages.json
- `docs/admin/tool-discovery.md` → `references/docs-admin-tool-discovery.md` — 主面工具与能力包配置 ｜ 关键词：/llm status、append、draw_svg、get_health_status、replace、max_main_tools、max_main_schema_tokens、/llm history、use_capability、pinned_packs
- `docs/admin/web-admin.md` → `references/docs-admin-web-admin.md` — Web Admin 管理后台 ｜ 关键词：/ops/、.env、WEB_ADMIN_PASSWORD、start.bat、http://127.0.0.1:5104/ops/、ssh -N -L 5104:127.0.0.1:5104 user@server、web-admin、up -d、/ops/#/stats、/llm effort

## 开发文档

- `docs/dev/architecture.md` → `references/docs-dev-architecture.md` — QuickQuip 项目架构与结构 ｜ 关键词：README.md、style.md、.gitignore、pip install -e .、python bot.py、.env、prod/、src/quickquip/、chat、common
- `docs/dev/branching.md` → `references/docs-dev-branching.md` — QuickQuip 分支模型、变更分级与发布流程 ｜ 关键词：dev、main、workflow.md、style.md、testing.md、documenting.md、architecture.md、versioning.md、commit、push
- `docs/dev/client-fingerprints.md` → `references/docs-dev-client-fingerprints.md` — 请求指纹与协议转换实现 ｜ 关键词：src/quickquip/llm/client_fingerprints/、defaults/、data/client_identity.json、data/、quickquip、claude、X-Stainless-*、claude-code、opencode2、codex
- `docs/dev/config-workspace.md` → `references/docs-dev-config-workspace.md` — qqconf 本地配置工作副本契约 ｜ 关键词：qqconf、quickquip.config_workspace、qqconf unpack|refresh|pack、qqsync、config/managed/config.db、db/、db/llm/settings/capability_packs.toml、db/llm/settings/tools.toml、quickquip.configuration.inventory、config_workspace.layout
- `docs/dev/configuration-storage.md` → `references/docs-dev-configuration-storage.md` — 配置与运行存储 ｜ 关键词：config/managed/、data/、config/managed/config.db、format_version = 3、scope_settings、niuniu_group_text、config/managed/scheduled_messages.json、data/config_runtime.db、data/llm.db、commit_seq
- `docs/dev/documenting.md` → `references/docs-dev-documenting.md` — QuickQuip 公开文档规范 ｜ 关键词：docs/、README.md、docs/glossary.md、docs/user/、docs/admin/、docs/dev/、docs/dev/adr/、CHANGELOG.md、ROADMAP.md、../index.md
- `docs/dev/game-framework.md` → `references/docs-dev-game-framework.md` — 游戏框架开发者指南 ｜ 关键词：BaseGame、aliases、src/quickquip/app/message_pipeline.py、GameResult、finished、group_id、OrderedDict[str, Session]、src/quickquip/adapters/nonebot/commands.py、command_parts/、_ensure_schema()
- `docs/dev/llm-configuration-api.md` → `references/docs-dev-llm-configuration-api.md` — LLM 配置后端接口 ｜ 关键词：config/managed/config.db、data/config_runtime.db、ConfigService、/ops/api/llm-configuration、quickquip_admin_session、Origin、Referer、同步更新；线上管理进程不暴露、/redoc、/openapi.json
- `docs/dev/llm-configuration-frontend.md` → `references/docs-dev-llm-configuration-frontend.md` — LLM 配置管理前端交付契约 ｜ 关键词：/ops/#/llm-config、extra_body、style_profiles、routes、(provider_id, model)、draft_revision、config.db、published_revision、loaded_revision、draft_version
- `docs/dev/llm-module.md` → `references/docs-dev-llm-module.md` — QuickQuip LLM 模块说明 ｜ 关键词：/search、LLM_TRACE_FLAG_FILE、data/llm_trace.db、run_tool_call_loop、LLM_TRACE_MEDIA_MIN_BYTES、data:、b64_json、partial_image_b64、data、data/trace_blobs/
- `docs/dev/mcp-integration.md` → `references/docs-dev-mcp-integration.md` — QuickQuip MCP 集成说明 ｜ 关键词：ToolRegistry、config/managed/config.db、settings.mcp、src/quickquip/llm/mcp/、get_identity、query_group_quotes、search_web、tavily_search、tavily_crawl、tavily_research
- `docs/dev/mcp-tutorial.md` → `references/docs-dev-mcp-tutorial.md` — 从零理解 MCP —— 以 QuickQuip 项目为例 ｜ 关键词：settings.mcp.servers、llm-module.md、src/quickquip/llm/mcp/、src/quickquip/llm/config_document.py、src/quickquip/llm/service_parts/mcp_lifecycle.py、。配置权威模板为、MCPClient、mcp/client.py、ToolRegistry、mcp_*
- `docs/dev/README.md` → `references/docs-dev-readme.md` — QuickQuip 开发者文档 ｜ 关键词：docs/dev/、../glossary.md、adr/README.md、documenting.md、architecture.md、style.md、testing.md、branching.md、workflow.md、versioning.md
- `docs/dev/record-identities.md` → `references/docs-dev-record-identities.md` — 记录正文与成员身份契约 ｜ 关键词：private:<QQ>、common/identity.py、common/identity_sources.py、app/identities.py、llm/identity.py、LLMService.group_identities()、/llm reload、data/stats.json、common/record_content.py、common/record_search.py
- `docs/dev/regex-tutorial.md` → `references/docs-dev-regex-tutorial.md` — 从零开始学习正则表达式 —— 以 QuickQuip 项目为例 ｜ 关键词：config/chat_rules.toml、config/chat_rules.toml.example、config/presets/three_kingdoms.toml、src/quickquip/chat/text_rules.py、re、python3 --version、py --version、.\python\python.exe --version、regex_practice.py、.py
- `docs/dev/skill-tutorial.md` → `references/docs-dev-skill-tutorial.md` — 从零开始编写 Skill —— 以 QuickQuip 项目为例 ｜ 关键词：skills/、skills.example/self-docs、skills.example/host-healthcheck、SKILL.md、name + description、activate_skill、references/、<skill_catalog>、name、read_skill_resource
- `docs/dev/sts-formula.md` → `references/docs-dev-sts-formula.md` — STS 公式化回复模块 ｜ 关键词：quickquip.sts、quickquip.llm、formulas/card_le/、formulas/defectify/、/defectify、/故障化、nkhoit/spire-archive、v0.107.1、scripts/maintenance/refresh_sts_lexicon.py、src/quickquip/sts/sts_lexicon.json
- `docs/dev/style.md` → `references/docs-dev-style.md` — QuickQuip 代码规范与架构原则 ｜ 关键词：architecture.md、branching.md、documenting.md、line-length = 100、E + F、any、data/、.env、prod/、utils.py
- `docs/dev/testing.md` → `references/docs-dev-testing.md` — QuickQuip 测试纪律 ｜ 关键词：style.md、CONTRIBUTING.md、branching.md、in、len(MCP_FAILURE_KINDS) == 8、isinstance(result, str)、sleep、try、assert False、except Exception
- `docs/dev/tool-discovery.md` → `references/docs-dev-tool-discovery.md` — LLM 主面冻结与派发契约 ｜ 关键词：<capability_catalog>、SurfacePlan、src/quickquip/llm/surface_plan.py、ToolRegistry、settings.tools.enabled、enabled_mode、enabled_mode = "replace"、enabled = []、use_capability、web_run
- `docs/dev/versioning.md` → `references/docs-dev-versioning.md` — QuickQuip 版本号约定 ｜ 关键词：Major.Minor.Patch、branching.md、pyproject.toml、version、frontend/package.json、1.15.1-dev.0、1.15.1-dev.1、1.15.1-rc.1、1.15.1、1.16.0-dev.0
- `docs/dev/web-admin.md` → `references/docs-dev-web-admin.md` — Web Admin 会话与执行机制 ｜ 关键词：HttpOnly、auth_basic、/ops/api/*、429、/ops/、GET /ops/api/auth/me、WEB_ADMIN_PASSWORD、POST /ops/api/auth/login、Set-Cookie、POST /ops/api/auth/logout
- `docs/dev/workflow.md` → `references/docs-dev-workflow.md` — QuickQuip 受托推进与并发执行规范 ｜ 关键词：branching.md、dev.N、versioning.md、commit、push、SHIP、Develop direct、dev、LAND、DEPLOY

## 架构决策记录（含历史）

- `docs/dev/adr/0001-config-snapshot-publication.md` → `references/docs-dev-adr-0001-config-snapshot-publication.md` — ADR-0001：通过不可变快照发布配置 ｜ 状态：Superseded ｜ 替代记录：[0023-online-and-offline-configuration-publication.md](docs-dev-adr-0023-online-and-offline-configuration-publication.md) ｜ 关键词：.env
- `docs/dev/adr/0002-business-session-identity.md` → `references/docs-dev-adr-0002-business-session-identity.md` — ADR-0002：由业务维护 Session 身份 ｜ 状态：Accepted ｜ 关键词：generation
- `docs/dev/adr/0003-epoch-history-freezing.md` → `references/docs-dev-adr-0003-epoch-history-freezing.md` — ADR-0003：在纪元内冻结历史表达 ｜ 状态：Accepted ｜ 关键词：commit_seq、SurfacePlan、EpochManager.bind_surface、surface
- `docs/dev/adr/0004-agent-execution-replay-delivery.md` → `references/docs-dev-adr-0004-agent-execution-replay-delivery.md` — ADR-0004：分离执行记录、历史投影与消息交付 ｜ 状态：Accepted ｜ 关键词：generation、commit_seq
- `docs/dev/adr/0005-tool-result-retention.md` → `references/docs-dev-adr-0005-tool-result-retention.md` — ADR-0005：区分临时查询结果与可保留工具事实 ｜ 状态：Accepted ｜ 关键词：bounded、ephemeral、llm.db、7a11405、EPHEMERAL、BOUNDED、result_retention、redact_arguments、NativeOmissionReason.EPHEMERAL_POLICY、search_recent_messages
- `docs/dev/adr/0006-layered-architecture-composition.md` → `references/docs-dev-adr-0006-layered-architecture-composition.md` — ADR-0006：按领域分层并由应用层装配 ｜ 状态：Accepted
- `docs/dev/adr/0007-unified-chat-archive.md` → `references/docs-dev-adr-0007-unified-chat-archive.md` — ADR-0007：统一群聊归档并按消费方序列化 ｜ 状态：Accepted
- `docs/dev/adr/0008-record-content-member-identity.md` → `references/docs-dev-adr-0008-record-content-member-identity.md` — ADR-0008：分离记录正文、成员关联与展示名称 ｜ 状态：Accepted ｜ 关键词：提醒；需要主动提醒的业务通知（如留言送达）才由发送方构造真实
- `docs/dev/adr/0009-web-admin-server-sessions.md` → `references/docs-dev-adr-0009-web-admin-server-sessions.md` — ADR-0009：通过服务端会话保护管理接口 ｜ 状态：Accepted
- `docs/dev/adr/0010-global-admin-registry.md` → `references/docs-dev-adr-0010-global-admin-registry.md` — ADR-0010：由项目注册表维护全局管理员 ｜ 状态：Accepted
- `docs/dev/adr/0011-transactional-deployment-recovery.md` → `references/docs-dev-adr-0011-transactional-deployment-recovery.md` — ADR-0011：以事务部署版本并保留共享运行数据 ｜ 状态：Accepted
- `docs/dev/adr/0012-static-prefix-turn-envelope.md` → `references/docs-dev-adr-0012-static-prefix-turn-envelope.md` — ADR-0012：将动态轮次信息放入当轮信封 ｜ 状态：Accepted ｜ 关键词：system、user、instructions、responses_system_prompt_placement、developer_input、input、developer、responses_instructions_placeholder
- `docs/dev/adr/0013-native-replay-compatibility.md` → `references/docs-dev-adr-0013-native-replay-compatibility.md` — ADR-0013：按归属与结构校验选择原生回放 ｜ 状态：Accepted ｜ 关键词：call_id、时，该放置参数纳入、（默认、沿用既有指纹）；用于兼容中转端点的、responses_hosted_search、native_search_disabled、web_search_call
- `docs/dev/adr/0014-client-fingerprint-profiles.md` → `references/docs-dev-adr-0014-client-fingerprint-profiles.md` — ADR-0014：以客户端 Profile 组织出口请求特征 ｜ 状态：Accepted ｜ 关键词：User-Agent、codex、responses_capability_pack_cache、session-id、prompt_cache_key、thread-id、x-client-request-id
- `docs/dev/adr/0015-progressive-skill-loading.md` → `references/docs-dev-adr-0015-progressive-skill-loading.md` — ADR-0015：通过工具调用渐进加载 Skill 内容 ｜ 状态：Accepted ｜ 关键词：activate_skill、visible_skill_activations、SkillActivationState、/skill list、<skill_sop>
- `docs/dev/adr/0016-trusted-skill-execution.md` → `references/docs-dev-adr-0016-trusted-skill-execution.md` — ADR-0016：由部署者管理受信任 Skill 并约束脚本执行 ｜ 状态：Accepted ｜ 关键词：SKILL.md
- `docs/dev/adr/0017-preset-skill-distribution.md` → `references/docs-dev-adr-0017-preset-skill-distribution.md` — ADR-0017：保留可选 Skill 副本并显式检测和同步漂移 ｜ 状态：Accepted
- `docs/dev/adr/0018-mcp-result-normalization.md` → `references/docs-dev-adr-0018-mcp-result-normalization.md` — ADR-0018：将 MCP 结果归一化为受控内部内容 ｜ 状态：Accepted ｜ 关键词：blob、llm.db
- `docs/dev/adr/0019-configuration-three-way-sync.md` → `references/docs-dev-adr-0019-configuration-three-way-sync.md` — ADR-0019：通过共同配置基线协调双向同步 ｜ 状态：Superseded ｜ 替代记录：[0024-directional-configuration-deployment.md](docs-dev-adr-0024-directional-configuration-deployment.md) ｜ 关键词：.env
- `docs/dev/adr/0020-editable-configuration-workspaces.md` → `references/docs-dev-adr-0020-editable-configuration-workspaces.md` — ADR-0020：以持久 TOML 工作副本编辑配置包 ｜ 状态：Superseded ｜ 替代记录：[0022-local-configuration-workspace-cli.md](docs-dev-adr-0022-local-configuration-workspace-cli.md) ｜ 关键词：tomlkit
- `docs/dev/adr/0021-configuration-runtime-storage-separation.md` → `references/docs-dev-adr-0021-configuration-runtime-storage-separation.md` — ADR-0021：先分离配置与运行数据，再重构本地配置工具 ｜ 状态：Accepted ｜ 关键词：.env、data/llm.db、group_settings、data/niuniu.db、niuniu_group_text、data/llm_config.db、config_operations、bot_runtime、enabled、config/managed/config.db
- `docs/dev/adr/0022-local-configuration-workspace-cli.md` → `references/docs-dev-adr-0022-local-configuration-workspace-cli.md` — ADR-0022：以 qqconf 统一编辑本地持久化配置 ｜ 状态：Superseded ｜ 替代记录：[0024-directional-configuration-deployment.md](docs-dev-adr-0024-directional-configuration-deployment.md) ｜ 关键词：config/managed/config.db、.env、config/、data/、qqconf、unpack、refresh、pack、.gitignore、.config-workspace/
- `docs/dev/adr/0023-online-and-offline-configuration-publication.md` → `references/docs-dev-adr-0023-online-and-offline-configuration-publication.md` — ADR-0023：通过不可变快照完成在线与停服发布 ｜ 状态：Accepted ｜ 关键词：config/managed/config.db、data/config_runtime.db、.env、pull、--offline
- `docs/dev/adr/0024-directional-configuration-deployment.md` → `references/docs-dev-adr-0024-directional-configuration-deployment.md` — ADR-0024：工作副本与单向配置部署 ｜ 状态：Accepted ｜ 关键词：qqconf、qqsync、deploy-v4、.config-workspace/、.qqconf/、.env、QUICKQUIP_DEPLOY_LOCATION=local|cloud、QUICKQUIP_DEPLOY_RUNTIME=source|docker、LOCATION=cloud、qqconf pack
- `docs/dev/adr/0025-tracked-operations-programs.md` → `references/docs-dev-adr-0025-tracked-operations-programs.md` — ADR-0025：统一分发运维程序并分离生产配置 ｜ 状态：Accepted ｜ 关键词：scripts/deploy/、server/、legacy/、scripts/ops/、scripts/maintenance/、prod.example/、prod/、prod/hooks/deployment.sh、docker/Dockerfile.prod、.env
- `docs/dev/adr/0026-conversation-owned-memory.md` → `references/docs-dev-adr-0026-conversation-owned-memory.md` — ADR-0026：由主对话模型维护会话记忆 ｜ 状态：Accepted ｜ 关键词：data/llm.db、/remember、/memories、/forget、qqconf、qqsync、system_prompt
- `docs/dev/adr/0027-history-investigation-executor.md` → `references/docs-dev-adr-0027-history-investigation-executor.md` — ADR-0027：群历史查询与专用调查执行器 ｜ 状态：Accepted ｜ 关键词：chat/history_query.py、partial、empty、get_group_msg_history、search_group_history、read_group_history、hr1.<归档UUID>.<行ID>、investigate_group_history、count_group_history、ephemeral
- `docs/dev/adr/0028-write-only-environment-management.md` → `references/docs-dev-adr-0028-write-only-environment-management.md` — ADR-0028：环境变量只写管理与运行时凭据快照 ｜ 状态：Superseded ｜ 替代记录：[0029-opt-in-environment-compatibility.md](docs-dev-adr-0029-opt-in-environment-compatibility.md) ｜ 关键词：.env、qqconf、qqsync、env-agent
- `docs/dev/adr/0029-opt-in-environment-compatibility.md` → `references/docs-dev-adr-0029-opt-in-environment-compatibility.md` — ADR-0029：显式启用环境管理并保留部署兼容性 ｜ 状态：Accepted ｜ 关键词：docker-compose.yml、env-agent、qqconf、qqsync、QUICKQUIP_ENV_MANAGEMENT_ENABLED、disabled、.env、python-dotenv、# quickquip:literal、# quickquip:deleted NAME
- `docs/dev/adr/0030-citation-display-projection.md` → `references/docs-dev-adr-0030-citation-display-projection.md` — ADR-0030：独立生成来源引用的显示投影 ｜ 状态：Accepted ｜ 关键词：llm.db
- `docs/dev/adr/0031-standalone-search-evidence.md` → `references/docs-dev-adr-0031-standalone-search-evidence.md` — ADR-0031：由客户端执行搜索并保存可回放材料 ｜ 状态：Accepted ｜ 关键词：store: false、web_search、codex-relay-standalone-search、web.run、alpha/search、web_run、previous_response_id、codex-relay-hosted-tools-with-webrun、responses_web_run_token_budget、2400
- `docs/dev/adr/0032-swappable-onebot-backend.md` → `references/docs-dev-adr-0032-swappable-onebot-backend.md` — ADR-0032：协议端作为可替换的部署变量 ｜ 状态：Accepted ｜ 关键词：.env、ONEBOT_WS_URLS
- `docs/dev/adr/0033-pack-cache-affinity.md` → `references/docs-dev-adr-0033-pack-cache-affinity.md` — ADR-0033：Responses 能力包独立投影缓存标识 ｜ 状态：Accepted ｜ 关键词：session-id、prompt_cache_key、thread-id、x-client-request-id
- `docs/dev/adr/README.md` → `references/docs-dev-adr-readme.md` — 架构决策记录 ｜ 关键词：NNNN-short-title.md、Proposed、Accepted、Rejected、Superseded、status、superseded_by
- `docs/dev/adr/template.md` → `references/docs-dev-adr-template.md` — ADR 模板 ｜ 关键词：NNNN-short-title.md

## 其他

- `.claude/agents/quickquip-cr-reviewer.md` → `references/claude-agents-quickquip-cr-reviewer.md` — claude-agents-quickquip-cr-reviewer ｜ 关键词：dev、git diff $(git merge-base HEAD dev) HEAD、git diff、docs/dev/branching.md、DEPLOY、docs/dev/workflow.md、*.egg-info、dev.N、CLAUDE.md、CONTRIBUTING.md
- `.github/ISSUE_TEMPLATE/memo.md` → `references/github-issue_template-memo.md` — github-issue_template-memo ｜ 关键词：path/to/file.py
- `.github/PULL_REQUEST_TEMPLATE/release.md` → `references/github-pull_request_template-release.md` — github-pull_request_template-release ｜ 关键词：LAND、docs/dev/workflow.md、pyproject.toml、CHANGELOG.md、Unreleased、skills.example/、scripts/maintenance/sync_preset_skills.py、prod.example/、README.md、docs/dev/branching.md
- `.github/pull_request_template.md` → `references/github-pull_request_template.md` — github-pull_request_template ｜ 关键词：Closes #<issue>、Refs #<issue>、.venv/bin/ruff check .、.venv/bin/python -m pytest -n auto、.venv/bin/python scripts/ci/check_issue_seal.py、pnpm --dir frontend type-check、pnpm --dir frontend test、pnpm --dir frontend build
- `prod.example/README.md` → `references/prod.example-readme.md` — 生产配置模板 ｜ 关键词：prod/、prod/docker-compose.yml、.env、sendkey.env.example、prod/sendkey.env、dockerfile: prod/Dockerfile、docker/Dockerfile.prod、docker compose build、prod.example/docker-compose.yml、prod.example/sendkey.env.example
- `scripts/deploy/README.md` → `references/scripts-deploy-readme.md` — 云端发布与回滚工具（deploy-v4） ｜ 关键词：scripts/deploy/、rsync、flock、root、sudo、tar、pnpm、PATH、deploy-state.py、tarfile
- `scripts/maintenance/README.md` → `references/scripts-maintenance-readme.md` — 数据与资产维护脚本 ｜ 关键词：python\python.exe、backfill_chat_archive.py、data/daily_msgs/、data/wordcloud_msgs/、data/chat_archive.db、backfill_record_identities.py、sync_preset_skills.py、skills/、skills.example/、--apply
- `scripts/ops/README.md` → `references/scripts-ops-readme.md` — Bot 巡检 ｜ 关键词：prod/sendkey.env、prod.example/sendkey.env.example、.env、check_bot_local.sh、check_bot.ps1、check_bot.sh、cron_check_bot.sh、host_metrics_collector.py、data/host_metrics.json、ONEBOT_STATUS_API_URL
- `scripts/README.md` → `references/scripts-readme.md` — 项目脚本 ｜ 关键词：prod/、bash scripts/deploy/deploy-v4.sh、scripts/deploy/deploy-v4.ps1、bash scripts/ops/check_bot_local.sh、ci/、check/、bash scripts/check/deep-cr-trigger.sh dev、git-hooks/、deploy/server/、deploy/legacy/

