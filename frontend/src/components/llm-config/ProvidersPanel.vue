<template>
  <div class="providers-panel">
    <nav class="providers-panel__list" aria-label="LLM 渠道列表">
      <div class="providers-panel__list-head">
        <span>渠道列表 ({{ providers.length }})</span>
        <UiButton size="sm" icon="Plus" @click="addProvider">添加渠道</UiButton>
      </div>
      <UiEmpty v-if="!providers.length" icon="Server" title="还没有渠道" description="添加第一个 LLM 渠道，填写 API 地址和密钥变量名" />
      <template v-else>
        <div class="providers-panel__mobile-picker">
          <select
            :value="selected"
            aria-label="选择渠道"
            @change="selected = Number(($event.target as HTMLSelectElement).value)"
          >
            <option v-for="(provider, index) in providers" :key="index" :value="index">
              {{ provider.id || '未命名渠道' }}（{{ protocolLabel(provider.protocol) }} · {{ modelCount(provider) }} 个模型{{ provider.enabled === false ? ' · 已停用' : '' }}）
            </option>
          </select>
        </div>
        <div class="providers-panel__list-scroll">
          <button
            v-for="(provider, index) in providers"
            :key="index"
            class="provider-item qq-selectable"
            :class="{ active: index === selected }"
            @click="selected = index"
          >
            <span class="provider-item__head">
              <span class="provider-item__id">{{ provider.id || '未命名渠道' }}</span>
              <UiTag v-if="provider.enabled === false" size="sm">已停用</UiTag>
              <UiTag v-if="isDefault(provider)" size="sm" variant="cyan">默认</UiTag>
            </span>
            <span class="provider-item__meta">
              <span>{{ protocolLabel(provider.protocol) }}</span>
              <span>{{ modelCount(provider) }} 个模型</span>
              <span v-if="envState(provider) === 'missing'" class="provider-item__warn">密钥未配置</span>
            </span>
          </button>
        </div>
      </template>
    </nav>

    <div v-if="current" class="providers-panel__detail">
      <div class="provider-overview-bar">
        <div class="provider-overview-bar__info">
          <strong class="provider-overview-bar__title">{{ current.id || '新建渠道（未命名）' }}</strong>
          <UiTag size="sm" variant="info">{{ protocolLabel(current.protocol) }}</UiTag>
          <UiTag v-if="isDefault(current)" size="sm" variant="cyan">全局默认渠道</UiTag>
          <UiButton
            v-else-if="current.id"
            size="sm"
            variant="ghost"
            @click="setAsDefaultProvider"
          >设为默认渠道</UiButton>
        </div>
        <div class="provider-overview-bar__tabs" role="tablist" aria-label="渠道配置分节">
          <button
            v-for="tab in detailTabs"
            :key="tab.key"
            type="button"
            class="subtab-btn"
            :class="{ active: activeTab === tab.key }"
            @click="activeTab = tab.key"
          >{{ tab.label }}</button>
        </div>
      </div>

      <div class="providers-panel__detail-scroll">
        <UiCard v-show="activeTab === 'all' || activeTab === 'connection'" padding="lg" class="detail-card">
          <header class="detail-card__head">
            <h3>连接与认证</h3>
            <div class="toggle-inline">
              <span class="muted">{{ current.enabled !== false ? '已启用' : '已停用' }}</span>
              <UiToggle :model-value="current.enabled !== false" aria-label="启用该渠道" @update:model-value="patch({ enabled: $event })" />
            </div>
          </header>
          <div class="form-grid">
            <SettingField label="渠道 ID" :model-value="String(current.id ?? '')" :hint="L.id.hint" :disabled="!store.canEditProviderId(current)" placeholder="my-provider" @update:model-value="onIdInput" />
            <SettingField label="协议" :model-value="String(current.protocol ?? 'openai')" :options="protocolOptions" @update:model-value="onProtocolChange(String($event))" />
            <SettingField label="请求指纹 Profile" :model-value="String(current.client_fingerprint ?? 'default')" :options="fingerprintOptions" hint="QuickQuip Profile 会发送品牌 UA 和专有请求头；显式 UA 设置优先生效。" @update:model-value="patch({ client_fingerprint: String($event) })" />
            <SettingField label="认证方式" :model-value="String(current.auth_method ?? 'api_key')" :options="authOptions" @update:model-value="patch({ auth_method: String($event) })" />
            <div v-if="hasResponsesToggles(current)" class="form-grid__wide toggle-list">
              <SettingField
                v-if="supportsPackCache(current)"
                kind="toggle"
                :label="PROVIDER_FIELD_LABELS.responses_capability_pack_cache.label"
                :hint="PROVIDER_FIELD_LABELS.responses_capability_pack_cache.hint"
                :model-value="current.responses_capability_pack_cache === true"
                @update:model-value="patch({ responses_capability_pack_cache: Boolean($event) })"
              />
              <SettingField
                v-if="supportsImageGeneration(current)"
                kind="toggle"
                :label="PROVIDER_FIELD_LABELS.responses_image_generation.label"
                :hint="PROVIDER_FIELD_LABELS.responses_image_generation.hint"
                :model-value="current.responses_image_generation !== false"
                @update:model-value="patch({ responses_image_generation: Boolean($event) })"
              />
              <SettingField
                v-if="supportsHostedSearch(current)"
                kind="toggle"
                :label="PROVIDER_FIELD_LABELS.responses_hosted_search.label"
                :hint="PROVIDER_FIELD_LABELS.responses_hosted_search.hint"
                :model-value="current.responses_hosted_search !== false"
                @update:model-value="patch({ responses_hosted_search: Boolean($event) })"
              />
            </div>
            <SettingField
              v-if="supportsWebRunBudget(current)"
              class="form-grid__wide"
              :label="PROVIDER_FIELD_LABELS.responses_web_run_token_budget.label"
              :hint="PROVIDER_FIELD_LABELS.responses_web_run_token_budget.hint"
              :meta="store.metadata.value.provider_fields?.responses_web_run_token_budget"
              :model-value="current.responses_web_run_token_budget ?? null"
              placeholder="2400"
              @update:model-value="patch({ responses_web_run_token_budget: $event })"
            />
            <div v-if="supportsInstructionsPlaceholder(current)" class="form-grid__wide">
              <SettingField
                kind="text"
                :label="PROVIDER_FIELD_LABELS.responses_instructions_placeholder.label"
                :hint="PROVIDER_FIELD_LABELS.responses_instructions_placeholder.hint"
                :meta="store.metadata.value.provider_fields?.responses_instructions_placeholder"
                :model-value="current.responses_instructions_placeholder ?? ''"
                :placeholder="PROVIDER_FIELD_LABELS.responses_instructions_placeholder.placeholder"
                @update:model-value="patch({ responses_instructions_placeholder: $event })"
              />
              <p v-if="!hasDeveloperInputPlacement(current)" class="muted placeholder-inactive-note">
                当前渠道及模型均使用顶层 instructions，此占位暂不生效（清空后收起）。
              </p>
            </div>
            <SettingField class="form-grid__wide" label="API 地址" :model-value="String(current.base_url ?? '')" :hint="L.base_url.hint" :placeholder="L.base_url.placeholder" @update:model-value="patch({ base_url: String($event) })" />
            <div class="form-grid__wide api-key-row">
              <SettingField label="密钥环境变量" :model-value="String(current.api_key_env ?? '')" :hint="L.api_key_env.hint" :placeholder="L.api_key_env.placeholder" @update:model-value="patch({ api_key_env: String($event) })" />
              <div class="api-key-row__meta">
                <span v-if="keyEnvState" class="env-badge" :class="`env-badge--${keyEnvState.kind}`">{{ keyEnvState.text }}</span>
                <a class="env-manage-link" :href="`#/environment?variable=${encodeURIComponent(String(current.api_key_env ?? ''))}`" target="_blank" rel="noopener">
                  <UiIcon name="ExternalLink" :size="12" />
                  <span>新增或覆写密钥（打开环境变量管理）</span>
                </a>
              </div>
            </div>
            <SettingField label="默认模型" :model-value="String(current.default_model ?? '')" :options="defaultModelOptions" :hint="L.default_model.hint" @update:model-value="patch({ default_model: String($event) })" />
            <SettingField label="代理" :model-value="String(current.proxy ?? '')" :placeholder="L.proxy.placeholder" @update:model-value="patch({ proxy: String($event) })" />
            <SettingField
              :label="PROVIDER_FIELD_LABELS.max_concurrency.label"
              :hint="PROVIDER_FIELD_LABELS.max_concurrency.hint"
              :meta="store.metadata.value.provider_fields?.max_concurrency"
              :model-value="current.max_concurrency ?? null"
              placeholder="不限"
              @update:model-value="patch({ max_concurrency: $event })"
            />
            <div class="form-grid__wide">
              <p class="sub-label">备用地址 <UiInfoTip :text="L.fallback_urls.hint" /></p>
              <StringListEditor :model-value="stringList(current.fallback_urls)" @update:model-value="patch({ fallback_urls: $event })" />
            </div>
            <div class="form-grid__wide">
              <p class="sub-label">附加请求头 <UiInfoTip :text="L.headers.hint" /></p>
              <KeyValueEditor :key="`${selected}-${providersResetGen}`" :model-value="objectValue(current.headers)" value-placeholder="值（密钥用 ${变量名} 引用）" @update:model-value="patch({ headers: $event })" />
            </div>
          </div>
        </UiCard>

        <UiCard v-show="activeTab === 'all' || activeTab === 'models'" padding="lg" class="detail-card">
          <header class="detail-card__head">
            <h3>模型清单 <span class="head-count">{{ models.length }}</span></h3>
            <UiButton size="sm" icon="Plus" @click="addModel">添加模型</UiButton>
          </header>
          <UiEmpty v-if="!models.length" icon="Boxes" title="尚未配置模型" description="渠道至少需要一个模型才能使用" />
          <div v-for="(model, index) in models" :key="index" class="model-row">
            <div class="model-row__main">
              <UiToggle size="sm" :model-value="model.enabled !== false" @update:model-value="patchModel(index, { enabled: $event })" />
              <input
                class="model-row__name"
                :value="String(model.model ?? '')"
                placeholder="模型名（API 请求中的名称）"
                autocomplete="off"
                spellcheck="false"
                @input="patchModel(index, { model: ($event.target as HTMLInputElement).value })"
              />
              <label class="model-row__flag" title="关闭后不再向该模型发送图片">
                <input type="checkbox" :checked="model.vision !== false" @change="patchModel(index, { vision: ($event.target as HTMLInputElement).checked })" />
                支持图片
              </label>
              <input
                class="model-row__context"
                type="number"
                min="1024"
                step="1"
                :value="model.context_window ?? ''"
                placeholder="上下文容量（自动）"
                title="上下文容量（token），留空自动识别"
                @input="onContextInput(index, $event)"
              />
              <button type="button" class="model-row__remove" title="移除该模型" @click="removeModel(index)"><UiIcon name="X" :size="14" /></button>
            </div>
            <details class="model-row__params">
              <summary>模型级参数覆盖 <span v-if="overrideCount(model)" class="override-count">已覆盖 {{ overrideCount(model) }} 项</span></summary>
              <ParamsEditor level="model" :protocol="String(current.protocol ?? '')" :model-value="objectValue(model.parameters)" :metadata="parametersMeta" :style-profiles="styleProfileNames" @update:model-value="patchModel(index, { parameters: $event })" />
            </details>
          </div>
        </UiCard>

        <UiCard v-show="activeTab === 'all' || activeTab === 'models'" padding="lg" class="detail-card">
          <header class="detail-card__head">
            <h3>模型别名 <span class="head-count">{{ aliases.length }}</span> <UiInfoTip text="给模型起短名，配置路由或群指令切换时可用别名引用。别名在本渠道内唯一。" /></h3>
            <UiButton size="sm" icon="Plus" :disabled="!models.length" @click="addAlias">添加别名</UiButton>
          </header>
          <p v-if="!aliases.length" class="muted">暂无别名。</p>
          <div v-for="(alias, index) in aliases" :key="index" class="alias-row">
            <input :value="String(alias.alias ?? '')" placeholder="短别名（如 fast）" autocomplete="off" spellcheck="false" @input="patchAlias(index, { alias: ($event.target as HTMLInputElement).value })" />
            <UiIcon name="ArrowRight" :size="14" class="alias-row__arrow" />
            <select :value="String(alias.model ?? '')" @change="patchAlias(index, { model: ($event.target as HTMLSelectElement).value })">
              <option value="" disabled>选择目标模型</option>
              <option v-for="name in modelNames" :key="name" :value="name">{{ name }}</option>
            </select>
            <button type="button" class="model-row__remove" title="移除别名" @click="removeAlias(index)"><UiIcon name="X" :size="14" /></button>
          </div>
        </UiCard>

        <UiCard v-show="activeTab === 'all' || activeTab === 'params'" padding="lg" class="detail-card">
          <header class="detail-card__head">
            <h3>渠道级默认参数覆盖 <UiInfoTip text="覆盖全局默认的请求参数；模型级覆盖优先于渠道级。" /></h3>
          </header>
          <ParamsEditor level="provider" :protocol="String(current.protocol ?? '')" :model-value="objectValue(current.parameters)" :metadata="parametersMeta" :style-profiles="styleProfileNames" @update:model-value="patch({ parameters: $event })" />
        </UiCard>

        <UiCard v-show="activeTab === 'all' || activeTab === 'params'" padding="lg" class="detail-card">
          <header class="detail-card__head">
            <h3>生效参数预览与在线探测</h3>
          </header>
          <div class="effective-bar">
            <select v-model="effectiveModel">
              <option value="" disabled>选择要检查的模型</option>
              <option v-for="name in modelNames" :key="name" :value="name">{{ name }}</option>
            </select>
            <UiButton size="sm" :disabled="!effectiveModel || store.dirty.value" :title="store.dirty.value ? '先保存草稿再查看' : ''" @click="loadEffective">计算生效参数</UiButton>
          </div>
          <p v-if="store.dirty.value" class="muted">有未保存修改，需先保存草稿才能计算最新生效参数或发起探测。</p>
          <div v-if="effective" class="effective-table-wrap">
            <table class="effective-table">
              <thead><tr><th>参数</th><th>最终生效值</th><th>生效来源</th></tr></thead>
              <tbody>
                <tr v-for="(parameter, key) in effective.parameters" :key="key">
                  <td>{{ paramLabel(String(key)) }}</td>
                  <td class="mono">{{ formatValue(parameter.value) }}</td>
                  <td><UiTag size="sm" :variant="parameter.source === 'unknown' ? 'warn' : 'info'">{{ PARAM_SOURCE_LABELS[parameter.source] || parameter.source }}</UiTag></td>
                </tr>
              </tbody>
            </table>
          </div>
          <div class="probe-bar">
            <p class="muted">探测会让 Bot 用该模型发起一次真实请求，<strong>可能产生费用</strong>，且不会自动重试。</p>
            <div class="probe-bar__controls">
              <select v-model="probeSource">
                <option value="published">按已发布版本</option>
                <option value="draft">按已保存草稿</option>
              </select>
              <UiButton size="sm" variant="danger" icon="Zap" :disabled="!effectiveModel || store.dirty.value || store.busy.value" @click="probe">探测该模型</UiButton>
            </div>
          </div>
        </UiCard>

        <UiCard v-show="activeTab === 'all' || activeTab === 'connection'" padding="lg" class="detail-card detail-card--danger">
          <header class="detail-card__head">
            <h3>危险操作</h3>
          </header>
          <div class="danger-row">
            <p class="muted">删除后保存时会检查引用依赖；仍被路由、默认渠道或群设置引用时不允许删除。</p>
            <UiButton size="sm" variant="danger" icon="Trash2" @click="removeProvider">删除渠道</UiButton>
          </div>
        </UiCard>
      </div>
    </div>
    <div v-else class="providers-panel__placeholder">
      <UiEmpty icon="Server" title="从左侧选择渠道查看与编辑" />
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
import ParamsEditor from './ParamsEditor.vue'
import * as api from '../../api/llmConfiguration'
import { injectLlmConfigStore } from '../../composables/useLlmConfigStore'
import { toast } from '../../toast'
import { PARAM_LABELS, PARAM_SOURCE_LABELS, PROTOCOL_LABELS, PROTOCOL_RECOMMENDED_PARAMS, PROVIDER_FIELD_LABELS, fieldTemplate, isObject, providerEnvVars, type JsonObject, type JsonValue } from '../../lib/llmConfig'

