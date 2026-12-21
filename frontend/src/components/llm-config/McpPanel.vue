<template>
  <div class="mcp-panel">
    <UiCard padding="md" class="mcp-panel__summary">
      <div class="mcp-panel__top">
        <div class="mcp-panel__top-main">
          <div class="mcp-panel__global-toggle">
            <UiToggle
              :model-value="mcpEnabled"
              aria-label="启用 MCP 工具服务"
              @update:model-value="setMcpEnabled($event)"
            />
            <span class="mcp-panel__global-title">启用 MCP 工具服务</span>
            <UiInfoTip text="MCP 服务为机器人提供外部工具。修改后保存草稿并应用到 Bot 触发重连。" />
          </div>
          <p v-if="liveSurface" class="mcp-panel__note">
            最近主面 · 修订 {{ liveSurface.revision }} · {{ liveSurface.chat_type === 'private' ? '私聊' : '群聊' }}
            · {{ liveSurface.provider }}/{{ liveSurface.model }} · 准入 {{ liveSurface.admitted_count }} 个工具
            · 约 {{ liveSurface.estimated_schema_tokens }} schema token
          </p>
          <p v-if="liveSurface?.skipped_groups.length" class="mcp-panel__note mcp-panel__note--warn">
            预算跳过：{{ liveSurface.skipped_groups.join('、') }}
          </p>
        </div>
        <div class="mcp-panel__top-actions">
          <span v-if="liveSummary" class="mcp-live-summary">{{ liveSummary }}</span>
          <UiButton size="sm" variant="ghost" icon="RefreshCw" :loading="loadingLive" @click="loadLiveStatus(true)">刷新连接状态</UiButton>
        </div>
      </div>
      <p v-if="liveError" class="mcp-live-error">{{ liveError }}</p>
    </UiCard>

    <div class="mcp-split">
      <nav class="mcp-split__list" aria-label="MCP 服务列表">
        <div class="mcp-split__list-head">
          <span>MCP 服务 ({{ servers.length }})</span>
          <UiButton size="sm" icon="Plus" @click="add">添加服务</UiButton>
        </div>

        <UiEmpty
          v-if="!servers.length"
          icon="Network"
          title="暂无 MCP 服务"
          description="添加后机器人即可调用外部工具"
        />
        <template v-else>
          <input
            v-if="servers.length > 4"
            v-model="searchQuery"
            class="mcp-split__search"
            type="search"
            placeholder="筛选服务 ID / 地址…"
            autocomplete="off"
          />

          <div class="mcp-split__mobile-picker">
            <select
              :value="selected"
              aria-label="选择 MCP 服务"
              @change="selected = Number(($event.target as HTMLSelectElement).value)"
            >
              <option v-for="(server, index) in servers" :key="serverKeys[index] ?? index" :value="index">
                {{ server.id || '未命名服务' }}（{{ server.transport || 'stdio' }}{{ server.enabled === false ? ' · 已停用' : '' }}）
              </option>
            </select>
          </div>

          <div class="mcp-split__list-scroll">
            <button
              v-for="item in filteredServerItems"
              :key="serverKeys[item.index] ?? item.index"
              type="button"
              class="mcp-item qq-selectable"
              :class="{ active: item.index === selected }"
              @click="selected = item.index"
            >
              <span class="mcp-item__head">
                <span
                  v-if="liveFor(item.server)"
                  class="live-dot"
                  :class="dotClass(liveFor(item.server)!)"
                  :title="statusText(liveFor(item.server)!)"
                />
                <span v-else class="live-dot live-dot--unk" title="尚未应用或无运行态" />
                <span class="mcp-item__id mono">{{ item.server.id || '未命名服务' }}</span>
                <UiTag size="sm" variant="info">{{ item.server.transport || 'stdio' }}</UiTag>
                <UiTag v-if="item.server.enabled === false" size="sm">已停用</UiTag>
              </span>
              <span class="mcp-item__meta">
                <template v-if="liveFor(item.server)">
                  <span>{{ statusText(liveFor(item.server)!) }}</span>
                  <span>{{ liveFor(item.server)!.registered_count ?? liveFor(item.server)!.tool_count }} 工具</span>
                </template>
                <span v-else>草稿未应用</span>
                <span v-if="packsForServer(item.server).length" class="mcp-item__pack">
                  包: {{ packsForServer(item.server).join('、') }}
                </span>
              </span>
            </button>
            <p v-if="!filteredServerItems.length" class="mcp-split__empty-filter">无匹配的 MCP 服务</p>
          </div>
        </template>
      </nav>

      <div v-if="current" :key="serverKeys[selected] ?? selected" class="mcp-split__detail">
        <div class="mcp-overview-bar">
          <div class="mcp-overview-bar__info">
            <strong class="mcp-overview-bar__title mono">{{ current.id || '新建 MCP 服务（未命名）' }}</strong>
            <UiTag size="sm" variant="info">{{ current.transport || 'stdio' }}</UiTag>
            <template v-if="currentLive">
              <span class="live-status">
                <span class="live-dot" :class="dotClass(currentLive)" />
                <span class="live-status__text">{{ statusText(currentLive) }}</span>
              </span>
              <UiTag v-if="currentLive.era_tag" size="sm" variant="info">{{ currentLive.era_tag }}</UiTag>
              <span v-if="currentLive.negotiated_protocol_version" class="live-meta mono">v{{ currentLive.negotiated_protocol_version }}</span>
              <span class="live-meta">
                发现 {{ currentLive.discovered_count ?? currentLive.tool_count }}
                · 注册 {{ currentLive.registered_count ?? currentLive.tool_count }}
                <template v-if="currentLive.main_admitted_count != null">
                  · 主面 {{ currentLive.main_admitted_count }}
                </template>
              </span>
            </template>
          </div>
          <div class="mcp-overview-bar__actions">
            <UiButton
              v-if="currentServerId && currentPacks.length"
              size="sm"
              variant="ghost"
              icon="Boxes"
              @click="emit('open-pack', currentPacks[0]!)"
            >查看能力包 ({{ currentPacks[0] }})</UiButton>
            <UiButton
              v-else-if="currentServerId"
              size="sm"
              variant="ghost"
              icon="ListPlus"
              title="基于该 MCP 服务快速创建只读能力包"
              @click="createPackForCurrent"
            >新建能力包</UiButton>
            <label class="toggle-inline">
              <span class="toggle-inline__label">{{ current.enabled !== false ? '已启用' : '已停用' }}</span>
              <UiToggle
                size="sm"
                :model-value="current.enabled !== false"
                aria-label="启用该 MCP 服务"
                @update:model-value="patch(selected, { enabled: $event })"
              />
            </label>
            <button type="button" class="server-remove" title="删除该服务" @click="remove(selected)">
              <UiIcon name="Trash2" :size="14" />
            </button>
          </div>
        </div>

        <UiCard padding="lg" :accent="current.enabled === false ? undefined : 'cyan'">
          <header class="card-head">
            <h3>连接与鉴权</h3>
          </header>

          <div class="server-grid">
            <div class="id-field">
              <label class="sub-label" for="mcp-server-id-input">服务 ID</label>
              <input
                id="mcp-server-id-input"
                ref="idInputEl"
                class="server-id-input mono"
                :value="String(current.id ?? '')"
                placeholder="例如 endfield"
                autocomplete="off"
                spellcheck="false"
                @input="patch(selected, { id: ($event.target as HTMLInputElement).value })"
              />
            </div>
            <SettingField
              label="传输方式"
              :model-value="String(current.transport ?? 'stdio')"
              :options="transportOptions"
              @update:model-value="onTransportChange(selected, String($event))"
            />
            <SettingField
              label="超时"
              unit="秒"
              :meta="{ type: 'number', minimum: 0.01 }"
              :model-value="numberOr(current.timeout_seconds, 30)"
              @update:model-value="patch(selected, { timeout_seconds: $event })"
            />
            <SettingField
              label="工具名前缀"
              :model-value="String(current.tool_prefix ?? '')"
              hint="给该服务的工具名加前缀，避免撞名（已有相同前缀会自动去重）。留空按服务 ID 生成。"
              @update:model-value="patch(selected, { tool_prefix: $event === '' ? null : $event })"
            />

            <template v-if="transportOf(current) === 'stdio'">
              <SettingField
                class="server-grid__wide"
                label="启动命令"
                :model-value="String(current.command ?? '')"
                placeholder="npx 或 /path/to/server"
                @update:model-value="patch(selected, { command: String($event) })"
              />
              <div class="server-grid__wide">
                <p class="sub-label">命令参数</p>
                <StringListEditor :model-value="stringList(current.args)" @update:model-value="patch(selected, { args: $event })" />
              </div>
              <SettingField
                label="工作目录"
                :model-value="String(current.cwd ?? '')"
                hint="留空使用 Bot 进程目录。"
                @update:model-value="patch(selected, { cwd: $event === '' ? null : $event })"
              />
              <div class="server-grid__wide">
                <p class="sub-label">环境变量 <UiInfoTip text="密钥值必须写成 ${变量名} 引用，不能直接填写。" /></p>
                <KeyValueEditor
                  :model-value="objectValue(current.env)"
                  value-placeholder="值（密钥用 ${变量名} 引用）"
                  @update:model-value="patch(selected, { env: $event })"
                />
              </div>
            </template>

            <template v-else-if="transportOf(current) === 'docker'">
              <SettingField
                class="server-grid__wide"
                label="镜像"
                :model-value="String(current.image ?? '')"
                placeholder="org/mcp-server:latest"
                @update:model-value="patch(selected, { image: String($event) })"
              />
              <SettingField
                label="Docker 命令"
                :model-value="String(current.docker_command ?? 'docker')"
                @update:model-value="patch(selected, { docker_command: String($event) })"
              />
              <SettingField
                label="拉取策略"
                :model-value="String(current.pull_policy ?? 'missing')"
                :options="pullPolicyOptions"
                @update:model-value="patch(selected, { pull_policy: String($event) })"
              />
              <div class="server-grid__wide">
                <p class="sub-label">Docker 参数</p>
                <StringListEditor :model-value="stringList(current.docker_args)" @update:model-value="patch(selected, { docker_args: $event })" />
              </div>
              <div class="server-grid__wide">
                <p class="sub-label">容器启动参数</p>
                <StringListEditor :model-value="stringList(current.args)" @update:model-value="patch(selected, { args: $event })" />
              </div>
              <div class="server-grid__wide">
                <p class="sub-label">挂载</p>
                <StringListEditor :model-value="stringList(current.mounts)" placeholder="宿主路径:容器路径" @update:model-value="patch(selected, { mounts: $event })" />
              </div>
              <SettingField
                label="网络"
                :model-value="String(current.network ?? '')"
                @update:model-value="patch(selected, { network: $event === '' ? null : $event })"
              />
              <SettingField
                label="容器工作目录"
                :model-value="String(current.container_workdir ?? '')"
                @update:model-value="patch(selected, { container_workdir: $event === '' ? null : $event })"
              />
              <div class="server-grid__wide">
                <p class="sub-label">环境变量 <UiInfoTip text="密钥值必须写成 ${变量名} 引用，不能直接填写。" /></p>
                <KeyValueEditor
                  :model-value="objectValue(current.env)"
                  value-placeholder="值（密钥用 ${变量名} 引用）"
                  @update:model-value="patch(selected, { env: $event })"
                />
              </div>
            </template>

            <template v-else>
              <SettingField
                class="server-grid__wide"
                label="服务地址"
                :model-value="String(current.url ?? '')"
                :placeholder="MCP_SERVER_URL_PLACEHOLDER"
                @update:model-value="patch(selected, { url: String($event) })"
              />
              <div class="server-grid__wide">
                <div class="sub-label-row">
                  <p class="sub-label">请求头 <UiInfoTip text="密钥值必须写成 ${变量名} 引用，不能直接填写。" /></p>
                  <UiButton
                    v-if="!hasAuthHeader(current)"
                    size="sm"
                    variant="ghost"
                    icon="Lock"
                    @click="insertBearerHeader(selected)"
                  >插入 Bearer 鉴权头</UiButton>
                </div>
                <KeyValueEditor
                  :model-value="objectValue(current.headers)"
                  value-placeholder="值（密钥用 ${变量名} 引用）"
                  @update:model-value="patch(selected, { headers: $event })"
                />
              </div>
            </template>

            <template v-if="String(current.transport ?? '') === 'http'">
              <SettingField
                label="协议协商"
                :model-value="String(current.negotiation ?? 'legacy')"
                :options="negotiationOptions"
                hint="自动/现代模式要求填写支持的协议版本。"
                @update:model-value="patch(selected, { negotiation: String($event) })"
              />
              <SettingField
                label="协议版本"
                :model-value="String(current.protocol_version ?? '2025-03-26')"
                @update:model-value="patch(selected, { protocol_version: String($event) })"
              />
              <div v-if="current.negotiation === 'auto' || current.negotiation === 'modern'" class="server-grid__wide">
                <p class="sub-label">支持的协议版本</p>
                <StringListEditor
                  :model-value="stringList(current.supported_protocol_versions)"
                  placeholder="2026-07-28"
                  :split-commas="true"
                  @update:model-value="patch(selected, { supported_protocol_versions: $event })"
                />
              </div>
            </template>
          </div>
        </UiCard>

        <UiCard padding="lg">
          <header class="card-head">
            <h3>工具清单与过滤</h3>
            <span v-if="currentLive?.tools?.length" class="live-meta">
              当前已注册 {{ currentLive.tools.length }} 个工具
            </span>
          </header>

          <div v-if="currentLive?.error" class="server-live-error">
            <UiIcon name="AlertTriangle" :size="14" />
            <span>{{ currentLive.error }}</span>
          </div>
          <p v-if="currentLive?.unmatched_exclude_tools?.length" class="mcp-panel__note mcp-panel__note--warn">
            未命中的排除项：{{ currentLive.unmatched_exclude_tools.join('、') }}
          </p>
          <p v-if="currentLive?.bindings_pending" class="mcp-panel__note">正在等待重新列举工具。</p>

          <details v-if="currentLive?.tools?.length" class="server-live-tools">
            <summary>查看已注册工具（{{ currentLive.tools.length }}）</summary>
            <div class="server-live-tools__list">
              <div v-for="tool in currentLive.tools" :key="tool.alias || tool.name" class="server-live-tool">
                <span class="server-live-tool__name mono">
                  {{ tool.alias || tool.name }}
                  <span v-if="tool.alias && tool.alias !== tool.name" class="live-meta">（{{ tool.name }}）</span>
                </span>
                <span class="server-live-tool__desc">{{ tool.description }}</span>
              </div>
            </div>
          </details>
          <p v-else-if="!currentLive?.error" class="mcp-panel__note">
            尚未读取到该服务的已注册工具；新增或修改后点击「保存草稿 → 应用到 Bot」即可拉取。
          </p>

          <details
            class="filter-details"
            :open="filterDetailsOpen"
            @toggle="filterDetailsOpen = ($event.target as HTMLDetailsElement).open"
          >
            <summary class="filter-details__summary">
              <span>工具白名单与排除规则</span>
              <span class="live-meta">{{ filterSummary(current) }}</span>
            </summary>
            <div class="filter-details__body">
              <div class="server-grid__wide">
                <div class="sub-label-row">
                  <p class="sub-label">只装载这些工具（include_tools）<UiInfoTip text="留空不限制，将装载服务端公开的全部工具。锁定白名单可防止上游新增工具自动暴露到主面。" /></p>
                  <UiButton
                    v-if="currentLive?.tools?.length"
                    size="sm"
                    variant="ghost"
                    icon="ListChecks"
                    @click="fillIncludeFromLive(selected)"
                  >填入当前已发现的 {{ currentLive.tools.length }} 个工具</UiButton>
                </div>
                <StringListEditor
                  :model-value="stringList(current.include_tools)"
                  :split-commas="true"
                  @update:model-value="patch(selected, { include_tools: $event })"
                />
              </div>
              <div class="server-grid__wide">
                <p class="sub-label">排除这些工具（exclude_tools）</p>
                <StringListEditor
                  :model-value="stringList(current.exclude_tools)"
                  :split-commas="true"
                  @update:model-value="patch(selected, { exclude_tools: $event })"
                />
              </div>
            </div>
          </details>
        </UiCard>
      </div>

      <div v-else class="mcp-split__placeholder">
        <UiEmpty icon="Network" title="请选择或添加 MCP 服务" description="从左侧列表选择已有服务，或点击「添加服务」接入新端点" />
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onMounted, ref, watch } from 'vue'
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
import { fetchMcpDashboard, type McpDashboardResponse, type McpServer } from '../../api/mcpDashboard'
import { injectLlmConfigStore } from '../../composables/useLlmConfigStore'
import { toast } from '../../toast'
import {
  MCP_NEGOTIATION_OPTIONS,
  MCP_PULL_POLICY_OPTIONS,
  MCP_TRANSPORT_OPTIONS,
  fieldTemplate,
  isObject,
  type JsonObject,
  type JsonValue,
} from '../../lib/llmConfig'

