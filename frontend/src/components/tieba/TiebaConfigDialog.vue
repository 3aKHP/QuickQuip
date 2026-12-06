<template>
  <Teleport to="body">
    <div class="config-overlay" @click.self="close">
      <UiCard
        ref="card"
        class="config-card"
        padding="lg"
        shadow="lg"
        role="dialog"
        aria-modal="true"
        :aria-labelledby="titleId"
        @keydown="handleKeydown"
      >
        <header class="config-header">
          <h3 :id="titleId">贴吧配置</h3>
          <button
            ref="closeButton"
            type="button"
            class="config-close"
            aria-label="关闭贴吧配置"
            :disabled="saving"
            @click="close"
          ><UiIcon name="X" :size="18" /></button>
        </header>

        <UiLoading v-if="loading" />
        <form v-else-if="form" @submit.prevent="save">
          <div class="config-source">
            <span>配置来源</span>
            <UiTag :variant="source === 'env_fallback' ? 'warn' : 'info'">
              {{ source === 'env_fallback' ? '.env 兼容回退' : configPath }}
            </UiTag>
          </div>
          <p v-if="source === 'env_fallback'" class="config-hint">
            保存会创建 {{ configPath }}，贴吧随后从该文件读取配置。
          </p>

          <fieldset class="config-fields" :disabled="saving">
            <div class="config-toggle">
              <span>启用贴吧</span>
              <UiToggle v-model="form.enabled" aria-label="启用贴吧" :disabled="saving" />
            </div>
            <label class="config-field config-wide">
              <span>贴吧名称（每行一个）</span>
              <textarea v-model="forumInput" rows="3" />
            </label>
            <label v-for="field in numberFields" :key="field.key" class="config-field">
              <span>{{ field.label }}</span>
              <input
                v-model.number="form[field.key]"
                type="number"
                :min="field.min"
                :max="field.max"
                step="1"
                required
              />
            </label>
            <div class="config-toggle">
              <span>优先选择带图帖</span>
              <UiToggle
                v-model="form.prefer_image_threads"
                aria-label="优先选择带图帖"
                :disabled="saving"
              />
            </div>
            <div class="config-toggle">
              <span>浏览器无头模式</span>
              <UiToggle
                v-model="form.browser_headless"
                aria-label="浏览器无头模式"
                :disabled="saving"
              />
            </div>
            <div class="config-field">
              <div class="config-label">
                <label :for="channelId">浏览器通道</label>
                <UiInfoTip text="留空时使用内置 Chromium。" />
              </div>
              <input :id="channelId" v-model="form.browser_channel" type="text" />
            </div>
          </fieldset>

          <p v-if="error" class="config-error" role="alert">{{ error }}</p>
          <footer class="config-actions">
            <UiButton :disabled="saving" @click="close">取消</UiButton>
            <UiButton type="submit" variant="primary" :loading="saving">保存</UiButton>
          </footer>
        </form>
        <template v-else>
          <p class="config-error" role="alert">{{ error }}</p>
          <UiButton icon="RefreshCw" @click="load">重试</UiButton>
        </template>
      </UiCard>
    </div>
  </Teleport>
</template>

<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, useId } from 'vue'
import { fetchTiebaConfig, updateTiebaConfig } from '../../api/tieba'
import type { TiebaConfig, TiebaConfigUpdate } from '../../api/tieba'
import { toast } from '../../toast'
import UiButton from '../ui/UiButton.vue'
import UiCard from '../ui/UiCard.vue'
import UiIcon from '../ui/UiIcon.vue'
import UiInfoTip from '../ui/UiInfoTip.vue'
import UiLoading from '../ui/UiLoading.vue'
import UiTag from '../ui/UiTag.vue'
import UiToggle from '../ui/UiToggle.vue'

const emit = defineEmits<{ saved: []; close: [] }>()
const titleId = useId()
const channelId = useId()
const card = ref<InstanceType<typeof UiCard> | null>(null)
const closeButton = ref<HTMLButtonElement | null>(null)
const previousFocus = document.activeElement
const form = ref<TiebaConfigUpdate | null>(null)
const source = ref<TiebaConfig['source']>()
const configPath = ref('')
const forumInput = ref('')
const loading = ref(true)
const saving = ref(false)
const error = ref('')

const numberFields = [
  { key: 'sync_interval_seconds', label: '自动同步间隔（秒）', min: 60, max: 86400 },
  { key: 'max_pool_size', label: '每吧帖子池上限', min: 20, max: 5000 },
  { key: 'detail_fetch_limit', label: '每吧每次同步抓取详情上限', min: 1, max: 200 },
  { key: 'recent_sent_limit', label: '每吧近期已发记录保留条数', min: 1, max: 1000 },
  { key: 'random_avoid_recent', label: '随机抽帖回避条数（0 关闭）', min: 0, max: 1000 },
] as const

