<template>
  <div class="stickers-view">
    <UiPageHeader
      title="表情包管理"
      subtitle="浏览公共池与各会话表情库，支持逐张上传、后台自动打标、审核编辑与负库治理"
    >
      <template #actions>
        <UiButton icon="RefreshCw" :loading="loading" :disabled="loading" @click="refreshAll">
          刷新
        </UiButton>
        <UiButton variant="primary" icon="Upload" @click="openUploadModal">
          上传表情
        </UiButton>
      </template>
    </UiPageHeader>

    <div class="view-tabs">
      <button
        type="button"
        class="tab-btn"
        :class="{ active: activeTab === 'library' }"
        @click="switchTab('library')"
      >
        表情库
        <span class="tab-count">{{ total }}</span>
      </button>
      <button
        type="button"
        class="tab-btn"
        :class="{ active: activeTab === 'negatives' }"
        @click="switchTab('negatives')"
      >
        负库拦截
        <span class="tab-count">{{ negativeTotal }}</span>
      </button>
    </div>

    <div class="filter-bar">
      <select v-model="scopeFilter" class="filter-select" aria-label="按作用域筛选" @change="onFilterChange">
        <option value="">全部作用域</option>
        <option value="public">公共池（public）</option>
        <option
          v-for="s in nonPublicScopes"
          :key="s.scope_key"
          :value="s.scope_key"
        >
          {{ formatScopeLabel(s.scope_key) }}（{{ s.total }}）
        </option>
      </select>

      <template v-if="activeTab === 'library'">
        <select v-model="statusFilter" class="filter-select" aria-label="按状态筛选" @change="onFilterChange">
          <option value="">全部状态</option>
          <option value="active">生效中（active）</option>
          <option value="uncertain">待打标 / 待审（uncertain）</option>
          <option value="disabled">已停用（disabled）</option>
        </select>

        <select v-model="animatedFilter" class="filter-select" aria-label="按动静类型筛选" @change="onFilterChange">
          <option value="">全部类型</option>
          <option value="true">仅动图</option>
          <option value="false">仅静图</option>
        </select>

        <div class="search-box">
          <UiIcon name="Search" :size="14" class="search-box__icon" />
          <input
            v-model="searchQuery"
            type="search"
            placeholder="搜索标签 / 描述 / 情绪 / 关键词..."
            @keyup.enter="onFilterChange"
          />
          <UiButton v-if="searchQuery" size="sm" variant="ghost" icon="X" @click="clearSearch" />
          <UiButton size="sm" variant="ghost" @click="onFilterChange">搜索</UiButton>
        </div>
      </template>

      <div class="page-size-box">
        <span>每页</span>
        <select v-model.number="pageSize" class="filter-select filter-select--compact" aria-label="每页数量" @change="onPageSizeChange">
          <option :value="24">24</option>
          <option :value="48">48</option>
          <option :value="96">96</option>
        </select>
      </div>
    </div>

    <div v-if="loadError" class="soft-note soft-note--danger" role="alert">{{ loadError }}</div>

    <!-- 表情库网格（五层防 OOM 架构） -->
    <template v-if="activeTab === 'library'">
      <UiLoading v-if="loading && !items.length" />
      <UiEmpty
        v-else-if="!items.length"
        icon="Smile"
        title="当前筛选条件下没有表情包"
        description="可通过右上角「上传表情」导入，或在群聊中开启自动采集 / 显式收藏。"
      />
      <div v-else class="sticker-grid" data-testid="sticker-grid">
        <article
          v-for="item in items"
          :key="item.id"
          class="sticker-card"
          :class="{
            'sticker-card--disabled': item.status === 'disabled',
            'sticker-card--uncertain': item.status === 'uncertain',
          }"
          @mouseenter="onCardMouseEnter(item)"
          @mouseleave="onCardMouseLeave"
          @click="openDetail(item)"
        >
          <div class="sticker-media">
            <!-- Layer 1 & 4: 网格恒渲染 192x192 静态 WebP 缩略图 -->
            <img
              class="sticker-thumb"
              :src="stickerBlobUrl(item.sha256, 'thumb')"
              width="160"
              height="160"
              loading="lazy"
              decoding="async"
              :alt="item.display_label"
              @error="onBlobImgError"
            />
            <!-- Layer 2: 全局严格单活原动图覆盖层，移出/切页立即销毁释放帧缓冲 -->
            <img
              v-if="item.is_animated && activeOriginalId === item.id"
              class="sticker-orig-overlay"
              :src="stickerBlobUrl(item.sha256, 'original')"
              width="160"
              height="160"
              decoding="async"
              :alt="item.display_label"
              @error="onBlobImgError"
            />
            <span v-if="item.is_animated" class="badge-anim">
              {{ item.file_ext === 'gif' ? 'GIF' : '动图' }} · {{ item.frame_count }}f
            </span>
            <span v-if="item.pinned" class="badge-pin" title="已置顶（免 LRU 淘汰）">
              <UiIcon name="Pin" :size="11" />
            </span>
            <span v-if="item.status !== 'active'" class="badge-status" :class="`badge-status--${item.status}`">
              {{ statusText(item.status) }}
            </span>
          </div>

          <div class="sticker-meta">
            <div class="sticker-label" :title="item.display_label">{{ item.display_label }}</div>
            <div class="sticker-sub">
              <span class="scope-pill">{{ item.scope_key === 'public' ? '公共池' : formatScopeShort(item.scope_key) }}</span>
              <span class="use-count">用 {{ item.use_count }}</span>
            </div>
          </div>
        </article>
      </div>

      <div v-if="total > 0" class="pager">
        <span class="pager-info">第 {{ page }} / {{ totalPages }} 页 · 共 {{ total }} 张</span>
        <div class="pager-actions">
          <UiButton size="sm" variant="ghost" icon="ChevronLeft" :disabled="page <= 1 || loading" @click="goPage(page - 1)">
            上一页
          </UiButton>
          <UiButton size="sm" variant="ghost" icon="ChevronRight" :disabled="page >= totalPages || loading" @click="goPage(page + 1)">
            下一页
          </UiButton>
        </div>
      </div>
    </template>

    <!-- 负库列表 -->
    <template v-else>
      <UiLoading v-if="loading && !negatives.length" />
      <UiEmpty
        v-else-if="!negatives.length"
        icon="ShieldCheck"
        title="当前没有生效中的负库拦截记录"
        description="旁路自动采集判定为非表情包、生活照或命中敏感词的条目会在此保留屏蔽期。"
      />
      <div v-else class="neg-table-wrap">
        <table class="neg-table">
          <thead>
            <tr>
              <th>ID</th>
              <th>作用域</th>
              <th>原因</th>
              <th>类型</th>
              <th>SHA-256 / MediaKey</th>
              <th>过期时间</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="neg in negatives" :key="neg.id">
              <td class="mono">#{{ neg.id }}</td>
              <td>{{ formatScopeLabel(neg.scope_key) }}</td>
              <td><UiTag size="sm" variant="warn">{{ neg.reason || 'non_sticker' }}</UiTag></td>
              <td>{{ neg.is_animated ? '动图' : '静图' }}</td>
              <td class="mono neg-hash" :title="neg.sha256 || neg.media_key">
                {{ neg.sha256 ? neg.sha256.slice(0, 14) + '…' : (neg.media_key ? neg.media_key.slice(0, 20) : '—') }}
              </td>
              <td class="mono">{{ formatTs(neg.expires_at) }}</td>
              <td>
                <UiButton size="sm" variant="danger" icon="Trash2" @click="onDeleteNegative(neg)">
                  移除
                </UiButton>
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <div v-if="negativeTotal > 0" class="pager">
        <span class="pager-info">第 {{ negativePage }} / {{ negativeTotalPages }} 页 · 共 {{ negativeTotal }} 条</span>
        <div class="pager-actions">
          <UiButton size="sm" variant="ghost" icon="ChevronLeft" :disabled="negativePage <= 1 || loading" @click="goNegativePage(negativePage - 1)">
            上一页
          </UiButton>
          <UiButton size="sm" variant="ghost" icon="ChevronRight" :disabled="negativePage >= negativeTotalPages || loading" @click="goNegativePage(negativePage + 1)">
            下一页
          </UiButton>
        </div>
      </div>
    </template>

    <!-- 详情与编辑抽屉 -->
    <div v-if="detailItem" class="drawer-backdrop" @click.self="closeDetail">
      <aside class="detail-drawer" role="dialog" aria-label="表情包详情与编辑">
        <div class="drawer-head">
          <div>
            <h3>{{ detailItem.display_label }}</h3>
            <p class="drawer-sub">
              #{{ detailItem.id }} · {{ formatScopeLabel(detailItem.scope_key) }} · v{{ detailItem.version }}
            </p>
          </div>
          <UiButton size="sm" variant="ghost" icon="X" @click="closeDetail" />
        </div>

        <div class="drawer-body">
          <div class="detail-preview-box">
            <div class="detail-preview-stage">
              <img
                class="detail-preview-img"
                :src="stickerBlobUrl(detailItem.sha256, detailPreviewVariant)"
                decoding="async"
                :alt="detailItem.display_label"
                @error="onBlobImgError"
              />
            </div>
            <div class="preview-switches">
              <button
                type="button"
                class="chip-btn"
                :class="{ active: detailPreviewVariant === 'original' }"
                @click="detailPreviewVariant = 'original'"
              >
                原图（{{ detailItem.file_ext.toUpperCase() }}）
              </button>
              <button
                type="button"
                class="chip-btn"
                :class="{ active: detailPreviewVariant === 'thumb' }"
                @click="detailPreviewVariant = 'thumb'"
              >
                静态缩略图
              </button>
              <button
                type="button"
                class="chip-btn"
                :class="{ active: detailPreviewVariant === vlmPreviewVariantFor(detailItem) }"
                @click="detailPreviewVariant = vlmPreviewVariantFor(detailItem)"
              >
                {{ detailItem.preview_truncated ? 'VLM 首帧预览' : 'VLM 拼图/预览' }}
              </button>
            </div>
            <div class="detail-specs">
              <span>{{ detailItem.width }}×{{ detailItem.height }}</span>
              <span>{{ formatBytes(detailItem.byte_size) }}</span>
              <span>{{ detailItem.is_animated ? `动图 ${detailItem.frame_count} 帧` : '静图' }}</span>
              <span>来源：{{ sourceKindText(detailItem.source_kind) }}</span>
              <span>使用 {{ detailItem.use_count }} 次</span>
              <span v-if="detailItem.preview_truncated" class="spec-warn">超长动图（仅首帧预览）</span>
            </div>
          </div>

          <div v-if="detailConflict" class="soft-note soft-note--danger">
            {{ detailConflict }}
            <UiButton size="sm" variant="ghost" icon="RefreshCw" @click="reloadDetail">重新加载最新版本</UiButton>
          </div>
          <div v-if="detailError" class="soft-note soft-note--danger">{{ detailError }}</div>

          <form class="detail-form" @submit.prevent="saveDetail">
            <label class="form-field">
              <span>表情名称（唯一键，不含 pub: 前缀）</span>
              <input v-model="editForm.label" maxlength="32" required />
            </label>

            <div class="form-row-2">
              <label class="form-field">
                <span>状态</span>
                <select v-model="editForm.status">
                  <option value="active">生效中（active）</option>
                  <option value="uncertain">待审核（uncertain）</option>
                  <option value="disabled">已停用（disabled）</option>
                </select>
              </label>
              <label class="form-field form-field--checkbox">
                <span>置顶保护</span>
                <span class="check-line">
                  <input v-model="editForm.pinned" type="checkbox" />
                  免自动 LRU 淘汰
                </span>
              </label>
            </div>

            <label class="form-field">
              <span>画面描述</span>
              <textarea v-model="editForm.desc" rows="2" maxlength="120" />
            </label>

            <label class="form-field">
              <span>检索标签（逗号或空格分隔，最多 8 项）</span>
              <input v-model="editForm.tagsText" placeholder="无语, 吃瓜, 摊手" />
            </label>

            <label class="form-field">
              <span>核心情绪</span>
              <input v-model="editForm.emotion" maxlength="32" />
            </label>

            <label class="form-field">
              <span>适用场景（use_when）</span>
              <input v-model="editForm.use_when" maxlength="100" />
            </label>

            <label class="form-field">
              <span>避用场景（avoid）</span>
              <input v-model="editForm.avoid" maxlength="100" />
            </label>

            <div class="drawer-actions">
              <UiButton type="submit" variant="primary" icon="Save" :loading="detailSaving">
                保存修改
              </UiButton>
              <UiButton
                v-if="detailItem.scope_key !== 'public' && detailItem.status !== 'disabled'"
                type="button"
                variant="ghost"
                icon="ArrowUpRight"
                :loading="promoting"
                @click="onPromote"
              >
                提升至公共池
              </UiButton>
              <UiButton
                type="button"
                variant="danger"
                icon="Trash2"
                :loading="deleting"
                @click="onDeleteDetail"
              >
                删除
              </UiButton>
            </div>
          </form>
        </div>
      </aside>
    </div>

    <!-- 多文件逐张上传弹窗（Layer 5: 并发 2 + 严格 revokeObjectURL） -->
    <div v-if="uploadModalOpen" class="modal-backdrop" @click.self="closeUploadModal">
      <section class="upload-modal" role="dialog" aria-label="上传表情包">
        <div class="drawer-head">
          <div>
            <h3>上传表情包</h3>
            <p class="drawer-sub">单张 ≤ 5 MiB；多图以并发 2 逐张上传，支持后台异步 VLM 自动打标</p>
          </div>
          <UiButton size="sm" variant="ghost" icon="X" :disabled="uploading" @click="closeUploadModal" />
        </div>

        <div class="upload-body">
          <div class="form-row-2">
            <label class="form-field">
              <span>目标作用域</span>
              <input
                v-model="uploadScope"
                list="sticker-scope-suggestions"
                placeholder="public / 群号 / private:QQ"
                :disabled="uploading"
              />
              <datalist id="sticker-scope-suggestions">
                <option value="public" />
                <option v-for="s in nonPublicScopes" :key="s.scope_key" :value="s.scope_key" />
              </datalist>
            </label>

            <label class="form-field form-field--checkbox">
              <span>后台异步自动打标</span>
              <span class="check-line">
                <input v-model="uploadAutoTag" type="checkbox" :disabled="uploading" />
                入库后交由 Bot 低优 VLM 标注并转 active
              </span>
            </label>
          </div>

          <div v-if="!uploadAutoTag && uploadQueue.length <= 1" class="manual-meta">
            <div class="form-row-2">
              <label class="form-field">
                <span>表情名称（留空自动生成）</span>
                <input v-model="uploadManual.label" maxlength="32" placeholder="如：吃瓜看戏" :disabled="uploading" />
              </label>
              <label class="form-field">
                <span>情绪</span>
                <input v-model="uploadManual.emotion" maxlength="32" placeholder="调侃 / 震惊" :disabled="uploading" />
              </label>
            </div>
            <label class="form-field">
              <span>描述 / 适用场景</span>
              <input v-model="uploadManual.desc" maxlength="100" placeholder="一句话描述画面或文字内容" :disabled="uploading" />
            </label>
            <label class="form-field">
              <span>检索标签（逗号分隔）</span>
              <input v-model="uploadManual.tagsText" placeholder="吃瓜, 看戏" :disabled="uploading" />
            </label>
          </div>

          <div class="file-picker">
            <input
              ref="fileInputRef"
              type="file"
              multiple
              accept="image/png,image/jpeg,image/webp,image/gif"
              :disabled="uploading"
              @change="onFilesSelected"
            />
            <span class="file-picker__hint">支持 PNG / JPEG / WebP / GIF（单张 ≤ 5 MiB）</span>
          </div>

          <div v-if="uploadQueue.length" class="upload-queue">
            <div v-for="entry in uploadQueue" :key="entry.uid" class="upload-row">
              <img :src="entry.previewUrl" class="upload-thumb" width="44" height="44" alt="" />
              <div class="upload-row__info">
                <div class="upload-row__name" :title="entry.file.name">{{ entry.file.name }}</div>
                <div class="upload-row__meta">
                  {{ formatBytes(entry.file.size) }}
                  <span v-if="entry.message"> · {{ entry.message }}</span>
                </div>
              </div>
              <UiTag size="sm" :variant="uploadStatusVariant(entry.state)">
                {{ uploadStatusLabel(entry.state) }}
              </UiTag>
              <UiButton
                v-if="!uploading && entry.state === 'pending'"
                size="sm"
                variant="ghost"
                icon="X"
                @click="removeUploadEntry(entry.uid)"
              />
            </div>
          </div>

          <div class="drawer-actions">
            <UiButton
              variant="primary"
              icon="Upload"
              :loading="uploading"
              :disabled="!pendingUploadCount || uploading"
              @click="startUploadQueue"
            >
              开始上传（{{ pendingUploadCount }}）
            </UiButton>
            <UiButton
              variant="ghost"
              :disabled="uploading || !uploadQueue.length"
              @click="clearUploadQueue"
            >
              清空队列
            </UiButton>
          </div>
        </div>
      </section>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onUnmounted, reactive, ref } from 'vue'