const emit = defineEmits<{
  'create-pack': [payload: { serverId: string; toolNames: string[] }]
  'open-pack': [packId: string]
}>()

const store = injectLlmConfigStore()

const liveServers = ref<McpServer[]>([])
const liveSurface = ref<McpDashboardResponse['surface']>(null)
const loadingLive = ref(false)
const liveError = ref('')
const selected = ref(0)
const searchQuery = ref('')
const idInputEl = ref<HTMLInputElement | null>(null)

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
  const id = String(server.id ?? '').trim()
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

const mcpSection = computed<JsonObject>(() => {
  const settings = store.document.value?.settings
  return isObject(settings) && isObject(settings.mcp) ? settings.mcp : {}
})

const mcpEnabled = computed(() => mcpSection.value.enabled === true)
function setMcpEnabled(enabled: boolean) {
  store.updateSettingsSection('mcp', { ...mcpSection.value, enabled })
}

const servers = computed<JsonObject[]>(() => {
  const list = mcpSection.value.servers
  return Array.isArray(list) ? list.filter(isObject) : []
})

const packs = computed<JsonObject[]>(() => {
  const settings = store.document.value?.settings
  const cp = isObject(settings) && isObject(settings.capability_packs) ? settings.capability_packs : {}
  return Array.isArray(cp.packs) ? cp.packs.filter(isObject) : []
})