async function load() {
  loading.value = true
  error.value = ''
  try {
    const { source: configSource, config_path, ...settings } = await fetchTiebaConfig()
    source.value = configSource
    configPath.value = config_path
    form.value = settings
    forumInput.value = settings.forum_keywords.map(word => word + '吧').join('\n')
  } catch (err: unknown) {
    error.value = err instanceof Error ? err.message : '读取贴吧配置失败'
  } finally {
    loading.value = false
  }
}

function close() {
  if (!saving.value) emit('close')
}

function handleKeydown(event: KeyboardEvent) {
  if (event.key === 'Escape') {
    event.preventDefault()
    close()
  }
  if (event.key !== 'Tab') return
  const focusable = card.value?.$el.querySelectorAll(
    'button:enabled, input:enabled, textarea:enabled, [tabindex="0"]',
  ) as NodeListOf<HTMLElement> | undefined
  const first = focusable?.[0]
  const last = focusable?.[focusable.length - 1]
  if (event.shiftKey && first && document.activeElement === first) {
    event.preventDefault()
    last?.focus()
  } else if (!event.shiftKey && last && document.activeElement === last) {
    event.preventDefault()
    first?.focus()
  }
}

onMounted(() => {
  closeButton.value?.focus()
  void load()
})
onBeforeUnmount(() => {
  if (previousFocus instanceof HTMLElement) previousFocus.focus()
})

async function save() {
  if (!form.value || saving.value) return
  error.value = ''
  const forumKeywords = forumInput.value.split('\n').map(word => word.trim()).filter(Boolean)
  if (forumKeywords.some(word => {
    const keyword = word.length > 1 && word.endsWith('吧') ? word.slice(0, -1).trim() : word
    return !/^[^\s/\\:]{1,32}$/u.test(keyword)
  })) {
    error.value = '贴吧名称须为 1 到 32 个字符，且不能含空白、斜杠或冒号'
    return
  }
  const channel = form.value.browser_channel.trim()
  if ([...channel].length > 64 || /\p{Cc}/u.test(form.value.browser_channel)) {
    error.value = '浏览器通道最多 64 个字符，且不能含控制字符'
    return
  }

  saving.value = true
  try {
    await updateTiebaConfig({
      ...form.value,
      forum_keywords: forumKeywords,
      browser_channel: channel,
    })
    toast('贴吧配置已保存')
    emit('saved')
    emit('close')
  } catch (err: unknown) {
    error.value = err instanceof Error ? err.message : '保存贴吧配置失败'
  } finally {
    saving.value = false
  }
}
</script>

<style scoped>
.config-overlay {
  position: fixed;
  inset: 0;
  z-index: var(--qq-z-modal);
  display: grid;
  place-items: center;
  padding: var(--qq-gap-lg);
  background: var(--qq-overlay-strong);
}

.config-card {
  width: min(640px, 100%);
  max-height: calc(100dvh - 2 * var(--qq-gap-lg));
  overflow-y: auto;
  overscroll-behavior: contain;
}

.config-header,
.config-source,
.config-toggle,
.config-label,
.config-actions {
  display: flex;
  align-items: center;
  gap: var(--qq-gap-sm);
}

.config-header {
  justify-content: space-between;
  margin-bottom: var(--qq-gap-md);
}

.config-header h3 {
  margin: 0;
  font-size: var(--qq-text-lg);
}

.config-close {
  display: inline-flex;
  padding: 4px;
  border: 0;
  border-radius: var(--qq-radius-sm);
  background: transparent;
  color: var(--qq-text-muted);
  cursor: pointer;
}

.config-close:hover:enabled {
  background: var(--qq-surface-elevated);
  color: var(--qq-text);
}

.config-source,
.config-hint {
  color: var(--qq-text-muted);
  font-size: var(--qq-text-sm);
}

.config-fields {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--qq-gap-md);
  min-width: 0;
  padding: 0;
  border: 0;
  margin: var(--qq-gap-lg) 0;
  font-size: var(--qq-text-sm);
}

.config-field {
  display: grid;
  align-content: start;
  gap: var(--qq-gap-xs);
}

.config-wide {
  grid-column: 1 / -1;
}

.config-field :is(input, textarea) {
  width: 100%;
  padding: 8px 10px;
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-sm);
  background: var(--qq-surface-strong);
  color: var(--qq-text);
  font: inherit;
}

.config-field textarea {
  resize: vertical;
}

.config-error {
  color: var(--qq-danger);
  overflow-wrap: anywhere;
}

.config-actions {
  justify-content: flex-end;
}

@media (max-width: 520px) {
  .config-fields {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
