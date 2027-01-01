<template>
  <div class="llm-config-view">
    <UiPageHeader title="LLM 全局配置中心" subtitle="负责渠道、参数、工具策略与版本发布；修改先存为草稿，应用到 Bot 后生效">
      <template #subtitle>
        <UiInfoTip text="所有编辑只影响草稿；应用后 Bot 拉取并编译新配置，进行中的对话继续用完旧配置。密钥始终只填环境变量名。" />
      </template>
      <template #actions>
        <UiButton icon="ShieldCheck" :disabled="!store.document.value || store.busy.value" @click="store.validate()">校验配置</UiButton>
        <UiButton icon="RefreshCw" :disabled="store.busy.value" @click="reload">重新读取</UiButton>
        <UiButton icon="Save" :disabled="!store.document.value || store.busy.value || !store.dirty.value || store.conflict.value" :loading="store.saving.value" @click="save">
          保存草稿<template v-if="store.dirty.value"> ●</template>
        </UiButton>
        <UiButton variant="primary" icon="Rocket" :title="applyDisabledTitle" :disabled="!store.document.value || store.busy.value || store.dirty.value || store.conflict.value || store.activeOperation.value" :loading="store.applying.value" @click="apply">应用到 Bot</UiButton>
      </template>
    </UiPageHeader>

    <div v-if="store.status.value" class="pipeline-strip" role="status">
      <div class="pipeline-step-group">
        <button class="pipeline-step" :class="{ warn: store.dirty.value }" title="点击查看发布与历史详情" @click="section = 'publish'">
          <span class="pipeline-step__label">草稿最后修改</span>
          <strong>{{ store.draftLabel.value }}</strong>
          <em v-if="store.dirty.value">有未保存改动</em>
        </button>
        <button
          type="button"
          class="note-trigger"
          title="为当前草稿版本设置自定义备注（Note）"
          @click="toggleQuickNote"
        >
          <UiIcon name="Tag" :size="12" />
          <span>{{ store.status.value.draft_version.note ? '改备注' : '加备注' }}</span>
        </button>
      </div>

      <UiIcon name="ArrowRight" :size="14" class="pipeline-strip__arrow" />

      <button class="pipeline-step" title="点击查看已发布快照" @click="section = 'publish'">
        <span class="pipeline-step__label">已发布版本</span>
        <strong>{{ store.publishedLabel.value }}</strong>
        <em v-if="!store.inSync.value" class="pipeline-step__diff">待发布更新</em>
      </button>

      <UiIcon name="ArrowRight" :size="14" class="pipeline-strip__arrow" />

      <button class="pipeline-step" :class="{ warn: !store.bot.value || store.botStale.value }" title="点击查看 Bot 运行时状态" @click="section = 'publish'">
        <span class="pipeline-step__label">Bot 实际运行</span>
        <strong>{{ store.botLoadedLabel.value }}</strong>
        <em v-if="!store.bot.value">未连接</em>
        <em v-else-if="store.botStale.value">心跳过期</em>
      </button>

      <div v-if="editingQuickNote" class="quick-note-bar">
        <input
          v-model="store.draftNote.value"
          class="quick-note-bar__input"
          maxlength="120"
          placeholder="输入版本备注，显示为 YYYY-MM-DD HH:mm (备注)"
          @keyup.enter="saveQuickNote"
          @keyup.esc="editingQuickNote = false"
        />
        <UiButton size="sm" variant="primary" :disabled="store.busy.value" @click="saveQuickNote">保存备注</UiButton>
        <UiButton size="sm" variant="ghost" @click="editingQuickNote = false">取消</UiButton>
      </div>

      <span v-if="store.operation.value && !store.isOperationFinished(store.operation.value.status)" class="pipeline-strip__active">
        <UiIcon name="Loader2" :size="13" class="spin" /> 配置任务执行中…
      </span>
    </div>

    <div v-if="store.error.value" class="notice notice--error" role="alert">
      <p>{{ store.error.value }}</p>
      <pre v-if="store.errorDetails.value">{{ JSON.stringify(store.errorDetails.value, null, 2) }}</pre>
    </div>

    <div v-if="store.conflict.value" class="notice notice--warn" role="alert">
      <p><strong>草稿已在别处被修改</strong>（另一个窗口或 CLI）。你当前的编辑已保留在页面上。</p>
      <div class="notice__actions">
        <UiButton size="sm" icon="Download" @click="downloadLocal">导出我的修改</UiButton>
        <UiButton size="sm" variant="danger" @click="discardLocal">放弃修改并读取最新</UiButton>
      </div>
    </div>

    <div v-if="store.validation.value" class="notice" :class="store.validation.value.valid ? 'notice--ok' : 'notice--warn'">
      <p>{{ store.validation.value.valid ? '配置校验通过。' : '校验发现以下警告：' }}</p>
      <p v-for="(warning, index) in store.validation.value.warnings" :key="index" class="notice__line">{{ configWarningText(warning) }}</p>
    </div>

    <p v-if="store.pollError.value" class="poll-error">状态刷新失败：{{ store.pollError.value }}；会自动重试。</p>

    <UiLoading v-if="store.loading.value && !store.document.value" />

    <div v-else-if="store.document.value" class="llm-config-layout">
      <aside class="side-nav" aria-label="LLM 配置分类导航">
        <div class="side-nav__scroll">
          <template v-for="group in NAV_GROUPS" :key="group.label">
            <p class="side-nav__group">{{ group.label }}</p>
            <button
              v-for="item in group.items"
              :key="item.key"
              class="side-nav__item qq-selectable"
              :class="{ active: section === item.key }"
              @click="selectSection(item.key)"
            >
              <UiIcon :name="item.icon" :size="15" />
              <span class="side-nav__item-text">{{ item.label }}</span>
              <span v-if="item.badge" class="side-nav__badge">{{ item.badge }}</span>
            </button>
          </template>

          <div class="side-nav__divider" />
          <p class="side-nav__group">LLM 工坊关联页面</p>
          <div class="workshop-links">
            <button
              v-for="link in SIDEBAR_WORKSHOP_LINKS"
              :key="link.path"
              type="button"
              class="workshop-link"
              :title="link.desc"
              @click="router.push(link.path)"
            >
              <UiIcon :name="link.icon" :size="13" />
              <span>{{ link.label }}</span>
              <UiIcon name="ArrowUpRight" :size="12" class="workshop-link__ext" />
            </button>
          </div>
        </div>
      </aside>

      <main ref="scrollAreaEl" class="panel-area">
        <div v-if="currentMeta" class="section-banner">
          <div class="section-banner__text">
            <h2 class="section-banner__title">{{ currentMeta.title }}</h2>
            <p class="section-banner__desc">{{ currentMeta.desc }}</p>
          </div>
          <div class="section-banner__right">
            <div v-if="currentSubTabs.length" class="section-subtabs" role="tablist" aria-label="模块内分节筛选">
              <button
                v-for="tab in currentSubTabs"
                :key="tab.key"
                type="button"
                class="section-subtab"
                :class="{ active: activeSubTab === tab.key }"
                @click="activeSubTab = tab.key"
              >{{ tab.label }}</button>
            </div>
            <div v-if="currentMeta.links?.length" class="section-banner__links">
              <span class="section-banner__links-label">关联页面：</span>
              <UiButton
                v-for="link in currentMeta.links"
                :key="link.path"
                size="sm"
                variant="ghost"
                :icon="link.icon"
                @click="router.push(link.path)"
              >{{ link.label }}</UiButton>
            </div>
          </div>
        </div>

        <div v-if="section === 'providers'" class="panel-area__providers-host">
          <ProvidersPanel />
        </div>

        <div v-else class="panel-area__scroll">
          <template v-if="section === 'conversation'">
            <SettingsGroup v-show="activeSubTab === 'all' || activeSubTab === 'triggers'" :blocks="SETTINGS_BLOCKS.conversation" />
            <EpochPanel v-show="activeSubTab === 'all' || activeSubTab === 'epoch'" />
            <SettingsGroup v-show="activeSubTab === 'all' || activeSubTab === 'memory'" :blocks="SETTINGS_BLOCKS.context" />
            <MemberProfilesConfigPanel v-show="activeSubTab === 'all' || activeSubTab === 'memory'" />
            <AutoDreamConfigPanel v-show="activeSubTab === 'all' || activeSubTab === 'memory'" />
            <StylesPanel v-show="activeSubTab === 'all' || activeSubTab === 'styles'" />
          </template>
          <template v-else-if="section === 'tools'">
            <McpPanel
              v-show="activeSubTab === 'all' || activeSubTab === 'mcp'"
              @create-pack="onCreatePackFromServer"
              @open-pack="onOpenPack"
            />
            <CapabilityPacksPanel
              v-show="activeSubTab === 'all' || activeSubTab === 'packs'"
              ref="capabilityPacksRef"
            />
            <SettingsGroup v-show="activeSubTab === 'all' || activeSubTab === 'tools'" :blocks="SETTINGS_BLOCKS.tools" />
            <UiCard v-show="activeSubTab === 'all' || activeSubTab === 'tools'" padding="lg" class="group-history-card">
              <h3 class="group-history-card__title">
                群历史查询
                <UiInfoTip text="LLM 按需只读检索本群归档历史的全局默认设置；单群可在群设置或 /llm history 覆盖。" />
              </h3>
              <div class="group-history-grid">
                <SettingField
                  class="group-history-grid__wide"
                  :label="groupHistoryLabel('enabled').label"
                  :hint="groupHistoryLabel('enabled').hint"
                  :meta="groupHistoryMeta('enabled')"
                  :model-value="groupHistory.enabled"
                  @update:model-value="patchGroupHistory({ enabled: $event })"
                />
                <SettingField
                  class="group-history-grid__wide"
                  :label="groupHistoryLabel('recalled_visible_to_llm').label"
                  :hint="groupHistoryLabel('recalled_visible_to_llm').hint"
                  :meta="groupHistoryMeta('recalled_visible_to_llm')"
                  :model-value="groupHistory.recalled_visible_to_llm"
                  @update:model-value="patchGroupHistory({ recalled_visible_to_llm: $event })"
                />
                <div class="group-history-grid__wide">
                  <p class="group-history-sub-label">
                    {{ groupHistoryLabel('investigation_provider_id').label }}
                    <UiInfoTip v-if="groupHistoryLabel('investigation_provider_id').hint" :text="groupHistoryLabel('investigation_provider_id').hint" />
                  </p>
                  <ProviderPicker
                    :provider-id="groupHistory.investigation_provider_id"
                    :model="groupHistory.investigation_model"
                    :providers="providers"
                    empty-provider-label="跟随当前对话渠道"
                    @update:provider-id="patchGroupHistory({ investigation_provider_id: $event })"
                    @update:model="patchGroupHistory({ investigation_model: $event })"
                  />
                </div>
                <SettingField
                  :label="groupHistoryLabel('investigation_timeout_seconds').label"
                  :hint="groupHistoryLabel('investigation_timeout_seconds').hint"
                  :unit="groupHistoryLabel('investigation_timeout_seconds').unit"
                  :meta="groupHistoryMeta('investigation_timeout_seconds')"
                  :model-value="groupHistory.investigation_timeout_seconds"
                  @update:model-value="patchGroupHistory({ investigation_timeout_seconds: $event })"
                />
                <SettingField
                  :label="groupHistoryLabel('investigation_max_calls').label"
                  :hint="groupHistoryLabel('investigation_max_calls').hint"
                  :unit="groupHistoryLabel('investigation_max_calls').unit"
                  :meta="groupHistoryMeta('investigation_max_calls')"
                  :model-value="groupHistory.investigation_max_calls"
                  @update:model-value="patchGroupHistory({ investigation_max_calls: $event })"
                />
                <SettingField
                  :label="groupHistoryLabel('investigation_tool_calls').label"
                  :hint="groupHistoryLabel('investigation_tool_calls').hint"
                  :unit="groupHistoryLabel('investigation_tool_calls').unit"
                  :meta="groupHistoryMeta('investigation_tool_calls')"
                  :model-value="groupHistory.investigation_tool_calls"
                  @update:model-value="patchGroupHistory({ investigation_tool_calls: $event })"
                />
              </div>
            </UiCard>
            <SettingsGroup v-show="activeSubTab === 'all' || activeSubTab === 'skills'" :blocks="SETTINGS_BLOCKS.skills" />
            <StickersConfigPanel v-show="activeSubTab === 'all' || activeSubTab === 'stickers'" />
            <SubAgentsConfigPanel v-show="activeSubTab === 'all' || activeSubTab === 'subagents'" />
          </template>
          <template v-else-if="section === 'reports'">
            <RoutesPanel />
            <ReportsPanel />
          </template>
          <PricingPanel v-else-if="section === 'pricing'" />
          <template v-else-if="section === 'publish'">
            <PublishPanel v-show="activeSubTab === 'all' || activeSubTab === 'publish'" />
            <ExchangePanel v-show="activeSubTab === 'all' || activeSubTab === 'exchange'" />
          </template>
        </div>
      </main>
    </div>

    <div v-if="store.document.value && !store.conflict.value && (store.dirty.value || (store.status.value !== null && !store.inSync.value) || store.activeOperation.value)" class="unsaved-bar" role="status">
      <template v-if="store.dirty.value">
        <span class="unsaved-bar__text">
          <span class="unsaved-bar__dot" />
          草稿有未保存修改（按 Ctrl+S 快速保存）
        </span>
        <div class="unsaved-bar__actions">
          <UiButton size="sm" variant="ghost" :disabled="store.busy.value" @click="reload">放弃修改</UiButton>
          <UiButton size="sm" variant="primary" icon="Save" :loading="store.saving.value" :disabled="store.busy.value" @click="save">保存草稿</UiButton>
        </div>
      </template>
      <template v-else-if="store.activeOperation.value">
        <span class="unsaved-bar__text">
          <UiIcon name="Loader2" :size="14" class="spin" />
          配置任务正在应用到 Bot…
        </span>
        <div class="unsaved-bar__actions">
          <UiButton size="sm" variant="ghost" @click="section = 'publish'">查看进度</UiButton>
        </div>
      </template>
      <template v-else>
        <span class="unsaved-bar__text">
          <span class="unsaved-bar__dot unsaved-bar__dot--ready" />
          草稿已保存（{{ store.draftLabel.value }}），尚未应用到 Bot
        </span>
        <div class="unsaved-bar__actions">
          <UiButton size="sm" variant="ghost" @click="section = 'publish'">查看差异</UiButton>
          <UiButton size="sm" variant="primary" icon="Rocket" :loading="store.applying.value" :disabled="store.busy.value" @click="apply">应用到 Bot</UiButton>
        </div>
      </template>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import { onBeforeRouteLeave, useRoute, useRouter } from 'vue-router'
