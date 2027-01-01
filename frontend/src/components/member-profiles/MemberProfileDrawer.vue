<template>
  <div class="drawer-backdrop" @click.self="emit('close')">
    <aside class="detail-drawer" role="dialog" :aria-label="mode === 'create' ? '新建成员档案' : '成员档案详情'">
      <div class="drawer-head">
        <div class="drawer-head__main">
          <div class="drawer-head__title-row">
            <h3>{{ mode === 'create' ? '新建成员档案' : (member?.canonical_name || '成员详情') }}</h3>
            <template v-if="mode === 'edit' && member">
              <UiTag size="sm" variant="info">v{{ member.version }}</UiTag>
              <UiTag v-if="member.override_version !== null" size="sm" variant="cyan">
                覆写 v{{ member.override_version }}
              </UiTag>
              <UiTag v-if="member.account_kind === 'special_account'" size="sm" variant="accent">
                特殊账号
              </UiTag>
              <UiTag v-if="member.is_override_deleted" size="sm" variant="danger">
                本群已隐藏
              </UiTag>
              <UiTag v-else-if="member.qq_ids.length === 0" size="sm" variant="warn">
                0 活跃 QQ
              </UiTag>
              <UiTag v-if="member.locked_level > 0" size="sm" variant="warn">
                锁 Lv.{{ member.locked_level }}
              </UiTag>
            </template>
          </div>
          <p v-if="mode === 'edit' && member" class="drawer-sub mono">
            {{ member.id }} · 归属：{{ formatMemberScopeLabel(member.owner_scope) }} · 视图：{{ formatMemberScopeLabel(viewScope) }}
          </p>
          <p v-else class="drawer-sub">
            目标作用域：{{ formatMemberScopeLabel(createForm.scope) }}
          </p>
        </div>
        <div class="drawer-head__actions">
          <UiButton
            v-if="mode === 'edit'"
            size="sm"
            variant="ghost"
            icon="RefreshCw"
            :loading="loadingDetail"
            title="重新加载"
            @click="emit('reload')"
          />
          <UiButton size="sm" variant="ghost" icon="X" title="关闭" @click="emit('close')" />
        </div>
      </div>

      <div class="drawer-body">
        <!-- Create Mode -->
        <template v-if="mode === 'create'">
          <div v-if="createError" class="soft-note soft-note--danger" role="alert">{{ createError }}</div>

          <div v-if="createNeedsSudo" class="sudo-hint" :class="{ 'sudo-hint--active': sudo.active }">
            <UiIcon :name="sudo.active ? 'ShieldCheck' : 'Lock'" :size="14" />
            <span>
              {{ sudo.active
                ? '当前 Sudo 会话有效，高危建档可直接提交。'
                : '创建特殊账号或全局多 QQ 成员需 TOTP Sudo 验证，提交时将弹出解锁窗。' }}
            </span>
          </div>

          <form class="drawer-form" @submit.prevent="submitCreate">
            <label class="form-field">
              <span>归属作用域</span>
              <select v-model="createForm.scope">
                <option value="global">全局档案（global）</option>
                <option v-for="s in groupScopes" :key="s.scope" :value="s.scope">
                  群 {{ s.scope }}
                </option>
              </select>
            </label>

            <div class="form-row-2">
              <label class="form-field">
                <span>规范名称（必填，≤ {{ NAME_MAX_LENGTH }} 字）</span>
                <input
                  v-model="createForm.canonical_name"
                  :maxlength="NAME_MAX_LENGTH"
                  placeholder="如：张三"
                  required
                />
              </label>

              <label class="form-field">
                <span>账号类型</span>
                <select v-model="createForm.account_kind">
                  <option value="person">群友（person）</option>
                  <option value="special_account">特殊账号（special_account，需 Sudo）</option>
                </select>
              </label>
            </div>

            <label class="form-field">
              <span>一句话简介（≤ {{ BIO_MAX_LENGTH }} 字）</span>
              <textarea
                v-model="createForm.bio"
                rows="2"
                :maxlength="BIO_MAX_LENGTH"
                placeholder="如：深圳后端；常聊本地 LLM"
              />
            </label>

            <label class="form-field">
              <span>绑定 QQ 号（逗号、空格或换行分隔，首项为主 QQ；可留空建 0-QQ 成员）</span>
              <input
                v-model="createForm.qqsText"
                class="mono"
                placeholder="如：10001, 10002"
              />
            </label>

            <label class="form-field">
              <span>别名列表（逗号分隔，每条 ≤ {{ ALIAS_MAX_LENGTH }} 字，禁止包含 *）</span>
              <input
                v-model="createForm.aliasesText"
                placeholder="如：老张, 张工"
              />
            </label>

            <label class="form-field">
              <span>锁定级别</span>
              <select v-model.number="createForm.locked_level">
                <option v-for="opt in LOCK_LEVEL_OPTIONS" :key="opt.value" :value="opt.value">
                  {{ opt.label }}
                </option>
              </select>
            </label>

            <div class="drawer-actions">
              <UiButton type="submit" variant="primary" icon="Plus" :loading="creating">
                创建成员档案
              </UiButton>
              <UiButton type="button" variant="ghost" @click="emit('close')">取消</UiButton>
            </div>
          </form>
        </template>

        <!-- Edit Mode -->
        <template v-else-if="member">
          <div v-if="conflictError" class="soft-note soft-note--danger conflict-note" role="alert">
            <span>{{ conflictError }}</span>
            <UiButton size="sm" variant="ghost" icon="RefreshCw" @click="emit('reload')">
              重新加载最新版本
            </UiButton>
          </div>
          <div v-if="actionError" class="soft-note soft-note--danger" role="alert">{{ actionError }}</div>

          <div
            v-if="showEditSudoHint"
            class="sudo-hint"
            :class="{ 'sudo-hint--active': sudo.active }"
          >
            <UiIcon :name="sudo.active ? 'ShieldCheck' : 'Lock'" :size="14" />
            <span>
              {{ sudo.active
                ? '当前 Sudo 会话有效，针对特殊账号/全局高危变更可直接提交。'
                : '涉及特殊账号、全局多 QQ 绑定或全局删档时，提交将触发 TOTP Sudo 验证。' }}
            </span>
          </div>

          <div v-if="isGroupOverride && member.has_override" class="override-banner">
            <span>当前正在以群视图覆写全局成员（已存在群级覆写）。</span>
            <UiButton
              size="sm"
              variant="ghost"
              icon="RotateCcw"
              :loading="resettingOverride"
              @click="onResetOverride"
            >
              恢复全局继承
            </UiButton>
          </div>

          <!-- 1. 标量字段编辑 -->
          <section class="drawer-section">
            <div class="section-head">
              <h4>基础信息</h4>
              <span class="section-meta mono">期望版本 v{{ expectedVersion }}</span>
            </div>

            <form class="drawer-form" @submit.prevent="saveScalars">
              <div
                class="form-field"
                :class="{ 'field--overridden': Boolean(member.inherited?.canonical_name_overridden) }"
              >
                <div class="field-label-row">
                  <label for="mp-edit-name">
                    规范名称（≤ {{ NAME_MAX_LENGTH }} 字）
                    <span v-if="member.inherited?.canonical_name_overridden" class="override-badge">已覆写</span>
                  </label>
                  <button
                    v-if="member.inherited?.canonical_name_overridden"
                    type="button"
                    class="revert-link"
                    :disabled="savingScalars"
                    @click="revertScalarField('canonical_name')"
                  >
                    恢复继承
                  </button>
                </div>
                <input
                  id="mp-edit-name"
                  v-model="scalarForm.canonical_name"
                  :maxlength="NAME_MAX_LENGTH"
                  required
                />
                <small v-if="member.inherited" class="inherit-hint">
                  全局值：{{ member.inherited.canonical_name }}
                </small>
              </div>

              <div
                class="form-field"
                :class="{ 'field--overridden': Boolean(member.inherited?.bio_overridden) }"
              >
                <div class="field-label-row">
                  <label for="mp-edit-bio">
                    一句话简介（≤ {{ BIO_MAX_LENGTH }} 字）
                    <span v-if="member.inherited?.bio_overridden" class="override-badge">已覆写</span>
                  </label>
                  <button
                    v-if="member.inherited?.bio_overridden"
                    type="button"
                    class="revert-link"
                    :disabled="savingScalars"
                    @click="revertScalarField('bio')"
                  >
                    恢复继承
                  </button>
                </div>
                <textarea
                  id="mp-edit-bio"
                  v-model="scalarForm.bio"
                  rows="2"
                  :maxlength="BIO_MAX_LENGTH"
                  placeholder="留空保存表示清空简介"
                />
                <small v-if="member.inherited" class="inherit-hint">
                  全局值：{{ member.inherited.bio || '（空）' }}
                </small>
              </div>

              <div class="form-row-2">
                <div class="form-field">
                  <label for="mp-edit-kind">账号类型</label>
                  <select
                    id="mp-edit-kind"
                    v-model="scalarForm.account_kind"
                    :disabled="isGroupOverride"
                  >
                    <option value="person">群友（person）</option>
                    <option value="special_account">特殊账号（special_account）</option>
                  </select>
                  <small v-if="isGroupOverride" class="inherit-hint">
                    账号类型请在全局视图修改
                  </small>
                </div>

                <div
                  class="form-field"
                  :class="{ 'field--overridden': Boolean(member.inherited?.locked_level_overridden) }"
                >
                  <div class="field-label-row">
                    <label for="mp-edit-lock">
                      锁定级别
                      <span v-if="member.inherited?.locked_level_overridden" class="override-badge">已覆写</span>
                    </label>
                    <button
                      v-if="member.inherited?.locked_level_overridden"
                      type="button"
                      class="revert-link"
                      :disabled="savingScalars"
                      @click="revertScalarField('locked_level')"
                    >
                      恢复继承
                    </button>
                  </div>
                  <select id="mp-edit-lock" v-model.number="scalarForm.locked_level">
                    <option v-for="opt in LOCK_LEVEL_OPTIONS" :key="opt.value" :value="opt.value">
                      {{ opt.label }}
                    </option>
                  </select>
                  <small v-if="member.inherited" class="inherit-hint">
                    全局值：Lv.{{ member.inherited.locked_level }}
                  </small>
                </div>
              </div>

              <div class="drawer-actions">
                <UiButton
                  type="submit"
                  variant="primary"
                  size="sm"
                  icon="Save"
                  :loading="savingScalars"
                  :disabled="!scalarsDirty || savingScalars"
                >
                  保存基础信息
                </UiButton>
              </div>
            </form>
          </section>

          <!-- 2. QQ 绑定管理 -->
          <section class="drawer-section">
            <div class="section-head">
              <h4>QQ 绑定（{{ activeQQBindings.length }}）</h4>
              <span v-if="member.qq_ids.length === 0" class="warn-inline">0 活跃 QQ（运行期按名匹配）</span>
            </div>

            <div v-if="qqError" class="soft-note soft-note--danger" role="alert">{{ qqError }}</div>

            <ul v-if="activeQQBindings.length" class="qq-list">
              <li v-for="binding in activeQQBindings" :key="`${binding.scope_key}-${binding.qq_id}`" class="qq-row">
                <div class="qq-row__info">
                  <span class="mono qq-row__id">{{ binding.qq_id }}</span>
                  <UiTag v-if="binding.is_primary" size="sm" variant="success">主 QQ</UiTag>
                  <UiTag v-if="isGroupOverride && binding.scope_key === 'global'" size="sm" variant="info">
                    全局继承
                  </UiTag>
                </div>
                <div class="qq-row__actions">
                  <UiButton
                    v-if="!binding.is_primary"
                    size="sm"
                    variant="ghost"
                    :disabled="qqBusy"
                    @click="onSetPrimaryQQ(binding.qq_id)"
                  >
                    设为主 QQ
                  </UiButton>
                  <UiButton
                    size="sm"
                    variant="ghost"
                    icon="Trash2"
                    class="danger-text"
                    :disabled="qqBusy"
                    @click="onRemoveQQ(binding.qq_id)"
                  >
                    解绑
                  </UiButton>
                </div>
              </li>
            </ul>
            <p v-else class="empty-inline">暂无活跃 QQ 绑定。</p>

            <form class="inline-add-form" @submit.prevent="onAddQQ">
              <input
                v-model="newQQ"
                class="mono"
                placeholder="输入 5-12 位 QQ 号"
                :disabled="qqBusy"
              />
              <label class="inline-check">
                <input v-model="newQQPrimary" type="checkbox" :disabled="qqBusy" />
                主 QQ
              </label>
              <UiButton type="submit" size="sm" icon="Plus" :loading="qqBusy">添加 QQ</UiButton>
            </form>
          </section>

          <!-- 3. 别名 Chip 编辑器 -->
          <section class="drawer-section">
            <div class="section-head">
              <h4>显式别名（{{ activeAliases.length }}）</h4>
              <span class="section-meta">禁止包含通配符 *</span>
            </div>

            <div v-if="aliasError" class="soft-note soft-note--danger" role="alert">{{ aliasError }}</div>

            <div v-if="activeAliases.length" class="alias-chips">
              <span v-for="item in activeAliases" :key="`${item.scope_key}-${item.alias}`" class="alias-chip">
                <span>{{ item.alias }}</span>
                <em v-if="isGroupOverride && item.scope_key === 'global'" class="alias-chip__scope">全局</em>
                <button
                  type="button"
                  class="alias-chip__del"
                  :title="`移除别名 ${item.alias}`"
                  :disabled="aliasBusy"
                  @click="onRemoveAlias(item.alias)"
                >
                  <UiIcon name="X" :size="11" />
                </button>
              </span>
            </div>
            <p v-else class="empty-inline">暂无别名。</p>

            <form class="inline-add-form" @submit.prevent="onAddAlias">
              <input
                v-model="newAlias"
                :maxlength="ALIAS_MAX_LENGTH"
                placeholder="输入新别名（不含 *）"
                :disabled="aliasBusy"
              />
              <UiButton type="submit" size="sm" icon="Plus" :loading="aliasBusy">添加别名</UiButton>
            </form>
          </section>

          <!-- 4. 成员事实（member_facts） -->
          <section class="drawer-section">
            <div class="section-head">
              <h4>个体事实（{{ activeFacts.length }}）</h4>
              <span class="section-meta">单条 ≤ {{ FACT_MAX_LENGTH }} 字</span>
            </div>

            <div v-if="factError" class="soft-note soft-note--danger" role="alert">{{ factError }}</div>

            <ul v-if="activeFacts.length" class="fact-list">
              <li v-for="fact in activeFacts" :key="fact.id" class="fact-item">
                <template v-if="editingFactId === fact.id">
                  <div class="fact-edit-box">
                    <div class="form-row-2">
                      <select v-model="editFactForm.category" :disabled="factBusy">
                        <option v-for="opt in FACT_CATEGORY_OPTIONS" :key="opt.value" :value="opt.value">
                          {{ opt.label }}
                        </option>
                      </select>
                      <span class="section-meta mono">v{{ fact.version }}</span>
                    </div>
                    <textarea
                      v-model="editFactForm.content"
                      rows="2"
                      :maxlength="FACT_MAX_LENGTH"
                      :disabled="factBusy"
                    />
                    <div class="fact-edit-actions">
                      <UiButton size="sm" variant="primary" icon="Save" :loading="factBusy" @click="saveEditFact(fact)">
                        保存
                      </UiButton>
                      <UiButton size="sm" variant="ghost" :disabled="factBusy" @click="cancelEditFact">
                        取消
                      </UiButton>
                    </div>
                  </div>
                </template>
                <template v-else>
                  <div class="fact-item__top">
                    <UiTag size="sm" variant="info">{{ FACT_CATEGORY_LABELS[fact.category] || fact.category }}</UiTag>
                    <span class="fact-item__content">{{ fact.content }}</span>
                  </div>
                  <div class="fact-item__meta">
                    <span class="fact-source-badge">
                      {{ formatFactSourceBadge(fact.writer, fact.source_kind) }}
                    </span>
                    <span v-if="fact.source_message_id" class="mono">msg:{{ fact.source_message_id }}</span>
                    <span v-if="fact.updated_at || fact.created_at" class="mono">
                      {{ formatFactTimestamp(fact.updated_at || fact.created_at) }}
                    </span>
                    <span class="mono">v{{ fact.version }}</span>
                    <span v-if="isGroupOverride && fact.scope_key === 'global'" class="fact-scope-tag">全局</span>
                    <div class="fact-item__actions">
                      <UiButton size="sm" variant="ghost" icon="Pencil" :disabled="factBusy" @click="startEditFact(fact)" />
                      <UiButton
                        size="sm"
                        variant="ghost"
                        icon="Trash2"
                        class="danger-text"
                        :disabled="factBusy"
                        @click="onDeleteFact(fact)"
                      />
                    </div>
                  </div>
                </template>
              </li>
            </ul>
            <p v-else class="empty-inline">暂无活跃个体事实。</p>

            <form class="fact-add-form" @submit.prevent="onAddFact">
              <div class="form-row-2">
                <select v-model="newFact.category" :disabled="factBusy" aria-label="事实分类">
                  <option v-for="opt in FACT_CATEGORY_OPTIONS" :key="opt.value" :value="opt.value">
                    {{ opt.label }}
                  </option>
                </select>
                <input
                  v-model="newFact.fact_key"
                  class="mono"
                  placeholder="可选 fact_key（用于幂等去重）"
                  maxlength="48"
                  :disabled="factBusy"
                />
              </div>
              <div class="inline-add-form">
                <input
                  v-model="newFact.content"
                  :maxlength="FACT_MAX_LENGTH"
                  placeholder="新增一条个体事实（≤ 120 字）"
                  :disabled="factBusy"
                />
                <UiButton type="submit" size="sm" icon="Plus" :loading="factBusy">添加事实</UiButton>
              </div>
            </form>
          </section>

          <!-- 5. 危险操作 -->
          <section class="drawer-section drawer-section--danger">
            <div class="danger-row">
              <div>
                <strong>{{ isGroupOverride ? '在本群隐藏该全局成员' : '删除成员档案' }}</strong>
                <p class="danger-desc">
                  {{ isGroupOverride
                    ? '仅在本群写入隐藏墓碑，不影响全局档案与其他群；后续可点击「恢复全局继承」还原。'
                    : (member.owner_scope === 'global' || member.account_kind === 'special_account'
                      ? '将软删除该成员档案（需 TOTP Sudo 确认）。'
                      : '将软删除该本群成员档案，运行期快照立即生效。') }}
                </p>
              </div>
              <UiButton
                variant="danger"
                size="sm"
                icon="Trash2"
                :loading="deleting"
                @click="onDeleteMember"
              >
                {{ isGroupOverride ? '本群隐藏' : '删除档案' }}
              </UiButton>
            </div>
          </section>
        </template>
      </div>
    </aside>
  </div>
