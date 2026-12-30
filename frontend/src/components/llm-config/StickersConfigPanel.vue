<template>
  <div class="stickers-config">
    <UiCard padding="lg" class="stickers-card">
      <div class="stickers-card__head">
        <div>
          <h3 class="stickers-card__title">
            表情包子系统
            <UiInfoTip text="管理表情包总开关、旁路自动采集范围以及后台 VLM 审核/打标渠道；单群覆盖请在群 LLM 设置或 /llm stickers 中调整。" />
          </h3>
          <p class="stickers-card__desc">默认关闭；修改需保存草稿并应用到 Bot 后生效。</p>
        </div>
        <UiButton size="sm" variant="ghost" icon="Smile" @click="router.push('/stickers')">
          打开表情包管理
        </UiButton>
      </div>

      <div class="stickers-grid">
        <SettingField
          v-for="field in GENERAL_FIELDS"
          :key="field"
          :class="{ 'stickers-grid__wide': isBoolField(field) }"
          :label="labelOf(field).label"
          :hint="labelOf(field).hint"
          :unit="labelOf(field).unit"
          :meta="metaOf(field)"
          :enum-key="`stickers.${field}`"
          :model-value="valueOf(field)"
          @update:model-value="set(field, $event)"
        />
        <div class="stickers-grid__wide">
          <p class="stickers-sub-label">
            {{ labelOf('vlm_provider_id').label }}
            <UiInfoTip v-if="labelOf('vlm_provider_id').hint" :text="labelOf('vlm_provider_id').hint" />
          </p>
          <ProviderPicker
            :provider-id="String(valueOf('vlm_provider_id') ?? '')"
            :model="String(valueOf('vlm_model') ?? '')"
            :providers="providers"
            empty-provider-label="自动回退（图片预处理 → 默认渠道）"
            @update:provider-id="patch({ vlm_provider_id: $event })"
            @update:model="patch({ vlm_model: $event })"
          />
        </div>
        <SettingField
          :label="labelOf('vlm_timeout_seconds').label"
          :hint="labelOf('vlm_timeout_seconds').hint"
          :unit="labelOf('vlm_timeout_seconds').unit"
          :meta="metaOf('vlm_timeout_seconds')"
          :model-value="valueOf('vlm_timeout_seconds')"
          @update:model-value="set('vlm_timeout_seconds', $event)"
        />
      </div>
    </UiCard>

    <UiCard padding="lg" class="stickers-card">
      <h3 class="stickers-card__title">
        旁路自动采集与容量治理
        <UiInfoTip text="控制高频表情触发热度门槛、单群与全局每日 VLM 预算以及容量与负库上限。" />
      </h3>
      <div class="stickers-grid">
        <SettingField
          v-for="field in CURATION_FIELDS"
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

    <UiCard padding="lg" class="stickers-card">
      <h3 class="stickers-card__title">
        主对话候选索引与出站限频
        <UiInfoTip text="控制 Turn Envelope 候选表情预算、单轮检视/发送次数及会话冷却，防止刷屏。" />
      </h3>
      <div class="stickers-grid">
        <SettingField
          v-for="field in RUNTIME_FIELDS"
          :key="field"
          :class="{ 'stickers-grid__wide': isBoolField(field) }"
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
import UiInfoTip from '../ui/UiInfoTip.vue'
import ProviderPicker from './ProviderPicker.vue'
import SettingField from './SettingField.vue'
import { injectLlmConfigStore } from '../../composables/useLlmConfigStore'
import { SETTINGS_FIELD_LABELS, isObject, type JsonObject, type JsonValue } from '../../lib/llmConfig'

const router = useRouter()
const store = injectLlmConfigStore()

const GENERAL_FIELDS = [
  'enabled',
  'auto_collect_enabled',
  'use_public_pool_default',
  'capture_scope',
] as const

const CURATION_FIELDS = [
  'auto_min_seen_count',
  'auto_min_unique_senders',
  'auto_seen_window_seconds',
  'auto_group_cooldown_seconds',
  'auto_group_hourly_limit',
  'auto_group_daily_limit',
  'auto_global_daily_limit',
  'auto_download_concurrency',
  'auto_tag_concurrency',
  'auto_queue_max',
  'max_stickers_per_scope',
  'max_public_stickers',
  'negative_ttl_days',
  'max_negative_per_scope',
] as const

const RUNTIME_FIELDS = [
  'allow_in_passive',
  'envelope_candidate_limit',
  'envelope_max_tokens',
  'max_inspects_per_turn',
  'max_sends_per_turn',
  'send_group_cooldown_seconds',
  'send_same_sticker_cooldown_seconds',
  'send_group_hourly_limit',
  'send_group_daily_limit',
] as const

const data = computed<JsonObject>(() => {
  const settings = store.document.value?.settings
  return isObject(settings) && isObject(settings.stickers) ? (settings.stickers as JsonObject) : {}
})
const meta = computed(() => store.metadata.value.settings?.stickers || {})
const providers = computed<JsonObject[]>(() =>
  Array.isArray(store.document.value?.providers) ? store.document.value.providers.filter(isObject) : [],
)

function labelOf(field: string) {
  return SETTINGS_FIELD_LABELS.stickers?.[field] || { label: field }
}
function metaOf(field: string) {
  return meta.value[field]
}
function isBoolField(field: string) {
  return metaOf(field)?.type === 'boolean'
}
function valueOf(field: string): JsonValue {
  const value = data.value[field]
  return value === undefined ? (metaOf(field)?.default ?? null) : value
}
function set(field: string, value: JsonValue) {
  store.updateSettingsSection('stickers', { ...data.value, [field]: value })
}
function patch(fields: JsonObject) {
  store.updateSettingsSection('stickers', { ...data.value, ...fields })
}
</script>

<style scoped>
.stickers-config {
  display: flex;
  flex-direction: column;
  gap: var(--qq-gap-md);
}

.stickers-card__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--qq-gap-md);
  margin-bottom: var(--qq-gap-md);
  flex-wrap: wrap;
}

.stickers-card__title {
  display: flex;
  align-items: center;
  gap: 6px;
  margin: 0 0 6px;
  font-size: var(--qq-text-md);
  font-weight: 600;
}

.stickers-card__desc {
  margin: 0;
  color: var(--qq-text-muted);
  font-size: var(--qq-text-sm);
}

.stickers-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--qq-gap-md) var(--qq-gap-lg);
}

.stickers-grid__wide {
  grid-column: 1 / -1;
}

.stickers-sub-label {
  display: flex;
  align-items: center;
  gap: 4px;
  margin: 0 0 6px;
  font-size: var(--qq-text-sm);
  font-weight: 500;
}

@media (max-width: 760px) {
  .stickers-grid {
    grid-template-columns: 1fr;
  }
}
</style>