import UiButton from '../components/ui/UiButton.vue'
import UiCard from '../components/ui/UiCard.vue'
import UiIcon from '../components/ui/UiIcon.vue'
import UiInfoTip from '../components/ui/UiInfoTip.vue'
import UiLoading from '../components/ui/UiLoading.vue'
import UiPageHeader from '../components/ui/UiPageHeader.vue'
import ProvidersPanel from '../components/llm-config/ProvidersPanel.vue'
import ProviderPicker from '../components/llm-config/ProviderPicker.vue'
import SettingField from '../components/llm-config/SettingField.vue'
import RoutesPanel from '../components/llm-config/RoutesPanel.vue'
import PricingPanel from '../components/llm-config/PricingPanel.vue'
import StylesPanel from '../components/llm-config/StylesPanel.vue'
import SettingsGroup, { type SettingsBlock } from '../components/llm-config/SettingsGroup.vue'
import EpochPanel from '../components/llm-config/EpochPanel.vue'
import McpPanel from '../components/llm-config/McpPanel.vue'
import CapabilityPacksPanel from '../components/llm-config/CapabilityPacksPanel.vue'
import StickersConfigPanel from '../components/llm-config/StickersConfigPanel.vue'
import MemberProfilesConfigPanel from '../components/llm-config/MemberProfilesConfigPanel.vue'
import AutoDreamConfigPanel from '../components/llm-config/AutoDreamConfigPanel.vue'
import SubAgentsConfigPanel from '../components/llm-config/SubAgentsConfigPanel.vue'
import ReportsPanel from '../components/llm-config/ReportsPanel.vue'
import PublishPanel from '../components/llm-config/PublishPanel.vue'
import ExchangePanel from '../components/llm-config/ExchangePanel.vue'
import * as api from '../api/llmConfiguration'
import { getLlmConfigStore, provideLlmConfigStore } from '../composables/useLlmConfigStore'
import { toast } from '../toast'
import { SETTINGS_FIELD_LABELS, configWarningText, isObject, type JsonObject } from '../lib/llmConfig'