</template>

<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import UiButton from '../ui/UiButton.vue'
import UiIcon from '../ui/UiIcon.vue'
import UiTag from '../ui/UiTag.vue'
import { ApiError } from '../../api/index'
import {
  addMemberAlias,
  addMemberFact,
  addMemberQQ,
  createMemberProfile,
  deleteMemberAlias,
  deleteMemberFact,
  deleteMemberProfile,
  deleteMemberQQ,
  patchMemberFact,
  patchMemberProfile,
  resetMemberProfileOverride,
  setPrimaryMemberQQ,
  type AccountKind,
  type EffectiveMember,
  type FactCategory,
  type MemberFactRecord,
  type MemberScopeSummary,
} from '../../api/memberProfiles'
import {
  ALIAS_MAX_LENGTH,
  BIO_MAX_LENGTH,
  FACT_CATEGORY_LABELS,
  FACT_CATEGORY_OPTIONS,
  FACT_MAX_LENGTH,
  LOCK_LEVEL_OPTIONS,
  NAME_MAX_LENGTH,
  formatFactSourceBadge,
  formatFactTimestamp,
  formatMemberScopeLabel,
  memberExpectedVersion,
  memberNeedsSudoHint,
  validateAliasInput,
  validateQQInput,
} from '../../lib/memberProfiles'
import { useAuth } from '../../composables/useAuth'
import { toast } from '../../toast'