function packsForServer(server: JsonObject): string[] {
  const id = String(server.id ?? '').trim()
  if (!id) return []
  return packs.value
    .filter(pack => String(pack.mcp_server_id ?? '').trim() === id)
    .map(pack => String(pack.id ?? '').trim() || '未命名')
}

const filteredServerItems = computed(() => {
  const q = searchQuery.value.trim().toLowerCase()
  return servers.value
    .map((server, index) => ({ server, index }))
    .filter(({ server }) => {
      if (!q) return true
      return [server.id, server.url, server.transport, server.tool_prefix]
        .some(value => String(value ?? '').toLowerCase().includes(q))
    })
})

const current = computed<JsonObject | null>(() => servers.value[selected.value] ?? null)
const currentServerId = computed(() => String(current.value?.id ?? '').trim())
const currentLive = computed(() => (current.value ? liveFor(current.value) : undefined))
const currentPacks = computed(() => (current.value ? packsForServer(current.value) : []))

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
watch(() => mcpSection.value.servers, () => {
  const list = servers.value
  if (selected.value >= list.length) {
    selected.value = Math.max(0, list.length - 1)
  }
  if (selfMcpCommit) {
    selfMcpCommit = false
    while (serverKeys.value.length < list.length) serverKeys.value.push(nextServerKey++)
    if (serverKeys.value.length > list.length) serverKeys.value.length = list.length
    return
  }
  serverKeys.value = list.map(() => nextServerKey++)
})

