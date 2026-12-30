<!-- Generated from CHANGELOG.md; do not edit -->

# Changelog

本文件遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 规范；版本号按[项目版本约定](docs/dev/versioning.md)管理：三段式格式参考 SemVer，主题更新与系列内累积更新借鉴 Minecraft 风格，兼容性与升级要求以各版本发布说明为准。

## [Unreleased]

（暂无）

## [1.17.7] - 2026-12-30

本版为 **v1.17「分层工坊／能力编排更新」** 第七个累积维护版本（1.17 系列收官维护版），聚焦 **Web Admin 可选 TOTP 二度鉴权（会话级 Sudo）与 Trace 读侧安全摘要投影、MCP 与配置同步恢复边界加固，以及 WAL SQLite 跨 UID 写边界隔离与存储健康巡检**。

> [!NOTE]
> **从 `1.17.6` 升级至 `1.17.7` 无破坏性数据库 Schema 变更与 Compose／卷契约变更**，支持原地升级与无损回退（`web_admin_sessions.db` 为增量列与新增表，与 `1.17.6` 显式列读写双向兼容）。升级前后请关注以下三项提示：
>
> 1. **TOTP 步进鉴权默认处于未初始化兼容态（`uninitialized`）**：升级后既有口令登录与后台操作保持零摩擦不变；需要启用时在宿主机执行 `docker exec -it quickquip-web-admin qqtotp init`（或源码环境 `qqtotp init`）即可开启。参考 `prod.example/docker-compose.yml`，生产 Compose 建议为 `quickquip` 容器显式置空 `WEB_ADMIN_SUDO_TTL_MINUTES` 与 `WEB_ADMIN_STEP_UP_REQUIRED`，仅由 `web-admin` 读取。
> 2. **宿主机指标目录与预置 Skill 同步**：`scripts/ops/host_metrics_collector.py` 默认输出已迁至 `data/host_metrics/host_metrics.json`（`host-healthcheck` 兼容回退旧文件）；升级后建议通过 Web Admin 或 `python scripts/maintenance/sync_preset_skills.py --apply` 同步 `host-healthcheck` 与 `self-docs` 预置 Skill 副本，并清理旧 `data/host_metrics.json`。
> 3. **MCP 配置校验与执行字段收紧**：无论 MCP 总开关或单条服务是否启用，所有 MCP 条目的传输与执行相关字段（`command`、`cwd`、`url`、`image`、`docker_command`、`network`、`container_workdir`、`args`、`docker_args`、`mounts`、`env`、`headers`）均禁止控制字符（`NUL`／`\r`／`\n`），且 `env` 禁止非法键名与危险运行环境变量键（`PYTHONPATH`、`LD_PRELOAD`、`LD_LIBRARY_PATH`、`DYLD_INSERT_LIBRARIES`、`DYLD_LIBRARY_PATH`、`BASH_ENV`、`ENV`）；启用态下，`stdio`（`command`、`cwd`）与 `docker`（`image`、`docker_command`、`network`、`container_workdir`、`cwd`）执行字段不支持 `${ENV_VAR}` 展开，且禁止引用受保护管理环境变量。若升级前已发布配置包含上述旧写法，Bot 启动、只读渠道查询／已发布探测、备份恢复与失败 `qqsync` 回滚仅在运行态副本中按服务降级禁用或跳过异常条目（保留存储快照原样，不阻塞主服务与配置回滚）；如需保存新草稿、重新发布或继续执行 `qqsync` 同步，请先清理所有 MCP 条目（含已停用条目）中的受限 `env` 键与控制字符，并将启用服务的执行字段替换为字面量后重新发布。

### 新增

- **Web Admin 可选 TOTP 二度鉴权（会话级 Sudo）与宿主机 CLI（`qqtotp`）**：基于 RFC 6238 提供会话级固定窗口 Sudo 授权（默认 `120` 分钟，支持通过 `WEB_ADMIN_SUDO_TTL_MINUTES` 调整，另提供 `WEB_ADMIN_STEP_UP_REQUIRED` 强制策略开关，两者均纳入宿主机受保护环境变量）；凭据存放于 `QUICKQUIP_WEB_ADMIN_STATE_DIR/auth_credentials.json`（`0600`，Web HTTP 接口严格只读），支持未初始化／已停用／已启用／不可用四态失败关闭模型与防重放水位；新增宿主机命令行工具 `qqtotp`（`status`、`init`、`rotate`、`disable`、`verify`，内置纯 Python 终端二维码与 `-o text|json` 输出）。
- **Web Admin 前端 Sudo 交互、敏感缓存清理与截断诊断提示**：登录页在启用 TOTP 时提供可选验证码输入框（口令正确但验证码错误时保留口令并仅清空验证码框）；API 客户端支持并发 `403 sudo_required` 的 Single-Flight 合并弹窗与同会话单次原样重放、跨标签页会话与 Sudo 撤销同步，以及非 JSON 503 响应退避；顶部状态条实时显示 Sudo 剩余时间并支持一键锁定，锁定或过期时即时清空内存中的 Trace 与诊断明文缓存；环境变量页在启用 TOTP 时由 Sudo 会话直接确认；诊断样本卡片对超出内联预算的截断 Trace 显示明确截断状态，并在全局 Trace 已持久化时提供按条受控读取入口。
- **归档写降级可观测性与存储健康巡检**：`ChatArchive` 统计写入与撤回写入失败次数、连续失败次数与最近错误，并在状态变化或恢复时原子落盘 `data/chat_archive_status.json`，Web Admin 新增 `GET /ops/api/diagnostics/chat-archive` 诊断端点；`scripts/ops/check_bot.sh` 新增 `storage` 子命令（纯元数据与文件头只读检查 WAL 模式、目录／主库／侧车写权限、跨 UID 侧车、WAL 父目录写位风险、归档运行状态与带时区解析的近期只读日志报错，目录不可访问或无库可查时返回 `UNKNOWN` 以保留既有告警），`scripts/ops/cron_check_bot.sh` 联动去重告警与自动消警。

### 安全

- **Trace 读侧白名单摘要投影与高危操作 Sudo 门禁**：Trace 列表、SSE 实时流与默认诊断操作响应统一经读侧白名单投影剥离 URL 查询参数、认证 Header、请求／响应正文与上游错误正文片段；原始 Trace 详情与附件下载、按需加载诊断完整 HTTP 报文（`?include_trace_details=true`）、全局 Trace 开关与清空、样本请求、环境变量修改与重试、`settings.mcp` 及渠道凭据投递字段变更／发布／草稿探测、LLM／MCP 运行时重载、可执行脚本 Skill 变更以及 `config/generation.toml` 写入在启用 TOTP 时均要求实时 Sudo 授权。关闭全局 Trace 时，已发布样例请求不写入 `data/llm_trace.db`，但诊断任务记录（含单独留存的提示词／回复正文及受 64 KiB 体积上限约束的内联脱敏 `trace_calls`）仍随操作历史保存在 `data/config_runtime.db` 中；默认 API 响应剥离提示词并仅返回摘要投影，启用 TOTP 时仅在 Sudo 态通过 `?include_trace_details=true` 展开原始报文与提示词。
- **MCP 传输字段校验、展开收口与配置同步恢复边界加固**：补齐 `MCPServerConfig` 按传输模式（`stdio`／`docker`／`http`）的真实字段校验，对全部条目（含已停用条目）无条件拦截传输与执行相关字段中的控制字符（`NUL`／`\r`／`\n`）、非法 `env` 键名与危险运行环境变量键（如 `PYTHONPATH`、`LD_PRELOAD` 等），对启用条目拦截非法 Docker 参数、受保护管理环境变量引用及活跃执行字段（含 `stdio` 与 `docker` 的 `cwd`）的 `${ENV_VAR}` 展开，并为升级前已发布的不合规 MCP 条目提供运行态按服务降级启动兼容（存储快照保持原样）；加固 `config_sync` `Compose` 恢复元数据（`helper_image` 64 位 `sha256` 校验与 `--pull=never`、`helper_pythonpath` 严格绝对路径校验、`helper_mounts` 与 `target_project` 校验）与远端宿主机 `realpath` 路径核验。

### 修复

- **修复宿主机只读访问引发 WAL SQLite 跨 UID 侧车滞留与归档写降级盲区（#479）**：将 `scripts/ops/host_metrics_collector.py` 默认输出迁移至独立的宿主机属主子目录 `data/host_metrics/host_metrics.json` 并逐级执行 `O_NOFOLLOW` 目录遍历校验，`remote-deploy-v4.sh` 自动准备该目录并在非 root 容器模式下收紧 `data/` 与 `config/managed/` 的 `go-w` 权限（部署失败回滚时恢复变更前目录权限）；`environment/policy.py` 跨 UID 读取配置库时改用无侧车一致性快照拷贝；同步补齐 `docs/admin/deployment.md` 的容器内安全只读查库与 SQLite Backup API 离线快照规范。
- **修复幂等配置发布重试覆盖已清空版本备注**：`ConfigService._enqueue()` 在当前进程内以按版本单槽有界状态追踪后置写备注瞬时失败的待补写记录，仅接受匹配原请求与原备注的幂等重试补写，并在显式备注修改或同版本后续发布提交后自动失效，避免管理员手动修改或清空的版本备注被历史 `request_id` 乱序重试覆盖。

### 预置 Skill 变动

`host-healthcheck` 更新指标采集读取路径（优先 `data/host_metrics/host_metrics.json` 并兼容回退旧文件）；`self-docs` 同步 `ROADMAP.md`、`CHANGELOG.md`、`docs/admin/configuration.md`、`docs/admin/deployment.md`、`docs/admin/environment.md`、`docs/admin/mcp-servers.md`、`docs/admin/web-admin.md`、`docs/dev/branching.md`、`docs/dev/web-admin.md`、`docs/dev/workflow.md`、`scripts/deploy/README.md` 与 `scripts/ops/README.md` 快照及索引。已安装副本可通过 Web Admin 或 `python scripts/maintenance/sync_preset_skills.py` 检查，再加 `--apply` 更新；操作见 [Skill 管理](docs/admin/skills.md)。

## [1.17.6] - 2026-12-26

本版为 **v1.17「分层工坊／能力编排更新」** 第六个累积维护版本（紧急修复），修复 `1.17.5` 引入 `egress-proxy` 服务后，服务端发布事务脚本在 Docker Compose v2 环境下误取镜像导致升级中断的问题。

> [!NOTE]
> **从 `1.17.5` 升级至 `1.17.6` 无数据库 Schema 变更与 Compose／卷契约变更**，支持原地升级与无损回退；直接从 `1.17.4` 升级的部署请一并遵循下方 `1.17.5` 升级说明。

### 修复

- **修复多服务 Compose 下服务端部署脚本按服务解析镜像错误**：`scripts/deploy/server/remote-deploy-v4.sh` 改为从 `docker compose config --format json` 按服务名精确读取 `services.<name>.image`（替换原先依赖 `config --images <service> | head -n 1` 的做法），避免在存在 `egress-proxy` 等按字母序靠前的侧车服务时将 `egress-proxy` 镜像误用于 `config_sync`、`rpc preserve` 与临时套接字卷清理等一次性维护容器；同时在 `initialize_configuration()` 拷贝存量配置后同步归还候选版本 `config/` 与 `llm_about/` 的非 root 运行态属主。

### 预置 Skill 变动

`self-docs` 同步 `CHANGELOG.md` 快照及索引。已安装副本可通过 Web Admin 或 `python scripts/maintenance/sync_preset_skills.py` 检查，再加 `--apply` 更新；操作见 [Skill 管理](docs/admin/skills.md)。

## [1.17.5] - 2026-12-26

本版为 **v1.17「分层工坊／能力编排更新」** 第五个累积维护版本，聚焦 **非 root 容器底座与独立命名卷隔离、Web Admin Unix Socket 与反代头／Host 白名单加固、生产级容器出站代理（Egress Proxy）、`env-agent`／`config_sync`／宿主机脚本边界收口、CI 与发行供应链固定，以及引用纯文字转发占位修复**。

> [!IMPORTANT]
> **从 `1.17.4` 升级至 `1.17.5` 包含 Docker 容器用户、命名卷、网络隔离与 Web Admin 访问边界升级；升级前请先停服并备份 `.env`、`config/`、`data/`、Compose 文件及宿主机反代配置。** Windows 懒人包与本地源码部署保持原有目录与 TCP 监听兼容，仅需留意下方第 3 项的 Host 白名单与反代头说明。
>
> 1. **容器切换为非 root 用户（`10001:10001`）并移除内置 Docker CLI**：`Dockerfile` 与 `docker/Dockerfile.prod` 以 `USER quickquip`（默认 `10001:10001`，可通过 `QUICKQUIP_APP_UID`／`QUICKQUIP_APP_GID` 覆写）运行并启用 `cap_drop: [ALL]`、`no-new-privileges:true` 与 `stop_grace_period: 35s`。升级存量 Docker 部署前须执行一次目录属主与共享协调目录权限对齐（`mkdir -p data data/config-sync data/environment config/managed llm_about skills run/web && sudo chown -R 10001:10001 data config config/managed llm_about skills run/web && sudo chmod 2770 data/config-sync data/environment`），并在手动升级启动 `1.17.5` 前移除／重建旧版 root 属主的临时套接字卷（`environment-control`、`environment-write`，仅保存临时 `.sock` 文件不含持久化数据）；`env-agent` 则以宿主机 `.env` 属主与共享应用组（默认 `1000:10001`）配合 `network_mode: none` 运行。
> 2. **独立私有卷与宿主机 `.config-sync/` 隔离**：Compose 模板新增 `web-admin-state`（`QUICKQUIP_WEB_ADMIN_STATE_DIR=/var/lib/quickquip-web`，隔离 `web_admin_sessions.db`、`audit.db`、`tmp/skill-import` 与 `0o600` HMAC 会话密钥；首次启动自动从旧 `data/audit.db` 只读迁移审计日志）与 `env-agent-state`（`QUICKQUIP_ENV_STATE_DIR=/var/lib/quickquip-env-agent`）；`qqsync` 同步日志迁至宿主机 `.config-sync/`（已加入 `.gitignore`／`.dockerignore`）并在终态自动剥离涉密文件明文。升级后既有 Web Admin 登录会话需重新登录一次。
> 3. **Web Admin Unix Socket、Host 白名单与可信反代头**：
>    - `prod.example/docker-compose.yml` 默认将 `web-admin` 切换为 Unix Socket（`WEB_ADMIN_UDS=/run/quickquip-web/web.sock`），宿主机 Nginx 改配 `proxy_pass http://unix:<root>/run/web/web.sock:;` 并添加 `proxy_set_header X-Forwarded-Host "";`，本地排障可使用 `ssh -N -L 127.0.0.1:5104:<root>/run/web/web.sock <host>`；`docker-compose.example.yml`、Windows 懒人包与本地源码继续默认 TCP 回环监听。
>    - 新增 `WEB_ADMIN_ALLOWED_HOSTS` 防 DNS 重绑定中间件，未配置时默认仅放行 `localhost`、`127.0.0.1` 与 `[::1]`（任意端口）；通过公网域名反代访问的部署须显式配置 `WEB_ADMIN_ALLOWED_HOSTS=<域名>,localhost,127.0.0.1,[::1]`。使用 TCP 反代时须配置 `WEB_ADMIN_TRUSTED_PROXIES`（如 `127.0.0.1,::1`）才会采信 `X-Forwarded-For`／`X-Forwarded-Proto`。
> 4. **内部隔离网络与 Egress Proxy Sidecar**：Compose 模板将业务容器收敛至 `app-internal`（`internal: true`），所有外网 HTTP／HTTPS、MCP 与贴吧 Playwright 出站经只读非 root `egress-proxy` sidecar 转发并在 DNS 解析后拦截私网、环回、CGNAT、云元数据与 IPv6 过渡段。如需访问部署在同一宿主或外部网络上的 SearXNG、内部 API 或 MCP 端点，须在 `egress-proxy` 显式配置 `EGRESS_ALLOW_INTERNAL_TARGETS`（逗号分隔 `host:port`）；OneBot 协议端可通过独立 `--internal` 共享网络与 `quickquip` 互通。源码构建时需同步构建 `quickquip` 与 `egress-proxy`。
> 5. **回退说明**：本版不引入不兼容的数据库 Schema 变更；如需回退至 `1.17.4`，恢复升级前备份的 Compose 文件与反代配置、切回 `1.17.4` 镜像即可（`data/audit.db` 旧库在迁移时原样保留）。

### 安全

- **非 root 容器底座、生产级 Egress Proxy Sidecar 与供应链固定**：应用镜像（`Dockerfile` 与 `docker/Dockerfile.prod`）移除内置 Docker CLI 并切换至非 root 用户 `quickquip`（`10001:10001`，镜像内预建 `2770` 命名卷目标目录），构建期 `setuptools`／`wheel` 按 SHA-256 哈希校验并在安装后卸载、清理生产镜像残留 `/etc/pip.conf`；Compose 模板全面启用 `cap_drop: [ALL]`、`no-new-privileges:true`、`stop_grace_period: 35s`、`pids_limit` 与日志轮转、`env-agent` 断网（`network_mode: none`）与双套接字健康检查、Bot 环境显式置空 `WEB_ADMIN_PASSWORD`、构建参数与 `.env` 脱钩，并新增 Alpine + Squid 6 非 root 只读 `egress-proxy` sidecar（内置云元数据前置阻断、`dst -n` 字面量 IPv4 防 DNS 重绑定及全量私网／过渡段 ACL）与 `internal: true` 内部网；应用层为 `http_client`、SearXNG、MCP HTTP／SSE（含 `ModernHttpSession`）与贴吧 Playwright 补齐显式 `QUICKQUIP_EGRESS_PROXY` 代理分支（未配置时保持直连与本地 DNS 钉选）；全仓 GitHub Actions 锁定至 40 位提交 SHA 并补齐最小权限、Windows 懒人包 SHA-256 校验与发行产物完整性核验，加固 `mcp-example.Dockerfile.example` 并修正 `searxng` 只读配置挂载。
- **Web Admin Unix Socket、独占状态卷与反代头／Host 加固**：新增 Unix Domain Socket 监听（`WEB_ADMIN_UDS`／`WEB_ADMIN_UDS_MODE`，在受限 `umask` 下预绑定并在优雅 `SIGTERM` 时清理套接字）与独占状态目录（`QUICKQUIP_WEB_ADMIN_STATE_DIR`），将会话库、审计库、Skill 导入暂存目录与自动生成的 `0o600` HMAC-SHA256 会话签名密钥与 Bot 共享 `data/` 隔离（`AuditLogger` 补齐首次迁移锁、WAL 与异常隔离）；新增 `WEB_ADMIN_ALLOWED_HOSTS` 中间件防范 DNS 重绑定、禁用 Uvicorn 默认反代头改写并收紧 `X-Forwarded-For`（多头右向严格 IP 校验、拦截 IPv6 `%zone` 与 UDS 空客户端兼容）、`X-Forwarded-Proto` 与 `Host` 校验，修正 `/ops` 无斜杠相对重定向，并为 `/ops/api/*` 补充 `Cache-Control: no-store` 与会话密钥／审计迁移／UDS umask 并发锁。
- **`env-agent`、配置同步与宿主机脚本边界加固**：`env-agent` 新增独立状态目录（`QUICKQUIP_ENV_STATE_DIR`）、`candidate_sha256` 恢复核验、边界符号链接拦截、跨 UID `0660` 套接字模式与服务端危险构建／执行环境变量黑名单（后台面板同步标示只读），并在只读套接字边界强制剥离管理密钥；`config_sync` 将含 `.env`／`prod/sendkey.env` 的同步日志迁出容器共享卷至宿主机独占 `.config-sync/`（终态自动剥离密文并保持 `verify()`／`recovered()` 幂等）、端到端校验目标摘要、`Native._relaunch()` 改用受信任固定入口命令、一次性辅助容器启用 `--network none` 与双域属主归还（`restore_runtime_tree()`）；运维与部署脚本废除 `source prod/sendkey.env` 改用引号感知纯数据解析、`check_bot.sh` 改为容器零令牌探活加宿主机直连 OneBot HTTP API、`cron_check_bot.sh` 消除命令行参数凭据与 `/tmp` 固定标记、`deploy-state.py` 与 `host_metrics_collector.py` 改用 `O_NOFOLLOW` 目录描述符遍历防符号链接 TOCTOU，并在 `remote-deploy-v4.sh` 中前置停服、解除可写配置跨版本硬链接、兼容 `WEB_ADMIN_UDS` 探活与 `egress-proxy` 启停。

### 修复

- **修复引用纯文字合并转发无正文时的输入占位**：修复引用或转发纯文字合并转发消息且未输入额外文字时，模型输入末尾被误标为 `[图片消息]` 导致模型误判缺图的问题；无当前消息图片的空正文发言现在按实际载荷使用准确的引用／转发占位。

### 预置 Skill 变动

`self-docs` 同步 `docs/admin/deployment.md`、`docs/admin/web-admin.md`、`docs/admin/configuration.md`、`docs/admin/environment.md`、`docs/admin/onebot-adapters.md`、`docs/admin/config-sync.md`、`docs/admin/skills.md`、`docs/dev/llm-module.md`、`docs/dev/configuration-storage.md`、`docs/dev/web-admin.md`、`docs/dev/architecture.md`、`prod.example/README.md` 与 `CHANGELOG.md` 快照及索引。已安装副本可通过 Web Admin 或 `python scripts/maintenance/sync_preset_skills.py` 检查，再加 `--apply` 更新；操作见 [Skill 管理](docs/admin/skills.md)。

## [1.17.4] - 2026-12-26

本版为 **v1.17「分层工坊／能力编排更新」** 第四个累积维护版本，聚焦 **多进程 SQLite 与受管 JSON 并发一致性、配置热更新与优雅停机稳定性、`qqsync`／`env-agent`／Bot 三进程死锁根治、MCP／合并转发／定向搜索／贴吧 Playwright 运行态抗阻塞加固，以及 LLM 撤回清理、21 点边界、前端计费配置与 `/pin` 外观修饰符修复**。

> [!NOTE]
> **从 `1.17.3` 升级至 `1.17.4` 无 Docker Compose／卷契约变更**，支持原地升级与无损回退（`data/web_admin_actions.db` 增量列带默认值且与 `1.17.3` 显式列读写兼容，SQLite WAL 模式双向兼容）。升级前后请关注以下两项行为变更：
>
> 1. **Web Admin 贴吧随机预览接口改为 `POST`**：`/ops/api/tieba/peek` 由 `GET` 调整为 `POST`（内置前端已同步更新），若外部自动化脚本直接调用该接口需同步调整请求方法。
> 2. **配置同步涉密文件权限校验**：`qqsync` 与配置快照校验拒绝任意文件的其他用户写权限（`mode & 0o002`）以及 `.env`／`prod/sendkey.env` 的组写、他写与执行位（`mode & 0o133`，继续兼容存量 `0o600`／`0o640`／`0o644` 读权限）；部署暂存阶段的 `.env` 统一以 `0o600` 原子落盘。

### 变更

- **`/pin` 与 `/unpin` 自动剥离 Emoji 纯外观修饰符**：群消息贴表情命令 `/pin` 与 `/unpin` 自动剥离单个 Emoji 的肤色、性别、向右朝向、变体选择符及首尾零宽空白，将其归一为默认基础 Emoji 码点；语义合成类组合表情（如 `😮‍💨`、`❤️‍🔥`、`👨‍👩‍👧`）、国旗与键帽序列继续保持拒绝。

### 修复