export interface CreatePrefill {
  scope?: string
  canonical_name?: string
  qq_id?: string
}

const props = defineProps<{
  mode: 'create' | 'edit'
  viewScope: string
  member: EffectiveMember | null
  scopes: MemberScopeSummary[]
  loadingDetail?: boolean
  prefill?: CreatePrefill | null
}>()

const emit = defineEmits<{
  close: []
  reload: []
  updated: [member: EffectiveMember]
  created: [member: EffectiveMember]
  deleted: [memberId: string]
}>()

const { sudo } = useAuth()

const groupScopes = computed(() => props.scopes.filter(s => !s.global))

// ── Create state ────────────────────────────────────────────────────────────
const createForm = reactive({
  scope: props.prefill?.scope || props.viewScope || 'global',
  canonical_name: props.prefill?.canonical_name || '',
  account_kind: 'person' as AccountKind,
  bio: '',
  qqsText: props.prefill?.qq_id || '',
  aliasesText: '',
  locked_level: 0,
})
const creating = ref(false)
const createError = ref<string | null>(null)

watch(
  () => [props.mode, props.viewScope, props.prefill] as const,
  ([mode, viewScope, prefill]) => {
    if (mode !== 'create') return
    createError.value = null
    createForm.scope = prefill?.scope || viewScope || 'global'
    createForm.canonical_name = prefill?.canonical_name || ''
    createForm.account_kind = 'person'
    createForm.bio = ''
    createForm.qqsText = prefill?.qq_id || ''
    createForm.aliasesText = ''
    createForm.locked_level = 0
  },
  { immediate: true },
)

