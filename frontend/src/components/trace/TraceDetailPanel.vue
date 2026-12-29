<template>
  <section class="detail-panel">
    <div class="detail-head">
      <div class="detail-title">
        <span class="detail-kicker">HTTP CALL</span>
        <strong>{{ detail?.provider_id || '调用详情' }}</strong>
        <code v-if="detail">{{ detail.call_id }}</code>
      </div>
      <UiButton icon="X" size="sm" variant="ghost" title="关闭详情" aria-label="关闭详情" @click="$emit('close')" />
    </div>

    <UiLoading v-if="loading" text="读取原始传输文本..." />
    <template v-else-if="detail">
      <dl class="meta-grid">
        <div><dt>Model</dt><dd>{{ detail.model || '-' }}</dd></div>
        <div><dt>Status</dt><dd>{{ detail.response_status ?? detail.state }}</dd></div>
        <div><dt>Duration</dt><dd>{{ formatDuration(detail.duration_ms) }}</dd></div>
        <div><dt>Wire Bytes<UiInfoTip text="请求字节数 + 线上响应字节数（流式响应按 SSE 原文计）。" /></dt><dd>{{ formatBytes(detail.request_bytes + (detail.response_raw_bytes || detail.response_bytes)) }}</dd></div>
        <div><dt>Agent Loop</dt><dd>{{ (detail.agent_loop_id || '').slice(0, 8) || '-' }}</dd></div>
        <div><dt>HTTP Step</dt><dd>#{{ detail.loop_sequence }}</dd></div>
      </dl>

      <div class="endpoint">
        <UiTag size="sm" variant="accent">{{ detail.method }}</UiTag>
        <code>{{ detail.url }}</code>
      </div>

      <div class="segment" role="tablist" aria-label="传输方向">
        <button type="button" role="tab" :aria-selected="direction === 'request'" :class="{ active: direction === 'request' }" @click="direction = 'request'">Request</button>
        <button type="button" role="tab" :aria-selected="direction === 'response'" :class="{ active: direction === 'response' }" @click="direction = 'response'">Response</button>
      </div>

      <div class="payload-toolbar">
        <div class="segment segment--small" role="tablist" aria-label="内容类型">
          <button type="button" role="tab" :aria-selected="contentKind === 'body'" :class="{ active: contentKind === 'body' }" @click="contentKind = 'body'">JSON</button>
          <button type="button" role="tab" :aria-selected="contentKind === 'headers'" :class="{ active: contentKind === 'headers' }" @click="contentKind = 'headers'">Headers</button>
        </div>
        <div v-if="contentKind === 'body'" class="segment segment--view" role="tablist" aria-label="正文视图">
          <button type="button" role="tab" :aria-selected="bodyView === 'formatted'" :class="{ active: bodyView === 'formatted' }" @click="bodyView = 'formatted'">
            {{ formattedLabel }}
          </button>
          <button type="button" role="tab" :aria-selected="bodyView === 'raw'" :class="{ active: bodyView === 'raw' }" @click="bodyView = 'raw'">
            {{ rawLabel }}
          </button>
        </div>
        <UiInfoTip v-if="contentKind === 'body' && direction === 'response' && detail.stream" text="流式响应的两种视图：「组合 JSON」是客户端把 SSE 事件重建出的完整响应对象，「SSE 原文」是未加工的传输文本。" />
        <div class="payload-actions">
          <UiButton :icon="copied ? 'Check' : 'Copy'" size="sm" variant="ghost" title="复制当前文本" aria-label="复制当前文本" :disabled="!currentText" @click="copyCurrent" />
          <UiButton icon="Download" size="sm" variant="ghost" title="下载当前文本" aria-label="下载当前文本" :disabled="!currentText" @click="downloadCurrent" />
        </div>
      </div>

      <div v-if="isOversizedFormat" class="oversize-bar">
        <span>正文超过 512 KB（{{ formatBytes(rawSourceText.length) }}），默认以原文展示避免主线程卡顿。</span>
        <UiButton size="sm" variant="ghost" @click="forceFormat = true">仍要格式化</UiButton>
      </div>

      <div v-if="blobRefs.length" class="blob-bar">
        <span class="blob-bar__label">媒体附件 ({{ blobRefs.length }})</span>
        <div class="blob-bar__list">
          <UiButton
            v-for="blobRef in blobRefs"
            :key="blobRef.sha256"
            size="sm"
            variant="ghost"
            icon="Download"
            :loading="downloadingBlob === blobRef.sha256"
            @click="downloadTraceBlob(blobRef.sha256)"
          >
            {{ blobRef.sha256.slice(0, 12) }}{{ blobRef.bytes ? ` (${formatBytes(blobRef.bytes)})` : '' }}
          </UiButton>
        </div>
      </div>

      <pre class="payload">{{ currentText || emptyText }}</pre>

      <div v-if="detail.state === 'error'" class="error-detail">
        <strong>{{ detail.error_type || 'Request error' }}</strong>
        <span>{{ detail.error_message }}</span>
      </div>
    </template>
    <UiEmpty v-else icon="MousePointerClick" title="选择一条 HTTP 调用查看原文" />
  </section>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { fetchTraceBlob, type TraceCallDetail } from '../../api/logs'