const filterDetailsOpen = ref(Boolean(current.value && hasToolFilters(current.value)))
watch(
  () => serverKeys.value[selected.value],
  () => {
    filterDetailsOpen.value = Boolean(current.value && hasToolFilters(current.value))
  },
)
watch(
  () => Boolean(current.value && hasToolFilters(current.value)),
  hasFilters => {
    if (hasFilters) filterDetailsOpen.value = true
  },
)

watch(() => store.status.value?.bot?.loaded_revision, () => { void loadLiveStatus(false) })

function commit(next: JsonObject[]) {
  selfMcpCommit = true
  store.updateSettingsSection('mcp', { ...mcpSection.value, servers: next })
}
function patch(index: number, fields: JsonObject) {
  commit(servers.value.map((server, i) => i === index ? { ...server, ...fields } : server))
}
function onTransportChange(index: number, transport: string) {
  const fields: JsonObject = { transport }
  if (transport !== 'http') fields.negotiation = 'legacy'
  patch(index, fields)
}
function remove(index: number) {
  if (!confirm(`确定删除 MCP 服务「${servers.value[index]?.id || '未命名'}」？`)) return
  serverKeys.value.splice(index, 1)
  commit(servers.value.filter((_, i) => i !== index))
  if (selected.value >= servers.value.length) {
    selected.value = Math.max(0, servers.value.length - 1)
  }
}
function add() {
  const template = structuredClone(fieldTemplate('servers'))
  template.transport = 'http'
  template.negotiation = 'legacy'
  template.protocol_version = '2025-03-26'
  template.timeout_seconds = 30
  serverKeys.value.push(nextServerKey++)
  const next = [...servers.value, template]
  commit(next)
  searchQuery.value = ''
  selected.value = next.length - 1
  void nextTick(() => { idInputEl.value?.focus() })
}

