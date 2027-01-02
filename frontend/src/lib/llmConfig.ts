export type JsonValue = null | boolean | number | string | JsonValue[] | JsonObject
export interface JsonObject { [key: string]: JsonValue }
export interface FieldMetadata { type?: string; minimum?: number; maximum?: number | null; maxLength?: number; default?: JsonValue; inherit?: boolean; enum?: JsonValue[]; nullable?: boolean; description?: string }
export function isObject(value: unknown): value is JsonObject { return typeof value === 'object' && value !== null && !Array.isArray(value) }
export function fieldTemplate(key: string): JsonObject {
  const templates: Record<string, JsonObject> = {
    providers: { id: '', protocol: 'openai', client_fingerprint: 'default', base_url: '', api_key_env: '', auth_method: 'api_key', enabled: true, default_model: '', headers: {}, fallback_urls: [], max_concurrency: null, proxy: '', parameters: {}, models: [], aliases: [] },
    models: { model: '', enabled: true, vision: true, context_window: null, parameters: {} },
    aliases: { alias: '', model: '' },
    entries: { provider_id: '', model: '' },
    style_profiles: { id: '', prompt: '' },
    pricing: { provider_id: '', model: '', input_per_mtok: 0, output_per_mtok: 0, cache_read_per_mtok: null, cache_write_per_mtok: null },
    daily_summary: { provider_id: '', model: '' },
    daily_briefing: { provider_id: '', model: '' },
    weekly_report: { provider_id: '', model: '' },
    monthly_report: { provider_id: '', model: '' },
    servers: { id: '', enabled: true, transport: 'stdio', command: '', args: [], env: {}, headers: {}, url: '' },
  }
  return templates[key] || {}
}
export function configError(error: unknown): { message: string; conflict: boolean; details: unknown } {
  const candidate = error as { status?: number; message?: string; data?: unknown }
  const data = isObject(candidate.data) ? candidate.data : {}
  const detail = isObject(data.detail) ? data.detail : data
  const message = typeof detail.message === 'string' ? detail.message : candidate.message || '操作失败'
  const field = typeof detail.field_path === 'string' && detail.field_path ? `（${detail.field_path}）` : ''
  return { message: message + field, conflict: candidate.status === 409 && (!detail.code || detail.code === 'revision_conflict'), details: detail.details }
}
export function parseConfigImport(text: string): JsonObject {
  if (new TextEncoder().encode(text).length > 1024 * 1024) throw new Error('配置文件超过 1 MiB')
  const document: unknown = JSON.parse(text)
  if (!isObject(document)) throw new Error('配置交换格式必须为 JSON 对象')
  return document
}
export function isOperationFinished(status: string) { return ['succeeded', 'failed', 'cancelled'].includes(status) }

/* ────────────────────────────────────────────────────────────────────────
 * 展示层词典：把人话标签、提示与分组集中在一处，组件只负责渲染。
 * ──────────────────────────────────────────────────────────────────────── */

export interface FieldLabel { label: string; hint?: string; unit?: string; placeholder?: string }

export const PROTOCOL_LABELS: Record<string, string> = {
  openai: 'OpenAI 兼容',
  claude: 'Claude（Anthropic）',
  gemini: 'Gemini（Google）',
  openai_responses: 'OpenAI Responses',
}

export const PROTOCOL_RECOMMENDED_PARAMS: Record<string, JsonObject> = {
  claude: { prompt_caching: true },
  gemini: { gemini_empty_response_recovery: true },
}

export const OPERATION_STATUS_LABELS: Record<string, string> = {
  queued: '排队中', running: '执行中', succeeded: '已成功', failed: '失败', cancelled: '已取消',
}

export const OPERATION_KIND_LABELS: Record<string, string> = { apply: '应用配置', probe: '模型探测' }

export const PARAM_SOURCE_LABELS: Record<string, string> = {
  builtin: '内置默认', runtime: '全局设置', provider: '渠道覆盖', model: '模型覆盖', automatic: '自动识别', unknown: '无法确定',
}

/** 请求参数的中文标签与说明；分组决定 ProvidersPanel 的展示结构 */
export const PARAM_LABELS: Record<string, FieldLabel> = {
  temperature: { label: '温度', hint: '采样温度（0–2）。留空则不下发，采用模型默认温度；推理模型建议留空。' },
  max_output_tokens: { label: '最大输出 token', hint: '单次回复允许生成的 token 上限（推理模型包含思考 token，默认 16384）。' },
  style_profile: { label: '风格档案', hint: '引用「回复风格」中定义的风格名。' },
  style_overrides: { label: '风格附加文本', hint: '拼接在风格档案之后的补充指令。' },
  persona_few_shot: { label: '人格少样本示例', hint: '控制 Persona v3 的多轮语感示例注入：auto 仅对非 Gemini 协议开启，on 强制开启，off 关闭。' },
  reasoning_effort: { label: '思考档位', hint: '留空表示不发送思考参数。' },
  timeout_seconds: { label: '请求超时', unit: '秒', hint: '单次 API 请求的超时时间（默认 180 秒）。' },
  stream_enabled: { label: '流式输出', hint: '开启后边生成边返回。' },
  user_agent: { label: 'User-Agent', hint: '请求头中的客户端标识，留空用默认。' },
  extra_body: { label: '附加请求体', hint: '整体合并进请求 JSON，键冲突时覆盖。' },
  prompt_caching: { label: '提示词缓存', hint: '对支持的渠道开启上下文缓存。' },
  cache_ttl: { label: '缓存时长', hint: '提示词缓存的保留时长。' },
  builtin_search: { label: '内置搜索', hint: '仅 Gemini 与 Claude 协议在请求级生效。' },
  gemini_empty_response_recovery: { label: 'Gemini 空回复补正', hint: '达到输出上限且无正文、工具调用或图片时，凭续接 token 最多补正一次；输出额度最多翻倍。默认关闭。' },
  gemini_empty_response_recovery_max_output_tokens: { label: 'Gemini 补正输出额度上限', unit: 'token', hint: '补正请求中推理与回答的合计额度上限；仅开启空回复补正时生效。' },
  responses_system_prompt_placement: { label: 'Responses 系统指令位置', hint: 'GPT-6.2 起可将稳定指令放在首条 developer 消息中以复用前缀缓存。端点默认须接受空 instructions（若中转会在空 instructions 时注入默认提示词，可在渠道设置“Responses 顶层占位指令”），且 extra_body 不能覆盖 input 或 instructions。不兼容时切回顶层 instructions。' },
  responses_profile: { label: 'Responses 端点形态', hint: '仅 OpenAI Responses 协议使用；standalone-search 提供客户端执行的 web.run，要求渠道支持 alpha/search。' },
  retry_max_attempts: { label: '最大重试次数', hint: '失败后的额外尝试次数，0 表示不重试。' },
  retry_base_delay: { label: '重试基础延迟', unit: '秒' },
  retry_jitter: { label: '重试抖动', hint: '0–1，延迟随机化比例。' },
  moderation_rejection_patterns: { label: '上游审核拦截特征', hint: '每行一条不区分大小写的错误体子串，用于覆写默认审核识别规则；留空继承内置默认，覆盖并置空可关闭该渠道／模型的审核识别。' },
  epoch_context_tokens: { label: '纪元上下文容量', unit: 'token' },
  epoch_cold_idle_seconds: { label: '冷纪元空闲判定时长', unit: '秒' },
  epoch_cold_target_tokens: { label: '冷态压缩目标', unit: 'token' },
  epoch_cold_trigger_tokens: { label: '冷态触发阈值', unit: 'token' },
  epoch_hot_target_tokens: { label: '热态压缩目标', unit: 'token' },
  epoch_cap_tokens: { label: '纪元容量上限', unit: 'token' },
  request_input_token_budget: { label: '单次请求输入预算', unit: 'token' },
  max_inline_media_bytes: { label: '内联媒体大小上限', unit: '字节', hint: '0 表示不限制。' },
  agent_replay_loop_tokens: { label: '代理回放循环 token 数', unit: 'token' },
}

