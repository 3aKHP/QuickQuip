<template>
  <div class="members-view">
    <UiPageHeader
      title="成员档案"
      subtitle="管理全局与分群成员身份、主副 QQ 绑定、显式别名与有界个体画像（运行态唯一真源）"
    >
      <template #actions>
        <UiTag :variant="sudo.active ? 'success' : 'info'" size="sm">
          <UiIcon :name="sudo.active ? 'ShieldCheck' : 'Lock'" :size="12" class="tag-ico" />
          {{ sudo.active ? 'Sudo 已解锁' : '高危操作需 TOTP Sudo' }}
        </UiTag>
        <router-link to="/auto-dream" custom v-slot="{ navigate }">
          <UiButton variant="ghost" size="sm" icon="MoonStar" @click="navigate">后台整理</UiButton>
        </router-link>
        <UiButton icon="RefreshCw" :loading="loading" :disabled="loading" @click="refreshCurrentTab">
          刷新
        </UiButton>
        <UiButton variant="primary" icon="Plus" @click="openCreateDrawer()">
          新建成员
        </UiButton>
      </template>
    </UiPageHeader>

    <div class="view-tabs" role="tablist">
      <button
        type="button"
        role="tab"
        class="tab-btn"
        :aria-selected="activeTab === 'library'"
        :class="{ active: activeTab === 'library' }"
        @click="switchTab('library')"
      >
        档案库
        <span class="tab-count">{{ total }}</span>
      </button>
      <button
        type="button"
        role="tab"
        class="tab-btn"
        :aria-selected="activeTab === 'discovery'"
        :class="{ active: activeTab === 'discovery' }"
        @click="switchTab('discovery')"
      >
        待建档发现
        <span v-if="visibleDiscoveryItems.length" class="tab-count">{{ visibleDiscoveryItems.length }}</span>
      </button>
      <button
        type="button"
        role="tab"
        class="tab-btn"
        :aria-selected="activeTab === 'exchange'"
        :class="{ active: activeTab === 'exchange' }"
        @click="switchTab('exchange')"
      >
        导入导出
      </button>
    </div>

    <!-- ════════════════ Tab 1: 档案库 ════════════════ -->
    <template v-if="activeTab === 'library'">
      <div class="filter-bar">
        <select v-model="scopeFilter" class="filter-select" aria-label="选择作用域" @change="loadLibrary">
          <option v-for="s in scopeOptions" :key="s.scope" :value="s.scope">
            {{ s.global ? '全局档案（global）' : `群 ${s.scope}` }}（{{ s.member_count }}）
          </option>
        </select>

        <select v-model="accountKindFilter" class="filter-select" aria-label="按账号类型筛选" @change="loadLibrary">
          <option value="all">全部账号类型</option>
          <option value="person">群友</option>
          <option value="special_account">特殊账号</option>
        </select>

        <select v-model="statusFilter" class="filter-select" aria-label="按状态筛选" @change="loadLibrary">
          <option value="active">生效中</option>
          <option value="hidden">已隐藏或删档</option>
          <option value="all">全部状态</option>
        </select>

        <div class="search-box">
          <UiIcon name="Search" :size="14" class="search-box__icon" />
          <input
            v-model="searchQuery"
            type="search"
            placeholder="搜索名称 / 别名 / QQ / 简介..."
            @keyup.enter="loadLibrary"
          />
          <UiButton v-if="searchQuery" size="sm" variant="ghost" icon="X" @click="clearSearch" />
          <UiButton size="sm" variant="ghost" @click="loadLibrary">搜索</UiButton>
        </div>

        <span class="rev-meta mono">rev {{ scopeRevision }}</span>
      </div>

      <div v-if="libraryError" class="soft-note soft-note--danger" role="alert">{{ libraryError }}</div>

      <UiLoading v-if="loading && !members.length" />
      <UiEmpty
        v-else-if="!members.length"
        icon="ContactRound"
        title="当前作用域暂无匹配成员档案"
        description="点击右上角「新建成员」，或切至「待建档发现」/「导入导出」快速建档。"
      />
      <div v-else class="table-wrap">
        <table class="members-table">
          <thead>
            <tr>
              <th>成员与状态</th>
              <th>QQ 绑定</th>
              <th>别名</th>
              <th>简介</th>
              <th>事实</th>
              <th>版本</th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="item in members"
              :key="item.id"
              class="member-row"
              :class="{
                'member-row--hidden': item.is_override_deleted || item.status === 'deleted',
                'member-row--selected': drawerOpen && drawerMode === 'edit' && selectedMember?.id === item.id,
              }"
              @click="openDetailDrawer(item)"
            >
              <td>
                <div class="member-name-cell">
                  <strong class="member-name">{{ item.canonical_name }}</strong>
                  <UiTag v-if="item.account_kind === 'special_account'" size="sm" variant="accent">特殊账号</UiTag>
                  <UiTag v-if="item.is_override_deleted" size="sm" variant="danger">本群已隐藏</UiTag>
                  <UiTag v-else-if="item.qq_ids.length === 0" size="sm" variant="warn">0 活跃 QQ</UiTag>
                  <UiTag v-if="scopeFilter !== 'global' && item.owner_scope === 'global' && item.has_override && !item.is_override_deleted" size="sm" variant="cyan">
                    本群覆写
                  </UiTag>
                  <UiTag v-else-if="scopeFilter !== 'global' && item.owner_scope === 'global'" size="sm" variant="info">
                    全局继承
                  </UiTag>
                  <UiTag v-if="item.locked_level > 0" size="sm" variant="warn">锁 Lv.{{ item.locked_level }}</UiTag>
                </div>
              </td>
              <td class="mono">
                <template v-if="item.primary_qq">
                  <span>{{ item.primary_qq }}</span>
                  <span v-if="item.qq_ids.length > 1" class="extra-count">+{{ item.qq_ids.length - 1 }}</span>
                </template>
                <span v-else class="muted-text">未绑定</span>
              </td>
              <td>
                <div v-if="activeAliasesOf(item).length" class="mini-chips">
                  <span v-for="a in activeAliasesOf(item).slice(0, 3)" :key="a.alias" class="mini-chip">
                    {{ a.alias }}
                  </span>
                  <span v-if="activeAliasesOf(item).length > 3" class="extra-count">
                    +{{ activeAliasesOf(item).length - 3 }}
                  </span>
                </div>
                <span v-else class="muted-text">—</span>
              </td>
              <td class="bio-cell" :title="item.bio">
                {{ item.bio || '—' }}
              </td>
              <td class="mono">{{ item.active_fact_count }}</td>
              <td class="mono">
                v{{ item.version }}
                <span v-if="item.override_version !== null" class="muted-text">/ 覆写 v{{ item.override_version }}</span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </template>

    <!-- ════════════════ Tab 2: 待建档发现 ════════════════ -->
    <template v-else-if="activeTab === 'discovery'">
      <div class="filter-bar">
        <select
          v-model="discoveryScope"
          class="filter-select"
          aria-label="选择发现目标群"
          @change="onDiscoveryScopeChange"
        >
          <option v-if="!numericScopes.length" value="">暂无群作用域</option>
          <option v-for="s in numericScopes" :key="s.scope" :value="s.scope">
            群 {{ s.scope }}
          </option>
        </select>

        <div class="manual-group-box">
          <input
            v-model="manualDiscoveryGroup"
            class="mono"
            placeholder="或输入群号（5-12 位）"
            @keyup.enter="applyManualDiscoveryGroup"
          />
          <UiButton size="sm" variant="ghost" @click="applyManualDiscoveryGroup">切换</UiButton>
        </div>

        <label class="threshold-box">
          <span>最少发言</span>
          <input
            v-model.number="discoveryMinMessages"
            type="number"
            min="1"
            max="10000"
            class="threshold-input mono"
            @change="loadDiscovery"
          />
          <span>条</span>
        </label>

        <div class="search-box">
          <UiIcon name="Search" :size="14" class="search-box__icon" />
          <input
            v-model="discoveryQuery"
            type="search"
            placeholder="搜索 QQ / 群名片..."
            @keyup.enter="loadDiscovery"
          />
          <UiButton size="sm" variant="ghost" @click="loadDiscovery">搜索</UiButton>
        </div>

        <label class="toggle-ignored">
          <input v-model="showIgnoredDiscovery" type="checkbox" />
          显示已忽略（{{ ignoredQQs.length }}）
        </label>
      </div>

      <div v-if="discoveryError" class="soft-note soft-note--danger" role="alert">{{ discoveryError }}</div>

      <UiEmpty
        v-if="!discoveryScope"
        icon="Users"
        title="请先选择一个群号"
        description="待建档发现仅支持群聊作用域，会从群发言统计中列出尚未建档的活跃成员。"
      />
      <UiLoading v-else-if="discoveryLoading && !discoveryItems.length" />
      <UiEmpty
        v-else-if="!visibleDiscoveryItems.length"
        icon="ShieldCheck"
        title="暂无待建档候选成员"
        description="当前群满足发言阈值的活跃成员均已建档或已忽略。"
      />
      <div v-else class="table-wrap">
        <table class="members-table">
          <thead>
            <tr>
              <th>QQ 号</th>
              <th>最近名片 / 昵称</th>
              <th>累计发言</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            <template v-for="cand in visibleDiscoveryItems" :key="cand.qq_id">
              <tr :class="{ 'member-row--hidden': isIgnored(cand.qq_id) }">
                <td class="mono">
                  {{ cand.qq_id }}
                  <UiTag v-if="isIgnored(cand.qq_id)" size="sm" variant="warn">已忽略</UiTag>
                </td>
                <td>{{ cand.display_name || '（无名片记录）' }}</td>
                <td class="mono">{{ cand.msg_count }}</td>
                <td>
                  <div class="row-actions">
                    <UiButton
                      size="sm"
                      variant="primary"
                      icon="Plus"
                      @click="openCreateFromDiscovery(cand)"
                    >
                      一键建档
                    </UiButton>
                    <UiButton
                      size="sm"
                      variant="ghost"
                      icon="MessageCircle"
                      :loading="recentLoadingQQ === cand.qq_id"
                      @click="toggleRecentMessages(cand.qq_id)"
                    >
                      {{ expandedRecentQQ === cand.qq_id ? '收起发言' : '查看最近发言' }}
                    </UiButton>
                    <UiButton
                      size="sm"
                      variant="ghost"
                      :icon="isIgnored(cand.qq_id) ? 'RotateCcw' : 'Ban'"
                      @click="toggleIgnoreCandidate(cand.qq_id)"
                    >
                      {{ isIgnored(cand.qq_id) ? '取消忽略' : '忽略' }}
                    </UiButton>
                  </div>
                </td>
              </tr>
              <tr v-if="expandedRecentQQ === cand.qq_id" class="recent-row">
                <td colspan="4">
                  <div class="recent-box">
                    <div class="recent-box__head">
                      <span>QQ {{ cand.qq_id }} 最近发言（已排除已撤回消息，最多 10 条）</span>
                      <UiButton size="sm" variant="ghost" icon="X" @click="expandedRecentQQ = null" />
                    </div>
                    <p v-if="recentError" class="danger-text">{{ recentError }}</p>
                    <UiLoading v-else-if="recentLoadingQQ === cand.qq_id" />
                    <p v-else-if="!recentMessages.length" class="muted-text">群归档中暂无可展示的近期发言。</p>
                    <ul v-else class="recent-list">
                      <li v-for="msg in recentMessages" :key="msg.message_id" class="recent-item">
                        <span class="recent-item__meta mono">{{ msg.created_at }} · {{ msg.sender_name }}</span>
                        <span class="recent-item__content">{{ msg.content }}</span>
                      </li>
                    </ul>
                  </div>
                </td>
              </tr>
            </template>
          </tbody>
        </table>
      </div>
    </template>

    <!-- ════════════════ Tab 3: 导入导出 ════════════════ -->
    <template v-else>
      <div class="exchange-grid">
        <UiCard padding="lg" class="exchange-card">
          <h3 class="card-title">导出 YAML</h3>
          <p class="card-desc">导出指定作用域的规范 YAML（支持 v2 规范格式或 v1 兼容格式）。</p>
          <div class="exchange-controls">
            <select v-model="exportScope" class="filter-select" aria-label="导出作用域">
              <option v-for="s in scopeOptions" :key="s.scope" :value="s.scope">
                {{ s.global ? '全局档案（global）' : `群 ${s.scope}` }}
              </option>
            </select>
            <select v-model="exportFormat" class="filter-select" aria-label="导出格式">
              <option value="v2">v2 规范格式（推荐，含覆写与事实）</option>
              <option value="v1_compat">v1_compat 兼容旧版 identities.yaml</option>
            </select>
            <UiButton variant="primary" icon="Download" :loading="exporting" @click="onExport">
              导出 YAML
            </UiButton>
          </div>
          <p v-if="exportError" class="danger-text">{{ exportError }}</p>
          <template v-if="exportedYaml !== null">
            <div class="export-bar">
              <span class="mono">{{ exportedFilename }}</span>
              <div class="row-actions">
                <UiButton size="sm" variant="ghost" icon="Copy" @click="copyExportedYaml">复制</UiButton>
                <UiButton size="sm" variant="ghost" icon="Download" @click="downloadExportedYaml">下载文件</UiButton>
              </div>
            </div>
            <textarea
              :value="exportedYaml"
              class="yaml-box mono"
              rows="12"
              readonly
              spellcheck="false"
            />
          </template>
        </UiCard>

        <UiCard padding="lg" class="exchange-card">
          <h3 class="card-title">导入 YAML（先预览后提交）</h3>
          <p class="card-desc">
            支持规范 v2 与旧版 v1 YAML；单次上限 512 KiB。差异预览免 Sudo，正式提交强制 TOTP Sudo。
          </p>
          <div class="exchange-controls">
            <select v-model="importScope" class="filter-select" aria-label="导入作用域">
              <option v-for="s in scopeOptions" :key="s.scope" :value="s.scope">
                {{ s.global ? '全局档案（global）' : `群 ${s.scope}` }}
              </option>
            </select>
            <select v-model="importMode" class="filter-select" aria-label="导入模式">
              <option value="merge">merge · 合并（默认）</option>
              <option value="replace_scope">replace_scope · 替换当前作用域全部档案</option>
            </select>
            <label class="file-upload-btn">
              <UiIcon name="Upload" :size="14" />
              <span>从文件载入</span>
              <input type="file" accept=".yaml,.yml,text/yaml,text/plain" @change="onImportFilePicked" />
            </label>
          </div>

          <textarea
            v-model="importYaml"
            class="yaml-box mono"
            rows="10"
            placeholder="在此粘贴规范 YAML（v2 或 v1）..."
            spellcheck="false"
          />

          <div class="import-meta-row">
            <span class="mono" :class="{ 'danger-text': importBytes > MAX_IMPORT_YAML_BYTES }">
              {{ (importBytes / 1024).toFixed(1) }} / 512.0 KiB
            </span>
            <UiTag v-if="importMode === 'replace_scope'" size="sm" variant="danger">
              replace_scope 将删除 YAML 未列出的同域档案
            </UiTag>
          </div>

          <div v-if="importError" class="soft-note soft-note--danger" role="alert">{{ importError }}</div>

          <div class="exchange-actions">
            <UiButton
              variant="secondary"
              icon="Search"
              :loading="previewingImport"
              :disabled="!importYaml.trim() || importBytes > MAX_IMPORT_YAML_BYTES || committingImport"
              @click="onPreviewImport"
            >
              预览差异（dry-run，免 Sudo）
            </UiButton>
          </div>

          <div v-if="importPreview" class="preview-card">
            <div class="preview-stats">
              <UiTag size="sm" variant="info">格式：{{ importPreview.format_version }}</UiTag>
              <UiTag size="sm" variant="success">新建 {{ importPreview.created }}</UiTag>
              <UiTag size="sm" variant="info">更新 {{ importPreview.updated }}</UiTag>
              <UiTag size="sm" variant="cyan">覆写 {{ importPreview.overridden }}</UiTag>
              <UiTag size="sm" variant="danger">删除 {{ importPreview.deleted }}</UiTag>
              <UiTag size="sm" variant="warn">跳过 {{ importPreview.skipped }}</UiTag>
            </div>

            <div v-if="importPreview.warnings.length" class="preview-warnings">
              <strong>注意事项（{{ importPreview.warnings.length }}）</strong>
              <ul>
                <li v-for="(w, idx) in importPreview.warnings" :key="idx">{{ w }}</li>
              </ul>
            </div>

            <div v-if="importPreview.items.length" class="preview-items-wrap">
              <table class="preview-table">
                <thead>
                  <tr>
                    <th>动作</th>
                    <th>成员名</th>
                    <th>QQ</th>
                    <th>说明</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="(it, idx) in importPreview.items" :key="idx">
                    <td><UiTag size="sm" :variant="importActionVariant(it.action)">{{ IMPORT_ACTION_LABELS[it.action] || it.action }}</UiTag></td>
                    <td>{{ it.canonical_name }}</td>
                    <td class="mono">{{ it.qq_ids.join(', ') || '—' }}</td>
                    <td>{{ it.detail || '—' }}</td>
                  </tr>
                </tbody>
              </table>
            </div>

            <div class="confirm-import-row">
              <span class="sudo-inline">
                <UiIcon :name="sudo.active ? 'ShieldCheck' : 'Lock'" :size="14" />
                {{ sudo.active ? 'Sudo 会话有效，可直接确认导入。' : '确认导入需通过 TOTP Sudo 验证。' }}
              </span>
              <UiButton
                variant="primary"
                icon="Check"
                :loading="committingImport"
                @click="onCommitImport"
              >
                确认导入（需 TOTP Sudo）
              </UiButton>
            </div>
          </div>
        </UiCard>

        <UiCard padding="lg" class="exchange-card danger-card">
          <div class="danger-zone">
            <div>
              <h3 class="card-title danger-text">危险操作：清空作用域档案</h3>
              <p class="card-desc">
                将删除所选作用域内所有归属档案（全局或单群）；该操作强制要求 TOTP Sudo 权限，请先导出备份。
              </p>
              <p class="sudo-inline">
                <UiIcon :name="sudo.active ? 'ShieldCheck' : 'Lock'" :size="14" />
                {{ sudo.active ? '当前 Sudo 会话有效。' : '点击清空后将触发 TOTP Sudo 验证。' }}
              </p>
            </div>
            <div class="danger-zone__actions">
              <select v-model="clearScope" class="filter-select" aria-label="待清空作用域">
                <option v-for="s in scopeOptions" :key="s.scope" :value="s.scope">
                  {{ s.global ? '全局档案（global）' : `群 ${s.scope}` }}（{{ s.member_count }}）
                </option>
              </select>
              <UiButton
                variant="danger"
                icon="Trash2"
                :loading="clearingScope"
                @click="onClearScope"
              >
                清空当前作用域档案
              </UiButton>
            </div>
          </div>
        </UiCard>
      </div>
    </template>

    <!-- 右侧详情 / 新建抽屉 -->
    <MemberProfileDrawer
      v-if="drawerOpen"
      :mode="drawerMode"
      :view-scope="drawerViewScope"
      :member="selectedMember"
      :scopes="scopeOptions"
      :loading-detail="loadingDetail"
      :prefill="createPrefill"
      @close="closeDrawer"
      @reload="reloadSelectedMember"
      @updated="onMemberUpdated"
      @created="onMemberCreated"
      @deleted="onMemberDeleted"
    />
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import UiButton from '../components/ui/UiButton.vue'
import UiCard from '../components/ui/UiCard.vue'
import UiEmpty from '../components/ui/UiEmpty.vue'
import UiIcon from '../components/ui/UiIcon.vue'
import UiLoading from '../components/ui/UiLoading.vue'
import UiPageHeader from '../components/ui/UiPageHeader.vue'
import UiTag from '../components/ui/UiTag.vue'
import MemberProfileDrawer, { type CreatePrefill } from '../components/member-profiles/MemberProfileDrawer.vue'
import {
  clearMemberProfileScope,
  commitMemberProfilesImport,
  exportMemberProfiles,
  fetchDiscoveryRecentMessages,
  fetchMemberDiscovery,
  fetchMemberProfile,
  listMemberProfiles,
  listMemberProfileScopes,
  previewMemberProfilesImport,
  type AccountKind,
  type DiscoveryCandidate,
  type DiscoveryRecentMessage,
  type EffectiveMember,
  type ExportFormat,
  type ImportMode,
  type ImportPreview,
  type ImportPreviewItem,
  type MemberScopeSummary,
} from '../api/memberProfiles'
import {
  IMPORT_ACTION_LABELS,
  MAX_IMPORT_YAML_BYTES,
  formatMemberScopeLabel,
  isNumericScope,
  readDiscoveryIgnored,
  utf8ByteLength,
  validateImportYamlSize,
  writeDiscoveryIgnored,
} from '../lib/memberProfiles'
import { useAuth } from '../composables/useAuth'
import { toast } from '../toast'