- **多进程 SQLite、受管 JSON 与跨进程状态同步加固**：提取共享原子持久化（`quickquip.common.fs_durability`，唯一临时文件、`fsync` 与替换前 POSIX `fchmod`）及 SQLite WAL／扩展忙码重试／冷却恢复工具（`quickquip.common.sqlite_utils`）；将 `GroupRuleSwitch`、`OptInGroupSet` 与 `ScheduledMessageStore` 写路径统一纳入 `configuration_write()` 与域级 `FileLock` 锁序并补齐 `ConfigurationBusy`（HTTP `409` 与群聊提示）处理；将生命周期自动保存、状态同步与定时任务状态同步迁移为异步事件循环任务并按文件元数据变更跨进程重载；Web Admin 复用进程级 `LLMStore` 单例并按 `PRAGMA schema_version` 按需建表，统一 `WebAdminSessionStore`（含 60 秒活跃写节流与定期清理）、`GroupQuoteStore`（移除跨线程共享连接）、`GameEconomyStore`／`NiuNiuStore`（新增单事务原子调整）及摘要／周月报／离线消息存储的 WAL、写事务与可恢复退避。
- **Web Admin 动作队列围栏、配置工作协程隔离与有界停机排空**：`WebAdminActionQueue` 补齐 `claim_token`、`expires_at` 与 `boot_id` 围栏、队列上限（HTTP `429`，内部重载信号合并放行）、损坏载荷单行隔离与启动期旧实例残留回收；Bot 停机先执行状态持久化再分阶段执行有界租约排空与无条件有界 MCP／连接关闭（收紧 `StdioTransport` `SIGTERM`/`SIGKILL` 窗口并修正 `JsonRpcSession`/`SseTransport`/`MCPClientManager` 取消传播）；`ConfigRuntimeWorker` 将阻塞锁与数据库操作移出事件循环并采用事件循环只读快照与发布后取消围栏，消除发布后回滚脑裂；`ConfigTaskQueue` 优先调度 `apply`、限制待执行 `probe` 上限与内联 Trace 体积、裁剪过期任务与无引用快照，`ConfigExecutionStore` 补齐 WAL、`fsync` 与错误映射。
- **打破三进程启动死锁并加固 `env-agent`、`config_sync` 与部署回滚**：`Installation.verify()` 与 `recovered()` 在等待 `wait_loaded()` 前释放 `write.lock` 并在重入时复核阶段与修订连续性，`env-agent` 将只读握手与心跳从全局 `write.lock` 解耦（仅在需写入 `.env` 且非维护态时严格升级锁序），`Compose.restore()` 先拉起并等待 `env-agent` 就绪；修复 `env-agent` SQLite 连接泄漏、空响应 EOF／畸形 JSON 处理、Unix 套接字绑定 `umask` 竞态与并发连接上限，容忍存量畸形或冲突 `.env` 启动绑定，并在客户端对 `ack` 环境变量按 `HOT`/`STARTUP` 优先级清洗截断以兼容 Windows 与大环境宿主；修复 `render_yaml()` 块映射／块标量／空标量偏移与序列首键删除、补齐 `config_sync` 远端命令失败恢复、`verify()` 规范化文档比对、部署恢复锁与原子文件权限落盘，并修复 `remote-deploy-v4.sh` 回滚停服标志及版本清理 NUL 安全边界。
- **MCP、合并转发、定向搜索与贴吧 Playwright 抗阻塞加固**：将 MCP `docker pull` 移出 `_mcp_lock` 并增加 120 秒超时、64 KiB 有界流读取与子进程清理；修复 MCP `tools/list` 遇到 `nextCursor: null` 或循环游标的死循环与空工具名问题；修复 Docker MCP `--env-file` 启动期过早删除竞态、参数定位与换行校验，并补齐标准输出缓冲上限与分块 `stderr` 读取；将合并转发展开后置到触发、规则开关、概率与限流通过之后（保留私聊纯转发本地触发检测）并对 `get_forward_msg` 施加深度／节点／调用次数／图片上限与缓存去重；重构 `select_directed_output()` 消除二次方 CPU 阻塞并卸载至工作线程执行；为贴吧 Playwright 启用 `--disable-dev-shm-usage`、全局爬取超时、嵌套有界浏览器关闭与 `FileLock` 释放、分页轮换与非百度资源拦截，修复挑战页识别、空字段转 `"None"`、取消任务状态重置及随机预览校验与并发锁。
- **LLM 撤回清理、工具调用 ID、21 点与前端计费面板修复**：收紧 `environment_references()` 仅采集供应商顶层字符串 `api_key_env` 并在配置工作协程隔离异常草稿；`delete_turn_by_message_row()` 按整条 Loop 清理非公开工具与思考证据，阻断已关闭或已撤回 Loop 的延迟工具与后续轮次写回并在加载与投影层兜底保护存量库与 Claude 回放；按位置与对象标识追踪多工具 `provider_call_id` 并避开同批次合成 ID 碰撞；修复 21 点单副牌耗尽重洗、等待期超时退还赌注、派奖前异常退还、扣款返回值校验、庄家爆牌时 Natural 21 3:2 赔付及人数上限校验；修复前端 `ProvidersPanel` 在未保存供应商 ID 前缀冲突或重名删除时误改其他供应商计费行的问题。

### 预置 Skill 变动

`self-docs` 同步 `docs/user/group-commands.md` 与 `CHANGELOG.md` 快照及索引。已安装副本可通过 Web Admin 或 `python scripts/maintenance/sync_preset_skills.py` 检查，再加 `--apply` 更新；操作见 [Skill 管理](docs/admin/skills.md)。

## [1.17.3] - 2026-12-25

本版为 **v1.17「分层工坊／能力编排更新」** 第三个累积维护版本，聚焦 **应用层统一安全出站客户端与线程安全图像防线、定时任务与群记忆粘滞位权限模型、基于真 XML 解析器的 SVG 清洗器、已撤回消息群级可见性开关、Web Admin Skill 导入与会话／请求体安全加固，以及群消息贴表情命令**。

> [!NOTE]
> **从 `1.17.2` 升级至 `1.17.3` 无 Docker Compose／卷契约变更**，支持原地升级。默认配置下（`settings.group_history.recalled_visible_to_llm` 保持默认 `true` 且仅在 `data/llm.db` 按群覆盖时）可无损回退至 `1.17.2`（`data/llm.db` 与 `data/web_admin_sessions.db` 的增量列与新表均带默认值且兼容 `1.17.2` 显式列读写）。升级前后请关注以下四项变化：
>
> 1. **Web Admin 会话密码指纹绑定**：`data/web_admin_sessions.db` 新增密码指纹绑定，升级后存量未绑定指纹的旧会话会按失效处理，已打开的后台页面需重新登录一次；此后修改 `WEB_ADMIN_PASSWORD` 会立即使全部既有 HTTP 与 SSE 会话失效。
> 2. **已发布 LLM 渠道 URL 校验收紧与配置回退条件**：已保存／已发布 LLM 配置的 `providers[].base_url` 与 `fallback_urls` 禁止包含查询参数（`?`）或片段（`#`），`proxy` 与 `mcp.servers[].url` 强制校验允许协议并阻断云元数据地址，升级前请清理存量不合规地址。若在 `1.17.3` 将全局 `settings.group_history.recalled_visible_to_llm` 显式设为 `false` 并保存／应用，回退至 `1.17.2` 前须先改回 `true`（或从升级前备份恢复 `config/managed/config.db` 与 `data/config_runtime.db`）；向仍运行 `1.17.2` 的远端推送该 `false` 配置前须先使用 `--config-sync off` 升级远端代码。
> 3. **语音转写本地文件路径默认关闭**：语音转写禁用直接读取消息内任意本地路径，OneBot `get_record()` 返回的本地文件默认关闭，仅在显式配置环境变量 `QUICKQUIP_ONEBOT_RECORD_DIR` 目录白名单时放行；单条消息最多转写 2 条语音并纳入内置 `asr_voice` 限流桶。
> 4. **粘滞位权限与已撤回消息标记**：普通成员仅可修改或删除本人创建的定时任务与群记忆，历史无主条目受群管理员级保护，多群定时任务禁止在群内由非全局管理员操作；已撤回消息默认保持对归档与报告消费端可见并统一附加 `[已撤回]` 标记，支持通过 `/llm recalled` 或 Web Admin 群设置按群隐藏。

### 新增

- **群消息贴表情命令**：新增 `/pin <表情>` 与 `/unpin <表情>` 供群成员引用目标消息添加或取消 QQ 系统小黄脸与单个基础 Unicode Emoji 表态（成功时静默不发文字回执），自动拒绝普通字符、数字、汉字与多码点组合表情；新增管理员命令 `/pinid <数字ID>` 与 `/pinid off <数字ID>` 按原始十进制表情 ID 操作表态；配套提供默认开启的群级规则开关 `emoji_pin` 与内置限流桶 `emoji_pin`（默认每分钟群级 30 次、单人 15 次）。
- **已撤回消息群级三态可见性开关与 `[已撤回]` 标记**：新增 `group_history.recalled_visible_to_llm` 全局默认配置（默认开启以兼容既有日报与周期报告习惯）与按群三态覆盖（支持 `/llm recalled [status|on|off|reset]` 与 Web Admin 群设置页面）；开启时归档查询、日报、周月报、每日播报、人物志、`/find` 与词云统一为已撤回消息附加 `[已撤回]` 标记，关闭时对上述消费端隐藏；实时撤回仍始终中止在途生成并移出活跃上下文。

### 安全

- **统一安全出站 HTTP 客户端与线程安全图像防线**：新增公共模块 `quickquip.common.http_client`（同步／异步双栈 DNS 钉选、UTS-46 IDNA 规范化、非规范 IPv4 与云元数据／非公网 IP 过滤、逐跳重定向校验、有界流式解压与不可信资源下载／受控上游接口两套请求档位）及 `quickquip.common.image_safety`（单图 20 MP 像素上限与 16384 单边上限，移除跨线程不安全的全局警告过滤器变更），统一收口 Provider 图片抓取、`/draw` 参考图（上限 4 张）、语音转写下载、多模态生成、SearXNG 搜索、搜索配图与贴吧图床代理；移除 `media_guard` 的声明式 `Content-Type` 直通旁路。
- **未发布配置探测、MCP 传输与贴吧图片 URL 加固**：未发布 LLM 草稿探测阻断云元数据地址、非 `http(s)` 协议与重定向，不将未脱敏草稿探测写入持久 Trace 库且不回显完整原始响应体；MCP `SseTransport` 对 `endpoint` 事件强制同源校验并单次锁定，补充 `StdioTransport`、`StreamableHttpTransport` 与 `ModernHttpSession` 的报文体、队列与提前 EOF 护栏；贴吧爬虫与发送链路统一收紧为百度系图床域名白名单，停止抓取帖子正文超链接并防空字段异常。
- **语音转写本地文件隔离与被动限流**：移除 `voice.py` 直接读取任意本地文件路径的行为，`get_record()` 本地文件读取须显式配置 `QUICKQUIP_ONEBOT_RECORD_DIR` 目录白名单并在工作线程校验规范化路径边界；新增单消息 2 条语音上限、`asr_voice` 内置限流桶，并在关闭 `llm_chat` 的群跳过被动语音转写。
- **定时任务与群记忆粘滞位权限模型**：引入 Linux `/tmp` 粘滞位判定与运行时事件身份强绑定，覆盖 LLM 工具、`/schedule`、`/remember`、`/forget`、`/forget_all` 与 Web Admin；普通成员仅可维护本人创建的条目，群管理员与群主不可越权改删全局管理员或 Web Admin 创建的条目，历史无主条目受群管理员级保护，多群定时任务在群内禁止非全局管理员操作；LLM 定时任务增设每群 20 条／普通成员每群 5 条上限、循环任务最小间隔 10 分钟与敏感词拦截，记忆增设普通成员每群 50 条软上限，并为定时 LLM 任务补齐 `LoopBudget`、能力包限制、`scheduled_llm` 限流桶与不可信任务正文定界。
- **真 XML 解析器重写 SVG 清洗器与子进程隔离**：`svg_sanitize.py` 改用标准库 `expat` 与有界树构建器并配备单遍引号感知 CSS 分词器，阻断 `DOCTYPE`／`ENTITY`、命名空间前缀 `<image>`／`<script>`／`<foreignObject>`、`<style>` 嵌套元素、样式与表现属性中的外部 `url(...)`／`@import` 及无单位 `<filter>` 区域放大炸弹；修正 `<text><a>` 嵌套可见文本提取；SVG 渲染子进程收紧为最小环境变量白名单、独立空资源目录与内存上限保护。
- **内容审计、提示词定界、ReDoS 与敏感词重载加固**：复读路径限制为可审计段白名单（保留正常 `@` 复读）并修补原地修改消息对象问题，出站守卫补充 `json`/`xml`/`markdown`/`forward`/`node` 文本提取、跨段拼接扫描与安全转发替代节点；工具参数预检补充 JSON `\uXXXX` 转义解码；补齐 `【现场】`、召回记忆、`mention_profiles`、每日播报、人物志与唤醒判定的敏感词清洗及结构定界符中和；新增 `/profile` 与 `/find` 内置限流桶；修复 `record_content.CQ` 正则指数回溯、规则回复 `render_rule_reply` 二阶格式化注入与 `sensitive_filter.reload_filter()` 读取失败清空旧词表的问题。
- **Skill 导入、Web Admin 鉴权、SSE 生命周期与全局请求体上限**：Skill ZIP 解压改为 64 KiB 有界流式读取并设 20,000 原始条目上限与损坏编解码 422 兜底，拒绝重复条目、文件／目录前缀碰撞与大小写折叠冲突并在暂存清单绑定 `name` 与 `SHA-256`，本地无候选不落盘，暂存目录加 `FileLock` 与 16 项／128 MiB 配额及原子抢占确认（409 冲突自动归还以便覆盖重试），GitHub 导入拦截 `.`/`..` 段并加墙钟超时；Web Admin 密码比对统一按 UTF-8 字节恒定时间比较并补齐环境变量改密空密码兜底，会话绑定密码指纹；SSE 日志与追踪流每 10 秒只读复核会话有效性、失效时下发 `session_expired` 由前端关闭连接并跳转登录，新增 1 小时单流上限与单会话 4／全局 16 并发上限（含提前断开的确定性槽位回收）并修复非 ASCII `Last-Event-ID` 异常，贴吧同步流亦在逐条事件发送前服务端复核会话并下发 `session_expired`；新增纯 ASGI 全局请求体上限中间件（登录 64 KiB、Skill 导入检查 48 MiB、其余 `/ops/api/*` 4 MiB），拦截超限分块流与冲突帧头。

### 修复

- **修复未启动调度器下后台定时任务面板异常**：定时任务面板回退读取同进程 APScheduler 任务时安全读取 `next_run_time`，避免调度器尚未启动时抛出 `AttributeError`。

### 预置 Skill 变动

`self-docs` 同步 `docs/user/group-commands.md`、`docs/user/llm-tool-discovery.md`、`docs/admin/configuration.md`、`docs/admin/onebot-adapters.md`、`docs/admin/web-admin.md`、`docs/dev/llm-module.md` 与 `CHANGELOG.md` 等公开文档快照及索引。已安装副本可通过 Web Admin 或 `python scripts/maintenance/sync_preset_skills.py` 检查，再加 `--apply` 更新；操作见 [Skill 管理](docs/admin/skills.md)。

## [1.17.2] - 2026-12-24

本版为 **v1.17「分层工坊／能力编排更新」** 第二个累积维护版本，聚焦 **Web Admin 贴吧图片代理／Markdown／CSP 与技能目录边界加固、凭据与 MCP 运行环境隔离、私聊全局管理命令权限收口、在途撤回取消循环修复，以及 `web.run` 与被动触发能力包调用修复**。

> [!NOTE]
> **从 `1.17.1` 升级至 `1.17.2` 无数据库 Schema 迁移、无 Docker Compose / 卷契约变更**，支持原地升级与无损回退。升级后请关注以下两项安全行为约束：
>
> 1. `settings.skills.catalog_dir` 仅接受空串、`"skills"` 或 `"skills/<子目录>"`（受控 `skills/` 根目录内相对子路径）；若存量已发布配置含非法路径，加载已发布配置时会自动禁用 Skill 并将 `catalog_dir` 重置为空串；若含悬空符号链接，配置加载跳过文件系统校验并由技能扫描降级为空技能清单，以保障服务与后台应用入口可用。
> 2. 私聊执行 `/llm reload`、`/llm probe`、`/llm mcp reload`、`/llm health verbose`（含 `detail`／`full`）、`/reload_rules` 与 `/reload_personas` 须在 `config/admins.toml` 登记全局管理员身份；人格配置与 `config/generation.toml`（除 `provider.headers` 字符串值外）不展开环境变量插值，MCP `stdio`／`docker` 子进程仅继承最小运行环境变量白名单及显式配置项。

### 变更

- **前端依赖常规更新**：升级 Web Admin 生产依赖（`vue`、`vue-router`、`marked`、`@lucide/vue`、`@vuepic/vue-datepicker` 与本地字体包）及开发工具链（`vite`、`vitest`、`vue-tsc`、`@vitejs/plugin-vue`、`@vue/test-utils`、`happy-dom`）至最新兼容版本。

### 修复

- **修复在途撤回触发 `loop 不存在` 崩溃**：撤回仍在排队、预处理或生成中的触发消息时，通过单轮撤回围栏与 `loop_id` 校验立即静默取消该轮对话并跳过发送工具生成图片，消除群内 `LLM 调用异常：loop=loop_xxxx 不存在` 报错，且不影响同群其他并发成员的正常回复；为并发撤回与后台删行补齐 `StaleRevision` 有界重试。
- **修复 `web.run` 跨轮定向阅读与部分失败判定**：修复独立搜索在跨轮 `find`／定点 `open` 时因服务端重编引用号导致定向选段与重复阅读提示失配的问题；上游批量检索出现单条错误并仍包含有效结果时，独立保留错误节并附带部分失败计数提示以保留可用结果，同时对瞬态 `HTTP 429` 增加单次有界重试。
- **修复被动触发轮次反复误调能力包导致预算中断**：在被动唤醒与无聊唤醒的动态轮次上下文中明确禁止调用 `use_capability`（保持静态系统提示词前缀不变），避免被动轮首轮碰壁后额外重试耗尽预算。

### 安全

- **贴吧图片代理、后台 Markdown／CSP 与技能目录边界加固**：`/ops/api/tieba/imgproxy` 收紧为严格域名白名单、公网 IP 校验与连接钉选、禁用重定向、5 MiB 流式上限、位图 MIME 与魔数校验及沙箱 CSP 响应头；Web Admin 全站 CSP 增加 `form-action 'none'`，Markdown 渲染器转义原始 HTML、禁止表单与站内敏感路径（含同源、双重斜杠及百分号编码绕过）并收紧外链属性；`settings.skills.catalog_dir` 约束为受控 `skills/` 根目录内相对子路径，杜绝越界文件读写与删除，并保证失效配置下启动与扫描安全降级。
- **凭据、诊断与 MCP 运行环境脱敏加固**：移除人格配置与多模态生成配置（除 `provider.headers` 字符串值外）的无限制环境变量插值展开，并同步收敛环境变量消费目录；诊断样本探测结果写入运行状态库（`config_runtime.db`）前统一脱敏认证头与查询凭据并启用历史探测清理，同时为 `llm_trace.db` 及 WAL 伴生文件收紧 `0o600` 权限；将纯标准库脱敏工具收敛至 `quickquip.common.sanitize` 并统一覆盖 LLM 渠道、代理日志、多模态生成、摘要报告、图片预处理、后台动作与 MCP 异常出口；MCP `stdio`／`docker` 子进程与镜像拉取仅继承最小运行环境变量白名单及显式配置项，并脱敏子进程 stderr 日志。
- **私聊全局管理命令权限收口与探活冷却**：私聊执行 `/llm reload`、`/llm probe`、`/llm mcp reload`、`/llm health verbose`（含 `detail`／`full`）、`/reload_rules` 与 `/reload_personas` 须具备 `config/admins.toml` 登记的全局管理员身份并记录 `ADMIN_TRACE` 审计事件（会话级管理命令权限保持不变）；`/llm probe` 与 `/llm health verbose` 共享 30 秒全局冷却，聊天健康详情输出脱敏宿主机文件路径与环境变量名。

### 预置 Skill 变动

`self-docs` 同步 `docs/admin/skills.md`、`docs/admin/configuration.md`、`docs/admin/global-admins.md`、`docs/user/private-commands.md`、`docs/user/group-commands.md`、`docs/dev/llm-module.md`、`docs/dev/mcp-tutorial.md` 与 `CHANGELOG.md` 等公开文档快照及索引。已安装副本可通过 Web Admin 或 `python scripts/maintenance/sync_preset_skills.py` 检查，再加 `--apply` 更新；操作见 [Skill 管理](docs/admin/skills.md)。

## [1.17.1] - 2026-12-22

本版为 **v1.17「分层工坊／能力编排更新」** 首个累积维护版本，聚焦 **宿主联网搜索与能力包协同裁决、托管搜索显式裸链接分享、复读敏感词与语录回执安全加固，以及生产容器独立虚拟环境与哈希生产依赖锁**。

> [!NOTE]
> **从 `1.17.0` 升级至 `1.17.1` 无数据库 Schema 或配置格式变更**，支持常规升级与无损回退。使用源码自建生产镜像（`Dockerfile` 或 `docker/Dockerfile.prod`）的部署需重建镜像，以切换至 `/opt/venv` 独立虚拟环境并启用 `requirements-prod.txt` SHA-256 哈希锁定安装。

### 变更

- **宿主联网搜索与能力包协同裁决**：宿主联网搜索通道与 `<capability_catalog>` 能力包目录按生效搜索模式协同裁决——常规开放互联网查询优先使用当前主联网搜索通道（不受单个能力包描述中的通用推荐措辞覆盖），垂直专项领域一手数据源与用户点名工具优先委派对应能力包，主通道结果不足或失败时再回退其他能力包或工具；`tools.enabled_mode = "replace"` 且未启用 `search_web` 时，主面系统提示词同步降级为无本地搜索通道。
- **Web Admin 群设置思考深度提示补全**：群设置页的思考档位说明补充部分模型不支持该参数可能返回 HTTP `400` 的兼容提示，并明确其按当前群或私聊会话生效。

### 修复

- **托管联网搜索显式裸链接分享修复**：修复托管联网搜索（Gemini、Claude 与 OpenAI Responses 托管搜索）下用户明确索要网页链接时正文裸 URL 被引用投影误删的问题；统一全 5 种联网搜索模式的链接分享指引，仅保留正文独立纯文本裸 URL，继续隐藏括号引用、Markdown 链接与末尾自动来源块，并保持敏感词前置过滤不绕过。
- **复读敏感词过滤与语录收藏回执加固**：语录收藏回执改为仅提示群内语录总数，不再回显原文片段；群聊自动复读（原样复读与截尾复读）在发送前接入敏感词检测（`repeat_output`），命中拦截词时静默跳过发送且不外发安全兜底提示。
- **部署打包构建残留排除与 PowerShell 参数修复**：部署打包（`deploy-v4.sh`、`deploy-v4.ps1`、`remote-deploy-v4.sh`）与 `.dockerignore` 统一排除 `*.egg-info`、`*.dist-info` 及常见 Python 工具缓存目录，防止本地构建残留元数据遮蔽容器内已安装版本；修复 `deploy-v4.ps1` 调用 `tar` 时排除参数单引号字面量解析错误，并补充发行包残留审计与跨平台回归测试。

### 安全

- **生产容器独立 `/opt/venv` 与 Python 3.12 哈希生产锁**：新增带 SHA-256 哈希校验的 Linux Python 3.12 生产依赖锁（`requirements-prod.txt`）及 CI 一致性与 `pip-audit` 门禁；`Dockerfile` 与 `docker/Dockerfile.prod` 切换为独立 `/opt/venv` 虚拟环境按哈希校验安装锁定依赖，同时清理基础镜像系统层遗留的旧版 `filelock` 等未使用包，清零已知 Python 运行时依赖漏洞公告；接入第一阶段 Dependabot 定时更新配置（`.github/dependabot.yml`）。

### 预置 Skill 变动

`self-docs` 新增 `docs/dev/workflow.md`（受托推进 SLD 体系、部署前 CR、SubAgent 并行开发、多 PR 推进与 CI 依赖审计漂移处置）参考副本与路由条目，并同步联网搜索与能力包协同、敏感词复读拦截、部署镜像重建触发条件、分支发布规范及 `CHANGELOG.md` 等公开文档快照。已安装副本可通过 Web Admin 或 `python scripts/maintenance/sync_preset_skills.py` 检查，再加 `--apply` 更新；操作见 [Skill 管理](docs/admin/skills.md)。

## [1.17.0] - 2026-12-21

本版为 **v1.17「分层工坊／能力编排更新」** 首个正式版本，交付 **只读能力包与版本化冻结主面、群级与渠道级并发调度、OpenAI Responses 中转加固与客户端定向搜索 `web.run`、上游审核拦截容错与敏感词／报告安全防线，以及贴吧 SQLite 帖子池与可视化配置管理**。

