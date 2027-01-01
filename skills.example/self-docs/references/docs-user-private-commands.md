<!-- Generated from docs/user/private-commands.md; do not edit -->

# QuickQuip 私聊指令速查

私聊使用 AI 前需要先开启会话；开启后你发的普通消息（文字、图片、语音、引用回复、合并转发）会直接进入 AI，不需要 `/ai` 前缀或 @机器人。会话可以存档、恢复和删除；会话级配置与记忆由你自己管理，全局管理命令在私聊中需要 `config/admins.toml` 登记的[全局管理员](../admin/global-admins.md)权限。

只想用起来的话，会这三条就够了：

| 想做什么 | 发这条 |
|------|------|
| 开始和 AI 聊天 | `/start_session`，之后正常发消息就行 |
| 聊完了 | `/end_session`，对话自动存档 |
| 续上之前聊过的 | `/resume_session`，恢复最近一次存档 |

---

## 1. 会话生命周期

表格里的写法：`<尖括号>` 表示要换成你自己的内容，`[方括号]` 表示可以省略，斜杠分隔（如 on / off）表示任选其一。

| 命令 | 说明 |
|------|------|
| `/start_session` | 开启会话；此后普通消息自动进入 AI |
| `/end_session` | 结束会话并自动存档 |
| `/resume_session [N]` | 恢复存档；不带编号恢复最近一次，编号用 `/sessions` 查看 |
| `/sessions` | 列出全部存档（编号、消息条数、人格、创建时间） |
| `/delete_session N` | 删除指定编号的存档，不可恢复 |

参数与等价写法：

- `/start_session --preset "请用英文回复"` 带附加设定开启，仅对当前会话生效，不影响全局人格；`--resume [N]` 从存档恢复后开启。两者可组合：`/start_session --resume 3 --preset "继续用正式语气"`。
- `/end_session --no-save` 结束会话但不保留存档。
- `/llm on`、`/llm off` 在私聊中分别等价于 `/start_session`、`/end_session`，支持相同参数。
- `/start_sesssion`（三连 s）是历史注册拼写，同样有效。

会话行为补充：

- 发送合并转发，或引用一条消息追问时，当前提问与被引用、转发的内容会分开理解。合并转发会尽量读取其中的正文；支持看图的模型会按“当前消息、被引用消息、合并转发”的顺序读取最多 5 张图片，不支持看图的模型则改读图片的文字说明。
- 语音消息会自动转写成文字交给 AI（协议端自带文本转录时优先使用转录）。
- 上下文默认由系统自动管理：AI 能回看的对话窗口随聊天增长（默认上限约 6.4 万 token，搁置一段时间后自动缩短）；用 `/llm context_limit <n>` 可把本会话改为固定保留最新 n 条消息（上限 1024），`reset` 恢复自动管理。
- 私聊对话固定逐条串行处理，并受每分钟单人 4 次的默认频率限制（部署者可在规则配置中调整），发送过快时会提示稍后再试。

---

## 2. AI 配置（`/llm`）

provider 指 AI 的服务来源（如 Gemini、OpenAI），一个 provider 下有多个模型；persona（人格）决定 AI 的说话风格。

查询类子命令任何人可用：

| 子命令 | 说明 |
|------|------|
| `/llm status` | 会话是否开启、当前模型等基本信息（`/llm` 不带参数同此） |
| `/llm current` | 详细配置：当前 provider / 模型 / 人格、记忆与上下文条数 |
| `/llm health [verbose]` | 各 provider 健康概况；加 `verbose`（或 `detail`、`full`）输出详细诊断并触发真实探活（私聊须具备[全局管理员](../admin/global-admins.md)身份，共享 `/llm probe` 30 秒全局冷却） |
| `/llm providers`、`/llm models [provider]` | 列出可用的模型来源与其下模型 |
| `/llm personas` | 列出可用人格 |
| `/llm memory status` | 记忆注入与长期记忆概况 |
| `/llm profiles [status]` | 查看成员档案全局启用状态（私聊仅只读全局身份，不支持写入与群级开关） |
| `/llm stickers [status]` | 查看当前私聊的表情包开关与可用统计 |
| `/stickers [list [页码] \| info <标签> \| del <标签>]` | 浏览、查看或删除当前私聊私有池表情包（公共池用 `pub:<标签>` 查看，仅在 Web Admin 删除） |
| `/llm effort status` | 思考档位概况：当前生效结果与来源说明（自动折算或未生效时会注明原因） |
| `/llm mcp` | 外部工具（MCP）连接状态（`mcp status` 同此） |
| `/skill list` | 查看已安装的 Skill 与当前会话已激活的项（Skill 是部署者安装的 AI 扩展能力包，见 [Skill 说明](llm-skills.md)） |