const store = getLlmConfigStore(api)
provideLlmConfigStore(store)

const scrollAreaEl = ref<HTMLElement | null>(null)
const capabilityPacksRef = ref<InstanceType<typeof CapabilityPacksPanel> | null>(null)

const providerCount = computed(() =>
  Array.isArray(store.document.value?.providers) ? store.document.value.providers.length : 0,
)

/** 精简为 6 个核心配置模块 */
const NAV_GROUPS = computed(() => [
  {
    label: '核心配置（6 大模块）',
    items: [
      { key: 'providers', label: '渠道与模型', icon: 'Server', badge: providerCount.value ? String(providerCount.value) : '' },
      { key: 'conversation', label: '对话与上下文', icon: 'MessageSquare', badge: '' },
      { key: 'tools', label: '工具与技能', icon: 'Wrench', badge: '' },
      { key: 'reports', label: '报告与路由', icon: 'CalendarClock', badge: '' },
      { key: 'pricing', label: '模型价格', icon: 'Coins', badge: '' },
      { key: 'publish', label: '发布与历史', icon: 'Rocket', badge: !store.inSync.value ? '待发布' : '' },
    ],
  },
])

const SECTION_ALIASES: Record<string, { section: string; subTab?: string }> = {
  general: { section: 'conversation', subTab: 'triggers' },
  retry: { section: 'conversation', subTab: 'triggers' },
  epoch: { section: 'conversation', subTab: 'epoch' },
  context: { section: 'conversation', subTab: 'memory' },
  member_profiles: { section: 'conversation', subTab: 'memory' },
  auto_dream: { section: 'conversation', subTab: 'memory' },
  styles: { section: 'conversation', subTab: 'styles' },
  mcp: { section: 'tools', subTab: 'mcp' },
  packs: { section: 'tools', subTab: 'packs' },
  capability_packs: { section: 'tools', subTab: 'packs' },
  skills: { section: 'tools', subTab: 'skills' },
  stickers: { section: 'tools', subTab: 'stickers' },
  subagents: { section: 'tools', subTab: 'subagents' },
  group_history: { section: 'tools', subTab: 'tools' },
  routes: { section: 'reports' },
  exchange: { section: 'publish', subTab: 'exchange' },
}

