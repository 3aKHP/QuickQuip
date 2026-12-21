<!-- Generated from docs/admin/installation.md; do not edit -->

# 安装与部署方式

本文帮助部署者选择 QuickQuip 的运行位置和运行方式，并找到首次安装教程。部署按两个独立维度描述：**本地／云端**与**源码／Docker**。

配置同步与工作副本工具通过根 `.env` 中的 `QUICKQUIP_DEPLOY_LOCATION` 与 `QUICKQUIP_DEPLOY_RUNTIME` 判断工作流向，设置说明见 [qqsync 指南](config-sync.md#先设置部署方式)。

## 确定部署方式

部署位置相对于执行配置或部署命令的电脑定义：

- **本地**：在当前项目的主机上运行，直接操作当前项目的真实配置和服务。
- **云端**：在另一台服务器上运行，通过 SSH 操作该服务器上的配置和服务；自建远程主机也归入此类。

运行方式以 QuickQuip 的 Bot 和 Web Admin 为准：

- **源码**：直接使用主机上的 Python 环境运行应用。Windows 懒人包使用随包 Python，归入同一类主机进程运行方式。
- **Docker**：在容器内运行应用，项目模板使用 Docker Compose 管理服务。从源码构建镜像、挂载 Python 源码的 hybrid 部署也归入此类。

部署者自行安装和管理 OneBot V11 协议端。OneBot、SearXNG 和 MCP 服务可以分别选择运行方式。例如，主机上的 Python Bot 可以连接容器中的协议端。

| 组合 | 应用运行位置与方式 | 安装入口 |
|---|---|---|
| 本地源码 | 当前项目的主机 Python 进程 | [源码安装](#源码安装)；[Windows 懒人包](../../README.md#windows-懒人包) |
| 本地 Docker | 当前项目的 Compose 服务 | [本地 Docker 安装](#本地-docker-安装) |
| 云端源码 | SSH 服务器上的 Python 进程 | [云端源码安装](#云端源码安装) |
| 云端 Docker | SSH 服务器上的 Compose 服务 | [云端 Docker 部署指南](deployment.md) |

## 源码安装

需要 Python 3.11+ 和 OneBot V11 协议端；启用 Web Admin 时还需 Node.js 与 pnpm 构建前端。在项目根目录按 [README 的安装步骤](../../README.md#安装步骤)完成虚拟环境、依赖、根 `.env`、配置初始化及 Bot／Web 启动。使用 Windows 懒人包时，按 [Windows 安装说明](../../README.md#windows-懒人包)准备配置并运行 `start.bat`。

主机 Python 使用根 `.env` 中的 `ONEBOT_WS_URLS` 连接协议端，地址需从运行 Bot 的主机可达。例如，同机协议端已开放正向 WebSocket 的 `3001` 端口时使用：

```env
DRIVER=~fastapi+~websockets
ONEBOT_WS_URLS=["ws://127.0.0.1:3001/"]
```

在协议端填写与 `.env` 相同的 `ONEBOT_ACCESS_TOKEN`。反向 WebSocket 与其他连接方式见 [OneBot 接入说明](onebot-adapters.md#连接-quickquip)。

### Windows 懒人包

Release 分发的 `QuickQuip-*-windows-x64.zip` 已内置 Python、运行依赖、预构建 Web Admin 前端和 Playwright Chromium，按 [README 快速引导](../../README.md#windows-懒人包)解压并运行 `start.bat` 即可初始化配置与启动服务。日常运行与排障注意以下事项：

- **SmartScreen 拦截提示**：浏览器直接下载的 ZIP 带有 Mark-of-the-Web 标记，解压后首次运行 `start.bat` 或内置 `python\python.exe` 时若弹出“Windows 已保护你的电脑”，点击“更多信息”→“仍要运行”即可（下载后使用命令行 `tar -xf` 解压不会传播该标记）。
- **进程启停与后台窗口**：前台控制台（QQ Bot）可直接按 `Ctrl+C` 停止；运行期间任务栏会保留一个最小化的“QuickQuip Admin”命令行壳窗口，随 Web Admin 退出自动关闭。由于 Web Admin（`pythonw.exe`）独立于 Bot 窗口运行，直接关闭控制台不会停止后台，需在 PowerShell 执行以下命令结束 Web Admin 进程：
  ```powershell
  Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" | Where-Object { $_.CommandLine -match 'web_api.py' } | ForEach-Object { Stop-Process -Id $_.ProcessId }
  ```
- **日志与维护命令**：Web Admin 运行日志追加写入 `data\web-admin.log`（无自动轮转）；在解压目录执行配置或数据维护脚本时，统一调用随包的 `python\python.exe`（见[数据与资产维护](../../scripts/maintenance/README.md)）。

## 云端源码安装

需要 SSH 访问服务器，并在服务器准备源码安装所需的 Python 环境；构建 Web 前端时同时准备 Node.js 与 pnpm。先在本地终端连接服务器，将账号与地址替换为实际值：

```bash
ssh user@server
```

在服务器上按[源码安装](#源码安装)完成克隆、依赖、根 `.env`、配置初始化和启动。命令、虚拟环境及配置文件均位于服务器上。先在终端运行 Bot 和 Web，确认收发消息与后台可用，再接入自己的服务管理器以便后台运行和重启。

首次访问 Web Admin 时，在自己电脑的另一个终端建立隧道：

```bash
ssh -N -L 5104:127.0.0.1:5104 user@server
```

保持隧道运行，在本地浏览器打开 `http://127.0.0.1:5104/ops/`，用服务器根 `.env` 中的 `WEB_ADMIN_PASSWORD` 登录。接着按[首次启用 LLM](llm-configuration.md#首次启用-llm)完成模型设置与第一条回复验证。

`deploy-v4` 自动发布脚本面向云端 Docker 部署；云端源码部署的代码更新由管理员自行维护，通过项目根目录 `bot.py` 与 `web_api.py` 启动的 Bot 和 Web Admin 支持使用 `qqsync` 同步配置并自动暂停／恢复服务，详见[配置同步](config-sync.md)。

## 本地 Docker 安装

以下步骤适用于首次安装，需已安装 Docker 与 Docker Compose，并取得项目文件。应用镜像包含 Python、依赖和前端。在项目根目录执行以下 Bash 命令准备配置；PowerShell 使用 `Copy-Item .env.example .env` 与 `Copy-Item -Recurse config/personas.example config/personas`。

```bash
cp .env.example .env
cp -r config/personas.example config/personas
```

编辑根目录 `.env`，设置 `QUICKQUIP_DEPLOY_LOCATION=local`、`QUICKQUIP_DEPLOY_RUNTIME=docker`、`WEB_ADMIN_PASSWORD` 以及自定义的 `SEARXNG_SECRET`。启动自备的 OneBot 协议端并登录 QQ，按[OneBot 接入说明](onebot-adapters.md#连接-quickquip)配置正向或反向 WebSocket（正向连接地址须从 Bot 容器内部可达）。根模板 `docker-compose.example.yml` 已内置 SearXNG 服务并自动注入容器内搜索地址；若复用本地源码环境的 `.env`，保持 `QUICKQUIP_SEARXNG_BASE_URL` 的默认配置即可。

在同一项目根目录启动：

```bash
docker compose -f docker-compose.example.yml up -d
docker compose -f docker-compose.example.yml ps --all
docker compose -f docker-compose.example.yml logs --tail 80 quickquip web-admin
```

模板会先启动环境代理 `env-agent` 并通过 `config-init` 初始化配置，初始化成功（退出码 `0`）后再启动 `quickquip` 和 `web-admin`。已有数据库升级按[存储迁移](storage-migration.md)执行。

在 QuickQuip 日志中确认账号连上，再在测试群发送 `/roll`。收到掷骰回复后，打开 `http://127.0.0.1:5104/ops/` 登录后台，按[首次启用 LLM](llm-configuration.md#首次启用-llm)继续配置。

根模板将应用的 `config/` 和 `data/` 挂载在当前项目目录下，并默认启用环境变量在线管理（见[管理环境变量](environment.md)）；可选的群资料与 Skill 目录按模板注释取消注释启用。日常通过后台“环境变量”面板更新已绑定渠道的 API Key 等凭据会自动热更新，无需重建容器；贴吧采集配置通过后台“贴吧帖子 → 贴吧配置”写入 `config/tieba.toml`（仅该文件缺失时回退读取 `.env`），本地帖子池保存在 `data/tieba/pool.db`。若修改了端口、OneBot 连接参数、`WEB_ADMIN_PASSWORD` 或卷挂载等启动期配置，请在项目根目录重新创建服务容器：

```bash
docker compose -f docker-compose.example.yml up -d
```

停止服务使用 `docker compose -f docker-compose.example.yml down`，配置和主机目录中的数据继续保留。

已有部署如果随应用启动 LLBot，按[协议端迁移步骤](onebot-adapters.md#从随-quickquip-启动的-llbot-迁移)拆分服务。

## 安装后编辑与同步配置

本地编辑使用 [qqconf 工作副本](config-workspace.md)，配置字段见[配置参考](configuration.md)。现有云端 Docker 部署的同步操作见[配置同步](config-sync.md)，代码发布与回滚见[生产模板](../../prod.example/README.md)。
