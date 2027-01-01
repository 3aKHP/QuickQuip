<template>
  <section v-if="groupsData" class="overview-strip">
    <div class="overview-card">
      <span class="overview-card__label">全局默认开关</span>
      <strong>
        <UiTag size="sm" :variant="groupsData.global_enabled ? 'success' : 'info'">
          {{ groupsData.global_enabled ? '开' : '关（按群试点）' }}
        </UiTag>
      </strong>
    </div>
    <div class="overview-card">
      <span class="overview-card__label">SubAgent / 角色状态</span>
      <strong>
        <UiTag
          size="sm"
          :variant="groupsData.subagents_enabled && groupsData.role_enabled ? 'success' : 'danger'"
        >
          {{ groupsData.subagents_enabled && groupsData.role_enabled ? '就绪' : '已停用' }}
        </UiTag>
      </strong>
    </div>
    <div class="overview-card">
      <span class="overview-card__label">今日全局定时配额（{{ groupsData.today_bj }}）</span>
      <strong class="mono">
        {{ groupsData.global_daily_runs }} / {{ groupsData.max_global_runs_per_day }}
      </strong>
    </div>
    <div class="overview-card">
      <span class="overview-card__label">定时门槛 / 窗口</span>
      <strong class="mono">
        {{ groupsData.min_new_messages }} 条 / {{ groupsData.max_scan_messages }} 条
      </strong>
    </div>
  </section>

  <div class="toolbar">
    <div class="search-box">
      <UiIcon name="Search" :size="14" class="search-box__icon" />
      <input
        :value="groupSearch"
        type="search"
        placeholder="筛选群号..."
        aria-label="筛选群号"
        @input="$emit('update:groupSearch', ($event.target as HTMLInputElement).value)"
      />
    </div>
    <label class="checkbox-inline">
      <input
        :checked="rescanTail"
        type="checkbox"
        @change="$emit('update:rescanTail', ($event.target as HTMLInputElement).checked)"
      />
      <span>手动触发时重扫近期窗口（<code>rescan_tail</code>）</span>
    </label>
  </div>

  <div v-if="activePollNotice" class="soft-note soft-note--info" role="status">
    <UiIcon name="Loader2" :size="14" class="spin" />
    <span>{{ activePollNotice }}</span>
  </div>

  <div v-if="error" class="soft-note soft-note--danger" role="alert">{{ error }}</div>

  <UiLoading v-if="loading && !groupsData" />
  <UiEmpty
    v-else-if="!filteredGroups.length"
    icon="MoonStar"
    title="暂无已知群聊记录"
    description="启用群聊归档或在群 LLM 设置中开启任意群的后台整理后，将在此展示状态与手动触发入口。"
  />
  <div v-else class="table-wrap">
    <table class="ad-table">
      <thead>
        <tr>
          <th>群号与开关</th>
          <th>双域可写</th>
          <th>归档游标 / 水位</th>
          <th>角色同步</th>
          <th>今日定时配额</th>
          <th>最近运行</th>
          <th>手动触发</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="g in filteredGroups" :key="g.group_id">
          <td>
            <div class="cell-stack">
              <div class="cell-row">
                <strong class="mono">{{ g.group_id }}</strong>
                <UiTag size="sm" :variant="g.effective_enabled ? 'success' : 'info'">
                  {{ switchLabel(g) }}
                </UiTag>
                <UiTag v-if="g.is_running" size="sm" variant="warn">运行中</UiTag>
              </div>
              <span v-if="g.active_tombstone_count > 0" class="muted-text">
                活跃墓碑 {{ g.active_tombstone_count }} 条
              </span>
            </div>
          </td>
          <td>
            <div class="cell-row">
              <UiTag size="sm" :variant="g.can_write_memory ? 'success' : 'danger'">
                记忆 {{ g.can_write_memory ? '开' : '关' }}
              </UiTag>
              <UiTag size="sm" :variant="g.can_write_profiles ? 'success' : 'danger'">
                档案 {{ g.can_write_profiles ? '开' : '关' }}
              </UiTag>
            </div>
          </td>
          <td class="mono">
            <div class="cell-stack">
              <span>游标 {{ g.last_archive_id }} / 头 {{ g.archive_max_row_id }}</span>
              <span class="muted-text">清空水位 {{ g.cleared_before_archive_id }}</span>
              <UiTag v-if="g.archive_uuid_drifted" size="sm" variant="warn">归档库已漂移</UiTag>
            </div>
          </td>
          <td>
            <span class="muted-text">
              {{ g.role_synced_at ? formatTs(g.role_synced_at) : '未全量同步（保守自证）' }}
            </span>
          </td>
          <td class="mono">{{ g.daily_runs }} / {{ g.max_group_runs_per_day }}</td>
          <td>
            <div v-if="g.latest_run" class="cell-stack">
              <div class="cell-row">
                <UiTag size="sm" :variant="statusTagVariant(g.latest_run.status)">
                  {{ g.latest_run.status }}
                </UiTag>
                <UiTag v-if="g.latest_run.dry_run" size="sm" variant="cyan">试跑</UiTag>
                <button
                  type="button"
                  class="link-btn mono"
                  @click="$emit('open-run', g.latest_run.id)"
                >
                  {{ g.latest_run.id.slice(0, 11) }}
                </button>
              </div>
              <span class="muted-text">
                {{ formatTs(g.latest_run.finished_at ?? g.latest_run.started_at) }}
              </span>
            </div>
            <span v-else class="muted-text">从未运行</span>
          </td>
          <td>
            <div class="action-row">
              <UiButton
                size="sm"
                variant="ghost"
                icon="Play"
                :loading="triggeringKey === `${g.group_id}:dry`"
                :disabled="(!g.can_write_memory && !g.can_write_profiles) || g.is_running || Boolean(triggeringKey)"
                @click="$emit('trigger', { groupId: g.group_id, dryRun: true })"
              >
                试跑（Dry-Run）
              </UiButton>
              <UiButton
                size="sm"
                variant="primary"
                icon="MoonStar"
                :loading="triggeringKey === `${g.group_id}:live`"
                :disabled="(!g.can_write_memory && !g.can_write_profiles) || g.is_running || Boolean(triggeringKey)"
                @click="$emit('trigger', { groupId: g.group_id, dryRun: false })"
              >
                立即整理
              </UiButton>
            </div>
          </td>
        </tr>
      </tbody>
    </table>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import UiButton from '../ui/UiButton.vue'