const createNeedsSudo = computed(() => {
  if (createForm.account_kind === 'special_account') return true
  if (createForm.scope === 'global') {
    const qqs = parseTokenList(createForm.qqsText)
    if (qqs.length > 1) return true
  }
  return false
})

function parseTokenList(raw: string): string[] {
  return [...new Set(raw.split(/[\s,，;；]+/).map(s => s.trim()).filter(Boolean))]
}

async function submitCreate() {
  createError.value = null
  const name = createForm.canonical_name.trim()
  if (!name) {
    createError.value = '规范名称不能为空'
    return
  }
  const qqIds = parseTokenList(createForm.qqsText)
  for (const qq of qqIds) {
    const err = validateQQInput(qq)
    if (err) {
      createError.value = `QQ ${qq} 无效：${err}`
      return
    }
  }
  const aliases = parseTokenList(createForm.aliasesText)
  for (const alias of aliases) {
    const err = validateAliasInput(alias)
    if (err) {
      createError.value = `别名「${alias}」无效：${err}`
      return
    }
  }
  creating.value = true
  try {
    const created = await createMemberProfile({
      scope: createForm.scope,
      canonical_name: name,
      account_kind: createForm.account_kind,
      bio: createForm.bio.trim(),
      qq_ids: qqIds,
      aliases,
      locked_level: createForm.locked_level,
    })
    toast(`已创建成员档案「${created.canonical_name}」`)
    emit('created', created)
  } catch (err: unknown) {
    createError.value = (err as Error).message || '创建失败'
  } finally {
    creating.value = false
  }
}

