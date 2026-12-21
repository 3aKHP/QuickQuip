<template>
  <section class="capability-packs">
    <UiCard padding="md" class="packs-global-card">
      <div class="packs-global-head">
        <div class="packs-global-head__main">
          <div class="packs-global-toggle">
            <UiToggle
              :model-value="packsEnabled"
              aria-label="启用能力包委派"
              @update:model-value="setPacksEnabled($event)"
            />
            <span class="packs-global-title">启用能力包委派</span>
            <UiInfoTip text="开启后，对话模型可通过 use_capability 将多步只读 MCP 查询委派给独立子循环，保持主面工具列表精简稳定。" />
          </div>
          <p class="packs-global-summary">
            已启用 {{ enabledPackCount }}/{{ packs.length }} 个能力包 · 单次超时 {{ section.timeout_seconds ?? 90 }}s
            · 最多 {{ section.max_model_calls ?? 8 }} 轮 / {{ section.max_tool_calls ?? 20 }} 次工具调用
          </p>
        </div>
        <div class="packs-global-head__actions">
          <UiButton size="sm" variant="ghost" icon="RefreshCw" :loading="loading" @click="refresh">刷新 MCP 工具</UiButton>
        </div>
      </div>

      <details class="packs-global-details">
        <summary>全局预算与默认子模型路由（{{ globalBudgetFields.length }} 项）</summary>
        <div class="packs-global-details__body">
          <SettingsForm section="capability_packs" :fields="globalBudgetFields" />
        </div>
      </details>
    </UiCard>

    <div class="packs-split">
      <nav class="packs-split__list" aria-label="能力包列表">
        <div class="packs-split__list-head">
          <span>能力包 ({{ packs.length }})</span>
          <UiButton size="sm" icon="Plus" @click="add">新增能力包</UiButton>
        </div>

        <UiEmpty
          v-if="!packs.length"
          icon="Boxes"
          title="暂无能力包"
          description="新增能力包并将只读 MCP 工具折叠进独立子循环"
        />
        <template v-else>
          <input
            v-if="packs.length > 4"
            v-model="packSearch"
            class="packs-split__search"
            type="search"
            placeholder="筛选能力包 ID / 服务…"
            autocomplete="off"
          />

          <div class="packs-split__mobile-picker">
            <select
              :value="selected"
              aria-label="选择能力包"
              @change="selected = Number(($event.target as HTMLSelectElement).value)"
            >
              <option v-for="(pack, index) in packs" :key="packKeys[index] ?? index" :value="index">
                {{ pack.id || '新能力包' }}（{{ pack.mcp_server_id || '未绑定' }} · {{ strings(pack.allowed_tools).length }} 工具{{ pack.enabled === false ? ' · 已停用' : '' }}）
              </option>
            </select>
          </div>

          <div class="packs-split__list-scroll">
            <button
              v-for="item in filteredPackItems"
              :key="packKeys[item.index] ?? item.index"
              type="button"
              class="pack-item qq-selectable"
              :class="{ active: item.index === selected }"
              @click="selected = item.index"
            >
              <span class="pack-item__head">
                <span class="pack-item__id mono">{{ item.pack.id || '新能力包' }}</span>
                <UiTag v-if="item.pack.enabled === false" size="sm">已停用</UiTag>
                <UiTag v-else-if="item.pack.hide_from_main === false" size="sm" variant="info">主面直挂</UiTag>
              </span>
              <span class="pack-item__meta">
                <span>MCP: {{ item.pack.mcp_server_id || '未绑定' }}</span>
                <span>{{ strings(item.pack.allowed_tools).length }} 工具</span>
                <span v-if="strings(item.pack.skills).length">{{ strings(item.pack.skills).length }} Skill</span>
              </span>
            </button>
            <p v-if="!filteredPackItems.length" class="packs-split__empty-filter">无匹配的能力包</p>
          </div>
        </template>
      </nav>

      <div v-if="current" :key="packKeys[selected] ?? selected" class="packs-split__detail">
        <div class="pack-overview-bar">
          <div class="pack-overview-bar__info">
            <strong class="pack-overview-bar__title mono">{{ current.id || '新建能力包（未命名）' }}</strong>
            <UiTag v-if="current.mcp_server_id" size="sm" variant="info">MCP: {{ current.mcp_server_id }}</UiTag>
            <span v-if="currentLiveServer" class="live-meta">
              {{ currentLiveServer.connected ? `已连接 · ${currentLiveServer.tools.length} 工具` : '当前未连接' }}
            </span>
          </div>
          <div class="pack-overview-bar__actions">
            <label class="toggle-inline">
              <span class="toggle-inline__label">{{ current.enabled !== false ? '已启用' : '已停用' }}</span>
              <UiToggle
                size="sm"
                :model-value="current.enabled !== false"
                aria-label="启用委派"
                @update:model-value="patch(selected, { enabled: $event })"
              />
            </label>
            <UiButton size="sm" variant="ghost" icon="Trash2" @click="remove(selected)">删除能力包</UiButton>
          </div>
        </div>

        <UiCard padding="lg">
          <header class="card-head">
            <h3>基本信息与绑定</h3>
          </header>
          <div class="pack-grid">
            <div class="id-field">
              <label class="pack-label" for="pack-id-input">能力包 ID</label>
              <input
                id="pack-id-input"
                ref="idInputEl"
                class="pack-input mono"
                :value="String(current.id ?? '')"
                placeholder="例如 endfield"
                autocomplete="off"
                spellcheck="false"
                @input="patch(selected, { id: ($event.target as HTMLInputElement).value })"
              />
            </div>

            <div class="id-field">
              <div class="pack-label-row">
                <label class="pack-label" for="pack-server-select">MCP 服务 ID</label>
                <button
                  v-if="configuredServers.length"
                  type="button"
                  class="link-btn"
                  @click="manualServerMode = !manualServerMode"
                >{{ manualServerMode ? '改用下拉选择' : '手工输入' }}</button>
              </div>
              <select
                v-if="configuredServers.length && !manualServerMode"
                id="pack-server-select"
                class="pack-select mono"
                :value="String(current.mcp_server_id ?? '')"
                @change="patch(selected, { mcp_server_id: ($event.target as HTMLSelectElement).value })"
              >
                <option value="">请选择已配置的 MCP 服务…</option>
                <option v-for="opt in serverSelectOptions" :key="opt.value" :value="opt.value">
                  {{ opt.label }}
                </option>
              </select>
              <input
                v-else
                id="pack-server-select"
                class="pack-input mono"
                :value="String(current.mcp_server_id ?? '')"
                placeholder="输入 MCP 服务 ID"
                autocomplete="off"
                spellcheck="false"
                @input="patch(selected, { mcp_server_id: ($event.target as HTMLInputElement).value })"
              />
            </div>

            <SettingField
              label="在主面隐藏包内工具"
              hint="开启后包内工具仅通过 use_capability 委派调用，不占用主对话工具预算。"
              :meta="{ type: 'boolean' }"
              :model-value="current.hide_from_main !== false"
              @update:model-value="patch(selected, { hide_from_main: $event })"
            />
            <SettingField
              label="包内工具数上限"
              :meta="{ type: 'integer', minimum: 1, maximum: 64 }"
              :model-value="current.max_tools ?? 32"
              @update:model-value="patch(selected, { max_tools: $event })"
            />
            <SettingField
              class="pack-wide"
              label="能力描述"
              hint="展示在主对话 <capability_catalog> 中，决定主模型何时选择委派此能力包。"
              multiline
              :model-value="String(current.description ?? '')"
              @update:model-value="patch(selected, { description: $event })"
            />
          </div>
        </UiCard>

        <UiCard padding="lg">
          <div class="card-head">
            <h3>
              审核通过的只读工具
              <span class="head-count">（已选 {{ strings(current.allowed_tools).length }} / 上限 {{ current.max_tools ?? 32 }}）</span>
            </h3>
            <UiButton size="sm" variant="ghost" icon="RefreshCw" :loading="loading" @click="refresh">刷新已注册工具</UiButton>
          </div>

          <p v-if="liveError" class="pack-status-note" role="status">暂时无法读取 MCP 运行态，可在下方手工编辑白名单。</p>
          <p v-else-if="!currentTools.length" class="pack-status-note">
            {{ current.mcp_server_id ? '该服务当前无已注册工具（可能尚未应用或离线），可在下方手工编辑或批量粘贴名单。' : '请先在上方绑定 MCP 服务 ID。' }}
          </p>

          <template v-if="currentTools.length">
            <div class="tool-picker-bar">
              <input
                v-model="toolSearch"
                class="tool-picker-bar__search"
                type="search"
                aria-label="筛选已注册工具"
                placeholder="筛选工具名或描述…"
                autocomplete="off"
              />
              <label v-if="filteredCurrentTools.length" class="tool-picker-bar__all">
                <input
                  type="checkbox"
                  :checked="filteredCurrentTools.every(tool => selectedTool(current!, tool))"
                  @change="choose(selected, current!, filteredCurrentTools, ($event.target as HTMLInputElement).checked)"
                />
                全选筛选结果 ({{ filteredCurrentTools.length }})
              </label>
              <UiButton
                v-if="strings(current.allowed_tools).length"
                size="sm"
                variant="ghost"
                @click="patch(selected, { allowed_tools: [] })"
              >清空已选</UiButton>
            </div>

            <div class="pack-tools">
              <label v-for="tool in filteredCurrentTools" :key="tool.alias || tool.name" class="pack-tool">
                <input
                  type="checkbox"
                  :checked="selectedTool(current, tool)"
                  @change="choose(selected, current, [tool], ($event.target as HTMLInputElement).checked)"
                />
                <span class="pack-tool__text">
                  <strong class="mono">{{ tool.name }}</strong>
                  <span class="pack-tool__desc">{{ tool.description }}</span>
                </span>
              </label>
              <p v-if="!filteredCurrentTools.length" class="packs-split__empty-filter">无匹配的工具</p>
            </div>

            <details class="manual-tools-details">
              <summary>手工编辑原始名单（{{ strings(current.allowed_tools).length }} 项 · 离线兜底 / 批量粘贴）</summary>
              <div class="manual-tools-details__body">
                <StringListEditor
                  :model-value="strings(current.allowed_tools)"
                  :split-commas="true"
                  @update:model-value="patch(selected, { allowed_tools: $event })"
                />
              </div>
            </details>
          </template>
          <StringListEditor
            v-else
            :model-value="strings(current.allowed_tools)"
            :split-commas="true"
            @update:model-value="patch(selected, { allowed_tools: $event })"
          />
        </UiCard>

        <UiCard padding="lg">
          <header class="card-head">
            <h3>子模型指导与下沉 Skill</h3>
            <span class="live-meta">说明 {{ String(current.instructions ?? '').length }} / 4000 字</span>
          </header>
          <div class="pack-grid">
            <SettingField
              class="pack-wide"
              label="子模型说明（instructions）"
              hint="直接注入能力包子循环的系统提示，可填写工具选择优先级、分页策略与回答纪律。"
              multiline
              :model-value="String(current.instructions ?? '')"
              @update:model-value="patch(selected, { instructions: $event })"
            />
            <div class="pack-wide">
              <p class="pack-label">下沉 Skill 名称</p>
              <div v-if="installedSkills.length" class="skill-chips">
                <button
                  v-for="skill in installedSkills"
                  :key="skill.name"
                  type="button"
                  class="skill-chip"
                  :class="{ active: strings(current.skills).includes(skill.name) }"
                  :title="skill.description || skill.name"
                  @click="toggleSkill(selected, skill.name)"
                >
                  <UiIcon :name="strings(current.skills).includes(skill.name) ? 'Check' : 'Plus'" :size="12" />
                  <span class="mono">{{ skill.name }}</span>
                </button>
              </div>
              <StringListEditor
                :model-value="strings(current.skills)"
                :split-commas="true"
                @update:model-value="patch(selected, { skills: $event })"
              />
            </div>
          </div>
        </UiCard>
      </div>

      <div v-else class="packs-split__placeholder">
        <UiEmpty icon="Boxes" title="请选择或新增能力包" description="从左侧列表选择已有能力包，或点击「新增能力包」创建" />
      </div>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import { fetchMcpDashboard, type McpServer, type McpTool } from '../../api/mcpDashboard'
