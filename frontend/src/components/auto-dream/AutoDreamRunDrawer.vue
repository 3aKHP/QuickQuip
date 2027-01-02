<template>
  <div v-if="open" class="drawer-backdrop" @click.self="$emit('close')">
    <aside class="diff-drawer" aria-label="后台整理 Run Diff 详情">
      <div class="drawer-head">
        <div>
          <span class="drawer-kicker">运行详情与变更 Diff</span>
          <h3 class="mono">{{ detail?.run.id || runId }}</h3>
        </div>
        <UiButton size="sm" variant="ghost" icon="X" @click="$emit('close')">关闭</UiButton>
      </div>

      <UiLoading v-if="loading && !detail" />
      <div v-else-if="error" class="soft-note soft-note--danger" role="alert">
        {{ error }}
      </div>
      <template v-else-if="detail">
        <div class="drawer-body">
          <section class="run-meta-grid">
            <div>
              <span class="meta-label">群号</span>
              <strong class="mono">{{ detail.run.group_id }}</strong>
            </div>
            <div>
              <span class="meta-label">模式 / 状态</span>
              <div class="cell-row">
                <UiTag size="sm" :variant="detail.run.dry_run ? 'cyan' : 'success'">
                  {{ detail.run.dry_run ? '试跑（未落库）' : '实跑' }}
                </UiTag>
                <UiTag size="sm" :variant="statusTagVariant(detail.run.status)">
                  {{ detail.run.status }}
                </UiTag>
                <UiTag v-if="detail.run.reverted_at !== null" size="sm" variant="warn">
                  已回滚
                </UiTag>
              </div>
            </div>
            <div>
              <span class="meta-label">扫描窗口</span>
              <strong class="mono">
                ({{ detail.run.cursor_start_id }}, {{ detail.run.cursor_end_id }}]
                · {{ detail.run.scanned_messages }} 条
              </strong>
            </div>
            <div>
              <span class="meta-label">模型 / 工具 / Token</span>
              <strong class="mono">
                {{ detail.run.model_calls }} / {{ detail.run.tool_calls }} /
                {{ detail.run.total_tokens }}
              </strong>
            </div>
          </section>

          <div
            v-if="detail.indeterminate_mutations > 0"
            class="soft-note soft-note--warn"
            role="alert"
          >
            <UiIcon name="AlertTriangle" :size="14" />
            <span>
              本次运行存在 <strong>{{ detail.indeterminate_mutations }}</strong> 条跨库回写中断记录（<code>indeterminate_before_commit_ack</code>），请人工核对目标档案状态；其余已确认条目仍可正常回滚。
            </span>
          </div>

          <div v-if="detail.run.summary_text" class="summary-box">
            <span class="meta-label">模型整理摘要</span>
            <p>{{ detail.run.summary_text }}</p>
          </div>

          <div v-if="detail.run.error_code" class="soft-note soft-note--danger">
            错误码：<code class="mono">{{ detail.run.error_code }}</code>
            <span v-if="detail.run.error_message">（{{ detail.run.error_message }}）</span>
          </div>

          <section v-if="canRevert" class="revert-box">
            <div class="revert-box__info">
              <strong>一键逆序无损回滚</strong>
              <p class="muted-text">
                按 <code>seq DESC</code> 逆序还原本次实跑的所有已确认变更；已被外部修改或证据已撤回的条目自动跳过，且不会回退扫描游标。
              </p>
            </div>
            <UiButton
              variant="danger"
              icon="RotateCcw"
              :loading="reverting"
              @click="$emit('revert')"
            >
              一键逆序回滚（需 Sudo）
            </UiButton>
          </section>

          <div v-if="lastRevertReport" class="soft-note soft-note--ok" role="status">
            回滚完成：还原 <strong>{{ lastRevertReport.reverted }}</strong> 条、冲突跳过
            <strong>{{ lastRevertReport.skipped_conflict }}</strong> 条、撤回跳过
            <strong>{{ lastRevertReport.skipped_recalled }}</strong> 条、失败
            <strong>{{ lastRevertReport.failed }}</strong> 条。
          </div>

          <section class="mutations-section">
            <h4>变更明细（{{ detail.mutations.length }} 条）</h4>
            <UiEmpty
              v-if="!detail.mutations.length"
              compact
              icon="ListChecks"
              title="本次运行无变更记录"
            />
            <div v-else class="mutation-list">
              <article
                v-for="m in detail.mutations"
                :key="m.id"
                class="mutation-card"
                :class="{ 'mutation-card--warn': m.indeterminate }"
              >
                <div class="mutation-card__head">
                  <div class="cell-row">
                    <span class="mono seq-badge">#{{ m.seq }}</span>
                    <UiTag size="sm" :variant="domainTagVariant(m.target_domain)">
                      {{ domainLabel(m.target_domain) }}
                    </UiTag>
                    <UiTag size="sm" :variant="actionTagVariant(m.action)">
                      {{ actionLabel(m.action) }}
                    </UiTag>
                    <span class="mono muted-text">target={{ m.target_id }}</span>
                    <span v-if="m.member_id" class="mono muted-text">member={{ m.member_id }}</span>
                  </div>
                  <div class="cell-row">
                    <UiTag v-if="m.indeterminate" size="sm" variant="danger">
                      跨库回写中断·状态未确认
                    </UiTag>
                    <UiTag
                      v-if="m.revert_status && m.revert_status !== 'none'"
                      size="sm"
                      :variant="revertTagVariant(m.revert_status)"
                    >
                      {{ revertStatusLabel(m.revert_status) }}
                    </UiTag>
                  </div>
                </div>

                <p v-if="m.reason" class="mutation-reason">整理理由：{{ m.reason }}</p>
                <p v-if="m.revert_detail" class="muted-text mono">
                  回滚说明：{{ m.revert_detail }}
                </p>

                <div v-if="m.evidence_refs.length" class="evidence-chips">
                  <span class="muted-text">证据：</span>
                  <span v-for="refId in m.evidence_refs" :key="refId" class="evidence-chip mono">
                    {{ refId }}
                  </span>
                </div>

                <div class="diff-grid">
                  <div class="diff-pane diff-pane--before">
                    <span class="diff-pane__label">变更前（Before）</span>
                    <pre v-if="m.before">{{ formatSnapshot(m.before) }}</pre>
                    <span v-else class="muted-text">无（新建条目）</span>
                  </div>
                  <div class="diff-pane diff-pane--after">
                    <span class="diff-pane__label">变更后（After）</span>
                    <pre v-if="m.after">{{ formatSnapshot(m.after) }}</pre>
                    <span v-else class="muted-text">已删除</span>
                  </div>
                </div>
              </article>
            </div>
          </section>
        </div>
      </template>
    </aside>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import UiButton from '../ui/UiButton.vue'