> [!IMPORTANT]
> **1.16.5 → 1.17.0 包含配置格式升级与默认行为变化，升级前请先停服并备份。**
>
> 1. **停服与备份**：停止 Bot 与 Web Admin，备份根 `.env`、`config/`（含 `config/managed/config.db`）与 `data/`（含 `data/llm.db`、`data/config_runtime.db` 与 `data/tieba/`）。
> 2. **LLM 配置升至 Format v3 与主会话工具发现退役**：
>    - 正式退役主会话 `tool_search`／`tool_list` 与 `settings.tools.discovery_*`／`always_loaded` 配置，改由版本化冻结主面（`pinned_packs`、`max_main_tools`、`max_main_schema_tokens`）与只读能力包委派（`capability_packs`／`use_capability`）承接。
>    - `config/managed/config.db` 保持 Schema 4，无需离线迁移命令；读取或导入 Format v1／v2 配置时自动升级为 Format v3（移除退役字段与工具名，旧版 `enabled_mode = "replace"` 搭配空名单会自动抬升为 `append`；升级后显式设置 `replace` 搭配空名单将关闭全部主面工具）。接入大量只读 MCP 工具的部署，建议在后台“LLM 配置 → 工具与技能 → 能力包”将其折叠为能力包。
> 3. **并发、限流、报告重试与贴吧配置默认变化**：
>    - 群聊默认开启 3 路并发对话（`runtime.group_max_concurrency = 3`，可配 1–16；私聊保持单路串行）；`llm_chat` 显式限流默认改为按群／私聊独立分桶（单群 24 次／分、单人 4 次／分）并附冷却提示。
>    - 日报、群周报与群月报生成时若命中敏感词拦截，会先由当前模型重生成一次，仍未通过则尝试后续候选模型（额外调用可能产生费用）；发布受阻时保留存档、标注拦截状态并停止自动补发。
>    - 贴吧运行配置迁入 `config/tieba.toml`（支持后台可视化编辑及 `qqconf`／`qqsync` 同步）；未创建该文件的存量部署继续自动回退读取 `.env` 贴吧变量。
> 4. **运行库自动迁移与回退至 1.16.5 限制**：
>    - 启动时自动升级 `data/llm.db`（`agent` schema `5 → 7`，新增提交序表 `conversation_publication`、提交序号与纪元水位列及内置搜索摘要列）、`data/chat_archive.db`（新增发言人检索索引），并将旧 `data/tieba/pool.json` 自动迁入 SQLite（`data/tieba/pool.db`）。
>    - 如需回退至 `1.16.5`，请停止新版后**使用升级前备份恢复 `data/llm.db`**；若在 `1.17.0` 中初始化、保存或应用过 LLM 配置，须**一并从升级前备份恢复 `config/managed/config.db` 与配套的 `data/config_runtime.db`**（`1.16.5` 严格校验会拒绝 Format v3 配置文档）。

### 新增

- **只读能力包编排与版本化冻结主面**：新增 `capability_packs`／`use_capability` 委派入口与 `<capability_catalog>` 领域目录，可将大型只读 MCP 折叠进独立子循环执行，支持包级 `instructions` 与关联 `skills` 正文下沉及双层工具数量／Schema 体积护栏；主面声明随纪元原子冻结并支持实时原子 MCP 撤权、MCP 工具别名智能去重与 `tools/list_changed` 自动刷新。
- **群级并发对话与提交序回放**：新增 `runtime.group_max_concurrency`（群聊默认 3 并发、可配 1–16，私聊固定单并发），支持多成员并行提问、同用户单飞排队不占群槽、被动唤醒让路与显式 `@` 抢占；升级对话持久化与回放为按全局单调 `commit_seq` 展开完整已发布单元，并在 2048 行裁剪中保护在途 Loop；同群发送改为逐 Turn 批次串行发送与精确助手行回执回填。
- **渠道级并发调度与优先级排队**：LLM 渠道新增可选 `max_concurrency` 并发上限（支持 TOML 与 Web Admin 热发布），按物理 HTTP 请求粒度统一调度多群与后台任务，提供优先级排队（显式交互 > 被动唤醒 > 后台任务，含防饥饿晋级）、按端点隔离的 `Retry-After` 429 冷却及分段耗时日志。
- **上游前置审核拦截容错与错误文案收敛**：首轮请求遇到上游审核拦截（HTTP 400／403）时自动剥离群聊【现场】上下文与近期缓冲图片重试一次，成功后按群与渠道推进污染水位跳过旧消息；收敛群聊与单发命令的上游错误回复文案（隐藏原始错误 JSON 与请求 ID），支持按渠道／模型配置 `moderation_rejection_patterns` 覆写或关闭审核识别。
- **OpenAI Responses 协议增强与 `web.run` 定向搜索**：
  - 新增 `codex-relay-hosted-tools-with-webrun` 档位，继承中转原生生图能力并将托管联网搜索替换为客户端 `web.run`，支持按模型匹配工具描述、按来源定向阅读（命中优先与超长行首尾保留切片）、连续无新增证据提示及可选 `responses_web_run_token_budget` 预算配置（默认 2400 tokens）。
  - 支持按渠道独立开关托管联网搜索（`responses_hosted_search`）与托管生图（`responses_image_generation`）、配置 `responses_system_prompt_placement = "developer_input"` 维持前缀缓存、配置单行顶层占位指令（`responses_instructions_placeholder`），以及开启能力包跨任务缓存复用（`responses_capability_pack_cache`）。
- **贴吧结构化配置与后台编辑面板**：新增 `config/tieba.toml` 管理采集来源、同步间隔、帖子池与抽帖参数（纳入 `qqconf`／`qqsync` 管理，缺失时自动回退 `.env`），并在 Web Admin 贴吧页新增“贴吧配置”可视化编辑面板。

### 变更

- **退役主会话动态工具发现与 Format v3 升级**：LLM 配置交换格式升级至 Format v3，正式退役主会话 `tool_search`／`tool_list` 与旧 `discovery_*` 字段，并同步更新 `qqconf`、`qqsync` 与 Web Admin 配置表单；修复关闭 `auto_search` 后主面未移除 `search_web` 的问题。
- **Web Admin MCP 与能力包主从分栏重构**：重构“LLM 配置 → 工具与技能”中的 MCP 服务与能力包面板为主从分栏布局，新增独立“能力包”子分节、底部吸顶“应用到 Bot”操作条、MCP 服务下拉选择、一键生成能力包及工具／Skill 名单批量粘贴录入。
- **贴吧帖子池迁至 SQLite**：帖子池存储由 `pool.json` 迁至 SQLite WAL（`data/tieba/pool.db`），消除 Bot、Web Admin 与登录脚本并发写互相覆盖的问题，并在启动时自动迁移旧数据。
- **OpenAI Responses 流式处理诊断与结构整理**：新增脱敏流核验诊断以区分 HTTP 传输与流式响应校验结果，重构证据收集与参数分片累计减少重复拼接，并优化 SSE 逐行扫描为线性时间。

### 修复

- **日报与周期报告敏感词拦截修复**：修复日报、群周报与群月报命中拦截词后误将聊天兜底文案存为待发布正文或误发聊天提示的问题；生成阶段引入限次重生成与候选模型降级，发布受阻时保留存档、停止自动补发并在后台展示拦截状态与生成尝试记录。
- **敏感词过滤与来源剥离加固**：修复纯 ASCII 敏感词在英文短语与域名中的高频子串误拦截，保留中文去空白子串召回，`scrub()` 改为原文就地替换不破坏空格、大小写与 JSON 工具格式；内置搜索来源标题或 URL 命中敏感词时仅剥离命中来源而保留干净正文；补齐日报与周／月报模型输入预清洗。
- **OpenAI Responses 流与中转兼容全面修复**：修复中转流事件跳号、正文末尾增量与结束事件同序号、多段思考终态重复回填摘要、`web_search_call` 缺少或空 `action` 导致整次响应（含原生生图）被丢弃的问题；修复特殊换行符（U+2028／U+0085）、UTF-8 BOM 与损坏 SSE 帧的解析边界，并在进入工具循环前严格核验完整批次终态、工具身份与非空白参数；修复后台渠道面板 Responses 开关联动展示。
- **群聊并发限流、生图上限与 Agent 护栏修复**：调整 `llm_chat` 默认限流至按群／私聊独立分桶并输出带冷却提示；模型原生生图单图上限由 4 MiB 提至 8 MiB 并自动后台压缩（透明图优先 WebP，其余高质量 JPEG），无法送达且无正文时返回明确原因提示；答疑唤醒（`awakening_qa`）补充近 180 秒脱敏邻近上下文与 `@` 目标；被动与无聊唤醒增加全链路执行预算；`search_group_history` 支持仅按发言人检索并补齐归档索引与零命中游标修复。
- **多协议内置搜索与 `web.run` 阅读修复**：修复 Claude 内置搜索与外部工具混用时同循环内丢失前序搜索结果的问题；修复三协议跨用户回合追问来源时看不到历史内置检索词与链接的问题；修复 `web.run` 定向阅读遗漏长网页后段命中的问题。
- **配置同步兼容修复**：修复 `qqsync` 在旧版配置库缺失新增默认字段时，安装、回滚与恢复校验误报 `revision_conflict` 的问题。

### 安全

- **前端依赖安全更新**：升级前端 `dompurify` 至无已知高危漏洞版本，通过生产依赖安全审计。

### 预置 Skill 变动

`self-docs` 路由表补齐安装、配置同步／工作副本、存储迁移、MCP 接入等 10 篇公开文档入口，并同步能力编排、Format v3、并发调度、Responses 档位与参数、贴吧配置及 ADR-0033 等全量公开文档副本。已安装副本可通过 Web Admin 或 `python scripts/maintenance/sync_preset_skills.py` 检查，再加 `--apply` 更新；操作见 [Skill 管理](docs/admin/skills.md)。

## [1.16.5] - 2026-12-04

本版作为 **v1.16 系列收口定型版**，交付 **Markdown 长期记忆与群归档历史调查、Persona v3 人格体系、原始语音转码、Web Admin 环境变量管理与 7 域信息架构／交互动效重构**，并完成公开部署与 OneBot 协议端解耦、工具发现与四协议兼容性加固以及全局敏感词出口守卫。