// ── Edit state ──────────────────────────────────────────────────────────────
const scalarForm = reactive({
  canonical_name: '',
  bio: '',
  account_kind: 'person' as AccountKind,
  locked_level: 0,
})
const savingScalars = ref(false)
const resettingOverride = ref(false)
const deleting = ref(false)
const conflictError = ref<string | null>(null)
const actionError = ref<string | null>(null)

const qqBusy = ref(false)
const qqError = ref<string | null>(null)
const newQQ = ref('')
const newQQPrimary = ref(false)

const aliasBusy = ref(false)
const aliasError = ref<string | null>(null)
const newAlias = ref('')

const factBusy = ref(false)
const factError = ref<string | null>(null)
const newFact = reactive({
  category: 'general' as FactCategory,
  fact_key: '',
  content: '',
})
const editingFactId = ref<number | null>(null)
const editFactForm = reactive({
  category: 'general' as string,
  content: '',
})

const isGroupOverride = computed(
  () => Boolean(props.member && props.member.owner_scope === 'global' && props.viewScope !== 'global'),
)

const expectedVersion = computed(() => (props.member ? memberExpectedVersion(props.member) : 1))

const showEditSudoHint = computed(() =>
  Boolean(props.member && memberNeedsSudoHint(props.member, props.viewScope)),
)

const activeQQBindings = computed(() =>
  (props.member?.qq_bindings || []).filter(b => b.status === 'active'),
)

const activeAliases = computed(() =>
  (props.member?.aliases || []).filter(a => a.status === 'active'),
)

const activeFacts = computed(() =>
  (props.member?.facts || []).filter(f => f.status === 'active'),
)