import { listSkills, type SkillSummary } from '../../api/skills'
import { injectLlmConfigStore } from '../../composables/useLlmConfigStore'
import { isObject, type JsonObject, type JsonValue } from '../../lib/llmConfig'
import UiButton from '../ui/UiButton.vue'
import UiCard from '../ui/UiCard.vue'
import UiEmpty from '../ui/UiEmpty.vue'
import UiIcon from '../ui/UiIcon.vue'
import UiInfoTip from '../ui/UiInfoTip.vue'
import UiTag from '../ui/UiTag.vue'
import UiToggle from '../ui/UiToggle.vue'
import SettingField from './SettingField.vue'
import SettingsForm from './SettingsForm.vue'
import StringListEditor from './StringListEditor.vue'

const store = injectLlmConfigStore()

const section = computed<JsonObject>(() => {
  const settings = store.document.value?.settings
  return isObject(settings) && isObject(settings.capability_packs) ? settings.capability_packs : {}
})
const packsEnabled = computed(() => section.value.enabled === true)
function setPacksEnabled(enabled: boolean) {
  store.updateSettingsSection('capability_packs', { ...section.value, enabled })
}

const packs = computed(() => Array.isArray(section.value.packs) ? section.value.packs.filter(isObject) : [])
const enabledPackCount = computed(() => packs.value.filter(pack => pack.enabled !== false).length)
const globalBudgetFields = computed(() =>
  Object.keys(store.metadata.value.settings?.capability_packs ?? {})
    .filter(field => field !== 'packs' && field !== 'enabled'),
)

