<template>
  <div>
    <UiPageHeader title="规则开关与试跑" subtitle="按群开关文本彩蛋、语境规则、接龙与作息检测；规则定义在「TOML 配置」页编辑 chat_rules.toml">
      <template #actions>
        <UiTag v-if="timezoneSummary" size="sm" :variant="timezoneSummary.enabled ? 'success' : 'info'">
          作息检测：{{ timezoneSummary.enabled ? `全局已启用 (${timezoneSummary.wake_target} / ${timezoneSummary.sleep_target})` : '全局未启用' }}
        </UiTag>
        <UiButton icon="RefreshCw" :loading="loading" @click="load">刷新</UiButton>
      </template>
    </UiPageHeader>

    <div v-if="error" class="soft-note soft-note--danger rules-error" role="alert">{{ error }}</div>
    <UiLoading v-if="!loaded && loading" />

    <div v-else-if="loaded">
      <!-- 规则试跑（只读 Dry-Run） -->
      <UiCard padding="md" shadow="sm" class="dry-run-card">
        <div class="dry-run-head">
          <div class="dry-run-head__title">
            <span class="section-title">规则试跑（Dry-Run）</span>
            <UiInfoTip text="纯只读测试：输入一条模拟消息即可查看命中哪条规则、捕获组值、以及为什么被跳过（禁用/黑名单/优先级/作息过滤）。不修改掷骰状态、不扣限流、不消耗 LLM。" />
          </div>
          <UiTag size="sm" variant="info">
            {{ selectedGroup ? `按群 ${selectedGroup} 开关试跑` : '未选群（按全部启用试跑）' }}
          </UiTag>
        </div>

        <div class="dry-run-form">
          <div class="dry-run-inputs">
            <input
              v-model="dryRunText"
              type="text"
              class="dry-run-text"
              placeholder="输入要测试的消息文本，例如：早安 / 玩原神玩的"
              @keyup.enter="runDryTest"
            />
            <input
              v-model="dryRunSender"
              type="text"
              class="dry-run-sender"
              placeholder="发送者昵称（默认：测试用户）"
            />
            <UiButton icon="Play" :loading="dryRunning" :disabled="!dryRunText.trim()" @click="runDryTest">
              试跑
            </UiButton>
          </div>
          <textarea
            v-model="dryRunHistory"
            rows="2"
            class="dry-run-history"
            placeholder="可选：最近群聊历史（每行一条，用于测试 regex_context 语境规则）"
          />
        </div>

        <div v-if="dryRunError" class="soft-note soft-note--danger dry-run-msg">{{ dryRunError }}</div>

        <div v-if="dryRunResult" class="dry-run-result">
          <div class="dry-run-winner" :class="{ 'dry-run-winner--hit': !!dryRunResult.winner }">
            <template v-if="dryRunResult.winner">
              <div class="dry-run-winner__head">
                <UiTag size="sm" variant="success">最终胜出</UiTag>
                <span class="mono-name">{{ dryRunResult.winner.rule_name }}</span>
                <span class="muted-reason">{{ dryRunResult.winner.reason }}</span>
              </div>
              <div v-if="dryRunResult.winner.reply_preview" class="dry-run-preview">
                预览回复：<code>{{ dryRunResult.winner.reply_preview }}</code>
              </div>
            </template>
            <template v-else>
              <div class="dry-run-winner__head">
                <UiTag size="sm" variant="info">未触发回复</UiTag>
                <span class="muted-reason">无规则胜出（详见下方判定轨迹）</span>
              </div>
            </template>
          </div>

          <div v-if="allDryTraces.length" class="dry-run-traces">
            <div v-for="(trace, idx) in allDryTraces" :key="`${trace.category}-${trace.rule_name || idx}`" class="trace-row">
              <div class="trace-row__top">
                <UiTag size="sm" :variant="traceVariant(trace.status)">{{ traceLabel(trace.status) }}</UiTag>
                <UiTag size="sm" variant="cyan">{{ categoryLabel(trace.category) }}</UiTag>
                <span v-if="trace.rule_name" class="mono-name">{{ trace.rule_name }}</span>
                <span v-if="trace.priority !== null && trace.priority !== undefined" class="meta-chip">P{{ trace.priority }}</span>
                <span v-if="trace.probability !== null && trace.probability !== undefined" class="meta-chip">p={{ formatProb(trace.probability) }}</span>
              </div>
              <div class="trace-row__reason">{{ trace.reason }}</div>
              <div v-if="trace.matched_pattern" class="trace-row__detail">
                正则：<code>{{ trace.matched_pattern }}</code>
                <template v-if="trace.captures && (trace.captures.positional.length || Object.keys(trace.captures.named).length)">
                  · 捕获：<code>{{ JSON.stringify(trace.captures) }}</code>
                </template>
              </div>
              <div v-if="trace.reply_preview" class="trace-row__detail">
                回复：<code>{{ trace.reply_preview }}</code>
              </div>
            </div>
          </div>
        </div>
      </UiCard>

      <!-- 群组选择栏 -->
      <div class="toolbar">
        <label>
          群组
          <select v-model="selectedGroup">
            <option value="">— 选择群组 —</option>
            <option v-for="gid in allGroups" :key="gid" :value="gid">{{ gid }}</option>
          </select>
        </label>
        <label>
          手动添加
          <UiInfoTip text="群组下拉只列出 bot 已知的群；这里可以手动输入群号，为尚未有过消息的群预先配置开关。群号需为 5–12 位纯数字。" />
          <input v-model="newGroupId" placeholder="输入 5–12 位群号" @keyup.enter="addGroup" />
        </label>
        <UiButton icon="Plus" @click="addGroup">添加</UiButton>
      </div>

      <template v-if="selectedGroup">
        <div class="rules-head">
          <div class="rules-head__title">
            <span class="section-title">规则列表</span>
            <UiInfoTip text="开关按群记录禁用名单，默认全部启用，持久化在 data/rule_switch.json。注意：作息检测还受 chat_rules.toml 中 [timezone].enabled 全局开关控制。" />
            <UiTag size="sm" variant="info">
              已启用 {{ enabledCount }} · 已禁用 {{ disabledCount }}
            </UiTag>
          </div>
          <div class="rules-head__filters">
            <div class="category-tabs">
              <button
                v-for="tab in categoryTabs"
                :key="tab.key"
                type="button"
                class="category-tab"
                :class="{ 'category-tab--active': selectedCategory === tab.key }"
                @click="selectedCategory = tab.key"
              >
                {{ tab.label }} ({{ tab.count }})
              </button>
            </div>
            <input v-model="ruleSearch" type="search" placeholder="搜索规则名或限流桶..." class="rule-search" />
            <label class="only-disabled">
              <input v-model="onlyDisabled" type="checkbox" />
              <span>仅看已禁用</span>
            </label>
          </div>
        </div>

        <template v-if="groupedRules.length">
          <div v-for="group in groupedRules" :key="group.category" class="rule-group">
            <div class="rule-group__header">
              <span class="rule-group__title">{{ group.label }}</span>
              <UiTag size="sm" variant="info">{{ group.items.length }}</UiTag>
            </div>
            <div class="rule-grid">
              <UiCard
                v-for="rule in group.items"
                :key="rule.name"
                padding="sm"
                shadow="sm"
                class="rule-row"
                :class="{ 'rule-row--disabled': !isEnabled(rule.name) }"
              >
                <div class="rule-left">
                  <span class="rule-dot" :class="{ 'rule-dot--off': !isEnabled(rule.name) }" />
                  <div class="rule-info">
                    <span class="rule-name" :title="rule.name">{{ rule.name }}</span>
                    <div class="rule-meta">
                      <span v-if="rule.subtype" class="meta-chip">{{ rule.subtype }}</span>
                      <span v-if="rule.priority !== null" class="meta-chip">P{{ rule.priority }}</span>
                      <span v-if="rule.probability !== null" class="meta-chip">p={{ formatProb(rule.probability) }}</span>
                      <span v-if="rule.rate_limit_key" class="meta-chip" :title="`限流桶：${rule.rate_limit_key}`">{{ rule.rate_limit_key }}</span>
                    </div>
                  </div>
                </div>
                <UiToggle
                  :model-value="isEnabled(rule.name)"
                  :disabled="pendingRules.has(`${selectedGroup}:${rule.name}`)"
                  @update:model-value="toggle(rule.name)"
                />
              </UiCard>
            </div>
          </div>
        </template>
        <UiEmpty v-else compact icon="Search" title="没有符合条件的规则" />
      </template>
      <UiEmpty v-else icon="BookOpen" title="请先选择或添加一个群组以管理群级开关" />
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import UiPageHeader from '../components/ui/UiPageHeader.vue'
import UiCard from '../components/ui/UiCard.vue'
import UiButton from '../components/ui/UiButton.vue'
import UiTag from '../components/ui/UiTag.vue'
import UiToggle from '../components/ui/UiToggle.vue'
import UiLoading from '../components/ui/UiLoading.vue'
import UiEmpty from '../components/ui/UiEmpty.vue'
import UiInfoTip from '../components/ui/UiInfoTip.vue'
import {
  dryRunRules,
  fetchRules,
  updateRule,
  type DryRunTrace,
  type RuleCategory,
  type RuleDryRunResponse,
  type RuleMeta,
  type TimezoneSummary,
} from '../api/rules'
import { fetchKnownGroups } from '../api/groups'
import { toast } from '../toast'

