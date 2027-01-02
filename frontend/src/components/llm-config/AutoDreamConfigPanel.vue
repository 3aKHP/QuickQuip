<template>
  <div class="auto-dream-config">
    <UiCard padding="lg" class="ad-card">
      <div class="ad-card__head">
        <div>
          <h3 class="ad-card__title">
            后台静默整理（Auto-Dream）
            <UiInfoTip text="按定时巡检与零成本漏斗静默补录、合并与清理群长期记忆及低粘滞成员事实；仅限群聊生效，默认全局关闭，可按群三态试点启用。模型路由与预算在「工具与技能 → SubAgent → roles.auto_dream」配置。" />
          </h3>
          <p class="ad-card__desc">
            修改先保存为草稿并应用到 Bot 后生效；单群可在群 LLM 设置或 <code>/llm dream</code> 单独开关。
          </p>
        </div>
        <div class="ad-card__actions">
          <UiButton
            v-if="hasCustomValues"
            size="sm"
            variant="ghost"
            icon="RotateCcw"
            @click="resetDefaults"
          >
            重置默认
          </UiButton>
          <UiButton size="sm" variant="ghost" icon="MoonStar" @click="router.push('/auto-dream')">
            打开后台整理
          </UiButton>
        </div>
      </div>

      <div v-if="scanThresholdWarning" class="ad-warn" role="alert">
        <UiIcon name="AlertTriangle" :size="14" />
        <span>
          建议保持 <strong>触发所需新消息门槛（{{ minNewMessages }}）</strong> 不大于
          <strong>单次最大扫描窗口（{{ maxScanMessages }}）</strong>；超出时运行时会自动钳位到扫描窗口上限。
        </span>
      </div>

      <div class="ad-grid">
        <SettingField
          v-for="field in SWITCH_FIELDS"
          :key="field"
          class="ad-grid__wide"
          :label="labelOf(field).label"
          :hint="labelOf(field).hint"
          :meta="metaOf(field)"
          :model-value="valueOf(field)"
          @update:model-value="set(field, $event)"
        />
        <SettingField
          v-for="field in NUMERIC_FIELDS"
          :key="field"
          :label="labelOf(field).label"
          :hint="labelOf(field).hint"
          :unit="labelOf(field).unit"
          :meta="metaOf(field)"
          :model-value="valueOf(field)"
          @update:model-value="set(field, $event)"
        />
      </div>
    </UiCard>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useRouter } from 'vue-router'
import UiButton from '../ui/UiButton.vue'
import UiCard from '../ui/UiCard.vue'
import UiIcon from '../ui/UiIcon.vue'
import UiInfoTip from '../ui/UiInfoTip.vue'
import SettingField from './SettingField.vue'
import { injectLlmConfigStore } from '../../composables/useLlmConfigStore'
import {
  SETTINGS_FIELD_LABELS,
  isObject,
  type FieldMetadata,
  type JsonObject,
  type JsonValue,
} from '../../lib/llmConfig'

const router = useRouter()
const store = injectLlmConfigStore()

const SWITCH_FIELDS = ['enabled', 'idle_consolidation_enabled', 'auto_create_members'] as const

const NUMERIC_FIELDS = [
  'tick_interval_minutes',
  'min_new_messages',
  'idle_minutes',
  'min_interval_hours',
  'max_scan_messages',
  'max_group_runs_per_day',
  'max_global_runs_per_day',
  'tombstone_ttl_days',
  'tombstone_prompt_limit',
  'run_retention_days',
  'auto_create_min_messages',
  'auto_create_max_per_run',
] as const

const DEFAULT_VALUES: JsonObject = {
  enabled: false,
  tick_interval_minutes: 15,
  min_new_messages: 25,
  idle_minutes: 20,
  min_interval_hours: 12,
  max_scan_messages: 300,
  max_group_runs_per_day: 2,
  max_global_runs_per_day: 10,
  idle_consolidation_enabled: false,
  tombstone_ttl_days: 90,
  tombstone_prompt_limit: 50,
  run_retention_days: 90,
  auto_create_members: true,
  auto_create_min_messages: 10,
  auto_create_max_per_run: 3,
}