const configuredServers = computed<JsonObject[]>(() => {
  const settings = store.document.value?.settings
  const mcp = isObject(settings) && isObject(settings.mcp) ? settings.mcp : {}
  return Array.isArray(mcp.servers) ? mcp.servers.filter(isObject) : []
})

const liveServers = ref<McpServer[]>([])
const installedSkills = ref<SkillSummary[]>([])
const selected = ref(0)
const packSearch = ref('')
const toolSearch = ref('')
const manualServerMode = ref(false)
const loading = ref(false)
const liveError = ref(false)
const idInputEl = ref<HTMLInputElement | null>(null)

let nextPackKey = 1
const packKeys = ref<number[]>(packs.value.map(() => nextPackKey++))
let selfPackCommit = false
watch(() => section.value.packs, () => {
  const list = packs.value
  if (selected.value >= list.length) {
    selected.value = Math.max(0, list.length - 1)
  }
  if (selfPackCommit) {
    selfPackCommit = false
    while (packKeys.value.length < list.length) packKeys.value.push(nextPackKey++)
    if (packKeys.value.length > list.length) packKeys.value.length = list.length
    return
  }
  packKeys.value = list.map(() => nextPackKey++)
})

watch(selected, () => {
  toolSearch.value = ''
  manualServerMode.value = false
})