import UiButton from '../components/ui/UiButton.vue'
import UiEmpty from '../components/ui/UiEmpty.vue'
import UiIcon from '../components/ui/UiIcon.vue'
import UiLoading from '../components/ui/UiLoading.vue'
import UiPageHeader from '../components/ui/UiPageHeader.vue'
import UiTag from '../components/ui/UiTag.vue'
import { ApiError } from '../api/index'
import {
  deleteSticker,
  deleteStickerNegative,
  fetchStickerDetail,
  listStickerNegatives,
  listStickers,
  listStickerScopes,
  patchSticker,
  probeAuthSession,
  promoteSticker,
  stickerBlobUrl,
  uploadStickerFile,
  type StickerBlobVariant,
  type StickerItem,
  type StickerNegativeItem,
  type StickerScopeSummary,
  type StickerStatus,
} from '../api/stickers'
import { toast } from '../toast'

const HOVER_DELAY_MS = 250
const AUTH_PROBE_COOLDOWN_MS = 3000
const UPLOAD_CONCURRENCY = 2
const MAX_CLIENT_FILE_BYTES = 5 * 1024 * 1024

const activeTab = ref<'library' | 'negatives'>('library')
const loading = ref(false)
const loadError = ref<string | null>(null)

const scopes = ref<StickerScopeSummary[]>([])
const scopeFilter = ref('')
const statusFilter = ref<StickerStatus | ''>('')
const animatedFilter = ref<'' | 'true' | 'false'>('')
const searchQuery = ref('')