const store = injectLlmConfigStore()
const L = { id: { hint: '全局唯一，创建后不可修改。只允许字母、数字、_ . -' }, base_url: { hint: '禁止在 URL 里直接写账号密码。', placeholder: 'https://api.example.com/v1' }, api_key_env: { hint: '只填写根目录 .env 里的变量名，不是密钥本身。', placeholder: 'EXAMPLE_API_KEY' }, default_model: { hint: '未指定模型时的兜底选择，必须在模型列表中。' }, proxy: { placeholder: 'http://127.0.0.1:7890' }, fallback_urls: { hint: '主地址失败时依次尝试。' }, headers: { hint: '涉及密钥的值必须写成 ${变量名} 引用。' } }

const providers = computed<JsonObject[]>(() => Array.isArray(store.document.value?.providers) ? store.document.value.providers.filter(isObject) : [])
const selected = ref(0)
const activeTab = ref<'all' | 'connection' | 'models' | 'params'>('all')
const current = computed(() => providers.value[selected.value] || null)
const models = computed<JsonObject[]>(() => current.value && Array.isArray(current.value.models) ? current.value.models.filter(isObject) : [])
const aliases = computed<JsonObject[]>(() => current.value && Array.isArray(current.value.aliases) ? current.value.aliases.filter(isObject) : [])
const modelNames = computed(() => models.value.map(model => String(model.model ?? '')).filter(Boolean))
const parametersMeta = computed(() => store.metadata.value.parameters || {})
const styleProfileNames = computed(() => isObject(store.document.value?.style_profiles) ? Object.keys(store.document.value.style_profiles) : [])
const protocolOptions = computed(() => (store.metadata.value.protocols?.length ? store.metadata.value.protocols : Object.keys(PROTOCOL_LABELS)).map(value => ({ value, label: PROTOCOL_LABELS[value] || value })))
const fingerprintOptions = computed(() => {
  const matched = (store.metadata.value.client_fingerprints || [])
    .filter(profile => profile.protocols.includes(String(current.value?.protocol ?? 'openai')))
    .map(profile => ({ value: profile.id, label: profile.label }))
  return matched.length ? matched : [{ value: 'default', label: 'Default' }]
})
const authOptions = [{ value: 'api_key', label: 'API Key（x-api-key）' }, { value: 'bearer', label: 'Bearer Token' }]
const defaultModelOptions = computed(() => [{ value: '', label: models.value.length ? '（未选择）' : '（先添加模型）' }, ...modelNames.value.map(name => ({ value: name, label: name }))])