export const PARAM_GROUP_LABELS: Record<string, string> = {
  generation: '生成', connection: '请求与连接', retry: '重试', epoch: '纪元', budget: '预算与媒体',
}

export const PARAM_GROUPS: Record<string, string[]> = {
  generation: ['temperature', 'max_output_tokens', 'style_profile', 'style_overrides', 'persona_few_shot', 'reasoning_effort', 'prompt_caching', 'cache_ttl', 'builtin_search', 'gemini_empty_response_recovery', 'gemini_empty_response_recovery_max_output_tokens', 'responses_profile', 'responses_system_prompt_placement'],
  connection: ['timeout_seconds', 'stream_enabled', 'user_agent', 'extra_body'],
  retry: ['retry_max_attempts', 'retry_base_delay', 'retry_jitter', 'moderation_rejection_patterns'],
  epoch: ['epoch_context_tokens', 'epoch_cold_idle_seconds', 'epoch_cold_target_tokens', 'epoch_cold_trigger_tokens', 'epoch_hot_target_tokens', 'epoch_cap_tokens'],
  budget: ['request_input_token_budget', 'max_inline_media_bytes', 'agent_replay_loop_tokens'],
}

export const PROVIDER_FIELD_LABELS: Record<string, FieldLabel> = {
  id: { label: '渠道 ID', hint: '全局唯一，创建后不可修改。只允许字母、数字、_ . -' },
  protocol: { label: '协议' },
  base_url: { label: 'API 地址', hint: '禁止在 URL 里直接写账号密码。', placeholder: 'https://api.example.com/v1' },
  api_key_env: { label: '密钥环境变量', hint: '只填写根目录 .env 里的变量名，不是密钥本身。', placeholder: 'EXAMPLE_API_KEY' },
  auth_method: { label: '认证方式' },
  enabled: { label: '启用该渠道' },
  default_model: { label: '默认模型', hint: '未指定模型时的兜底选择，必须在模型列表中。' },
  proxy: { label: '代理', placeholder: 'http://127.0.0.1:7890' },
  fallback_urls: { label: '备用地址', hint: '主地址失败时依次尝试。' },
  max_concurrency: { label: '并发请求上限', hint: '留空表示不限。该渠道的所有模型和地址共享此上限。' },
  responses_capability_pack_cache: {
    label: '能力包跨任务缓存复用',
    hint: '默认关闭。开启后，本渠道所有模型的能力包可在同一会话范围内复用静态前缀。请先确认上游支持独立线程。',
  },
  responses_image_generation: {
    label: 'Responses 托管生图',
    hint: '默认开启。关闭后不再声明 image_generation，联网搜索和图片输入保持原有设置。',
  },
  responses_hosted_search: {
    label: 'Responses 托管联网搜索',
    hint: '默认开启。关闭后仅移除托管 web_search 声明与来源回传，保留其他已启用工具，且不会回落到本地搜索。',
  },
  responses_web_run_token_budget: { label: 'web.run 定向回填预算', hint: '留空默认 2400 tokens，与真实剩余窗口取较小值（仅 codex-relay-hosted-tools-with-webrun 生效）。', unit: 'token' },
  responses_instructions_placeholder: {
    label: 'Responses 顶层占位指令',
    hint: '仅 developer_input 模式生效；留空默认发送空字符串。部分中转在空 instructions 时会注入默认提示词，填写简短单行占位可避免。该字段不参与前缀缓存，最多 256 字符。',
    placeholder: 'Follow the developer instructions.',
  },
  headers: { label: '附加请求头', hint: '涉及密钥的值必须写成 ${变量名} 引用。' },
}

export const MODEL_FIELD_LABELS: Record<string, FieldLabel> = {
  model: { label: '模型名', hint: 'API 请求中使用的模型名称。' },
  enabled: { label: '启用' },
  vision: { label: '支持图片', hint: '关闭后不会向该模型发送图片。' },
  context_window: { label: '上下文容量', hint: '留空自动识别；识别失败将无法参与长上下文任务。', unit: 'token' },
}

/** settings 各 section 的中文名 */
export const SETTINGS_SECTION_LABELS: Record<string, string> = {
  runtime: '总开关与默认', triggers: '触发与回复', auto_search: '自动搜索', quick_judge: '快速判定',
  tools: '工具', skills: 'Skill', group_history: '群历史查询', stickers: '表情包子系统', subagents: 'SubAgent 委派', member_profiles: '成员档案', auto_dream: '后台静默整理', mcp: 'MCP 服务', daily_summary: '每日总结', daily_briefing: '每日播报',
  weekly_report: '每周报告', monthly_report: '每月报告', image_preprocessing: '图片预处理',
}