const { sudo } = useAuth()

const activeTab = ref<'library' | 'discovery' | 'exchange'>('library')
const loading = ref(false)
const scopes = ref<MemberScopeSummary[]>([])

const scopeOptions = computed<MemberScopeSummary[]>(() => {
  if (scopes.value.some(s => s.scope === 'global')) return scopes.value
  return [{ scope: 'global', label: '全局档案', global: true, member_count: 0 }, ...scopes.value]
})

const numericScopes = computed(() =>
  scopeOptions.value.filter(s => !s.global && isNumericScope(s.scope)),
)

// ── Tab 1: Library ──────────────────────────────────────────────────────────
const scopeFilter = ref('global')
const accountKindFilter = ref<'all' | AccountKind>('all')
const statusFilter = ref<'active' | 'hidden' | 'all'>('active')
const searchQuery = ref('')
const members = ref<EffectiveMember[]>([])
const total = ref(0)
const scopeRevision = ref(0)
const libraryError = ref<string | null>(null)

// ── Drawer ──────────────────────────────────────────────────────────────────
const drawerOpen = ref(false)
const drawerMode = ref<'create' | 'edit'>('edit')
const drawerViewScope = ref('global')
const selectedMember = ref<EffectiveMember | null>(null)
const loadingDetail = ref(false)
const createPrefill = ref<CreatePrefill | null>(null)