const detailTabs = computed(() => [
  { key: 'all' as const, label: '全部视图' },
  { key: 'connection' as const, label: '连接与认证' },
  { key: 'models' as const, label: `模型与别名 (${models.value.length})` },
  { key: 'params' as const, label: '默认参数与探测' },
])

const EMPTY_OBJ: JsonObject = Object.freeze({})
const providersResetGen = ref(0)
let selfProviderCommit = false
watch(() => store.document.value?.providers, () => {
  if (selfProviderCommit) { selfProviderCommit = false; return }
  providersResetGen.value += 1
})
watch(providers, list => { if (selected.value > Math.max(0, list.length - 1)) selected.value = Math.max(0, list.length - 1) })

function protocolLabel(value: JsonValue) { return PROTOCOL_LABELS[String(value)] || String(value ?? '—') }
function modelCount(provider: JsonObject) { return Array.isArray(provider.models) ? provider.models.length : 0 }
function isDefault(provider: JsonObject) { const settings = store.document.value?.settings; return isObject(settings) && isObject(settings.runtime) && settings.runtime.default_provider === provider.id }
function setAsDefaultProvider() {
  if (!current.value?.id) return
  const settings = store.document.value?.settings
  const runtime = isObject(settings) && isObject(settings.runtime) ? settings.runtime : {}
  store.updateSettingsSection('runtime', { ...runtime, default_provider: String(current.value.id) })
  toast(`已将「${current.value.id}」设为全局默认渠道（保存并应用后生效）`)
}
function stringList(value: JsonValue | undefined): string[] { return Array.isArray(value) ? value.map(String) : [] }
function objectValue(value: JsonValue | undefined): JsonObject { return isObject(value) ? value : EMPTY_OBJ }
function overrideCount(model: JsonObject) { return Object.values(objectValue(model.parameters)).filter(value => value !== null && value !== undefined).length }

