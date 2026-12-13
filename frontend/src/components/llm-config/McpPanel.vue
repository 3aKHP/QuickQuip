<template>
  <div class="mcp-panel">
    <UiCard padding="lg">
      <div class="mcp-panel__top">
        <div class="mcp-panel__top-form">
          <SettingsForm section="mcp" :fields="['enabled']" />
          <p v-if="liveSurface" class="mcp-panel__note">
            最近主面 · 修订 {{ liveSurface.revision }} · {{ liveSurface.chat_type === 'private' ? '私聊' : '群聊' }}
            · {{ liveSurface.provider }}/{{ liveSurface.model }} · 准入 {{ liveSurface.admitted_count }} 个工具
            · 约 {{ liveSurface.estimated_schema_tokens }} schema token
          </p>
          <p v-if="liveSurface?.skipped_groups.length" class="mcp-panel__note">
            预算跳过 {{ liveSurface.skipped_groups.join('、') }}
          </p>
          <p class="mcp-panel__note">MCP 服务为机器人提供外部工具。修改后点击顶部「保存草稿 → 应用到 Bot」触发重连。</p>
        </div>
        <div class="mcp-panel__top-actions">
          <span v-if="liveSummary" class="mcp-live-summary">{{ liveSummary }}</span>
          <UiButton size="sm" variant="ghost" icon="RefreshCw" :loading="loadingLive" @click="loadLiveStatus(true)">刷新连接状态</UiButton>
        </div>
      </div>
      <p v-if="liveError" class="mcp-live-error">{{ liveError }}</p>
    </UiCard>

    <UiCard v-for="(server, index) in servers" :key="serverKeys[index] ?? index" padding="lg" :accent="server.enabled === false ? undefined : 'cyan'">
      <header class="server-head">
        <input
          class="server-head__id"
          :value="String(server.id ?? '')"
          placeholder="服务 ID"
          autocomplete="off"
          spellcheck="false"
          @input="patch(index, { id: ($event.target as HTMLInputElement).value })"
        />
        <UiTag size="sm" variant="info">{{ server.transport || 'stdio' }}</UiTag>
        <template v-if="liveFor(server)">
          <span class="live-status">
            <span class="live-dot" :class="dotClass(liveFor(server)!)" />
            <span class="live-status__text">{{ statusText(liveFor(server)!) }}</span>
          </span>
          <UiTag v-if="liveFor(server)!.era_tag" size="sm" variant="info">{{ liveFor(server)!.era_tag }}</UiTag>
          <span v-if="liveFor(server)!.negotiated_protocol_version" class="live-meta mono">v{{ liveFor(server)!.negotiated_protocol_version }}</span>
          <span class="live-meta">发现 {{ liveFor(server)!.discovered_count ?? liveFor(server)!.tool_count }}
            · 注册 {{ liveFor(server)!.registered_count ?? liveFor(server)!.tool_count }}
            <template v-if="liveFor(server)!.main_admitted_count != null">
              · 主面 {{ liveFor(server)!.main_admitted_count }}
            </template></span>
        </template>
        <UiToggle size="sm" :model-value="server.enabled !== false" @update:model-value="patch(index, { enabled: $event })" />
        <button type="button" class="server-remove" title="删除该服务" @click="remove(index)"><UiIcon name="Trash2" :size="14" /></button>
      </header>

      <div v-if="liveFor(server)?.error" class="server-live-error">
        <UiIcon name="AlertTriangle" :size="14" />
        <span>{{ liveFor(server)!.error }}</span>
      </div>

      <p v-if="liveFor(server)?.unmatched_exclude_tools?.length" class="mcp-panel__note">
        未命中的排除项 {{ liveFor(server)!.unmatched_exclude_tools!.join('、') }}
      </p>
      <p v-if="liveFor(server)?.bindings_pending" class="mcp-panel__note">正在等待重新列举工具。</p>
      <details v-if="liveFor(server)?.tools?.length" class="server-live-tools">
        <summary>已注册工具（{{ liveFor(server)!.tools.length }}）</summary>
        <div class="server-live-tools__list">
          <div v-for="tool in liveFor(server)!.tools" :key="tool.name" class="server-live-tool">
            <span class="server-live-tool__name mono">{{ tool.alias || tool.name }}</span>
            <span class="server-live-tool__desc">{{ tool.description }}</span>
          </div>
        </div>
      </details>

      <div class="server-grid">
        <SettingField label="传输方式" :model-value="String(server.transport ?? 'stdio')" :options="transportOptions" @update:model-value="onTransportChange(index, String($event))" />
        <SettingField label="超时" unit="秒" :meta="{ type: 'number', minimum: 0.01 }" :model-value="numberOr(server.timeout_seconds, 30)" @update:model-value="patch(index, { timeout_seconds: $event })" />
        <SettingField label="工具名前缀" :model-value="String(server.tool_prefix ?? '')" hint="给该服务的工具名加前缀，避免撞名。留空不加。" @update:model-value="patch(index, { tool_prefix: $event === '' ? null : $event })" />

        <template v-if="transportOf(server) === 'stdio'">
          <SettingField class="server-grid__wide" label="启动命令" :model-value="String(server.command ?? '')" placeholder="npx 或 /path/to/server" @update:model-value="patch(index, { command: String($event) })" />
          <div class="server-grid__wide">
            <p class="sub-label">命令参数</p>
            <StringListEditor :model-value="stringList(server.args)" @update:model-value="patch(index, { args: $event })" />
          </div>
          <SettingField label="工作目录" :model-value="String(server.cwd ?? '')" hint="留空使用 Bot 进程目录。" @update:model-value="patch(index, { cwd: $event === '' ? null : $event })" />
          <div class="server-grid__wide">
            <p class="sub-label">环境变量 <UiInfoTip text="密钥值必须写成 ${变量名} 引用，不能直接填写。" /></p>
            <KeyValueEditor :model-value="objectValue(server.env)" value-placeholder="值（密钥用 ${变量名} 引用）" @update:model-value="patch(index, { env: $event })" />
          </div>
        </template>

        <template v-else-if="transportOf(server) === 'docker'">
          <SettingField class="server-grid__wide" label="镜像" :model-value="String(server.image ?? '')" placeholder="org/mcp-server:latest" @update:model-value="patch(index, { image: String($event) })" />
          <SettingField label="Docker 命令" :model-value="String(server.docker_command ?? 'docker')" @update:model-value="patch(index, { docker_command: String($event) })" />
          <SettingField label="拉取策略" :model-value="String(server.pull_policy ?? 'missing')" :options="pullPolicyOptions" @update:model-value="patch(index, { pull_policy: String($event) })" />
          <div class="server-grid__wide">
            <p class="sub-label">Docker 参数</p>
            <StringListEditor :model-value="stringList(server.docker_args)" @update:model-value="patch(index, { docker_args: $event })" />
          </div>
          <div class="server-grid__wide">
            <p class="sub-label">容器启动参数</p>
            <StringListEditor :model-value="stringList(server.args)" @update:model-value="patch(index, { args: $event })" />
          </div>
          <div class="server-grid__wide">
            <p class="sub-label">挂载</p>
            <StringListEditor :model-value="stringList(server.mounts)" placeholder="宿主路径:容器路径" @update:model-value="patch(index, { mounts: $event })" />
          </div>
          <SettingField label="网络" :model-value="String(server.network ?? '')" @update:model-value="patch(index, { network: $event === '' ? null : $event })" />
          <SettingField label="容器工作目录" :model-value="String(server.container_workdir ?? '')" @update:model-value="patch(index, { container_workdir: $event === '' ? null : $event })" />
          <div class="server-grid__wide">
            <p class="sub-label">环境变量 <UiInfoTip text="密钥值必须写成 ${变量名} 引用，不能直接填写。" /></p>
            <KeyValueEditor :model-value="objectValue(server.env)" value-placeholder="值（密钥用 ${变量名} 引用）" @update:model-value="patch(index, { env: $event })" />
          </div>
        </template>

        <template v-else>
          <SettingField class="server-grid__wide" label="服务地址" :model-value="String(server.url ?? '')" :placeholder="MCP_SERVER_URL_PLACEHOLDER" @update:model-value="patch(index, { url: String($event) })" />
          <div class="server-grid__wide">
            <p class="sub-label">请求头 <UiInfoTip text="密钥值必须写成 ${变量名} 引用，不能直接填写。" /></p>
            <KeyValueEditor :model-value="objectValue(server.headers)" value-placeholder="值（密钥用 ${变量名} 引用）" @update:model-value="patch(index, { headers: $event })" />
          </div>
        </template>

        <template v-if="String(server.transport ?? '') === 'http'">
          <SettingField label="协议协商" :model-value="String(server.negotiation ?? 'legacy')" :options="negotiationOptions" hint="自动/现代模式要求填写支持的协议版本。" @update:model-value="patch(index, { negotiation: String($event) })" />
          <SettingField label="协议版本" :model-value="String(server.protocol_version ?? '2025-03-26')" @update:model-value="patch(index, { protocol_version: String($event) })" />
          <div v-if="server.negotiation === 'auto' || server.negotiation === 'modern'" class="server-grid__wide">
            <p class="sub-label">支持的协议版本</p>
            <StringListEditor :model-value="stringList(server.supported_protocol_versions)" placeholder="2025-03-26" @update:model-value="patch(index, { supported_protocol_versions: $event })" />
          </div>
        </template>

        <div class="server-grid__wide">
          <p class="sub-label">只装载这些工具 <UiInfoTip text="留空不限制。" /></p>
          <StringListEditor :model-value="stringList(server.include_tools)" @update:model-value="patch(index, { include_tools: $event })" />
        </div>
        <div class="server-grid__wide">
          <p class="sub-label">排除这些工具</p>
          <StringListEditor :model-value="stringList(server.exclude_tools)" @update:model-value="patch(index, { exclude_tools: $event })" />
        </div>
      </div>
    </UiCard>

    <div class="mcp-panel__add">
      <UiButton icon="Plus" @click="add">添加 MCP 服务</UiButton>
      <UiEmpty v-if="!servers.length" icon="Network" title="暂无 MCP 服务" description="添加后机器人即可调用外部工具" />
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import UiButton from '../ui/UiButton.vue'
import UiCard from '../ui/UiCard.vue'
import UiEmpty from '../ui/UiEmpty.vue'
import UiIcon from '../ui/UiIcon.vue'
import UiInfoTip from '../ui/UiInfoTip.vue'
import UiTag from '../ui/UiTag.vue'
import UiToggle from '../ui/UiToggle.vue'
import SettingField from './SettingField.vue'
import StringListEditor from './StringListEditor.vue'
import KeyValueEditor from './KeyValueEditor.vue'
import SettingsForm from './SettingsForm.vue'
import { fetchMcpDashboard, type McpDashboardResponse, type McpServer } from '../../api/mcpDashboard'
import { injectLlmConfigStore } from '../../composables/useLlmConfigStore'
import { toast } from '../../toast'
import { MCP_NEGOTIATION_OPTIONS, MCP_PULL_POLICY_OPTIONS, MCP_TRANSPORT_OPTIONS, fieldTemplate, isObject, type JsonObject, type JsonValue } from '../../lib/llmConfig'