const FALLBACK_META: Record<string, FieldMetadata> = {
  enabled: { type: 'boolean', default: false },
  tick_interval_minutes: { type: 'integer', minimum: 5, maximum: 1440, default: 15 },
  min_new_messages: { type: 'integer', minimum: 5, maximum: 500, default: 25 },
  idle_minutes: { type: 'integer', minimum: 1, maximum: 720, default: 20 },
  min_interval_hours: { type: 'integer', minimum: 1, maximum: 168, default: 12 },
  max_scan_messages: { type: 'integer', minimum: 20, maximum: 1000, default: 300 },
  max_group_runs_per_day: { type: 'integer', minimum: 1, maximum: 24, default: 2 },
  max_global_runs_per_day: { type: 'integer', minimum: 1, maximum: 100, default: 10 },
  idle_consolidation_enabled: { type: 'boolean', default: false },
  tombstone_ttl_days: { type: 'integer', minimum: 7, maximum: 365, default: 90 },
  tombstone_prompt_limit: { type: 'integer', minimum: 0, maximum: 100, default: 50 },
  run_retention_days: { type: 'integer', minimum: 7, maximum: 365, default: 90 },
  auto_create_members: { type: 'boolean', default: true },
  auto_create_min_messages: { type: 'integer', minimum: 1, maximum: 500, default: 10 },
  auto_create_max_per_run: { type: 'integer', minimum: 1, maximum: 20, default: 3 },
}

const data = computed<JsonObject>(() => {
  const settings = store.document.value?.settings
  return isObject(settings) && isObject(settings.auto_dream)
    ? (settings.auto_dream as JsonObject)
    : {}
})

const meta = computed(() => store.metadata.value.settings?.auto_dream || {})

const minNewMessages = computed(() => Number(valueOf('min_new_messages') ?? 25))
const maxScanMessages = computed(() => Number(valueOf('max_scan_messages') ?? 300))
const scanThresholdWarning = computed(() => minNewMessages.value > maxScanMessages.value)

const hasCustomValues = computed(() =>
  Object.entries(DEFAULT_VALUES).some(([key, def]) => valueOf(key) !== def),
)

function labelOf(field: string) {
  return SETTINGS_FIELD_LABELS.auto_dream?.[field] || { label: field }
}

function metaOf(field: string): FieldMetadata {
  return meta.value[field] || FALLBACK_META[field] || {}
}

function valueOf(field: string): JsonValue {
  const value = data.value[field]
  return value === undefined ? (metaOf(field).default ?? DEFAULT_VALUES[field] ?? null) : value
}

function set(field: string, value: JsonValue) {
  store.updateSettingsSection('auto_dream', { ...data.value, [field]: value })
}

function resetDefaults() {
  store.updateSettingsSection('auto_dream', { ...DEFAULT_VALUES })
}
</script>

<style scoped>
.auto-dream-config {
  display: flex;
  flex-direction: column;
  gap: var(--qq-gap-md);
}

.ad-card__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--qq-gap-md);
  margin-bottom: var(--qq-gap-md);
  flex-wrap: wrap;
}

.ad-card__actions {
  display: flex;
  align-items: center;
  gap: var(--qq-gap-xs);
  flex-wrap: wrap;
}

.ad-card__title {
  display: flex;
  align-items: center;
  gap: 6px;
  margin: 0 0 6px;
  font-size: var(--qq-text-md);
  font-weight: 600;
}

.ad-card__desc {
  margin: 0;
  color: var(--qq-text-muted);
  font-size: var(--qq-text-sm);
}

.ad-warn {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 10px 12px;
  margin-bottom: var(--qq-gap-md);
  border-radius: var(--qq-radius-sm);
  border: 1px solid var(--qq-warn, #d97706);
  background: color-mix(in srgb, var(--qq-warn, #d97706) 10%, transparent);
  color: var(--qq-text);
  font-size: var(--qq-text-sm);
}

.ad-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--qq-gap-md) var(--qq-gap-lg);
}

.ad-grid__wide {
  grid-column: 1 / -1;
}

@media (max-width: 760px) {
  .ad-grid {
    grid-template-columns: 1fr;
  }
}
</style>