const scalarsDirty = computed(() => {
  const m = props.member
  if (!m) return false
  return (
    scalarForm.canonical_name !== m.canonical_name
    || scalarForm.bio !== m.bio
    || (!isGroupOverride.value && scalarForm.account_kind !== m.account_kind)
    || scalarForm.locked_level !== m.locked_level
  )
})

function syncScalarForm(m: EffectiveMember | null) {
  conflictError.value = null
  actionError.value = null
  qqError.value = null
  aliasError.value = null
  factError.value = null
  editingFactId.value = null
  if (!m) return
  scalarForm.canonical_name = m.canonical_name
  scalarForm.bio = m.bio
  scalarForm.account_kind = m.account_kind
  scalarForm.locked_level = m.locked_level
}

watch(() => props.member, syncScalarForm, { immediate: true })

function handleMutationError(err: unknown, targetError: { value: string | null }) {
  if (err instanceof ApiError && err.status === 409) {
    conflictError.value = err.message || '版本或唯一性冲突，请重新加载最新版本后重试。'
    targetError.value = null
    return
  }
  targetError.value = (err as Error).message || '操作失败'
}

async function saveScalars() {
  const m = props.member
  if (!m || !scalarsDirty.value) return
  actionError.value = null
  conflictError.value = null
  const body: Parameters<typeof patchMemberProfile>[1] = {
    scope: props.viewScope,
    expected_version: expectedVersion.value,
  }
  if (scalarForm.canonical_name !== m.canonical_name) {
    body.canonical_name = scalarForm.canonical_name.trim()
  }
  if (scalarForm.bio !== m.bio) {
    body.bio = scalarForm.bio
  }
  if (!isGroupOverride.value && scalarForm.account_kind !== m.account_kind) {
    body.account_kind = scalarForm.account_kind
  }
  if (scalarForm.locked_level !== m.locked_level) {
    body.locked_level = scalarForm.locked_level
  }
  savingScalars.value = true
  try {
    const updated = await patchMemberProfile(m.id, body)
    toast('已保存基础信息')
    emit('updated', updated)
  } catch (err: unknown) {
    handleMutationError(err, actionError)
  } finally {
    savingScalars.value = false
  }
}

async function revertScalarField(field: 'canonical_name' | 'bio' | 'locked_level') {
  const m = props.member
  if (!m) return
  actionError.value = null
  conflictError.value = null
  savingScalars.value = true
  try {
    const updated = await patchMemberProfile(m.id, {
      scope: props.viewScope,
      expected_version: expectedVersion.value,
      [field]: null,
    })
    toast('已恢复全局继承')
    emit('updated', updated)
  } catch (err: unknown) {
    handleMutationError(err, actionError)
  } finally {
    savingScalars.value = false
  }
}

async function onResetOverride() {
  const m = props.member
  if (!m) return
  if (!confirm(`确定清除「${m.canonical_name}」在群 ${props.viewScope} 的全部覆写并恢复全局继承？`)) return
  resettingOverride.value = true
  actionError.value = null
  conflictError.value = null
  try {
    const updated = await resetMemberProfileOverride(m.id, props.viewScope)
    toast('已恢复全局继承')
    emit('updated', updated)
  } catch (err: unknown) {
    handleMutationError(err, actionError)
  } finally {
    resettingOverride.value = false
  }
}

async function onAddQQ() {
  const m = props.member
  if (!m) return
  qqError.value = null
  const err = validateQQInput(newQQ.value)
  if (err) {
    qqError.value = err
    return
  }
  qqBusy.value = true
  try {
    const updated = await addMemberQQ(m.id, {
      scope: props.viewScope,
      qq_id: newQQ.value.trim(),
      is_primary: newQQPrimary.value,
    })
    newQQ.value = ''
    newQQPrimary.value = false
    toast('已绑定 QQ')
    emit('updated', updated)
  } catch (e: unknown) {
    qqError.value = (e as Error).message || '绑定 QQ 失败'
  } finally {
    qqBusy.value = false
  }
}

async function onSetPrimaryQQ(qqId: string) {
  const m = props.member
  if (!m) return
  qqError.value = null
  qqBusy.value = true
  try {
    const updated = await setPrimaryMemberQQ(m.id, qqId, props.viewScope)
    toast(`已将 ${qqId} 设为主 QQ`)
    emit('updated', updated)
  } catch (e: unknown) {
    qqError.value = (e as Error).message || '设置主 QQ 失败'
  } finally {
    qqBusy.value = false
  }
}

async function onRemoveQQ(qqId: string) {
  const m = props.member
  if (!m) return
  if (!confirm(`确定解绑 QQ ${qqId}？`)) return
  qqError.value = null
  qqBusy.value = true
  try {
    const updated = await deleteMemberQQ(m.id, qqId, props.viewScope)
    toast(`已解绑 QQ ${qqId}`)
    emit('updated', updated)
  } catch (e: unknown) {
    qqError.value = (e as Error).message || '解绑失败'
  } finally {
    qqBusy.value = false
  }
}

