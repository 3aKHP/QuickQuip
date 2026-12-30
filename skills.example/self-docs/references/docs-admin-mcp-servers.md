<!-- Generated from docs/admin/mcp-servers.md; do not edit -->

# MCP Server 接入指南

本文面向已经能用 Bot 正常对话的部署者，说明如何接入 MCP 工具服务并确认工具实际执行。MCP 服务提供搜索、读文件等能力；模型提出工具请求后，QuickQuip 联系服务执行，再把结果交给模型组织回复。概念与协议详解见 [MCP 教程](../dev/mcp-tutorial.md)。

第一次接入可完成下方本地 echo 练习；已有服务地址和凭据时，从[接入清单](#接入清单)开始。JSON 示例是完整导出配置中的字段片段，表单填写与片段合入位置在清单中说明，完整保存、应用流程见 [LLM 配置管理](llm-configuration.md)。

## 首次接入：本地 echo 练习

这个服务把传入文字原样回显，方便核对“Bot → 工具服务 → 模型回复”的过程。练习适用于同一台电脑上运行的源码 Bot 或 Windows 包；需要 Web Admin 管理权限、支持工具调用的模型，以及用于运行练习服务的标准 Python 3.11 或更高版本。Windows 使用标准 Python 的 `py` 启动器。

### 1. 准备练习目录

在 Bot 主机的个人工作目录中创建独立目录，放在项目仓库或 Windows 包目录之外。安装固定版本的[官方 MCP Python SDK](https://pypi.org/project/mcp/1.26.0/)；下面命令在独立虚拟环境安装服务依赖。

Linux／macOS 的 Bash：

```bash
mkdir mcp-echo-lab
cd mcp-echo-lab
python3 -m venv .venv
.venv/bin/python -m pip install "mcp==1.26.0"
```

Windows PowerShell：

```powershell
New-Item -ItemType Directory mcp-echo-lab
Set-Location mcp-echo-lab
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install "mcp==1.26.0"
```

### 2. 创建并启动服务

用文本编辑器在刚创建的目录保存 `echo_server.py`，内容如下：

```python
from mcp.server.fastmcp import FastMCP

server = FastMCP(
    "QuickQuip Echo", host="127.0.0.1", port=8017,
    stateless_http=True, json_response=True,
)


@server.tool()
def echo(text: str) -> str:
    """回显传入文本，供 MCP 接入测试。"""
    print(f"echo 收到：{text}", flush=True)
    return f"echo: {text}"


if __name__ == "__main__":
    server.run(transport="streamable-http")
```

在练习目录中启动。Bash 执行：

```bash
.venv/bin/python echo_server.py
```

PowerShell 执行：

```powershell
.\.venv\Scripts\python.exe echo_server.py
```

终端出现 `Uvicorn running on http://127.0.0.1:8017` 后保持运行。MCP 端点为 `http://127.0.0.1:8017/mcp`：端点就是客户端提交 MCP 请求的完整地址，包含服务使用的路径。本例只监听本机回环地址，提供一个回显工具，无需账号或令牌。实现使用 SDK 1.26.0 的 Streamable HTTP，QuickQuip 使用缺省的 `legacy` 协商和 `2025-03-26` 版本即可；示例与官方 SDK 于 2026-10-14 核对。

注意容器内的 `127.0.0.1` 指向容器自身，因此上方 `127.0.0.1:8017` 示例仅适用于直接在宿主机运行的源码版或懒人包 Bot。若 Bot 运行在 Docker 容器中，请填写容器内实际可达的服务地址：位于同一 Docker 网络的服务可直接填写容器服务名（服务端需监听对应网卡而非仅 `127.0.0.1`）；运行在宿主机上的服务需监听容器网桥可达的地址并放行路由（`host.docker.internal` 是否可用取决于宿主机 Docker 配置）。生产环境推荐通过已配置鉴权的 HTTPS 端点接入。

### 3. 在 Web Admin 添加服务

打开“LLM 配置 → 工具与技能”，切到“工具与搜索”开启“启用工具调用”。再回到“MCP 服务与状态”开启 MCP 总开关，点击“添加服务”，填写：

| 表单项 | 值 |
|---|---|
| 服务 ID | `echo_lab` |
| 传输方式 | `http` |
| 服务地址 | `http://127.0.0.1:8017/mcp` |
| 请求头 | 留空 |
| 协议协商 | `legacy` |
| 协议版本 | `2025-03-26` |

展开下方“工具清单与过滤”卡片中的“工具白名单与排除规则”折叠区，在“只装载这些工具（`include_tools`）”填入 `echo`。其余字段保留缺省值。若工具名单采用 `replace` 模式，把 `mcp_echo_lab_echo` 加入该名单。点击“保存草稿 → 应用到 Bot”，等待任务成功和 Bot 加载目标版本。刷新连接状态，`echo_lab` 应显示已连接、1 个工具；展开“查看已注册工具”可看到 `mcp_echo_lab_echo（echo）`，其中括号内为服务原始工具名，前面为 Bot 使用的调用别名（由服务 ID 与原始工具名组成）。

### 4. 调用并确认结果

在已开启 AI 的群或私聊发送下面的提问。这里使用默认 `/ai` 前缀；已修改前缀的会话使用实际设置：

```text
/ai 请调用 mcp_echo_lab_echo，text 参数为 quickquip-mcp-162，并告诉我工具返回了什么。
```

服务终端出现 `echo 收到：quickquip-mcp-162`，表示服务已执行这次调用，并返回 `echo: quickquip-mcp-162`。机器人随后据此回复。确认时把服务终端的调用记录与机器人给出的工具结果对照。

若服务已连接而没有调用记录，确认模型支持工具调用，再检查聊天工具开关、主面名单和能力包。后台的 MCP 面板会显示最近主面的准入数量和预算跳过项。

回显服务本身在本地免费运行，但通过 `/ai` 触发测试仍会调用当前配置的对话模型并按模型渠道计费（模型调用消耗可在后台“LLM 用量”页查看；接入第三方付费 MCP 服务时，工具侧账单请在对应服务商后台核对）。练习结束后，可在 Web 后台停用或删除 `echo_lab` 并保存应用，随后回到练习终端按 `Ctrl+C` 停止服务。

## Transport 怎么选

| transport | 适用场景 | 关键字段 |
|---|---|---|
| `http` | 远程 MCP Streamable HTTP 服务（自建网关或第三方），单端点 POST | `url`、`headers` |
| `stdio` | 与 bot 同机的本地进程，随 bot 启停 | `command`、`args`、`env` |
| `docker` | 宿主机 Docker 直接运行官方未提供 http/sse 入口的社区镜像；需要原生 Docker daemon 与 docker.sock，容器化部署默认不推荐 | `image`、`mounts`、`env` |
| `sse` | 经典 HTTP+SSE 远程服务（旧式 sidecar） | `url` |

远程服务默认选 `http`：生产容器优先经已鉴权的 HTTPS Streamable HTTP 网关复用宿主机上的 MCP 服务。`sse` 用于只提供旧式入口的服务，`stdio` / `docker` 用于本机部署。

## 接入清单

先确认基础 LLM 对话可用，并在“LLM 配置 → 工具与技能”开启 `settings.runtime.tool_calling_enabled`。新建配置库的工具调用缺省关闭，Bot 通过此开关向模型提供已连接的 MCP 工具；若工具名单采用 `settings.tools.enabled_mode = "replace"`，须显式允许需要的 MCP 工具。以下配置与工具开关一并保存草稿并应用。

1. **拿到连接信息**：从服务提供方的接入说明取得 MCP 端点 URL、传输方式、协议版本和鉴权方法。端点包含服务使用的路径；凭据由该工具服务签发，与模型渠道的 API key 分别配置。先选择一个读类工具，按其所需权限申请凭据，并核对服务方计费说明。本地 server 还需准备启动命令或镜像，以及所需环境变量。
2. **写配置**：在“工具与技能 → MCP 服务与状态”打开 MCP 总开关，点击“添加服务”，按示例填写服务 ID、传输方式和服务地址。以下为导出 JSON 内的字段对照，`mcp.example.com` 需替换为实际 MCP 端点：

   ```json
   {
     "settings": {
       "mcp": {
         "enabled": true,
         "servers": [
           {
             "id": "my_server",
             "transport": "http",
             "timeout_seconds": 30,
             "url": "https://mcp.example.com/mcp"
           }
         ]
       }
     }
   }
   ```

   使用 JSON 导入时，先导出完整配置，将示例服务对象追加到 `settings.mcp.servers`，设置 `settings.mcp.enabled` 并保留其他字段与已有服务；预览完整文件差异后再导入。`id` 在全部 server 间唯一，重复条目会被保存校验拒绝；`transport` 缺省为 `stdio`，`timeout_seconds` 缺省为 30，单个 server 的 `enabled` 缺省为 `true`，设为 `false` 可临时停用而保留配置。
3. **凭证走环境变量**：server 条目内的 `env`、`headers`、`mounts`、`url`、`args`、`docker_args`、工具过滤／前缀（`include_tools`、`exclude_tools`、`allowed_tools`、`tool_prefix`）及协议版本字段支持 `${ENV_VAR}` 与 `${ENV_VAR:-default}` 展开（启用态下对应传输的执行字段如 `command`、`cwd`、`image`、`docker_command`、`network` 与 `container_workdir` 不支持环境变量展开，且启用服务禁止引用受保护管理变量）；认证字段只保存 `${ENV_VAR}` 引用——未设置的 `${ENV_VAR}` 展开为空串，`${ENV_VAR:-default}` 展开为默认值。凭证一律写在仓库根 `.env`，配置数据库和 JSON 中仅保存变量引用：

   ```json
   {
     "env": {
       "GITHUB_TOOLSETS": "${GITHUB_TOOLSETS:-context,repos,issues}"
     }
   }
   ```

   上例在 `.env` 未定义 `GITHUB_TOOLSETS` 时取默认值，定义后取环境变量的值。
4. **保存并生效**：点击“保存草稿”后再点击“应用到 Bot”，等待配置任务完成并确认 Bot 已加载目标版本。只有 `settings.mcp` 配置发生变动时，Bot 才会重建 MCP 连接（仅修改模型价格等无关配置不会触发重连）。日常需要手动重连时，管理员可在群内发送 `/llm mcp reload`（对 `docker` 传输方式还会按策略检查并拉取镜像）。若新增或修改了 MCP 引用的环境变量：开启[环境变量在线管理](environment.md)并通过 Web Admin“系统安全 → 环境变量”保存后，待 Bot 同步快照再执行 `/llm reload`（或重新应用 LLM 配置）即可重新展开变量并重建 MCP 连接；未开启在线管理或直接手工编辑磁盘上的 `.env` 时，需重启 Bot（Docker 环境需重新 `up -d` 重建容器）使新变量生效，重启后会自动加载最近一次已发布的配置。
5. **验证装载**：群内 `/llm mcp status` 查看，输出形如：

   ```text
   MCP 状态
   总开关：ON
   连接数：1/2
   工具数：7
   - prts_wiki [http] ON tools=7 server=ExampleMCPServer 1.0
   - fetch [sse] ERROR tools=0 error=连接超时
   ```

   其中 `ON` 表示已连接，`OFF` 表示已停用，`ERROR` 表示装载失败。群聊回复中的 `error=` 仅展示简要错误分类，脱敏后的详细报错信息可在 Web Admin“LLM 配置 → 工具与技能 → MCP 服务与状态”中查看。若 `http` 服务显式配置了 `negotiation`，传输方式后还会附带协议协商标记（如 `[http/auto/modern]`），依次表示配置的协商模式与实际握手结果。
6. **验证调用与核对计费**：在已开启 AI 的会话中给出明确参数，让机器人调用一个只读工具，并将服务端日志与机器人的回复对照确认。对话模型的 Token 消耗与估算费用在 Web Admin“LLM 用量”页查看；第三方工具服务自身的调用计费请在该服务商后台核对。

## 需要鉴权的 HTTP 配置模板

服务提供方要求 Bearer token 时，按其说明取得令牌，将下方占位 URL 换成实际端点。令牌保存在根 `.env`，请求头字段填写变量引用；其他鉴权方法按提供方指定的 Header 名称填写。

```json
{
  "settings": {
    "mcp": {
      "enabled": true,
      "servers": [
        {
          "id": "prts_wiki",
          "transport": "http",
          "timeout_seconds": 30,
          "url": "https://mcp.example.com/mcp",
          "headers": {
            "Authorization": "Bearer ${MCP_PRTS_WIKI_TOKEN}"
          }
        }
      ]
    }
  }
}
```

对应 `.env` 条目（体例同 `.env.example`）：

```env
# prts_wiki MCP 的鉴权 token，对应上面的服务配置。
MCP_PRTS_WIKI_TOKEN=your_token_here
```

## 常用进阶配置

| 字段 | 说明 |
|---|---|
| `include_tools` / `exclude_tools` | server 级工具过滤：`include_tools` 为空时接入该 server 全部工具，`exclude_tools` 在白名单之后生效；两项都支持 MCP 原始工具名或 QuickQuip 生成的工具名 |
| `allowed_tools` | 兼容旧配置的白名单字段，作用同 `include_tools`，新配置使用 `include_tools` |
| `tool_prefix` | 自定义工具名前缀；缺省按 server id 生成 `mcp_<id>_<工具名>` |
| `protocol_version` | legacy 握手的协议版本 pin，默认 `"2025-03-26"` |
| `negotiation` | 协议协商模式，仅 `http` transport 生效：`legacy`（默认）/ `auto` / `modern`；`auto` / `modern` 需同时配置 `supported_protocol_versions` |
| `image` / `mounts` | docker transport 的镜像与卷挂载，`mounts` 格式为 `host:container` 或 `host:container:ro` 且支持 `${ENV_VAR}` 展开；`image` 为静态镜像名，不支持 `${ENV_VAR}` 展开 |

字段全集与默认值见[配置参考](configuration.md)。接入大型 MCP 服务时，可在“工具清单与过滤”中展开“工具白名单与排除规则”，使用 `include_tools` 收窄注册范围，再选中服务并点击详情顶部的“新建能力包”（已有绑定包时显示“查看能力包”），将审核过的只读工具归入[能力包](tool-discovery.md)。

## 排障

- **装载失败**：先看 `/llm mcp status` 的 `error=` 类别（配置错误 / 认证失败 / 连接超时 / 传输错误等）；显示“总开关：OFF”时检查 `settings.mcp.enabled = true` 是否已设。脱敏后的具体错误文本与手动重连入口在“LLM 配置 → 工具与技能 → MCP 服务与状态”和“运维诊断”页。启动时的瞬时连接失败会自动重试（最多 3 次、间隔 2 秒），认证与配置类错误直接失败。
- **别名冲突**：不同 server 生成相同工具名时冲突工具全部不注册，status 标为配置错误；用 `tool_prefix` 区分。
- **服务显示已连接但找不到工具**：检查该服务自身的 `include_tools` / `exclude_tools` 过滤规则，并确认 `settings.tools` 的 `enabled` 与 `enabled_mode` 没有将该 MCP 工具排除在可用工具列表之外。
- **模型没有调用工具**：确认工具通过主面准入，或已列入一个可委派的能力包。给出具体的查询对象和任务。
- **stale session（http legacy）**：会话过期后 `tools/list` 等只读请求会最多自动重连 2 次；`tools/call` 不自动重放，当次调用失败，下一次调用走新会话。
- **工具结果大小边界**：resource 文本超过 60,000 code point 截断并附固定标记；图片单张上限 5 MiB、每个工具结果最多交付 5 张（仅 PNG / JPEG / GIF / WebP）。
- 深入排查见 [mcp-integration.md](../dev/mcp-integration.md)。

## 延伸阅读

- [docs/dev/mcp-tutorial.md](../dev/mcp-tutorial.md) — MCP 概念教程
- [configuration.md](configuration.md) — `config/managed/config.db` 字段全集
- [docs/dev/mcp-integration.md](../dev/mcp-integration.md) — MCP 集成设计与决策