const items = ref<StickerItem[]>([])
const page = ref(1)
const pageSize = ref(48)
const total = ref(0)
const totalPages = ref(1)

const negatives = ref<StickerNegativeItem[]>([])
const negativePage = ref(1)
const negativeTotal = ref(0)
const negativeTotalPages = ref(1)

// Layer 2: 全局严格单活原动图状态 + 单一定时器
const activeOriginalId = ref<number | null>(null)
let hoverTimer: ReturnType<typeof setTimeout> | null = null

// Layer 4: Blob 401 防抖探活
let lastAuthProbeAt = 0
let authProbeInFlight = false

// 详情抽屉状态
const detailItem = ref<StickerItem | null>(null)
const detailPreviewVariant = ref<StickerBlobVariant>('original')
const detailSaving = ref(false)
const promoting = ref(false)
const deleting = ref(false)
const detailError = ref<string | null>(null)
const detailConflict = ref<string | null>(null)
const editForm = reactive({
  label: '',
  desc: '',
  tagsText: '',
  emotion: '',
  use_when: '',
  avoid: '',
  status: 'active' as StickerStatus,
  pinned: false,
})

// Layer 5: 上传队列弹窗状态
interface UploadEntry {
  uid: number
  file: File
  previewUrl: string
  state: 'pending' | 'uploading' | 'done' | 'duplicate' | 'error'
  message: string
}
let nextUploadUid = 1
const uploadModalOpen = ref(false)
const uploading = ref(false)
const uploadScope = ref('public')
const uploadAutoTag = ref(true)
const uploadQueue = ref<UploadEntry[]>([])
const fileInputRef = ref<HTMLInputElement | null>(null)
const uploadManual = reactive({
  label: '',
  desc: '',
  tagsText: '',
  emotion: '',
})