会话级改动类子命令私聊中任何人可用；群聊中需要群管理、群主或已登记的[全局管理员](../admin/global-admins.md)身份：

| 子命令 | 说明 |
|------|------|
| `/llm use <provider> [model]` | 切换模型；名称先用 `/llm providers`、`/llm models` 查 |
| `/llm persona use <人格ID>` | 切换人格；可用 `/llm personas` 查 |
| `/llm trigger prefix <前缀>` | 修改触发前缀（默认 `/ai`） |
| `/llm trigger prefix_mode on / off` | 开关前缀触发 |
| `/llm memory on / off` | 开关记忆注入 |
| `/llm effort <档位>`（`default` / `clear` 恢复跟随渠道配置） | 本会话思考档位覆盖，六档：`low / medium / high / xhigh / max / ultra`；回复会告知实际生效档位（目标模型支持的档位较少时会自动折算）；未指定时模型使用自身默认档位。切换后若回复报 400 等 4xx 错误，说明该渠道或模型不支持此档位，用 `default` 恢复即可 |
| `/llm delivery intermediate / final / all <on / off / reset>` | 设置回复发送方式：`intermediate` 控制多轮工具调用期间是否先发送中间说明，`final` 控制是否把最终长回复按自然段拆成多条发送，`all` 同时设置这两项，默认两项均关闭；可用 `/llm delivery status`（或 `/llm delivery intermediate status`、`/llm delivery final status`）查看当前状态与全局默认 |
| `/llm context_limit <条数>`（`reset` 或 `off` 恢复默认） | 把本会话短期上下文改为固定保留最新 n 条消息（上限 1024；默认由系统自动管理，随对话延伸、搁置后自动缩短） |
| `/llm clear_context` | 清空短期上下文，“串台”或记错上下文时用 |
| `/llm delete_msg` | 引用一条消息发送本命令，或 `/llm delete_msg <消息ID>`，从上下文删除该条 |

以下全局管理类子命令作用于整个机器人部署；私聊中须具备 `config/admins.toml` 登记的[全局管理员](../admin/global-admins.md)身份，群聊中需群管理、群主或全局管理员身份：

| 子命令 | 说明 |
|------|------|
| `/llm reload` | 重载已发布 LLM 配置（草稿通过管理后台单独应用），并重置当前会话的上下文条数覆盖；重载后的探活会发送一条真实模型请求，可能产生费用 |
| `/llm stickers on / off / reset` | 开关当前私聊的表情包能力，或恢复跟随全局默认（私聊不支持 `auto` 自动采集） |
| `/llm stickers public on / off / reset` | 开关当前私聊对全局公共表情池的继承，或恢复跟随全局默认 |
| `/llm probe` | 并发探活所有 provider（发送真实模型请求，可能产生费用；全局冷却 30 秒） |
| `/llm mcp reload` | 拉取 MCP 镜像并重连 |

私聊会话开启后普通消息可直接对话；若习惯带前缀发送（如 `/ai`），开启前缀触发时机器人会自动剥去前缀再提交内容（艾特触发仅用于群聊）。

---

## 3. 记忆管理

长期记忆是跨会话保留的个人笔记，与群聊共享记忆独立存放，正文支持 Markdown 格式。开启记忆注入后，AI 会在回复时参考相关条目；同时开启工具调用时，AI 也能在对话中自主记录或更新你的偏好（下表命令则直接读写数据库，不调用模型）。可用 `/llm memory status` 查看开关状态，容量说明与后台管理方式见[记忆管理](../admin/memory.md)。

