<!-- Generated from docs/dev/configuration-storage.md; do not edit -->

# 配置与运行存储

本文面向维护配置管理、业务持久化及部署工具的开发者，说明各类持久化存储的职责归属、配置读写入口、在线／离线发布流程及跨环境同步事务边界。存量部署的升级步骤见[存储迁移](../admin/storage-migration.md)，存储分离的设计依据见 [ADR-0021](adr/0021-configuration-runtime-storage-separation.md)。

## 数据归属

系统将可随环境同步或备份的受管配置存储（`config/managed/`）与本机运行期状态及业务数据（`data/`）分离存放：

| 存储路径 | 内容与所有者 |
|---|---|
| `config/managed/config.db` | SQLite schema 4；保存 Format v3（`format_version = 3`，兼容升级 v1／v2 历史快照）LLM 配置文档与关系投影、配置修订号与变更历史、群聊／私聊参数覆盖（`scope_settings`）及群级牛牛文案模式（`niuniu_group_text`） |
| `config/managed/scheduled_messages.json` | 循环定时消息定义，由定时消息服务读写 |
| `data/config_runtime.db` | SQLite schema 1；保存控制任务的不可变执行输入快照、任务队列、已发布版本指针、加载状态与 Bot 心跳 |
| `data/llm.db` | 对话历史、长期记忆、会话身份、纪元事件及 Agent 执行记录（schema 7，含全局递增发布序号 `commit_seq`）；`agent_scopes.private_chat_active` 保存私聊活跃响应状态，`group_history_flags` 保存群聊历史查询的三态覆盖开关 |
| `data/niuniu.db` | 牛牛大作战玩家状态与操作流水 |
| `data/stickers.db`、`data/stickers/` | 表情包元数据、负库、三态作用域开关、Blob 引用租约表与三档文件（`originals/`、`previews/`、`thumbs/`） |
| `data/pending_scheduled_messages.json` | 一次性定时消息待办队列，由定时消息服务消费后更新 |

其余独立配置文件（如 `config/generation.toml`、`config/awakening.toml`、`config/tieba.toml`、`config/personas/` 等）保持各自的原文件格式（`config/tieba.toml` 缺失时回退读取环境变量）。聊天归档、日报与周期报告、消息统计、管理审计、后台登录会话、LLM 用量及 HTTP Trace 等数据均在 `data/` 下由各自领域模块独立建库维护。

配置修订号、版本备注与历史快照属于当前环境的本地管理元数据：导入导出或跨环境配置交换只传输可编辑的业务配置内容，目标环境继续按自身的修订序列、历史记录与发布流程演进。

渠道与模型的请求策略参数以及无关系查询需求的设置子域统一保存在 LLM 配置文档 JSON 及不可变发布快照中。`config.db` 内的 `provider_parameters`、`model_parameters` 与各设置关系投影表维持 schema 4 的固定列结构：列入 `DOCUMENT_ONLY_PARAMETERS`（`responses_system_prompt_placement`、`gemini_empty_response_recovery`、`gemini_empty_response_recovery_max_output_tokens`、`moderation_rejection_patterns`、`persona_few_shot`）与 `DOCUMENT_ONLY_SETTINGS`（`runtime` 中的 `claude_code_device_id`／`gemini_cli_install_id`／`group_max_concurrency`／`animated_media_collage_enabled`、`tools` 中的 `pinned_packs`／`max_main_tools`／`max_main_schema_tokens`、整段 `group_history`、整段 `stickers`、整段 `subagents`、整段 `member_profiles`、整段 `auto_dream` 及整段 `capability_packs`）的字段均直接随文档 JSON 持久化，无需变更 SQLite 表结构即可通过共享字段注册表参与校验、导入导出和层级继承解析。

## 配置读写入口

受管配置按职责通过三个领域入口访问：`ConfigService` 管理 LLM 配置草稿、修订历史与发布任务，`ScopeSettingsRepository` 管理群聊与私聊作用域的参数覆盖，`TextModeRepository` 管理群级游戏文案模式。Web Admin 路由、CLI 工具与业务运行时统一经由这些入口读写配置；各业务数据库初始化时只创建本领域的运行时数据表。

生效机制按配置类别区分：

