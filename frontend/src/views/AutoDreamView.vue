<template>
  <div class="auto-dream-view">
    <UiPageHeader
      title="后台整理（Auto-Dream）"
      subtitle="查看各群静默整理状态、手动试跑与触发、审阅双域变更 Diff、一键逆序回滚及管理遗忘墓碑"
    >
      <template #actions>
        <UiTag :variant="sudo.active ? 'success' : 'info'" size="sm">
          <UiIcon :name="sudo.active ? 'ShieldCheck' : 'Lock'" :size="12" class="tag-ico" />
          {{ sudo.active ? 'Sudo 已解锁' : '回滚与清空墓碑需 TOTP Sudo' }}
        </UiTag>
        <router-link to="/llm-config?section=auto_dream" custom v-slot="{ navigate }">
          <UiButton variant="ghost" size="sm" icon="SlidersHorizontal" @click="navigate">
            整理参数配置
          </UiButton>
        </router-link>
        <router-link to="/llm-config?section=subagents" custom v-slot="{ navigate }">
          <UiButton variant="ghost" size="sm" icon="Route" @click="navigate">
            模型与预算路由
          </UiButton>
        </router-link>
        <UiButton icon="RefreshCw" :loading="loading" :disabled="loading" @click="refreshCurrentTab">
          刷新
        </UiButton>
      </template>
    </UiPageHeader>

    <div class="view-tabs" role="tablist">
      <button
        type="button"
        role="tab"
        class="tab-btn"
        :aria-selected="activeTab === 'groups'"
        :class="{ active: activeTab === 'groups' }"
        @click="switchTab('groups')"
      >
        群状态与触发
        <span class="tab-count">{{ groupsData?.groups.length ?? 0 }}</span>
      </button>
      <button
        type="button"
        role="tab"
        class="tab-btn"
        :aria-selected="activeTab === 'runs'"
        :class="{ active: activeTab === 'runs' }"
        @click="switchTab('runs')"
      >
        运行记录与 Diff 回滚
        <span class="tab-count">{{ runsTotal }}</span>
      </button>
      <button
        type="button"
        role="tab"
        class="tab-btn"
        :aria-selected="activeTab === 'tombstones'"
        :class="{ active: activeTab === 'tombstones' }"
        @click="switchTab('tombstones')"
      >
        遗忘墓碑
        <span v-if="tombstonesData" class="tab-count">{{ tombstonesData.total }}</span>
      </button>
    </div>

    <AutoDreamGroupsTab
      v-if="activeTab === 'groups'"
      :groups-data="groupsData"
      :loading="loading"
      :error="groupsError"
      :group-search="groupSearch"
      :rescan-tail="triggerRescanTail"
      :triggering-key="triggeringGroupId"
      :active-poll-notice="activePollNotice"
      @update:group-search="groupSearch = $event"
      @update:rescan-tail="triggerRescanTail = $event"
      @open-run="openRunDrawer"
      @trigger="onTrigger"
    />

    <AutoDreamRunsTab
      v-else-if="activeTab === 'runs'"
      :runs="runs"
      :total="runsTotal"
      :limit="runsLimit"
      :offset="runsOffset"
      :loading="loading"
      :error="runsError"
      :known-group-ids="knownGroupIds"
      :group-filter="runGroupFilter"
      :status-filter="runStatusFilter"
      :mode-filter="runModeFilter"
      :trigger-filter="runTriggerFilter"
      :selected-run-id="drawerOpen ? (selectedRunDetail?.run.id || '') : ''"
      @update:group-filter="onRunGroupFilter"
      @update:status-filter="onRunStatusFilter"
      @update:mode-filter="onRunModeFilter"
      @update:trigger-filter="onRunTriggerFilter"
      @select-run="openRunDrawer"
      @page="pageRuns"
    />

    <AutoDreamTombstonesTab
      v-else-if="activeTab === 'tombstones'"
      :group-id="tombstoneGroupId"
      :known-group-ids="knownGroupIds"
      :tombstones-data="tombstonesData"
      :loading="loading"
      :error="tombstonesError"
      :deleting-id="deletingTombstoneId"
      :clearing="clearingTombstones"
      @update:group-id="onTombstoneGroupChange"
      @delete-one="onDeleteTombstone"
      @clear-all="onClearAllTombstones"
    />

    <AutoDreamRunDrawer
      :open="drawerOpen"
      :run-id="drawerRunId"
      :loading="drawerLoading"
      :error="drawerError"
      :detail="selectedRunDetail"
      :reverting="reverting"
      :last-revert-report="lastRevertReport"
      @close="closeDrawer"
      @revert="onRevertSelectedRun"
    />
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import UiButton from '../components/ui/UiButton.vue'
import UiIcon from '../components/ui/UiIcon.vue'
import UiPageHeader from '../components/ui/UiPageHeader.vue'
import UiTag from '../components/ui/UiTag.vue'
import AutoDreamGroupsTab from '../components/auto-dream/AutoDreamGroupsTab.vue'
import AutoDreamRunsTab from '../components/auto-dream/AutoDreamRunsTab.vue'
import AutoDreamTombstonesTab from '../components/auto-dream/AutoDreamTombstonesTab.vue'
import AutoDreamRunDrawer from '../components/auto-dream/AutoDreamRunDrawer.vue'
import {
  clearAutoDreamTombstones,
  deleteAutoDreamTombstone,
  getAutoDreamRunDetail,
  listAutoDreamGroups,
  listAutoDreamRuns,
  listAutoDreamTombstones,
  revertAutoDreamRun,
  triggerAutoDream,
  type AutoDreamGroupsResponse,
  type AutoDreamRunDetailResponse,
  type AutoDreamRunSummary,
  type AutoDreamTombstonesResponse,
  type RevertAutoDreamResponse,
} from '../api/autoDream'
import { useAuth } from '../composables/useAuth'
import { useAutoDreamPolling } from '../composables/useAutoDreamPolling'
import { toast } from '../toast'