export const SETTINGS_FIELD_LABELS: Record<string, Record<string, FieldLabel>> = {
  runtime: {
    client_cluster: { label: '部署群标识', hint: '可选；仅 QuickQuip Profile 发送，所有渠道共用。', placeholder: 'my-cluster' },
    claude_code_device_id: { label: 'Claude Code 设备标识', hint: '可选的 64 位十六进制 ID；所有 CC 渠道共用。留空使用持久随机身份，可填写已有 CC 的 userID。' },
    gemini_cli_install_id: { label: 'Gemini CLI 安装标识', hint: '可选 UUIDv4；所有 Gemini CLI 渠道共用。留空使用持久随机身份，可填写已有客户端的安装 ID。' },
    enabled: { label: '启用 LLM 功能', hint: '总开关。开启前至少需要一个可用渠道。' },
    animated_media_collage_enabled: {
      label: '动图多帧关键帧拼图',
      hint: '开启后，用户发送的多帧 GIF / 动态 WebP 在送入模型前会采样为 2×2 或 3×3 带角标的关键帧拼图；关闭时退回单帧静态首帧。',
    },
    group_max_concurrency: { label: '单群并发轮次上限', hint: '范围为 1–16，默认 3。私聊固定为 1。' },
    memory_enabled: { label: '启用记忆', hint: '关闭后不再读写群记忆。' },
    default_provider: { label: '默认渠道', hint: '留空自动使用第一个启用的渠道。' },
    default_persona: { label: '默认人格', hint: '未指定群人格时使用的人格名。' },
    history_limit: { label: '上下文消息条数', hint: '每轮带入的历史消息条数。' },
    history_max_messages_per_group: { label: '每群历史缓存上限' },
    memory_limit: { label: '每轮带入记忆条数' },
    memory_max_items_per_group: { label: '每群记忆条数上限' },
    max_prompt_chars: { label: '提示词长度上限', unit: '字符' },
    tool_calling_enabled: { label: '启用工具调用' },
    tool_max_rounds: { label: '工具调用最大轮数' },
    tool_max_calls_per_round: { label: '每轮最大工具调用数' },
    retry_max_attempts: PARAM_LABELS.retry_max_attempts!,
    retry_base_delay: PARAM_LABELS.retry_base_delay!,
    retry_jitter: PARAM_LABELS.retry_jitter!,
    auto_memory_enabled: { label: '旧自动抽取（兼容字段）', hint: '此字段不再执行抽取；开启记忆和工具调用后，由主模型维护条目。' },
    auto_memory_prompt: { label: '旧抽取提示词（兼容字段）' },
    auto_memory_max_tokens: { label: '旧抽取输出上限（兼容字段）', unit: 'token' },
    epoch_context_tokens: PARAM_LABELS.epoch_context_tokens!,
    epoch_cold_idle_seconds: PARAM_LABELS.epoch_cold_idle_seconds!,
    epoch_cold_target_tokens: PARAM_LABELS.epoch_cold_target_tokens!,
    epoch_cold_trigger_tokens: PARAM_LABELS.epoch_cold_trigger_tokens!,
    epoch_hot_target_tokens: PARAM_LABELS.epoch_hot_target_tokens!,
    epoch_cap_tokens: PARAM_LABELS.epoch_cap_tokens!,
    recent_context_token_budget: { label: '近期上下文 token 预算', unit: 'token' },
    recent_context_floor_seconds: { label: '近期上下文保底时长', unit: '秒' },
    request_input_token_budget: PARAM_LABELS.request_input_token_budget!,
    agent_record_retention_days: { label: '代理记录保留天数', unit: '天' },
    agent_record_max_loops_per_scope: { label: '单域代理循环上限' },
    agent_record_max_bytes_per_scope: { label: '单域代理记录字节上限', unit: '字节' },
    agent_delivery_intermediate_enabled: { label: '投递中间过程消息' },
    agent_delivery_final_enabled: { label: '投递最终结果消息' },
    agent_replay_loop_tokens: PARAM_LABELS.agent_replay_loop_tokens!,
    reply_split_threshold_chars: { label: '长回复拆分阈值', unit: '字符', hint: '超过该长度才拆分；必须不大于单条上限。' },
    reply_chunk_max_chars: { label: '拆分后单条上限', unit: '字符' },
    reply_send_interval_ms: { label: '逐条发送间隔', unit: '毫秒' },
    reply_max_chunks_per_loop: { label: '单轮最多发送条数' },
    mention_cooldown_seconds: { label: '同一用户触发冷却', unit: '秒' },
  },
  triggers: {
    default_prefix: { label: '触发前缀', placeholder: '/ai' },
    allow_prefix: { label: '允许前缀触发' },
    allow_at: { label: '允许 @ 触发' },
    empty_prompt_reply: { label: '空内容提示语', hint: '只发触发词没带内容时回复的提示。' },
  },
  auto_search: {
    enabled: { label: '启用自动搜索' },
    search_max_calls_per_round: { label: '每轮最大搜索次数' },
  },
  quick_judge: {
    provider_id: { label: '渠道', hint: '留空跟随默认聊天渠道。' },
    model: { label: '模型', hint: '留空使用该渠道的默认模型。' },
    timeout: { label: '超时', unit: '秒' },
    max_tokens: { label: '输出上限', unit: 'token' },
  },
  tools: {
    enabled: { label: '额外启用工具', hint: '填写内置工具名或唯一注册的 MCP 别名。' },
    enabled_mode: { label: '启用方式', hint: '追加＝在默认集合上加；替换＝严格只用列表内工具。' },
    pinned_packs: { label: '固定到主面的能力包', hint: '填写能力包 ID，按列表顺序准入。' },
    max_main_tools: { label: '主面工具数上限' },
    max_main_schema_tokens: { label: '主面 schema 预算', unit: 'token' },
  },
  capability_packs: {
    enabled: { label: '启用能力包委派' },
    provider_id: { label: '委派渠道', hint: '留空跟随当前对话渠道。' },
    model: { label: '委派模型', hint: '留空使用当前会话模型或委派渠道的默认模型。' },
    timeout_seconds: { label: '委派时限', unit: '秒' },
    max_model_calls: { label: '每次委派的模型调用上限' },
    max_tool_calls: { label: '每次委派的工具调用上限' },
    max_input_tokens: { label: '单次模型输入预算', unit: 'token' },
    max_total_tokens: { label: '委派总预算', unit: 'token' },
    max_concurrent_global: { label: '全局并发上限' },
    max_concurrent_per_scope: { label: '单会话并发上限' },
    report_max_tokens: { label: '回传报告预算', unit: 'token' },
    allow_passive: { label: '允许被动触发时委派' },
  },
  group_history: {
    enabled: {
      label: '启用群历史查询',
      hint: '总默认开关（出厂关）。群可在群设置或 /llm history 单独开关；开启后模型可按需只读检索本群归档历史。',
    },
    recalled_visible_to_llm: {
      label: '归档已撤回消息可见',
      hint: '默认开启（显式标注 [已撤回]）。群可在群设置或 /llm recalled 单独开关；关闭后历史查询、摘要、词云等消费侧隐藏已撤回行。',
    },
    investigation_provider_id: {
      label: '调查执行器渠道',
      hint: '留空＝跟随当前对话渠道；专用历史调查子任务使用的 provider。',
    },
    investigation_model: {
      label: '调查执行器模型', hint: '留空＝跟随渠道默认模型。' },
    investigation_timeout_seconds: { label: '调查总时限', unit: '秒' },
    investigation_max_calls: { label: '调查模型调用数上限', unit: '次' },
    investigation_tool_calls: {
      label: '调查历史工具调用数上限',
      unit: '次',
      hint: '子任务内搜索/阅读/计数工具的总次数（每轮可并行多个）。',
    },
  },
  skills: {
    enabled: { label: '启用 Skill' },
    catalog_dir: {
      label: 'Skill 目录',
      hint: '留空使用项目根目录 skills/；非空仅限受控 skills/ 及其子目录相对路径。',
    },
    catalog_max_bytes: { label: '目录清单字节上限', unit: '字节' },
    resource_max_bytes: { label: '单资源字节上限', unit: '字节' },
    search_max_results: { label: '检索结果上限' },
    search_max_output_bytes: { label: '检索输出字节上限', unit: '字节' },
    script_timeout_ms: { label: '脚本超时', unit: '毫秒' },
    script_max_output_bytes: { label: '脚本输出字节上限', unit: '字节' },
  },
  mcp: {
    enabled: { label: '启用 MCP' },
  },
  daily_summary: {
    enabled: { label: '启用每日总结' },
    generate_cron: { label: '生成时刻（cron）', placeholder: '0 6 * * *' },
    publish_cron: { label: '发布时刻（cron）', placeholder: '0 12 * * *' },
    min_messages: { label: '最少消息数', hint: '当天消息不足则跳过。' },
    summary_length_hint: { label: '篇幅提示', unit: '字' },
  },
  daily_briefing: {
    enabled: { label: '启用每日播报' },
    morning_cron: { label: '早间时刻（cron）' },
    noon_cron: { label: '午间时刻（cron）' },
    evening_cron: { label: '晚间时刻（cron）' },
    min_messages_for_llm: { label: 'LLM 播报的最少消息数' },
    active_users_limit: { label: '活跃用户展示数' },
    hot_words_limit: { label: '热词展示数' },
    sample_messages_limit: { label: '抽样消息数' },
    max_context_chars: { label: '上下文长度上限', unit: '字符' },
    max_output_chars: { label: '播报篇幅上限', unit: '字符' },
  },
  weekly_report: {
    enabled: { label: '启用每周报告' },
    generate_cron: { label: '生成时刻（cron）', placeholder: '0 9 * * 1' },
    publish_cron: { label: '发布时刻（cron）' },
    min_messages: { label: '最少消息数' },
    length_hint: { label: '篇幅提示', unit: '字' },
  },
  monthly_report: {
    enabled: { label: '启用每月报告' },
    generate_cron: { label: '生成时刻（cron）', placeholder: '0 9 1 * *' },
    publish_cron: { label: '发布时刻（cron）' },
    min_messages: { label: '最少消息数' },
    length_hint: { label: '篇幅提示', unit: '字' },
    input_char_budget: { label: '输入字符预算', unit: '字符' },
  },
  image_preprocessing: {
    enabled: { label: '启用图片预处理', hint: '发送图片前先用视觉模型生成描述。' },
    provider_id: { label: '渠道' },
    model: { label: '模型', hint: '留空使用该渠道的默认模型；必须是视觉模型。' },
    max_tokens: { label: '输出上限', unit: 'token' },
    temperature: { label: '温度' },
    prompt: { label: '预处理提示词' },
  },
  stickers: {
    enabled: { label: '启用表情包子系统', hint: '总默认开关（出厂关）。开启后可在群设置或 /llm stickers 按群覆盖。' },
    auto_collect_enabled: { label: '启用旁路自动采集', hint: '仅群聊生效。达到热度门槛的高频表情会由后台低优 VLM 自动筛选并打标入库。' },
    use_public_pool_default: { label: '默认继承公共表情池', hint: '开启后各会话默认可使用管理员维护的全局公共池（pub: 前缀）。' },
    capture_scope: { label: '旁路捕获范围', hint: 'emoji_only 仅捕获动画表情与商城表情；all_images 同时覆盖普通群图。' },
    vlm_provider_id: { label: '后台打标视觉渠道', hint: '留空时依次回退至图片预处理渠道与默认对话渠道，自动跳过非视觉模型。' },
    vlm_model: { label: '后台打标视觉模型', hint: '留空使用该渠道默认模型；须支持视觉输入。' },
    vlm_timeout_seconds: { label: '后台打标单次超时', unit: '秒', hint: '建议不超过 28 秒，防止低优后台任务老化抢占主对话。' },
    auto_min_seen_count: { label: '热度门槛：最少出现次数', unit: '次' },
    auto_min_unique_senders: { label: '热度门槛：最少独立发送者', unit: '人' },
    auto_seen_window_seconds: { label: '热度统计滑动窗口', unit: '秒' },
    auto_group_cooldown_seconds: { label: '单群自动采集冷却', unit: '秒' },
    auto_group_hourly_limit: { label: '单群每小时采集上限', unit: '张' },
    auto_group_daily_limit: { label: '单群每日采集上限', unit: '张' },
    auto_global_daily_limit: { label: '全局每日采集上限', unit: '张' },
    auto_download_concurrency: { label: '旁路下载并发上限' },
    auto_tag_concurrency: { label: '旁路打标并发上限' },
    auto_queue_max: { label: '旁路待处理队列容量' },
    max_stickers_per_scope: { label: '单域表情库容量上限', unit: '张' },
    max_public_stickers: { label: '全局公共池容量上限', unit: '张' },
    negative_ttl_days: { label: '旁路负库屏蔽天数', unit: '天' },
    max_negative_per_scope: { label: '单域负库容量上限', unit: '条' },
    envelope_candidate_limit: { label: '每轮候选表情索引上限', unit: '张' },
    envelope_max_tokens: { label: '信封表情段 token 上限', unit: 'token' },
    max_inspects_per_turn: { label: '单轮最多检视表情数', unit: '张' },
    max_sends_per_turn: { label: '单轮最多发送表情数', unit: '张' },
    send_group_cooldown_seconds: { label: '同会话发表情冷却', unit: '秒' },
    send_same_sticker_cooldown_seconds: { label: '同一张表情冷却', unit: '秒' },
    send_group_hourly_limit: { label: '同会话每小时发表情上限', unit: '张' },
    send_group_daily_limit: { label: '同会话每日发表情上限', unit: '张' },
    allow_in_passive: { label: '允许被动/定时轮次发表情', hint: '关闭后无聊唤醒、接话等被动轮次禁止主动发表情包。' },
  },
  member_profiles: {
    enabled: {
      label: '启用成员档案',
      hint: '总默认开关（默认开启）。开启后在 Turn Envelope 注入在场成员紧凑档案卡，并启用 member_profile 工具；单群可在群 LLM 设置或 /llm profiles 覆盖。',
    },
    archivist_write_enabled: {
      label: '允许对话自动维护档案（Archivist）',
      hint: '开启后主模型可在对话中将显式档案维护委派给内置 Archivist SubAgent；关闭后仅保留只读查人与人工指令/Web 管理。',
    },
    self_bio_enabled: {
      label: '允许普通群友自助修改本人简介与事实',
      hint: '开启后已建档且未锁定的群友可通过 /member bio 或对话更新自己的简介与本人事实（限额独立控制）。',
    },
    envelope_max_participants: {
      label: '信封在场成员卡人数上限',
      unit: '人',
      hint: '每轮 Turn Envelope 最多注入的在场成员条目数（默认 6 人，超出部分折叠为计数提示）。',
    },
    envelope_max_summary_chars: {
      label: '单人摘要字符上限',
      unit: '字',
      hint: 'Turn Envelope 中每位在场成员档案摘要的最大字符数（默认 40 字）。',
    },
    envelope_max_tokens: {
      label: '信封成员档案段预算上限',
      unit: 'token',
      hint: '成员档案在 Turn Envelope 中的总 token 预算上限（默认 250 tokens），超预算按 L0→L1→L2 逐级降级。',
    },
    max_facts_per_member: {
      label: '单人活跃事实上限',
      unit: '条',
      hint: '每位成员在同一作用域内允许保留的活跃 member_facts 条目上限（默认 20 条）。',
    },
    max_self_facts_per_member: {
      label: '单人自助事实上限',
      unit: '条',
      hint: '普通成员本人自助写入的活跃 facts 配额上限（默认 10 条）。',
    },
  },
  auto_dream: {
    enabled: {
      label: '启用后台静默整理',
      hint: '全局默认开关（默认关闭）。推荐先在群 LLM 设置或 /llm dream 按群 Opt-in 试点。',
    },
    tick_interval_minutes: {
      label: '巡检调度间隔',
      unit: '分钟',
      hint: 'APScheduler 后台巡检漏斗的执行周期（默认 15 分钟，范围 5–1440）。',
    },
    min_new_messages: {
      label: '触发所需新消息门槛',
      unit: '条',
      hint: '上次整理之后累积的有效新人类消息条数门槛（默认 25 条，范围 5–500，建议不大于最大扫描窗口）。',
    },
    idle_minutes: {
      label: '群静默空闲门槛',
      unit: '分钟',
      hint: '群内最近一条发言距今至少经过该时长才会触发定时整理（默认 20 分钟，避免与活跃对话冲突）。',
    },
    min_interval_hours: {
      label: '同群最小整理间隔',
      unit: '小时',
      hint: '同一群两次定时整理成功或部分完成之间的最小冷却时长（默认 12 小时，范围 1–168）。',
    },
    max_scan_messages: {
      label: '单次最大扫描窗口',
      unit: '条',
      hint: '单次整理尾部锚定扫描的最大未撤回消息条数（默认 300 条，范围 20–1000）。',
    },
    max_group_runs_per_day: {
      label: '单群每日定时上限',
      unit: '次',
      hint: '单个群每日（北京时间日界）允许定时整理的最大次数（默认 2 次，范围 1–24）。',
    },
    max_global_runs_per_day: {
      label: '全局每日定时上限',
      unit: '次',
      hint: '所有群每日（北京时间日界）合计允许定时整理的最大次数（默认 10 次，范围 1–100）。',
    },
    idle_consolidation_enabled: {
      label: '允许无新消息时定时存量复核',
      hint: '默认关闭。开启后即使未达新消息门槛也允许按冷却周期对存量记忆与事实进行定时整理。',
    },
    tombstone_ttl_days: {
      label: '遗忘墓碑保留天数',
      unit: '天',
      hint: '单条删除群记忆写入遗忘墓碑的自动过期天数（默认 90 天，范围 7–365）。',
    },
    tombstone_prompt_limit: {
      label: '提示词注入墓碑上限',
      unit: '条',
      hint: '每次后台整理最多注入提示词的最近未过期墓碑条数（默认 50 条，范围 0–100）。',
    },
    run_retention_days: {
      label: '运行记录保留天数',
      unit: '天',
      hint: '后台整理运行记录与变更账本（Diff）的保留天数（默认 90 天，范围 7–365）。',
    },
    auto_create_members: {
      label: '允许自动为活跃未建档新人建档',
      hint: '开启后，后台整理可为本群累计有效发言达到门槛且尚未建档的活跃群友自动新建群级成员档案（须含本人亲口发言证据，高权成员须全部本人证据，支持一键逆序回滚）。',
    },
    auto_create_min_messages: {
      label: '自动建档累计有效发言门槛',
      unit: '条',
      hint: '未建档群友在本群清空水位之后的累计未撤回有效发言至少达到该条数，才会进入候选建档名单（默认 10 条，范围 1–500）。',
    },
    auto_create_max_per_run: {
      label: '单次整理最多新建成员数',
      unit: '人',
      hint: '单次后台整理最多自动创建的新成员档案人数上限（默认 3 人，范围 1–20）。',
    },
  },
  subagents: {
    enabled: {
      label: '启用 SubAgent 底座',
      hint: '总开关。关闭后所有基于 SubAgent 底座的内置角色（如 Archivist 档案管理员）均停止委派执行。',
    },
    default_provider_id: {
      label: '默认执行渠道',
      hint: '留空时同步角色（如 Archivist）继承当前对话渠道，后台静默角色回退默认对话渠道。',
    },
    default_model: {
      label: '默认执行模型',
      hint: '留空使用所选渠道的默认模型；填写模型前须先指定执行渠道。',
    },
    default_reasoning_effort: {
      label: '默认思考档位',
      hint: '留空表示不发送思考参数，遵循模型默认行为。',
    },
    timeout_seconds: { label: '默认单次超时', unit: '秒', hint: '单次 SubAgent 运行的全局默认超时上限。' },
    max_model_calls: { label: '默认模型调用上限', unit: '次', hint: '单次 SubAgent 最多执行的模型推理轮次。' },
    max_tool_calls: { label: '默认工具调用上限', unit: '次', hint: '单次 SubAgent 最多执行的内部工具调用总次数。' },
    max_input_tokens: { label: '默认单次输入预算', unit: 'token', hint: '子循环单次模型调用的输入 token 上限。' },
    max_total_tokens: { label: '默认总 token 预算', unit: 'token', hint: '子循环累计消耗的输入+输出 token 上限。' },
    max_concurrent_global: { label: '全局并发上限', hint: '全实例同时运行的 SubAgent 数量上限；满池立即返回 busy 不排队。' },
    max_concurrent_per_scope: { label: '单会话并发上限', hint: '单个群/会话同时允许运行的 SubAgent 数量上限。' },
  },
}