> **关于版本号**：v1.16.5 向 [Minecraft: Java Edition 1.16.5](https://minecraft.wiki/w/Java_Edition_1.16.5) 致敬。原版 1.16.5 是“下界更新”系列的收官之作，在系列重塑底层生态后为 1.16 画上句号并成为又一代社区长青底座。不同于原版仅作两项兼容热修，QuickQuip 1.16.5 汇集了自 1.16.0 以来最后一批底层重塑与体验升级（含部分破坏性变更，升级前请务必阅读下方说明），以此正式收束 1.16 系列。

> [!IMPORTANT]
> **1.16.4 → 1.16.5 包含破坏性变更与默认行为调整，升级前请先停服并备份。**
>
> 1. **停服与备份**：停止 Bot 与 Web Admin，备份根 `.env`、`config/`（含 `config/managed/config.db`）与 `data/`（含 `data/llm.db` 与 `data/config_runtime.db`）。
> 2. **公开部署不再捆绑 OneBot 协议端**：公开 Compose 模板移除内置 `llbot` 服务，`QQ_ACCOUNT` 改为可选，巡检脚本改为探测正向 WebSocket 与 OneBot HTTP API，并新增 `env-agent` 容器（Docker 模板默认启用环境变量管理；源码与 Windows 默认关闭）。既有容器部署升级前请按[OneBot 协议端接入指南](docs/admin/onebot-adapters.md)迁出或自备协议端。
> 3. **长期记忆共享范围变化**：启动时自动迁移 `data/llm.db` 中的 `memories` 表结构，旧版群聊中按个人保存的 `scope=user` 条目会统一转为所在群的共享记忆，同群成员触发对话时均可召回；旧后台自动抽取退役，容量满时明确拒绝新增而不再自动淘汰旧条目。请在升级前按[长期记忆升级与备份](docs/admin/memory.md#升级与备份)清理不适合全群共享的旧记录。
> 4. **规则与作息检测变化**：
>    - 新增 `[timezone]` 全局开关段；存量部署如未在 `config/chat_rules.toml` 配置 `[timezone]`，升级后作息检测默认关闭。
>    - `chat_rules.toml` 改为严格校验；冷启动校验失败时仅记录 WARNING 且规则为空。
>    - 修复已禁用的高优先级规则遮蔽低优先级规则的问题，此前被遮蔽的规则升级后可能开始命中。
>    - 示例模板 `config/chat_rules.toml.example` 改为默认零生效规则，原《新三国》规则迁至可选预设 `config/presets/three_kingdoms.toml`。
> 5. **LLM 默认值、工具面与出口守卫变化**：
>    - 未显式配置渠道级参数的部署：`temperature` 默认不再下发（适配拒绝自定义温度的推理模型），`max_output_tokens` 默认由 `800` 提至 `16384`，超时由 `45s` 提至 `180s`，`quick_judge.max_tokens` 由 `64` 提至 `256`，`memory_limit` 由 `6` 调至 `5`，`memory_max_items_per_group` 由 `200` 提至 `1000`。
>    - 默认工具面调整为群聊 15 项（开启群历史后 18 项）、私聊 14 项，常驻工具增至 9 项（`get_current_model` 并入 `get_llm_status`，部分状态／自检工具改为按需启用，并加入记忆与群语录工具），工具发现 `auto` 个数阈值由 `10` 下调至 `6`。
>    - 所有 OneBot 文本与合并转发发送均经过全局敏感词出口守卫，非 LLM 通道也可能触发拦截替换。
>    - 语音原始音频转码新增 `pilk-nogil`（GPL-3.0）依赖；解码原始 AMR／AMR-WB 需要运行环境提供系统 `ffmpeg`。
> 6. **运行库迁移与回退至 1.16.4 限制**：启动时自动升级多个业务数据库——`data/llm.db`（`memories` 迁移与 `agent` schema `4 → 5` 新增 `presentation_json`／`display_text`）、`data/daily_summaries.db` 与 `data/period_reports.db`（补充报告发布状态列）以及 `data/chat_archive.db`（新增 `archive_meta` 与 `recalled_messages` 表）。如需回退至 `1.16.4`，请停止新版后**使用升级前备份恢复 `data/llm.db`**；若在 `1.16.5` 中初始化、保存或应用过 LLM 配置（或使用了 Persona v3／新增 Profile），须**一并从升级前备份恢复 `config/managed/config.db` 与配套的 `data/config_runtime.db`**（新版写入的配置文档字段会被 `1.16.4` 严格校验拒绝）。若保留已迁移的 `data/llm.db` 直接回退，旧版会将已转换条目按群记忆读取，且回退期间旧版新写入的 `scope=user` 条目在再次升级时不会重新触发迁移。

### 新增

- **群归档历史检索与调查执行器**：新增 `search_group_history`、`read_group_history` 与独立上下文多步调查工具 `investigate_group_history`（支持全量计数证无与实读来源证据）。默认关闭，可通过 `/llm history on` 或 Web Admin 群设置按群开启；严格限定同群只读、私聊不可用、排除撤回消息。
- **群语录查询工具**：新增仅限群聊使用的只读工具 `query_group_quotes`，支持按编号、关键词和发言人检索并复用共享身份显示。
- **Persona v3 人格体系**：支持 `schema_version = 3` 人格拓扑与三段式提示词装配，新增常驻视觉锚点 `[portrait]`、按需触发的角色百科 `[[lore]]`（纪元信封条新增对应分段）、按渠道／模型可配的少样本语感示例 `persona_few_shot`（`auto`／`on`／`off`），以及 `_shared.toml` 群聊／私聊共享准则；既有 v1／v2 人格完全兼容。
- **原始语音转码（SILK／AMR）**：语音 ASR 按字节魔数识别并转码 OneBot 原始语音——独立子进程解码标准与腾讯前缀 SILK v3 为 16 kHz 单声道 WAV，存在系统 `ffmpeg` 时自动转码 AMR／AMR-WB；`[asr]` 新增 `max_decoded_bytes`（默认 25 MiB）限制解码体积。
- **Web Admin 环境变量管理**：支持不回显已有值的新增、覆写、置空与删除；按使用领域分类展示 LLM、多模态、MCP 与部署变量的逐消费者生效方式（Provider 凭据与贴吧关键词支持热更新，启动参数标示待重启），并支持线上修改通过配置同步回流。
- **工具发现增强与纪元粘性**：`tool_search` 支持 `select:` 与裸工具名批量按名加载并每轮公告可延迟工具名单；`auto` 模式新增 Schema 体量（token 估算）阈值；同纪元跨轮次保持已发现工具列表与加载顺序稳定而不改动系统提示词，减少前缀缓存失效。
- **Claude 与 Responses 原生搜索扩展**：`claude` 协议（Anthropic Messages）新增 `builtin_search = true` 托管联网搜索（`web_search_20250305`，可与自定义工具及思考模式共存）；Responses `codex-relay-hosted-tools` profile 同时支持托管搜索与生图，并新增可选的 Responses 独立搜索模式与 `responses-plaintext-reasoning` 明文推理兼容 profile。
- **Web Admin 命令面板、自托管字体与动效系统**：新增全局 `Ctrl/Cmd + K` 快捷命令面板（支持中文、拼音首字母与旧称检索）、本地自托管 `Google Sans Flex` 与按 `unicode-range` 分片的 `Noto Sans SC` 字体、机械滚轮 KPI 数字、状态条心电波形、交互式物理光场、3D 玻璃微倾与 M3 Expressive 控件动效，完整支持系统减少动画与站内低动态开关。

### 变更

- **长期记忆重设计**：改用 Markdown 条目结构，由主模型工具、群内指令与 Web 管理页共同维护；支持按问题或关键词主动相关性检索、节选预览与按编号读全文；群内统一共享、私聊独立保存，退役旧后台自动抽取，容量满时明确拒绝新增。
- **公开部署解耦 OneBot 协议端**：移除公开 Compose 模板中的内置 `llbot`，提供正向／反向 WebSocket 接入指南与既有 Compose 迁出步骤。
- **Web Admin 7 域导航重构与全站体验精校**：导航重构为 7 大工作域（总览、群聊运营、LLM 工坊、内容流、观测诊断、游戏、系统安全）并引入二级分组与壳层域色联动，首页工作域改为 3×2 网格且 KPI 卡支持直达详情页；全面重构光场与控件为 GPU 合成管线，修复明暗对比度、移动端抽屉、切页竞态、规则检索、诊断大 JSON 折叠、日志增量续传着色及一次性定时任务跨年配置等问题。
- **规则引擎与作息检测规范化**：正则规则改为严格校验与原子热重载，修复匹配优先级与群开关过滤顺序；作息检测升级为边界正则与排除语境过滤并支持 `[timezone]` 开关；Web Admin「规则开关」页新增分类视图、元数据展示与只读「规则试跑（Dry-Run）」调试器。
- **LLM 推理友好默认值与工具面精简**：渠道默认不发送 `temperature` 并提升默认输出上限与超时，健康探测及总结、简报、画像、快速判断等内部任务统一继承渠道温度与宽松预算；精简默认工具面并下调发现阈值；视觉模型支持读取合并转发图片，按直接、引用、转发、近期顺序共享名额；内置搜索来源引用仅在最终回复展示。
- **群历史临时保留政策与调查预算治理**：群历史工具与 `search_recent_messages` 的查询词与结果正文不再进入业务持久层；调查子任务调用预算改为独立配置（默认 30），触顶时如实标注“部分完成”。
- **环境变量管理兼容模式**：环境变量管理改为显式启用（源码、Windows 与既有 Docker 默认保留原 `.env` 行为），启用后保留进程注入项并持久记录删除状态。

### 修复

- **Gemini 协议与工具回放全链路修复**：
  - 修复同时开启内置联网搜索与自定义工具时因缺少 `toolConfig.includeServerSideToolInvocations` 触发 HTTP 400 的问题，补齐服务端 `toolCall`／`toolResponse` 块在工具循环、原生历史回放、敏感词审查、大签名 Token 估算、空回复补正与跨上游降级链路的支持。
  - 自动过滤流式尾包纯空文本 part，为缺签名工具调用补齐 `skip_thought_signature_validator`，遇到 400 签名拒绝时自动降级历史签名重试一次；修复流式合并文本分片时吞并 `thoughtSignature` 边界分片的问题。
  - 修复记忆工具整数枚举导致 HTTP 400 的问题；新增可选的空回复配额补正（默认关闭，支持渠道／模型继承与保存）。
- **Responses 与搜索策略修复**：修复工具可选参数被转为必填导致记忆写入冲突的问题；新增 `codex-relay-hosted-tools` 解决中转对话生图失效；解耦 Responses 托管搜索与本地搜索策略路由，补齐 wire 级搜索权限强制。
- **消息、纪元与发布投递修复**：修复仅引用纯文字消息并艾特 Bot 被误作图片消息的问题；修复合并转发文本预算分配与占位账号身份误认；修复助手消息回执异步回填 `message_id` 引发的假阳性纪元历史重建；日报与周期报告在合并转发失败时降级为单张卡片长图并增加重试上限与同群串行发送。
- **降级生命周期与部署确认修复**：LLM 配置初始化失败时 Bot 可正常启动与退出并返回配置不可用提示；修复部署成功后清理失败导致配置维护锁死的问题，中断后可继续确认并保留新改群配置。

### 安全

- **全局敏感词出口守卫与原生历史复扫**：为所有 OneBot 文本与合并转发发送 API 增加全局敏感词出口守卫，补齐长图降级预扫、词云敏感消息剔除以及搜索原生历史可读字段的当前策略复扫。

### 预置 Skill 变动

`self-docs` 同步长期记忆、群历史查询、Persona v3、环境变量管理、OneBot 接入、规则规范化及 Web Admin 7 域导航等文档副本并更新路由；`host-healthcheck` 同步巡检说明。已安装副本可通过 Web Admin 或 `python scripts/maintenance/sync_preset_skills.py` 检查，再加 `--apply` 更新；操作见 [Skill 管理](docs/admin/skills.md)。

## [1.16.4] - 2026-10-29

本版交付 **qqconf 配置工作副本、qqsync 配置同步与部署、配置和运行存储分离**，并改善管理后台、纪元历史回放、Trace 存储和牛牛击剑结算。

> [!IMPORTANT]
> **1.16.3 → 1.16.4 包含破坏性变更，需要停服迁移。** 新版检测到旧配置库或混合存储会返回 `migration_required`。按[存储迁移指南](docs/admin/storage-migration.md)选择源码、Windows 包、本地 Docker 或云端 Docker 步骤。
>
> 1. 停止 Bot/Web，备份根 `.env`、配置、业务数据和私有资产，保留旧程序或镜像。LLBot 登录资产继续保留。
> 2. 更新程序、依赖及 Compose 挂载。配置库迁至共享可写的 `config/managed/config.db`，发布和任务状态保存于 `data/config_runtime.db`；循环消息与一次性待办分别存储。
> 3. 源码使用新版 Python 执行 `python -m quickquip.llm.config_cli migrate-storage --services-stopped`；Windows 使用包内 `python\python.exe`，完成迁移后再运行 `start.bat`。云端 deploy-v4 使用 `--migrate-storage`／`-MigrateStorage`，自动保留服务器配置并关闭本次同步。
> 4. 保存迁移备份目录，启动新版并检查草稿／发布／实际加载版本、群参数、私聊状态和定时任务。后台旧登录态失效，需要重新登录。
> 5. 日常 deploy-v4 默认推送配置，包含根 `.env`。首次升级成功后，先预览并明确同步来源；配置工具需在两端真实 `.env` 设置部署位置与运行方式。
>
> **回退 1.16.3**：先停止新版 Bot/Web，用新版迁移命令及本次备份目录执行反向转换，再启动旧程序。转换保留升级后业务记录和任务进度；配置备份与 `.runtime.db` 配套文件一同保存。完整回退命令见迁移指南。

### 新增

- **qqconf 本地工作副本**：用 `unpack`、`refresh`、`pack` 编辑数据库配置与原格式文件，支持字段合并、冲突预览和中断恢复。本地部署生成暂存，由 qqsync 生效；云端部署写入本地真实配置，作为推送来源。
- **qqsync 配置部署与回流**：用 `refresh`、`push`、`pull` 同步完整受管配置，包含渠道、群参数、循环任务、根 `.env` 和运维配置；独立修改按字段合并，线上未发布草稿继续保留。原生与 Docker 服务按原启停状态应用或重启。
- **Trace 媒体去重存储**：可按内容摘要保存内联媒体，减少多轮请求重复图片的磁盘占用，支持校验后恢复原始报文和附件下载。默认关闭；启用后将 Trace 数据库与 `data/trace_blobs/` 成组备份。感谢雾岛少帅（@xiaoyikunle0710-zy）提供初始实现。
- **缓存与纪元诊断**：用量页展示请求缓存命中率和字段覆盖率，纪元页显示冻结历史段数、回放估算和窗口重建原因。

### 变更

- 配置文档、群／私聊参数和牛牛文案模式集中维护；私聊响应状态、发布执行和业务记录保留在运行侧。Web 私聊暂停／恢复与参数保存独立操作，重置参数保留会话。
- 部署事务整合候选配置校验、镜像构建、停服发布、版本切换与健康检查；中断后重复原命令继续确认或恢复。
- 部署、巡检、维护程序分别归入 `scripts/deploy/`、`scripts/ops/`、`scripts/maintenance/`，生产 Dockerfile 位于 `docker/Dockerfile.prod`。升级时更新 cron、快捷方式和自定义脚本路径；`prod/` 保留真实配置与登录资产。
- Web Admin 页面按需加载，改善移动端布局、页头按钮、长文阅读和配置编辑区域；长列表达到 500 条时提示缩小检索范围。
- 牛牛击剑奖励随体量和运势按对数曲线增长，真人败者默认损失为胜者奖励的一半，平局无损。移除旧 `fence_stake_*`、窃取比例、平局损失和机器人幻影长度参数，升级配置见[游戏管理](docs/admin/game-config.md#击剑奖励与配置升级)。既有长度保留，离线重置工具由管理员单独执行。
- 管理会话增加绝对寿命，默认 168 小时；贴吧同步接口改为 POST，管理 API 文档端点关闭，自定义调用方需按新接口更新。

### 修复

- 纪元内历史表达保持稳定，窗口超限时按完整对话轮重建；修复引用、图注、身份以及 Gemini 流式签名片段的回放缺失，冷场计时覆盖工具续轮和长请求。
- 修复 Web Admin 请求轮询重叠、后台错误反馈、移动端横向溢出及嵌套滚动区域过小等问题，补齐空态与 Bot 离线提示。
- 修复 Windows 原生服务控制文件短暂占用导致的启动／恢复失败，以及部署升级和 Windows 维护工具的路径遗漏。
- 首次升级保留服务器受管搜索配置，防止后续回流被误判为删除。
- 牛牛双方数值和战绩在同一事务提交；过期结果及无法精确结算到 0.01 cm 的极大历史长度会在写库和设置冷却前拒绝。

### 安全

- 后台会话 ID 哈希落库，登录限流采用受控代理链解析，并限制失败与封禁记录容量；更新反代来源头建议。
- 后台统一下发 CSP 等安全响应头，服务器错误不再回显内部异常细节，贴吧链接限制为 HTTP／HTTPS。
- 更新前端依赖与构建工具，并在 CI 中检查生产依赖的高级别安全公告。

### 预置 Skill 变动

self-docs 同步配置工作副本、同步部署、存储迁移和运维入口。已安装副本可通过 Web Admin 或 `python scripts/maintenance/sync_preset_skills.py` 检查，再加 `--apply` 更新；操作见 [Skill 管理](docs/admin/skills.md)。

## [1.16.3] - 2026-10-16

本版修复 Responses 后端新增流式事件时群聊 LLM 调用失败的问题。

### 修复

- OpenAI Responses 与 Codex 形态中转兼容新增的元数据和进度事件，修复收到 `response.metadata` 时整次调用失败、已生成的文字或图片无法送达的问题。未知事件限量记录后继续接收回复，终态输出和工具调用保持严格校验。

### 预置 Skill 变动

self-docs 同步 Responses 事件兼容策略。已安装副本可通过 Web Admin 或 `scripts/sync_preset_skills.py` 更新，操作见 [Skill 管理](docs/admin/skills.md)。

## [1.16.2] - 2026-10-14

本版完善 **LLM 配置管理、持久会话身份和四协议客户端请求 Profile**，为规划中的 1.16.5“向 Minecraft 致敬”彩蛋版本奠定基础。

> [!NOTE]
> **1.16.1 → 1.16.2 升级说明：包含破坏性变更**
>
> LLM 配置由 `config/llm.toml` 迁入 `data/llm_config.db`，后续通过 Web Admin 或 JSON／CLI 维护，旧 TOML 作为迁移与回退材料保留。四类协议的默认请求 Profile 和模型定价方式也有变化，请按以下顺序升级。
>
> 1. **停服并备份。** 停止旧 Bot 和 Web Admin，备份根 `.env`、`config/` 与 `data/`。其中包含旧 LLM 配置、人格、多模态配置，以及会话和追踪数据库，作为升级与回退的依据。
> 2. **准备新版程序和部署配置。** 更新代码、依赖及对应启动方式；容器部署同步 `prod.example/` 中的初始化与挂载要求。旧配置中直接填写的认证密钥，先放入根 `.env`，再将配置值改为环境变量引用。
> 3. **初始化并迁移配置。** 源码部署在项目根使用新版 Python 环境运行 `python -m quickquip.llm.config_cli init`；Windows 懒人包和容器的执行方式见[初始化与升级](docs/admin/llm-configuration.md#初始化与升级)。首次初始化自动迁移旧 TOML，保留源文件，并在 `data/llm-config-migration/` 保存资产备份和迁移报告。已有独立人格和多模态配置继续使用；需要提取的旧内联配置写入对应文件。
> 4. **检查迁移结果。** 查看报告，核对渠道、默认模型、人格及各渠道的模型价格。默认请求 Profile 按协议采用 OpenCode 2（Chat）、Codex（Responses）、Claude Code（Anthropic）和 Gemini CLI（Gemini）；使用手工请求体、请求头或本地模板的部署，按[Profile 说明](docs/admin/client-fingerprints.md)检查兼容性。初始化遇到受管字段冲突时，按[迁移冲突流程](docs/admin/llm-configuration.md#首次迁移的-profile-字段冲突)处理后重试。
> 5. **启动并确认生效。** 启动新版 Bot 和 Web Admin，确认 Bot 已加载发布配置，再在常用会话验证一次模型回复。后续配置修改需先“保存草稿”，再“应用到 Bot”，等待实际运行版本更新。模型验证按渠道计费。
>
> **定价变化：** 价格按“渠道 + 模型 ID”维护。迁移会转换可归属的旧价格，并在报告中列出移除项；升级后补齐需要的价格，重新导出配置时使用新版 JSON 格式。
>
> **回退至 1.16.1：** 先停止新版 Bot 和 Web，恢复 1.16.1 程序及迁移前的 TOML、人格和多模态配置。升级后修改的 LLM 配置保留在新数据库中，回退使用迁移前备份；新库到旧 TOML 的自动反向迁移未提供。
>
> **已使用 1.16.2 开发版：** 配置库为 schema 1／2 的部署，需停服备份后用新版运行 `python -m quickquip.llm.config_cli init --services-stopped` 升至 schema 3。
>
> **回退后再次升级：** 回退运行旧版本后，先停服并备份当前会话库，按[再次升级步骤](docs/admin/llm-configuration.md#回退旧版本后再次升级)重置 Session 身份字段，保留消息与存档。

### 新增

- **LLM 配置数据库**：提供修订草稿、独立应用、发布快照、JSON 导入导出与预览、历史恢复和一致备份；后台展示草稿、已发布与 Bot 实际加载版本。
- **持久会话身份**：聊天会话身份跨轮与重启延续，私聊归档恢复保留原会话；新建或清空会话建立新身份。
- **客户端请求 Profile**：新增可编辑 TOML 模板和渠道选择，内置 QuickQuip、OpenCode 2、Codex、Claude Code 与 Gemini CLI 策略，支持请求身份、Header、Body、缓存亲和及本地覆盖。
- **会话关联追踪**：HTTP 调用记录关联业务会话身份、模型调用与具体请求尝试，便于排查连续对话、重试和协议问题。
- **请求结构排障指南**：集中说明配置、历史消息、工具回合、Responses 回放及 Trace 的检查方法。

### 变更

- **配置工作台**：按渠道与模型、对话与上下文、工具与技能、报告与路由、模型价格、发布与历史组织；展示参数继承关系，支持模型探测、版本备注、导入预览及冲突反馈。
- **渠道模型定价**：价格面板按渠道分组，支持从模型清单选择及复制价格；费用按实际请求模型匹配，响应中改写模型名时保持原定价。
- **四协议默认请求策略**：采用对应客户端模板，默认选择与显式客户端选择共用本地覆盖；Gemini CLI 使用 Header API Key 鉴权及持久会话模型标识，提供通用兼容模板。
- **配置与资源快照**：新任务使用已应用配置，进行中的任务保持开始时的模型与资源；MCP 改动后，新任务使用新连接，进行中的任务继续使用原连接。
- **响应解压**：支持 Brotli 和 Zstandard 响应解码。
- **部署与教程**：补齐首次启用 LLM、服务器后台访问、正则规则上线、Skill 编写及 MCP 接入的跟做步骤，提供完整练习和预期结果。
- **公开文档规范与发布审查**：统一文档的读者定位、示例、生效步骤及文风要求；普通累积版本按发布专项审查核对升级、交付与集成情况。

### 移除

- LLM 全渠道兜底价格配置，统一按渠道与模型维护。

### 修复

- 修复配置编辑时对象替换或刷新造成编辑状态与选择丢失的问题；配置应用与诊断结果按 Bot 实际任务和加载状态展示。
- 修复私聊归档、清空和会话失效后，迟到工具结果进入错误会话的问题，并结束失效的工具循环。
- 修复历史消息裁剪或删除后残留失效执行记录引用，导致业务会话库升级失败的问题；升级时清理引用并保留执行记录，部署健康检查识别业务存储不可用状态。
- 修复大体积 Trace 数据库重启后首次读取调用索引缓慢的问题，为待完成记录的过期查找增加索引。
- 修复 Windows WebView 启动器的 IPv6 后台访问链接。
- 修复 Windows 首次初始化和备份 LLM 配置数据库时的文件同步错误。
- 配置 CLI 统一输出 UTF-8 JSON，修复 Windows 重定向中文结果时的编码错误。
- Windows 懒人包安装项目版本元数据，使 Bot 版本状态与请求身份使用实际发行版本。
- 私聊开启提示统一推荐 `/start_session`，历史拼写入口继续可用。

### 预置 Skill 变动

self-docs 同步配置管理、客户端 Profile、排障、公开文档规范和教程。升级后可通过 Web Admin 或 `scripts/sync_preset_skills.py` 更新已安装副本，覆盖前自动备份，操作见 [Skill 管理](docs/admin/skills.md)。

### 已知限制

Trace 会随历史请求重复存储内联媒体，多模态请求较多的部署请监测追踪数据库大小；相关存储优化见 [#291](https://github.com/3aKHP/QuickQuip/issues/291)。真实渠道与 QQ 端到端补验按系列计划安排到 1.16.5。

## [1.16.1] - 2026-10-10

本版补全 **Skill 管理与部署持久化、群聊引用回复与真实艾特、四协议思考档位控制**，并改善 Responses 历史回放的连续性与预算估算。

**升级说明**：

- 使用 release 布局部署时，请同步 `prod.example/` 中的部署脚本和 compose 模板。Skill 目录位于部署根的共享 `skills/`，bot 只读挂载、Web Admin 读写挂载；首次部署自动从旧 release 的目录供给已有 Skill。后续部署保留已有文件，已安装 Skill 的更新与删除通过 Web Admin 或手动维护。回滚保留共享目录；回滚到使用 release 内目录的旧模板时，该版本使用其原有 Skill 副本。
- 群聊 LLM 的引用回复和名字艾特默认开启；可分别用 `/disable llm_quote_reply`、`/disable llm_at_mention` 关闭。同一成员的重复艾特默认冷却 600 秒，可通过 `[runtime] mention_cooldown_seconds` 调整。
- Responses 原生回放的 owner 指纹移除思考档位维度。升级前按旧规则写入的 Loop 使用通用历史投影；升级后生成的 Loop 按新指纹校验，切档时保持原生回放。
- Bash 部署驱动使用 `--dry-run`、`--status` 等 GNU 长选项；调用方需替换旧的 `-DryRun`、`-Status` 等单破折号别名。PowerShell 驱动参数形式保持不变。

### 新增

- **Skill 管理页**：Web Admin 提供已安装 Skill 的列表、详情、文件在线编辑与删除，支持从本地 ZIP、文件夹或 GitHub 仓库链接安装。导入前展示检查报告和脚本许可提示，写操作记录审计日志。
- **预置 Skill 对齐**：自动检测已安装副本与当前预置版本的差异，在日志和 `/skill list` 中提示；新增 `scripts/sync_preset_skills.py` 报告与同步工具，Web Admin 支持勾选同步，覆盖前自动备份。部署驱动自动执行漂移报告。
- **引用回复**：群聊 LLM 回复引用触发它的消息，覆盖主动召唤与消息触发的被动唤醒；分段发送时首段携带引用，协议端显式拒绝引用时回退发送正文。
- **名字艾特**：AI 回复中的 `@名字` 可按群内身份、别名和群名片解析为真实艾特；无法唯一识别时保留文字，重复通知受冷却保护。
- **运行时思考档位**：新增 `/llm effort <档位>`，支持 `low / medium / high / xhigh / max / ultra` 六档，按群或私聊持久化覆盖；`status` 查看当前档位及来源，`default` 或 `clear` 恢复跟随 provider 配置。群内变更要求管理权限，查询开放。
- **思考档位 Web 配置面**：“群 LLM”页提供会话覆盖，“配置”页提供 provider 默认档的结构化编辑。provider 配置保存后通过 `/llm reload` 或重启生效，会话覆盖保留。

### 变更

- **四协议思考控制**：`reasoning_effort` 统一适配 OpenAI Chat、Claude、Gemini 和 OpenAI Responses，按协议与模型转换为思考参数并调整档位；兼容端点也按映射下发。上游不支持会话覆盖档时，用 `/llm effort default` 恢复跟随 provider；provider 配置档也不受支持时，清除其 `reasoning_effort` 并执行 `/llm reload`。Claude 思考开启时省略非默认温度，旧式预算无法满足最小要求时省略思考参数。
- **Responses 切档回放**：思考档位独立于 owner 身份，混档历史保留原生密文，每条记录按生成档位分别估算预算。
- **Skill 共享目录**：Web 安装成果对 bot 可见，跨容器重建和后续部署保留；部署时将新增 Skill 非破坏性合并进共享目录。
- **Skill 页面体验**：安装作为主要操作，删除位于详情区；预置同步面板按待处理状态显示，提示、表格选中态与全站组件规范对齐。

### 移除

- Bash 部署驱动的 PowerShell 风格单破折号参数别名，统一使用 GNU 长选项。

### 修复

- 修复 Skill 管理面写入容器临时目录造成 bot 不可见、重建后安装成果丢失的问题，并补齐共享目录合并的权限处理与迁移顺序。
- 修复 Responses reasoning 密文统一预留导致历史预算过早耗尽的问题，改为按来源思考档位和密文字节下限估算。
- 修复 Codex 形态中转的 `ultra` 档位被网关拒绝的问题，该 profile 自动映射为 `max`。
- 修复工具循环后续轮次的思考档位透传与预算回落口径，保证会话覆盖贯穿模型调用。
- 修复 Web Admin 思考档位保存、刷新失败的反馈与配置面板同步。
- 修复预置 Skill 同步与并发安装交错时误删完整目录的问题，同名写操作共享锁，失败仅清理自身暂存目录。
- 修复 Skill 与配置编辑器的迟到响应串写，以及保存期间新输入被误标为已保存的问题；Skill 详情刷新保留当前选择与加载状态。
- 修复本地文件夹安装入口未启用目录选择，以及 Windows、Docker 发行物缺少预置同步工具的问题；同步工具支持源码和懒人包的目录布局。
- 修复文件夹导入请求误用 ZIP 编码预算的问题，合法的 32MiB 多文件清单可完整摄取，解码体积超限仍被拒绝。
- 修复回滚历史版本时被未使用的共享 Skill 目录权限阻断的问题，按目标 compose 挂载决定是否同步。
- 修复空发送回执被计入艾特冷却的问题，未确认送达时保留后续通知机会。
- 修复 Responses 当前工具循环丢失实际生成档位的问题，provider 额外参数覆盖档位时，续接预算按实际下发档位检查。

### 安全

- Skill 资源在线保存使用独占创建的随机临时文件，防止目录中已有临时文件符号链接导致写入逃逸出 Skill 目录。

### 预置 Skill 变动

本版增强预置 Skill 的漂移检测、同步与管理能力，随附的 self-docs 文档副本已更新。源码或 Windows 部署者可先运行 `python scripts/sync_preset_skills.py` 查看状态，再运行 `python scripts/sync_preset_skills.py --apply` 对齐；Windows 懒人包使用内置的 `python\python.exe`。也可在 Web Admin 的 Skill 页确认并同步。Docker 部署通过 Web Admin 维护容器挂载的共享目录。同步覆盖前自动备份，同步后的内容在后续请求中生效。

## [1.16.0] - 2026-09-26

本版两大主题：**Responses 协议接入与 Skill 系统落地**，辅以模型生图直送群聊、全局管理员身份、会话纪元可视化看板，以及长生成期间的一组稳定性修复（事件循环卡死、并发轮次记账丢失、中转流容错）。

**升级说明**：生产部署以 deploy-v4.sh --migrate 迁移时 skills/ 目录已纳入基线捕获（否则新增的 compose bind mount 会中止迁移）；风格家族改名后（claude_family→gemini_family、zhipu_family→general），沿用旧家族名的部署需同步改名，否则对应 provider 不再注入风格段；Windows 懒人包首启自动复制 skills.example/ 到 skills/（与 personas 同款先例）。

### 新增

- **OpenAI Responses 协议后端**：provider 配置 protocol = "openai_responses" 即可接入官方 /v1/responses 或 Codex 形态中转；新增 provider 级 reasoning_effort 思考档位（六档，超出后端支持自动降档），独立于仅对 claude/gemini 生效的 thinking_budget；不配置新协议时三协议既有行为完全不变。
- **Responses 跨轮原生回放**：同 provider/model/档位/端点的会话以原生形态回放历史（含 reasoning 密文），保留完整推理连续性；切换任一维度自动降级为通用投影，历史损坏按既有阶梯兜底。
- **Skill 系统**：skills/ 目录放置技能包后，描述清单常驻系统提示，AI 遇到匹配请求自行激活，按需读取参考资料、检索内容或执行脚本；脚本在无 shell、不继承 bot 凭证的隔离最小环境运行，超时与输出上限可配置；未部署任何 Skill 时实例行为与此前完全一致。新增 /skill list 命令与 [skills] 配置段。
- **预置官方 Skill**：self-docs（AI 基于内置文档副本回答用法、命令与配置问题）与 host-healthcheck（AI 汇报主机负载、内存与磁盘健康），按需从 skills.example/ 复制启用。
- **模型生图直送群聊**：Responses 内置生图与 Gemini 系图片输出作为回复附件直接发送（共用既有外发通道与限流，正文照常），此前该场景直接报「LLM 调用失败」。
- **全局管理员身份**：config/admins.toml 配置、热重载，跨群只认 QQ 号，不持群管理角色也可使用管理员命令；是后续高危工具的权限底座。
- **纪元可视化看板**：Web Admin「纪元」页以锯齿时间轴、窗口构成条、信封六段 token 分解与冷场倒计时呈现会话记忆运行态，锚点推进事件落库，排障「bot 为什么忘了」不再翻日志。

### 变更

- **唤醒模块内部结构整改**：约 1200 行单文件拆分为包并收敛依赖方向，无用户可见行为变化，配置与对外契约不变。
- **LLM 回复主链结构整改**：身份信封编排与回复链装配从巨型 service 模块下沉拆分，无用户可见行为变化。
- **LLM 服务第二批结构整改**：单发命令入口与当轮图像预处理阶段下沉，无用户可见行为变化。
- **风格家族按模型谱系重命名并重做立场画像**：claude_family→gemini_family、zhipu_family→general；openai_family 重写为成员立场画像（身份锚定、短回复、无助手报告腔）；空画像为合法占位不再每次启动报错；沿用旧家族名的部署需同步改名。
- **self-docs 内置文档扩容**：收录 CODE_OF_CONDUCT、协作者说明、Issue/PR 模板与生产运维脚本文档等 docs/ 之外全部公开 Markdown。
- **Windows 懒人包携带预置 Skill**：skills.example/ 随包发布并首启自动复制到 skills/（与 personas 同款先例），官方预置 Skill 不再需要手动下载。

### 修复

- **Skill 检索灾难性回溯（ReDoS）加固**：检索正则新增相邻可空量化链与量词总数静态拦截、匹配引擎调用级超时中断与总时间预算三层防御，修复可被一句群消息诱导冻结整个 bot 的问题（生产试运行中实际发生过，表现为单核 100%、全群无响应）。
- **管理后台「最近动作」排序稳定化**：微秒时间戳并列时按入队次序决胜，最老动作不再偶发挤进最近窗口。
- **中转 keepalive 容错**：Codex 形态中转在长生成（如内置生图）期间下发的 keepalive 帧不再被误判为流损坏报错（按中转能力位启用，公共端点仍严格拒绝）。
- **引用大图可识别**：内联媒体预算由 2MB 上调至 5MB，超限图片自动降采样重编码压入额度后再发送，不再静默丢弃；修复引用教材扫描、长截图时模型「看得见 [附图] 标记却收不到图」。
- **游戏域显示名降级链**：排行榜与对局播报不再显示裸 QQ 号，按身份降级链渲染显示名（内部仍以 QQ 号记账，不受影响）。
- **原生生图期间事件循环卡死**：SSE 捕获层对多 MB 单行事件的逐字符重扫为 O(n²) 同步阻塞；改扫描偏移后同场景毫秒级，解析收尾移入线程池。
- **同群并发轮次记账丢失**：同 scope 轮次改经串行闸门排队，被动插话排队超 60 秒自动取消（主动 @、私聊与定时触发不受限）。
- **跟机器人击剑恢复可用**：LLOneBot 的 @ 消息带昵称扩展字段，旧解析只认裸形态；现段解析优先、raw 回退兼容两种形态，/profile 同款隐患一并修复。
- **判定链路预算耗尽失败分类**：reasoning 模型耗尽输出预算时按本轮无可判定结果安静跳过，不再以 ERROR 全堆栈刷日志，判定语义保持 fail-closed；quick_judge 输出预算改走 max_tokens 配置。
- **定时工具 schema 修正**：schedule 工具描述字符串因隐式拼接尾逗号变成单元组，启用该 opt-in 工具时向 provider 发出数组形态 schema；已修正并为全部注册工具加 schema 类型守护。

### 移除

- 本周期无移除项。

## [1.15.4] - 2026-09-14

本版围绕**群成员身份认人**：艾特与各周期报告中的成员提及统一改按群级身份表渲染为标准身份，被艾特但未发言的成员档案自动注入当轮上下文，记忆、语录与留言中的数字艾特与 CQ 码残留一并清理，报告对机器人自身发言改以第一人称叙述。

**升级说明**：记忆、语录与留言新增正文片段列与成员引用索引，应用启动自动迁移数据库结构，旧正文经兼容读取照常展示、无需人工操作；如需让历史记录也按新口径展示，可执行 `python scripts/backfill_record_identities.py`（默认只读预览，确认后 `--apply` 写入，支持备份恢复）。

### 新增

- **艾特档案自动注入**：群友艾特了某位已登记成员、但对方近期没说话时，该成员的标准身份、别名与备注会自动附在当轮上下文里，模型无需对方发言即可正确认人；改名不影响识别（按 QQ 号配对）。
- 身份资料文件（`identities.yaml`）缺失、存在但为空模板、正常加载的条目数，现在都会在日志中留有记录，部署排障可直接核对。

### 变更

- **@ 提及按标准身份渲染**：消息里的艾特（含引用与合并转发内容）现在按群级身份表渲染为「@标准身份」；群级身份表此前只在发言人标签上生效，艾特与落库正文一直走全局表。
- 未登记成员被艾特时，自动查询其当前群名片并以「@名片」呈现（带缓存，查询失败才回退数字形态）。
- 模型认人规则从「QQ 号优先」改为「标准身份（名字）优先」，QQ 号仅作同名成员的区分后缀。
- 每日总结、周报、月报与每日播报中的发言者，登记成员现在以标准身份呈现（改名者不再在报告里裂成多个人）；同名不同人时自动附 QQ 号区分。
- 记忆、语录与留言统一正文检索、人物志与模型记忆读取的成员口径，提及跟随当前标准身份；管理后台支持成员引用编辑与原文查看。
- `/forget` 记忆删除新增 `#编号` 精确删除；关键词命中同名成员时不再按关键词整批删除，改为列出候选成员并提示改用 QQ 号或 `#编号` 指定。

### 修复

- **群级身份表在消息入口不生效**导致的认人失败与张冠李戴：艾特、转发、引用此前使用全局身份索引，群级登记成员在这些位置全部退化为数字或显示名。
- 修复记忆、语录和留言中的 CQ 码及数字艾特展示残留。
- 模型回复中以 `@QQ 号` 数字形态提及成员时，不再以纯文本发出，发送前自动转换为真实艾特。
- 每日总结与周报/月报对机器人自身消息的叙述改以第一人称认领：此前报告人格会把归档中带 `(bot)` 标记的自家发言当成第三方「群机器人」转述，产生引用自己发言还要「记录在案」的身份漂移；现在聊天记录格式说明明确告知撰写模型 `(bot)` 行出自其所在账号（含当前人格、其他人格与功能播报），需作为自身言行叙述。
- 修复身份资料加载器把模板占位条目当作坏数据的问题：全局身份模板自带的未填写占位条目此前会触发高频加载报错（每条消息处理的身份解析都重复失败并刷日志）；现在此类条目按不存在处理，仅当文档声明了实质条目却解析失败时才报错。

## [1.15.3] - 2026-09-11

本版围绕**定时总结输入层与管理后台可用性**：群月报改为分周预算组装全量输入，日报接入与周报/月报一致的压缩序列化；总结页健康度收敛为链路级汇总并新增生成日志；管理后台各页面全面补充悬浮说明。分段交付开关拆分为中间轮/最终轮两域独立控制，MCP 文本资源正文恢复有界交付。

**升级说明**：月报配置项 `monthly_report.sample_per_day` 移除（按天采样退役），可改配新键 `monthly_report.input_char_budget`（默认 240000）；`/llm delivery` 命令升级为三域语法 `/llm delivery intermediate|final|all <on|off|reset>`，存量按群开关值自动迁移，无需人工处理。

### 变更

- 群月报改为分周预算组装全量输入：上月全量消息经压缩序列化后按自然周公平分配字符预算（平静日整日保留，高活跃日优先用满剩余预算，放不下时等距抽稀），聊天记录带 `【第N周 MM-DD–MM-DD】` 周节标题。`monthly_report.sample_per_day` 移除，新增 `monthly_report.input_char_budget`（默认 240000，最小 8000）；信息覆盖显著高于按天抽稀口径，窄窗模型由级联每跳截断兜底。
- 群日报聊天记录接入与周报/月报相同的压缩序列化器（按天分节、同分钟连发合并、相同消息折叠计数、URL 只留域名并标记机器人发言），忙日输入 token 显著下降；日报/周月报 system prompt 补充成文结构建议，格式说明与注入防护文案抽为共用段，三线口径一致。
- 总结页「生成健康度」收敛为按链路一行汇总（调用/接受率/异常构成/均耗时/成本），报文详情新增「生成日志」折叠区（级联各跳时间点、模型、耗时、token 与 finish_reason）；每次生成携带 run_id 精确归因，历史报文按生成时间窗自动兜底推算。
- 分段交付开关拆分为两枚独立开关：「中间轮发送」（多轮工具回复中非最终轮的过程正文照常发出）与「最终轮分段」（最终长回复按自然段拆成多条）。`/llm delivery` 改为 `/llm delivery intermediate|final|all <on|off|reset>`，`/llm delivery status` 查看两域状态；Web Admin 群设置同步提供两枚开关。原 `agent_delivery_enabled` 配置键仍可读取（按两域同值映射），存量按群开关值自动迁移。

### 新增

- 诊断页「最近动作」历史新增「清空历史」按钮（排队中与执行中的动作保留）。
- 管理后台全面补充悬浮问号说明：各管理页面的术语、指标口径、状态与操作按钮旁新增「?」悬浮解释，悬停或点击即可查看。
- 部署脚本 deploy-v4 统一 POSIX 风格参数并引入版本身份留痕：发布记录带版本号与构建时间戳，`-m` 备注写入运维日志；Bash 与 PowerShell 行为一致。
- 新增社区协作配套文件：`SECURITY.md`（中英对照漏洞上报渠道与支持版本口径）、行为准则、issue 模板（Bug 报告/功能提案/开发备忘）与 PR 模板（内嵌变更分级与验证清单，发布 PR 专用模板覆盖冻结与回灌步骤）。

### 修复

- 修复机器人自发消息可能再次执行群命令或管理命令的问题，群自发消息仅进入聊天归档。
- 统一单次模型请求中用户图片与工具图片的媒体预算及内容去重，优先保留当前消息图片。
- 修复聊天归档初始化失败后的自动恢复，历史回灌明确报告写入失败并支持安全重试；Windows 懒人包随附回灌脚本并校验打包后的迁移入口。
- 总结健康度按正文接受结果统计各链路尝试，保留丢弃调用的成本并标识历史未知结果；修正归档概览的天数统计。
- 修复经 GitHub 等 MCP 工具读取文件正文时被内容安全边界整体扣留的问题：内联文本资源（文本类 MIME）的正文有界交付给模型，二进制内容与链接维持扣留。

## [1.15.2] - 2026-09-09

本版围绕**总结/日报体系**：群聊消息统一为单一归档并全群常开采集，修复日报在 Gemini 系模型上的输出上限击穿问题，群周报改为全量消息压缩序列化后一次成文，并为内联媒体引入统一防护。

**升级说明**：旧的 `daily_msgs/`、`wordcloud_msgs/` 双 JSONL 采集器退役，部署后可执行 `python scripts/backfill_chat_archive.py`（`--dry-run` 可预览）一次性回灌历史数据，确认无误后旧目录可手动清理；机器人自身发言入档需要在 LLOneBot 连接配置开启 `reportSelfMessage` 并重启，未开启时该功能静默无操作。

### 变更

- 群聊消息记录统一为单一聊天归档（`chat_archive.db`，SQLite，全群 always-on、永不删除）：每条消息只写一次，日报、词云、早午晚报、周报/月报与 `/history` 全部从同一归档读取。归档忠于原文（含消息 ID、用户 ID、图片 URL 与数量），多媒体不进入任何消费管线，各消费方保留自己的清洗策略。旧的 `daily_msgs/`、`wordcloud_msgs/` 双 JSONL 采集器退役；部署后可执行 `python scripts/backfill_chat_archive.py` 一次性把历史 JSONL 回灌进归档（按内容去重，`--dry-run` 可预览），回灌完成后旧目录可手动清理。
- 群周报改为全量消息经压缩序列化后一次成文：聊天记录按天分节、同一分钟内的连续发言合并、相同消息连发折叠计数、链接只留域名。周报信息覆盖更完整，输入 token 开销约为原先一半。`weekly_report.sample_per_day` 配置项移除（周报不再按天采样；月报暂保留原策略）。

### 修复

- 群聊图片等内联媒体在发送给 LLM 前统一收口：动图（GIF）自动取首帧转为静态 PNG，相同内容的图片在单次请求内去重，并对内联图片总量引入解码字节预算（默认约 2MB，可在 provider 配置 `max_inline_media_bytes` 调整，0 为不限；超限时按优先级保留靠前的图片，第一张装不下连同其后全部跳过并记录日志）。修复大体积动图 base64 内联撑爆单请求、触发上游网关风控隔离的问题；畸形超大尺寸图片改为安全跳过，不再影响整轮请求。
- 修复群日报在 Gemini 系模型上每晚被 `MAX_TOKENS` 击穿、级联丢弃已生成正文并三倍计费、忙碌日整晚失败的问题：日报输出 token 上限提升至 16384，聊天记录容量上限按级联模型的上下文窗口推导（1M 窗口模型不再被固定 300k 字符卡死，容量未知时保守回退）。级联每跳的模型、完成原因与 token 用量在日志中结构化留档，全败时输出各跳一览；不完整或异常的日报仍一律不放行，由级联换模型兜底。管理后台「总结」页新增「生成健康度」面板（近 7/30 天各链路成功/失败、完成原因分布与成本），用量明细新增 `finish_reason` 字段，失败定位不再依赖 HTTP trace。
- 聊天归档补采机器人自己的群发言：此前机器人发出的消息从未进入归档，导致总结/周期报告缺失机器人参与的部分。自本版起机器人发言照常入档，并在周报/月报的聊天记录中以名字后缀 `(bot)` 标注。

## [1.15.1] - 2026-09-08

本版是 1.15 系列的累积更新：修复 Agent Loop 取消收尾与被动触发记录分类，部署脚本统一为按版本发布的事务式 v4 流程。

**升级说明**：部署脚本重构为 `deploy-v4.sh/.ps1`，按版本目录发布、私有暂存上传、部署锁串行化共享配置更新，启动或健康检查失败时自动恢复上一版本。服务器需要 rsync、flock、Python >= 3.11.8 和 Docker Compose >= 2.27；既有平铺部署首次使用 `-Migrate` 迁移，已迁移环境继续直接执行 `bash prod/deploy-v4.sh`。数据库迁移和外部副作用的回退要求需独立评估。

### 修复

- 取消 LLM 请求时关闭当前执行记录，保留已完成的工具与发送事实，使同会话后续请求继续正常记录并分段交付。
- 群聊被动触发在执行记录与历史档案中显示正确的触发分类，便于查询与排查自动回复。
- 部署脚本支持按版本发布、迁移旧部署与健康验证回滚，统一 Bash 和 PowerShell 行为；上传和切换采用私有暂存与部署锁，失败时恢复本次修改的共享配置并明确报告恢复结果。

## [1.15.0] - 2026-09-07

本版围绕 **Agent Loop 工具对话记录与交付**：保留跨轮工具事实，支持按会话开启分段发送，并按模型容量管理历史重放和请求预算。

### 新增

- LLM 工具对话按执行轮持久化模型正文、工具调用与结果、发送回执，跨轮重放支持 OpenAI、Claude、Gemini 的结构化工具消息及可用的原生内容。管理 API 提供 Loop、Turn、工具状态与交付回执详情。
- 可选逐 Turn 分段交付：每次模型响应的普通正文可先于工具执行发出，长回复按自然段拆分，发送间隔和条数上限可配置。全局默认关闭，可通过 `/llm delivery on/off/reset/status` 或管理后台“群设置”按群、私聊会话覆盖；群聊、私聊、定时消息和无聊唤醒使用统一交付出口。
- 请求输入预算门禁：结合模型上下文窗口、输出预留和估算余量检查实际请求；支持内置常见模型窗口表、显式模型容量，以及 provider 级请求和重放预算覆盖。

### 变更

- 历史重放按预算逐级精简：先剥离原生思考内容，再移除原生副本、收紧工具结果，必要时使用文本档案、摘要或逐出最旧记录。原生内容和工具结构计入请求预算；首轮超限时缩小历史窗口并重建一次。
- 撤回与引用通过发送回执定位分段；私聊归档和恢复保留完整执行轮及记录身份。旧版会话记录在首次打开数据库时自动迁移，执行记录按保留天数、轮数和字节上限清理。
- 部署模板补充依赖文件预检、打包排除和旧部署残留清理；本地巡检二维码渲染可选择具备所需依赖的项目或系统 Python。

### 修复

- 旧版数据库升级时串行执行配置列迁移，避免 Bot 与管理后台并发首次启动因重复加列而使存储不可用。
- 工具历史按当前敏感词表检查，命中内容或输出过滤替换态使用安全文本档案；预算降级持续保留该政策，避免跨轮重新带入已屏蔽原文。
- 群聊现场消息在首轮请求和长上下文缩窗重建中复用同一快照，并按最新历史去重，防止重复消费后丢失近期话题。
- 管理后台对话删除展示排队、执行和失败状态，仅在确认删除后提示成功并刷新关联消息；等待超时可继续查询原任务。
- 分段交付保留请求级发送出口，清除段尾空白并跳过空消息；同会话并发触发的无记录回复保持可见，发送后的消息 ID 正常回填。
- 交付统计只计入携带可信消息 ID 的确认发送；发送失败停止后续生成与工具执行，工具循环达到安全上限时保留中断事实。进程重启补齐未关闭执行轮的终态，恢复过程不重复执行工具。

## [1.14.3] - 2026-09-06

本版主题是**管理后台可用性与自动回复降噪**：四个工作台式页面占满窗口高度、用量页统计区重排、全站术语悬浮解释，以及为所有非命令触发的自动回复引入可配置的触发概率。

### 新增

- 自动回复概率机制：所有非命令触发的自动回复（文字规则、语境规则、时区回复、被动「xxx了」、复读检测、乖女链、接龙、内置游戏、唤醒、显式 LLM 回复）支持配置触发概率 `probability`（0–1，缺省行为不变）。命中后先掷骰再回复，未掷中时保持沉默，不消耗限流配额、不花费 LLM 判定成本；概率可按限流桶或按规则配置，规则级覆盖桶级。
- 两个可选的方差驯化开关（桶级配置，默认关闭）：`suppress_after_hit` 防连发（同一规则同一群命中后接下来 N 次强制沉默）、`pity_step` 保底步进（连哑越多概率越高），收窄纯随机的连发/连哑方差；状态按（规则，群）隔离、私聊按用户隔离，只存内存。
- `chat_rules.toml.example` 按推荐密度预置默认概率，新部署开箱即用：时区回复降半、被动「xxx了」压至四成、bot 跟读复读降四成、泛匹配梗（如新三国系列的日常高频词）压低、特定台词梗保持高响应；斜杠命令、游戏操作、直接 @ 对话不受影响。
- 管理后台全站新增「?」悬浮解释（可复用 `UiInfoTip` 组件，hover/聚焦/点击显示，Esc、点击外部或滚动关闭，气泡不被页面边缘裁切）：覆盖「用量」的轮次信封/纪元窗口/覆盖率等术语、「群 LLM 设置」的触发方式与历史条数、「唤醒管理」的兜底/无聊/阈值参数、「记忆」的 scope 与置信度、「诊断」的风险提示、「调度器」「金币」「牛牛」「对话日志」等页的专有概念。

### 变更

- 管理后台「用量」页顶部统计区重排：全局 KPI（成本/请求/耗时/缓存/未定价）与「每轮均值与覆盖率」拆分为两区，均值区以紧凑行 + 覆盖率进度条呈现，消除数值换行与副文案孤字悬挂；「规则开关」「人格管理」页头补充说明字幕，「总结」页列表增加已发布/未发布状态图例。

### 修复

- 管理后台四个工作台式页面在 PC 端现在占满窗口可用高度，不再固定在最小高度导致下半部分大面积留白。涉及页面：「配置」「资料」「对话日志」「总结」；窄窗口与移动端布局保持原有表现。

## [1.14.2] - 2026-09-05

### 修复

- 调度器监控页的「任务名称」列此前显示的是内部函数名（如 `_auto_save_with_result` 这类下划线开头的闭包限定名）：全部后台定时任务注册时现在显式传入与任务 ID 一致的可读名称，监控页、状态文件与日志全链路同名，排查调度问题时不再需要「脑内翻译」。
- Web 管理后台的全部原生日期/时间输入框（定时消息的「仅一次」触发日期时间、每日触发时间与审计页的起止筛选）替换为统一的日历/时间选择器组件：中文环境下原生日期控件的空值占位符是浏览器固化的「yyyy/mm/日」中英混合格式且无法用 placeholder 定制（1.14.1 拆分日期+时间只消掉了日期时间混排的半截），新组件自带中文占位符、弹层日历、键盘输入与暗色主题适配，输入值格式与既有校验语义完全不变。

## [1.14.1] - 2026-09-05

### 修复

- 定时消息「仅一次」的触发时间输入从单一日期时间控件拆为日期+时间两个选择器：中文环境下原控件空值占位符是「yyyy/mm/日 --:--」混合格式，用户会误以为输入异常；拆分后提交语义与未来时间校验不变。
- 调度器监控补齐后台维护任务的可观测性：持久化自动保存、Web 管理状态同步、操作队列三个任务此前不记录执行结果，页面「上次执行」长期空白——现在与业务任务同标准记录成功/失败；「未执行」状态显式标出，不再与「无记录」混淆。
- 调度任务的最近执行结果改为跨重启保留：bot 重启后监控页「上次执行」不再清零（从既有共享状态文件恢复，无需新文件），停机期间被删除的任务不残留；非 UTF-8 编码或被手工改坏的状态文件按损坏优雅处理，不再中断调度或使监控页报错。

## [1.14.0] - 2026-09-05

本版主题是**前缀缓存与上下文经济**：让 LLM 会话的提示词前缀跨轮字节稳定，各平台的自动前缀缓存从结构性失效转为可稳定命中；同时把上下文的每个组成部分（信封、历史窗口、媒体、现场氛围）拆成独立预算并逐一计量。上下文可用量从约 0.6k token 提升到数千 token，属质量决策——历史上下文的年化成本本就不足挂齿，此前真正的代价是模型每轮都在失忆。配套七张用量账本，每段上下文的成本与利用率在看板上一目了然。

> *该优化面向 provider 侧按「最长公共前缀」自动命中的隐式缓存（DeepSeek、Kimi、MiniMax 等）：前缀逐字节稳定后，跨轮命中从结构性失效转为稳定发生。Gemini 的隐式缓存只在旧请求整体作为新请求前缀（相同或尾部追加）时才命中，而跨轮对话天然尾部发散——本版对其跨轮命中暂无手段。部署前建议先核实所用 provider 承诺（或实测）的缓存 TTL，纪元冷场阈值 `epoch_cold_idle_seconds` 宜设在不高于该 TTL 的水平：超出 TTL 只会让注定全价的轮次继续背满窗口，而略低于 TTL 至多损失几次本可命中的机会。*

### 变更

- LLM 会话的 system prompt 完全静态化：当前时间、节日提示、对话参与成员、持久记忆与词表命中从系统提示词移出，改由每轮 user 消息头部的【轮次上下文】信封携带（时间感知、节日人格、定时任务日期推算行为不变）；此前分钟级时间戳把 Kimi/DeepSeek 等平台的跨轮前缀缓存钉死在平台最小值，移出后稳定前缀显著变长、跨轮缓存命中率提升。用量看板新增「轮次信封」卡片，单列该段每轮全价 token（构建期估算口径）。
- LLM 短期会话从「10 行滚动窗口」改为「会话纪元」机制：每个 群×provider×model 键维护只追加的读取锚点，窗口随对话增长（默认最长 64k token 估算，冷场超过 5 分钟且窗口超 5k 时缩回 4k），纪元内提示词前缀逐字节稳定——此前每轮首条位移让 DeepSeek/Kimi/MiniMax 的自动前缀缓存结构性失效，现在暖轮可稳定命中，且可用上下文从约 0.6k token 提升到数千 token。`/llm context_limit <n>` 语义变为「该群退化为保留最新 n 行的滚动窗」，`reset` 恢复纪元自动管理；`history_max_messages_per_group` 配置废弃（存储裁剪改由纪元锚点驱动，统一上限 2048 行）。`clear_context` 现在连同纪元锚点三件齐清，`/llm persona use` 会按冷场水位前移锚点。用量看板新增「纪元窗口」卡片，单列 history 段每轮 token 估算。
- LLM 媒体与合并转发缓存策略：合并转发文本封顶 4000 字符（超出硬切并标注「已截断」），转发图片不再作为图片本体附带（视觉模型同样不附），消除 trace 中 23k 级转发尖峰与 provider 413 报错；非视觉模型的图注以文本身份落库（`[图片 N 张：…]`），下一轮历史原样复现、前缀缓存不被破坏；provider 图片下载按实例缓存（TTL 10 分钟），工具循环与退避重试不再重复下载同一图片；用量看板新增「图片附件」卡片，单列每轮实际附图数。
- LLM 群聊的群内近期发言从「全量混入上文」改岗为独立【现场】补丁段（增量语义 + 800 token 预算 + 按 message_id 自动去重 history 与当前触发消息），尾巴顺序定型【轮次上下文】→【上文】→【现场】→【当前提问】——补丁不再逐轮全价重复计费，模型也能分清对话与氛围；被动唤醒「看见近期图」不受增量收窄（图源仍走全量快照）；无聊唤醒与定时任务开始落库结构化配对行（【自动唤醒】/【定时消息】摘要，不抽自动记忆，不以伪 QQ 身份渲染），history 不再出现有答无问的孤行；用量看板新增「现场补丁」账本卡片（AVG 即预算利用率）。

### 修复

- 修复用量账本 claude 协议行的口径错标：`input_tokens` 列存的原始上报值是 exclusive（不含缓存读写），标签却恒写 inclusive——朴素命中率对 claude 行可破 100%、SQL 的 exclusive 分支永远走不到；标签改按协议派生并一次性 backfill 全部历史行，看板聚合数值不变。
- 牛牛大作战的未注册指引与用户文档命令表缺少命令斜杠（「发送 注册牛牛」应为「发送 /注册牛牛」，排行命令的私聊提示同病），照提示打字无法触发命令；12 处消息提示、随包文案预设与 `docs/user` 全部牛牛命令表已对齐。

## [1.13.2] - 2026-09-04

### 修复

- 击剑单场变化量过小导致运势影响难以感知：赌注基数由较短方长度的 4%~6% 调整为双方长度几何均值的 10%~15%，失衡对局的补偿下限由 0.3 提升至 0.5，并新增运势乘数上限护栏（默认 30，仅约束极端运势日，PvP 与机器人击剑共用）。新增配置 `fence_stake_mode` / `fence_stake_base_min` / `fence_stake_base_max` / `fence_stake_balance_floor` / `fence_stake_mf_cap`；击剑运势顶档提示文案与实际机制对齐（运势 ≥3 后胜率趋于稳定，运势继续放大输赢幅度）。击剑保持严格零和。
- 发版瞬间两个服务容器并发首次打开同一旧版用量数据库时，后完成表结构快照的一方会对已存在的列重复执行迁移并报错：表现为一条用量记录静默丢失，或 Web Admin 用量看板一次性报错（下次访问自愈，无持久损坏）。迁移循环改为每列执行前重查表结构、重复列视为已存在继续，同时覆盖上次迁移中途退出的半迁移状态。

## [1.13.1] - 2026-09-03

### 修复

- 牛牛大作战自定义文案文件（含 safe 和谐模式与 `niuniu_text_path` 自定义默认）的加载由整字段替换改为逐项覆盖合并：事件按 `name`、长度评价与运势提示按区间、消息字典按键覆盖，未写入文件的条目继承内置默认。此前自定义文件只要包含任意一个打胶/击剑事件，其余内置事件即整体失效——safe 模式下打胶「换蛋期萎缩」实际发生率高达约 44%（设计值 6.3%），镜面翻转、噩梦、赌徒、祝福等打胶事件与击剑的暴击/擦伤/翻盘/滑倒/平局事件完全不出现。

## [1.13.0] - 2026-09-03

### 新增

- LLM provider 支持临时禁用开关（`enabled = false`）：禁用的 provider 不再出现在群聊命令列表、不参与探活与级联回退、切换被拒绝，配置保留、一行恢复。
- gemini provider 可开启内置联网搜索（`builtin_search`）：检索由 provider 侧 grounding 完成，回复自动附带至多 3 条来源；开启后该 provider 的会话不再使用 SearXNG 的 `search_web` 工具。检索成本计入 provider 侧计费。
- 群聊定时消息：管理员可通过 `/schedule` 命令或 Web Admin「定时消息」页面创建定时群消息，支持固定文案与 LLM 动态生成两种类型及一次性任务（触发后自动删除）；群友也可以直接对 bot 说"今晚七点提醒我看 KPL"，由 AI 自行创建提醒任务。LLM 类任务受 `scheduled_message_llm` 规则开关控制，LLM 工具需在 `llm.toml` 的 `[tools]` 中启用 `manage_scheduled_messages`。
- Web Admin「定时消息」页新建/编辑表单改为简易/高级双模式：简易模式用频次（每天/每周/每月/仅一次）加时间、日期选择器自动组装 cron，群号改为从已知群列表勾选；高级模式保留手写 5 段 cron，两种模式可互相切换且内容不丢。「仅一次」任务必须选择未来的触发时间；钉死月/日但今年时刻已过的一次性任务会被后端拒绝，避免静默等到明年才触发（不勾选「一次性任务」则为每年重复的周年提醒）。
- 群语录发言人动态名片解析与按发言人检索：展示语录时结合 QQ 号动态解析最新群名片，对方改名后以"新名片（原：收藏时名片）"形式显示，随机语录、编号查看与搜索结果均已生效；新增 `/quote by 名字或QQ`（别名 `/quote b`）查看某位群友在本群发言的全部语录，支持按最新名片、收藏时名片或 QQ 号检索，最多显示 10 条；Web 管理后台语录列表同步展示发言人的最新名片与 QQ 号。

### 变更

- 「故障化」(/defectify) 归位尖塔公式域（`quickquip.sts`），并改用独立限频桶，不再与 LLM 聊天共享额度——「故障机器人」本是《杀戮尖塔》角色 Defect 的中文名，该命令与 /turmfluch 同属尖塔梗，现同域同构维护。
- 管理控制台视觉翻新：氛围背景升级为全强度粒子光场（品牌色刻度粒子 + 光束 + 圆弧，三层视差纵深，鼠标邻近粒子增亮响应），登录页满强度呈现、控制台内以氛围强度运行；prefers-reduced-motion 渲染静态帧，侧栏提供低动态模式开关。同步松绑设计语言：一次性过渡改用 ease-out 缓动，卡片恢复真实投影与 hover 微浮起，页面标题与节标题拉开字体层级。
- 管理控制台交互反馈增强：标签页切换改为共享组件（选中指示条滑动过渡），按钮图标带 hover 微动效，统计卡数字 count-up 滚动；空态按场景分级，列表与表格加载改用内容形状的 skeleton；功能群组管理四卡合并为单卡 + 标签页；审计/语录/金币/牛牛页面新增头部统计摘要条；确立六域锚点色，页头新增按路由派生的域图标砖，侧栏品牌区升级为 logo + 字标组合；主题切换增加全局颜色过渡，首次访问跟随系统深浅色偏好。修复登录页首次访问误报"登录状态已失效"与本地开发 vite 代理登录 403 的问题。
- LLM 上游自动重试全面覆盖并加入随机抖动：此前仅主聊天链路具备上游 429/5xx 自动退避重试，一次性命令（/defectify 等）、总结、播报、评审、图片预处理等调用遇到上游波动会直接失败；现重试机制内建于 provider 层，所有 LLM 调用路径统一继承，退避延迟加入随机抖动以避免并发请求同步重试。新增 `[runtime] retry_jitter` 配置（默认 0.5，取值 0-1）；原 `retry_max_attempts`（含首次调用）与 `retry_base_delay` 继续有效，热重载即时生效。探活与诊断采样不受重试影响；usage 统计中错误记录按逻辑调用计数（重试吸收的中间失败不再单独计数），单次请求的每次 HTTP 尝试仍可在调用追踪中查看。
- Web Admin「定时任务」页更名为「调度器监控」，副标题注明它是涵盖全部系统任务的只读运行时视图，群聊定时消息请前往「定时消息」页管理，消除两个页面的命名歧义。

### 修复

- Web Admin「定时任务」页在生产部署下始终空白的问题——调度器运行在 bot 进程内，页面现在读取 bot 进程每 30 秒落盘的共享状态文件 `data/cron_jobs.json`。同时修复容器时区：quickquip 与 web-admin 服务新增 `TZ` 环境变量（默认 `Asia/Shanghai`），任务时间与日志时间戳恢复为本地时区。
- 群聊词云与词频统计不再泄露明文 QQ 号：未登记成员的 @ 提及占位符（`@QQ...`）在分词前被清洗；已登记成员的 `@规范名` 提及保留为正常词频信号。
- stdlib logging 未桥接 loguru 的问题：LLM 链路等模块的 INFO 观测日志现在正常进入 stdout 与生产日志文件；httpx/httpcore/uvicorn.access 等逐请求高频日志保持 WARNING 以免刷屏。
- `/llm clear_context` 后模型仍可见最近群聊的问题：此前清空只删除持久会话库，进程内最近消息缓冲（每群最多 20 条、保留 30 分钟）不受影响，构建提示词时仍会拼入上下文。现在清空短期上下文会同时清掉对应会话的内存缓冲，清空立即完全生效；私聊的会话开始、结束（含不存档结束）与恢复存档均走同一条清理路径。清空之后到达的新消息照常进入上下文，旧消息没有任何回填路径。
- 纯图片/引用消息不再从对话历史中丢失：此类消息落库时正文为空、仅带占位符（如"[图片 1 张]"），此前组装上下文时被整体过滤，导致模型看不到"用户发过图"这一事实，且请求中出现连续两条助手消息、破坏消息交替约定。现在占位符消息照常回到上下文，发言者与占位内容均可见。
- 模型状态查询结果补充路由说明：机器人向模型披露自身 provider/model 配置时，附带说明该字段仅表示当前对话的路由；画图、语音、搜索等能力可能由不同模型通道服务，对话人格始终同一，避免模型把不同功能走不同通道误解为对话中"更换过模型"并虚构归因。

## [1.12.2] - 2026-08-28

本版为跨平台发行与部署定型 release（v1.12 系列里程碑版本）：无新功能，主体是 CQ 码注入缺陷类的全面收口、provider 协议健壮性加固与发行/部署链路加固；发布前按里程碑计划在 Windows 懒人包、Windows Docker、Linux Docker、Linux 源码部署四条路径完成全链路验收，并对公开文档逐项校对。维护者可感知收益：协议边界 fail-visible、CQ 注入面清零；部署者可感知收益：四条发行路径均有真实环境证据与已知限制记录。

> **关于版本号**：v1.12.2 向 [Minecraft: Java Edition 1.12.2](https://minecraft.wiki/w/Java_Edition_1.12.2) 致敬。那个 2017 年 9 月发布、只修复了 12 个缺陷的小版本，因足够稳定成了模组社区沿用多年的黄金底座。本版同样不引入新功能、专注于收口与加固——愿它也能被长期安稳地部署下去。

### 变更

- **发行流水线支持 RC 预发布 tag**：release notes 提取把 `v1.12.2-rc.1` 这类预发布 tag 归一化到基础版本段；Docker 的 `1.12`/`1` 浮动 tag 不再被预发布构建顶掉（与 `latest` 同规则）；`.env.example` 补充本地直跑场景的 `ONEBOT_WS_URLS` 注释示例（#146）。

### 修复

- **复读回复保留消息段**：复读指纹与被动规则文本分离，回放复制的 OneBot 消息段而非 CQ 码字符串，规则文本中的 CQ 字面量不再被激活为真实消息段（#138）。
- **CQ 码注入面全面收口**：每日播报与长消息降级改走文本段（array 格式），播报活跃用户昵称在采集侧剔除 `[CQ:...]` 码（#140）；无聊唤醒直发、歌词转发降级（群/私聊）、定时消息与节日问候统一文本段发送，`build_llm_reply_message` 恒返回 Message——#138 同类缺陷的全部 7 处直发点收口完毕（#143）。
- **Gemini 原生工具调用回放**：完整保留并回放 `thoughtSignature`，支持 Bearer 网关鉴权、并行工具批次和工具结果图片的协议安全分离（#136）；修复原生工具请求数组参数缺元素类型被上游拒绝的问题（#137）。
- **provider 协议健壮性三处**：MCP 外部工具声明缺 items 的数组 schema 会被 Gemini 上游 400（#137 只覆盖了内建工具）；Claude 流式路径丢失 redacted_thinking 块导致下一轮回放遭 400；Gemini 工具批次 fail-closed 拒绝时模型的叙述文本会吞掉拒绝提示，现追加提示并记录 warning 日志（#141）。
- **LLM 配置校验可观测性**：显式配置的默认 provider 被剪除后的回退记入 load_error 并显式拒绝服务（fail-visible，与 default_provider 指向不存在 id 的既有语义一致；自动选择的默认值仍静默再回退）；已禁用功能的 model_cascade 不再参与 provider 引用校验，示例 cascade 不再污染新部署的 load_error（#144）。
- **部署与发行加固**：check_bot.sh 移除硬编码 nix store busybox 路径，改容器内 ps → docker top 分级进程探测，探测失效输出 UNKNOWN 而非误报 OFFLINE（消除 llonebot 镜像漂移引起的误报离线告警）；Windows webview 启动器读取 WEB_ADMIN_HOST/WEB_ADMIN_PORT（与 web_api.py 同源默认值，非法端口回退 5104）；懒人包 smoke 增加首启模板清单校验，start.bat 模板缺失输出 WARNING（#145）。
- **RC1 四路径验收修复批**：bot 文件日志不再明文落盘 .env 全部密钥（nonebot 配置 DEBUG dump 被文件日志 INFO 级挡下，#148）；懒人包 ZIP 打包改在冒烟测试之前并对产物做清洁审计，`.env`/`__pycache__`/冒烟残留不再入包，首启门控恢复（#149）；懒人包 Web Admin 经 cmd 重定向启动，不再因 pythonw 无控制台流静默退出，运行日志落 `data\web-admin.log`（#150）；发行镜像随包提供 `/app/plugins`，纯镜像部署（GHCR/compose 自包含模板）首次可正常启动，配套增加 bot 存活 smoke（#151）。
- **验收后收束批**：Web Admin 根路径不再 404——`/` 现重定向到管理台 `/ops/`（Linux Docker 验收发现，#155）；部署脚本增加模板嵌套保护——`cp -r prod.example prod` 误嵌套进已有生产 `prod/` 时中止部署，避免以生产设置运行并外泄运维密钥（源码路径验收发现，#156）。

## [1.12.1] - 2026-08-21

本版为 maintenance / refactor release：一批唤醒与用量修复之外，主体是按 [`docs/dev/style.md`](docs/dev/style.md) 完成的代码规范化拆分——LLM 服务、工具循环、唤醒、总结编排与 Web Admin 前端的模块边界全面收紧，外部行为保持不变。维护者可感知收益：配置/规则/持久化的单一事实来源、跨进程写入一致性、更清晰的模块职责；部署者可感知收益：无迁移负担，配置与数据格式全兼容。

### 新增

- **用量页支持人格维度**：LLM 用量统计新增人格（persona）聚合与筛选，聊天、私聊、日报、播报、周报、月报与自动记忆请求按实际人格归因计量；事件明细显示人格，无可靠来源的调用统一显示后端下发的“(未归因)”标签。

### 变更

- **MCP era 标签统一由服务端下发**：协议时代标签（modern / auto/legacy）后端单源，聊天状态与 Web Admin 一致渲染；用量归因改经公开 Trace 接口。
- **代码规范化拆分（refactor，无行为变化）**：
  - LLM 服务：quick-judge 通道、一次性生成管线、工具发现与结果后处理、MCP 生命周期各自独立成模块；主回复链路的超长函数拆分为图像预处理/历史加载/持久化三段。
  - 唤醒：无聊巡检发送移至适配层，chat 领域零传输；opt-in 群开关持久化统一单一实现，bot 与 Web Admin 跨进程写入不再丢更新。
  - 总结：每日总结/周期报告生成编排下沉 chat 领域层；`/summary now` 报错类型化（文案不变）。
  - 贴吧：服务不再 import 即读盘，实例由组合根持有，登录 CLI 不再有覆盖空池风险。
  - Web Admin 前端：API 层全面类型化并逐字段对齐后端；诊断页/贴吧页/群设置拆分。

### 修复

- **被动唤醒输入去重与语音参与**：当前消息不再同时出现在 prompt 与上下文造成重复；语音转写参与被动唤醒判定；Bot 回复缓存加 30 分钟时效；英文/数字/代码标识符参与相关性快筛。
- **无聊唤醒运行时语义**：扫描周期与冷却分离（新增 `boredom_scan_interval`，保存即生效）；重启后沉寂未知的群不再盲目冒泡；长沉寂门槛不再被状态清理提前满足；取消 opt-in 即时清理状态。
- **quick-judge 失败分类**：技术失败（超时/异常/截断等）与业务 false 区分，技术失败不污染 60 秒判定缓存；诊断日志结构化且脱敏；新增 reasoning 模型预算指引（真实部署验收：完成率 5%→95%+）。
- **用量统计时区统一**：趋势/汇总/明细统一按北京时间（Asia/Shanghai），凌晨记录不再错记前一日；管理端时间不随浏览器时区变化。

## [1.12.0] - 2026-08-18

### 新增

- **SVG 画图（LLM 工具 `draw_svg`）**：启用 LLM 的群里，AI 可以在对话中自主画 SVG 矢量图（梗图、图表、示意图），本地 resvg 渲染成 PNG 直接发到群里，无需任何指令。
  - 启用方式（管理员）：`config/generation.toml` 新增 `[svg]` 段设 `enabled = true`，并在 `config/llm.toml` 的 `[tools] enabled` 中加入 `"draw_svg"`。
  - 渲染在本地完成，不额外消耗图片生成 API；中文字体沿用词云的思源黑体，无需新增部署要求。
  - 两层可选安全防护：默认启用的渲染硬防线（输入约束、清洗、输出尺寸覆盖、子进程资源限制），与默认关闭的 LLM 内容安全裁决（`content_judge`，复用 quick_judge 廉价模型）。
  - 渲染限流：全局每分钟 10 次、单用户每分钟 2 次；单次回复最多发送 3 张图片。
  - 渲染子进程资源硬限制依赖 POSIX `rlimit`，在 Linux 等 POSIX 平台生效；Windows 保留 8 秒墙钟超时兜底。平台与字体说明见 `docs/admin/deployment.md`。

### 变更

- **`[tools] enabled` 支持 append/replace 两种作用模式**：`enabled` 非空时不再整体替换默认白名单（旧语义会把未列入的 MCP 工具一并过滤掉），默认按 `append` 在默认白名单与 MCP 工具之上追加；需要精确白名单的部署显式设置 `enabled_mode = "replace"`；`enabled = []` 的部署行为完全不变。升级后 `enabled` 非空且未设置 `enabled_mode` 的部署会在启动日志收到语义提醒。升级说明见 `docs/admin/configuration.md`。

### 修复

- **用量计量不再阻塞聊天回复**：高并发多群场景下，聊天回复不再等待 LLM 用量计量写库完成，写锁竞争高峰期的回复延迟尖峰消除；进程关停前排空在途计量任务，重启/部署时尾部用量记录不再丢失。
- **成本统计窗口口径对齐**：Web Admin 成本页趋势图与总成本卡片共用同一时间窗下界，趋势合计不再与汇总卡片不一致；计费公式收敛为单一实现。
- **用量错误信息遮蔽请求 URL**：错误信息落库前遮蔽完整请求 URL（可能携带 query 凭据），不再进入数据库与 Web Admin 展示。

## [1.11.1] - 2026-08-12

### 修复

- **Modern MCP 服务器信息恢复显示**：按 MCP 2026-07-28 正式字段读取协商版本和服务器身份，同时兼容早期草案服务器，使 `/llm mcp` 能再次显示 PRTS-MCP 等 modern 服务器的名称与版本号。

## [1.11.0] - 2026-08-11

### 新增

- **LLM 用量与成本计量**：每次 LLM 调用常驻捕获 token/成本/耗时/状态，成本引擎按各家缓存约定归一化计算（Claude exclusive→inclusive 还原、inclusive 减法避免缓存按全价计、修复 Claude cache_write 双算），错误/取消/超时同样留痕；价格由 `llm.toml` 的 `[pricing.models]` 配置，未覆盖模型标记“未定价”。
- **用量归因**：所有 LLM 调用入口携带功能与群维度标签（chat / defectify / turmfluch / vision / summary / profile 等 14 类），为成本按维度分解提供归因基础。
- **Web Admin LLM 用量看板**：统一的 token/cost 总览与明细、成功率、缓存命中率、耗时趋势，支持按 provider/功能/模型/群四维分解与筛选，可下钻到请求级明细；旧用量数据库启动时自动迁移并保留历史记录。
- **Provider 级 1h prompt-cache TTL**：provider 可配置 `cache_ttl` 启用 1 小时扩展缓存；群聊两次请求间隔常超 5 分钟默认窗口，1h 缓存可显著提升命中率、降低成本。

### 变更

- **LLM 定价改为 provider 级覆盖**：`[pricing.models."provider_id/model"]` 支持按 provider 填写实际计费价（如中转价），未命中时回退模型官方价默认值。
- **用量看板 ECharts 视觉改版**：趋势图与维度分布图升级为 ECharts 图表（完整坐标轴、十字线悬浮提示、90 天数据滚轮缩放），点击分布图条形可直接下钻筛选；请求明细补充四桶 token、成本分项、定价置信度等完整计量字段；筛选维度选项在筛选后保持完整，不再塌缩。

### 修复

- **cache/thinking token 解析补全**：Claude/OpenAI/Gemini 的 cache 与 thinking token 此前被丢弃，开启 `prompt_caching` 后成本无法正确核算；现已完整解析进 `LLMResponse`。
- **`/llm mcp` 群聊状态信息披露**：strict modern 不再显示重复的 modern/modern 标签；状态输出不再回显 MCP 配置 URL（缺少服务器身份信息时改用中性的 serverInfo 名称）；Web Admin MCP 面板新增协议时代标签与协商版本展示。
- **MCP 聊天输出边界加固**：错误信息只显示故障类别（如连接超时、认证失败），服务器返回的原始文本、名称与协议版本经单行化与 URL/CQ 码清洗后才允许进入群聊；MCP 工具调用的错误文本在进入 LLM 上下文前同样做 URL 遮罩。

## [1.10.2] - 2026-08-09

### 修复

- **贴吧采集启动失败**：v1.10.1 的 `collect_threads` 误将 `storage_state` 传给 `launch_persistent_context`（该参数仅 `new_context` 支持），导致 `TypeError`、后台同步任务崩溃、贴吧同步完全失效；改为启动持久 context 后用 `add_cookies` 注入登录态。

## [1.10.1] - 2026-08-09

### 修复

- **贴吧爬虫临时 profile I/O 抖动**：`collect_threads` 改用持久 `user_data_dir`（替代每次 `launch` 建删临时 profile），并以跨进程文件锁串行化 bot 与 web-admin 容器对同一 profile 的并发访问，消除曾主导容器累计块写入与内存峰值的 I/O 抖动。

## [1.10.0] - 2026-08-08

### 新增

- **杀戮尖塔“xxx了”公式化回复模块**：基于两代卡牌/遗物名词表，被动捕获群友整句“X了”用 LLM 映射到最近的真名回复，并提供 `/turmfluch` 命令把任意内容提炼成“名了”；独立 `sts` 顶层域，可扩展更多公式。被动路径走 `[triggers.quick_judge]` 专用便宜模型。
- **MCP 工具图片交付**：支持将 MCP 工具返回的图片安全交付给视觉模型，并为非视觉模型提供受控转述或降级提示。
- **MCP 双协议纪元支持**：per-server `negotiation` 配置（legacy/auto/modern），同一进程可同时连接 legacy 和 modern (2026-07-28) MCP Server。

### 变更

- MCP stale-session 404 现在触发有界重连（只读请求重试 ≤2 次，tools/call 不重放），而非无差别失败。
- MCP `_connect_with_retry` 改为按失败类型分类重试：auth/config/4xx 不重试，timeout/5xx 仍重试。
- MCP `_describe_server` 对 HTTP/SSE URL 脱敏（去除 query string），异常消息经 URL 清洗后才进入 status 和日志。
- MCP alias 冲突改为 fail-closed：冲突的 binding 全部不注册并标记 config 错误，不再静默覆盖。
- MCP status JSON 和 `/llm mcp status` 增加 negotiation、era、failure_kind、negotiated_protocol_version 字段。

### 修复

- **LLM 命令输出截断**：`/defectify`、`/turmfluch` 和被动“xxx了”的 `max_output_tokens` 硬上限（512/64）在推理模型上被 `reasoning_content` 耗尽，导致实际输出被截断；现统一使用 provider 自己的 `max_output_tokens`。
- **被动“xxx了”频繁 HTTP Request was cancelled**：应用层 `asyncio.wait_for` 超时（12s）短于 provider HTTP 超时（45s），提前取消了携带 ~1644 token 词表 system prompt 的合法请求；已移除应用层超时，由 provider HTTP 超时做唯一守卫。
- 多模态相关文本链路现已复用部署级敏感词过滤器，覆盖图片、语音和音乐生成提示词、自动歌词、图片转述以及故障化输入输出。
- 加固 MCP 非文本工具结果处理，避免未支持的图片、资源和媒体 payload 进入模型文本。

## [1.9.7] - 2026-08-03

### 新增

- **Web Admin 展示运行版本**：概览页新增 QuickQuip 版本信息，版本号由项目元数据统一提供，便于部署核验与问题排查。

### 变更

- **重写 Web Admin 的 LLM Trace**：按 Agent Tool Loop 分组并保留每次 HTTP 尝试，可按需查看格式化 JSON、实际传输内容和请求头；流式响应按 Provider 协议重建为完整响应对象，同时保留可选 SSE 原文，并移除旧版独立 Trace 页面。

### 修复

- **恢复 Docker 发布镜像的前端构建**：前端构建阶段现在会复制项目版本源文件，既避免发布镜像构建失败，也确保 Web Admin 嵌入正确版本号。
- **完善 LLM Trace 日志维护**：迁移到 SQLite 后，旧版 JSONL 文件继续遵守 14 天保留策略；临时 Trace 存储使用隔离的维护日志，读取路径也会触发每日清理，避免测试或自定义存储误删真实运行数据。
- **增强 LLM Trace 数据库并发初始化**：多个进程或实例同时首次启用 SQLite WAL 时会有界重试瞬时锁冲突，避免迁移阶段偶发 `database is locked`。
- **首次检查即可恢复中断任务**：Web Admin 动作队列在进程启动后的第一次检查中即可回收超时停留在 `running` 状态的任务，不再受进程运行时长影响。

## [1.9.6] - 2026-07-17

### 修复

- **LLM 图片理解按主模型能力正确路由**：视觉主模型直接接收原图，不再重复调用前置视觉模型并混入转述文本，消除双重图像解释导致的严重幻觉；非视觉主模型现在会转述被动唤醒携带的近期图片，并为当前、引用、转发和近期图片保留来源编号。前置识别缺失、返回空内容或任一图片失败时会终止本轮，避免主模型在没有图像信息时猜测。
- **前置图片识别增加资源边界**：单轮最多处理 5 张图片，单图转述最多输出 2048 token，注入主模型的转述文本同时受单图和总字符上限保护；健康检查会拒绝把已声明的非视觉模型配置成前置视觉模型。

## [1.9.5] - 2026-07-17

### 修复

- **部署脚本失败时如实上报退出码**：`prod.example/deploy-v4.sh` 的步骤执行器此前在任何失败场景都显示 `(exit 0)`（`!` 取反吞掉了真实退出码），现如实显示真实退出码（如 ssh/scp 连接失败为 255），避免掩盖部署故障的真实原因。

## [1.9.4] - 2026-07-14

### 新增

- **跨平台运维工具链**：生产部署/巡检脚本补充 Linux 等价物（`prod.example/deploy-v4.sh`、`check_bot_local.sh`，与既有 Windows `.ps1` 并存）；新增基于 uv 的跨平台 pre-push hook 模板（push 前自动跑 ruff + 前端 type-check + 配置校验 + pytest，本地镜像 CI）。

### 变更

- **推荐开发环境从 Windows 迁至 Linux（WSL2）**：`CLAUDE.md` / `CONTRIBUTING.md` 的 canonical 版本本地化为 Linux + uv，Windows 降级为本地覆盖（`CLAUDE.local.windows.example`）。Python 环境统一用 uv 管理，日常命令改用 `.venv/bin/python` 直接调用（不再 `uv run`，避免触发 uv 项目模式生成 `uv.lock`，后者已永久 gitignore）。
- **前端构建工具链由 npm 迁移至 pnpm，Node 运行时从已 EOL 的 20 升到 24 LTS**：CI、根 `Dockerfile`、pre-push hook 与部署脚本同步切换；贡献者构建前端改用 pnpm（Node 20 已于 2026-04 EOL）。生产服务器不涉及——前端在开发者本机构建为静态产物上传，服务器只跑纯 Python 镜像 + bind-mount `dist/`，从未跑 Node。

> “变量解析被Powershell咬了一口。”“刚刚这条命令被Powershell绊了一下。”“Powershell的转义有点娇气，我写个ps1脚本。” ——From Codex
>
> 再也不会这样了。让Powershell带着Here-String一起见鬼去吧。

## [1.9.3] - 2026-07-02

### 新增

- **`/llm probe` 命令与 Web Admin provider 探活**：并发探活所有 provider（每个发一条 max_tokens=1 的请求），报告可达性与延迟。按需触发即每次计费，api_key 未设置的 provider 自动跳过——不做静默的后台定时探活（静默扣费是大忌）。Web Admin 诊断页同步加入“探活 Provider”按钮，与命令对等。
- **Web Admin 配置保存按文件返回生效方式**：`awakening`/`chat_rules` 保存即自动重载（`chat_rules` 新接入 `rules_reload`），`llm` 引导手动 reload，`generation`/`games`/`niuniu_text*` 如实提示需重启——不再一律“需重启 bot 才会生效”。

### 变更

- **`/llm reload` 收紧为仅管理员 + 重载后探活**：原先无权限守卫，现与 `/llm mcp reload` 对齐；并在重载后探活当前会话实际生效的 provider/model、回显结果，补上 reload 后的可达性验证闭环。
- **`llm` 配置保存不再自动触发 reload**：`llm_reload` 会触发 MCP 全量重连且 llm 配置影响面大，改为前端引导用户到诊断页手动 reload（注：`reload_runtime` 本身不探活、不涉及计费）。

## [1.9.2] - 2026-06-30

### 变更

- **搜索后端配置梳理**：生产运维模板不再内置 SearXNG（改为显式声明外部依赖，匹配真实部署），与终端用户的开箱即用自包含模板职责分离，消除“搜索到底走哪”的长期混乱。

### 移除

- **搜索后端死代码清理**：删除早期遗留的独立 SearXNG 编排文件、Tavily 内嵌空壳（从未接入 `search_web`）以及未被代码读取的后端选择配置——均为 v1.0.0 搜索工具重排后未清干净的残留。

## [1.9.1] - 2026-06-29

### 新增

- **Web Admin 适配群周报与群月报**：群组页新增“群周报”“群月报”卡片，可按群开关并立即生成；总结页加入日/周/月切换，查阅与删除历史报告，与每日总结共享同一套回看交互。
- **主动唤醒携带群内近期图片**：被动/无聊触发主动发言时，现在会注入群内最近发过的少量图片，让主动发言基于更完整的群内现场，而非仅当前触发消息里的图片。
- **牛牛大作战：数值算法抽离 + 离线模拟沙箱**：数值计算抽离为独立纯函数模块，并新增离线模拟沙箱（可复现历史数值场景、扫描参数），为后续数值调整提供可验证的工具。
- **牛牛大作战：与机器人击剑**：新增独立玩法，纯娱乐性质——长期数学期望为 0（胜负各半），运势只影响波动幅度不影响期望。

### 变更

- **牛牛大作战数值重设计**：
  - 真人击剑改为**严格零和**（赢家所得 = 输家所失），消除原非零和转移凭空创造/销毁数值的通胀/通缩。
  - 打胶凹侧“萎缩”改为 **sublinear 加深**，消除原乘性翻倍导致的指数级数值爆炸。
  - 运势改为**幂压缩**（`luck^0.75`）：中位运势行为不变，仅温和化极端运势的实际影响。
  - 平局改为**两败俱伤**（双方各损少量）：作为有意的非零和破例，略微抵消打胶正期望带来的总量通胀。
  - shrinkage/nightmare 惩罚事件权重调低，减少连续触发。
- **牛牛大作战消息显示**：运势值与时间在消息侧格式化（round 到 2 位 + 本地时区），内部计算仍保留完整精度。

### 修复

- **牛牛大作战：运势不再放大固定惩罚**：shrinkage/nightmare 等固定惩罚事件不再受运势影响——“神运”不再加重惩罚力度。
- **LLM 图片下载容错**：请求中单张图片下载失败不再拖垮整次回复（改为跳过该图并继续），避免过期/失效图片链接让整个对话失败。

## [1.9.0] - 2026-06-26

### 新增

- **群周报与群月报**：每周一/每月 1 日自动生成上一周期的群聊回顾，发到群里。与每日日报相互独立，可单独开启。
  - 数据源复用词云采集（`wordcloud_msgs`，always-on 不删除），按天均匀采样后套用每日日报同款 LLM 管线，保证覆盖全周期同时控制成本。
  - 周报覆盖上周（ISO 周号标识，如 `2026-W24`），月报覆盖上月（年月标识，如 `2026-06`），prompt 引导覆盖热词趋势、活跃成员、群内大事记等结构化回顾。
  - 命令 `/summary weekly on|off|status|now` 与 `/summary monthly on|off|status|now`，与现有 `/summary` 日报子命令向后兼容（支持中文别名 `周报`/`月报`）。
  - 配置项 `[weekly_report]` / `[monthly_report]`，含 cron、min_messages、length_hint、sample_per_day、model_cascade。
- **语音合成新增本地 TTS 协议**：`[audio]` 段新增两种 protocol，覆盖各类本地/自建 TTS 服务，`/tts` 命令链路自动接入：
  - `openai_tts`：OpenAI TTS 兼容协议（`POST /audio/speech`），一个 handler 同时适配 edge-tts / GPT-SoVITS / piper 等本地服务的 OpenAI 兼容包装。`api_key_env` 可省略，本地无鉴权时不附加 Authorization 头。
  - `http_tts`：原始 HTTP POST 协议，请求体字段从 model 的 `extra_body` 模板派生，支持 `{text}` / `{voice}` 占位符替换，适配非 OpenAI 格式的本地服务（`__path` / `__method` 为内部控制字段）。
  - 本地协议的音色查询：若 model 在 `extra_body.voices` 配置了静态列表，`/tts voices` 可返回；否则返回空而不报错。
- **Web Admin 视觉语言升级**：引入“QQ 蓝主导 + 青/琥珀辅助色 + 玻璃光场”的设计体系，借鉴 4sljq 主站设计语言并克制适配后台场景：
  - 设计 token 全面扩展：新增青/琥珀辅助色、Inter 字体栈（含 display 标题字）、玻璃层（shell-glass）、光场层（粒子/鼠标辉光）、机械缓动（linear/steps 替代 cubic-bezier）、日志/trace 专用色板等约 40 个 token。
  - 新增氛围层组件：`ParticleBackground`（克制强度的蓝青粒子光场，约为展示站 1/3 强度）、`MouseGlow`（跟随鼠标的蓝青锥形光晕）、`StatusBar`（顶部状态条，显示工作域路径 + CST 时钟 + 在线心跳）。
  - 新增路由切换动效：`page-shell` 三态过渡（前进/后退/切换）+ route trace sweep（换页时顶部一道蓝青光带横扫）。
  - 新增 `useTheme` composable，抽离主题逻辑。
  - 新增 `public/brand.svg`，统一品牌标识引用。

### 变更

- **Web Admin 外壳玻璃化**：侧栏（domain rail + section panel）、移动端顶栏、抽屉、Toast 化为半透玻璃（`backdrop-filter`）浮于光场之上；内容区（卡片/表格/表单）保持实色以保证长时间阅读可读性。
- **设计基调收敛**：圆角从 6/8/20px 收敛到 4/6/12px；卡片 hover 从浮起投影改为描边式（`0 0 0 1px`）；缓动全局改为 linear/steps 营造机械精确感。
- **品牌标识去重**：`LoginView` / `AppNav` 内联的品牌 SVG（两份共 16 处硬编码渐变 stop-color）抽取为 `public/brand.svg` 单文件 `<img>` 引用。
- **硬编码颜色 token 化**：清理 11 个视图 + 2 个组件中绕过设计系统的约 40 处硬编码颜色，统一到 `--qq-*` token（含日志色板、trace 边框、品牌蓝边框、遮罩、强调态文字色等）。
- `generation/config.py` 四模式（image/audio/music/asr）配置解析去重：`resolve_model` 统一到 `_ResolveModelMixin`，providers/models 解析骨架统一到 `_read_generation_section_data`。对外 import 路径与解析行为不变。
- `command_parts/common.py`（470 行杂物模块）按主题拆分到 `_chat_utils` / `_fortune` / `_content` / `_parsing` / `_formatting` 五个子模块，原路径退化为 re-export shim。同时修复 `is_admin` / `strip_command_name` 的跨层 import 遗留（从 `app.message_pipeline` 改为直接从 `common.event_utils` 导入）。对外 import 路径不变。
- `llm/store.py`（645 行单类）按业务域拆分到 `store_parts/` 子包：基础设施（连接/schema/守卫）→ `_StoreBase`，会话消息/记忆/归档/群设置各自独立为 mixin。对外 import 路径与 SQL 行为不变。
- **群周报/月报发布改为每日轮询**：`publish_cron` 从“每周一/每月 1 日”改为“每天 10:00”，使 generate 成功但 publish 失败的报告能在次日自动补发，不再等到下个周期（原周报延迟一周、月报延迟一个月才补发）。
- **周报/月报命令层错误处理改用自定义异常类**：`/summary weekly|monthly now` 的失败原因（未开启 / 冷却中 / 生成失败）改用专用异常类型向命令层传递，替代原先对 RuntimeError 消息做子串匹配的脆方案，避免无关错误被误判为这三种情况导致提示错乱。
- Web Admin 启动内存占用优化：10 个 route 文件的 `message_pipeline` 顶层 import 改为 handler 内懒导入，避免启动时实例化 9 个 bot 专属单例（复读检测/接龙/jieba/wordcloud/游戏等），预计 VmHWM 从 ~111MB 降至 ~40MB。

## [1.8.9] - 2026-06-18

> *“为什么版本号是 1.8.9 而不是 1.8.2？”*
> *和当年的 1.7.10 一样，我们在向那个方块游戏致敬。1.8.9 不是一个带来新内容的版本，而是 1.8 系列最坚实、最稳定的收尾——无数服务器和 mod 长期驻留于此。QuickQuip 的 1.8.9 也是如此：不发新功能，而是清偿技术债，引入工程规范，让代码库从“能跑”走向“能维护”。*

### 变更

- **引入工程规范基准**：新增 `docs/dev/style.md`，作为代码架构硬原则的事实参考（单一职责、400 行预警线、分层纪律、抽取触发条件、反模式清单、重构节奏）。该文档从 GPS-Plane 项目的开发规范本地化而来。
- **LLM 模块大文件拆解（纯内部重构，对外 import 路径不变）**：
  - `llm/provider.py`（1277 行）拆分为 `provider/` 包：`trace.py`（trace 基础设施）、`base.py`（基类 + 数据类 + 共享工具）、`openai.py` / `claude.py` / `gemini.py`（三个协议实现）、`factory.py`。三个 ProviderClient 的 `complete()` 方法逐字节相同，上提至基类。
  - `llm/mcp.py`（1023 行）拆分为 `mcp/` 包：`types.py`（数据类 + 纯函数）、`transport.py`（Transport ABC + Stdio/HTTP/Sse 传输）、`jsonrpc.py`（JSON-RPC 2.0 会话）、`client.py`（客户端 + 多服务器管理器）。依赖方向严格单向。
  - `llm/service.py`（1320 行）降至 1009 行：auto-memory 子域独立为 `AutoMemoryMixin`，群/私聊差异化策略独立为 `ScopeMixin`，工具发现策略下沉至 `ToolMixin`，8 个重复常量统一到 `service_parts/constants.py`。
  - `llm/prompting.py`（803 行）降至 660 行：删除 4 个 deprecated 函数（零生产引用），7 段 persona 渲染收敛为共享辅助函数。
- **跨层违规修复**：`app/message_pipeline.py` 的 4 个纯工具函数（`is_admin` / `is_self_message` / `strip_command_name` / `get_sender_name`）迁至 `common/event_utils.py`，消除适配器层跨层 import app 装配模块的反模式。原路径通过 re-export 保持兼容。
- `_is_tool_discovery_enabled` 在工具发现判定中重复调用 `_get_enabled_tool_names` 达 5 次以上（每次重建列表），该方法位于每条 LLM 回复的热路径。现已缓存为单次调用。

### 修复

- `JsonRpcSession.request` 在 task 被取消时泄漏 future（`CancelledError` 跳过超时异常处理，pending future 未清理）。`_reader_loop` 的 `_fail_pending` 此前在 except 和 finally 中双重调用且丢失具体异常信息。

## [1.8.1] - 2026-06-14

### 变更

- LLM provider 网络层从 `urllib` 迁移到 `httpx.AsyncClient`，实现真正的全小写 wire-format header（httpx 保留用户传入的 header 键原样，而 urllib 会在发送时 Title-Case 化）。OpenAI / Claude / Gemini 三个协议统一受益，SSE 流式解析改用原生异步 `aiter_lines`，图片下载、超时与代理行为保持等价。
- Claude 协议指纹基于真实 claude-cli 2.1.150 抓包完整校准：User-Agent 对齐 `claude-cli/2.1.150 (external, cli)`，`anthropic-beta` 集合逐字对齐抓包的 7 个特性标记，补齐 `?beta=true` query param、`accept` 头，`x-stainless-os` 改为按宿主 OS 动态探测（Windows/Linux/macOS）。
- `accept-encoding` 声明为 `gzip, deflate`（真实 CC 声明 `br, zstd` 但 httpx 无 brotli/zstandard 依赖无法解码，声明不支持的编码会导致响应体乱码）。
- 修复 `user_agent` 配置字段与 `headers` 中的 `User-Agent` 同时设置时产生重复 header 键的问题（KHPilot Bot CR 发现）。

## [1.8.0] - 2026-06-09

### 变更

- 代码库迁移至 src layout 并成为可安装包（`pip install`），消除“工作目录恰好可导入”的隐式依赖；生产部署改为镜像内安装 + 源码挂载热更新的混合模式，开发与发布路径更清晰。

## [1.7.10] - 2026-05-28

> *“为什么版本号从 1.7.1 直接跳到了 1.7.10？”*
> *在那个著名的方块游戏里，1.7.10 象征着最坚实的基础设施与最繁荣的 Mod 生态。今天，QuickQuip 也迎来了属于它的 1.7.10。*
> *我们终于彻底清偿了从 0.x 时代积累至今的“开发与生产环境高度耦合”的技术债。它终于成为了一款真正意义上“开箱即用”的机器人框架。*

### 变更

- **Docker 镜像真正可用**：GHCR 分发镜像全面补齐了 Playwright 浏览器内核、Docker CLI、Web Admin 前端构建产物及资料示例目录。公开的 compose 示例已修正为可直接拉取的小写镜像名，并修复了容器内 SearXNG 地址注入的问题。
- **Windows 懒人包开箱即用**：启动入口全面升级为 `start.bat`。现已直接打包内置 Playwright Chromium，首次运行会自动生成 `.env`、常用配置、persona 及资料文件，并贴心提示补齐必要配置。告别繁琐的手动初始化！
- **生产环境与配置解耦**：生产运维模板正式迁移至 `prod.example/`，真实生产目录隔离至私有 `prod/`；QuickQuip 应用环境变量现已统一从项目根目录的 `.env` 读取，逻辑更加清晰。
- **贴吧组件入口调整**：贴吧登录态续签入口规范化，改为 `python -m quickquip.tieba.login`。

## [1.7.1] - 2026-05-27

### 修复

- 群聊唤醒延长现在只由显式 LLM 触发打开，并过滤图片-only、CQ-only 与短语气词；兴趣、兜底、相关性、答疑和无聊唤醒不会造成后续普通消息连续响应。
- 唤醒触发会向模型提供内部原因提示，同时避免把触发说明写入 LLM 对话历史。
- 被动唤醒可在延长、兴趣、相关性和答疑场景下携带当前触发消息的少量图片，兜底和无聊唤醒不注入图片。

## [1.7.0] - 2026-05-27

### 新增

- 群聊唤醒模块：新增唤醒延长、兴趣话题、相关性判定、答疑判定、无聊唤醒、兜底概率六类主动响应入口；配置集中在 `config/awakening.toml`，群内通过 `/awakening` 查看状态并管理规则开关。
- Web 管理后台唤醒页支持按群编辑唤醒延长、兜底概率、无聊唤醒、相关性判定和答疑判定参数，保存后通知 bot 重载规则配置。

### 变更

- 推荐 OneBot V11 基座从 NapCat 迁移至 LLBot：更新 compose 示例模板、部署文档、README；新增迁移指南 `docs/admin/migration-napcat-to-llbot.md`。NapCat 近期因 DLL 注入特征遭腾讯高强度风控（频繁 KickedOffLine / 静默掐断），LLBot 使用 PMHQ 外部内存 Hook 规避检测

### 修复

- `/llm reload` 现在会同步刷新敏感词过滤器；`config/sensitive_words.toml` 继续仅通过服务器本地文件或部署流程维护，不在 Web Admin 中回显或编辑。
- Web Admin 唤醒参数保存后会通知 bot 重载 `config/awakening.toml`，并移除 API 响应中的服务端配置路径。
- Web Admin 诊断页健康检查改由 bot 侧动作队列执行；动作队列启用 WAL，并会回收长时间停留在 `running` 的中断任务。

## [1.6.1] - 2026-05-22

### 变更

- Claude 协议线格式对齐：新增 `x-app: cli` 默认头、`auth_method` 配置项（api_key / bearer）、`prompt_caching` 支持（system prompt / 末尾消息块 / 末尾 tool 定义注入 `cache_control` 标记）

## [1.6.0] - 2026-05-22

### 新增

- LLM Provider 代理支持：`ProviderConfig` 新增 `proxy` 字段，可选 HTTP(S) 代理地址

### 变更

- 启动链熔断：单文件配置错误不再导致全集群崩溃。Persona TOML 单文件隔离、chat_rules 原子替换、provider 验证 per-entry 容错、llm.toml 顶层解析兜底、LLMService 懒加载
- 运行时降级：vocab/identity 文件读取容错、7 个 SQLite store 统一加入 `_unavailable` 守卫、分组词表/身份缓存 OrderedDict 驱逐、LLM Trace 按日期轮转
- 语义验证：model_cascade 与 image_preprocessing.provider_id 跨引用校验，缺失时追加到 load_error 而非静默失败
- Web Admin 配置保存后通知 reload（响应注入 reload_required，前端展示操作提示）
- 记忆库脏 tags_json 记录保护、auto_memory turn 计数器 LRU 淘汰

## [1.5.0] - 2026-05-19

### 新增

- LLM 流量敏感词过滤：输入/输出/历史三处接入两级（block/soft）敏感词匹配，基于 Aho-Corasick 自动机。命中日志只记录类别和 SHA-256 前缀哈希，不记录原文。规避 LLM 提供商网关层审核风险（如 DeepSeek `Content Exists Risk`）
- 敏感词过滤器健康检查：`/llm health` 报告新增 `sensitive_filter` 检查项（三态 summary），Web Admin 新增只读端点 `GET /api/sensitive-filter/status`
- 工具调用层敏感词扫描：工具调用前扫描 arguments 拒绝执行，执行后扫描结果进行 scrub/替换。修复群友消息合规但 LLM 自主搜索拉回违规内容的高危路径

## [1.4.5] - 2026-05-18

### 新增

- 牛牛文案模式切换：TOML 驱动多套文案预设（`default`/`safe`），`/牛牛文案 [模式名]` 按群切换
- 牛牛 RPM 限流：`glue_rpm_limit`/`fence_rpm_limit`/`rpm_window_seconds` 按群限制频率
- Web Admin 牛牛面板文案管理：查看可用模式、设置群组模式

### 修复

- 前端移动端适配全面翻新：iOS Safari 输入框缩放修复、表格横向滑动、刘海屏适配、toast 位置调整
- 前端响应式断点统一：消除碎片化断点（720/760/780→767），定义 4 个标准设计令牌
- 配置编辑页布局优化：缩窄面板、编辑器头部压缩为单行
- 总结页行高修复、配置列表 `overflow: hidden` 滚动修复

## [1.4.4] - 2026-05-10

### 新增

- Web 管理后台日志页拆分：`实时日志`、`LLM Trace`、`日志归档` 三个独立标签页
- 诊断页收缩：只保留样本请求与文本规则回归测试，原始 trace 迁入 `LLM Trace`

### 变更

- 牛牛打胶改为 sqrt 尺度：变化量 `∝ √|L|`，系统变为均值回归过程，移除惩罚性回归压力机制
- 打胶基础系数 0.1→0.4，事件数值大幅放宽
- arrested 事件权重 6→2（触发率 7.9%→2.8%），CD 180s→60s
- 击剑数值幅度大幅提升：重写主伤害公式为比值制 balance，`fence_luck` 扩展为全面幅度乘数

## [1.4.3] - 2026-05-09

- 群设置页扩充可见范围：同时展示近期活跃群和已有覆盖配置的群

### 修复

- 引用合并转发识别不稳：递归展开节点和图片，保留发言者身份信息
- 引用身份串台：提示词明确区分“当前提问者”和“引用发送者”
- 引用机器人自身发言：提示词标记“机器人自己”，不再套用普通人物身份
- 每日播报异常截断：提高输出 token 上限，非正常结束时继续尝试级联模型
- 牛牛负数回归过冲：负数长度回归时不再穿过 0 反向冲出

## [1.4.2] - 2026-05-09

- 配置与路径收口：LLM/generation 配置加载共享 helper，`config/*.toml`/`data/*.db`/资料目录路径集中到公共常量
- 跨层路径整理：Web route、消息管线与 LLM 运行时改为从统一路径模块取值
- 引用合并转发回捞失效：修正 `get_forward_msg` 的参数路径

## [1.4.1] - 2026-05-09

- 适配层与 LLM 运行时结构拆分：`commands.py` 收束为聚合注册入口，命令域迁入 `command_parts/`；`LLMService` 拆出 `service_parts/`
- LLM 常量集中管理：`service_parts/` 共享常量收束到单一来源
- 贴吧命令注册整理：`reset_stats` 与 `tieba_peek` 注册和处理逻辑重新靠拢

## [1.4.0] - 2026-05-09

- 共享状态所有权收口：统一 `GameScores` 实例来源，避免多份运行时缓存同时写入
- SQLite 生命周期补齐：`OfflineMessageStore` 与 `GroupQuoteStore` 增加显式关闭路径
- xdist 测试兼容性：持久化 store 改为惰性初始化，减少并行测试下副作用与资源争抢

## [1.3.2] - 2026-05-08

> [!WARNING]
> 此版本彻底移除了对旧版前端 frontend-v1 的支持。如果你在部署脚本或 Docker 编排中引用了 `/ops/v1/` 路径或 `frontend-v1/dist` 卷挂载，请在本版升级前移除相关配置。

### 新增

- 牛牛打胶事件重做：从 5 个扩展至 11 个（新增 lucky_day/mirror/blessing/gambler/zen/frenzy/nightmare），移除急速惩罚陷阱
- 牛牛击剑事件系统：7 种事件（critical/glancing/reversal/slip/draw/dominate/succubus_devour），各独立伤害倍率和文案
- 魅魔吞噬真实窃取对手长度（min(|a|,|b|)×15%），输家损失 ×1.5；牛头人支配从吞噬拆分
- 无牛牛目标击剑加权随机事件（拒绝/强制注册/自伤）
- 机器人击剑：自动生成幻影牛牛，随机长度不持久化，专属文案
- 牛牛数值上下限放宽：衰减率降低（3%→1%），硬下限解除（-100→-1M），growth 基准提升（200→500）
- Web Admin 用户详情页显示击剑运势，前端运势阈值适配新分布（3.0/1.0/0.3）
- 牛牛模块 103 个单元测试覆盖全部子模块

### 变更

- 打胶/击剑全部数值参数化为 `NiuNiuConfig`（29 个 TOML 可调字段）
- 击剑伤害浮点数精度修复：乘法完成后一次性 round
- 长度评论文案扩展：新增 ＜-1000 和 ＞1000 两档极端区间

### 修复

- 审计日志 IP 恒为 `172.20.0.1`：替换为 `X-Forwarded-For` 感知的 `get_client_ip()`
- 击剑 @ 机器人时 @ 提取失败：改为优先从 `event.raw_message` 提取
- 打胶消息 diff 不匹配：运势乘算后数值与实际变化不一致
- 防守方牛头人腰斩/魅魔吞噬未触发：特殊效果现在正确激活
- 注册时全表扫描：改用 `COUNT + OFFSET` 替代全量排序
- 牛牛三种排行体系：新增自然数值排行和绝对值排行，负数用户不再显示排名 -1
- 语录系统升级：per-group 顺序编号、按编号定点查看、关键词搜索、Web 端管理界面；旧数据库自动迁移

### 移除

- frontend-v1 废弃：移除旧版 SPA 前端全部挂载点

## [1.3.1] - 2026-05-07

- 前端品牌设计：v6-fluid 双月牙流体标志，应用于侧边栏、登录页、favicon
- 前端精致度提升：eyebrow 排版优化、多层阴影叠加、导航项 :active 反馈、过渡曲线 cubic-bezier
- Vue 3 Composition API 全面迁移，全局 base.css 抽离，新增 Dashboard 概览页

## [1.3.0] - 2026-05-06

### 新增

- 金币经济系统：SQLite 持久化金币账户，每日签到连击、好感度成长、金币排行，原子事务保护
- 21 点（Blackjack）：bot 坐庄硬 17 停牌，支持 Blackjack 判定和平局退款，最多 8 人
- 俄罗斯轮盘：7 槽弹仓随机排列，存活概率实时更新
- 牛牛大作战：持久化 RPG，注册随机初始长度、打胶加权事件引擎（5 种事件/6 档评论）、击剑胜率公式、排行/CD 系统
- 游戏配置文件化：`config/games.toml` 统一管理全部游戏参数，缺失文件回退默认值
- `quickquip/games/` 独立子目录，与 llm/generation/tieba 同级
- Web Admin 游戏管理：金币面板 + 牛牛面板，配置编辑器支持 `games.toml`
- 游戏文档三层体系：群友向 / 部署向 / 开发向

### 变更

- `BaseGame.start()` 新增可选 `start_arg` 参数
- `GameScores` / `GameRegistry` / `NumberBombGame` 从 `quickquip/chat/` 迁移至 `quickquip/games/`

## [1.2.1] - 2026-05-05

### 新增

- 前端工程重构：Design Token 体系（暗色/亮色双主题）、响应式布局（768px 断点）、15 视图卡片化、UI 组件标准化、视图过渡动画
- Web Admin 操作审计：SQLite 审计日志（`data/audit.db`），覆盖 7 类变更操作，支持按类型/时间过滤和分页浏览
- 定时任务看板：聚合 cron job 状态，展示触发器、下次执行时间、最近结果，30s 自动刷新
- MCP server 状态看板：展示连接状态、传输方式、工具清单；bot 通过共享卷 `data/mcp_status.json` 向 web-admin 透传真实状态
- MCP server 级工具过滤：`include_tools` / `exclude_tools` 字段，兼容旧 `allowed_tools`
- 节日自动化：内置 6 个节日检测（公历+农历，`lunardate`），命中时注入节日人设附录并发送问候
- 数字炸弹游戏：`/game start 数字炸弹`，1-1000 猜数字，60s 超时，`/game score` 排行榜；`BaseGame` + `GameRegistry` 扩展接口
- 每日总结 Markdown 渲染：`marked` + `DOMPurify` 安全渲染

### 变更

- 前端视觉语言完善（Design Token 化、组件标准化）
- 文档全面脱敏：私有路径/域名替换为通用描述

### 修复

- 数字炸弹积分记录从 `user_id` 修正为 `at_user_id`（获胜者）
- 定时任务看板中 scheduled_message 任务在 bot 不可用时不误报为“成功”
- 节日 cron 任务补充 `record_job_result` 执行追踪，与其他定时任务在状态看板中一致
- MCP 看板及新标签页缺失图标（Server/Clock/ShieldCheck/ChevronLeft/ChevronRight）已注册
- 未使用 import 清理（`game_registry.py` 的 `field`、`game_scores.py` 的 `Optional`），CI ruff 报错消除

## [1.2.0] - 2026-05-03

> 此版本本应为 v1.1.1（v1.1 的增量补丁），因工程失误标记为 v1.2.0。ROADMAP 原定 v1.2 范围的 6 项功能不受影响，将在后续版本中交付。

- LLM 工具发现：新增 `tool_search` / `tool_list` 元工具与 `discovery_mode` 配置，初始只暴露常驻工具，其余按需搜索/加载，降低大批 MCP 工具的提示词占用

## [1.1.0] - 2026-05-01

### 新增

- 自动记忆抽取保守重做：攒批触发（每 10 轮）、多轮上下文、固定置信度 0.5、质量门槛（用户 ≥ 8 字且助手 ≥ 20 字）、双向 min 分母去重
- 自动记忆认人：抽取 prompt 接收 `canonical_name`，记忆内容强制以群友名开头
- 自动记忆去重：仅查 `scope=”user”` 库，避免被其他用户记忆挤出候选集
- 图像预处理抽象接口：`ImagePreprocessor` ABC，预留 OCR/多模态转述钩子点
- `LLMSceneMessage` 场景块中间表示：bot 回复间的连续人类发言归入统一场景
- Web 管理后台“资料”页：在线编辑 `vocab.yaml` / `identities.yaml` 及群级覆盖文件
- ASR 语音理解：OneBot V11 `record` 消息转写为文字注入 LLM，支持 OpenAI-compatible transcription

### 变更

- LLM 提示词组装重构：统一为 `身份（QQ 号）：内容` 格式，历史按 bot 回复边界分组为场景块
- LLM 会话落库新增 `raw_content` 列，保留原始轮次文本（含引用/转发上下文）
- System prompt 瘦身：移除重复的“当前提问者”段，参与者列表简化为纯名称
- `/profile @某人` 支持 short/middle/long/full 四档长度
- `config/generation.toml` 新增 `[asr]` 配置区块

### 修复

- LLM 上下文交替：修正 `build_messages()` 中连续 `role=”user”` 问题，合并到同一 user message 用 `【上文】`/`【当前提问】` 区分
- LLM 图片输入：非视觉模型先经图片预处理转述再移除图片 URL
- `/quote random`：优先返回最近未输出过的语录，减少重复
- `/profile` 数据收集修复、at 解析回退、解除对 `daily_summary.model_cascade` 的依赖
- `/music` 歌词改走合并转发消息，群聊不再刷屏

## [1.0.1] - 2026-04-27

### 新增

- TypeScript 严格模式迁移：前端 33 文件全量 TS，`strict: true`，`vue-tsc --noEmit` 零错误
- Windows 懒人包 WebView 窗口化：`pywebview` + WebView2 原生窗口，未安装时回落浏览器
- LLM 健康检查模块：覆盖 10 个检查项，verbose 模式可探测延迟；`/llm health` 命令与 `get_health_status` 工具可调用

### 修复

- DeepSeek thinking mode `reasoning_content` 未传回导致 HTTP 400：响应解析提取 reasoning_content 并 round-trip 回请求体
- 私有部署 `llm_about` volume 挂载目标修正为 `/app/llm_about`
- 前端诊断页：样本探测补 `stream: false`，回归测试补空输入保护，API 增强错误详情格式化

### 变更

- `frontend/package.json` 移除 `openapi-typescript` devDependency，消除 TS6 与 TS5 peer dependency 冲突
- 全仓文档重构：README 从 644 行精简至 191 行，建立按读者角色分区的文档体系（user/admin/dev）

## [1.0.0] - 2026-04-24

### 新增

- 搜索工具语义化重排：`search_web` 硬编码走 SearXNG，Tavily 能力完全走 MCP 侧细粒度工具
- 自动联网判定：`[triggers.auto_search]` 配置开关，LLM 需要时主动调用搜索
- LLM 诊断工具：Web admin “诊断”标签页，样本请求 + JSON trace + 文本规则回归测试
- Windows 懒人包：GitHub Actions 构建嵌入式 Python 3.11 + 一键启动脚本
- GHCR Docker 镜像：多阶段生产镜像 + `docker-compose.example.yml` 完整部署模板
- 分群词表与身份覆盖：`llm_about/{群号}/` 目录自动合并，分群条目覆盖全局同名项

### 变更

- 前端全部迁移到 `<script setup>` 语法
- `llm_about` 资料目录迁移到仓库根目录

## [0.9.2] - 2026-04-23

### 新增

- `/draw` 配置重构：`[[image_generation.providers]]` 嵌套 models 结构，与 LLM provider 对齐；支持按模型 ID 选择
- `/draw` 图生图/图文生图：引用图片 + 自带图片采集为输入，`openai_images` 自动切换 edits 端点，`gemini_imagen` 以 inlineData 注入
- `/draw` 新增 `--size` / `--quality` 参数 + `image_gen` 限流桶 + 提示词 `prompt_blocklist` 预审查
- MiniMax Image-01 支持：`protocol = "minimax_images"`
- Claude extended thinking：解析 thinking/redacted_thinking 内容块，工具调用轮次回填 thinking blocks

### 修复

- 火山方舟 Seedream `/draw` 404：独立 provider 配置后路径正确
- `_post_json_with_fallback` 遗漏 `OSError`/`JSONDecodeError` 处理，已补全

## [0.9.1] - 2026-04-22

### 新增

- `/profile @某人`：群友人物卡，收集消息统计、长期记忆、近期发言，以 persona 口吻合成人物志
- `/find <关键词>`：全文搜索本群最近 30 天历史消息，返回最新 5 条匹配
- `/quote`：群语录库，引用收藏 + 随机翻出（SQLite 持久化）
- 轻娱乐命令族：`/roll`、`/choose`、`/fortune`、`/vote`
- 离线留言 `/tell`：@某人捎话，目标下次发言自动送达；SQLite 持久化
- `/draw` 图片生成：支持 `openai_images`（DALL-E/GPT Image/火山方舟 Seedream）和 `gemini_imagen` 两种协议
- `ProviderConfig` 新增四个字段：`aliases`（模型别名）、`user_agent`（自定义 UA）、`extra_body`（额外请求体字段）、`fallback_urls`（备用地址列表，5xx 自动切换）
- `/llm use <provider>` 可省略模型名，自动使用 `default_model`

### 变更

- `/llm use` 参数改为 `<provider> [model]`（model 可选）

### 修复

- 引用合并转发 + @bot 时 bot 看不见被引用内容：`extract_forward_content` 新增 reply 回退，`render_message_for_llm` 补 forward 占位

## [0.9.0] - 2026-04-21

### 新增

- 保守版自动记忆抽取：LLM 对话结束后后台异步判定并提取长期事实写入记忆库（source="auto"），与主对话完全隔离
- personas 热重载：`/reload_personas` 仅重读 personas 配置，不触发 provider/MCP/runtime 重载
- chat_rules 热重载：`/reload_rules` 就地重载 `chat_rules.toml` 并重建所有派生缓存，解析失败时保留原状态
- 限流窗口按规则自定义：每条限流桶可选 `window = N` 字段

### 修复

- Gemini 思维链泄漏：跳过 `thought=True` 的 part，防止内心独白被拼到回复正文
- Gemini 工具调用 400 错误：新增 `sanitize_gemini_schema()` 按白名单裁剪 MCP 工具参数 schema，过滤 Gemini 不识别的 JSON Schema 关键字

### 变更

- `group_settings` 表新增 `auto_memory_enabled` 列，保持旧 db 兼容
- 修正 `quick_judge()` 中 `default_provider` 的读取路径
- `extract_json_object()` 抽为通用工具，auto_memory 与 context_rules 共享
- 新增 `.gitattributes`：强制 `text=auto eol=lf`，Windows 脚本保留 CRLF

## [0.8.1] - 2026-04-21

### 新增

- MCP `sse` transport：经典 HTTP+SSE 协议，GET 事件流 + POST 请求，支持 headers 鉴权
- MCP sidecar POC：mcp-proxy 封装 stdio-only 镜像暴露为 SSE 服务，替代 DooD docker transport
- MCP 客户端重构：协议层与传输层解耦，新增 Transport 抽象基类 + JsonRpcSession + StdioTransport / StreamableHttpTransport / SseTransport
- `MCPClientManager.sync()` 启动重试：每个 server 最多 3 次、间隔 2s，兜底 compose 冷启动竞态
- Web 管理后台贴吧图片代理：`GET /ops/api/tieba/imgproxy` 绕开百度跨域限制
- Web 管理后台贴吧手动同步：SSE 流式进度 + `on_progress` 回调，实时日志面板
- 合并转发消息 LLM 支持：自动拉取并格式化子消息为编号列表注入上下文

### 变更

- 测试套件整体重构：193 个独立 pytest 用例替代旧的 2840 行断言式脚本，共享 fixtures 模块化
- CI 工作流替换为可复用 `_tests.yml` 模板，新增 concurrency + timeout + frontend job
- 彻底移除 DooD 支持：删除 `mount_docker_socket` 字段与 Docker socket 挂载；`transport = "docker"` 仅用于裸机
- 默认 MCP 清单清理：仅保留 `prts_wiki`（http），其余社区 server 注释保留

### 修复

- `context_rules.py` 的 4 个 E402 lint 错误：import 归位到文件顶端

## [0.8.0] - 2026-04-17

### 新增

- 限流规则 `scope` 字段：`group`（默认，按群独立分桶）与 `global`（跨群共享），LLM/搜索/爬虫标为 global
- Web 管理后台词云标签页：群选择 + 时间窗切换 + 生成，CPU 密集步骤走 `asyncio.to_thread`
- Web 管理后台贴吧标签页：只读浏览缓存帖吧与帖子，关键词过滤与详情 overlay
- Web 管理后台限流标签页：每规则独立卡片，进度条 + 用户排行，5s 自动刷新，快照前自动 prune 过期时间戳
- Web 管理后台群 LLM 标签页：9 字段按群覆盖设置，三态语义（跟随默认/开/关），仅变更字段 PUT
- Web 管理后台对话标签页：浏览 `llm.db` 会话，按群聊/私聊/归档分类，游标翻页与关键词过滤，可逐条删除
- Web 管理后台配置标签页多文件编辑器：`llm.toml` + `chat_rules.toml` 在线编辑，白名单防路径穿越
- Web 管理后台人格标签页：`config/personas/` 文件 CRUD，TOML 校验 + filelock 并发写入保护
- vue-router 4 集成（hash 模式）：深链接与浏览器前进后退支持
- 语境感知回复 `context_rules`：regex 首筛后做 `regex_context` 或 `llm_context` 二次判定，LLM 判定带超时和 TTL 缓存
- `LLMService.quick_judge`：极速 LLM 判定（不走群配置/不注入记忆/不启用工具）
- 合并转发消息 LLM 支持：自动拉取并格式化子消息为编号列表注入上下文
- 《新三国》梗默认入库：18 条直接 rules + 7 条 context_rules

### 变更

- `KeyedRateLimiter` 内部存储升级为 `(rule_name, bucket_key)` 复合键，按 scope 分桶
- `resolve_reply` / `build_reply` 改为 async，新增 `recent_context` 参数透传

### 修复

- `ntk_longerduo` priority 从 83 抬至 95，避免被低优先级规则截胡
- `SWITCHABLE_RULES` 动态并入 text/context/chain 三类规则名，修复规则开关页缺失问题

## [0.7.0] - 2026-04-16

### 新增

- Web 管理前台设计升级：CSS 变量设计系统、通用 UI 组件库、配置驱动导航、模块化 API 层、响应式布局与移动端适配
- 每日早中晚报 `daily_briefing`：按群开启早报(08:00)/午报(12:00)/晚报(22:00)，消息量不足时自动退回模板播报
- Web 管理后台 `web_api.py` + FastAPI + Vue 3 SPA：消息统计、规则开关、群组管理端点，构建产物 serve 在 `/ops/`
- Web 管理后台 session 登录鉴权：HttpOnly cookie，`WEB_ADMIN_PASSWORD` / `WEB_ADMIN_SESSION_TTL_HOURS` 环境变量
- MCP docker transport 支持 `pull_policy` 配置项（always/missing/never）
- `/llm mcp reload` 命令：强制 pull 最新镜像并重连
- 词云功能 `/wordcloud`：支持 today/week/month/year 四个时间窗，jieba 分词 + wordcloud 渲染
- 人格配置支持可选 `scope` 字段，按群聊/私聊上下文筛选可用人格
- `bot.py` 新增 loguru 文件日志（每日轮转，保留 14 天）+ SSE 实时日志服务
- `LLM_TRACE_FLAG_FILE` 环境变量：文件存在时输出完整 LLM 请求/响应 JSON

### 修复

- Web 管理后台安全加固：登录速率限制、`X-Forwarded-For` IP 伪造防护、CSRF 检查、`filelock` 并发写入保护、`group_id` 统一校验规则、前端 401 处理与空状态修复
- LLM 引用消息认人：user message 同时标注“当前提问者”和“引用发送者”
- LLM 上下文结构修正：recent_messages 移至紧贴当前提问之前
- 每日总结发送走合并转发卡片，规避 NapCat ~667 汉字截断
- 每日总结生成检查 `finish_reason`，非正常结束自动降级
- Tieba 爬虫改用 API 直调替代页面 XHR 拦截

## [0.6.0] - 2026-04-09

- 每日群聊总结 `daily_summary`：凌晨 06:00 收集前一日聊天，中午 12:00 定时以 persona 口吻发布约 2000 字小作文
- 模型级联策略：生成失败时自动降级到下一个 provider/model
- `/summary on|off|status|now` 命令：群管理员开关与即时生成
- `DailyMessageCollector`：逐行写入 JSONL，生成后自动清理原始文件
- `DailySummaryStore`：独立 SQLite 持久化已生成摘要

## [0.5.0] - 2026-04-09

### 新增

- 通用接龙引擎 `ChainGameManager`：可配置步骤、捕获组占位符、OR 候选匹配；`config/chat_rules.toml` 新增 `[[chain_games]]` 配置区块
- `/defectify` 命令：文字/图片转写为故障机器人风格
- 私聊会话管理：开启/结束/存档/恢复/浏览/删除，撤回消息自动同步清除 LLM 对话历史
- 多来源贴吧池与随机搬运：Playwright 合法登录态采集与缓存
- LLM 运行时基础设施：多 provider（OpenAI/Claude/Gemini）、人格注入、工具调用链路、MCP client、联网搜索（SearXNG + Tavily）
- 消息统计与群级规则开关，跨重启持久化
- 管理员命令：`/forget_all`（清空群长期记忆）、`/llm context_limit`（设置上下文上限）
- 结构化人格字段（identity/biography/voice 等 7 段），自动编译注入 system prompt

### 变更

- 文字回复规则外部化到 `config/chat_rules.toml`
- 运行时重组为 `quickquip/` 分层架构（adapters/app/llm/chat/tieba/search/common），`plugins/` 收窄为 re-export 入口
- 人格配置拆分为 `config/personas/` 目录，每个 `.toml` 对应一个人格，新增 `_shared.toml` 共享行为准则
- 私聊上下文上限提升至 256 条
- 群聊 LLM 认人链路改进：持久化 QQ 号与身份，prompt 注入参与者摘要
- SearXNG 默认引擎集调整为大陆易访问源

## [0.2.0] - 2026-03-16

- 抽离时区计算与地点格式化纯函数到独立模块
- 修正 `tz_tracker` 文件命名拼写错误
- 收窄 `like_reply` 触发范围，`i_do` 规则增加常见口语过滤
- 复读检测器与接龙管理器增加按群状态上限，防止长期运行内存增长

## [0.1.0] - 2026-03-16

- 初始化项目骨架：NoneBot2 + OneBot V11，规则驱动回复
- 时区猜测、复读检测、好姐姐接龙、文字 meme 回复

[Unreleased]: https://github.com/3aKHP/QuickQuip/compare/v1.17.7...HEAD
[1.17.7]: https://github.com/3aKHP/QuickQuip/compare/v1.17.6...v1.17.7
[1.17.6]: https://github.com/3aKHP/QuickQuip/compare/v1.17.5...v1.17.6
[1.17.5]: https://github.com/3aKHP/QuickQuip/compare/v1.17.4...v1.17.5
[1.17.4]: https://github.com/3aKHP/QuickQuip/compare/v1.17.3...v1.17.4
[1.17.3]: https://github.com/3aKHP/QuickQuip/compare/v1.17.2...v1.17.3
[1.17.2]: https://github.com/3aKHP/QuickQuip/compare/v1.17.1...v1.17.2
[1.17.1]: https://github.com/3aKHP/QuickQuip/compare/v1.17.0...v1.17.1
[1.17.0]: https://github.com/3aKHP/QuickQuip/compare/v1.16.5...v1.17.0
[1.16.5]: https://github.com/3aKHP/QuickQuip/compare/v1.16.4...v1.16.5
[1.16.4]: https://github.com/3aKHP/QuickQuip/compare/v1.16.3...v1.16.4
[1.16.3]: https://github.com/3aKHP/QuickQuip/compare/v1.16.2...v1.16.3
[1.16.2]: https://github.com/3aKHP/QuickQuip/compare/v1.16.1...v1.16.2
[1.16.1]: https://github.com/3aKHP/QuickQuip/compare/v1.16.0...v1.16.1
[1.16.0]: https://github.com/3aKHP/QuickQuip/compare/v1.15.4...v1.16.0
[1.15.4]: https://github.com/3aKHP/QuickQuip/compare/v1.15.3...v1.15.4
[1.15.3]: https://github.com/3aKHP/QuickQuip/compare/v1.15.2...v1.15.3
[1.15.2]: https://github.com/3aKHP/QuickQuip/compare/v1.15.1...v1.15.2
[1.15.1]: https://github.com/3aKHP/QuickQuip/compare/v1.15.0...v1.15.1
[1.15.0]: https://github.com/3aKHP/QuickQuip/compare/v1.14.3...v1.15.0
[1.14.3]: https://github.com/3aKHP/QuickQuip/compare/v1.14.2...v1.14.3
[1.14.2]: https://github.com/3aKHP/QuickQuip/compare/v1.14.1...v1.14.2
[1.14.1]: https://github.com/3aKHP/QuickQuip/compare/v1.14.0...v1.14.1
[1.14.0]: https://github.com/3aKHP/QuickQuip/compare/v1.13.2...v1.14.0
[1.13.2]: https://github.com/3aKHP/QuickQuip/compare/v1.13.1...v1.13.2
[1.13.1]: https://github.com/3aKHP/QuickQuip/compare/v1.13.0...v1.13.1
[1.13.0]: https://github.com/3aKHP/QuickQuip/compare/v1.12.2...v1.13.0
[1.12.2]: https://github.com/3aKHP/QuickQuip/compare/v1.12.1...v1.12.2
[1.12.1]: https://github.com/3aKHP/QuickQuip/compare/v1.12.0...v1.12.1
[1.12.0]: https://github.com/3aKHP/QuickQuip/compare/v1.11.1...v1.12.0
[1.11.1]: https://github.com/3aKHP/QuickQuip/compare/v1.11.0...v1.11.1
[1.11.0]: https://github.com/3aKHP/QuickQuip/compare/v1.10.2...v1.11.0
[1.10.2]: https://github.com/3aKHP/QuickQuip/compare/v1.10.1...v1.10.2
[1.10.1]: https://github.com/3aKHP/QuickQuip/compare/v1.10.0...v1.10.1
[1.10.0]: https://github.com/3aKHP/QuickQuip/compare/v1.9.7...v1.10.0
[1.9.7]: https://github.com/3aKHP/QuickQuip/compare/v1.9.6...v1.9.7
[1.9.6]: https://github.com/3aKHP/QuickQuip/compare/v1.9.5...v1.9.6
[1.9.5]: https://github.com/3aKHP/QuickQuip/compare/v1.9.4...v1.9.5
[1.9.4]: https://github.com/3aKHP/QuickQuip/compare/v1.9.3...v1.9.4
[1.9.3]: https://github.com/3aKHP/QuickQuip/compare/v1.9.2...v1.9.3
[1.9.2]: https://github.com/3aKHP/QuickQuip/compare/v1.9.1...v1.9.2
[1.9.1]: https://github.com/3aKHP/QuickQuip/compare/v1.9.0...v1.9.1
[1.9.0]: https://github.com/3aKHP/QuickQuip/compare/v1.8.9...v1.9.0
[1.8.9]: https://github.com/3aKHP/QuickQuip/compare/v1.8.1...v1.8.9
[1.8.1]: https://github.com/3aKHP/QuickQuip/compare/v1.8.0...v1.8.1
[1.8.0]: https://github.com/3aKHP/QuickQuip/compare/v1.7.10...v1.8.0
[1.7.10]: https://github.com/3aKHP/QuickQuip/compare/v1.7.1...v1.7.10
[1.7.1]: https://github.com/3aKHP/QuickQuip/compare/v1.7.0...v1.7.1
[1.7.0]: https://github.com/3aKHP/QuickQuip/compare/v1.6.1...v1.7.0
[1.6.1]: https://github.com/3aKHP/QuickQuip/compare/v1.6.0...v1.6.1
[1.6.0]: https://github.com/3aKHP/QuickQuip/compare/v1.5.0...v1.6.0
[1.5.0]: https://github.com/3aKHP/QuickQuip/compare/v1.4.5...v1.5.0
[1.4.5]: https://github.com/3aKHP/QuickQuip/compare/v1.4.4...v1.4.5
[1.4.4]: https://github.com/3aKHP/QuickQuip/compare/v1.4.3...v1.4.4
[1.4.3]: https://github.com/3aKHP/QuickQuip/compare/v1.4.2...v1.4.3
[1.4.2]: https://github.com/3aKHP/QuickQuip/compare/v1.4.1...v1.4.2
[1.4.1]: https://github.com/3aKHP/QuickQuip/compare/v1.4.0...v1.4.1
[1.4.0]: https://github.com/3aKHP/QuickQuip/compare/v1.3.2...v1.4.0
[1.3.2]: https://github.com/3aKHP/QuickQuip/compare/v1.3.1...v1.3.2
[1.3.1]: https://github.com/3aKHP/QuickQuip/compare/v1.3.0...v1.3.1
[1.3.0]: https://github.com/3aKHP/QuickQuip/compare/v1.2.1...v1.3.0
[1.2.1]: https://github.com/3aKHP/QuickQuip/compare/v1.2.0...v1.2.1
[1.2.0]: https://github.com/3aKHP/QuickQuip/compare/v1.1.0...v1.2.0
[1.1.0]: https://github.com/3aKHP/QuickQuip/compare/v1.0.1...v1.1.0
[1.0.1]: https://github.com/3aKHP/QuickQuip/compare/v1.0.0...v1.0.1
[1.0.0]: https://github.com/3aKHP/QuickQuip/compare/v0.9.2...v1.0.0
[0.9.2]: https://github.com/3aKHP/QuickQuip/compare/v0.9.1...v0.9.2
[0.9.1]: https://github.com/3aKHP/QuickQuip/compare/v0.9.0...v0.9.1
[0.9.0]: https://github.com/3aKHP/QuickQuip/compare/v0.8.1...v0.9.0
[0.8.1]: https://github.com/3aKHP/QuickQuip/compare/v0.8.0...v0.8.1
[0.8.0]: https://github.com/3aKHP/QuickQuip/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/3aKHP/QuickQuip/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/3aKHP/QuickQuip/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/3aKHP/QuickQuip/compare/9fe89ce...v0.5.0
[0.2.0]: https://github.com/3aKHP/QuickQuip/compare/3dc2ab0...9fe89ce
[0.1.0]: https://github.com/3aKHP/QuickQuip/commit/3dc2ab0