const nonPublicScopes = computed(() =>
  scopes.value.filter(s => s.scope_key !== 'public'),
)

const pendingUploadCount = computed(() =>
  uploadQueue.value.filter(e => e.state === 'pending').length,
)

function isReducedMotion(): boolean {
  if (typeof document !== 'undefined' && document.documentElement?.dataset?.motion === 'reduced') {
    return true
  }
  if (typeof window !== 'undefined' && typeof window.matchMedia === 'function') {
    return window.matchMedia('(prefers-reduced-motion: reduce)').matches
  }
  return false
}

function clearActiveOriginal() {
  if (hoverTimer !== null) {
    clearTimeout(hoverTimer)
    hoverTimer = null
  }
  activeOriginalId.value = null
}

function onCardMouseEnter(item: StickerItem) {
  if (!item.is_animated || detailItem.value || isReducedMotion()) return
  if (hoverTimer !== null) {
    clearTimeout(hoverTimer)
    hoverTimer = null
  }
  hoverTimer = setTimeout(() => {
    hoverTimer = null
    if (!detailItem.value) {
      activeOriginalId.value = item.id
    }
  }, HOVER_DELAY_MS)
}

function onCardMouseLeave() {
  clearActiveOriginal()
}

async function onBlobImgError() {
  const now = Date.now()
  if (authProbeInFlight || now - lastAuthProbeAt < AUTH_PROBE_COOLDOWN_MS) return
  lastAuthProbeAt = now
  authProbeInFlight = true
  try {
    await probeAuthSession()
  } catch {
    // 401 已由 api/index.ts 全局 unauthorizedHandler 接管并跳转登录
  } finally {
    authProbeInFlight = false
  }
}