const CATEGORY_ORDER: RuleCategory[] = ['text_rule', 'context_rule', 'chain_game', 'timezone', 'builtin']
const CATEGORY_LABELS: Record<string, string> = {
  text_rule: '文本规则',
  context_rule: '语境规则',
  chain_game: '接龙游戏',
  timezone: '作息检测',
  builtin: '内置模块',
}

const loaded = ref(false)
const loading = ref(false)
const error = ref<string | null>(null)
const disabled = ref<Record<string, string[]>>({})
const rulesMeta = ref<RuleMeta[]>([])
const timezoneSummary = ref<TimezoneSummary | null>(null)
const allGroups = ref<string[]>([])
const selectedGroup = ref('')
const newGroupId = ref('')
const ruleSearch = ref('')
const onlyDisabled = ref(false)
const selectedCategory = ref<'all' | RuleCategory>('all')
const pendingRules = reactive(new Set<string>())

// Dry-run state
const dryRunText = ref('')
const dryRunSender = ref('测试用户')
const dryRunHistory = ref('')
const dryRunning = ref(false)
const dryRunError = ref<string | null>(null)
const dryRunResult = ref<RuleDryRunResponse | null>(null)

const disabledSetForSelected = computed(() => new Set(disabled.value[selectedGroup.value] || []))
const disabledCount = computed(() =>
  rulesMeta.value.filter(rule => disabledSetForSelected.value.has(rule.name)).length,
)
const enabledCount = computed(() => rulesMeta.value.length - disabledCount.value)