| 命令 | 说明 |
|------|------|
| `/remember <内容>` | 添加一条长期记忆 |
| `/remember --id 42 新正文` | 覆写指定记忆 |
| `/memories --page 2 [关键词]` | 分页浏览目录 |
| `/memories --id 42` | 读取完整正文 |
| `/memories [关键词]` | 列出，或按关键词筛选记忆 |
| `/forget <关键词>` | 删除所有匹配关键词的记忆 |
| `/forget #编号` | 精确删除指定编号的记忆（编号用 `/memories` 查看） |
| `/forget_all` | 清空全部记忆 |

---

## 4. 私聊也可用的共享命令

以下命令群聊、私聊用法一致，详见[群聊指令速查](group-commands.md)：

- `/search [general / news / finance] <关键词>` — 联网搜索
- `/defectify <内容>`（别名 `/故障化`）— 故障机器人转写（尖塔角色 Defect 梗）；独立命令，不依赖会话是否开启，输出固定为五字结果加一行笑点解析
- `/turmfluch <内容>` — 尖塔化“xxx了”；同样不依赖会话，无中文别名，用得太频繁会提示稍后再试
- `/draw`、`/tts`、`/music` — 图片 / 语音 / 音乐生成
- `/roll`、`/choose`、`/fortune`、`/vote` — 骰子、随机选择、每日运势、发起投票

牛牛的三张全局榜（`牛牛长度总排行`、`牛牛深度总排行`、`牛牛绝对值总排行`，可带条数参数）私聊也可查询，详见[群内游戏指南](group-games.md)。`/reload_rules` 与 `/reload_personas`（重新加载文字聊天规则与 AI 人格配置，通常在修改配置文件后使用）在私聊中须具备 `config/admins.toml` 登记的[全局管理员](../admin/global-admins.md)身份，群聊中需群管理、群主或全局管理员身份。

---

## 5. 私聊与群聊的区别

| 功能 | 群聊 | 私聊 |
|------|------|------|
| 触发 AI | `/ai` 前缀或 @机器人（需规则开启） | 开启会话后自动响应 |
| 会话与上下文 | 群内共享上下文，用 `/llm on / off` 开关 AI | 独立会话，支持存档与恢复 |
| AI 配置修改 | 仅管理员 | 会话级任何人可用；全局管理类（`/llm reload`、`/llm probe`、`/llm mcp reload`、`/llm health verbose`、`/reload_rules`、`/reload_personas`）仅全局管理员 |
| 记忆管理 | 仅管理员（全群共享） | 任何人（个人独立） |
| 群语录（`/quote`）与离线留言（`/tell`） | 可用 | 不可用 |
| 群历史查询（`/llm history`） | 可用（按群开启） | 不可用 |
| 成员档案管理（`/member`、`/llm profiles` 开关） | 可用（按群维护，支持群级覆写） | 仅只读全局身份，不可写入 |
| `/stats`、`/rules` | 可用 | 不可用 |
| `/tieba` 系列 | 可用 | 不可用 |
| `/disable`、`/enable` | 可用（管理员） | 不可用 |
| `/wordcloud` | 可用（管理员） | 不可用 |

---

## 6. 常见问题

**发消息 AI 不理我？** 先用 `/llm status` 确认会话已开启；未开启则发送 `/start_session`。

**回复很怪、像“串台”了？** 用 `/llm current` 检查当前配置；引用有问题的消息并发送 `/llm delete_msg`，可定点删除。需要重新开始对话时，用 `/llm clear_context` 清空短期上下文。

**提示“当前请求被上游内容审核拦截，未能生成回复”？** 这通常是当前消息、图片或较早的会话上下文触发了上游模型的内容审核。可修改表述后稍后重试，或直接发送 `/llm clear_context` 清空短期上下文、用 `/llm use` 切换其他渠道或模型恢复。