function formatScopeLabel(scopeKey: string): string {
  if (scopeKey === 'public') return '公共池（public）'
  if (scopeKey.startsWith('private:')) return `私聊 ${scopeKey.slice('private:'.length)}`
  return `群 ${scopeKey}`
}

function formatScopeShort(scopeKey: string): string {
  if (scopeKey.startsWith('private:')) return `私 ${scopeKey.slice('private:'.length)}`
  return scopeKey
}

function statusText(status: StickerStatus): string {
  if (status === 'uncertain') return '待审'
  if (status === 'disabled') return '停用'
  return '生效'
}

function sourceKindText(kind: string): string {
  const map: Record<string, string> = {
    auto: '旁路自动采集',
    tool: '对话显式收藏',
    admin_upload: '后台上传',
    promoted: '提升至公共池',
  }
  return map[kind] || kind
}

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KiB`
  return `${(bytes / (1024 * 1024)).toFixed(2)} MiB`
}

function formatTs(ts: number): string {
  if (!ts) return '—'
  const d = new Date(ts * 1000)
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')} ${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`
}

function vlmPreviewVariantFor(item: StickerItem): StickerBlobVariant {
  return item.preview_truncated ? 'vlm_preview_first' : 'vlm_preview'
}

async function loadScopes() {
  try {
    const res = await listStickerScopes()
    scopes.value = res.scopes || []
  } catch {
    // 作用域统计失败不阻断主列表
  }
}

async function loadLibrary() {
  clearActiveOriginal()
  loading.value = true
  loadError.value = null
  try {
    const res = await listStickers({
      scope_key: scopeFilter.value || undefined,
      status: statusFilter.value || undefined,
      is_animated:
        animatedFilter.value === 'true'
          ? true
          : animatedFilter.value === 'false'
            ? false
            : null,
      q: searchQuery.value,
      page: page.value,
      page_size: pageSize.value,
    })
    items.value = res.items || []
    total.value = res.total || 0
    totalPages.value = res.total_pages || 1
  } catch (err: unknown) {
    loadError.value = (err as Error).message
  } finally {
    loading.value = false
  }
}

async function loadNegatives() {
  clearActiveOriginal()
  loading.value = true
  loadError.value = null
  try {
    const res = await listStickerNegatives({
      scope_key: scopeFilter.value || undefined,
      page: negativePage.value,
      page_size: pageSize.value,
    })
    negatives.value = res.items || []
    negativeTotal.value = res.total || 0
    negativeTotalPages.value = res.total_pages || 1
  } catch (err: unknown) {
    loadError.value = (err as Error).message
  } finally {
    loading.value = false
  }
}

async function refreshAll() {
  await loadScopes()
  if (activeTab.value === 'library') {
    await loadLibrary()
  } else {
    await loadNegatives()
  }
}

function switchTab(tab: 'library' | 'negatives') {
  if (activeTab.value === tab) return
  activeTab.value = tab
  clearActiveOriginal()
  if (tab === 'library') {
    void loadLibrary()
  } else {
    void loadNegatives()
  }
}

function onFilterChange() {
  page.value = 1
  negativePage.value = 1
  if (activeTab.value === 'library') {
    void loadLibrary()
  } else {
    void loadNegatives()
  }
}

function onPageSizeChange() {
  onFilterChange()
}

function clearSearch() {
  searchQuery.value = ''
  onFilterChange()
}

function goPage(next: number) {
  if (next < 1 || next > totalPages.value) return
  page.value = next
  void loadLibrary()
}

function goNegativePage(next: number) {
  if (next < 1 || next > negativeTotalPages.value) return
  negativePage.value = next
  void loadNegatives()
}

function populateEditForm(item: StickerItem) {
  editForm.label = item.label
  editForm.desc = item.desc
  editForm.tagsText = item.tags.join(', ')
  editForm.emotion = item.emotion
  editForm.use_when = item.use_when
  editForm.avoid = item.avoid
  editForm.status = item.status
  editForm.pinned = item.pinned
}

function openDetail(item: StickerItem) {
  clearActiveOriginal()
  detailItem.value = item
  detailPreviewVariant.value = isReducedMotion() ? 'thumb' : 'original'
  detailError.value = null
  detailConflict.value = null
  populateEditForm(item)
}

function closeDetail() {
  detailItem.value = null
  detailError.value = null
  detailConflict.value = null
}

async function reloadDetail() {
  if (!detailItem.value) return
  try {
    const res = await fetchStickerDetail(detailItem.value.id)
    detailItem.value = res.sticker
    populateEditForm(res.sticker)
    detailConflict.value = null
    detailError.value = null
  } catch (err: unknown) {
    detailError.value = (err as Error).message
  }
}

function parseTagsInput(raw: string): string[] {
  return raw
    .split(/[,，、\s]+/)
    .map(s => s.trim())
    .filter(Boolean)
}

