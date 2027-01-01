<template>
  <div class="filter-bar">
    <select
      :value="groupId"
      class="filter-select"
      aria-label="选择墓碑群号"
      @change="$emit('update:groupId', ($event.target as HTMLSelectElement).value)"
    >
      <option value="" disabled>选择群聊</option>
      <option v-for="gid in knownGroupIds" :key="gid" :value="gid">群 {{ gid }}</option>
    </select>

    <span v-if="tombstonesData" class="watermark-pill mono">
      永久清空水位 cleared_before_archive_id：{{ tombstonesData.cleared_before_archive_id }}
    </span>

    <UiButton
      v-if="groupId && tombstonesData && tombstonesData.total > 0"
      size="sm"
      variant="danger"
      icon="Trash2"
      :loading="clearing"
      @click="$emit('clear-all')"
    >
      清空全部墓碑（需 Sudo）
    </UiButton>
  </div>

  <p class="muted-text tombstone-note">
    单条删除群记忆自动写入 90 天过期墓碑，防止后台整理重新复活该记忆；清空全部墓碑不会降低
    <code>cleared_before_archive_id</code> 永久水位。
  </p>

  <div v-if="error" class="soft-note soft-note--danger" role="alert">{{ error }}</div>

  <UiEmpty
    v-if="!groupId"
    icon="ShieldAlert"
    title="请先选择一个群聊"
    description="选择群号后查看该群 90 天内未过期遗忘墓碑与永久清空水位。"
  />
  <UiLoading v-else-if="loading && !tombstonesData" />
  <UiEmpty
    v-else-if="tombstonesData && !tombstonesData.items.length"
    icon="ShieldCheck"
    title="当前群暂无未过期遗忘墓碑"
    description="通过 /forget、对话删除或 Web 删除群记忆后将自动生成墓碑记录。"
  />
  <div v-else-if="tombstonesData" class="table-wrap">
    <table class="ad-table">
      <thead>
        <tr>
          <th>ID</th>
          <th>标题 / 摘录提示</th>
          <th>来源</th>
          <th>内容指纹</th>
          <th>创建与过期时间</th>
          <th>操作</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="t in tombstonesData.items" :key="t.id">
          <td class="mono">#{{ t.id }}</td>
          <td>
            <div class="cell-stack">
              <strong>{{ t.title_hint || '（无标题提示）' }}</strong>
              <span class="muted-text">{{ t.summary_hint || '—' }}</span>
            </div>
          </td>
          <td>
            <UiTag size="sm" variant="info">{{ deletedByLabel(t.deleted_by) }}</UiTag>
          </td>
          <td class="mono">{{ t.content_sha256.slice(0, 12) }}…</td>
          <td>
            <div class="cell-stack">
              <span>建：{{ formatTs(t.created_at) }}</span>
              <span class="muted-text">止：{{ formatTs(t.expires_at) }}</span>
            </div>
          </td>
          <td>
            <UiButton
              size="sm"
              variant="ghost"
              icon="Trash2"
              :loading="deletingId === t.id"
              @click="$emit('delete-one', t.id)"
            >
              移除
            </UiButton>
          </td>
        </tr>
      </tbody>
    </table>
  </div>
</template>

<script setup lang="ts">
import UiButton from '../ui/UiButton.vue'
import UiEmpty from '../ui/UiEmpty.vue'
import UiLoading from '../ui/UiLoading.vue'
import UiTag from '../ui/UiTag.vue'
import type { AutoDreamTombstonesResponse } from '../../api/autoDream'
import { deletedByLabel, formatTs } from './autoDreamFormat'

defineProps<{
  groupId: string
  knownGroupIds: string[]
  tombstonesData: AutoDreamTombstonesResponse | null
  loading: boolean
  error: string
  deletingId: number | null
  clearing: boolean
}>()

defineEmits<{
  'update:groupId': [value: string]
  'delete-one': [tombstoneId: number]
  'clear-all': []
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

.watermark-pill {
  padding: 5px 10px;
  border-radius: var(--qq-radius-sm);
  background: var(--qq-surface-2);
  border: 1px solid var(--qq-border);
  font-size: var(--qq-text-xs);
}

.tombstone-note {
  margin: 0;
  font-size: var(--qq-text-sm);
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

.muted-text {
  color: var(--qq-text-muted);
  font-size: var(--qq-text-xs);
}

.mono {
  font-family: var(--qq-font-mono, ui-monospace, monospace);
}

.soft-note--danger {
  padding: 10px 12px;
  border-radius: var(--qq-radius-sm);
  font-size: var(--qq-text-sm);
  background: color-mix(in srgb, #dc2626 12%, transparent);
  border: 1px solid color-mix(in srgb, #dc2626 45%, transparent);
}
</style>