const VALID_SECTIONS = new Set([
  'providers',
  'conversation',
  'tools',
  'reports',
  'pricing',
  'publish',
])

const SUB_TABS: Record<string, { key: string; label: string }[]> = {
  conversation: [
    { key: 'all', label: '全部视图' },
    { key: 'triggers', label: '触发与回复' },
    { key: 'epoch', label: '纪元与代理' },
    { key: 'memory', label: '上下文与记忆' },
    { key: 'styles', label: '回复风格' },
  ],
  tools: [
    { key: 'mcp', label: 'MCP 服务与状态' },
    { key: 'packs', label: '能力包' },
    { key: 'tools', label: '工具与搜索' },
    { key: 'skills', label: 'Skill 运行时' },
    { key: 'stickers', label: '表情包' },
    { key: 'subagents', label: 'SubAgent' },
    { key: 'all', label: '全部视图' },
  ],
  publish: [
    { key: 'all', label: '全部视图' },
    { key: 'publish', label: '版本发布与快照' },
    { key: 'exchange', label: 'JSON 导入导出' },
  ],
}

const SECTION_META: Record<string, { title: string; desc: string; links?: { label: string; path: string; icon: string }[] }> = {
  providers: {
    title: '渠道与模型',
    desc: '管理 LLM 供应商 API 地址、密钥变量名、模型清单、别名及模型级参数覆盖。左栏选渠道、右栏编辑详情，左栏随页面滚动吸附在视口顶部。',
  },
  conversation: {
    title: '对话与上下文',
    desc: '统一管理全局总开关、群聊触发与回复节奏、纪元（Epoch）压缩水位、长期记忆提取以及可复用的回复风格档案。',
  },
  tools: {
    title: '工具与技能',
    desc: '集中配置外部 MCP 服务（含实时连接状态与工具清单）、内置工具白名单、自动联网搜索、群历史查询，以及 Skill 脚本执行约束。',
  },
  reports: {
    title: '报告与路由',
    desc: '在同一处配置日/周/月报与早中晚简报所使用的模型级联路由（上方）及定时 Cron 与触发门槛（下方）。',
    links: [
      { label: '群聊总结看板', path: '/summary', icon: 'FileText' },
      { label: '调度器监控', path: '/cron-dashboard', icon: 'Clock' },
    ],
  },
  pricing: {
    title: '模型价格',
    desc: '配置各模型的输入/输出/缓存 Token 单价（美元 / 百万 Token），供用量看板实时估算成本。',
  },
  publish: {
    title: '发布与历史',
    desc: '对比草稿与已发布版本差异、设置「日期时间 (备注)」版本标记、应用到 Bot、回滚历史快照，或进行 JSON 导入导出。',
  },
}