async function saveDetail() {
  if (!detailItem.value) return
  detailSaving.value = true
  detailError.value = null
  detailConflict.value = null
  try {
    const res = await patchSticker(detailItem.value.id, {
      version: detailItem.value.version,
      label: editForm.label.trim(),
      desc: editForm.desc.trim(),
      tags: parseTagsInput(editForm.tagsText),
      emotion: editForm.emotion.trim(),
      use_when: editForm.use_when.trim(),
      avoid: editForm.avoid.trim(),
      status: editForm.status,
      pinned: editForm.pinned,
    })
    detailItem.value = res.sticker
    populateEditForm(res.sticker)
    toast('已保存表情元数据')
    await refreshAll()
  } catch (err: unknown) {
    if (err instanceof ApiError && err.status === 409) {
      detailConflict.value = err.message
    } else {
      detailError.value = (err as Error).message
    }
  } finally {
    detailSaving.value = false
  }
}

async function onPromote() {
  if (!detailItem.value) return
  const custom = prompt(
    `将「${detailItem.value.label}」提升至全局公共池（pub: 前缀）。\n留空沿用原标签，或输入新的公共池标签：`,
    detailItem.value.label,
  )
  if (custom === null) return
  promoting.value = true
  detailError.value = null
  try {
    const res = await promoteSticker(detailItem.value.id, custom.trim() || undefined)
    toast(`已提升至公共池：${res.sticker.display_label}`)
    await refreshAll()
  } catch (err: unknown) {
    detailError.value = (err as Error).message
    toast(detailError.value, 'error')
  } finally {
    promoting.value = false
  }
}

async function onDeleteDetail() {
  if (!detailItem.value) return
  if (!confirm(`确定删除表情「${detailItem.value.display_label}」？物理文件将在无其他引用时自动回收。`)) {
    return
  }
  deleting.value = true
  try {
    await deleteSticker(detailItem.value.id)
    toast('已删除表情')
    closeDetail()
    await refreshAll()
  } catch (err: unknown) {
    detailError.value = (err as Error).message
  } finally {
    deleting.value = false
  }
}

async function onDeleteNegative(neg: StickerNegativeItem) {
  if (!confirm(`移除负库记录 #${neg.id}？移除后旁路采集可重新评估该图。`)) return
  try {
    await deleteStickerNegative(neg.id)
    toast('已移除负库记录')
    await loadNegatives()
  } catch (err: unknown) {
    toast((err as Error).message, 'error')
  }
}

// ── Layer 5: 上传队列与严格 ObjectURL 回收 ───────────────────────────────────

function revokeEntry(entry: UploadEntry) {
  if (entry.previewUrl) {
    URL.revokeObjectURL(entry.previewUrl)
    entry.previewUrl = ''
  }
}

function clearUploadQueue() {
  for (const entry of uploadQueue.value) {
    revokeEntry(entry)
  }
  uploadQueue.value = []
  if (fileInputRef.value) fileInputRef.value.value = ''
}

function openUploadModal() {
  clearActiveOriginal()
  uploadScope.value = scopeFilter.value || 'public'
  uploadModalOpen.value = true
}

function closeUploadModal() {
  if (uploading.value) return
  clearUploadQueue()
  uploadModalOpen.value = false
}

function onFilesSelected(event: Event) {
  const input = event.target as HTMLInputElement
  const files = Array.from(input.files || [])
  for (const file of files) {
    const previewUrl = URL.createObjectURL(file)
    if (file.size > MAX_CLIENT_FILE_BYTES) {
      uploadQueue.value.push({
        uid: nextUploadUid++,
        file,
        previewUrl,
        state: 'error',
        message: '超过 5 MiB 上限',
      })
    } else {
      uploadQueue.value.push({
        uid: nextUploadUid++,
        file,
        previewUrl,
        state: 'pending',
        message: '',
      })
    }
  }
  input.value = ''
}

function removeUploadEntry(uid: number) {
  const idx = uploadQueue.value.findIndex(e => e.uid === uid)
  if (idx < 0) return
  const [removed] = uploadQueue.value.splice(idx, 1)
  if (removed) revokeEntry(removed)
}

function uploadStatusLabel(state: UploadEntry['state']): string {
  const map: Record<UploadEntry['state'], string> = {
    pending: '待上传',
    uploading: '上传中',
    done: '已入库',
    duplicate: '已存在',
    error: '失败',
  }
  return map[state]
}

function uploadStatusVariant(state: UploadEntry['state']): 'info' | 'success' | 'warn' | 'danger' {
  if (state === 'done') return 'success'
  if (state === 'duplicate') return 'warn'
  if (state === 'error') return 'danger'
  return 'info'
}