async function refresh() {
  if (loading.value) return
  loading.value = true
  try {
    liveServers.value = (await fetchMcpDashboard()).servers || []
    liveError.value = false
  } catch {
    liveError.value = true
  } finally {
    loading.value = false
  }
}

async function loadSkills() {
  try {
    const res = await listSkills()
    installedSkills.value = (res.skills || []).filter(skill => skill.ok)
  } catch {
    installedSkills.value = []
  }
}

onMounted(() => {
  void refresh()
  void loadSkills()
})
watch(() => store.status.value?.bot?.loaded_revision, () => { void refresh() })

const filteredPackItems = computed(() => {
  const q = packSearch.value.trim().toLowerCase()
  return packs.value
    .map((pack, index) => ({ pack, index }))
    .filter(({ pack }) => {
      if (!q) return true
      return [pack.id, pack.mcp_server_id, pack.description]
        .some(value => String(value ?? '').toLowerCase().includes(q))
    })
})

const current = computed<JsonObject | null>(() => packs.value[selected.value] ?? null)

const currentLiveServer = computed(() => {
  const serverId = String(current.value?.mcp_server_id ?? '').trim()
  if (!serverId) return undefined
  return liveServers.value.find(server => server.id === serverId)
})

const serverSelectOptions = computed(() => {
  const seen = new Set<string>()
  const options: { value: string; label: string }[] = []
  for (const srv of configuredServers.value) {
    const id = String(srv.id ?? '').trim()
    if (!id || seen.has(id)) continue
    seen.add(id)
    const live = liveServers.value.find(item => item.id === id)
    const suffix = srv.enabled === false
      ? '（已停用）'
      : live?.connected
        ? `（已连接 · ${live.tools.length} 工具）`
        : live
          ? '（未连接）'
          : ''
    options.push({ value: id, label: `${id}${suffix}` })
  }
  const bound = String(current.value?.mcp_server_id ?? '').trim()
  if (bound && !seen.has(bound)) {
    options.unshift({ value: bound, label: `${bound}（不在当前 MCP 列表中）` })
  }
  return options
})