const { sudo } = useAuth()

type ActiveTab = 'groups' | 'runs' | 'tombstones'

const activeTab = ref<ActiveTab>('groups')
const loading = ref(false)

const groupsData = ref<AutoDreamGroupsResponse | null>(null)
const groupsError = ref('')
const groupSearch = ref('')
const triggerRescanTail = ref(false)
const triggeringGroupId = ref('')

const runs = ref<AutoDreamRunSummary[]>([])
const runsTotal = ref(0)
const runsLimit = 20
const runsOffset = ref(0)
const runsError = ref('')
const runGroupFilter = ref('')
const runStatusFilter = ref('')
const runModeFilter = ref<'all' | 'live' | 'dry'>('all')
const runTriggerFilter = ref('')

const tombstoneGroupId = ref('')
const tombstonesData = ref<AutoDreamTombstonesResponse | null>(null)
const tombstonesError = ref('')
const deletingTombstoneId = ref<number | null>(null)
const clearingTombstones = ref(false)

const drawerOpen = ref(false)
const drawerRunId = ref('')
const drawerLoading = ref(false)
const drawerError = ref('')
const selectedRunDetail = ref<AutoDreamRunDetailResponse | null>(null)
const reverting = ref(false)
const lastRevertReport = ref<RevertAutoDreamResponse | null>(null)

const knownGroupIds = computed<string[]>(() => {
  const ids = new Set<string>()
  for (const g of groupsData.value?.groups ?? []) ids.add(g.group_id)
  for (const r of runs.value) ids.add(r.group_id)
  return Array.from(ids).sort()
})

const { activePollNotice, pollActionAndRun } = useAutoDreamPolling({
  onGroupsRefresh: loadGroups,
  onRunFinished: async detail => {
    await Promise.all([loadGroups(), loadRuns()])
    selectedRunDetail.value = detail
    drawerRunId.value = detail.run.id
    drawerOpen.value = true
  },
  onNotify: (msg, kind) => toast(msg, kind),
})

async function loadGroups() {
  loading.value = true
  groupsError.value = ''
  try {
    groupsData.value = await listAutoDreamGroups()
    if (!tombstoneGroupId.value && groupsData.value.groups.length) {
      tombstoneGroupId.value = groupsData.value.groups[0].group_id
    }
  } catch (err) {
    groupsError.value = err instanceof Error ? err.message : '加载群状态失败'
  } finally {
    loading.value = false
  }
}

async function loadRuns() {
  loading.value = true
  runsError.value = ''
  try {
    const dryRun =
      runModeFilter.value === 'dry' ? true : runModeFilter.value === 'live' ? false : null
    const res = await listAutoDreamRuns({
      group_id: runGroupFilter.value || undefined,
      status: runStatusFilter.value || undefined,
      dry_run: dryRun,
      trigger_kind: runTriggerFilter.value || undefined,
      limit: runsLimit,
      offset: runsOffset.value,
    })
    runs.value = res.items
    runsTotal.value = res.total
  } catch (err) {
    runsError.value = err instanceof Error ? err.message : '加载运行记录失败'
  } finally {
    loading.value = false
  }
}

function resetAndLoadRuns() {
  runsOffset.value = 0
  void loadRuns()
}

function onRunGroupFilter(value: string) {
  runGroupFilter.value = value
  resetAndLoadRuns()
}

function onRunStatusFilter(value: string) {
  runStatusFilter.value = value
  resetAndLoadRuns()
}

function onRunModeFilter(value: 'all' | 'live' | 'dry') {
  runModeFilter.value = value
  resetAndLoadRuns()
}

function onRunTriggerFilter(value: string) {
  runTriggerFilter.value = value
  resetAndLoadRuns()
}

function pageRuns(delta: number) {
  runsOffset.value = Math.max(0, runsOffset.value + delta * runsLimit)
  void loadRuns()
}

async function loadTombstones() {
  if (!tombstoneGroupId.value) return
  loading.value = true
  tombstonesError.value = ''
  try {
    tombstonesData.value = await listAutoDreamTombstones(tombstoneGroupId.value)
  } catch (err) {
    tombstonesError.value = err instanceof Error ? err.message : '加载遗忘墓碑失败'
  } finally {
    loading.value = false
  }
}