const store = injectLlmConfigStore()

const liveServers = ref<McpServer[]>([])
const liveSurface = ref<McpDashboardResponse['surface']>(null)
const loadingLive = ref(false)
const liveError = ref('')

async function loadLiveStatus(manual = false) {
  loadingLive.value = true
  if (manual) liveError.value = ''
  try {
    const data = await fetchMcpDashboard()
    liveServers.value = data.servers || []
    liveSurface.value = data.surface
    liveError.value = ''
  } catch (e: unknown) {
    const message = (e as Error).message || '读取 MCP 运行状态失败'
    if (manual) {
      liveError.value = `刷新连接状态失败：${message}`
      toast(liveError.value, 'error')
    }
  } finally {
    loadingLive.value = false
  }
}

function liveFor(server: JsonObject): McpServer | undefined {
  const id = String(server.id ?? '')
  return id ? liveServers.value.find(item => item.id === id) : undefined
}

const liveSummary = computed(() => {
  if (!liveServers.value.length) return ''
  const connected = liveServers.value.filter(s => s.connected).length
  const totalTools = liveServers.value.reduce((acc, s) => acc + (s.tool_count || 0), 0)
  return `运行态：${connected}/${liveServers.value.length} 已连接 · ${totalTools} 个工具`
})

function statusText(s: McpServer): string {
  if (s.connected) return '已连接'
  if (s.runtime_available === false) return '状态未知'
  if (!s.enabled) return '已禁用'
  return '连接失败'
}