const currentTools = computed<McpTool[]>(() => {
  const live = currentLiveServer.value
  return live?.connected ? live.tools : []
})

const filteredCurrentTools = computed<McpTool[]>(() => {
  const q = toolSearch.value.trim().toLowerCase()
  if (!q) return currentTools.value
  return currentTools.value.filter(tool =>
    [tool.name, tool.alias, tool.description].some(value => value?.toLowerCase().includes(q)),
  )
})

function commit(next: JsonObject[]) {
  selfPackCommit = true
  store.updateSettingsSection('capability_packs', { ...section.value, packs: next })
}

function patch(index: number, fields: JsonObject) {
  commit(packs.value.map((pack, position) => position === index ? { ...pack, ...fields } : pack))
}

function add() {
  packKeys.value.push(nextPackKey++)
  const next = [...packs.value, {
    id: '', description: '', mcp_server_id: '', enabled: true, hide_from_main: true,
    max_tools: 32, instructions: '', skills: [], allowed_tools: [],
  }]
  commit(next)
  packSearch.value = ''
  selected.value = next.length - 1
  void nextTick(() => { idInputEl.value?.focus() })
}

function remove(index: number) {
  const target = packs.value[index]
  if (!confirm(`确定删除能力包「${target?.id || '新能力包'}」？`)) return
  packKeys.value.splice(index, 1)
  commit(packs.value.filter((_, position) => position !== index))
  if (selected.value >= packs.value.length) {
    selected.value = Math.max(0, packs.value.length - 1)
  }
}

function strings(value: JsonValue | undefined): string[] {
  return Array.isArray(value) ? value.filter((entry): entry is string => typeof entry === 'string') : []
}

function includesTool(name: string, tool: McpTool) {
  return name === tool.name || name === tool.alias || name === tool.legacy_alias
}

function selectedTool(pack: JsonObject, tool: McpTool) {
  return strings(pack.allowed_tools).some(name => includesTool(name, tool))
}

function choose(index: number, pack: JsonObject, tools: McpTool[], checked: boolean) {
  const currentAllowed = strings(pack.allowed_tools)
  const next = checked
    ? [...currentAllowed, ...tools.filter(tool => !selectedTool(pack, tool)).map(tool => tool.name)]
    : currentAllowed.filter(name => !tools.some(tool => includesTool(name, tool)))
  patch(index, { allowed_tools: [...new Set(next)] })
}