function hasAuthHeader(server: JsonObject): boolean {
  const headers = objectValue(server.headers)
  return Object.keys(headers).some(key => key.toLowerCase() === 'authorization')
}

function insertBearerHeader(index: number) {
  const server = servers.value[index]
  if (!server) return
  const headers = { ...objectValue(server.headers), Authorization: 'Bearer ${MCP_TOKEN}' }
  patch(index, { headers })
}

function hasToolFilters(server: JsonObject): boolean {
  return stringList(server.include_tools).length > 0 || stringList(server.exclude_tools).length > 0
}

function filterSummary(server: JsonObject): string {
  const inc = stringList(server.include_tools).length
  const exc = stringList(server.exclude_tools).length
  if (!inc && !exc) return '当前不限制（装载全部工具）'
  const parts: string[] = []
  if (inc) parts.push(`白名单 ${inc} 项`)
  if (exc) parts.push(`排除 ${exc} 项`)
  return parts.join(' · ')
}

function fillIncludeFromLive(index: number) {
  const server = servers.value[index]
  if (!server) return
  const live = liveFor(server)
  if (!live?.tools?.length) return
  const names = live.tools.map(t => t.tool_name || t.name)
  patch(index, { include_tools: [...new Set(names)] })
}

function createPackForCurrent() {
  if (!currentServerId.value) return
  const toolNames = currentLive.value?.tools?.map(t => t.tool_name || t.name) ?? []
  emit('create-pack', { serverId: currentServerId.value, toolNames })
}