/** 环境变量配置状态（来自 Bot 心跳上报）：任一明确缺失才算 missing；未检查的变量不算缺失 */
function envState(provider: JsonObject): 'ok' | 'missing' | 'unknown' {
  const env = store.environment.value
  if (!env || !env.available) return 'unknown'
  const vars = providerEnvVars(provider)
  if (!vars.length) return 'unknown'
  const states = vars.map(name => env.variables.find(item => item.name === name)?.configured)
  if (states.some(state => state === false)) return 'missing'
  if (states.every(state => state === true)) return 'ok'
  return 'unknown'
}
const keyEnvState = computed(() => {
  if (!current.value?.api_key_env) return null
  const state = envState(current.value)
  if (state === 'ok') return { kind: 'ok', text: '密钥已配置' }
  if (state === 'missing') return { kind: 'missing', text: 'Bot 环境中未找到该变量' }
  return null
})

function commit(next: JsonObject[]) { selfProviderCommit = true; store.updateSection('providers', next) }
function supportsPackCache(provider: JsonObject) {
  return provider.protocol === 'openai_responses' && (store.metadata.value.client_fingerprints || [])
    .some(profile => profile.id === (provider.client_fingerprint ?? 'default') && profile.supports_pack_cache)
}
function supportsImageGeneration(provider: JsonObject) {
  const params = provider.parameters as JsonObject | undefined
  return provider.protocol === 'openai_responses' && [
    'codex-relay-hosted-tools', 'codex-relay-standalone-search', 'codex-relay-hosted-tools-with-webrun',
  ].includes(String(params?.responses_profile))
}
function supportsHostedSearch(provider: JsonObject) {
  const params = provider.parameters as JsonObject | undefined
  return provider.protocol === 'openai_responses' && params?.responses_profile === 'codex-relay-hosted-tools'
}
function hasResponsesToggles(provider: JsonObject) {
  return supportsPackCache(provider) || supportsImageGeneration(provider) || supportsHostedSearch(provider)
}
function supportsWebRunBudget(provider: JsonObject) {
  const params = provider.parameters as JsonObject | undefined
  return provider.protocol === 'openai_responses' && params?.responses_profile === 'codex-relay-hosted-tools-with-webrun'
}
function hasDeveloperInputPlacement(provider: JsonObject) {
  const params = provider.parameters as JsonObject | undefined
  if (params?.responses_system_prompt_placement === 'developer_input') return true
  const models = Array.isArray(provider.models) ? provider.models : []
  return models.some((model) => {
    const mParams = isObject(model) && isObject(model.parameters) ? model.parameters : undefined
    return mParams?.responses_system_prompt_placement === 'developer_input'
  })
}
function hasInstructionsPlaceholderValue(provider: JsonObject) {
  return typeof provider.responses_instructions_placeholder === 'string' && provider.responses_instructions_placeholder.length > 0
}
function supportsInstructionsPlaceholder(provider: JsonObject) {
  return provider.protocol === 'openai_responses' && (
    hasDeveloperInputPlacement(provider) || hasInstructionsPlaceholderValue(provider)
  )
}
function patch(fields: JsonObject) {
  if (!current.value) return
  const next = { ...current.value, ...fields }
  if (fields.responses_capability_pack_cache === false ||
      (('protocol' in fields || 'client_fingerprint' in fields) && !supportsPackCache(next))) {
    delete next.responses_capability_pack_cache
  }
  if (fields.responses_hosted_search === true ||
      ('protocol' in fields && next.protocol !== 'openai_responses')) {
    delete next.responses_hosted_search
  }
  if (fields.responses_image_generation === true ||
      ('protocol' in fields && next.protocol !== 'openai_responses')) {
    delete next.responses_image_generation
  }
  if (fields.responses_web_run_token_budget === null ||
      ('protocol' in fields && next.protocol !== 'openai_responses')) {
    delete next.responses_web_run_token_budget
  }
  if (('responses_instructions_placeholder' in fields &&
       (fields.responses_instructions_placeholder === null || fields.responses_instructions_placeholder === '')) ||
      ('protocol' in fields && next.protocol !== 'openai_responses')) {
    delete next.responses_instructions_placeholder
  }
  commit(providers.value.map((provider, i) => i === selected.value ? next : provider))
}
function onProtocolChange(protocol: string) {
  if (!current.value) return
  const fields: JsonObject = { protocol }
  const currentFp = String(current.value.client_fingerprint ?? 'default')
  if (currentFp !== 'default') {
    const allowedFps = (store.metadata.value.client_fingerprints || [])
      .filter(profile => profile.protocols.includes(protocol))
      .map(profile => profile.id)
    if (!allowedFps.length || !allowedFps.includes(currentFp)) {
      fields.client_fingerprint = 'default'
    }
  }
  if (store.canEditProviderId(current.value)) {
    const prevProtocol = String(current.value.protocol ?? '')
    const prevRec = PROTOCOL_RECOMMENDED_PARAMS[prevProtocol] || {}
    const nextRec = PROTOCOL_RECOMMENDED_PARAMS[protocol] || {}
    const nextParams: JsonObject = { ...objectValue(current.value.parameters) }
    for (const [k, v] of Object.entries(prevRec)) {
      if (!(k in nextRec) && nextParams[k] === v) delete nextParams[k]
    }
    for (const [k, v] of Object.entries(nextRec)) {
      if (nextParams[k] === null || nextParams[k] === undefined) nextParams[k] = v
    }
    fields.parameters = nextParams
  }
  patch(fields)
}
function hasOtherProviderWithId(id: string): boolean {
  return providers.value.some((p, i) => i !== selected.value && p.id === id)
}
function onIdInput(event: JsonValue) {
  if (!current.value) return
  const id = String(event)
  if (!store.canEditProviderId(current.value) && current.value.id !== id) {
    toast('既有渠道的 ID 不可修改', 'error')
    return
  }
  // 未保存渠道改名时，仅在前后 ID 均不与其他渠道冲突时跟随改写价格行
  const previous = typeof current.value.id === 'string' ? current.value.id : ''
  const pricing = store.document.value?.pricing
  if (
    previous &&
    previous !== id &&
    !hasOtherProviderWithId(previous) &&
    !hasOtherProviderWithId(id) &&
    Array.isArray(pricing) &&
    pricing.some(row => isObject(row) && row.provider_id === previous)
  ) {
    store.updateSection('pricing', pricing.map(row => isObject(row) && row.provider_id === previous ? { ...row, provider_id: id } : row))
  }
  patch({ id })
}
function addProvider() {
  const provider = structuredClone(fieldTemplate('providers'))
  commit([...providers.value, provider])
  selected.value = providers.value.length - 1
}
function removeProvider() {
  if (!current.value) return
  const removed = typeof current.value.id === 'string' ? current.value.id : ''
  const keepSharedPricing = Boolean(removed) && hasOtherProviderWithId(removed)
  const message = keepSharedPricing
    ? `确定删除渠道「${removed}」？检测到同名渠道，将保留关联模型价格。保存时将检查引用依赖。`
    : `确定删除渠道「${removed || '未命名渠道'}」及其模型价格？保存时将检查引用依赖。`
  if (!confirm(message)) return
  const pricing = store.document.value?.pricing
  if (
    removed &&
    !keepSharedPricing &&
    Array.isArray(pricing) &&
    pricing.some(row => isObject(row) && row.provider_id === removed)
  ) {
    store.updateSection('pricing', pricing.filter(row => !isObject(row) || row.provider_id !== removed))
  }
  commit(providers.value.filter((_, i) => i !== selected.value))
  selected.value = Math.max(0, selected.value - 1)
}
function patchModel(index: number, fields: JsonObject) {
  if (!current.value) return
  const next = models.value.map((model, i) => i === index ? { ...model, ...fields } : model)
  patch({ models: next })
}
function addModel() { patch({ models: [...models.value, structuredClone(fieldTemplate('models'))] }) }
function removeModel(index: number) { patch({ models: models.value.filter((_, i) => i !== index) }) }
function onContextInput(index: number, event: Event) {
  const text = (event.target as HTMLInputElement).value
  if (text === '') { patchModel(index, { context_window: null }); return }
  const value = Number(text)
  if (Number.isFinite(value)) patchModel(index, { context_window: value })
}
function patchAlias(index: number, fields: JsonObject) {
  const next = aliases.value.map((alias, i) => i === index ? { ...alias, ...fields } : alias)
  patch({ aliases: next })
}
function addAlias() { patch({ aliases: [...aliases.value, structuredClone(fieldTemplate('aliases'))] }) }
function removeAlias(index: number) { patch({ aliases: aliases.value.filter((_, i) => i !== index) }) }