import UiEmpty from '../ui/UiEmpty.vue'
import UiIcon from '../ui/UiIcon.vue'
import UiLoading from '../ui/UiLoading.vue'
import UiTag from '../ui/UiTag.vue'
import type { AutoDreamGroupStatus, AutoDreamGroupsResponse } from '../../api/autoDream'
import { formatTs, statusTagVariant, switchLabel } from './autoDreamFormat'

const props = defineProps<{
  groupsData: AutoDreamGroupsResponse | null
  loading: boolean
  error: string
  groupSearch: string
  rescanTail: boolean
  triggeringKey: string
  activePollNotice: string
}>()

defineEmits<{
  'update:groupSearch': [value: string]
  'update:rescanTail': [value: boolean]
  'open-run': [runId: string]
  trigger: [payload: { groupId: string; dryRun: boolean }]
}>()

const filteredGroups = computed<AutoDreamGroupStatus[]>(() => {
  const list = props.groupsData?.groups ?? []
  const q = props.groupSearch.trim()
  if (!q) return list
  return list.filter(g => g.group_id.includes(q))
})
</script>

<style scoped>
.overview-strip {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(190px, 1fr));
  gap: var(--qq-gap-sm);
}

.overview-card {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 12px 14px;
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-md);
  background: var(--qq-surface);
}

.overview-card__label {
  font-size: var(--qq-text-xs);
  color: var(--qq-text-muted);
}

.toolbar {
  display: flex;
  align-items: center;
  gap: var(--qq-gap-sm);
  flex-wrap: wrap;
}

.search-box {
  position: relative;
  display: inline-flex;
  align-items: center;
}

.search-box__icon {
  position: absolute;
  left: 10px;
  color: var(--qq-text-muted);
  pointer-events: none;
}

.search-box input {
  padding: 6px 10px 6px 30px;
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-sm);
  background: var(--qq-surface);
  color: var(--qq-text);
  min-width: 210px;
}

.checkbox-inline {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: var(--qq-text-sm);
  color: var(--qq-text-muted);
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

.cell-stack {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.cell-row,
.action-row {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.link-btn {
  border: none;
  background: transparent;
  color: var(--qq-accent, #3b82f6);
  cursor: pointer;
  padding: 0;
  text-decoration: underline;
  font-size: var(--qq-text-xs);
}

.muted-text {
  color: var(--qq-text-muted);
  font-size: var(--qq-text-xs);
}

.mono {
  font-family: var(--qq-font-mono, ui-monospace, monospace);
}

.soft-note {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 10px 12px;
  border-radius: var(--qq-radius-sm);
  font-size: var(--qq-text-sm);
}

.soft-note--info {
  background: color-mix(in srgb, var(--qq-accent, #3b82f6) 12%, transparent);
  border: 1px solid color-mix(in srgb, var(--qq-accent, #3b82f6) 40%, transparent);
}

.soft-note--danger {
  background: color-mix(in srgb, #dc2626 12%, transparent);
  border: 1px solid color-mix(in srgb, #dc2626 45%, transparent);
}

.spin {
  animation: qq-spin 1s linear infinite;
}

@keyframes qq-spin {
  from { transform: rotate(0deg); }
  to { transform: rotate(360deg); }
}
</style>