function transportOf(server: JsonObject) { const value = String(server.transport ?? 'stdio'); return value === 'sse' ? 'http' : value }
function stringList(value: JsonValue | undefined): string[] { return Array.isArray(value) ? value.map(String) : [] }
function objectValue(value: JsonValue | undefined): JsonObject { return isObject(value) ? value : EMPTY_OBJ }
function numberOr(value: JsonValue | undefined, fallback: number) { return typeof value === 'number' ? value : fallback }

function selectServerById(id: string) {
  const idx = servers.value.findIndex(server => String(server.id ?? '').trim() === id)
  if (idx >= 0) selected.value = idx
}

defineExpose({ selectServerById, loadLiveStatus })

onMounted(() => { void loadLiveStatus(false) })
</script>

<style scoped>
.mcp-panel {
  display: flex;
  flex-direction: column;
  gap: var(--qq-gap-md);
}

.mcp-panel__top {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--qq-gap-md);
  flex-wrap: wrap;
}

.mcp-panel__top-main {
  flex: 1;
  min-width: 240px;
  display: grid;
  gap: 4px;
}

.mcp-panel__global-toggle {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}

.mcp-panel__global-title {
  font-size: var(--qq-text-sm);
  font-weight: 600;
  color: var(--qq-text);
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
  margin: 4px 0 0;
  color: var(--qq-text-muted);
  font-size: var(--qq-text-xs);
  line-height: 1.5;
}

.mcp-panel__note--warn {
  color: var(--qq-warn);
}

.mcp-split {
  display: grid;
  grid-template-columns: 248px minmax(0, 1fr);
  gap: var(--qq-gap-md);
  align-items: start;
}

.mcp-split__list {
  position: sticky;
  top: var(--qq-gap-lg);
  display: flex;
  flex-direction: column;
  max-height: calc(100vh - var(--qq-gap-lg) * 2);
  background: var(--qq-surface);
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-card);
  padding: 10px;
  gap: 8px;
}

.mcp-split__list-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 2px 4px 6px;
  color: var(--qq-text-muted);
  font-size: var(--qq-text-xs);
  font-weight: 600;
  border-bottom: 1px solid var(--qq-border-soft);
  flex-shrink: 0;
}