async function startUploadQueue() {
  const scope = uploadScope.value.trim() || 'public'
  const targets = uploadQueue.value.filter(e => e.state === 'pending')
  if (!targets.length) return

  uploading.value = true
  let cursor = 0
  let createdCount = 0

  async function worker() {
    while (cursor < targets.length) {
      const entry = targets[cursor++]
      if (!entry) break
      entry.state = 'uploading'
      entry.message = ''
      try {
        const useManual = !uploadAutoTag.value && targets.length === 1
        const res = await uploadStickerFile({
          file: entry.file,
          scope_key: scope,
          auto_tag: uploadAutoTag.value,
          label: useManual ? uploadManual.label.trim() || undefined : undefined,
          desc: useManual ? uploadManual.desc.trim() || undefined : undefined,
          tags: useManual ? parseTagsInput(uploadManual.tagsText) : undefined,
          emotion: useManual ? uploadManual.emotion.trim() || undefined : undefined,
        })
        entry.state = 'done'
        createdCount++
        if (res.preview_truncated) {
          entry.message = '超长动图，已跳过自动打标，请手动编辑'
        } else if (res.auto_tag_queued) {
          entry.message = `已入库（${res.sticker?.label || ''}），已提交后台打标`
        } else {
          entry.message = `已入库（${res.sticker?.label || ''}）`
        }
      } catch (err: unknown) {
        if (err instanceof ApiError && err.status === 409) {
          entry.state = 'duplicate'
          entry.message = err.message
        } else {
          entry.state = 'error'
          entry.message = (err as Error).message
        }
      }
    }
  }

  const workers = Array.from(
    { length: Math.min(UPLOAD_CONCURRENCY, targets.length) },
    () => worker(),
  )
  await Promise.all(workers)
  uploading.value = false
  if (createdCount > 0) {
    toast(`成功入库 ${createdCount} 张表情`)
    await refreshAll()
  }
}

onUnmounted(() => {
  clearActiveOriginal()
  clearUploadQueue()
})

void Promise.all([loadScopes(), loadLibrary(), loadNegatives().then(() => undefined).catch(() => undefined)])
</script>

<style scoped>
.stickers-view {
  display: flex;
  flex-direction: column;
  gap: var(--qq-gap-md);
}

.view-tabs {
  display: flex;
  gap: 8px;
  border-bottom: 1px solid var(--qq-border);
  padding-bottom: 8px;
}

.tab-btn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 6px 14px;
  border: 1px solid transparent;
  border-radius: var(--qq-radius-md);
  background: transparent;
  color: var(--qq-text-muted);
  font: inherit;
  font-size: var(--qq-text-sm);
  font-weight: 500;
  cursor: pointer;
}

.tab-btn.active {
  background: var(--qq-primary-soft);
  border-color: var(--qq-primary-border);
  color: var(--qq-primary-ink);
}

.tab-count {
  font-size: var(--qq-text-xs);
  opacity: 0.85;
  font-variant-numeric: tabular-nums;
}

.filter-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.filter-select {
  padding: 7px 10px;
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-md);
  background: var(--qq-surface);
  color: var(--qq-text);
  font: inherit;
  font-size: var(--qq-text-sm);
}

.filter-select--compact {
  padding: 5px 8px;
}

.search-box {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex: 1 1 240px;
  min-width: 200px;
  max-width: 420px;
  padding: 3px 6px 3px 10px;
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-md);
  background: var(--qq-surface);
}

.search-box__icon {
  color: var(--qq-text-muted);
  flex-shrink: 0;
}

.search-box input {
  flex: 1;
  min-width: 0;
  border: none;
  background: transparent;
  color: var(--qq-text);
  font: inherit;
  font-size: var(--qq-text-sm);
  outline: none;
}

.page-size-box {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  margin-left: auto;
  font-size: var(--qq-text-sm);
  color: var(--qq-text-muted);
}

.sticker-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(168px, 1fr));
  gap: 12px;
}

/* Layer 4: content-visibility 卸载视口外卡片渲染 */
.sticker-card {
  display: flex;
  flex-direction: column;
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-card);
  background: var(--qq-surface);
  overflow: hidden;
  cursor: pointer;
  content-visibility: auto;
  contain-intrinsic-size: 160px 216px;
  transition: transform 0.14s ease-out, box-shadow 0.14s ease-out, border-color 0.14s ease-out;
}

.sticker-card:hover {
  transform: translateY(-2px);
  border-color: var(--qq-primary-border);
  box-shadow: var(--qq-shadow-card-hover);
}

.sticker-card--disabled {
  opacity: 0.62;
}

.sticker-card--uncertain {
  border-style: dashed;
}

.sticker-media {
  position: relative;
  width: 100%;
  aspect-ratio: 1 / 1;
  background: var(--qq-surface-elevated);
  display: flex;
  align-items: center;
  justify-content: center;
  overflow: hidden;
}

.sticker-thumb,
.sticker-orig-overlay {
  width: 100%;
  height: 100%;
  object-fit: contain;
  display: block;
}

.sticker-orig-overlay {
  position: absolute;
  inset: 0;
  background: var(--qq-surface-elevated);
}

.badge-anim {
  position: absolute;
  top: 6px;
  left: 6px;
  padding: 2px 6px;
  border-radius: 4px;
  background: rgba(15, 23, 42, 0.72);
  color: #fff;
  font-size: 10px;
  font-weight: 600;
  letter-spacing: 0.02em;
}

.badge-pin {
  position: absolute;
  top: 6px;
  right: 6px;
  width: 20px;
  height: 20px;
  border-radius: 50%;
  background: var(--qq-accent);
  color: #fff;
  display: inline-flex;
  align-items: center;
  justify-content: center;
}

.badge-status {
  position: absolute;
  bottom: 6px;
  right: 6px;
  padding: 2px 6px;
  border-radius: 4px;
  font-size: 10px;
  font-weight: 600;
}

.badge-status--uncertain {
  background: var(--qq-warn-soft);
  color: var(--qq-warn);
}

.badge-status--disabled {
  background: var(--qq-danger-soft);
  color: var(--qq-danger-ink);
}