- **LLM 配置文档**：保存操作只更新 `config.db` 中的草稿修订，需单独发起应用任务（或离线发布）后才切换运行版本。
- **作用域覆盖与游戏文案模式**：写入数据库后立即供后续请求读取（群聊历史查询开关写入 `data/llm.db` 的 `group_history_flags`，与 `scope_settings` 分库管理）。
- **私聊会话启停**：`private_chat_active` 独立于参数覆盖存储。用户在私聊中开始、结束或恢复会话时，活跃标志与会话历史变更在同一个 `data/llm.db` 事务中原子提交；管理员在 Web 后台暂停或恢复私聊响应只切换该活跃标志并保留历史上下文，重置私聊参数则只清除 `scope_settings` 中的覆盖项。

所有受管配置写入均受公共配置维护锁保护；`qqsync` 执行同步安装期间会锁定维护状态，此时并发配置写请求直接返回忙碌错误。

## 发布与执行

在线应用配置时，`ConfigService` 先在配置库固定当前草稿的历史快照，再将绑定该任务的不可变输入副本（`execution_snapshots`）与排队任务一并写入 `data/config_runtime.db`。任务创建后与后续草稿编辑完全隔离；若入队中途异常退出，配置库可能留下未投入执行的历史快照，客户端按原 `request_id` 重试即可命中幂等逻辑复用原任务。

运行中的 Bot 轮询 `data/config_runtime.db` 领取控制任务，校验任务租约与当前进程 `boot_id`，在同一个运行库写事务内推进发布指针与任务阶段，并在完成内存装载及 MCP 等组件切换后回报实际加载版本。`ConfigService` 聚合草稿修订、已发布修订与 Bot 实际加载修订对外暴露，HTTP 接口契约见 [LLM 配置后端接口](llm-configuration-api.md)。

当 Bot 处于停服状态时，部署工具可以在持有 **Bot 生命周期独占锁**（同时作为离线发布的停服证明）的前提下执行离线发布：校验本地配置文件、依赖资产、环境变量凭据及作用域引用全部合法后，直接写入不可变执行快照并推进发布指针，保留上次实际加载版本记录，同时使旧进程心跳与运行租约失效。待 Bot 下次启动时即可直接加载新发布的配置快照；若运行库中存在尚未结束的独立在线应用任务，离线发布会报告操作冲突并中止。

离线部署生成的发布快照与后台保留的独立编辑草稿可以持有不同修订号。每次分配新修订号时，系统始终取配置库内全部草稿、历史记录与执行快照最大编号的下一整数，防止后续草稿编辑复用已发布快照的版本身份。在线与离线发布的完整状态机见 [ADR-0023](adr/0023-online-and-offline-configuration-publication.md)。

## 原生服务控制

在非容器部署（如源码直接运行或 Windows `start.bat`）下，`bot.py` 与 `web_api.py` 的主入口共用 `configuration.process_supervisor` 进程监管器：父进程驻留前台保持终端与日志流，通过 `data/qqconf/services/` 下的私有请求与回执文件控制工作子进程；实际承载业务的生命周期独占锁由子进程持有。收到暂停指令时，父进程等待子进程完成清理并正常退出；收到恢复指令时派生新子进程；父进程自身退出时同步终止并清理子进程。容器部署则直接由 Docker Compose 管理容器生命周期。

`configuration.process_control` 依据受管服务记录与生命周期锁查询各服务状态，对外提供统一的暂停、恢复与停止控制接口。部署程序在进入停服维护前先记录各服务的原始运行状态，待配置安装完成并释放 Bot／Web 生命周期独占锁（停服证明）后，按原状态恢复应当运行的服务。

## 定时消息存储

`ScheduledMessageStore` 在读取时合并 `config/managed/scheduled_messages.json`（循环任务定义）与 `data/pending_scheduled_messages.json`（一次性待办任务），向调用方提供统一的任务列表与增删改查接口。到期消费一次性任务时仅更新 `data/` 下的待办文件。当管理员将任务在“循环”与“一次性”类型之间转换时，存储层保留原任务 ID，在同一把文件锁下先写入转换意图记录再依次更新两份 JSON 文件；若中途进程中断，下次访问存储时会自动补完未完成的转换。

## 部署与维护

`config/managed/` 是部署根目录下的共享持久化目录，容器编排在常规只读／单文件配置挂载之外将该目录同时读写挂载给 `quickquip` 与 `web-admin`，确保镜像或版本目录切换时保留配置数据库与循环任务定义。代码打包与远端发布上传均排除本地的 `config/managed/`。