/** SubAgent 角色级覆盖字段标签（供 SubAgentsConfigPanel 复用） */
export const SUBAGENT_ROLE_FIELD_LABELS: Record<string, FieldLabel> = {
  enabled: { label: '启用该角色', hint: '关闭后仅停用该角色委派，不影响其他 SubAgent 角色。' },
  provider_id: { label: '角色专用渠道', hint: '留空继承 SubAgent 全局默认渠道（全局留空时继承当前对话渠道）。' },
  model: { label: '角色专用模型', hint: '留空使用角色渠道默认模型；填写模型前须先指定渠道。' },
  reasoning_effort: { label: '思考档位覆盖', hint: '留空继承 SubAgent 全局默认思考档位。' },
  timeout_seconds: { label: '超时上限覆盖', unit: '秒', hint: '留空使用角色内置默认（Archivist 默认 18 秒）。' },
  max_model_calls: { label: '模型调用上限覆盖', unit: '次', hint: '留空使用角色内置默认（Archivist 默认 4 次）。' },
  max_tool_calls: { label: '工具调用上限覆盖', unit: '次', hint: '留空使用角色内置默认（Archivist 默认 6 次）。' },
  max_input_tokens: { label: '单次输入预算覆盖', unit: 'token', hint: '留空继承 SubAgent 全局默认。' },
  max_total_tokens: { label: '总 token 预算覆盖', unit: 'token', hint: '留空继承 SubAgent 全局默认。' },
}