// ── Tab 2: Discovery ────────────────────────────────────────────────────────
const discoveryScope = ref('')
const manualDiscoveryGroup = ref('')
const discoveryMinMessages = ref(5)
const discoveryQuery = ref('')
const showIgnoredDiscovery = ref(false)
const discoveryItems = ref<DiscoveryCandidate[]>([])
const discoveryLoading = ref(false)
const discoveryError = ref<string | null>(null)
const ignoredQQs = ref<string[]>([])
const expandedRecentQQ = ref<string | null>(null)
const recentMessages = ref<DiscoveryRecentMessage[]>([])
const recentLoadingQQ = ref<string | null>(null)
const recentError = ref<string | null>(null)

const visibleDiscoveryItems = computed(() => {
  if (showIgnoredDiscovery.value) return discoveryItems.value
  const ignoredSet = new Set(ignoredQQs.value)
  return discoveryItems.value.filter(item => !ignoredSet.has(item.qq_id))
})

// ── Tab 3: Exchange ─────────────────────────────────────────────────────────
const exportScope = ref('global')
const exportFormat = ref<ExportFormat>('v2')
const exporting = ref(false)
const exportError = ref<string | null>(null)
const exportedYaml = ref<string | null>(null)
const exportedFilename = ref('')

const importScope = ref('global')
const importMode = ref<ImportMode>('merge')
const importYaml = ref('')
const importError = ref<string | null>(null)
const previewingImport = ref(false)
const committingImport = ref(false)
const importPreview = ref<ImportPreview | null>(null)