function dotClass(s: McpServer): string {
  if (s.connected) return 'live-dot--ok'
  if (!s.enabled) return 'live-dot--off'
  if (s.runtime_available === false) return 'live-dot--unk'
  return 'live-dot--err'
}

const servers = computed<JsonObject[]>(() => {
  const settings = store.document.value?.settings
  const mcp = isObject(settings) && isObject(settings.mcp) ? settings.mcp : {}
  return Array.isArray(mcp.servers) ? mcp.servers.filter(isObject) : []
})

const transportOptions = MCP_TRANSPORT_OPTIONS.map(value => ({ value, label: value }))
const pullPolicyOptions = MCP_PULL_POLICY_OPTIONS.map(value => ({ value, label: { always: '总是拉取', missing: '缺失才拉取', never: '从不拉取' }[value]! }))
const negotiationOptions = MCP_NEGOTIATION_OPTIONS.map(value => ({ value, label: { legacy: '旧版（固定版本）', auto: '自动协商', modern: '现代（仅新版本）' }[value]! }))

// 含 "//" 的占位文本必须经常量绑定：vue-tsc 3.3.12+ 模板 codegen 会把组件 props 里的 "//"
// 误改写为块注释导致虚拟文件解析失败（language-tools#6264），直接写在模板里会让全文件报 TS2304
const MCP_SERVER_URL_PLACEHOLDER = 'https://example.com/mcp'