function toggleSkill(index: number, skillName: string) {
  const pack = packs.value[index]
  if (!pack) return
  const currentSkills = strings(pack.skills)
  const next = currentSkills.includes(skillName)
    ? currentSkills.filter(name => name !== skillName)
    : [...currentSkills, skillName]
  patch(index, { skills: next })
}

function selectPackByIndex(index: number, focusId = false) {
  if (index >= 0 && index < packs.value.length) {
    packSearch.value = ''
    selected.value = index
    if (focusId) void nextTick(() => { idInputEl.value?.focus() })
  }
}

function selectPackById(packId: string) {
  const index = packs.value.findIndex(pack => String(pack.id ?? '').trim() === packId)
  if (index >= 0) selectPackByIndex(index)
}

defineExpose({ selectPackByIndex, selectPackById, refresh })
</script>

<style scoped>
.capability-packs {
  display: flex;
  flex-direction: column;
  gap: var(--qq-gap-md);
}

.packs-global-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--qq-gap-md);
  flex-wrap: wrap;
}

.packs-global-head__main {
  flex: 1;
  min-width: 240px;
  display: grid;
  gap: 4px;
}

.packs-global-toggle {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}

.packs-global-title {
  font-size: var(--qq-text-sm);
  font-weight: 600;
  color: var(--qq-text);
}

.packs-global-summary {
  margin: 0;
  font-size: var(--qq-text-xs);
  color: var(--qq-text-muted);
}

.packs-global-details {
  margin-top: var(--qq-gap-sm);
  padding-top: var(--qq-gap-sm);
  border-top: 1px solid var(--qq-border-soft);
}

.packs-global-details summary {
  cursor: pointer;
  font-size: var(--qq-text-xs);
  font-weight: 500;
  color: var(--qq-text-muted);
}

.packs-global-details__body {
  margin-top: var(--qq-gap-md);
}

.packs-split {
  display: grid;
  grid-template-columns: 248px minmax(0, 1fr);
  gap: var(--qq-gap-md);
  align-items: start;
}

.packs-split__list {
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

.packs-split__list-head {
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

.packs-split__search {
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

.packs-split__mobile-picker {
  display: none;
}

.packs-split__mobile-picker select {
  width: 100%;
  padding: 7px 10px;
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-md);
  background: var(--qq-bg);
  color: var(--qq-text);
  font: inherit;
  font-size: var(--qq-text-sm);
}

.packs-split__list-scroll {
  display: flex;
  flex-direction: column;
  gap: 6px;
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding-right: 2px;
}

.packs-split__empty-filter {
  margin: 8px 4px;
  font-size: var(--qq-text-xs);
  color: var(--qq-text-muted);
  text-align: center;
}

.pack-item {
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

.pack-item:hover {
  border-color: var(--qq-primary-border);
}

.pack-item.active {
  background: var(--qq-primary-soft);
  border-color: var(--qq-primary-border);
}

.pack-item__head {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.pack-item__id {
  font-weight: 600;
  font-size: var(--qq-text-sm);
  color: var(--qq-text);
  overflow-wrap: anywhere;
}

.pack-item__meta {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
  color: var(--qq-text-muted);
  font-size: var(--qq-text-xs);
}

.packs-split__detail {
  display: flex;
  flex-direction: column;
  gap: var(--qq-gap-md);
  min-width: 0;
}

.packs-split__placeholder {
  display: grid;
  place-items: center;
  min-height: 280px;
  background: var(--qq-surface);
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-card);
}

.pack-overview-bar {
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

.pack-overview-bar__info,
.pack-overview-bar__actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.pack-overview-bar__title {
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
  flex-wrap: wrap;
}

.card-head h3 {
  margin: 0;
  font-size: var(--qq-text-md);
}

.head-count {
  color: var(--qq-text-muted);
  font-size: var(--qq-text-xs);
  font-weight: 500;
}

.pack-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--qq-gap-md);
}

.pack-wide {
  grid-column: 1 / -1;
}

.id-field {
  display: grid;
  gap: 5px;
  align-content: start;
}

.pack-label-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.pack-label {
  margin: 0;
  font-size: var(--qq-text-sm);
  font-weight: 500;
  color: var(--qq-text);
}

.link-btn {
  border: 0;
  background: transparent;
  padding: 0;
  color: var(--qq-primary);
  font: inherit;
  font-size: var(--qq-text-xs);
  cursor: pointer;
}

.link-btn:hover {
  text-decoration: underline;
}

.pack-input,
.pack-select {
  width: 100%;
  box-sizing: border-box;
  padding: 7px 10px;
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-md);
  background: var(--qq-bg);
  color: var(--qq-text);
  font: inherit;
  font-size: var(--qq-text-sm);
}

.pack-status-note {
  margin: 0 0 var(--qq-gap-sm);
  font-size: var(--qq-text-xs);
  color: var(--qq-text-muted);
}

.tool-picker-bar {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: var(--qq-gap-sm);
}

.tool-picker-bar__search {
  flex: 1;
  min-width: 180px;
  padding: 6px 10px;
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-md);
  background: var(--qq-bg);
  color: var(--qq-text);
  font: inherit;
  font-size: var(--qq-text-xs);
}