const clearScope = ref('global')
const clearingScope = ref(false)

const importBytes = computed(() => utf8ByteLength(importYaml.value))

watch([importYaml, importScope, importMode], () => {
  importPreview.value = null
  importError.value = null
})

function activeAliasesOf(member: EffectiveMember) {
  return (member.aliases || []).filter(a => a.status === 'active')
}

async function loadScopes() {
  try {
    const res = await listMemberProfileScopes()
    scopes.value = res.scopes || []
    if (!discoveryScope.value && numericScopes.value.length) {
      discoveryScope.value = numericScopes.value[0]!.scope
      ignoredQQs.value = readDiscoveryIgnored(discoveryScope.value)
    }
  } catch {
    // 作用域拉取失败不阻塞默认 global 视图
  }
}

async function loadLibrary() {
  loading.value = true
  libraryError.value = null
  try {
    const res = await listMemberProfiles({
      scope: scopeFilter.value,
      q: searchQuery.value,
      account_kind: accountKindFilter.value,
      status: statusFilter.value,
    })
    members.value = res.items || []
    total.value = res.total ?? members.value.length
    scopeRevision.value = res.revision ?? 0
  } catch (err: unknown) {
    libraryError.value = (err as Error).message || '加载成员档案失败'
  } finally {
    loading.value = false
  }
}