const effectiveModel = ref('')
const effective = ref<Awaited<ReturnType<typeof api.fetchLlmEffectiveParameters>> | null>(null)
const probeSource = ref('published')
watch(selected, () => { effective.value = null; effectiveModel.value = '' })
watch(current, () => {
  effective.value = null
  if (effectiveModel.value && !modelNames.value.includes(effectiveModel.value)) {
    effectiveModel.value = ''
  }
})
async function loadEffective() {
  if (!current.value?.id || !effectiveModel.value) return
  try { effective.value = await api.fetchLlmEffectiveParameters(String(current.value.id), effectiveModel.value) }
  catch (error: unknown) { toast((error as Error).message, 'error') }
}
function paramLabel(key: string) { return PARAM_LABELS[key]?.label || key }
function formatValue(value: JsonValue) {
  if (value === null || value === undefined) return '—'
  return typeof value === 'object' ? JSON.stringify(value) : String(value)
}
async function probe() {
  if (!current.value?.id || !effectiveModel.value) return
  if (!confirm('探测会通过 Bot 发起一次真实请求，可能产生费用。是否继续？')) return
  const submitted = await store.probe(probeSource.value, String(current.value.id), effectiveModel.value)
  if (submitted) toast('探测任务已提交，到「发布与历史」查看结果')
}