export const ROUTE_LABELS: Record<string, FieldLabel> = {
  daily_summary: { label: '每日总结' },
  daily_briefing: { label: '每日播报' },
  weekly_report: { label: '每周报告' },
  monthly_report: { label: '每月报告' },
}

export const MCP_TRANSPORT_OPTIONS = ['stdio', 'http', 'sse', 'docker']
export const MCP_PULL_POLICY_OPTIONS = ['always', 'missing', 'never']
export const MCP_NEGOTIATION_OPTIONS = ['legacy', 'auto', 'modern']

/** 枚举值的中文显示名（提交仍用后端枚举值） */
export const ENUM_OPTION_LABELS: Record<string, Record<string, string>> = {
  'tools.enabled_mode': { append: '追加（默认集合之上追加）', replace: '替换（只用列表内工具）' },
  'stickers.capture_scope': { emoji_only: '仅表情段（动画表情与商城表情）', all_images: '全部群图片（含普通图片）' },
  'subagents.default_reasoning_effort': { '': '不覆盖（默认）', low: 'low', medium: 'medium', high: 'high', xhigh: 'xhigh', max: 'max', ultra: 'ultra' },
}

/* ────────────────────────────────────────────────────────────────────────
 * 差异人话化：后端对数组段（providers/pricing/routes）整段返回 before/after，
 * 这里按对象身份（渠道 ID、价格组合、路由链）整理成可审查的增删改。
 * ──────────────────────────────────────────────────────────────────────── */