function clearSearch() {
  searchQuery.value = ''
  void loadLibrary()
}

function switchTab(tab: 'library' | 'discovery' | 'exchange') {
  if (activeTab.value === tab) return
  activeTab.value = tab
  if (tab === 'library') {
    void loadLibrary()
  } else if (tab === 'discovery') {
    if (!discoveryScope.value && numericScopes.value.length) {
      discoveryScope.value = numericScopes.value[0]!.scope
      ignoredQQs.value = readDiscoveryIgnored(discoveryScope.value)
    }
    if (discoveryScope.value) void loadDiscovery()
  }
}

async function refreshCurrentTab() {
  await loadScopes()
  if (activeTab.value === 'library') {
    await loadLibrary()
  } else if (activeTab.value === 'discovery' && discoveryScope.value) {
    await loadDiscovery()
  }
}

// ── Drawer helpers ──────────────────────────────────────────────────────────
function openCreateDrawer(prefill?: CreatePrefill) {
  drawerMode.value = 'create'
  drawerViewScope.value = prefill?.scope || scopeFilter.value
  createPrefill.value = prefill || { scope: scopeFilter.value }
  selectedMember.value = null
  drawerOpen.value = true
}

async function openDetailDrawer(item: EffectiveMember) {
  drawerMode.value = 'edit'
  drawerViewScope.value = scopeFilter.value
  selectedMember.value = item
  drawerOpen.value = true
  await reloadSelectedMember()
}