onMounted(() => { if (!store.environment.value) void store.loadEnvironment() })
</script>

<style scoped>
.providers-panel {
  display: grid;
  grid-template-columns: 248px minmax(0, 1fr);
  gap: var(--qq-gap-md);
  align-items: start;
}

.providers-panel__list {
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

.providers-panel__list-head {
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

.providers-panel__mobile-picker {
  display: none;
}

.providers-panel__list-scroll {
  display: flex;
  flex-direction: column;
  gap: 6px;
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding-right: 2px;
}

.provider-item {
  display: grid;
  gap: 4px;
  width: 100%;
  padding: 10px 12px;
  border: 1px solid var(--qq-border-soft);
  border-radius: var(--qq-radius-md);
  background: var(--qq-surface-elevated);
  cursor: pointer;
  font: inherit;
  text-align: left;
  flex-shrink: 0;
  transition: border-color var(--qq-transition-fast), background var(--qq-transition-fast);
}

.provider-item:hover {
  border-color: var(--qq-primary-border);
}

.provider-item__head {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.provider-item__id {
  font-weight: 600;
  font-size: var(--qq-text-sm);
  color: var(--qq-text);
  overflow-wrap: anywhere;
}

.provider-item__meta {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
  color: var(--qq-text-muted);
  font-size: var(--qq-text-xs);
}

.provider-item__warn {
  color: var(--qq-warn);
}

.providers-panel__detail {
  display: flex;
  flex-direction: column;
  gap: var(--qq-gap-sm);
  min-width: 0;
}

.provider-overview-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--qq-gap-sm);
  padding: 10px 14px;
  background: var(--qq-surface);
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-card);
  flex-wrap: wrap;
  flex-shrink: 0;
}