const SIDEBAR_WORKSHOP_LINKS = [
  { label: '群 LLM 覆盖', path: '/group-settings', icon: 'SlidersHorizontal', desc: '按群开关 LLM、切换模型与人格' },
  { label: '人格管理', path: '/personas', icon: 'Drama', desc: '编辑 config/personas/*.toml 角色设定' },
  { label: 'Skill 仓库', path: '/skills', icon: 'Sparkles', desc: '在线编辑 skills/ 目录下的技能文档与脚本' },
  { label: '表情包管理', path: '/stickers', icon: 'Smile', desc: '管理公共与各群表情包库、上传与负库清理' },
  { label: '成员档案', path: '/members', icon: 'ContactRound', desc: '管理全局与分群成员身份、QQ 映射、别名与画像' },
  { label: '群黑话词表', path: '/llm-about', icon: 'BookUser', desc: '编辑全局与分群黑话词表 vocab.yaml' },
  { label: '长期记忆', path: '/memory', icon: 'Brain', desc: '按群查看与编辑长期记忆条目' },
  { label: '后台整理', path: '/auto-dream', icon: 'MoonStar', desc: '查看群整理状态、试跑与回滚、遗忘墓碑' },
  { label: '纪元看板', path: '/epochs', icon: 'Hourglass', desc: '查看各群上下文压缩水位与锚点时间轴' },
  { label: 'LLM 用量', path: '/llm-usage', icon: 'Activity', desc: '查看 Token 消耗、费用统计与未定价调用' },
  { label: '运维诊断', path: '/diagnostics', icon: 'Stethoscope', desc: '批量探活、样本请求与运行时重载' },
]

/** 支持 ?section= 深链（兼容旧书签别名并自动定位子分节） */
const route = useRoute()
const router = useRouter()
const activeSubTab = ref('all')

const DEFAULT_SUB_TAB: Record<string, string> = {
  tools: 'mcp',
}

function defaultSubTabFor(sectionKey: string): string {
  return DEFAULT_SUB_TAB[sectionKey] || 'all'
}

function resolveQuerySection(raw: unknown): { section: string; subTab: string } {
  const key = String(raw ?? '')
  const alias = SECTION_ALIASES[key]
  if (alias) return { section: alias.section, subTab: alias.subTab || defaultSubTabFor(alias.section) }
  const target = VALID_SECTIONS.has(key) ? key : 'providers'
  return { section: target, subTab: defaultSubTabFor(target) }
}

const initialResolved = resolveQuerySection(route.query.section)
const section = ref(initialResolved.section)
activeSubTab.value = initialResolved.subTab

function selectSection(key: string) {
  section.value = key
  activeSubTab.value = defaultSubTabFor(key)
}

watch(
  () => route.query.section,
  next => {
    const resolved = resolveQuerySection(next)
    if (section.value !== resolved.section) {
      section.value = resolved.section
      activeSubTab.value = resolved.subTab
      return
    }
    const alias = SECTION_ALIASES[String(next ?? '')]
    if (alias?.subTab) activeSubTab.value = alias.subTab
  },
)
watch(section, value => {
  const validSubs = SUB_TABS[value]?.map(t => t.key) || ['all']
  if (!validSubs.includes(activeSubTab.value)) activeSubTab.value = defaultSubTabFor(value)
  if (route.query.section !== value) router.replace({ query: { ...route.query, section: value } })
  // 页面级滚动为主：切分区回到页面顶部（.content 是 App 壳层的页面滚动容器）
  void nextTick(() => {
    const scroller = scrollAreaEl.value?.closest('.content')
    if (scroller instanceof HTMLElement) scroller.scrollTo({ top: 0 })
  })
})

function onCreatePackFromServer(payload: { serverId: string; toolNames: string[] }) {
  const settings = store.document.value?.settings
  const existing = isObject(settings) && isObject(settings.capability_packs) ? settings.capability_packs : {}
  const currentPacks = Array.isArray(existing.packs) ? existing.packs.filter(isObject) : []
  const usedIds = new Set(currentPacks.map(pack => String(pack.id ?? '').trim()))
  const baseId = payload.serverId.toLowerCase().replace(/[^a-z0-9_-]+/g, '_').replace(/^[^a-z0-9]+/, '').slice(0, 28) || 'pack'
  let packId = baseId
  let suffix = 2
  while (usedIds.has(packId)) {
    packId = `${baseId.slice(0, 28)}_${suffix++}`
  }
  const uniqueTools = [...new Set(payload.toolNames)]
  const maxTools = Math.min(64, Math.max(32, uniqueTools.length))
  const nextPacks = [
    ...currentPacks,
    {
      id: packId,
      description: '',
      mcp_server_id: payload.serverId,
      enabled: true,
      hide_from_main: true,
      max_tools: maxTools,
      instructions: '',
      skills: [],
      allowed_tools: uniqueTools.slice(0, maxTools),
    },
  ]
  store.updateSettingsSection('capability_packs', { ...existing, packs: nextPacks })
  activeSubTab.value = 'packs'
  void nextTick(() => {
    capabilityPacksRef.value?.selectPackByIndex(nextPacks.length - 1, true)
    void capabilityPacksRef.value?.refresh()
  })
}