配置备份命令会成对导出 `config.db` 与配套的 `.runtime.db` 备份文件；执行恢复时要求服务已停止且两份备份文件齐全，从而完整还原该环境的配置历史与发布指针状态。聊天、记忆、归档等业务数据库使用各自的数据备份流程。

执行存储结构迁移时必须先停止服务：若迁移尚未提交完成，回滚时直接整批还原迁移前备份；若迁移已完成且运行期间产生了新数据，回退工具会执行反向格式转换，保留期间新增的业务记录、配置变更、任务结果及已消费的一次性定时消息状态。

本地编辑工具 [`qqconf`](config-workspace.md) 通过独立工作副本管理可编辑配置：当根目录 `.env` 中 `QUICKQUIP_DEPLOY_LOCATION=cloud` 时写回真实配置，设为 `local` 时将合并结果输出到 `.config-staging/` 候选目录。远端同步工具 `qqsync` 负责安装候选目录或执行跨端单向同步，并在完成后恢复服务原有运行状态；若配置安装事务中途中断，Bot 与 Web 的标准启动入口会在启动阶段等待恢复完成后再加载配置。

## 同步事务与发布布局

`quickquip.config_sync` 将跨环境同步拆分为三个协作子模块：`session` 负责发送端会话协调、传输方向校验与目标服务状态记录；`installation` 负责接收端的维护锁持有、文件安装、完整性校验与异常回滚；`reconciliation` 负责按字段比对合并，并在更新共同基线时仅接纳两端一致的字段值。整个过程中发送端自身配置保持不变；从未发布的草稿向本地回流时，不会推进 `published` 通道的共同基线。捕获已发布快照以及在安装、恢复与校验阶段比对存储文档时，系统会先对历史快照执行 `upgrade_document()` 与 `restore_runtime_defaults()` 默认字段归一化（补全旧快照缺失的 `group_max_concurrency`、`capability_packs` 及渠道新增默认字段），避免跨版本新增默认字段导致误判内容漂移或恢复校验失败。

同步传输的逻辑快照涵盖 LLM 配置文档、作用域参数覆盖、游戏文案模式及受管文本配置文件。`config_sync.layout` 负责将逻辑名称映射到部署目录中的物理路径：在多版本目录（`releases/` + `current`）部署布局下，根目录 `.env`、`data/` 下的运行配置、`config/managed/` 以及运维通知密钥位于部署共享根，其余随版本演进的配置模板与静态资产位于目标 release 目录。`ConfigService` 支持显式指定 `data/` 目录路径，使候选版本校验能够结合共享根下的配置数据库与运行数据库一并检查。

接收端安装配置时，先在配置维护锁下保存目标内容与原始前像，并通过维护记录阻断外部并发写入：

- **纯 LLM 配置热应用**：接收端生成固定的部署快照交由在线任务应用，同时允许后台保留另一份独立的未发布编辑草稿。
- **停服全量安装**：接收端同时获取 Bot 与 Web 两把生命周期独占锁，完成静态资产与逻辑配置落盘后执行离线发布，最后释放锁并恢复服务启动。

无论采用纯 LLM 热应用还是停服全量安装，若安装或校验失败触发回滚，接收端均会在 Bot 与 Web 停服锁保护下按前像还原原有文件与作用域配置、取消本次未完成的热应用控制任务并离线发布原版本快照；历史配置快照、无关控制任务及各业务数据库均保持原样。

`qqsync` 将含配置内容的同步记录保存在宿主机独占目录 `.config-sync/`（权限 `0700`／`0600`）：发送端会话记录位于 `.config-sync/client.json`，接收端事务记录位于 `.config-sync/operations/`，跨端共同基线位于 `.config-sync/peers.json`，事务进入终态后会自动剥离涉密文件明文并保留 redacted 摘要元数据。容器与宿主机共享的 `data/config-sync/`（权限 `2770`）仅保存非涉密协调文件 `write.lock`、`maintenance.json` 与 `identity.json`。中断后重跑相同命令会直接读取持久化记录中的路由、目标快照与原服务状态继续收尾。生产部署脚本的分阶段钩子与独立 `qqsync` 命令共用同一套接收端安装实现：代码升级流程在构建新镜像前先暂存候选配置，停服完成离线发布与版本软链切换，待健康检查通过后最终确认同步事务。方向设计与恢复契约见 [ADR-0024](adr/0024-directional-configuration-deployment.md)。