const categoryTabs = computed(() => {
  const counts: Record<string, number> = {}
  for (const r of rulesMeta.value) {
    counts[r.category] = (counts[r.category] || 0) + 1
  }
  return [
    { key: 'all' as const, label: '全部', count: rulesMeta.value.length },
    ...CATEGORY_ORDER
      .filter(cat => (counts[cat] || 0) > 0)
      .map(cat => ({ key: cat, label: CATEGORY_LABELS[cat], count: counts[cat] || 0 })),
  ]
})

const filteredRules = computed(() => {
  const q = ruleSearch.value.trim().toLowerCase()
  return rulesMeta.value.filter((rule) => {
    if (selectedCategory.value !== 'all' && rule.category !== selectedCategory.value) return false
    if (onlyDisabled.value && !disabledSetForSelected.value.has(rule.name)) return false
    if (q) {
      const hay = `${rule.name} ${rule.rate_limit_key || ''} ${rule.subtype || ''}`.toLowerCase()
      if (!hay.includes(q)) return false
    }
    return true
  })
})

const groupedRules = computed(() => {
  const map = new Map<RuleCategory, RuleMeta[]>()
  for (const r of filteredRules.value) {
    const list = map.get(r.category) || []
    list.push(r)
    map.set(r.category, list)
  }
  return CATEGORY_ORDER
    .filter(cat => map.has(cat))
    .map(cat => ({
      category: cat,
      label: CATEGORY_LABELS[cat],
      items: map.get(cat)!,
    }))
})

const allDryTraces = computed<DryRunTrace[]>(() => {
  if (!dryRunResult.value) return []
  return [
    ...dryRunResult.value.chain_traces,
    ...dryRunResult.value.text_traces,
    ...dryRunResult.value.context_traces,
    dryRunResult.value.timezone,
  ]
})

function categoryLabel(cat: string): string {
  return CATEGORY_LABELS[cat] || cat
}

function formatProb(p: number): string {
  return Number.isInteger(p) ? String(p) : p.toFixed(2).replace(/0+$/, '').replace(/\.$/, '')
}