function onOpenPack(packId: string) {
  activeSubTab.value = 'packs'
  void nextTick(() => {
    capabilityPacksRef.value?.selectPackById(packId)
  })
}

const currentMeta = computed(() => SECTION_META[section.value] || null)
const currentSubTabs = computed(() => SUB_TABS[section.value] || [])

const SETTINGS_BLOCKS: Record<string, SettingsBlock[]> = {
  conversation: [
    { title: '总开关与全局默认', section: 'runtime', fields: ['enabled', 'memory_enabled', 'animated_media_collage_enabled', 'default_provider', 'default_persona', 'client_cluster', 'claude_code_device_id', 'gemini_cli_install_id'], tip: 'LLM 功能总开关；默认渠道留空时自动使用第一个启用的渠道。' },
    { title: '群聊触发规则', section: 'triggers' },
    { title: '回复拆分与发送节奏', section: 'runtime', fields: ['group_max_concurrency', 'max_prompt_chars', 'reply_split_threshold_chars', 'reply_chunk_max_chars', 'reply_send_interval_ms', 'reply_max_chunks_per_loop', 'mention_cooldown_seconds'] },
    { title: '全局失败重试策略', section: 'runtime', fields: ['retry_max_attempts', 'retry_base_delay', 'retry_jitter'], tip: '这是全局默认；渠道与模型可以在各自的「参数覆盖」里单独覆盖。' },
  ],
  context: [
    { title: '上下文与历史窗口', section: 'runtime', fields: ['history_limit', 'history_max_messages_per_group', 'recent_context_token_budget', 'recent_context_floor_seconds', 'request_input_token_budget'] },
    { title: '长期记忆', section: 'runtime', fields: ['memory_limit', 'memory_max_items_per_group'] },
  ],
  tools: [
    { title: '工具调用轮次与上限', section: 'runtime', fields: ['tool_calling_enabled', 'tool_max_rounds', 'tool_max_calls_per_round'] },
    { title: '主面白名单与预算', section: 'tools' },
    { title: '自动联网搜索', section: 'auto_search' },
  ],
  skills: [
    { title: 'Skill 运行时约束', section: 'skills', tip: 'Skill 目录与脚本超时约束；具体 Skill 文件内容在「Skill 仓库」页管理。' },
  ],
}

const providers = computed<JsonObject[]>(() =>
  Array.isArray(store.document.value?.providers) ? store.document.value.providers.filter(isObject) : [],
)

const groupHistoryRaw = computed<JsonObject>(() => {
  const settings = store.document.value?.settings
  return isObject(settings) && isObject(settings.group_history) ? settings.group_history : {}
})
const groupHistory = computed(() => ({
  enabled: groupHistoryRaw.value.enabled === true,
  recalled_visible_to_llm: groupHistoryRaw.value.recalled_visible_to_llm !== false,
  investigation_provider_id: String(groupHistoryRaw.value.investigation_provider_id ?? ''),
  investigation_model: String(groupHistoryRaw.value.investigation_model ?? ''),
  investigation_timeout_seconds: groupHistoryRaw.value.investigation_timeout_seconds ?? 240,
  investigation_max_calls: groupHistoryRaw.value.investigation_max_calls ?? 10,
  investigation_tool_calls: groupHistoryRaw.value.investigation_tool_calls ?? 30,
}))
function groupHistoryLabel(field: string) {
  return SETTINGS_FIELD_LABELS.group_history?.[field] || { label: field }
}
function groupHistoryMeta(field: string) {
  return store.metadata.value.settings?.group_history?.[field]
}
function patchGroupHistory(fields: JsonObject) {
  store.updateSettingsSection('group_history', { ...groupHistoryRaw.value, ...fields })
}

const applyDisabledTitle = computed(() => {
  if (store.conflict.value) return '草稿存在冲突，请先处理'
  if (store.dirty.value) return '请先保存草稿再应用到 Bot'
  if (store.activeOperation.value) return '当前有配置任务正在执行'
  return ''
})

const editingQuickNote = ref(false)

function toggleQuickNote() {
  editingQuickNote.value = !editingQuickNote.value
}

function pendingNote(): string | undefined {
  const current = store.draftNote.value.trim()
  const server = (store.status.value?.draft_version.note || '').trim()
  if (editingQuickNote.value || current !== server) return current
  return undefined
}

async function saveQuickNote() {
  if (await store.saveNote('draft', store.draftNote.value.trim())) {
    editingQuickNote.value = false
    toast('当前草稿备注已更新')
  }
}

async function save() {
  if (await store.save(pendingNote())) {
    editingQuickNote.value = false
    toast('草稿已保存，应用到 Bot 后生效')
  }
}

async function apply() {
  if (await store.apply(pendingNote())) {
    editingQuickNote.value = false
    section.value = 'publish'
    toast('配置任务已提交，等待 Bot 执行')
  }
}

function onKeydown(event: KeyboardEvent) {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 's') {
    event.preventDefault()
    if (store.document.value && store.dirty.value && !store.busy.value && !store.conflict.value) {
      void save()
    }
  }
}

async function reload() {
  if (store.dirty.value && !confirm('重新读取会丢弃当前未保存修改。是否继续？')) return
  await store.reload()
}