async function onAddAlias() {
  const m = props.member
  if (!m) return
  aliasError.value = null
  const err = validateAliasInput(newAlias.value)
  if (err) {
    aliasError.value = err
    return
  }
  aliasBusy.value = true
  try {
    const updated = await addMemberAlias(m.id, {
      scope: props.viewScope,
      alias: newAlias.value.trim(),
    })
    newAlias.value = ''
    toast('已添加别名')
    emit('updated', updated)
  } catch (e: unknown) {
    aliasError.value = (e as Error).message || '添加别名失败'
  } finally {
    aliasBusy.value = false
  }
}

async function onRemoveAlias(alias: string) {
  const m = props.member
  if (!m) return
  aliasError.value = null
  aliasBusy.value = true
  try {
    const updated = await deleteMemberAlias(m.id, alias, props.viewScope)
    toast(`已移除别名「${alias}」`)
    emit('updated', updated)
  } catch (e: unknown) {
    aliasError.value = (e as Error).message || '移除别名失败'
  } finally {
    aliasBusy.value = false
  }
}

async function onAddFact() {
  const m = props.member
  if (!m) return
  factError.value = null
  const content = newFact.content.trim()
  if (!content) {
    factError.value = '事实内容不能为空'
    return
  }
  if (content.length > FACT_MAX_LENGTH) {
    factError.value = `事实内容不能超过 ${FACT_MAX_LENGTH} 字`
    return
  }
  factBusy.value = true
  try {
    const updated = await addMemberFact(m.id, {
      scope: props.viewScope,
      content,
      category: newFact.category,
      fact_key: newFact.fact_key.trim(),
    })
    newFact.content = ''
    newFact.fact_key = ''
    toast('已添加事实')
    emit('updated', updated)
  } catch (e: unknown) {
    factError.value = (e as Error).message || '添加事实失败'
  } finally {
    factBusy.value = false
  }
}

function startEditFact(fact: MemberFactRecord) {
  factError.value = null
  editingFactId.value = fact.id
  editFactForm.category = fact.category || 'general'
  editFactForm.content = fact.content
}

function cancelEditFact() {
  editingFactId.value = null
}

async function saveEditFact(fact: MemberFactRecord) {
  const m = props.member
  if (!m) return
  factError.value = null
  const content = editFactForm.content.trim()
  if (!content) {
    factError.value = '事实内容不能为空'
    return
  }
  factBusy.value = true
  try {
    const updated = await patchMemberFact(m.id, fact.id, {
      scope: props.viewScope,
      expected_version: fact.version,
      content,
      category: editFactForm.category,
    })
    editingFactId.value = null
    toast('已更新事实')
    emit('updated', updated)
  } catch (e: unknown) {
    handleMutationError(e, factError)
  } finally {
    factBusy.value = false
  }
}

async function onDeleteFact(fact: MemberFactRecord) {
  const m = props.member
  if (!m) return
  if (!confirm(`确定删除该条事实？\n「${fact.content}」`)) return
  factError.value = null
  factBusy.value = true
  try {
    const updated = await deleteMemberFact(m.id, fact.id, props.viewScope, fact.version)
    toast('已删除事实')
    emit('updated', updated)
  } catch (e: unknown) {
    handleMutationError(e, factError)
  } finally {
    factBusy.value = false
  }
}

async function onDeleteMember() {
  const m = props.member
  if (!m) return
  const msg = isGroupOverride.value
    ? `确定在群 ${props.viewScope} 中隐藏全局成员「${m.canonical_name}」？`
    : `确定删除成员档案「${m.canonical_name}」（${formatMemberScopeLabel(props.viewScope)}）？`
  if (!confirm(msg)) return
  deleting.value = true
  actionError.value = null
  conflictError.value = null
  try {
    await deleteMemberProfile(m.id, props.viewScope, expectedVersion.value)
    toast(isGroupOverride.value ? '已在本群隐藏该成员' : '已删除成员档案')
    emit('deleted', m.id)
  } catch (e: unknown) {
    handleMutationError(e, actionError)
  } finally {
    deleting.value = false
  }
}
</script>

<style scoped>
.drawer-backdrop {
  position: fixed;
  inset: 0;
  z-index: 60;
  background: var(--qq-overlay);
  display: flex;
  justify-content: flex-end;
}

.detail-drawer {
  width: min(560px, 100vw);
  height: 100%;
  background: var(--qq-surface);
  border-left: 1px solid var(--qq-border);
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
  flex-shrink: 0;
}

.drawer-head__main {
  min-width: 0;
}

.drawer-head__title-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}

.drawer-head h3 {
  margin: 0;
  font-size: var(--qq-text-md);
}

.drawer-head__actions {
  display: flex;
  align-items: center;
  gap: 4px;
  flex-shrink: 0;
}

.drawer-sub {
  margin: 4px 0 0;
  font-size: var(--qq-text-xs);
  color: var(--qq-text-muted);
  overflow-wrap: anywhere;
}