const EMPTY_OBJ: JsonObject = Object.freeze({})
let nextServerKey = 1
const serverKeys = ref<number[]>(servers.value.map(() => nextServerKey++))
let selfMcpCommit = false
watch(servers, list => {
  if (selfMcpCommit) {
    selfMcpCommit = false
    while (serverKeys.value.length < list.length) serverKeys.value.push(nextServerKey++)
    if (serverKeys.value.length > list.length) serverKeys.value.length = list.length
    return
  }
  serverKeys.value = list.map(() => nextServerKey++)
})

function mcpSection(): JsonObject {
  const settings = store.document.value?.settings
  return isObject(settings) && isObject(settings.mcp) ? settings.mcp : {}
}
function commit(next: JsonObject[]) { selfMcpCommit = true; store.updateSettingsSection('mcp', { ...mcpSection(), servers: next }) }
function patch(index: number, fields: JsonObject) { commit(servers.value.map((server, i) => i === index ? { ...server, ...fields } : server)) }
function onTransportChange(index: number, transport: string) {
  const fields: JsonObject = { transport }
  if (transport !== 'http') fields.negotiation = 'legacy'
  patch(index, fields)
}
function remove(index: number) {
  if (!confirm(`确定删除 MCP 服务「${servers.value[index]?.id || '未命名'}」？`)) return
  serverKeys.value.splice(index, 1)
  commit(servers.value.filter((_, i) => i !== index))
}
function add() {
  serverKeys.value.push(nextServerKey++)
  commit([...servers.value, structuredClone(fieldTemplate('servers'))])
}

function transportOf(server: JsonObject) { const value = String(server.transport ?? 'stdio'); return value === 'sse' ? 'http' : value }
function stringList(value: JsonValue | undefined): string[] { return Array.isArray(value) ? value.map(String) : [] }
function objectValue(value: JsonValue | undefined): JsonObject { return isObject(value) ? value : EMPTY_OBJ }
function numberOr(value: JsonValue | undefined, fallback: number) { return typeof value === 'number' ? value : fallback }

