<template>
  <section class="capability-packs">
    <UiCard padding="lg">
      <div class="pack-header">
        <h3>能力包</h3>
        <UiButton size="sm" @click="add">新增能力包</UiButton>
      </div>
      <SettingsForm section="capability_packs" :fields="globalFields" />
    </UiCard>

    <UiCard v-for="(pack, index) in packs" :key="index" padding="lg">
      <div class="pack-header">
        <h4>{{ pack.id || '新能力包' }}</h4>
        <UiButton size="sm" variant="ghost" @click="remove(index)">删除能力包</UiButton>
      </div>
      <div class="pack-grid">
        <SettingField label="能力包 ID" :model-value="String(pack.id ?? '')"
          @update:model-value="patch(index, { id: $event })" />
        <SettingField label="MCP 服务 ID" :model-value="String(pack.mcp_server_id ?? '')"
          @update:model-value="patch(index, { mcp_server_id: $event })" />
        <SettingField class="pack-wide" label="能力描述" multiline :model-value="String(pack.description ?? '')"
          @update:model-value="patch(index, { description: $event })" />
        <SettingField label="启用委派" :meta="{ type: 'boolean' }" :model-value="pack.enabled !== false"
          @update:model-value="patch(index, { enabled: $event })" />
        <SettingField label="在主面隐藏包内工具" :meta="{ type: 'boolean' }"
          :model-value="pack.hide_from_main !== false" @update:model-value="patch(index, { hide_from_main: $event })" />
        <SettingField label="包内工具数上限" :meta="{ type: 'integer', minimum: 1, maximum: 64 }"
          :model-value="pack.max_tools ?? 32" @update:model-value="patch(index, { max_tools: $event })" />
        <SettingField class="pack-wide" label="子模型说明" multiline :model-value="String(pack.instructions ?? '')"
          @update:model-value="patch(index, { instructions: $event })" />
        <div class="pack-wide">
          <p class="pack-label">下沉 Skill 名称</p>
          <StringListEditor :model-value="strings(pack.skills)" @update:model-value="patch(index, { skills: $event })" />
        </div>
        <div class="pack-wide">
          <div class="pack-header">
            <p class="pack-label">审核通过的只读工具</p>
            <UiButton size="sm" :disabled="loading" @click="refresh">刷新已注册工具</UiButton>
          </div>
          <p v-if="liveError" role="status">暂时无法读取 MCP 状态，可在下方手工编辑名单。</p>
          <p v-else-if="!toolsFor(pack).length">该服务当前无已注册工具，可在下方手工编辑名单。</p>
          <template v-else>
            <SettingField label="筛选已注册工具" :model-value="searches[index] ?? ''"
              @update:model-value="searches[index] = String($event)" />
            <label v-if="filteredTools(pack, index).length" class="pack-tool">
              <input type="checkbox" :checked="filteredTools(pack, index).every(tool => selected(pack, tool))"
                @change="choose(index, pack, filteredTools(pack, index), ($event.target as HTMLInputElement).checked)" />
              全选筛选结果
            </label>
            <div class="pack-tools">
              <label v-for="tool in filteredTools(pack, index)" :key="tool.alias || tool.name" class="pack-tool">
                <input type="checkbox" :checked="selected(pack, tool)"
                  @change="choose(index, pack, [tool], ($event.target as HTMLInputElement).checked)" />
                <span><strong>{{ tool.name }}</strong> {{ tool.description }}</span>
              </label>
            </div>
          </template>
          <StringListEditor :model-value="strings(pack.allowed_tools)"
            @update:model-value="patch(index, { allowed_tools: $event })" />
        </div>
      </div>
    </UiCard>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { fetchMcpDashboard, type McpServer, type McpTool } from '../../api/mcpDashboard'
import { injectLlmConfigStore } from '../../composables/useLlmConfigStore'
import { isObject, type JsonObject, type JsonValue } from '../../lib/llmConfig'
import UiButton from '../ui/UiButton.vue'
import UiCard from '../ui/UiCard.vue'
import SettingField from './SettingField.vue'
import SettingsForm from './SettingsForm.vue'
import StringListEditor from './StringListEditor.vue'

const store = injectLlmConfigStore()
const section = computed<JsonObject>(() => {
  const settings = store.document.value?.settings
  return isObject(settings) && isObject(settings.capability_packs) ? settings.capability_packs : {}
})
const packs = computed(() => Array.isArray(section.value.packs) ? section.value.packs.filter(isObject) : [])
const globalFields = computed(() => Object.keys(store.metadata.value.settings?.capability_packs ?? {})
  .filter(field => field !== 'packs'))
const servers = ref<McpServer[]>([])
const searches = ref<string[]>([])
const loading = ref(false)
const liveError = ref(false)

async function refresh() {
  if (loading.value) return
  loading.value = true
  try {
    servers.value = (await fetchMcpDashboard()).servers
    liveError.value = false
  } catch {
    liveError.value = true
  } finally {
    loading.value = false
  }
}

onMounted(refresh)
watch(() => store.status.value?.bot?.loaded_revision, () => { void refresh() })

function commit(next: JsonObject[]) {
  store.updateSettingsSection('capability_packs', { ...section.value, packs: next })
}

function patch(index: number, fields: JsonObject) {
  commit(packs.value.map((pack, position) => position === index ? { ...pack, ...fields } : pack))
}

function add() {
  commit([...packs.value, {
    id: '', description: '', mcp_server_id: '', enabled: true, hide_from_main: true,
    max_tools: 32, instructions: '', skills: [], allowed_tools: [],
  }])
}

function remove(index: number) {
  searches.value.splice(index, 1)
  commit(packs.value.filter((_, position) => position !== index))
}

function strings(value: JsonValue | undefined): string[] {
  return Array.isArray(value) ? value.filter((entry): entry is string => typeof entry === 'string') : []
}

function toolsFor(pack: JsonObject) {
  return servers.value.find(server => server.connected && server.id === pack.mcp_server_id)?.tools ?? []
}

function filteredTools(pack: JsonObject, index: number) {
  const search = (searches.value[index] ?? '').trim().toLowerCase()
  return toolsFor(pack).filter(tool =>
    [tool.name, tool.alias, tool.description].some(value => value?.toLowerCase().includes(search)))
}

function includesTool(name: string, tool: McpTool) {
  return name === tool.name || name === tool.alias || name === tool.legacy_alias
}

function selected(pack: JsonObject, tool: McpTool) {
  return strings(pack.allowed_tools).some(name => includesTool(name, tool))
}

function choose(index: number, pack: JsonObject, tools: McpTool[], checked: boolean) {
  const current = strings(pack.allowed_tools)
  const next = checked
    ? [...current, ...tools.filter(tool => !selected(pack, tool)).map(tool => tool.name)]
    : current.filter(name => !tools.some(tool => includesTool(name, tool)))
  patch(index, { allowed_tools: [...new Set(next)] })
}
</script>

<style scoped>
.capability-packs, .pack-grid {
  display: grid;
  gap: var(--qq-gap-md);
}
.pack-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
.pack-wide { grid-column: 1 / -1; }
.pack-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: var(--qq-gap-sm);
  margin-bottom: var(--qq-gap-md);
}
.pack-header h3, .pack-header h4, .pack-label { margin: 0; }
.pack-tools { max-height: 15rem; overflow: auto; margin-bottom: var(--qq-gap-sm); }
.pack-tool {
  display: flex;
  align-items: baseline;
  gap: var(--qq-gap-sm);
  padding: .35rem 0;
  overflow-wrap: anywhere;
}
@media (max-width: 700px) { .pack-grid { grid-template-columns: 1fr; } }
</style>