.drawer-body {
  padding: 16px 20px 28px;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.conflict-note {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}

.sudo-hint {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 12px;
  border-radius: var(--qq-radius-md);
  border: 1px solid var(--qq-warn);
  background: var(--qq-warn-soft);
  color: var(--qq-text);
  font-size: var(--qq-text-xs);
}

.sudo-hint--active {
  border-color: var(--qq-success);
  background: var(--qq-success-soft);
}

.override-banner {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
  padding: 8px 12px;
  border-radius: var(--qq-radius-md);
  border: 1px solid var(--qq-primary-border);
  background: var(--qq-primary-soft);
  font-size: var(--qq-text-xs);
}

.drawer-section {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 14px;
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-card);
  background: var(--qq-surface-elevated);
}

.drawer-section--danger {
  border-color: var(--qq-danger);
  background: var(--qq-danger-soft);
}

.section-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.section-head h4 {
  margin: 0;
  font-size: var(--qq-text-sm);
  font-weight: 600;
}

.section-meta {
  font-size: var(--qq-text-xs);
  color: var(--qq-text-muted);
}

.warn-inline {
  font-size: var(--qq-text-xs);
  color: var(--qq-warn);
  font-weight: 500;
}

.drawer-form {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.form-row-2 {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
}

.form-field {
  display: flex;
  flex-direction: column;
  gap: 5px;
  font-size: var(--qq-text-xs);
  color: var(--qq-text-muted);
}

.form-field.field--overridden {
  padding: 8px 10px;
  border-radius: var(--qq-radius-md);
  border: 1px solid var(--qq-primary-border);
  background: var(--qq-primary-soft);
}

.field-label-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.field-label-row label {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.override-badge {
  display: inline-flex;
  align-items: center;
  padding: 1px 6px;
  border-radius: var(--qq-radius-full);
  background: var(--qq-primary);
  color: var(--qq-on-primary);
  font-size: 10px;
  font-weight: 600;
}

.revert-link {
  border: none;
  background: transparent;
  color: var(--qq-primary-ink);
  font: inherit;
  font-size: var(--qq-text-xs);
  cursor: pointer;
  text-decoration: underline;
  padding: 0;
}

.revert-link:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.inherit-hint {
  color: var(--qq-text-muted);
  font-size: 11px;
}

.form-field input,
.form-field select,
.form-field textarea,
.inline-add-form input,
.fact-add-form select,
.fact-add-form input,
.fact-edit-box select,
.fact-edit-box textarea {
  width: 100%;
  padding: 7px 10px;
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-md);
  background: var(--qq-bg);
  color: var(--qq-text);
  font: inherit;
  font-size: var(--qq-text-sm);
}

.drawer-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.qq-list,
.fact-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.qq-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 6px 10px;
  border-radius: var(--qq-radius-md);
  background: var(--qq-surface);
  border: 1px solid var(--qq-border-soft);
}

.qq-row__info {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.qq-row__id {
  font-size: var(--qq-text-sm);
  font-weight: 600;
}

.qq-row__actions {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}

.inline-add-form {
  display: flex;
  align-items: center;
  gap: 8px;
}

.inline-add-form input {
  flex: 1;
  min-width: 0;
}

.inline-check {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: var(--qq-text-xs);
  color: var(--qq-text);
  white-space: nowrap;
}

.alias-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.alias-chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 3px 8px;
  border-radius: var(--qq-radius-full);
  background: var(--qq-surface);
  border: 1px solid var(--qq-border);
  font-size: var(--qq-text-xs);
}

.alias-chip__scope {
  font-style: normal;
  font-size: 10px;
  color: var(--qq-text-muted);
}

.alias-chip__del {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 16px;
  height: 16px;
  border: none;
  border-radius: 50%;
  background: transparent;
  color: var(--qq-text-muted);
  cursor: pointer;
  padding: 0;
}

.alias-chip__del:hover:not(:disabled) {
  background: var(--qq-danger-soft);
  color: var(--qq-danger);
}

.fact-item {
  padding: 8px 10px;
  border-radius: var(--qq-radius-md);
  background: var(--qq-surface);
  border: 1px solid var(--qq-border-soft);
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.fact-item__top {
  display: flex;
  align-items: flex-start;
  gap: 8px;
}

.fact-item__content {
  font-size: var(--qq-text-sm);
  line-height: 1.5;
  overflow-wrap: anywhere;
}

.fact-item__meta {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px 10px;
  font-size: 11px;
  color: var(--qq-text-muted);
}

.fact-source-badge {
  padding: 1px 6px;
  border-radius: var(--qq-radius-sm);
  background: var(--qq-surface-strong);
  color: var(--qq-text);
}

.fact-scope-tag {
  color: var(--qq-primary-ink);
}

.fact-item__actions {
  margin-left: auto;
  display: inline-flex;
  align-items: center;
  gap: 2px;
}

.fact-edit-box,
.fact-add-form {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.fact-edit-actions {
  display: flex;
  gap: 6px;
}

.empty-inline {
  margin: 0;
  font-size: var(--qq-text-xs);
  color: var(--qq-text-muted);
}

.danger-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.danger-desc {
  margin: 4px 0 0;
  font-size: var(--qq-text-xs);
  color: var(--qq-text-muted);
}

.danger-text {
  color: var(--qq-danger);
}

.mono {
  font-family: var(--qq-font-mono);
}

@media (max-width: 600px) {
  .form-row-2 {
    grid-template-columns: 1fr;
  }
}
</style>