import UiEmpty from '../ui/UiEmpty.vue'
import UiIcon from '../ui/UiIcon.vue'
import UiLoading from '../ui/UiLoading.vue'
import UiTag from '../ui/UiTag.vue'
import type { AutoDreamRunDetailResponse, RevertAutoDreamResponse } from '../../api/autoDream'
import {
  actionLabel,
  actionTagVariant,
  domainLabel,
  domainTagVariant,
  formatSnapshot,
  revertStatusLabel,
  revertTagVariant,
  statusTagVariant,
} from './autoDreamFormat'

const props = defineProps<{
  open: boolean
  runId: string
  loading: boolean
  error: string
  detail: AutoDreamRunDetailResponse | null
  reverting: boolean
  lastRevertReport: RevertAutoDreamResponse | null
}>()

defineEmits<{
  close: []
  revert: []
}>()

const canRevert = computed(() => {
  const run = props.detail?.run
  if (!run) return false
  return !run.dry_run && run.status !== 'running' && run.reverted_at === null
})
</script>

<style scoped>
.drawer-backdrop {
  position: fixed;
  inset: 0;
  background: rgba(0, 0, 0, 0.45);
  display: flex;
  justify-content: flex-end;
  z-index: 90;
}

.diff-drawer {
  width: min(760px, 95vw);
  height: 100%;
  background: var(--qq-surface);
  border-left: 1px solid var(--qq-border);
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

.drawer-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 14px 18px;
  border-bottom: 1px solid var(--qq-border);
}

