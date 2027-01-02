<template>
  <div class="filter-bar">
    <select
      :value="groupFilter"
      class="filter-select"
      aria-label="按群号筛选"
      @change="$emit('update:groupFilter', ($event.target as HTMLSelectElement).value)"
    >
      <option value="">全部群聊</option>
      <option v-for="gid in knownGroupIds" :key="gid" :value="gid">群 {{ gid }}</option>
    </select>
    <select
      :value="statusFilter"
      class="filter-select"
      aria-label="按状态筛选"
      @change="$emit('update:statusFilter', ($event.target as HTMLSelectElement).value)"
    >
      <option value="">全部状态</option>
      <option value="completed">completed</option>
      <option value="partial">partial</option>
      <option value="running">running</option>
      <option value="failed">failed</option>
      <option value="timeout">timeout</option>
      <option value="cancelled">cancelled</option>
    </select>
    <select
      :value="modeFilter"
      class="filter-select"
      aria-label="按试跑模式筛选"
      @change="$emit('update:modeFilter', ($event.target as HTMLSelectElement).value as 'all' | 'live' | 'dry')"
    >
      <option value="all">全部模式</option>
      <option value="live">仅实跑</option>
      <option value="dry">仅试跑（Dry-Run）</option>
    </select>
    <select
      :value="triggerFilter"
      class="filter-select"
      aria-label="按触发方式筛选"
      @change="$emit('update:triggerFilter', ($event.target as HTMLSelectElement).value)"
    >
      <option value="">全部触发方式</option>
      <option value="scheduled">定时巡检</option>
      <option value="manual">手动触发</option>
    </select>
  </div>

  <div v-if="error" class="soft-note soft-note--danger" role="alert">{{ error }}</div>

  <UiLoading v-if="loading && !runs.length" />
  <UiEmpty
    v-else-if="!runs.length"
    icon="History"
    title="暂无后台整理运行记录"
    description="可在「群状态与触发」标签页发起一次试跑或手动整理。"
  />
  <div v-else class="table-wrap">
    <table class="ad-table">
      <thead>
        <tr>
          <th>Run ID</th>
          <th>群号</th>
          <th>方式 / 模式</th>
          <th>状态</th>
          <th>变更统计（记忆 / 档案）</th>
          <th>扫描 / Token</th>
          <th>耗时与时间</th>
        </tr>
      </thead>
      <tbody>
        <tr
          v-for="r in runs"
          :key="r.id"
          class="clickable-row"
          :class="{ 'clickable-row--selected': selectedRunId === r.id }"
          @click="$emit('select-run', r.id)"
        >
          <td class="mono">{{ r.id.slice(0, 14) }}</td>
          <td class="mono">{{ r.group_id }}</td>
          <td>
            <div class="cell-row">
              <UiTag size="sm" variant="info">{{ r.trigger_kind === 'manual' ? '手动' : '定时' }}</UiTag>
              <UiTag size="sm" :variant="r.dry_run ? 'cyan' : 'success'">
                {{ r.dry_run ? '试跑' : '实跑' }}
              </UiTag>
            </div>
          </td>
          <td>
            <div class="cell-row">
              <UiTag size="sm" :variant="statusTagVariant(r.status)">{{ r.status }}</UiTag>
              <UiTag v-if="r.reverted_at !== null" size="sm" variant="warn">已回滚</UiTag>
            </div>
          </td>
          <td class="mono">
            记忆 +{{ r.memory_created }}/~{{ r.memory_updated }}/-{{ r.memory_deleted }}
            ｜ 档案 +{{ r.fact_created }}/~{{ r.fact_updated }}/-{{ r.fact_retired }}<template
              v-if="r.member_created > 0"
            >
              ｜ 建档 +{{ r.member_created }}</template>
          </td>
          <td class="mono">{{ r.scanned_messages }} 条 / {{ r.total_tokens }} tok</td>
          <td>
            <div class="cell-stack">
              <span>{{ formatTs(r.started_at) }}</span>
              <span class="muted-text mono">
                {{ r.duration_seconds !== null ? `${r.duration_seconds}s` : '运行中' }}
              </span>
            </div>
          </td>
        </tr>
      </tbody>
    </table>
  </div>

  <div v-if="total > limit" class="pager">
    <UiButton size="sm" :disabled="offset === 0 || loading" @click="$emit('page', -1)">上一页</UiButton>
    <span class="muted-text">
      第 {{ Math.floor(offset / limit) + 1 }} 页 / 共 {{ Math.ceil(total / limit) }} 页（{{ total }} 条）
    </span>
    <UiButton size="sm" :disabled="offset + limit >= total || loading" @click="$emit('page', 1)">
      下一页
    </UiButton>
  </div>
</template>

<script setup lang="ts">
import UiButton from '../ui/UiButton.vue'
import UiEmpty from '../ui/UiEmpty.vue'
import UiLoading from '../ui/UiLoading.vue'
import UiTag from '../ui/UiTag.vue'
import type { AutoDreamRunSummary } from '../../api/autoDream'
import { formatTs, statusTagVariant } from './autoDreamFormat'

defineProps<{
  runs: AutoDreamRunSummary[]
  total: number
  limit: number
  offset: number
  loading: boolean
  error: string
  knownGroupIds: string[]
  groupFilter: string
  statusFilter: string
  modeFilter: 'all' | 'live' | 'dry'
  triggerFilter: string
  selectedRunId: string
}>()

defineEmits<{
  'update:groupFilter': [value: string]
  'update:statusFilter': [value: string]
  'update:modeFilter': [value: 'all' | 'live' | 'dry']
  'update:triggerFilter': [value: string]
  'select-run': [runId: string]
  page: [delta: number]
}>()
</script>

<style scoped>
.filter-bar {
  display: flex;
  align-items: center;
  gap: var(--qq-gap-sm);
  flex-wrap: wrap;
}

.filter-select {
  padding: 6px 10px;
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-sm);
  background: var(--qq-surface);
  color: var(--qq-text);
}

.table-wrap {
  overflow-x: auto;
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-md);
  background: var(--qq-surface);
}

.ad-table {
  width: 100%;
  border-collapse: collapse;
  font-size: var(--qq-text-sm);
}

.ad-table th,
.ad-table td {
  padding: 10px 12px;
  text-align: left;
  border-bottom: 1px solid var(--qq-border);
  vertical-align: top;
}

.ad-table th {
  font-weight: 600;
  color: var(--qq-text-muted);
  background: var(--qq-surface-2);
  white-space: nowrap;
}

.clickable-row {
  cursor: pointer;
}

.clickable-row:hover {
  background: var(--qq-surface-2);
}

.clickable-row--selected {
  background: color-mix(in srgb, var(--qq-accent, #3b82f6) 10%, transparent);
}

.cell-stack {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.cell-row {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.muted-text {
  color: var(--qq-text-muted);
  font-size: var(--qq-text-xs);
}

.mono {
  font-family: var(--qq-font-mono, ui-monospace, monospace);
}

.pager {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 12px;
}

.soft-note--danger {
  padding: 10px 12px;
  border-radius: var(--qq-radius-sm);
  font-size: var(--qq-text-sm);
  background: color-mix(in srgb, #dc2626 12%, transparent);
  border: 1px solid color-mix(in srgb, #dc2626 45%, transparent);
}
</style>