async function reloadSelectedMember() {
  if (!selectedMember.value) return
  const id = selectedMember.value.id
  const scope = drawerViewScope.value
  loadingDetail.value = true
  try {
    const fresh = await fetchMemberProfile(id, scope, false)
    if (selectedMember.value?.id === id) {
      selectedMember.value = fresh
    }
  } catch (err: unknown) {
    toast((err as Error).message || '刷新成员详情失败', 'error')
  } finally {
    loadingDetail.value = false
  }
}

function closeDrawer() {
  drawerOpen.value = false
}

function onMemberUpdated(updated: EffectiveMember) {
  selectedMember.value = updated
  void loadScopes()
  void loadLibrary()
}

function onMemberCreated(created: EffectiveMember) {
  drawerMode.value = 'edit'
  drawerViewScope.value = created.view_scope || created.owner_scope
  selectedMember.value = created
  void loadScopes()
  if (activeTab.value === 'discovery' && discoveryScope.value) {
    void loadDiscovery()
  }
  void loadLibrary()
}

function onMemberDeleted() {
  drawerOpen.value = false
  selectedMember.value = null
  void loadScopes()
  void loadLibrary()
}

// ── Discovery helpers ───────────────────────────────────────────────────────
function isIgnored(qqId: string): boolean {
  return ignoredQQs.value.includes(qqId)
}

function toggleIgnoreCandidate(qqId: string) {
  if (!discoveryScope.value) return
  const next = isIgnored(qqId)
    ? ignoredQQs.value.filter(id => id !== qqId)
    : [...ignoredQQs.value, qqId]
  ignoredQQs.value = next
  writeDiscoveryIgnored(discoveryScope.value, next)
}

function onDiscoveryScopeChange() {
  expandedRecentQQ.value = null
  recentMessages.value = []
  ignoredQQs.value = readDiscoveryIgnored(discoveryScope.value)
  void loadDiscovery()
}

function applyManualDiscoveryGroup() {
  const gid = manualDiscoveryGroup.value.trim()
  if (!isNumericScope(gid)) {
    toast('请输入 5-12 位数字群号', 'error')
    return
  }
  if (!scopes.value.some(s => s.scope === gid)) {
    scopes.value = [...scopes.value, { scope: gid, label: gid, global: false, member_count: 0 }]
  }
  discoveryScope.value = gid
  manualDiscoveryGroup.value = ''
  onDiscoveryScopeChange()
}

async function loadDiscovery() {
  if (!discoveryScope.value) return
  discoveryLoading.value = true
  discoveryError.value = null
  expandedRecentQQ.value = null
  try {
    const res = await fetchMemberDiscovery({
      scope: discoveryScope.value,
      min_messages: Math.max(1, Number(discoveryMinMessages.value) || 5),
      q: discoveryQuery.value,
    })
    discoveryItems.value = res.items || []
  } catch (err: unknown) {
    discoveryError.value = (err as Error).message || '加载待建档列表失败'
  } finally {
    discoveryLoading.value = false
  }
}