export interface ChangeSummary { title: string; lines: string[] }

function compactJson(value: JsonValue, limit = 200): string {
  const text = typeof value === 'string' ? value : JSON.stringify(value)
  if (text === undefined) return '（空）'
  return text.length > limit ? `${text.slice(0, limit)}…` : text
}

function byIdentity(list: JsonValue[], keyOf: (item: JsonObject) => string): Map<string, JsonObject> {
  const map = new Map<string, JsonObject>()
  for (const item of list) if (isObject(item)) map.set(keyOf(item), item)
  return map
}

function changedKeys(before: JsonObject, after: JsonObject): string[] {
  const keys = new Set([...Object.keys(before), ...Object.keys(after)])
  return [...keys].filter(key => JSON.stringify(before[key] ?? null) !== JSON.stringify(after[key] ?? null))
}

function describeProviders(before: JsonValue, after: JsonValue): string[] {
  if (!Array.isArray(before) || !Array.isArray(after)) return []
  const beforeMap = byIdentity(before, item => String(item.id ?? ''))
  const afterMap = byIdentity(after, item => String(item.id ?? ''))
  const lines: string[] = []
  for (const [id, item] of afterMap) if (!beforeMap.has(id)) lines.push(`新增渠道 ${id}（${(item.models as JsonValue[])?.length ?? 0} 个模型）`)
  for (const id of beforeMap.keys()) if (!afterMap.has(id)) lines.push(`删除渠道 ${id}`)
  for (const [id, next] of afterMap) {
    const prev = beforeMap.get(id)
    if (!prev) continue
    for (const key of changedKeys(prev, next)) {
      const label = PROVIDER_FIELD_LABELS[key]?.label || key
      if (key === 'models') {
        const prevModels = byIdentity(Array.isArray(prev.models) ? prev.models : [], m => String(m.model ?? ''))
        const nextModels = byIdentity(Array.isArray(next.models) ? next.models : [], m => String(m.model ?? ''))
        for (const name of nextModels.keys()) if (!prevModels.has(name)) lines.push(`渠道 ${id}：新增模型 ${name}`)
        for (const name of prevModels.keys()) if (!nextModels.has(name)) lines.push(`渠道 ${id}：删除模型 ${name}`)
        for (const [name, model] of nextModels) {
          const old = prevModels.get(name)
          if (!old) continue
          for (const modelKey of changedKeys(old, model)) {
            if (modelKey === 'parameters') {
              lines.push(...describeParams(isObject(old.parameters) ? old.parameters : {}, isObject(model.parameters) ? model.parameters : {}, `渠道 ${id} · 模型 ${name}`))
            } else {
              lines.push(`渠道 ${id} · 模型 ${name}：${MODEL_FIELD_LABELS[modelKey]?.label || modelKey} ${compactJson(old[modelKey] ?? null, 40)} → ${compactJson(model[modelKey] ?? null, 40)}`)
            }
          }
        }
        // 同一集合的顺序变化也要可审查
        const prevOrder = (Array.isArray(prev.models) ? prev.models : []).map(m => isObject(m) ? String(m.model ?? '') : '').filter(Boolean)
        const nextOrder = (Array.isArray(next.models) ? next.models : []).map(m => isObject(m) ? String(m.model ?? '') : '').filter(Boolean)
        if (prevOrder.length === nextOrder.length && prevOrder.every(name => nextOrder.includes(name)) && JSON.stringify(prevOrder) !== JSON.stringify(nextOrder)) {
          lines.push(`渠道 ${id}：模型顺序 ${prevOrder.join('、')} → ${nextOrder.join('、')}`)
        }
      } else if (key === 'parameters') {
        lines.push(...describeParams(isObject(prev.parameters) ? prev.parameters : {}, isObject(next.parameters) ? next.parameters : {}, `渠道 ${id}`))
      } else if (key === 'aliases') {
        lines.push(`渠道 ${id}：别名变更`)
      } else {
        lines.push(`渠道 ${id}：${label} ${compactJson(prev[key] ?? null, 60)} → ${compactJson(next[key] ?? null, 60)}`)
      }
    }
  }
  // 渠道自身的顺序变化
  const prevIds = before.filter(isObject).map(item => String(item.id ?? ''))
  const nextIds = after.filter(isObject).map(item => String(item.id ?? ''))
  if (prevIds.length === nextIds.length && prevIds.every(id => nextIds.includes(id)) && JSON.stringify(prevIds) !== JSON.stringify(nextIds)) {
    lines.push(`渠道顺序：${prevIds.join('、')} → ${nextIds.join('、')}`)
  }
  return lines
}

