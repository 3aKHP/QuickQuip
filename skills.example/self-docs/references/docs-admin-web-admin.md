<!-- Generated from docs/admin/web-admin.md; do not edit -->

# Web Admin 管理后台

本文面向部署者和管理员，说明如何启动与访问 QuickQuip Web 管理后台（`/ops/`）、配置应用鉴权与 Nginx 反向代理，以及后台全部 33 个功能页面的用途与统计说明。

---

## 第一次打开后台

1. **设置后台密码并启动服务**：
   - 在项目根目录的 `.env` 中填写 `WEB_ADMIN_PASSWORD` 作为管理口令。
   - 按 [README 安装步骤](../../README.md#安装步骤)启动源码版后台，或按[云端部署指南](deployment.md)启动容器；如果是 Windows 懒人包，运行 `start.bat` 会同时启动后台和 Bot。
2. **在浏览器中访问后台**：
   - **本地运行**：直接在浏览器打开 `http://127.0.0.1:5104/ops/`。
   - **部署在远端服务器上**：请先按[服务器后台访问步骤](deployment.md#7-web-管理后台)在本地电脑建立 SSH 隧道（`ssh -N -L 5104:127.0.0.1:5104 user@server`），然后再用本地浏览器打开 `http://127.0.0.1:5104/ops/`。
3. **登录并开始配置**：
   - 在登录页输入第 1 步设置的 `WEB_ADMIN_PASSWORD`。
   - 进入后台概览页后，可从左侧导航栏进入 **“LLM 工坊 → LLM 配置”**，按[首次启用 LLM](llm-configuration.md#首次启用-llm)完成第一次群聊 AI 对话配置。

> **连接失败或改密码不生效怎么办？**
> - **浏览器打不开页面**：先检查后台进程或 `web-admin` 容器是否正在运行；如果是远端服务器部署，请同时检查本地的 SSH 隧道终端窗口是否保持开启。
> - **修改 `.env` 中的口令后未生效**：源码或 Windows 懒人包需重启后台进程；Docker 容器需按[环境变量更新步骤](deployment.md#日常维护)重新 `up -d` 创建 `web-admin` 服务，使新环境变量注入容器。

---

## 功能标签页全景指南（共 33 个页面）

Web Admin 左侧边栏按 **7 个工作域**组织全部 **33 个功能页面**（支持直接通过形如 `/ops/#/stats` 的深链接访问，自适应桌面/移动端屏幕尺寸，并支持亮色／暗色主题与低动态模式切换）。

### 一、 总览（3 页）

| 页面名称 | 功能与操作说明 |
|---|---|
| **1. 概览** | 汇总机器人运行状态、各工作域快捷入口与核心健康指标。 |
| **2. 消息统计** | 查看各群消息总数、活跃用户排行榜、以及触发频率最高的规则 Top 榜。 |
| **3. LLM 用量** | LLM Token 用量与成本统计看板（支持按**渠道 / 模型 / 功能模块 / 群聊 / 人格**五个维度交叉统计与筛选，展示模型定价状态与三项缓存命中指标）。 |

---

### 二、 群聊运营（5 页）

| 页面名称 | 功能与操作说明 |
|---|---|
| **4. 功能群组** | 集中管理每日总结、每日播报、群周报、群月报的目标群组（支持按群开关，以及点击“立即生成”手动触发）。 |
| **5. 群 LLM** | 按群（或私聊）覆盖设置渠道、模型、人格、触发前缀与上下文条数，选择思考档位（Reasoning Effort），切换本群的**群历史查询**、**归档已撤回消息可见**、**表情包三态开关**（总开关、群聊旁路自动采集、公共池继承）、**成员档案三态开关**（仅群聊：总开关、Archivist 自动维护）与**后台静默整理三态开关**（仅群聊，对应 `/llm dream`），并控制过程回复与最终长回复分段策略（分别对应群内 `/llm effort`、`/llm history`、`/llm recalled`、`/llm stickers`、`/llm profiles`、`/llm dream`、`/llm delivery` 等命令）。列表同时展示近期活跃群与已有自定义配置的会话。 |
| **6. 规则开关** | 按群启用或禁用任意聊天规则，页面上的 Toggle 开关切换后**实时生效**。 |
| **7. 唤醒管理** | 按群查看并编辑低频唤醒参数，切换 `awakening_*` 规则与“无聊唤醒（opt-in）”开关（注：兴趣话题由人格配置和规则开关控制）。 |
| **8. 定时消息** | 管理群聊定时消息（新建/编辑/启停/删除）。支持**固定文案**与 **LLM 任务**两种类型，以及**循环任务**（存于 `config/managed/scheduled_messages.json`）和**一次性任务**（存于 `data/pending_scheduled_messages.json`，触发后自动删除）。保存后经动作队列通知 Bot 进程重注册。表单提供两种模式：<br>• **简易模式**：选择频次（每天/每周/每月/仅一次）+ 时间/日期选择器自动组装 cron，群号直接从已知群列表勾选；<br>• **高级模式**：手动编写 5 段式 cron 表达式。<br>*(防呆保护：选择“仅一次”时，触发时间必须在未来；若手写固定月/日的 cron 在今年对应时刻已过，后端会直接拒绝创建，防止任务静默等到明年才触发。)* |

---

### 三、 LLM 工坊（8 页）

| 页面名称 | 功能与操作说明 |
|---|---|
| **9. LLM 配置** | 位于“LLM 工坊”下的核心工作台（`/ops/#/llm-config`，旧版模块深链及 `/ops/#/mcp-dashboard` 会自动重定向至对应模块）。包含**渠道与模型、对话与上下文（含动图多帧关键帧拼图开关，以及“上下文与记忆”下的成员档案全局配置与后台静默整理漏斗参数）、工具与技能（含 MCP 服务与状态、只读能力包委派与快捷联动、SubAgent 路由与 `archivist`／`auto_dream` 角色预算、主面工具与群历史查询、Skill 运行时、表情包子系统配置）、报告与路由、模型价格、发布与历史**六大模块，支持草稿保存、应用、版本备注、JSON 导入导出、历史快照恢复及排队任务取消（详见 [LLM 配置管理](llm-configuration.md)）。 |
| **10. 人格** | 在线新建、编辑或删除 `config/personas/*.toml` 人格配置文件（内置对 `_shared.toml` 共享基础文件的保护）。 |
| **11. Skill** | 在线管理技能包（`/ops/#/skills`）：查看状态与错误诊断、在线编辑文本资源、一键同步预置技能包，以及从本地 `.zip`、文件夹或 GitHub 仓库导入第三方 Skill（采用“先检查再确认”两阶段安装，覆盖前自动备份，含脚本的包会醒目提示审阅；详见 [Skill 管理指南](skills.md)）。 |
| **12. 成员档案** | 管理全局与各群成员身份与画像（`/ops/#/members`，持久化在 `data/member_profiles.db`，Bot 与后台自动同步生效）。页面按三个标签页组织：<br>• **档案库**：按全局或指定群生效视图搜索与筛选成员（区分群级隐藏墓碑与未绑定 QQ 条目）；在右侧详情抽屉中编辑标准名、简介、多 QQ 绑定、别名、个人事实与锁定等级，清晰标示群级继承／覆写状态与单字段恢复，支持整数版本乐观锁（`vN`）与事实来源追踪；<br>• **待建档发现**：结合 `data/stats.json` 发现尚未建档的活跃群友（默认发言 ≥ 5 条，忽略列表保存在浏览器本地），支持按需查看该群友最近未撤回发言（最多 10 条）并一键预填建档；<br>• **导入导出**：支持导出规范 YAML v2 或 v1 兼容格式，以及带 `512 KiB` 上限的 YAML v2／v1 差异预览（免 Sudo）与原子导入提交（支持 `merge` 合并或 `replace_scope` 整域替换，提交时强制 TOTP Sudo 确认）。高危写操作（正式导入提交、`special_account` 修改、全局域多 QQ／删档／全局管理员 QQ 映射变更及批量清空）受 TOTP Sudo 保护。 |
| **13. 群黑话词表** | 在线编辑全局与按群覆盖的群黑话词表文件（`/ops/#/llm-about`，维护 `llm_about/vocab.yaml` 及 `llm_about/<群号>/vocab.yaml` 中的 `部分黑话解析` 段；成员身份与档案统一在“成员档案”页维护）。保存后需在群内执行 `/llm reload`、在“运维诊断”页触发重载或重启 Bot 生效。 |
| **14. 长期记忆** | 切换**群聊**或**私聊**会话，浏览、搜索与编辑 LLM 长期记忆（标题、描述与 Markdown 正文，详见[长期记忆管理](memory.md)）；支持可视化选择、替换和删除条目中的群成员身份引用，并提供原始文本对照查看（详见[记录身份迁移与验收](record-identities.md)）。 |
| **15. 后台整理** | 管理各群后台静默整理（`/ops/#/auto-dream`，仅限纯数字群聊；页头提供直达“整理参数配置”与“模型与预算路由”的快捷入口）。页面按三个标签页组织：<br>• **群状态与触发**：展示各群生效开关、记忆／档案双域可写状态、归档游标与永久清空水位、归档库漂移标记、角色同步时间与今日定时配额，支持“试跑（Dry-Run）”与“立即整理”（可选 `rescan_tail` 重扫近期窗口），提交后自动跟踪异步动作与运行终态；<br>• **运行记录与 Diff 回滚**：分页筛选历史运行记录（含记忆、成员事实与自动新建成员统计），在右侧详情抽屉逐条审阅 `memory`、`member` 与 `member_fact` 前后快照 Diff、证据引用与跨库中断告警，并支持经 TOTP Sudo 确认的一键逆序无损回滚；<br>• **遗忘墓碑**：按群查看 90 天内未过期遗忘墓碑与永久清空水位 `cleared_before_archive_id`，支持单条移除或经 TOTP Sudo 清空本群全部墓碑。 |
| **16. 对话记录** | 按群浏览 LLM 对话历史（涵盖群聊、私聊与历史归档会话，支持关键词筛选和翻页；归档会话为只读浏览）。<br>• **异步安全删除机制**：在页面上删除群聊或私聊消息时，会通过任务队列交由 Bot 进程执行——点击**机器人回复行**仅删除该条 Turn 正文，点击**用户触发行**则会删除整轮关联对话。排队期间页面保留原消息，待收到 Bot 确认删除成功后自动刷新列表与计数（若前端等待超时，后台任务依然会继续执行，可稍后刷新查看）。 |

---

### 四、 内容流（5 页）

| 页面名称 | 功能与操作说明 |
|---|---|
| **17. 群聊总结** | 查阅或删除每日总结、群周报、群月报历史存档（顶部可切换日/周/月视图），并内置**“生成健康度”**看板与单篇报文的**“生成日志”**（统计规则见下一节）。 |
| **18. 名言语录** | 群语录管理（按群浏览、关键词搜索、删除）。发言人优先展示当前标准身份及 QQ 号，若成员改过名会同时附上收藏语录当时的原群名片；语录正文展示当前身份并提供原文查看。 |
| **19. 群词云** | 群聊词云生成与预览（支持切换 `today` / `week` / `month` / `year` 四个时间窗口、查看 Top 词频排行榜及下载词云图片）。 |
| **20. 表情包** | 公共池与各会话表情包库管理（`/ops/#/stickers`）：按作用域、状态（`active` / `uncertain` / `disabled`）、动静类型与关键词筛选并硬分页浏览（网格仅加载 `192×192` 静态缩略图，悬停动图时全局仅挂载单活原图，降低浏览器内存占用）；支持并发 2 逐张上传并可选投递 Bot 后台异步 VLM 打标、带版本乐观锁的元数据编辑、查看 VLM 关键帧拼图预览、将私有表情提升至全局公共池，以及浏览/移除旁路负库拦截记录。 |
| **21. 贴吧帖子** | 点击“贴吧配置”在线编辑 `config/tieba.toml`（含配置来源显示与各数值项范围校验，详见[贴吧采集配置](configuration.md#configtiebatoml--贴吧采集)）；查看 `data/tieba/pool.db` 中的本地帖子池与同步状态，按关键词搜索，查看图文详情，立即同步或实时抓取。 |

---

### 五、 观测诊断（7 页）

| 页面名称 | 功能与操作说明 |
|---|---|
| **22. 运维诊断** | 一站式运维诊断台：提供已发布 LLM 配置手动重载、MCP 服务手动重连、会话上下文清理、发送样本测试请求、文本规则回归测试、**探活 Provider**（通过 Bot 队列逐个测试，按需计费）以及查看 LLM 整体健康状态。 |
| **23. 纪元看板** | 会话上下文窗口（Epoch）演化分析看板：可视化查看会话窗口的消息条数、Token 占用及输入构成随时间的变化曲线；支持按**冷场重置、Token 触顶、行数限制、预算裁剪、历史修订、投影配置变更、记录清理、人格切换**等事件回看窗口是如何重建的。展示冻结历史段数、回放估算、轮次上下文构成、生效水位与冷场倒计时，点击曲线上任意时间点即可定格查看当时的快照。 |
| **24. LLM Trace** | 底层 HTTP 级调用追踪器：按每次 HTTP 尝试索引 QuickQuip 与上游 LLM Provider 之间的调用记录（列表与实时流仅展示脱敏元数据，点击查看完整请求／响应正文、切换采集开关或清空库在启用 TOTP 时需 Sudo 授权）。 |
| **25. 实时日志** | 实时流式查看当前运行日志、WebSocket 连接状态，并支持一键下载当前日志文件。 |
| **26. 日志归档** | 浏览、在线预览与下载历史轮转归档的日志文件。 |
| **27. 限流状态** | 实时限流状态观测看板（支持按 Scope 切换全局视图或按群视图，可开启 5 秒自动刷新）。 |
| **28. 调度器监控** | 只读监控节日问候、定时报告、定时消息等所有后台调度任务的计划、上次执行时间、下次执行时间、执行状态及报错（Bot 每 30 秒更新一次共享状态文件 `data/cron_jobs.json`，重启后可恢复上次执行结果；如需编辑定时消息请前往“群聊运营 → 定时消息”页）。 |

---

### 六、 游戏（2 页）

| 页面名称 | 功能与操作说明 |
|---|---|
| **29. 金币经济** | 金币经济系统面板（查看各群金币总量汇总、富豪榜 TOP 20、单用户账户查询、以及管理员手动调整余额并自动记入审计日志）。 |
| **30. 牛牛大作战** | 牛牛大作战游戏面板（提供自然榜、绝对值榜、长度榜、深度榜四种排行榜，支持单用户多维排名查询、操作记录追溯与群文案模式管理）。 |

---

### 七、 系统安全（3 页）

| 页面名称 | 功能与操作说明 |
|---|---|
| **31. 环境变量** | 位于侧边栏“系统安全 → 环境变量”（`/ops/#/environment`）：以只写方式（已有值永不回显）管理项目根目录 `.env`，支持新增、覆写、设置空值与删除变量，查看各变量的定义状态、消费功能及生效方式，并在通过 Sudo 会话（启用 TOTP 时）或管理员口令确认后落盘生效（详见[环境变量管理](environment.md)）。 |
| **32. TOML 配置** | 多文件 TOML 在线编辑器，支持编辑 `config/generation.toml`、`config/chat_rules.toml`、`config/games.toml`、`config/awakening.toml`、`config/niuniu_text.toml`、`config/niuniu_text_safe.toml`（其中 `awakening.toml` 与 `chat_rules.toml` 保存后会自动热重载，其余文件修改后需重启 Bot 生效）。 |
| **33. 审计日志** | Web Admin 后台变更审计日志（支持按操作类型、目标类型、操作人、日期范围等多条件组合过滤与分页查阅）。 |

> **关于敏感词过滤器（`sensitive_words.toml`）的特别说明**：
> 后台**没有**独立的敏感词编辑标签页。由于 `config/sensitive_words.toml` 属于高敏感部署资产，它只能在服务器本地文件系统中维护，**Web Admin 不提供其内容读取或在线编辑入口**（仅提供只读接口 `GET /ops/api/sensitive-filter/status` 供查询，且在“运维诊断”页的 LLM 健康检查中会汇总展示过滤器的加载状态与词表条数）。

---

## 保存后怎样确认结果？

后台不同页面的保存方式不同。改完后先看页面提示，再核对实际结果：

| 操作 | 下一步看什么 |
|---|---|
| 修改 LLM 配置 | 点击“保存草稿”后还需“应用到 Bot”，等待任务成功，确认 Bot 已加载目标版本。重启只加载已发布配置。 |
| 修改环境变量（`.env`） | 页面分别展示文件保存、进程快照与生效方式：“根 `.env` 修改已保存”表示文件已提交；已绑定渠道的 API Key 等热更新项等待运行进程同步快照（约 5 秒），标为“重启生效”的启动参数则需重启服务或重新创建容器（详见[环境变量管理](environment.md#生效方式)）。 |
| 立即生成报告、清理上下文、删除对话消息 | 这些操作需要 Bot 执行。查看任务状态；任务排队时先确认 Bot 正在运行。 |
| 修改成员档案（“成员档案”页） | 直接写入 `data/member_profiles.db`，Bot 与后台经只读观察后端自动感知最新修订，无需发布 LLM 配置或重启。 |
| 修改群黑话词表（“群黑话词表”页） | 保存 `llm_about/**/vocab.yaml` 后，在群内执行 `/llm reload`、在“运维诊断”页触发重载或重启 Bot 生效。 |
| 修改 Skill 文件 | 文件直接保存到技能目录，下一轮模型请求会重新扫描，无需重新发布 LLM 配置。 |
| 修改独立 TOML 文件 | 按“TOML 配置”页提示重载或重启；各文件的生效方式见上方功能表。 |

等待超时时，先查看原任务是否完成或失败，再决定是否重试。排队中的 LLM 配置任务可以取消；已经执行中的任务需要等待结果。通用动作可在“运维诊断 → 最近动作”查看，清空历史只清除已结束记录。

需要调整页面登录期限或部署 HTTPS 代理时，使用后文的环境变量和反向代理说明。会话存储、任务队列和轮询机制见[开发参考](../dev/web-admin.md)。

---

<a id="bot-执行动作队列web-与-bot-是如何跨进程协作的"></a>

## 核心观测面板的统计规则与隐私说明

为了帮助管理员准确解读看板数据，以下说明 **群聊总结、纪元看板、LLM 用量、运维诊断、LLM Trace** 五个深度观测页面的指标含义与记录范围：

### 1. “群聊总结”页：生成健康度与级联日志
- **生成健康度看板**：按任务链路汇总近 7 天 / 30 天内日报、简报和周/月报的调用次数、正文接受率、异常构成、总成本与平均耗时。
  - **发布受阻**：日报或周月报未通过发布安全检查，已停止自动补发。存档中仍可查看原有内容。
  - **成本统计范围**：一次报告生成如果触发了多模型路由级联（Cascade），可能会产生多次模型调用尝试；**总成本包含那些生成了正文但未通过校验而被丢弃的调用**（早期缺少正文接受结果标记的历史旧记录会归入“未知”类别）。
- **单篇报文的“生成日志”**：敏感词拦截、安全检查异常均计入未采纳尝试。同一模型重新生成时单独记录每次调用。点开任意一篇报告详情，可查看为了得到这篇报告所经历的完整级联跳数明细（每一跳的时间点、所用模型、耗时、Token 数、`finish_reason` 以及最终是采纳还是丢弃）。自 v1.15.3 起，每次报告生成均携带唯一 `run_id` 实现精确归因；更早的历史报文则按生成时间窗口自动推算关联。

### 2. “纪元看板”页：上下文窗口采样与构成拆解
- **采样去重**：主趋势图中，每一轮用户对话保留一个采样点（若同一轮对话内因工具调用产生了多次模型请求，按对话轮去重）。
- **窗口构成与信封分解**：
  - “窗口构成条”展示消息编号、角色和 Token 估算（具体聊天正文请前往“对话记录”页浏览）；窗口行数与 Token 数取自最近一次组装的历史快照，“回放估算”会单独统计工具调用历史的表达开销，而“生效水位线”已包含模型级参数覆盖。
  - “信封构成”按**时间、节日、参与成员、艾特档案、持久记忆、词表命中、角色百科、表情包**（以及兼容历史快照的**工具公告**）分段展示最近一封请求的轮次上下文 Token 分解（即使点击趋势图定格回看历史某个时间点，界面也会明确标注信封展示的是最近一封）。
- **重建标识**：每次发生纪元重建都会更新纪元标识（但发生历史修订时锚点可保持原位）；Bot 重启后的第一次请求会重新建立运行快照。

### 3. “LLM 用量”页：三项缓存指标的区别
在评估不同模型渠道的 Prompt Caching（提示词缓存）效果时，页面同时提供三项指标，建议**先看“字段覆盖”，再看“请求命中”与“缓存比例”**：
1. **字段覆盖（Coverage）**：成功调用中，上游 API 响应里**提供了缓存读取字段**的请求占比（如果上游返回了该字段且明确为 `0`，说明上游支持报告缓存但本次未命中；如果响应里根本没有该字段，则计入“未覆盖”）。
2. **请求命中（Hit Rate）**：成功调用中，**缓存读取 Token 数 > 0** 的请求占比。
3. **缓存 Token 比例（Token Ratio）**：所有缓存读取 Token 总数占总输入 Token 数的比例。

### 4. “运维诊断”页：探活 Provider 与样本请求机制
- **探活 Provider**：点击后会对当前**已发布配置中所有已启用的 Provider 的默认模型**分别提交探测任务。每个目标最多发送一次 `max_tokens=16` 的真实 API 请求（按渠道规则计费），专供管理员主动全量巡检（群内发送 `/llm reload` 仅探活当前会话实际生效的那一个 `provider/model`）。
- **防重发保护**：页面实时展示任务的排队与执行状态，并以 Bot 回报的最终结果为准。如果提交探测时网络响应丢失，页面会凭原任务请求标识继续查询进度，请先确认原任务是否已完成，再决定是否重新发起探测。
- **样本请求**：同样复用这套异步任务机制，执行完成后直接在页面展示模型回复正文、Token 用量、耗时及关联的脱敏 Trace 摘要；需要核对完整 HTTP 请求与响应正文时，可在卡片中按需加载（启用 TOTP 时需 Sudo 授权）。当全局 Trace 采集关闭时，样例请求不会写入 `data/llm_trace.db`，但诊断任务记录（含单独留存的提示词／回复正文，以及受 64 KiB 体积上限约束的内联脱敏 `trace_calls`）仍保存在 `data/config_runtime.db` 中并随操作历史滚动留存；默认接口响应剥离提示词并投影 Trace 摘要，通过 `?include_trace_details=true` 展开原始报文与提示词（启用 TOTP 时须处于 Sudo 态）。

### 5. “LLM Trace”页：协议重建、高敏警告与存储索引
- **分组与按需加载**：以**单次 HTTP 尝试**为一条基础记录，并将同一轮 Agent Tool Loop（工具调用循环）、故障切换（Fallback）和重试产生的多次 HTTP 请求自动归入同一个可视化分组（通过 `Agent Loop ID` 与组内序号关联）。主列表与实时流仅传输轻量元数据，只有当你点击某条记录时才会按需读取庞大的请求/响应正文与 Header。
- **流式（SSE）响应自动重建**：
  - **请求正文**：展示交给底层 HTTP 客户端的 UTF-8 JSON 序列化文本（支持在“格式化 JSON”与“传输原文”间一键切换）。
  - **普通非流式响应**：保留解析前的服务端原始 JSON 文本。
  - **流式（SSE）响应**：在完整消费完 SSE 事件流后，系统会按照 OpenAI、Claude、Gemini 或 OpenAI Responses 协议，自动将其**拼接重建为一份接近非流式结构的完整响应 JSON 对象**方便阅读，同时也允许管理员一键切换到原始的 SSE 传输文本视图。
- **最高权限隐私与体积警告**：
  - **正文与 Header 不做脱敏！** 该页面专为最高权限管理员排障设计，请求正文与 Header 中可能包含明文 API 凭证、完整系统提示词（System Prompt）和用户隐私对话；此外，当 MCP 工具返回的图片被发送给模型时，原始请求正文中还会包含重编码后的图片 Base64 字符串，导致单条记录体积显著增大。
  - **使用建议**：建议仅在排障期间开启 Trace 采集。所有记录保存在 `data/llm_trace.db` 中，**默认自动保留 14 天**。
- **历史 Trace**：旧 JSONL 记录不会导入当前调用列表，过期文件按同样的 14 天保留期清理。已有大库首次补建索引可能耗时，具体过程见[存储说明](../dev/web-admin.md#trace-历史清理与索引)。

---

<a id="鉴权结构"></a>
<a id="鉴权结构与安全机制"></a>

## 登录期限与访问保护

后台登录成功后，浏览器通过会话 Cookie 访问页面。会话随操作续期，但达到最大寿命后需要重新输入密码；两个期限由下表的环境变量控制。

同一 IP 在 60 秒内登录失败达到 5 次，会被临时封禁 300 秒。若多位管理员共用代理出口，限流计数可能共享，代理配置见下一节。公网使用 Nginx `auth_basic` 时，还需先通过外层认证，再登录 QuickQuip。

Cookie 使用 `HttpOnly`、`SameSite=Strict` 和 `/ops` 路径；HTTPS 部署还需正确设置 `Secure`。后台会检查写请求的来源。开发者需要了解接口、存储哈希和具体校验流程时，可查看[鉴权实现](../dev/web-admin.md#鉴权实现)。

## TOTP 二度鉴权（Sudo 会话）

Web Admin 支持基于 RFC 6238 的可选 TOTP 步进鉴权（默认处于未初始化兼容态，不改变已有登录与操作流程）。在宿主机启用 TOTP 后，普通浏览、聊天规则、人格与群聊运营操作维持普通会话零摩擦；高危操作与明文排障入口受**会话级固定窗口 Sudo 权限**保护（默认有效期 `120` 分钟，由 `WEB_ADMIN_SUDO_TTL_MINUTES` 控制，并受会话绝对寿命封顶）。

### 1. 受 Sudo 保护的高危操作范围

- **明文排障与 Trace 控制**：查看单条原始 HTTP Trace 正文与媒体附件、按需加载诊断样例的完整 HTTP 报文、开关全局 Trace 采集、清空 Trace 库、发送外部样本请求。
- **环境变量写入**：提交根目录 `.env` 变更与重试环境操作（启用 TOTP 时由 Sudo 会话直接授权，无需重复输入管理员口令）。
- **外部连接、凭据投递与进程执行**：修改 `settings.mcp`、变更渠道凭据投递与认证相关字段（`protocol`、`base_url`、`api_key_env`、`headers`、`fallback_urls`、`proxy`、`auth_method`、`client_fingerprint` 以及 `parameters`、`models`、`style_profiles` 中的内嵌 `${ENV}` 引用）或将其发布／探测、触发 LLM／MCP 运行时重载、增删改可执行脚本 Skill，以及修改 `config/generation.toml`。
- **成员档案高危变更**：正式提交 YAML 导入（非预览）、写入或修改 `special_account`、全局域多 QQ 绑定／删档／涉及全局管理员 QQ 的映射修改，以及整群／全局批量清空。
- **后台整理高危变更**：对单次后台整理运行记录执行一键逆序无损回滚，以及清空单个群的全部遗忘墓碑。

### 2. 登录与日常使用

- **可选第二输入框**：启用 TOTP 后，登录页会出现可选的 6 位 TOTP 验证码输入框。留空即以普通会话登录；填入有效动态码可一步解锁 Sudo；若口令正确但填写了错误的非空验证码，登录会直接拒绝且不下发会话 Cookie（前端保留已输入的口令，清空验证码框供重试或清空登录）。
- **按需提权与一键锁定**：在普通会话下触发受保护操作时，后台会弹出 TOTP 验证窗，通过后自动续跑刚才的请求。顶部状态条实时显示 Sudo 剩余时间，并支持随时点击“锁定”立即吊销 Sudo 权限并清空浏览器内存中已加载的 Trace 与诊断明文缓存。

### 3. 宿主机管理 CLI（`qqtotp`）

TOTP 的开关与元种子只能通过宿主机 CLI `qqtotp` 管理，Web Admin HTTP 接口对凭据配置严格只读。凭据保存在 `QUICKQUIP_WEB_ADMIN_STATE_DIR/auth_credentials.json`（权限 `0600`，Docker 模板下位于 `web-admin-state` 独占卷 `/var/lib/quickquip-web`）。

Docker 部署推荐直接在运行中的 `web-admin` 容器内执行（保持与运行进程一致的 UID/GID 与状态卷路径；默认容器名为 `quickquip-web-admin`，标准 Compose 与版本化发布布局均可通用；若自定义了容器名，可改为 `docker compose -f <compose文件路径> exec web-admin qqtotp ...`）：

```bash
# 只读查看四态状态、凭据路径、权限与代次（不创建任何文件，不输出密钥）
docker exec -it quickquip-web-admin qqtotp status

# 初始化并打印终端二维码，默认要求输入一次 6 位动态码确认后生效
docker exec -it quickquip-web-admin qqtotp init

# 轮换元种子（立即作废全部存量 Sudo 权限）
docker exec -it quickquip-web-admin qqtotp rotate

# 只读校验 6 位动态码与时钟偏移（排查宿主机 NTP 同步）
docker exec -it quickquip-web-admin qqtotp verify

# 显式停用 TOTP 并清空全部存量 Sudo 权限
docker exec -it quickquip-web-admin qqtotp disable
```

源码部署可直接在项目环境中运行 `qqtotp <subcommand>`（可用 `--state-dir` 指定状态目录，用 `-o json` 输出结构化 JSON）。若凭据文件在启用后异常，受保护路由会失败关闭返回 `503`，管理员可先执行 `qqtotp status` 核查具体原因并按情况恢复：

- **凭据文件缺失**：在宿主机执行 `qqtotp disable --yes`（显式停用）或 `qqtotp init --force`（重新初始化）。
- **凭据文件损坏或权限越界**：`qqtotp disable --yes` 会拒绝读取损坏/不可读凭据以防静默绕过；若仅为权限过宽，先修正为 `0600` 即可恢复；若文件已损坏，请先在宿主机状态卷中备份并移除损坏的 `auth_credentials.json`，再执行 `qqtotp disable --yes` 或 `qqtotp init --force`。

## 环境变量

Web Admin 的鉴权行为与环境变量面板开关由根目录 `.env`（或容器环境变量）中的以下参数控制：

```env
WEB_ADMIN_PASSWORD=change-this-admin-password
WEB_ADMIN_SESSION_TTL_HOURS=168
WEB_ADMIN_SESSION_MAX_AGE_HOURS=168
WEB_ADMIN_SUDO_TTL_MINUTES=120
WEB_ADMIN_STEP_UP_REQUIRED=false
WEB_ADMIN_COOKIE_SECURE=auto
QUICKQUIP_ENV_MANAGEMENT_ENABLED=false
```

| 环境变量 | 默认值 / 可选值 | 含义说明 |
|---|---|---|
| `WEB_ADMIN_PASSWORD` | （必填） | 应用层后台登录密码 |
| `WEB_ADMIN_SESSION_TTL_HOURS` | `168`（7 天） | 会话空闲滑动续期窗口（小时） |
| `WEB_ADMIN_SESSION_MAX_AGE_HOURS` | `168`（7 天） | 会话绝对寿命上限（小时），自创建起超过该时长必须重新登录 |
| `WEB_ADMIN_SUDO_TTL_MINUTES` | `120`（2 小时，范围 `1`–`10080`） | TOTP Sudo 固定有效窗口（分钟，不滑动续期，并受会话绝对寿命封顶；超范围或非法值均记录告警并回退默认 `120`；由宿主机管理，不可在 Web 环境变量页修改） |
| `WEB_ADMIN_STEP_UP_REQUIRED` | `false`（可选 `true` / `false`） | 强制要求已启用 TOTP；设为 `true` 时若凭据未初始化或异常，所有受保护高危入口均失败关闭返回 `503`（由宿主机管理，不可在 Web 环境变量页修改） |
| `WEB_ADMIN_COOKIE_SECURE` | `auto`（可选 `auto` / `true` / `false`） | 控制是否给 Cookie 打上 `Secure` 标记（仅允许通过 HTTPS 传输） |
| `WEB_ADMIN_UDS` | 空（未启用） | Unix Domain Socket 监听路径（如 `/run/quickquip-web/web.sock`）；生产模板默认启用 |
| `WEB_ADMIN_UDS_MODE` | `0660` | UDS 文件权限模式 |
| `WEB_ADMIN_ALLOWED_HOSTS` | `localhost, 127.0.0.1, [::1]`（任意端口） | 允许的 `Host` 列表（逗号分隔），用于防 DNS 重绑定与主机名校验；通过公网域名反代访问时须设置为 `<公网域名>,localhost,127.0.0.1,[::1]` |
| `WEB_ADMIN_TRUSTED_PROXIES` | 空 | 可信反向代理 IP／CIDR 列表（逗号分隔）；TCP 模式下仅在直连对端命中该列表时采信转发头，UDS 模式下用于跳过可信代理跳点 |
| `WEB_ADMIN_TRUST_PROXY_HEADERS` | `true`（仅 UDS 模式） | 是否在 Unix Domain Socket 模式下采信 `X-Forwarded-For`／`X-Forwarded-Proto` 转发头 |
| `QUICKQUIP_ENV_MANAGEMENT_ENABLED` | `false`（可选 `true` / `false`） | 是否启用后台“环境变量”页面与运行时凭据热更新（公开 Docker 模板已在服务环境中显式设为 `"true"`，详见[环境变量管理](environment.md#启用与升级)） |

> **启动与加载优先级**：`web_api.py` 启动时会自动读取根目录 `.env`（如果当前系统进程环境中已经存在同名环境变量，则进程环境变量优先）。源码安装需先在 `frontend/` 下构建前端产物，再从项目根目录运行 `python web_api.py`；修改上述启动参数后需重启进程或重新创建容器才能生效。

---

## 反向代理注意事项

如果你通过 Nginx + HTTPS 反向代理暴露 Web Admin，请同时核对主机名白名单、转发头、真实 IP 识别与限流配置：

- **公网域名白名单**：在根目录 `.env` 中显式设置 `WEB_ADMIN_ALLOWED_HOSTS=<公网域名>,localhost,127.0.0.1,[::1]`，否则后台会拒绝携带公网域名的 `Host` 请求头（默认仅放行 `localhost`、`127.0.0.1` 与 `[::1]` 的任意端口）。
- **TCP 反代可信代理列表**：若 Nginx 通过 TCP 回环端口转发到 Web Admin，须同时设置 `WEB_ADMIN_TRUSTED_PROXIES=127.0.0.1,::1`（或实际反代来源网段）；默认列表为空，TCP 模式会忽略未受信任对端的 `X-Forwarded-For` 与 `X-Forwarded-Proto`。

### 1. 推荐传递的 Nginx 代理头

```nginx
proxy_set_header X-Forwarded-Proto $scheme;
proxy_set_header Host $host;
proxy_set_header X-Forwarded-For $remote_addr;
proxy_set_header X-Forwarded-Host "";
```

生产模板 `prod.example/docker-compose.yml` 默认通过 Unix Domain Socket（`${QUICKQUIP_ROOT:-..}/run/web/web.sock`）暴露 Web Admin，对应 Nginx 转发配置与本地 SSH 隧道命令如下：

```nginx
location /ops/ {
    proxy_pass http://unix:/path/to/quickquip/run/web/web.sock:;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_set_header X-Forwarded-Host "";
}
```

```bash
ssh -N -L 127.0.0.1:5104:/path/to/quickquip/run/web/web.sock user@server
```

- **清空 `X-Forwarded-Host`**：确保服务端以代理显式转发的 `Host` 为校验依据，防止客户端传入伪造主机头。
- **传递 `X-Forwarded-Proto $scheme`**：使 `WEB_ADMIN_COOKIE_SECURE=auto` 正确识别外部 HTTPS 请求并下发 `Secure` Cookie（站点固定仅走 HTTPS 时也可直接设置 `WEB_ADMIN_COOKIE_SECURE=true`）。
- **用 `$remote_addr` 覆盖 `X-Forwarded-For`**：直接写入 Nginx 观测到的连接对端地址，避免 `$proxy_add_x_forwarded_for` 将客户端伪造头保留在链条中。

### 2. 代理头与客户端 IP 解析策略

后端默认采用失败关闭（fail-closed）的代理头解析规则，用于登录防爆破限流与审计日志：

- **TCP 模式**：仅当直连对端 IP 命中 `WEB_ADMIN_TRUSTED_PROXIES`（默认为空）时采信 `X-Forwarded-For`、`X-Real-IP` 与 `X-Forwarded-Proto`；未命中时直接使用归一化后的直连对端 IP。
- **UDS 模式**：Unix Socket 受文件系统权限保护，默认采信转发头（`WEB_ADMIN_TRUST_PROXY_HEADERS=true`），并按 `WEB_ADMIN_TRUSTED_PROXIES` 跳过可信代理跳点；如需关闭可在环境配置中设为 `false`。
- **严格校验 `X-Forwarded-For`**：收集全部 `X-Forwarded-For` 头并从右向左逐项做严格 IP 解析（将 IPv4 映射的 IPv6 归一化为 IPv4，拒绝任意非 IP 字符串与 IPv6 `%zone` 后缀），取最右侧第一个未命中 `WEB_ADMIN_TRUSTED_PROXIES` 的合法 IP；遇到非法项即停止解析并回退至直连对端 IP（UDS 模式回退为 `127.0.0.1`）。
- **`X-Real-IP` 兜底**：仅当未出现非法 `X-Forwarded-For` 且存在单一合法 `X-Real-IP` 头时使用该地址，否则回退至上述默认值。

### 3. 特殊网络拓扑注意（CDN 前置代理与无代理直连）

- **拓扑 A：Nginx 前面还存在 CDN 或公网负载均衡**：若未将 CDN／负载均衡回源网段加入 `WEB_ADMIN_TRUSTED_PROXIES`，解析结果会落在最外层代理的回源 IP，导致经由同一节点的管理员共享登录失败限流计数；请将登录限流配置在最外层公网代理上，或仅将受控代理网段写入 `WEB_ADMIN_TRUSTED_PROXIES`。
- **拓扑 B：无反向代理直接监听局域网／公网地址（如 `WEB_ADMIN_HOST=0.0.0.0`）**：保持 `WEB_ADMIN_TRUSTED_PROXIES` 为空时，后端忽略客户端伪造的转发头并直接使用 TCP 连接对端 IP；公网访问仍应通过本机监听加 SSH 隧道，或前置 HTTPS 反向代理。

### 4. 为外层 Nginx `auth_basic` 补充速率限制

Nginx 自带的 `auth_basic` 默认没有任何防爆破速率限制。如果你启用了 `auth_basic`，建议在 Nginx 配置中为 `/ops/` 路径加上 `limit_req` 限流：

```nginx
limit_req_zone $binary_remote_addr zone=quickquip_ops:10m rate=10r/m;

location /ops/ {
    limit_req zone=quickquip_ops burst=20 nodelay;
    auth_basic "quickquip";
    ...
}
```

---

环境变量的只写编辑、凭据轮换与加载状态见[环境变量管理](environment.md)。