.drawer-kicker {
  font-size: var(--qq-text-xs);
  color: var(--qq-text-muted);
}

.drawer-head h3 {
  margin: 2px 0 0;
  font-size: var(--qq-text-md);
}

.drawer-body {
  flex: 1;
  overflow-y: auto;
  padding: 16px 18px;
  display: flex;
  flex-direction: column;
  gap: var(--qq-gap-md);
}

.run-meta-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px 14px;
  padding: 12px;
  border-radius: var(--qq-radius-sm);
  background: var(--qq-surface-2);
}

.meta-label {
  display: block;
  font-size: var(--qq-text-xs);
  color: var(--qq-text-muted);
  margin-bottom: 4px;
}

.summary-box {
  padding: 12px;
  border-radius: var(--qq-radius-sm);
  border: 1px solid var(--qq-border);
  background: var(--qq-surface-2);
}

.summary-box p {
  margin: 0;
  white-space: pre-wrap;
  font-size: var(--qq-text-sm);
}

.revert-box {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 12px 14px;
  border: 1px solid color-mix(in srgb, #dc2626 35%, transparent);
  border-radius: var(--qq-radius-sm);
  background: color-mix(in srgb, #dc2626 6%, transparent);
  flex-wrap: wrap;
}

.revert-box__info p {
  margin: 4px 0 0;
}

.mutations-section h4 {
  margin: 0 0 10px;
  font-size: var(--qq-text-md);
}

.mutation-list {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.mutation-card {
  padding: 12px;
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-sm);
  background: var(--qq-surface-2);
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.mutation-card--warn {
  border-color: #dc2626;
}

.mutation-card__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}

.cell-row {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.seq-badge {
  font-weight: 600;
  font-size: var(--qq-text-xs);
}

.mutation-reason {
  margin: 0;
  font-size: var(--qq-text-sm);
}

.evidence-chips {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.evidence-chip {
  padding: 2px 6px;
  border-radius: 4px;
  background: var(--qq-surface);
  border: 1px solid var(--qq-border);
  font-size: 11px;
}

.diff-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
}

.diff-pane {
  padding: 8px 10px;
  border-radius: 6px;
  background: var(--qq-surface);
  border: 1px solid var(--qq-border);
  overflow-x: auto;
}

.diff-pane--before {
  border-left: 3px solid #d97706;
}

.diff-pane--after {
  border-left: 3px solid #16a34a;
}

.diff-pane__label {
  display: block;
  font-size: 11px;
  color: var(--qq-text-muted);
  margin-bottom: 4px;
}

.diff-pane pre {
  margin: 0;
  font-size: 12px;
  white-space: pre-wrap;
  word-break: break-word;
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

.soft-note--warn {
  background: color-mix(in srgb, #d97706 12%, transparent);
  border: 1px solid color-mix(in srgb, #d97706 45%, transparent);
}

.soft-note--danger {
  background: color-mix(in srgb, #dc2626 12%, transparent);
  border: 1px solid color-mix(in srgb, #dc2626 45%, transparent);
}

.soft-note--ok {
  background: color-mix(in srgb, #16a34a 12%, transparent);
  border: 1px solid color-mix(in srgb, #16a34a 45%, transparent);
}

@media (max-width: 760px) {
  .diff-grid,
  .run-meta-grid {
    grid-template-columns: 1fr;
  }
}
</style>