.provider-overview-bar__info {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.provider-overview-bar__title {
  font-size: var(--qq-text-base);
  color: var(--qq-text);
  font-family: var(--qq-font-mono);
}

.provider-overview-bar__tabs {
  display: inline-flex;
  gap: 4px;
  padding: 3px;
  border-radius: var(--qq-radius-md);
  background: var(--qq-surface-elevated);
  border: 1px solid var(--qq-border-soft);
  flex-wrap: wrap;
}

.subtab-btn {
  padding: 5px 10px;
  border: 0;
  border-radius: var(--qq-radius-sm);
  background: transparent;
  color: var(--qq-text-muted);
  font: inherit;
  font-size: var(--qq-text-xs);
  font-weight: 500;
  cursor: pointer;
  transition: all var(--qq-transition-fast);
}

.subtab-btn:hover {
  color: var(--qq-text);
}

.subtab-btn.active {
  background: var(--qq-primary-soft);
  color: var(--qq-primary);
  font-weight: 600;
}

.providers-panel__detail-scroll {
  display: flex;
  flex-direction: column;
  gap: var(--qq-gap-md);
  padding-bottom: var(--qq-gap-md);
}

.providers-panel__placeholder {
  display: grid;
  place-items: center;
  min-height: 320px;
  background: var(--qq-surface);
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-card);
}

.detail-card {
  flex-shrink: 0;
}