function traceLabel(status: string): string {
  const labels: Record<string, string> = {
    matched: '命中',
    disabled: '已禁用',
    global_disabled: '全局关闭',
    blocked_group: '黑名单拦截',
    shadowed: '优先级落败',
    context_unmet: '语境未满足',
    llm_judge_required: '需 LLM 判定',
    zero_probability: '概率为 0',
    excluded: '排除语境',
    too_long: '超长跳过',
    ambiguous: '起睡歧义',
    no_match: '未命中',
  }
  return labels[status] || status
}

function traceVariant(status: string): 'success' | 'warn' | 'danger' | 'info' | 'cyan' | 'accent' {
  if (status === 'matched') return 'success'
  if (status === 'llm_judge_required') return 'accent'
  if (status === 'disabled' || status === 'blocked_group' || status === 'excluded') return 'warn'
  return 'info'
}

async function load() {
  loading.value = true
  error.value = null
  try {
    const [r, k] = await Promise.all([fetchRules(), fetchKnownGroups()])
    disabled.value = r.disabled || {}
    timezoneSummary.value = r.timezone || null
    if (r.rules_meta && r.rules_meta.length) {
      rulesMeta.value = r.rules_meta
    } else {
      rulesMeta.value = (r.all_rules || []).map(name => ({
        name,
        category: 'builtin' as RuleCategory,
        subtype: null,
        priority: null,
        rate_limit_key: null,
        probability: null,
        patterns_count: null,
      }))
    }
    const merged = new Set([...Object.keys(disabled.value), ...(k.groups || [])])
    if (selectedGroup.value) merged.add(selectedGroup.value)
    allGroups.value = [...merged].sort()
    loaded.value = true
  } catch (e: unknown) {
    error.value = (e as Error).message
  } finally {
    loading.value = false
  }
}

onMounted(() => { load() })

function isEnabled(rule: string): boolean {
  return !disabledSetForSelected.value.has(rule)
}

function addGroup() {
  const gid = newGroupId.value.trim()
  if (!/^\d{5,12}$/.test(gid)) {
    toast('群号必须为 5–12 位纯数字', 'error')
    return
  }
  if (!allGroups.value.includes(gid)) {
    allGroups.value.push(gid)
    allGroups.value.sort()
  }
  if (!disabled.value[gid]) disabled.value[gid] = []
  selectedGroup.value = gid
  newGroupId.value = ''
}

async function runDryTest() {
  const text = dryRunText.value.trim()
  if (!text) return
  dryRunning.value = true
  dryRunError.value = null
  try {
    const recent = dryRunHistory.value
      .split('\n')
      .map(s => s.trim())
      .filter(Boolean)
      .slice(-20)
    dryRunResult.value = await dryRunRules({
      text,
      group_id: selectedGroup.value || null,
      sender_name: dryRunSender.value.trim() || '测试用户',
      recent_messages: recent,
    })
  } catch (e: unknown) {
    dryRunError.value = (e as Error).message
  } finally {
    dryRunning.value = false
  }
}

async function toggle(rule: string) {
  const gid = selectedGroup.value
  if (!gid) return
  const key = `${gid}:${rule}`
  if (pendingRules.has(key)) return
  const now = !(disabled.value[gid] || []).includes(rule)
  pendingRules.add(key)
  try {
    await updateRule(gid, rule, !now)
    if (!disabled.value[gid]) disabled.value[gid] = []
    if (now) {
      if (!disabled.value[gid].includes(rule)) disabled.value[gid].push(rule)
    } else {
      disabled.value[gid] = disabled.value[gid].filter(r => r !== rule)
    }
    toast(`${rule} 已${!now ? '启用' : '禁用'}`)
  } catch (e: unknown) {
    toast(`操作失败：${(e as Error).message}`, 'error')
  } finally {
    pendingRules.delete(key)
  }
}
</script>

<style scoped>
.rules-error { margin-bottom: var(--qq-gap-md); }