.tool-picker-bar__all {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: var(--qq-text-xs);
  color: var(--qq-text);
  cursor: pointer;
  white-space: nowrap;
}

.pack-tools {
  max-height: 22rem;
  overflow-y: auto;
  padding: 4px 8px;
  border: 1px solid var(--qq-border-soft);
  border-radius: var(--qq-radius-md);
  background: var(--qq-surface-elevated);
  margin-bottom: var(--qq-gap-sm);
}

.pack-tool {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  padding: 6px 2px;
  border-bottom: 1px solid var(--qq-border-soft);
  cursor: pointer;
}

.pack-tool:last-child {
  border-bottom: 0;
}

.pack-tool input {
  margin-top: 3px;
  flex-shrink: 0;
}

.pack-tool__text {
  display: grid;
  gap: 2px;
  min-width: 0;
  overflow-wrap: anywhere;
  font-size: var(--qq-text-xs);
}

.pack-tool__desc {
  color: var(--qq-text-muted);
  line-height: 1.4;
}

.manual-tools-details {
  padding: 8px 10px;
  border: 1px solid var(--qq-border-soft);
  border-radius: var(--qq-radius-md);
  background: var(--qq-surface-elevated);
}

.manual-tools-details summary {
  cursor: pointer;
  font-size: var(--qq-text-xs);
  color: var(--qq-text-muted);
  font-weight: 500;
}

.manual-tools-details__body {
  margin-top: var(--qq-gap-sm);
}

.skill-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin: 6px 0 8px;
}

.skill-chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 4px 9px;
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-full);
  background: var(--qq-surface-elevated);
  color: var(--qq-text-muted);
  font: inherit;
  font-size: var(--qq-text-xs);
  cursor: pointer;
  transition: all var(--qq-transition-fast);
}

.skill-chip:hover {
  border-color: var(--qq-primary-border);
  color: var(--qq-text);
}

.skill-chip.active {
  background: var(--qq-primary-soft);
  border-color: var(--qq-primary-border);
  color: var(--qq-primary-deep, var(--qq-primary));
  font-weight: 600;
}

.live-meta {
  font-size: var(--qq-text-xs);
  color: var(--qq-text-muted);
}

.mono {
  font-family: var(--qq-font-mono);
}

@media (max-width: 1200px) {
  .packs-split {
    grid-template-columns: 1fr;
  }
  .packs-split__list {
    position: static;
    max-height: none;
  }
  .packs-split__mobile-picker {
    display: block;
  }
  .packs-split__list-scroll,
  .packs-split__search {
    display: none;
  }
}

@media (max-width: 760px) {
  .pack-grid {
    grid-template-columns: 1fr;
  }
}
</style>