function downloadLocal() {
  if (!store.document.value) return
  const stamp = new Date().toISOString().slice(0, 16).replace('T', '-').replace(':', '')
  const url = URL.createObjectURL(new Blob([JSON.stringify(store.document.value, null, 2) + '\n'], { type: 'application/json' }))
  const link = window.document.createElement('a')
  link.href = url
  link.download = `llm-local-edit-${stamp}.json`
  link.click()
  URL.revokeObjectURL(url)
}

async function discardLocal() {
  if (!confirm('放弃当前页面上的全部未保存修改，并读取服务器最新草稿？')) return
  store.conflict.value = false
  await store.reload()
}

function beforeUnload(event: BeforeUnloadEvent) {
  if (store.dirty.value) {
    event.preventDefault()
    event.returnValue = ''
  }
}

onBeforeRouteLeave(() => !store.dirty.value || confirm('当前 LLM 配置有未保存修改，是否离开？'))
onMounted(() => {
  store.start()
  window.addEventListener('beforeunload', beforeUnload)
  window.addEventListener('keydown', onKeydown)
})
onUnmounted(() => {
  store.stop()
  window.removeEventListener('beforeunload', beforeUnload)
  window.removeEventListener('keydown', onKeydown)
})
</script>

<style scoped>
.llm-config-view {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.pipeline-strip {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  padding: 6px 12px;
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-card);
  background: var(--qq-surface);
  flex-shrink: 0;
}

.pipeline-step-group {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  flex-wrap: wrap;
}

.pipeline-step {
  display: inline-flex;
  align-items: baseline;
  gap: 6px;
  border: 0;
  background: transparent;
  padding: 4px 8px;
  border-radius: var(--qq-radius-md);
  cursor: pointer;
  font: inherit;
  color: var(--qq-text);
}

.pipeline-step:hover {
  background: var(--qq-surface-hover);
}

.pipeline-step__label {
  color: var(--qq-text-muted);
  font-size: var(--qq-text-xs);
}

.pipeline-step strong {
  font-family: var(--qq-font-mono);
  font-size: var(--qq-text-sm);
}

.pipeline-step em {
  font-style: normal;
  font-size: var(--qq-text-xs);
  color: var(--qq-text-quiet);
}

.pipeline-step__diff {
  color: var(--qq-primary) !important;
  font-weight: 500;
}

.pipeline-step.warn em {
  color: var(--qq-warn);
}

.note-trigger {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 3px 8px;
  border: 1px dashed var(--qq-border);
  border-radius: var(--qq-radius-full);
  background: var(--qq-surface-elevated);
  color: var(--qq-text-muted);
  font: inherit;
  font-size: var(--qq-text-xs);
  cursor: pointer;
  transition: all var(--qq-transition-fast);
}

.note-trigger:hover {
  border-color: var(--qq-primary-border);
  color: var(--qq-primary);
}

.quick-note-bar {
  display: flex;
  align-items: center;
  gap: 6px;
  flex: 1 1 100%;
  padding-top: 6px;
  border-top: 1px solid var(--qq-border-soft);
}

.quick-note-bar__input {
  flex: 1;
  min-width: 200px;
  height: 30px;
  padding: 0 10px;
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-sm);
  background: var(--qq-bg);
  color: var(--qq-text);
  font-size: var(--qq-text-xs);
}

.pipeline-strip__arrow {
  color: var(--qq-text-quiet);
}

.pipeline-strip__active {
  margin-left: auto;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  color: var(--qq-primary-deep);
  font-size: var(--qq-text-sm);
}

.spin {
  animation: llm-config-spin 1s linear infinite;
}

@keyframes llm-config-spin {
  to { transform: rotate(360deg); }
}

.notice {
  padding: 10px 14px;
  border-radius: var(--qq-radius-md);
  display: grid;
  gap: 6px;
  font-size: var(--qq-text-sm);
  flex-shrink: 0;
}

.notice p { margin: 0; }

.notice--error {
  background: var(--qq-danger-soft);
  color: var(--qq-danger);
}

.notice--warn {
  background: var(--qq-warn-soft);
  color: var(--qq-text);
}

.notice--ok {
  background: var(--qq-success-soft);
  color: var(--qq-success);
}

.notice pre {
  overflow: auto;
  max-height: 160px;
  font-size: var(--qq-text-xs);
  color: inherit;
}

.notice__actions {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
}

.notice__line {
  color: var(--qq-text-muted);
}

.poll-error {
  margin: 0;
  color: var(--qq-warn);
  font-size: var(--qq-text-sm);
  flex-shrink: 0;
}

.llm-config-layout {
  display: grid;
  grid-template-columns: 224px minmax(0, 1fr);
  gap: 16px;
  align-items: start;
}

.side-nav {
  position: sticky;
  top: var(--qq-gap-lg);
  display: flex;
  flex-direction: column;
  max-height: calc(100vh - var(--qq-gap-lg) * 2);
  background: var(--qq-surface);
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-card);
  padding: 10px;
}

.side-nav__scroll {
  display: flex;
  flex-direction: column;
  gap: 2px;
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding-right: 2px;
}

.side-nav__group {
  margin: 10px 8px 4px;
  color: var(--qq-text-quiet);
  font-size: var(--qq-text-xs);
  font-weight: 600;
  letter-spacing: 0.04em;
}

.side-nav__group:first-child {
  margin-top: 2px;
}

.side-nav__item {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  padding: 8px 10px;
  border: 1px solid transparent;
  border-radius: var(--qq-radius-md);
  background: transparent;
  color: var(--qq-text);
  cursor: pointer;
  font: inherit;
  font-size: var(--qq-text-sm);
  text-align: left;
  flex-shrink: 0;
}