.sticker-meta {
  padding: 8px 10px;
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.sticker-label {
  font-size: var(--qq-text-sm);
  font-weight: 600;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.sticker-sub {
  display: flex;
  justify-content: space-between;
  align-items: center;
  font-size: var(--qq-text-xs);
  color: var(--qq-text-muted);
}

.scope-pill {
  max-width: 100px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.use-count {
  font-variant-numeric: tabular-nums;
}

.pager {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding-top: 8px;
  border-top: 1px solid var(--qq-border-soft);
}

.pager-info {
  font-size: var(--qq-text-sm);
  color: var(--qq-text-muted);
  font-variant-numeric: tabular-nums;
}

.pager-actions {
  display: flex;
  gap: 8px;
}

.neg-table-wrap {
  overflow-x: auto;
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-card);
  background: var(--qq-surface);
}

.neg-table {
  width: 100%;
  border-collapse: collapse;
  font-size: var(--qq-text-sm);
}

.neg-table th,
.neg-table td {
  padding: 10px 12px;
  text-align: left;
  border-bottom: 1px solid var(--qq-border-soft);
}

.neg-table th {
  font-size: var(--qq-text-xs);
  color: var(--qq-text-muted);
  background: var(--qq-surface-elevated);
}

.neg-hash {
  font-size: var(--qq-text-xs);
  color: var(--qq-text-muted);
}

.mono {
  font-family: var(--qq-font-mono);
}

.drawer-backdrop,
.modal-backdrop {
  position: fixed;
  inset: 0;
  z-index: 60;
  background: var(--qq-overlay);
  display: flex;
  justify-content: flex-end;
}

.modal-backdrop {
  justify-content: center;
  align-items: center;
  padding: 16px;
}

.detail-drawer {
  width: min(480px, 100vw);
  height: 100%;
  background: var(--qq-surface);
  border-left: 1px solid var(--qq-border);
  display: flex;
  flex-direction: column;
  box-shadow: var(--qq-shadow-lg);
}

.upload-modal {
  width: min(620px, 100%);
  max-height: 88vh;
  background: var(--qq-surface);
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-xl);
  display: flex;
  flex-direction: column;
  box-shadow: var(--qq-shadow-lg);
}

.drawer-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  padding: 16px 20px;
  border-bottom: 1px solid var(--qq-border);
}

.drawer-head h3 {
  margin: 0;
  font-size: var(--qq-text-md);
}

.drawer-sub {
  margin: 4px 0 0;
  font-size: var(--qq-text-xs);
  color: var(--qq-text-muted);
}

.drawer-body,
.upload-body {
  padding: 16px 20px;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.detail-preview-box {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 12px;
  border-radius: var(--qq-radius-card);
  background: var(--qq-surface-elevated);
  border: 1px solid var(--qq-border-soft);
}

.detail-preview-stage {
  display: flex;
  align-items: center;
  justify-content: center;
  min-height: 180px;
  max-height: 280px;
}

.detail-preview-img {
  max-width: 100%;
  max-height: 260px;
  object-fit: contain;
}

.preview-switches {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.chip-btn {
  padding: 4px 10px;
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-full);
  background: var(--qq-surface);
  color: var(--qq-text-muted);
  font: inherit;
  font-size: var(--qq-text-xs);
  cursor: pointer;
}

.chip-btn.active {
  background: var(--qq-primary-soft);
  border-color: var(--qq-primary-border);
  color: var(--qq-primary-ink);
}

.detail-specs {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 12px;
  font-size: var(--qq-text-xs);
  color: var(--qq-text-muted);
}

.spec-warn {
  color: var(--qq-warn);
  font-weight: 600;
}

.detail-form {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.form-row-2 {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
}

.form-field {
  display: flex;
  flex-direction: column;
  gap: 5px;
  font-size: var(--qq-text-xs);
  color: var(--qq-text-muted);
}

.form-field input,
.form-field select,
.form-field textarea {
  padding: 7px 10px;
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-md);
  background: var(--qq-bg);
  color: var(--qq-text);
  font: inherit;
  font-size: var(--qq-text-sm);
}

.form-field--checkbox .check-line {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  color: var(--qq-text);
  font-size: var(--qq-text-sm);
  padding-top: 6px;
}

.manual-meta {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 12px;
  border-radius: var(--qq-radius-card);
  background: var(--qq-surface-elevated);
}

.file-picker {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 12px;
  border: 1px dashed var(--qq-border-strong);
  border-radius: var(--qq-radius-card);
}

.file-picker__hint {
  font-size: var(--qq-text-xs);
  color: var(--qq-text-muted);
}

.upload-queue {
  display: flex;
  flex-direction: column;
  gap: 8px;
  max-height: 260px;
  overflow-y: auto;
}

.upload-row {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 6px 8px;
  border: 1px solid var(--qq-border-soft);
  border-radius: var(--qq-radius-md);
  background: var(--qq-surface-elevated);
}

.upload-thumb {
  width: 44px;
  height: 44px;
  object-fit: contain;
  border-radius: 4px;
  background: var(--qq-surface);
  flex-shrink: 0;
}

.upload-row__info {
  flex: 1;
  min-width: 0;
}

.upload-row__name {
  font-size: var(--qq-text-sm);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.upload-row__meta {
  font-size: var(--qq-text-xs);
  color: var(--qq-text-muted);
}

.drawer-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  padding-top: 6px;
}

@media (max-width: 640px) {
  .form-row-2 {
    grid-template-columns: 1fr;
  }
}
</style>