onMounted(() => { void loadLiveStatus(false) })
</script>

<style scoped>
.mcp-panel {
  display: grid;
  gap: var(--qq-gap-md);
}

.mcp-panel__top {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--qq-gap-md);
  flex-wrap: wrap;
}

.mcp-panel__top-form {
  flex: 1;
  min-width: 240px;
}

.mcp-panel__top-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.mcp-live-summary {
  font-size: var(--qq-text-xs);
  color: var(--qq-text-muted);
}

.mcp-live-error {
  margin: var(--qq-gap-xs) 0 0;
  color: var(--qq-danger);
  font-size: var(--qq-text-xs);
}

.mcp-panel__note {
  margin: var(--qq-gap-sm) 0 0;
  color: var(--qq-text-muted);
  font-size: var(--qq-text-sm);
}

.server-head {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-bottom: var(--qq-gap-md);
  flex-wrap: wrap;
}

.server-head__id {
  flex: 1;
  min-width: 140px;
  max-width: 260px;
  padding: 7px 10px;
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-md);
  background: var(--qq-bg);
  color: var(--qq-text);
  font: inherit;
  font-size: var(--qq-text-sm);
  font-family: var(--qq-font-mono);
  font-weight: 600;
}

.live-status {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: var(--qq-text-xs);
  color: var(--qq-text-muted);
}

.live-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
}

.live-dot--ok { background: var(--qq-success); }
.live-dot--err { background: var(--qq-danger); }
.live-dot--off { background: var(--qq-text-muted); }
.live-dot--unk { background: var(--qq-warn); }

.live-meta {
  font-size: var(--qq-text-xs);
  color: var(--qq-text-muted);
}

.mono {
  font-family: var(--qq-font-mono);
}

.server-live-error {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-bottom: var(--qq-gap-sm);
  padding: 6px 10px;
  border-radius: var(--qq-radius-sm);
  background: var(--qq-danger-soft);
  color: var(--qq-danger);
  font-size: var(--qq-text-xs);
}

.server-live-tools {
  margin-bottom: var(--qq-gap-md);
  padding: 8px 10px;
  border: 1px solid var(--qq-border-soft);
  border-radius: var(--qq-radius-md);
  background: var(--qq-surface-elevated);
}

.server-live-tools summary {
  cursor: pointer;
  font-size: var(--qq-text-xs);
  color: var(--qq-text-muted);
  font-weight: 500;
}

.server-live-tools__list {
  margin-top: 8px;
  padding-left: 10px;
  border-left: 2px solid var(--qq-border);
  display: grid;
  gap: 6px;
  max-height: 220px;
  overflow-y: auto;
}

.server-live-tool {
  display: grid;
  gap: 2px;
}

.server-live-tool__name {
  font-size: var(--qq-text-xs);
  font-weight: 600;
  color: var(--qq-text);
}

.server-live-tool__desc {
  font-size: 11px;
  color: var(--qq-text-muted);
}

.server-remove {
  margin-left: auto;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 26px;
  height: 26px;
  border: 0;
  border-radius: var(--qq-radius-sm);
  background: transparent;
  color: var(--qq-text-muted);
  cursor: pointer;
}

.server-remove:hover {
  background: var(--qq-danger-soft);
  color: var(--qq-danger);
}

.server-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--qq-gap-md);
}

.server-grid__wide {
  grid-column: 1 / -1;
}

.sub-label {
  margin: 0 0 6px;
  color: var(--qq-text);
  font-size: var(--qq-text-sm);
  font-weight: 500;
  display: flex;
  align-items: center;
  gap: 4px;
}

.mcp-panel__add {
  display: grid;
  gap: var(--qq-gap-md);
  justify-items: start;
}

@media (max-width: 760px) {
  .server-grid { grid-template-columns: 1fr; }
}
</style>