import UiButton from '../ui/UiButton.vue'
import UiEmpty from '../ui/UiEmpty.vue'
import UiLoading from '../ui/UiLoading.vue'
import UiInfoTip from '../ui/UiInfoTip.vue'
import UiTag from '../ui/UiTag.vue'
import { toast } from '../../toast'

const props = defineProps<{
  detail: TraceCallDetail | null
  loading: boolean
}>()

defineEmits<{ close: [] }>()

const FORMAT_AUTO_LIMIT = 512 * 1024
const direction = ref<'request' | 'response'>('request')
const contentKind = ref<'body' | 'headers'>('body')
const bodyView = ref<'formatted' | 'raw'>('formatted')
const forceFormat = ref(false)
const copied = ref(false)
const downloadingBlob = ref('')
let copyTimer: number | null = null

const BLOB_PLACEHOLDER_RE = /\[qq:blob\s+sha256=([0-9a-f]{64})(?:[^\]]*?\bbytes=(\d+))?[^\]]*\]/gi

const blobRefs = computed(() => {
  if (!props.detail) return []
  const sources = [
    props.detail.request_text || '',
    props.detail.response_text || '',
    props.detail.response_raw_text || '',
  ]
  const seen = new Map<string, { sha256: string; bytes: number | null }>()
  for (const text of sources) {
    BLOB_PLACEHOLDER_RE.lastIndex = 0
    let match: RegExpExecArray | null
    while ((match = BLOB_PLACEHOLDER_RE.exec(text)) !== null) {
      const sha256 = match[1]!.toLowerCase()
      if (!seen.has(sha256)) {
        const bytes = match[2] ? Number(match[2]) : null
        seen.set(sha256, { sha256, bytes: Number.isFinite(bytes) ? bytes : null })
      }
    }
  }
  return [...seen.values()]
})

async function downloadTraceBlob(sha256: string) {
  if (downloadingBlob.value) return
  downloadingBlob.value = sha256
  try {
    const { blob, contentType } = await fetchTraceBlob(sha256)
    const ext = contentType.split('/')[1]?.split(';')[0]?.replace(/[^a-z0-9]/gi, '') || 'bin'
    const url = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = `trace-blob-${sha256.slice(0, 12)}.${ext}`
    link.click()
    window.setTimeout(() => URL.revokeObjectURL(url), 1000)
  } catch (error: unknown) {
    toast((error as Error).message || '附件下载失败', 'error')
  } finally {
    downloadingBlob.value = ''
  }
}

watch(() => props.detail?.call_id, () => {
  direction.value = 'request'
  contentKind.value = 'body'
  bodyView.value = 'formatted'
  forceFormat.value = false
})

watch([direction, contentKind, bodyView], () => {
  forceFormat.value = false
})

function formatJson(value: string): string {
  if (!value) return ''
  try {
    return JSON.stringify(JSON.parse(value), null, 2)
  } catch {
    return value
  }
}

const rawSourceText = computed(() => {
  if (!props.detail) return ''
  if (direction.value === 'request') {
    return contentKind.value === 'headers' ? props.detail.request_headers : props.detail.request_text
  }
  if (contentKind.value === 'headers') return props.detail.response_headers
  if (bodyView.value === 'raw' && props.detail.stream && props.detail.response_raw_text) {
    return props.detail.response_raw_text
  }
  return props.detail.response_text
})

const isOversizedFormat = computed(() => (
  contentKind.value === 'body'
  && bodyView.value === 'formatted'
  && !forceFormat.value
  && rawSourceText.value.length > FORMAT_AUTO_LIMIT
))

const currentText = computed(() => {
  if (!rawSourceText.value) return ''
  if (contentKind.value === 'headers' || bodyView.value === 'raw' || isOversizedFormat.value) {
    return rawSourceText.value
  }
  return formatJson(rawSourceText.value)
})

const formattedLabel = computed(() => direction.value === 'response' && props.detail?.stream
  ? '组合 JSON'
  : '格式化 JSON')

const rawLabel = computed(() => direction.value === 'response' && props.detail?.stream
  ? 'SSE 原文'
  : '传输原文')

const emptyText = computed(() => direction.value === 'response' && props.detail?.state === 'pending'
  ? '响应尚未完成。'
  : '没有可显示的文本。')