.detail-card__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--qq-gap-sm);
  margin-bottom: var(--qq-gap-md);
}

.detail-card__head h3 {
  margin: 0;
  font-size: var(--qq-text-md);
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.toggle-inline {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}

.head-count {
  color: var(--qq-text-quiet);
  font-size: var(--qq-text-sm);
  font-weight: 500;
}

.detail-card--danger {
  border-color: var(--qq-danger-border);
}

.form-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--qq-gap-md);
}

.form-grid__wide {
  grid-column: 1 / -1;
}

.toggle-list {
  display: grid;
  border-top: 1px solid var(--qq-border-soft);
}

.toggle-list :deep(.setting-field--row) {
  padding: 10px 0;
  border-bottom: 1px solid var(--qq-border-soft);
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

.api-key-row {
  display: grid;
  gap: 6px;
}

.api-key-row__meta {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

.env-manage-link {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  color: var(--qq-primary);
  font-size: var(--qq-text-xs);
  font-weight: 500;
  text-decoration: none;
}

.env-manage-link:hover {
  text-decoration: underline;
  color: var(--qq-primary-hover, var(--qq-primary));
}

.env-badge {
  font-size: var(--qq-text-xs);
}

.env-badge--ok { color: var(--qq-success); }
.env-badge--missing { color: var(--qq-danger); }

.muted {
  margin: 0;
  color: var(--qq-text-muted);
  font-size: var(--qq-text-sm);
}

.placeholder-inactive-note {
  margin-top: 6px;
}

.model-row {
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-md);
  padding: 10px 12px;
  display: grid;
  gap: 8px;
  margin-bottom: 8px;
}

.model-row__main {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.model-row__name {
  flex: 1;
  min-width: 180px;
  padding: 7px 10px;
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-md);
  background: var(--qq-bg);
  color: var(--qq-text);
  font: inherit;
  font-size: var(--qq-text-sm);
  font-family: var(--qq-font-mono);
}

.model-row__flag {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  color: var(--qq-text-muted);
  font-size: var(--qq-text-sm);
  white-space: nowrap;
}

.model-row__context {
  width: 150px;
  padding: 7px 10px;
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-md);
  background: var(--qq-bg);
  color: var(--qq-text);
  font: inherit;
  font-size: var(--qq-text-sm);
}

.model-row__remove {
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

.model-row__remove:hover {
  background: var(--qq-danger-soft);
  color: var(--qq-danger);
}

.model-row__params summary {
  cursor: pointer;
  color: var(--qq-text-muted);
  font-size: var(--qq-text-xs);
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.override-count {
  padding: 1px 6px;
  border-radius: var(--qq-radius-full);
  background: var(--qq-primary-soft);
  color: var(--qq-primary);
}

.alias-row {
  display: grid;
  grid-template-columns: minmax(120px, 1fr) auto minmax(160px, 2fr) auto;
  gap: 8px;
  align-items: center;
  margin-bottom: 6px;
}

.alias-row input,
.alias-row select,
.effective-bar select,
.probe-bar select {
  padding: 7px 10px;
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-md);
  background: var(--qq-bg);
  color: var(--qq-text);
  font: inherit;
  font-size: var(--qq-text-sm);
}

.alias-row__arrow {
  color: var(--qq-text-quiet);
}

.effective-bar {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 8px;
}

.effective-table-wrap {
  overflow-x: auto;
  margin: 8px 0 12px;
}

.effective-table {
  width: 100%;
  border-collapse: collapse;
  font-size: var(--qq-text-xs);
}

.effective-table th,
.effective-table td {
  padding: 6px 8px;
  border-bottom: 1px solid var(--qq-border-soft);
  text-align: left;
}

.effective-table th {
  color: var(--qq-text-muted);
  font-weight: 500;
}

.mono {
  font-family: var(--qq-font-mono);
}

.probe-bar {
  border-top: 1px solid var(--qq-border-soft);
  padding-top: var(--qq-gap-sm);
  margin-top: var(--qq-gap-sm);
  display: grid;
  gap: 8px;
}

.probe-bar__controls {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
}

.danger-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--qq-gap-md);
  flex-wrap: wrap;
}

.danger-row .muted { flex: 1; min-width: 220px; }

@media (max-width: 1200px) {
  .providers-panel {
    grid-template-columns: 1fr;
  }
  .providers-panel__list {
    position: static;
    max-height: none;
  }
  .providers-panel__mobile-picker {
    display: block;
  }
  .providers-panel__mobile-picker select {
    width: 100%;
  }
  .providers-panel__list-scroll {
    display: none;
  }
}

@media (max-width: 900px) {
  .form-grid { grid-template-columns: 1fr; }
}

@media (max-width: 600px) {
  .alias-row {
    grid-template-columns: 1fr auto;
  }
  .alias-row__arrow {
    display: none;
  }
  .alias-row select {
    grid-column: 1 / -1;
  }
}
</style>
