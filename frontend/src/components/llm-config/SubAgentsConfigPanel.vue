<template>
  <div class="subagents-config">
    <UiCard padding="lg" class="sa-card">
      <div class="sa-card__head">
        <div>
          <h3 class="sa-card__title">
            SubAgent 全局默认与并发上限
            <UiInfoTip text="统一管理带工具循环的内置 SubAgent 底座（如 Archivist 档案管理员）的默认路由、单次预算与并发上限；不含单发分类器（如 quick_judge / 视觉预处理）。" />
          </h3>
          <p class="sa-card__desc">路由优先级：角色级覆盖 &gt; SubAgent 全局默认 &gt; 同步角色继承当前对话渠道。</p>
        </div>
      </div>

      <div class="sa-grid">
        <SettingField
          class="sa-grid__wide"
          :label="globalLabel('enabled').label"
          :hint="globalLabel('enabled').hint"
          :meta="globalMeta('enabled')"
          :model-value="globalValue('enabled')"
          @update:model-value="patchGlobal({ enabled: $event })"
        />

        <div class="sa-grid__wide">
          <p class="sa-sub-label">
            {{ globalLabel('default_provider_id').label }}
            <UiInfoTip v-if="globalLabel('default_provider_id').hint" :text="globalLabel('default_provider_id').hint" />
          </p>
          <ProviderPicker
            :provider-id="String(globalValue('default_provider_id') ?? '')"
            :model="String(globalValue('default_model') ?? '')"
            :providers="providers"
            empty-provider-label="自动继承（同步角色跟随当前对话渠道）"
            @update:provider-id="patchGlobal({ default_provider_id: $event })"
            @update:model="patchGlobal({ default_model: $event })"
          />
        </div>

        <SettingField
          :label="globalLabel('default_reasoning_effort').label"
          :hint="globalLabel('default_reasoning_effort').hint"
          :meta="globalMeta('default_reasoning_effort')"
          enum-key="subagents.default_reasoning_effort"
          :model-value="globalValue('default_reasoning_effort')"
          @update:model-value="patchGlobal({ default_reasoning_effort: $event })"
        />

        <SettingField
          v-for="field in GLOBAL_BUDGET_FIELDS"
          :key="field"
          :label="globalLabel(field).label"
          :hint="globalLabel(field).hint"
          :unit="globalLabel(field).unit"
          :meta="globalMeta(field)"
          :model-value="globalValue(field)"
          @update:model-value="patchGlobal({ [field]: $event })"
        />
      </div>
    </UiCard>

    <UiCard padding="lg" class="sa-card">
      <div class="sa-card__head">
        <div>
          <h3 class="sa-card__title">
            Archivist 角色覆盖（成员档案维护）
            <UiTag size="sm" variant="info">roles.archivist</UiTag>
            <UiInfoTip text="当主模型调用 member_profile(action=&quot;update&quot;) 时同步委派给 Archivist 子循环执行消歧、去重与细粒度落库。预算字段留空时采用角色内置默认（18s / 4 轮模型 / 6 次工具）或回退全局默认。" />
          </h3>
          <p class="sa-card__desc">
            仅在需要为档案维护指定更轻快或专用模型/预算时填写覆盖；留空即继承默认策略。
          </p>
        </div>
        <UiButton
          v-if="hasArchivistOverrides"
          size="sm"
          variant="ghost"
          icon="RotateCcw"
          @click="resetArchivistRole"
        >
          恢复默认
        </UiButton>
      </div>

      <div class="sa-grid">
        <SettingField
          class="sa-grid__wide"
          :label="roleLabel('enabled').label"
          :hint="roleLabel('enabled').hint"
          :meta="{ type: 'boolean', default: true }"
          :model-value="archivistRole.enabled !== false"
          @update:model-value="patchArchivist({ enabled: $event })"
        />

        <div class="sa-grid__wide">
          <p class="sa-sub-label">
            {{ roleLabel('provider_id').label }}
            <UiInfoTip v-if="roleLabel('provider_id').hint" :text="roleLabel('provider_id').hint" />
          </p>
          <ProviderPicker
            :provider-id="String(archivistRole.provider_id ?? '')"
            :model="String(archivistRole.model ?? '')"
            :providers="providers"
            empty-provider-label="继承 SubAgent 全局默认渠道"
            @update:provider-id="patchArchivist({ provider_id: $event })"
            @update:model="patchArchivist({ model: $event })"
          />
        </div>

        <SettingField
          :label="roleLabel('reasoning_effort').label"
          :hint="roleLabel('reasoning_effort').hint"
          :options="ROLE_EFFORT_OPTIONS"
          :model-value="String(archivistRole.reasoning_effort ?? '')"
          @update:model-value="patchArchivist({ reasoning_effort: $event })"
        />

        <SettingField
          v-for="item in ROLE_BUDGET_FIELDS"
          :key="item.field"
          :label="roleLabel(item.field).label"
          :hint="roleLabel(item.field).hint"
          :unit="roleLabel(item.field).unit"
          :placeholder="item.placeholder"
          :meta="item.meta"
          :model-value="archivistRole[item.field] ?? null"
          @update:model-value="patchArchivist({ [item.field]: $event })"
        />
      </div>
    </UiCard>

    <UiCard padding="lg" class="sa-card">
      <div class="sa-card__head">
        <div>
          <h3 class="sa-card__title">
            Auto-Dream 角色覆盖（后台静默整理）
            <UiTag size="sm" variant="info">roles.auto_dream</UiTag>
            <UiInfoTip text="后台静默整理群长期记忆、活跃新人建档与低粘滞成员事实使用的 SubAgent 角色覆盖。预算字段留空时采用角色内置默认（120s / 12 model / 24 tool / 64k in / 256k total）。" />
          </h3>
          <p class="sa-card__desc">
            默认预算：120s / 12 model / 24 tool / 64k in / 256k total；留空即继承默认路由与内置预算。
          </p>
        </div>
        <UiButton
          v-if="hasAutoDreamOverrides"
          size="sm"
          variant="ghost"
          icon="RotateCcw"
          @click="resetAutoDreamRole"
        >
          恢复默认
        </UiButton>
      </div>

      <div class="sa-grid">
        <SettingField
          class="sa-grid__wide"
          :label="roleLabel('enabled').label"
          :hint="roleLabel('enabled').hint"
          :meta="{ type: 'boolean', default: true }"
          :model-value="autoDreamRole.enabled !== false"
          @update:model-value="patchAutoDream({ enabled: $event })"
        />

        <div class="sa-grid__wide">
          <p class="sa-sub-label">
            {{ roleLabel('provider_id').label }}
            <UiInfoTip v-if="roleLabel('provider_id').hint" :text="roleLabel('provider_id').hint" />
          </p>
          <ProviderPicker
            :provider-id="String(autoDreamRole.provider_id ?? '')"
            :model="String(autoDreamRole.model ?? '')"
            :providers="providers"
            empty-provider-label="继承 SubAgent 全局默认渠道"
            @update:provider-id="patchAutoDream({ provider_id: $event })"
            @update:model="patchAutoDream({ model: $event })"
          />
        </div>

        <SettingField
          :label="roleLabel('reasoning_effort').label"
          :hint="roleLabel('reasoning_effort').hint"
          :options="ROLE_EFFORT_OPTIONS"
          :model-value="String(autoDreamRole.reasoning_effort ?? '')"
          @update:model-value="patchAutoDream({ reasoning_effort: $event })"
        />

        <SettingField
          v-for="item in AUTO_DREAM_BUDGET_FIELDS"
          :key="item.field"
          :label="roleLabel(item.field).label"
          :hint="roleLabel(item.field).hint"
          :unit="roleLabel(item.field).unit"
          :placeholder="item.placeholder"
          :meta="item.meta"
          :model-value="autoDreamRole[item.field] ?? null"
          @update:model-value="patchAutoDream({ [item.field]: $event })"
        />
      </div>
    </UiCard>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import UiButton from '../ui/UiButton.vue'