function formatBytes(value: number): string {
  if (value < 1024) return `${value} B`
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB`
  return `${(value / 1024 / 1024).toFixed(1)} MB`
}

function formatDuration(value: number | null): string {
  if (value == null) return '-'
  return value < 1000 ? `${value.toFixed(0)} ms` : `${(value / 1000).toFixed(2)} s`
}

function fallbackCopy(text: string): boolean {
  const ta = document.createElement('textarea')
  ta.value = text
  ta.style.position = 'fixed'
  ta.style.opacity = '0'
  document.body.appendChild(ta)
  ta.select()
  const ok = document.execCommand('copy')
  document.body.removeChild(ta)
  return ok
}

async function copyCurrent() {
  if (!currentText.value) return
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(currentText.value)
    } else if (!fallbackCopy(currentText.value)) {
      throw new Error('当前环境不支持剪贴板写入')
    }
    copied.value = true
    if (copyTimer !== null) window.clearTimeout(copyTimer)
    copyTimer = window.setTimeout(() => { copied.value = false; copyTimer = null }, 1500)
    toast('已复制传输文本')
  } catch (error: unknown) {
    toast((error as Error).message || '复制失败', 'error')
  }
}

function downloadCurrent() {
  if (!props.detail || !currentText.value) return
  const blob = new Blob([currentText.value], { type: 'text/plain;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  const suffix = contentKind.value === 'headers' ? 'headers' : `${contentKind.value}-${bodyView.value}`
  link.download = `${props.detail.call_id}-${direction.value}-${suffix}.txt`
  link.click()
  window.setTimeout(() => URL.revokeObjectURL(url), 1000)
}

onBeforeUnmount(() => {
  if (copyTimer !== null) {
    window.clearTimeout(copyTimer)
    copyTimer = null
  }
})
</script>

<style scoped>
.detail-panel {
  min-width: 0;
  min-height: 560px;
  border-left: 1px solid var(--qq-border);
  padding-left: var(--qq-gap-md);
}

.detail-head,
.payload-toolbar,
.endpoint {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--qq-gap-sm);
}

.detail-title {
  display: grid;
  min-width: 0;
  gap: 3px;
}

.detail-title code,
.endpoint code {
  overflow: hidden;
  color: var(--qq-text-muted);
  font-family: var(--qq-font-mono);
  font-size: var(--qq-text-xs);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.detail-kicker,
dt {
  color: var(--qq-text-quiet);
  font-size: var(--qq-text-xs);
  text-transform: uppercase;
}

.meta-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  margin: var(--qq-gap-md) 0;
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-sm);
}

.meta-grid > div {
  min-width: 0;
  padding: 8px 10px;
  border-right: 1px solid var(--qq-border);
}

.meta-grid > div:nth-child(3n) { border-right: 0; }
.meta-grid > div:nth-child(-n + 3) { border-bottom: 1px solid var(--qq-border); }
.meta-grid dd { margin: 3px 0 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }

.endpoint {
  justify-content: flex-start;
  min-width: 0;
  padding: 8px 0;
}

.endpoint code { flex: 1; }

.segment {
  display: inline-grid;
  grid-template-columns: repeat(2, minmax(90px, 1fr));
  margin: var(--qq-gap-sm) 0;
  padding: 2px;
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-sm);
  background: var(--qq-surface-strong);
}

.segment button {
  min-height: 30px;
  border: 0;
  border-radius: 3px;
  background: transparent;
  color: var(--qq-text-muted);
  cursor: pointer;
}

.segment button.active {
  background: var(--qq-surface);
  color: var(--qq-text);
  box-shadow: var(--qq-shadow-sm);
}

.segment--small { grid-template-columns: repeat(2, 76px); }
.segment--small button { min-height: 26px; font-size: var(--qq-text-xs); }
.segment--view { grid-template-columns: repeat(2, minmax(88px, auto)); margin-left: auto; }
.segment--view button { min-height: 26px; padding: 0 9px; font-size: var(--qq-text-xs); }
.payload-actions { display: flex; gap: 2px; }

.oversize-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--qq-gap-sm);
  margin-bottom: var(--qq-gap-xs);
  padding: 6px 10px;
  border-radius: var(--qq-radius-sm);
  background: var(--qq-warn-soft);
  color: var(--qq-warn);
  font-size: var(--qq-text-xs);
}

.blob-bar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--qq-gap-xs) var(--qq-gap-sm);
  margin-bottom: var(--qq-gap-xs);
  padding: 6px 10px;
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-sm);
  background: var(--qq-surface-strong);
  font-size: var(--qq-text-xs);
}

.blob-bar__label {
  color: var(--qq-text-muted);
  font-weight: 600;
}

.blob-bar__list {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}

.payload {
  min-height: 360px;
  max-height: 62vh;
  margin: 0;
  padding: 12px;
  overflow: auto;
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-sm);
  background: var(--qq-surface-strong);
  color: var(--qq-text);
  font-family: var(--qq-font-mono);
  font-size: var(--qq-text-xs);
  line-height: var(--qq-line-mono);
  white-space: pre-wrap;
  word-break: break-word;
}

.error-detail {
  display: grid;
  gap: 4px;
  margin-top: var(--qq-gap-sm);
  padding: 10px 12px;
  border-left: 3px solid var(--qq-danger);
  background: var(--qq-danger-soft);
  color: var(--qq-danger);
}

@media (max-width: 900px) {
  .detail-panel { min-height: 0; padding: var(--qq-gap-md) 0 0; border-top: 1px solid var(--qq-border); border-left: 0; }
  .meta-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .meta-grid > div { border-right: 1px solid var(--qq-border); border-bottom: 1px solid var(--qq-border); }
  .meta-grid > div:nth-child(2n) { border-right: 0; }
  .meta-grid > div:nth-last-child(-n + 2) { border-bottom: 0; }
}
</style>