function onTombstoneGroupChange(value: string) {
  tombstoneGroupId.value = value
  void loadTombstones()
}

function switchTab(tab: ActiveTab) {
  activeTab.value = tab
  if (tab === 'groups') void loadGroups()
  else if (tab === 'runs') void loadRuns()
  else if (tab === 'tombstones') void loadTombstones()
}

function refreshCurrentTab() {
  switchTab(activeTab.value)
}

async function onTrigger(payload: { groupId: string; dryRun: boolean }) {
  const { groupId, dryRun } = payload
  triggeringGroupId.value = `${groupId}:${dryRun ? 'dry' : 'live'}`
  try {
    const resp = await triggerAutoDream(groupId, {
      dry_run: dryRun,
      rescan_tail: triggerRescanTail.value,
    })
    toast(`已派发群 ${groupId} ${dryRun ? '试跑' : '立即整理'}请求`, 'info')
    void pollActionAndRun(resp.action_id, groupId, dryRun)
  } catch (err) {
    toast(err instanceof Error ? err.message : '触发失败', 'error')
  } finally {
    triggeringGroupId.value = ''
  }
}

async function openRunDrawer(runId: string) {
  drawerOpen.value = true
  drawerRunId.value = runId
  drawerLoading.value = true
  drawerError.value = ''
  lastRevertReport.value = null
  try {
    selectedRunDetail.value = await getAutoDreamRunDetail(runId)
  } catch (err) {
    drawerError.value = err instanceof Error ? err.message : '加载运行详情失败'
    selectedRunDetail.value = null
  } finally {
    drawerLoading.value = false
  }
}

function closeDrawer() {
  drawerOpen.value = false
  lastRevertReport.value = null
}

async function onRevertSelectedRun() {
  const run = selectedRunDetail.value?.run
  if (!run) return
  if (
    !window.confirm(
      `确认对 Run ${run.id} 执行一键逆序回滚？\n将按逆序还原本次写入的长期记忆、成员事实与自动新建成员档案（需验证 TOTP Sudo，且不会回退扫描游标）。`,
    )
  ) {
    return
  }
  reverting.value = true
  try {
    const report = await revertAutoDreamRun(run.id)
    lastRevertReport.value = report
    toast(
      `回滚完成：还原 ${report.reverted} 条，冲突跳过 ${report.skipped_conflict} 条，撤回跳过 ${report.skipped_recalled} 条`,
      'info',
    )
    selectedRunDetail.value = await getAutoDreamRunDetail(run.id)
    await Promise.all([loadRuns(), loadGroups()])
  } catch (err) {
    toast(err instanceof Error ? err.message : '回滚失败', 'error')
  } finally {
    reverting.value = false
  }
}

async function onDeleteTombstone(tombstoneId: number) {
  if (!tombstoneGroupId.value) return
  deletingTombstoneId.value = tombstoneId
  try {
    await deleteAutoDreamTombstone(tombstoneGroupId.value, tombstoneId)
    toast(`已移除墓碑 #${tombstoneId}`, 'info')
    await loadTombstones()
  } catch (err) {
    toast(err instanceof Error ? err.message : '移除墓碑失败', 'error')
  } finally {
    deletingTombstoneId.value = null
  }
}

async function onClearAllTombstones() {
  if (!tombstoneGroupId.value) return
  if (
    !window.confirm(
      `确认清空群 ${tombstoneGroupId.value} 的全部遗忘墓碑？（需验证 TOTP Sudo；清空墓碑不会降低 cleared_before_archive_id 永久水位）`,
    )
  ) {
    return
  }
  clearingTombstones.value = true
  try {
    const res = await clearAutoDreamTombstones(tombstoneGroupId.value)
    toast(`已清空 ${res.deleted} 条遗忘墓碑`, 'info')
    await Promise.all([loadTombstones(), loadGroups()])
  } catch (err) {
    toast(err instanceof Error ? err.message : '清空墓碑失败', 'error')
  } finally {
    clearingTombstones.value = false
  }
}

onMounted(() => {
  void loadGroups()
  void loadRuns()
})
</script>

<style scoped>
.auto-dream-view {
  display: flex;
  flex-direction: column;
  gap: var(--qq-gap-md);
}

.tag-ico {
  margin-right: 4px;
  vertical-align: -2px;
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
  border-radius: var(--qq-radius-sm);
  background: transparent;
  color: var(--qq-text-muted);
  cursor: pointer;
  font-size: var(--qq-text-sm);
  font-weight: 500;
}

.tab-btn.active {
  color: var(--qq-text);
  background: var(--qq-surface-2);
  border-color: var(--qq-border);
}

.tab-count {
  padding: 1px 6px;
  border-radius: 999px;
  background: var(--qq-surface-3, rgba(128, 128, 128, 0.16));
  font-size: 11px;
}
</style>