import UiCard from '../ui/UiCard.vue'
import UiInfoTip from '../ui/UiInfoTip.vue'
import UiTag from '../ui/UiTag.vue'
import ProviderPicker from './ProviderPicker.vue'
import SettingField from './SettingField.vue'
import { injectLlmConfigStore } from '../../composables/useLlmConfigStore'
import {
  SETTINGS_FIELD_LABELS,
  SUBAGENT_ROLE_FIELD_LABELS,
  isObject,
  type FieldMetadata,
  type JsonObject,
  type JsonValue,
} from '../../lib/llmConfig'

const store = injectLlmConfigStore()

const GLOBAL_BUDGET_FIELDS = [
  'timeout_seconds',
  'max_model_calls',
  'max_tool_calls',
  'max_input_tokens',
  'max_total_tokens',
  'max_concurrent_global',
  'max_concurrent_per_scope',
] as const

const FALLBACK_GLOBAL_META: Record<string, FieldMetadata> = {
  enabled: { type: 'boolean', default: true },
  default_provider_id: { type: 'string', default: '' },
  default_model: { type: 'string', default: '' },
  default_reasoning_effort: { type: 'string', enum: ['', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra'], default: '' },
  timeout_seconds: { type: 'integer', minimum: 1, maximum: 600, default: 30 },
  max_model_calls: { type: 'integer', minimum: 1, maximum: 32, default: 5 },
  max_tool_calls: { type: 'integer', minimum: 1, maximum: 128, default: 10 },
  max_input_tokens: { type: 'integer', minimum: 1024, maximum: 262144, default: 24000 },
  max_total_tokens: { type: 'integer', minimum: 2048, maximum: 2000000, default: 64000 },
  max_concurrent_global: { type: 'integer', minimum: 1, maximum: 32, default: 4 },
  max_concurrent_per_scope: { type: 'integer', minimum: 1, maximum: 16, default: 1 },
}

const ROLE_EFFORT_OPTIONS = [
  { value: '', label: '继承 SubAgent 默认' },
  { value: 'low', label: 'low' },
  { value: 'medium', label: 'medium' },
  { value: 'high', label: 'high' },
  { value: 'xhigh', label: 'xhigh' },
  { value: 'max', label: 'max' },
  { value: 'ultra', label: 'ultra' },
]

const ROLE_BUDGET_FIELDS: Array<{ field: string; placeholder: string; meta: FieldMetadata }> = [
  { field: 'timeout_seconds', placeholder: '默认 18 秒', meta: { type: 'integer', nullable: true, minimum: 1, maximum: 600 } },
  { field: 'max_model_calls', placeholder: '默认 4 次', meta: { type: 'integer', nullable: true, minimum: 1, maximum: 32 } },
  { field: 'max_tool_calls', placeholder: '默认 6 次', meta: { type: 'integer', nullable: true, minimum: 1, maximum: 128 } },
  { field: 'max_input_tokens', placeholder: '留空继承全局', meta: { type: 'integer', nullable: true, minimum: 1024, maximum: 262144 } },
  { field: 'max_total_tokens', placeholder: '留空继承全局', meta: { type: 'integer', nullable: true, minimum: 2048, maximum: 2000000 } },
]

const AUTO_DREAM_BUDGET_FIELDS: Array<{ field: string; placeholder: string; meta: FieldMetadata }> = [
  { field: 'timeout_seconds', placeholder: '默认 120 秒', meta: { type: 'integer', nullable: true, minimum: 1, maximum: 600 } },
  { field: 'max_model_calls', placeholder: '默认 12 次', meta: { type: 'integer', nullable: true, minimum: 1, maximum: 32 } },
  { field: 'max_tool_calls', placeholder: '默认 24 次', meta: { type: 'integer', nullable: true, minimum: 1, maximum: 128 } },
  { field: 'max_input_tokens', placeholder: '默认 64000 token', meta: { type: 'integer', nullable: true, minimum: 1024, maximum: 262144 } },
  { field: 'max_total_tokens', placeholder: '默认 256000 token', meta: { type: 'integer', nullable: true, minimum: 2048, maximum: 2000000 } },
]

const DEFAULT_EMPTY_ROLE_CONFIG: JsonObject = {
  enabled: true,
  provider_id: '',
  model: '',
  reasoning_effort: '',
  timeout_seconds: null,
  max_model_calls: null,
  max_tool_calls: null,
  max_input_tokens: null,
  max_total_tokens: null,
}

const data = computed<JsonObject>(() => {
  const settings = store.document.value?.settings
  return isObject(settings) && isObject(settings.subagents)
    ? (settings.subagents as JsonObject)
    : {}
})

const meta = computed(() => store.metadata.value.settings?.subagents || {})
const providers = computed<JsonObject[]>(() =>
  Array.isArray(store.document.value?.providers)
    ? store.document.value.providers.filter(isObject)
    : [],
)

const rolesMap = computed<JsonObject>(() =>
  isObject(data.value.roles) ? (data.value.roles as JsonObject) : {},
)

const archivistRole = computed<JsonObject>(() => {
  const raw = rolesMap.value.archivist
  return isObject(raw) ? { ...DEFAULT_EMPTY_ROLE_CONFIG, ...raw } : { ...DEFAULT_EMPTY_ROLE_CONFIG }
})

const hasArchivistOverrides = computed(() => {
  const raw = rolesMap.value.archivist
  if (!isObject(raw)) return false
  return Object.entries(DEFAULT_EMPTY_ROLE_CONFIG).some(
    ([key, def]) => raw[key] !== undefined && raw[key] !== def,
  )
})

const autoDreamRole = computed<JsonObject>(() => {
  const raw = rolesMap.value.auto_dream
  return isObject(raw) ? { ...DEFAULT_EMPTY_ROLE_CONFIG, ...raw } : { ...DEFAULT_EMPTY_ROLE_CONFIG }
})

const hasAutoDreamOverrides = computed(() => {
  const raw = rolesMap.value.auto_dream
  if (!isObject(raw)) return false
  return Object.entries(DEFAULT_EMPTY_ROLE_CONFIG).some(
    ([key, def]) => raw[key] !== undefined && raw[key] !== def,
  )
})

function globalLabel(field: string) {
  return SETTINGS_FIELD_LABELS.subagents?.[field] || { label: field }
}

function roleLabel(field: string) {
  return SUBAGENT_ROLE_FIELD_LABELS[field] || { label: field }
}

function globalMeta(field: string): FieldMetadata {
  return meta.value[field] || FALLBACK_GLOBAL_META[field] || {}
}

function globalValue(field: string): JsonValue {
  const value = data.value[field]
  return value === undefined ? (globalMeta(field).default ?? null) : value
}

function patchGlobal(fields: JsonObject) {
  store.updateSettingsSection('subagents', { ...data.value, ...fields })
}

function patchArchivist(fields: JsonObject) {
  const nextRole: JsonObject = { ...archivistRole.value, ...fields }
  store.updateSettingsSection('subagents', {
    ...data.value,
    roles: {
      ...rolesMap.value,
      archivist: nextRole,
    },
  })
}

function resetArchivistRole() {
  const nextRoles: JsonObject = { ...rolesMap.value }
  delete nextRoles.archivist
  store.updateSettingsSection('subagents', {
    ...data.value,
    roles: nextRoles,
  })
}

function patchAutoDream(fields: JsonObject) {
  const nextRole: JsonObject = { ...autoDreamRole.value, ...fields }
  store.updateSettingsSection('subagents', {
    ...data.value,
    roles: {
      ...rolesMap.value,
      auto_dream: nextRole,
    },
  })
}

function resetAutoDreamRole() {
  const nextRoles: JsonObject = { ...rolesMap.value }
  delete nextRoles.auto_dream
  store.updateSettingsSection('subagents', {
    ...data.value,
    roles: nextRoles,
  })
}
</script>

<style scoped>
.subagents-config {
  display: flex;
  flex-direction: column;
  gap: var(--qq-gap-md);
}

.sa-card__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--qq-gap-md);
  margin-bottom: var(--qq-gap-md);
  flex-wrap: wrap;
}

.sa-card__title {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin: 0 0 6px;
  font-size: var(--qq-text-md);
  font-weight: 600;
}

.sa-card__desc {
  margin: 0;
  color: var(--qq-text-muted);
  font-size: var(--qq-text-sm);
}

.sa-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--qq-gap-md) var(--qq-gap-lg);
}

.sa-grid__wide {
  grid-column: 1 / -1;
}

.sa-sub-label {
  display: flex;
  align-items: center;
  gap: 4px;
  margin: 0 0 6px;
  font-size: var(--qq-text-sm);
  font-weight: 500;
}

@media (max-width: 760px) {
  .sa-grid {
    grid-template-columns: 1fr;
  }
}
</style>