.mcp-split__search {
  width: 100%;
  box-sizing: border-box;
  padding: 6px 9px;
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-md);
  background: var(--qq-bg);
  color: var(--qq-text);
  font: inherit;
  font-size: var(--qq-text-xs);
}

.mcp-split__mobile-picker {
  display: none;
}

.mcp-split__mobile-picker select {
  width: 100%;
  padding: 7px 10px;
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-md);
  background: var(--qq-bg);
  color: var(--qq-text);
  font: inherit;
  font-size: var(--qq-text-sm);
}

.mcp-split__list-scroll {
  display: flex;
  flex-direction: column;
  gap: 6px;
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding-right: 2px;
}

.mcp-split__empty-filter {
  margin: 8px 4px;
  font-size: var(--qq-text-xs);
  color: var(--qq-text-muted);
  text-align: center;
}

.mcp-item {
  display: grid;
  gap: 4px;
  width: 100%;
  padding: 9px 11px;
  border: 1px solid var(--qq-border-soft);
  border-radius: var(--qq-radius-md);
  background: var(--qq-surface-elevated);
  cursor: pointer;
  font: inherit;
  text-align: left;
  flex-shrink: 0;
  transition: border-color var(--qq-transition-fast), background var(--qq-transition-fast);
}

.mcp-item:hover {
  border-color: var(--qq-primary-border);
}

.mcp-item.active {
  background: var(--qq-primary-soft);
  border-color: var(--qq-primary-border);
}

.mcp-item__head {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.mcp-item__id {
  font-weight: 600;
  font-size: var(--qq-text-sm);
  color: var(--qq-text);
  overflow-wrap: anywhere;
}

.mcp-item__meta {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
  color: var(--qq-text-muted);
  font-size: var(--qq-text-xs);
}

.mcp-item__pack {
  color: var(--qq-primary-deep, var(--qq-primary));
}

.mcp-split__detail {
  display: flex;
  flex-direction: column;
  gap: var(--qq-gap-md);
  min-width: 0;
}

.mcp-split__placeholder {
  display: grid;
  place-items: center;
  min-height: 280px;
  background: var(--qq-surface);
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-card);
}

.mcp-overview-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--qq-gap-sm);
  padding: 10px 14px;
  background: var(--qq-surface);
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-card);
  flex-wrap: wrap;
}

.mcp-overview-bar__info,
.mcp-overview-bar__actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.mcp-overview-bar__title {
  font-size: var(--qq-text-base);
  color: var(--qq-text);
}

.toggle-inline {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.toggle-inline__label {
  font-size: var(--qq-text-xs);
  color: var(--qq-text-muted);
}

.card-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--qq-gap-sm);
  margin-bottom: var(--qq-gap-md);
}

.card-head h3 {
  margin: 0;
  font-size: var(--qq-text-md);
}

.id-field {
  display: grid;
  gap: 4px;
  align-content: start;
}

.server-id-input {
  width: 100%;
  box-sizing: border-box;
  padding: 7px 10px;
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-md);
  background: var(--qq-bg);
  color: var(--qq-text);
  font: inherit;
  font-size: var(--qq-text-sm);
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
  flex-shrink: 0;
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
  max-height: 260px;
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

.filter-details {
  margin-top: var(--qq-gap-sm);
  padding: 8px 10px;
  border: 1px solid var(--qq-border-soft);
  border-radius: var(--qq-radius-md);
  background: var(--qq-surface-elevated);
}

.filter-details__summary {
  cursor: pointer;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: var(--qq-text-sm);
  font-weight: 500;
  color: var(--qq-text);
}

.filter-details__body {
  margin-top: var(--qq-gap-md);
  display: grid;
  gap: var(--qq-gap-md);
}

.server-remove {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 28px;
  height: 28px;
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

.sub-label-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 6px;
}

.sub-label-row .sub-label {
  margin: 0;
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

@media (max-width: 1200px) {
  .mcp-split {
    grid-template-columns: 1fr;
  }
  .mcp-split__list {
    position: static;
    max-height: none;
  }
  .mcp-split__mobile-picker {
    display: block;
  }
  .mcp-split__list-scroll,
  .mcp-split__search {
    display: none;
  }
}

@media (max-width: 760px) {
  .server-grid {
    grid-template-columns: 1fr;
  }
}
</style>