.dry-run-card { margin-bottom: var(--qq-gap-md); }
.dry-run-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: var(--qq-gap-sm);
  margin-bottom: var(--qq-gap-sm);
}
.dry-run-head__title {
  display: inline-flex;
  align-items: center;
  gap: var(--qq-gap-xs);
}
.dry-run-form {
  display: flex;
  flex-direction: column;
  gap: var(--qq-gap-xs);
}
.dry-run-inputs {
  display: flex;
  gap: var(--qq-gap-xs);
  flex-wrap: wrap;
}
.dry-run-text { flex: 2 1 280px; }
.dry-run-sender { flex: 0 1 160px; }
.dry-run-history {
  width: 100%;
  resize: vertical;
  font-size: var(--qq-text-sm);
}
.dry-run-msg { margin-top: var(--qq-gap-sm); }
.dry-run-result {
  margin-top: var(--qq-gap-md);
  display: flex;
  flex-direction: column;
  gap: var(--qq-gap-sm);
}
.dry-run-winner {
  padding: var(--qq-gap-sm) var(--qq-gap-md);
  border-radius: var(--qq-radius-card);
  border: 1px solid var(--qq-border);
  background: var(--qq-surface-muted, var(--qq-surface));
}
.dry-run-winner--hit {
  border-color: var(--qq-primary);
}
.dry-run-winner__head {
  display: flex;
  align-items: center;
  gap: var(--qq-gap-xs);
  flex-wrap: wrap;
}
.dry-run-preview {
  margin-top: 6px;
  font-size: var(--qq-text-sm);
}
.dry-run-traces {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.trace-row {
  padding: 8px 10px;
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-card);
  font-size: var(--qq-text-sm);
}
.trace-row__top {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
.trace-row__reason {
  margin-top: 4px;
  color: var(--qq-text-muted);
}
.trace-row__detail {
  margin-top: 4px;
  font-size: var(--qq-text-xs, 12px);
  color: var(--qq-text-muted);
  word-break: break-all;
}
.mono-name {
  font-family: var(--qq-font-mono);
  font-weight: 600;
}
.muted-reason {
  color: var(--qq-text-muted);
  font-size: var(--qq-text-sm);
}

.toolbar {
  display: flex;
  align-items: center;
  gap: var(--qq-gap-md);
  flex-wrap: wrap;
  margin-bottom: var(--qq-gap-md);
  padding: var(--qq-gap-sm) var(--qq-gap-md);
  background: var(--qq-surface);
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-card);
  box-shadow: var(--qq-shadow-card);
}
.toolbar label { display: flex; align-items: center; gap: var(--qq-gap-xs); color: var(--qq-text-muted); font-size: var(--qq-text-sm); }

.rules-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: var(--qq-gap-sm);
  margin-bottom: var(--qq-gap-md);
}
.rules-head__title {
  display: inline-flex;
  align-items: center;
  gap: var(--qq-gap-xs);
  flex-wrap: wrap;
}
.rules-head__filters {
  display: inline-flex;
  align-items: center;
  gap: var(--qq-gap-sm);
  flex-wrap: wrap;
}
.category-tabs {
  display: inline-flex;
  gap: 4px;
  flex-wrap: wrap;
}
.category-tab {
  padding: 4px 10px;
  border-radius: 999px;
  border: 1px solid var(--qq-border);
  background: var(--qq-surface);
  color: var(--qq-text-muted);
  font-size: var(--qq-text-xs, 12px);
  cursor: pointer;
}
.category-tab--active {
  border-color: var(--qq-primary);
  color: var(--qq-primary);
  font-weight: 600;
}
.rule-search { width: 220px; }
.only-disabled {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  color: var(--qq-text-muted);
  font-size: var(--qq-text-sm);
  cursor: pointer;
}

.rule-group { margin-bottom: var(--qq-gap-md); }
.rule-group__header {
  display: flex;
  align-items: center;
  gap: var(--qq-gap-xs);
  margin-bottom: var(--qq-gap-xs);
}
.rule-group__title {
  font-size: var(--qq-text-sm);
  font-weight: 600;
  color: var(--qq-text);
}

.rule-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
  gap: var(--qq-gap-sm);
}
.rule-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--qq-gap-sm);
  min-width: 0;
}
.rule-row--disabled .rule-name {
  color: var(--qq-text-muted);
}
.rule-left {
  display: flex;
  align-items: center;
  gap: var(--qq-gap-sm);
  min-width: 0;
  flex: 1;
}
.rule-info {
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
  flex: 1;
}
.rule-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}
.meta-chip {
  font-size: 11px;
  font-family: var(--qq-font-mono);
  color: var(--qq-text-muted);
  background: var(--qq-surface-muted, rgba(127, 127, 127, 0.1));
  padding: 1px 6px;
  border-radius: 4px;
  max-width: 140px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.rule-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--qq-primary);
  flex-shrink: 0;
}
.rule-dot--off {
  background: var(--qq-border-strong);
}
.rule-name {
  font-size: var(--qq-text-sm);
  font-family: var(--qq-font-mono);
  color: var(--qq-text);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
</style>