/** 参数覆盖层的逐字段差异：中文名 + 旧值 → 新值（null 表示恢复继承） */
function describeParams(prev: JsonObject, next: JsonObject, prefix: string): string[] {
  return changedKeys(prev, next).map(key => {
    const label = PARAM_LABELS[key]?.label || key
    const oldText = prev[key] === null || prev[key] === undefined ? '跟随上层' : compactJson(prev[key] ?? null, 40)
    const newText = next[key] === null || next[key] === undefined ? '跟随上层' : compactJson(next[key] ?? null, 40)
    return `${prefix}：${label} ${oldText} → ${newText}`
  })
}

function describePricing(before: JsonValue, after: JsonValue): string[] {
  if (!Array.isArray(before) || !Array.isArray(after)) return []
  const keyOf = (item: JsonObject) => `${String(item.provider_id ?? '')}::${String(item.model ?? '')}`
  const nameOf = (item: JsonObject) => `${item.provider_id} · ${item.model}`
  const beforeMap = byIdentity(before, keyOf)
  const afterMap = byIdentity(after, keyOf)
  const lines: string[] = []
  for (const [key, item] of afterMap) if (!beforeMap.has(key)) lines.push(`新增价格 ${nameOf(item)}：输入 ${compactJson(item.input_per_mtok ?? null, 20)} / 输出 ${compactJson(item.output_per_mtok ?? null, 20)}`)
  for (const [key, item] of beforeMap) if (!afterMap.has(key)) lines.push(`删除价格 ${nameOf(item)}`)
  for (const [key, next] of afterMap) {
    const prev = beforeMap.get(key)
    if (!prev) continue
    for (const field of changedKeys(prev, next).filter(k => !['source', 'confidence'].includes(k))) {
      lines.push(`价格 ${nameOf(next)}：${PRICE_FIELD_LABELS[field] || field} ${compactJson(prev[field] ?? null, 20)} → ${compactJson(next[field] ?? null, 20)}`)
    }
  }
  return lines
}

const PRICE_FIELD_LABELS: Record<string, string> = {
  input_per_mtok: '输入价', output_per_mtok: '输出价', cache_read_per_mtok: '缓存读价', cache_write_per_mtok: '缓存写价',
}

function describeRoutes(fieldPath: string, before: JsonValue, after: JsonValue): string[] {
  const name = fieldPath.replace(/^routes\.?/, '')
  const label = ROUTE_LABELS[name]?.label || name
  const chainOf = (value: JsonValue) => (Array.isArray(value) ? value : [])
    .map(entry => entry === '@default' ? '默认渠道' : isObject(entry) ? `${entry.provider_id}/${entry.model}` : String(entry))
  const beforeChain = chainOf(before)
  const afterChain = chainOf(after)
  if (JSON.stringify(beforeChain) === JSON.stringify(afterChain)) return []
  const text = (chain: string[]) => chain.length ? chain.join(' → ') : '（空，等同默认渠道）'
  return [`${label}：${text(beforeChain)} ⇒ ${text(afterChain)}`]
}