async function toggleRecentMessages(qqId: string) {
  if (expandedRecentQQ.value === qqId) {
    expandedRecentQQ.value = null
    return
  }
  if (!discoveryScope.value) return
  expandedRecentQQ.value = qqId
  recentMessages.value = []
  recentError.value = null
  recentLoadingQQ.value = qqId
  try {
    const res = await fetchDiscoveryRecentMessages(discoveryScope.value, qqId, 10)
    if (expandedRecentQQ.value === qqId) {
      recentMessages.value = res.items || []
    }
  } catch (err: unknown) {
    if (expandedRecentQQ.value === qqId) {
      recentError.value = (err as Error).message || '加载近期发言失败'
    }
  } finally {
    if (recentLoadingQQ.value === qqId) {
      recentLoadingQQ.value = null
    }
  }
}

function openCreateFromDiscovery(cand: DiscoveryCandidate) {
  openCreateDrawer({
    scope: discoveryScope.value,
    qq_id: cand.qq_id,
    canonical_name: cand.display_name || '',
  })
}

// ── Exchange helpers ────────────────────────────────────────────────────────
function importActionVariant(action: ImportPreviewItem['action']): 'success' | 'info' | 'cyan' | 'danger' | 'warn' {
  if (action === 'create') return 'success'
  if (action === 'override') return 'cyan'
  if (action === 'delete') return 'danger'
  if (action === 'skip') return 'warn'
  return 'info'
}

async function onExport() {
  exporting.value = true
  exportError.value = null
  try {
    const res = await exportMemberProfiles(exportScope.value, exportFormat.value)
    exportedYaml.value = res.yaml
    exportedFilename.value = res.filename || `member-profiles-${exportScope.value}.yaml`
    toast('已生成导出 YAML')
  } catch (err: unknown) {
    exportError.value = (err as Error).message || '导出失败'
  } finally {
    exporting.value = false
  }
}

async function copyExportedYaml() {
  if (!exportedYaml.value) return
  try {
    await navigator.clipboard.writeText(exportedYaml.value)
    toast('已复制到剪贴板')
  } catch {
    toast('复制失败，请手动选中复制', 'error')
  }
}

function downloadExportedYaml() {
  if (exportedYaml.value === null) return
  const blob = new Blob([exportedYaml.value], { type: 'text/yaml;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = exportedFilename.value || 'member-profiles.yaml'
  link.click()
  URL.revokeObjectURL(url)
}

async function onImportFilePicked(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (!file) return
  if (file.size > MAX_IMPORT_YAML_BYTES) {
    importError.value = `所选文件超过 512 KiB 上限（${(file.size / 1024).toFixed(1)} KiB）`
    return
  }
  importYaml.value = await file.text()
  importError.value = null
}

async function onPreviewImport() {
  const sizeErr = validateImportYamlSize(importYaml.value)
  if (sizeErr) {
    importError.value = sizeErr
    return
  }
  previewingImport.value = true
  importError.value = null
  try {
    importPreview.value = await previewMemberProfilesImport({
      scope: importScope.value,
      mode: importMode.value,
      yaml: importYaml.value,
    })
  } catch (err: unknown) {
    importPreview.value = null
    importError.value = (err as Error).message || '预览失败'
  } finally {
    previewingImport.value = false
  }
}

async function onCommitImport() {
  if (!importPreview.value) return
  const modeDesc = importMode.value === 'replace_scope' ? '【替换整个作用域】' : '【合并】'
  if (!confirm(`确定以${modeDesc}模式向 ${formatMemberScopeLabel(importScope.value)} 提交本次导入？`)) {
    return
  }
  committingImport.value = true
  importError.value = null
  try {
    const result = await commitMemberProfilesImport({
      scope: importScope.value,
      mode: importMode.value,
      yaml: importYaml.value,
    })
    importPreview.value = null
    toast(`导入完成：新建 ${result.created}，更新 ${result.updated}，覆写 ${result.overridden}，删除 ${result.deleted}`)
    await loadScopes()
    await loadLibrary()
  } catch (err: unknown) {
    importError.value = (err as Error).message || '导入提交失败'
  } finally {
    committingImport.value = false
  }
}

async function onClearScope() {
  const label = formatMemberScopeLabel(clearScope.value)
  if (!confirm(`危险操作：确定清空 ${label} 的全部成员档案？此操作不可撤销且需 TOTP Sudo 验证。`)) {
    return
  }
  clearingScope.value = true
  try {
    const res = await clearMemberProfileScope(clearScope.value)
    toast(`已清空 ${label}（删除 ${res.deleted_count} 条档案）`)
    await loadScopes()
    await loadLibrary()
  } catch (err: unknown) {
    toast((err as Error).message || '清空失败', 'error')
  } finally {
    clearingScope.value = false
  }
}

onMounted(() => {
  void Promise.all([loadScopes(), loadLibrary()])
})
</script>

<style scoped>
.members-view {
  display: flex;
  flex-direction: column;
  gap: var(--qq-gap-md);
}

.tag-ico {
  margin-right: 4px;
}

.view-tabs {
  display: flex;
  gap: 8px;
  border-bottom: 1px solid var(--qq-border);
  padding-bottom: 8px;
  flex-wrap: wrap;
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

.search-box {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex: 1 1 220px;
  min-width: 180px;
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

.rev-meta {
  margin-left: auto;
  font-size: var(--qq-text-xs);
  color: var(--qq-text-muted);
}

.table-wrap {
  overflow-x: auto;
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-card);
  background: var(--qq-surface);
  box-shadow: var(--qq-shadow-card);
}

.members-table {
  width: 100%;
  border-collapse: collapse;
  font-size: var(--qq-text-sm);
}

.members-table th,
.members-table td {
  padding: 10px 14px;
  text-align: left;
  border-bottom: 1px solid var(--qq-border-soft);
  vertical-align: middle;
}

.members-table th {
  font-size: var(--qq-text-xs);
  color: var(--qq-text-muted);
  background: var(--qq-surface-elevated);
  white-space: nowrap;
}

.member-row {
  cursor: pointer;
  transition: background var(--qq-transition-fast);
}

.member-row:hover {
  background: var(--qq-surface-hover);
}

.member-row--selected {
  background: var(--qq-primary-soft);
}

.member-row--hidden {
  opacity: 0.65;
}

.member-name-cell {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}

.member-name {
  font-weight: 600;
}

.extra-count {
  margin-left: 4px;
  font-size: var(--qq-text-xs);
  color: var(--qq-text-muted);
}

.mini-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  align-items: center;
}

.mini-chip {
  padding: 1px 7px;
  border-radius: var(--qq-radius-full);
  background: var(--qq-surface-strong);
  font-size: var(--qq-text-xs);
}

.bio-cell {
  max-width: 280px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--qq-text-muted);
}

.muted-text {
  color: var(--qq-text-muted);
}

.danger-text {
  color: var(--qq-danger);
}

.manual-group-box {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}

.manual-group-box input {
  width: 150px;
  padding: 6px 8px;
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-md);
  background: var(--qq-surface);
  color: var(--qq-text);
  font-size: var(--qq-text-sm);
}