.side-nav__item-text {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.side-nav__badge {
  padding: 1px 6px;
  border-radius: var(--qq-radius-full);
  background: var(--qq-surface-strong);
  color: var(--qq-text-muted);
  font-size: 11px;
  font-weight: 600;
}

.side-nav__item.active {
  background: var(--qq-primary-soft);
  border-color: var(--qq-primary-border);
  color: var(--qq-primary-deep);
  font-weight: 600;
}

.side-nav__item.active .side-nav__badge {
  background: var(--qq-primary);
  color: var(--qq-text-on-primary);
}

.side-nav__divider {
  height: 1px;
  background: var(--qq-border-soft);
  margin: 10px 4px 2px;
  flex-shrink: 0;
}

.workshop-links {
  display: grid;
  grid-template-columns: 1fr;
  gap: 4px;
  padding: 2px 2px 4px;
}

.workshop-link {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 6px 8px;
  border: 1px solid var(--qq-border-soft);
  border-radius: var(--qq-radius-sm);
  background: var(--qq-surface-elevated);
  color: var(--qq-text-muted);
  font: inherit;
  font-size: var(--qq-text-xs);
  cursor: pointer;
  text-align: left;
  transition: all var(--qq-transition-fast);
}

.workshop-link span {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.workshop-link__ext {
  opacity: 0.55;
  flex-shrink: 0;
}

.workshop-link:hover {
  border-color: var(--qq-primary-border);
  color: var(--qq-primary);
}

.panel-area {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: var(--qq-gap-sm);
}

.section-banner {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--qq-gap-md);
  padding: 8px 12px;
  background: var(--qq-surface);
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-card);
  flex-wrap: wrap;
  flex-shrink: 0;
}

.section-banner__text {
  display: grid;
  gap: 2px;
  min-width: 220px;
  flex: 1;
}

.section-banner__title {
  margin: 0;
  font-size: var(--qq-text-base);
  font-weight: 600;
  color: var(--qq-text);
}

.section-banner__desc {
  margin: 0;
  font-size: var(--qq-text-xs);
  color: var(--qq-text-muted);
  line-height: 1.5;
}

.section-banner__right {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.section-subtabs {
  display: flex;
  flex-wrap: wrap;
  max-width: 100%;
  gap: 4px;
  background: var(--qq-surface-elevated);
  padding: 3px;
  border-radius: var(--qq-radius-md);
  border: 1px solid var(--qq-border-soft);
}

.section-subtab {
  border: 0;
  background: transparent;
  color: var(--qq-text-muted);
  font: inherit;
  font-size: var(--qq-text-xs);
  padding: 4px 10px;
  border-radius: var(--qq-radius-sm);
  cursor: pointer;
  white-space: nowrap;
  transition: all var(--qq-transition-fast);
}

.section-subtab:hover {
  color: var(--qq-text);
}

.section-subtab.active {
  background: var(--qq-primary-soft);
  color: var(--qq-primary-deep);
  font-weight: 600;
}

.section-banner__links {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.section-banner__links-label {
  font-size: var(--qq-text-xs);
  color: var(--qq-text-quiet);
}

.panel-area__scroll {
  display: flex;
  flex-direction: column;
  gap: var(--qq-gap-md);
  padding-bottom: var(--qq-gap-md);
}

.group-history-card__title {
  margin: 0 0 var(--qq-gap-md);
  font-size: var(--qq-text-md);
  display: flex;
  align-items: center;
  gap: 6px;
}

.group-history-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--qq-gap-md) var(--qq-gap-lg);
}

.group-history-grid__wide {
  grid-column: 1 / -1;
}

.group-history-sub-label {
  margin: 0 0 6px;
  color: var(--qq-text);
  font-size: var(--qq-text-sm);
  font-weight: 500;
  display: flex;
  align-items: center;
  gap: 4px;
}

.unsaved-bar {
  position: sticky;
  bottom: 12px;
  z-index: 20;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--qq-gap-md);
  flex-wrap: wrap;
  padding: 10px 14px;
  border: 1px solid var(--qq-primary-border);
  border-radius: var(--qq-radius-card);
  background: var(--qq-surface);
  box-shadow: var(--qq-shadow-lg, var(--qq-shadow-card));
}

.unsaved-bar__text {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  color: var(--qq-text);
  font-size: var(--qq-text-sm);
  font-weight: 500;
}

.unsaved-bar__dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--qq-warn);
  flex-shrink: 0;
}

.unsaved-bar__dot--ready {
  background: var(--qq-primary);
}

.unsaved-bar__actions {
  display: flex;
  align-items: center;
  gap: 8px;
}

@media (max-width: 760px) {
  .group-history-grid {
    grid-template-columns: 1fr;
  }
}

@media (max-width: 900px) {
  .llm-config-layout {
    grid-template-columns: 1fr;
  }

  .side-nav {
    position: static;
    max-height: none;
    padding: 8px;
  }

  .side-nav__scroll {
    flex-direction: row;
    overflow-x: auto;
    overflow-y: hidden;
    gap: 6px;
    padding-bottom: 2px;
  }

  .side-nav__group,
  .side-nav__divider,
  .workshop-links {
    display: none;
  }

  .side-nav__item {
    width: auto;
    flex-shrink: 0;
    white-space: nowrap;
  }
}
</style>
