<template>
  <div class="member-profiles-config">
    <UiCard padding="lg" class="mp-card">
      <div class="mp-card__head">
        <div>
          <h3 class="mp-card__title">
            成员档案
            <UiInfoTip text="控制全局成员档案总开关、对话期 Archivist 自动维护与 Turn Envelope 成员卡预算；单群可在群 LLM 设置或 /llm profiles 覆盖。" />
          </h3>
          <p class="mp-card__desc">运行态档案保存在 data/member_profiles.db；此处配置全局默认策略，保存草稿并应用到 Bot 后生效。</p>
        </div>
        <UiButton size="sm" variant="ghost" icon="ContactRound" @click="router.push('/members')">
          打开成员档案
        </UiButton>
      </div>

      <div class="mp-grid">
        <SettingField
          v-for="field in SWITCH_FIELDS"
          :key="field"
          class="mp-grid__wide"
          :label="labelOf(field).label"
          :hint="labelOf(field).hint"
          :meta="metaOf(field)"
          :model-value="valueOf(field)"
          @update:model-value="set(field, $event)"
        />
        <SettingField
          v-for="field in BUDGET_FIELDS"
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

const SWITCH_FIELDS = [
  'enabled',
  'archivist_write_enabled',
  'self_bio_enabled',
] as const

const BUDGET_FIELDS = [
  'envelope_max_participants',
  'envelope_max_summary_chars',
  'envelope_max_tokens',
  'max_facts_per_member',
  'max_self_facts_per_member',
] as const

const FALLBACK_META: Record<string, FieldMetadata> = {
  enabled: { type: 'boolean', default: true },
  archivist_write_enabled: { type: 'boolean', default: true },
  self_bio_enabled: { type: 'boolean', default: true },
  envelope_max_participants: { type: 'integer', minimum: 0, maximum: 32, default: 6 },
  envelope_max_summary_chars: { type: 'integer', minimum: 0, maximum: 120, default: 40 },
  envelope_max_tokens: { type: 'integer', minimum: 0, maximum: 2000, default: 250 },
  max_facts_per_member: { type: 'integer', minimum: 1, maximum: 100, default: 20 },
  max_self_facts_per_member: { type: 'integer', minimum: 0, maximum: 50, default: 10 },
}

const data = computed<JsonObject>(() => {
  const settings = store.document.value?.settings
  return isObject(settings) && isObject(settings.member_profiles)
    ? (settings.member_profiles as JsonObject)
    : {}
})

const meta = computed(() => store.metadata.value.settings?.member_profiles || {})

function labelOf(field: string) {
  return SETTINGS_FIELD_LABELS.member_profiles?.[field] || { label: field }
}

function metaOf(field: string): FieldMetadata {
  return meta.value[field] || FALLBACK_META[field] || {}
}

function valueOf(field: string): JsonValue {
  const value = data.value[field]
  return value === undefined ? (metaOf(field).default ?? null) : value
}

function set(field: string, value: JsonValue) {
  store.updateSettingsSection('member_profiles', { ...data.value, [field]: value })
}
</script>

<style scoped>
.member-profiles-config {
  display: flex;
  flex-direction: column;
  gap: var(--qq-gap-md);
}

.mp-card__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--qq-gap-md);
  margin-bottom: var(--qq-gap-md);
  flex-wrap: wrap;
}

.mp-card__title {
  display: flex;
  align-items: center;
  gap: 6px;
  margin: 0 0 6px;
  font-size: var(--qq-text-md);
  font-weight: 600;
}

.mp-card__desc {
  margin: 0;
  color: var(--qq-text-muted);
  font-size: var(--qq-text-sm);
}

.mp-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--qq-gap-md) var(--qq-gap-lg);
}

.mp-grid__wide {
  grid-column: 1 / -1;
}

@media (max-width: 760px) {
  .mp-grid {
    grid-template-columns: 1fr;
  }
}
</style>