.threshold-box {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: var(--qq-text-sm);
  color: var(--qq-text-muted);
}

.threshold-input {
  width: 68px;
  padding: 6px 8px;
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-md);
  background: var(--qq-surface);
  color: var(--qq-text);
  font-size: var(--qq-text-sm);
}

.toggle-ignored {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: var(--qq-text-sm);
  color: var(--qq-text-muted);
  cursor: pointer;
}

.row-actions {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.recent-row > td {
  padding: 0 14px 14px;
  background: var(--qq-surface-elevated);
}

.recent-box {
  padding: 10px 12px;
  border-radius: var(--qq-radius-md);
  border: 1px solid var(--qq-border);
  background: var(--qq-surface);
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.recent-box__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: var(--qq-text-xs);
  color: var(--qq-text-muted);
}

.recent-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.recent-item {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 6px 8px;
  border-radius: var(--qq-radius-sm);
  background: var(--qq-surface-elevated);
}

.recent-item__meta {
  font-size: 11px;
  color: var(--qq-text-muted);
}

.recent-item__content {
  font-size: var(--qq-text-sm);
  overflow-wrap: anywhere;
}

.exchange-grid {
  display: flex;
  flex-direction: column;
  gap: var(--qq-gap-md);
}

.exchange-card {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.card-title {
  margin: 0;
  font-size: var(--qq-text-md);
  font-weight: 600;
}

.card-desc {
  margin: 0;
  font-size: var(--qq-text-sm);
  color: var(--qq-text-muted);
}

.exchange-controls {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.file-upload-btn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 7px 12px;
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-md);
  background: var(--qq-surface-elevated);
  color: var(--qq-text);
  font-size: var(--qq-text-sm);
  cursor: pointer;
}

.file-upload-btn input {
  display: none;
}

.export-bar,
.import-meta-row,
.confirm-import-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  font-size: var(--qq-text-xs);
  color: var(--qq-text-muted);
}

.yaml-box {
  width: 100%;
  padding: 10px 12px;
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-md);
  background: var(--qq-bg);
  color: var(--qq-text);
  font-size: var(--qq-text-xs);
  line-height: 1.6;
  resize: vertical;
}

.exchange-actions {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
}

.preview-card {
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding: 12px;
  border-radius: var(--qq-radius-md);
  border: 1px solid var(--qq-primary-border);
  background: var(--qq-surface-elevated);
}

.preview-stats {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.preview-warnings {
  font-size: var(--qq-text-xs);
  color: var(--qq-warn);
}

.preview-warnings ul {
  margin: 4px 0 0;
  padding-left: 18px;
}

.preview-items-wrap {
  max-height: 260px;
  overflow: auto;
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-sm);
  background: var(--qq-surface);
}

.preview-table {
  width: 100%;
  border-collapse: collapse;
  font-size: var(--qq-text-xs);
}

.preview-table th,
.preview-table td {
  padding: 6px 10px;
  text-align: left;
  border-bottom: 1px solid var(--qq-border-soft);
}

.sudo-inline {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: var(--qq-text-xs);
  color: var(--qq-text-muted);
  margin: 4px 0 0;
}

.danger-card {
  border-color: var(--qq-danger);
}

.danger-zone {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  flex-wrap: wrap;
}

.danger-zone__actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.mono {
  font-family: var(--qq-font-mono);
}
</style>