function describeStyleProfiles(before: JsonValue, after: JsonValue): string[] {
  if (!isObject(before) || !isObject(after)) return []
  const lines: string[] = []
  for (const name of Object.keys(after)) if (before[name] === undefined) lines.push(`新增风格 ${name}`)
  for (const name of Object.keys(before)) if (after[name] === undefined) lines.push(`删除风格 ${name}`)
  for (const name of Object.keys(after)) if (before[name] !== undefined && before[name] !== after[name]) lines.push(`修改风格 ${name}`)
  return lines
}

/**
 * 把一条 {field_path, before, after} 差异整理成人类可读摘要。
 * lines 为空表示无法结构化（调用方回退到原始 JSON 展示）。
 */
export function describeChange(fieldPath: string, before: JsonValue, after: JsonValue): ChangeSummary {
  if (fieldPath === 'providers') return { title: '渠道', lines: describeProviders(before, after) }
  if (fieldPath === 'pricing') return { title: '价格', lines: describePricing(before, after) }
  if (fieldPath === 'style_profiles') return { title: '回复风格', lines: describeStyleProfiles(before, after) }
  if (fieldPath.startsWith('routes')) {
    const names = fieldPath === 'routes' && isObject(before) && isObject(after)
      ? [...new Set([...Object.keys(before), ...Object.keys(after)])]
      : [fieldPath.replace(/^routes\.?/, '')]
    const lines = names.flatMap(name => describeRoutes(name, isObject(before) ? before[name] ?? [] : before, isObject(after) ? after[name] ?? [] : after))
    return { title: '功能路由', lines }
  }
  return { title: fieldPath, lines: [] }
}

/** 从字符串中提取 ${VAR} / ${VAR:-default} 形式的环境变量名 */
export function envVarRefs(value: unknown): string[] {
  if (typeof value !== 'string') return []
  const names: string[] = []
  for (const match of value.matchAll(/\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-[^}]*)?\}/g)) names.push(match[1]!)
  return names
}

/** 收集一个渠道对象里被引用的全部环境变量名（api_key_env + headers/proxy/URL 内联引用） */
export function providerEnvVars(provider: JsonObject): string[] {
  const names = new Set<string>()
  if (typeof provider.api_key_env === 'string' && provider.api_key_env) names.add(provider.api_key_env)
  for (const value of Object.values(isObject(provider.headers) ? provider.headers : {})) for (const name of envVarRefs(value)) names.add(name)
  for (const key of ['base_url', 'proxy']) for (const name of envVarRefs(provider[key])) names.add(name)
  if (Array.isArray(provider.fallback_urls)) for (const url of provider.fallback_urls) for (const name of envVarRefs(url)) names.add(name)
  return [...names]
}

/** 纪元六参数的顺序约束（文档级强校验同款）：返回第一条不满足的提示，满足返回空串 */
export function epochChainError(values: Record<string, unknown>): string {
  const n = (key: string) => (typeof values[key] === 'number' ? values[key] as number : NaN)
  const [ctx, target, trigger, hot, cap] = ['epoch_context_tokens', 'epoch_cold_target_tokens', 'epoch_cold_trigger_tokens', 'epoch_hot_target_tokens', 'epoch_cap_tokens'].map(n)
  if ([ctx, target, trigger, hot, cap].some(value => Number.isNaN(value))) return ''
  if (!(target > 0 && target < trigger)) return '冷态压缩目标必须大于 0 且小于冷态触发阈值'
  if (!(trigger <= hot)) return '冷态触发阈值必须不大于热态压缩目标'
  if (!(hot < cap)) return '热态压缩目标必须小于纪元容量上限'
  if (!(ctx > 0)) return '纪元上下文容量必须大于 0'
  return ''
}

/** 将 Unix 秒/毫秒或 ISO 时间格式化为 YYYY-MM-DD HH:mm */
export function formatVersionTime(raw: number | string | null | undefined): string {
  if (raw === null || raw === undefined || raw === '') return ''
  let date: Date
  if (typeof raw === 'number') {
    if (!Number.isFinite(raw) || raw <= 0) return ''
    date = new Date(raw < 1e11 ? raw * 1000 : raw)
  } else {
    const trimmed = raw.trim()
    if (!trimmed) return ''
    const num = Number(trimmed)
    date = Number.isFinite(num) && num > 0
      ? new Date(num < 1e11 ? num * 1000 : num)
      : new Date(trimmed)
  }
  if (Number.isNaN(date.getTime())) return ''
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`
}

/** 版本标记「2026-10-14 15:30 (备注)」，替代 v1 等自增修订号 */
export function formatVersionLabel(
  timestamp?: number | string | null,
  note?: string | null,
  fallback = '时间待同步',
): string {
  const timeText = formatVersionTime(timestamp)
  const cleanNote = typeof note === 'string' ? note.trim() : ''
  if (timeText && cleanNote) return `${timeText} (${cleanNote})`
  if (timeText) return timeText
  if (cleanNote) return `${fallback} (${cleanNote})`
  return fallback
}

const PRICING_UPGRADE_TEXT: Record<string, string> = {
  converted: '已归属到渠道',
  duplicate_dropped: '与渠道价格重复，已移除',
  superseded_dropped: '对应渠道已有价格，已移除',
  ambiguous_dropped: '多个渠道配置了该模型，无法归属，已移除',
  unmatched_dropped: '没有渠道配置该模型，已移除',
  unknown_provider_dropped: '所属渠道不存在，已移除',
}

/** 校验/导入预览警告的人话版本；未知代码回退后端 message */
export function configWarningText(warning: JsonValue): string {
  if (!isObject(warning)) return String(warning)
  const details = isObject(warning.details) ? warning.details : {}
  if (warning.code === 'pricing_upgraded') {
    const target = details.kind === 'converted' ? `（${details.provider_id} · ${details.target_model}）` : ''
    return `旧格式价格「${details.model}」${PRICING_UPGRADE_TEXT[String(details.kind)] || String(details.kind)}${target}`
  }
  if (warning.code === 'price_missing') return `渠道模型未定价：${String(warning.field_path).replace(/^providers\./, '').replace(/\.models$/, '')} · ${details.model}`
  if (warning.code === 'price_orphan') return `价格不在渠道模型清单：${details.provider_id} · ${details.model}`
  return typeof warning.message === 'string' ? warning.message : String(warning)
}
