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

    <!-- ════════════════ Tab 1: 群状态与触发 ════════════════ -->
    <template v-if="activeTab === 'groups'">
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
            v-model="groupSearch"
            type="search"
            placeholder="筛选群号..."
            aria-label="筛选群号"
          />
        </div>
        <label class="checkbox-inline">
          <input v-model="triggerRescanTail" type="checkbox" />
          <span>手动触发时重扫近期窗口（<code>rescan_tail</code>）</span>
        </label>
      </div>

      <div v-if="activePollNotice" class="soft-note soft-note--info" role="status">
        <UiIcon name="Loader2" :size="14" class="spin" />
        <span>{{ activePollNotice }}</span>
      </div>

      <div v-if="groupsError" class="soft-note soft-note--danger" role="alert">{{ groupsError }}</div>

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
              <td class="mono">
                {{ g.daily_runs }} / {{ g.max_group_runs_per_day }}
              </td>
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
                      @click="openRunDrawerFromSummary(g.latest_run.id)"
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
                    :loading="triggeringGroupId === `${g.group_id}:dry`"
                    :disabled="(!g.can_write_memory && !g.can_write_profiles) || g.is_running || Boolean(triggeringGroupId)"
                    @click="onTrigger(g.group_id, true)"
                  >
                    试跑（Dry-Run）
                  </UiButton>
                  <UiButton
                    size="sm"
                    variant="primary"
                    icon="MoonStar"
                    :loading="triggeringGroupId === `${g.group_id}:live`"
                    :disabled="(!g.can_write_memory && !g.can_write_profiles) || g.is_running || Boolean(triggeringGroupId)"
                    @click="onTrigger(g.group_id, false)"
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

    <!-- ════════════════ Tab 2: 运行记录与 Diff 回滚 ════════════════ -->
    <template v-else-if="activeTab === 'runs'">
      <div class="filter-bar">
        <select v-model="runGroupFilter" class="filter-select" aria-label="按群号筛选" @change="resetAndLoadRuns">
          <option value="">全部群聊</option>
          <option v-for="gid in knownGroupIds" :key="gid" :value="gid">群 {{ gid }}</option>
        </select>
        <select v-model="runStatusFilter" class="filter-select" aria-label="按状态筛选" @change="resetAndLoadRuns">
          <option value="">全部状态</option>
          <option value="completed">completed</option>
          <option value="partial">partial</option>
          <option value="running">running</option>
          <option value="failed">failed</option>
          <option value="timeout">timeout</option>
          <option value="cancelled">cancelled</option>
        </select>
        <select v-model="runModeFilter" class="filter-select" aria-label="按试跑模式筛选" @change="resetAndLoadRuns">
          <option value="all">全部模式</option>
          <option value="live">仅实跑</option>
          <option value="dry">仅试跑（Dry-Run）</option>
        </select>
        <select v-model="runTriggerFilter" class="filter-select" aria-label="按触发方式筛选" @change="resetAndLoadRuns">
          <option value="">全部触发方式</option>
          <option value="scheduled">定时巡检</option>
          <option value="manual">手动触发</option>
        </select>
      </div>

      <div v-if="runsError" class="soft-note soft-note--danger" role="alert">{{ runsError }}</div>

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
              :class="{ 'clickable-row--selected': drawerOpen && selectedRunDetail?.run.id === r.id }"
              @click="openRunDrawer(r.id)"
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
                ｜ 档案 +{{ r.fact_created }}/~{{ r.fact_updated }}/-{{ r.fact_retired }}
              </td>
              <td class="mono">
                {{ r.scanned_messages }} 条 / {{ r.total_tokens }} tok
              </td>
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

      <div v-if="runsTotal > runsLimit" class="pager">
        <UiButton size="sm" :disabled="runsOffset === 0 || loading" @click="pageRuns(-1)">上一页</UiButton>
        <span class="muted-text">
          第 {{ Math.floor(runsOffset / runsLimit) + 1 }} 页 / 共 {{ Math.ceil(runsTotal / runsLimit) }} 页（{{ runsTotal }} 条）
        </span>
        <UiButton
          size="sm"
          :disabled="runsOffset + runsLimit >= runsTotal || loading"
          @click="pageRuns(1)"
        >
          下一页
        </UiButton>
      </div>
    </template>

    <!-- ════════════════ Tab 3: 遗忘墓碑 ════════════════ -->
    <template v-else-if="activeTab === 'tombstones'">
      <div class="filter-bar">
        <select
          v-model="tombstoneGroupId"
          class="filter-select"
          aria-label="选择墓碑群号"
          @change="resetAndLoadTombstones"
        >
          <option value="" disabled>选择群聊</option>
          <option v-for="gid in knownGroupIds" :key="gid" :value="gid">群 {{ gid }}</option>
        </select>

        <span v-if="tombstonesData" class="watermark-pill mono">
          永久清空水位 cleared_before_archive_id：{{ tombstonesData.cleared_before_archive_id }}
        </span>

        <UiButton
          v-if="tombstoneGroupId && tombstonesData && tombstonesData.total > 0"
          size="sm"
          variant="danger"
          icon="Trash2"
          :loading="clearingTombstones"
          @click="onClearAllTombstones"
        >
          清空全部墓碑（需 Sudo）
        </UiButton>
      </div>

      <p class="muted-text tombstone-note">
        单条删除群记忆自动写入 90 天过期墓碑，防止后台整理重新复活该记忆；清空全部墓碑不会降低 <code>cleared_before_archive_id</code> 永久水位。
      </p>

      <div v-if="tombstonesError" class="soft-note soft-note--danger" role="alert">{{ tombstonesError }}</div>

      <UiEmpty
        v-if="!tombstoneGroupId"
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
                  :loading="deletingTombstoneId === t.id"
                  @click="onDeleteTombstone(t.id)"
                >
                  移除
                </UiButton>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </template>

    <!-- ════════════════ Right Diff Detail Drawer ════════════════ -->
    <div v-if="drawerOpen" class="drawer-backdrop" @click.self="closeDrawer">
      <aside class="diff-drawer" aria-label="后台整理 Run Diff 详情">
        <div class="drawer-head">
          <div>
            <span class="drawer-kicker">运行详情与变更 Diff</span>
            <h3 class="mono">{{ selectedRunDetail?.run.id || drawerRunId }}</h3>
          </div>
          <UiButton size="sm" variant="ghost" icon="X" @click="closeDrawer">关闭</UiButton>
        </div>

        <UiLoading v-if="drawerLoading && !selectedRunDetail" />
        <div v-else-if="drawerError" class="soft-note soft-note--danger" role="alert">
          {{ drawerError }}
        </div>
        <template v-else-if="selectedRunDetail">
          <div class="drawer-body">
            <section class="run-meta-grid">
              <div>
                <span class="meta-label">群号</span>
                <strong class="mono">{{ selectedRunDetail.run.group_id }}</strong>
              </div>
              <div>
                <span class="meta-label">模式 / 状态</span>
                <div class="cell-row">
                  <UiTag size="sm" :variant="selectedRunDetail.run.dry_run ? 'cyan' : 'success'">
                    {{ selectedRunDetail.run.dry_run ? '试跑（未落库）' : '实跑' }}
                  </UiTag>
                  <UiTag size="sm" :variant="statusTagVariant(selectedRunDetail.run.status)">
                    {{ selectedRunDetail.run.status }}
                  </UiTag>
                  <UiTag v-if="selectedRunDetail.run.reverted_at !== null" size="sm" variant="warn">
                    已回滚
                  </UiTag>
                </div>
              </div>
              <div>
                <span class="meta-label">扫描窗口</span>
                <strong class="mono">
                  ({{ selectedRunDetail.run.cursor_start_id }}, {{ selectedRunDetail.run.cursor_end_id }}]
                  · {{ selectedRunDetail.run.scanned_messages }} 条
                </strong>
              </div>
              <div>
                <span class="meta-label">模型 / 工具 / Token</span>
                <strong class="mono">
                  {{ selectedRunDetail.run.model_calls }} / {{ selectedRunDetail.run.tool_calls }} /
                  {{ selectedRunDetail.run.total_tokens }}
                </strong>
              </div>
            </section>

            <div
              v-if="selectedRunDetail.indeterminate_mutations > 0"
              class="soft-note soft-note--warn"
              role="alert"
            >
              <UiIcon name="AlertTriangle" :size="14" />
              <span>
                本次运行存在 <strong>{{ selectedRunDetail.indeterminate_mutations }}</strong> 条跨库回写中断记录（<code>indeterminate_before_commit_ack</code>），请人工核对目标档案状态；其余已确认条目仍可正常回滚。
              </span>
            </div>

            <div v-if="selectedRunDetail.run.summary_text" class="summary-box">
              <span class="meta-label">模型整理摘要</span>
              <p>{{ selectedRunDetail.run.summary_text }}</p>
            </div>

            <div v-if="selectedRunDetail.run.error_code" class="soft-note soft-note--danger">
              错误码：<code class="mono">{{ selectedRunDetail.run.error_code }}</code>
              <span v-if="selectedRunDetail.run.error_message">（{{ selectedRunDetail.run.error_message }}）</span>
            </div>

            <!-- Revert panel -->
            <section v-if="canRevertSelectedRun" class="revert-box">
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
                @click="onRevertSelectedRun"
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
              <h4>变更明细（{{ selectedRunDetail.mutations.length }} 条）</h4>
              <UiEmpty
                v-if="!selectedRunDetail.mutations.length"
                compact
                icon="ListChecks"
                title="本次运行无变更记录"
              />
              <div v-else class="mutation-list">
                <article
                  v-for="m in selectedRunDetail.mutations"
                  :key="m.id"
                  class="mutation-card"
                  :class="{ 'mutation-card--warn': m.indeterminate }"
                >
                  <div class="mutation-card__head">
                    <div class="cell-row">
                      <span class="mono seq-badge">#{{ m.seq }}</span>
                      <UiTag size="sm" :variant="m.target_domain === 'memory' ? 'info' : 'accent'">
                        {{ m.target_domain === 'memory' ? '长期记忆' : '成员事实' }}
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
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import UiButton from '../components/ui/UiButton.vue'
import UiEmpty from '../components/ui/UiEmpty.vue'
import UiIcon from '../components/ui/UiIcon.vue'
import UiLoading from '../components/ui/UiLoading.vue'
import UiPageHeader from '../components/ui/UiPageHeader.vue'
import UiTag from '../components/ui/UiTag.vue'
import {
  clearAutoDreamTombstones,
  deleteAutoDreamTombstone,
  getAutoDreamRunDetail,
  getRuntimeAction,
  listAutoDreamGroups,
  listAutoDreamRuns,
  listAutoDreamTombstones,
  revertAutoDreamRun,
  triggerAutoDream,
  type AutoDreamGroupStatus,
  type AutoDreamGroupsResponse,
  type AutoDreamRunDetailResponse,
  type AutoDreamRunSummary,
  type AutoDreamTombstonesResponse,
  type RevertAutoDreamResponse,
} from '../api/autoDream'
import { useAuth } from '../composables/useAuth'
import { toast } from '../toast'

const { sudo } = useAuth()

type ActiveTab = 'groups' | 'runs' | 'tombstones'

const activeTab = ref<ActiveTab>('groups')
const loading = ref(false)

// Tab 1: Groups
const groupsData = ref<AutoDreamGroupsResponse | null>(null)
const groupsError = ref('')
const groupSearch = ref('')
const triggerRescanTail = ref(false)
const triggeringGroupId = ref('')
const activePollNotice = ref('')

// Tab 2: Runs
const runs = ref<AutoDreamRunSummary[]>([])
const runsTotal = ref(0)
const runsLimit = 20
const runsOffset = ref(0)
const runsError = ref('')
const runGroupFilter = ref('')
const runStatusFilter = ref('')
const runModeFilter = ref<'all' | 'live' | 'dry'>('all')
const runTriggerFilter = ref('')

// Tab 3: Tombstones
const tombstoneGroupId = ref('')
const tombstonesData = ref<AutoDreamTombstonesResponse | null>(null)
const tombstonesError = ref('')
const deletingTombstoneId = ref<number | null>(null)
const clearingTombstones = ref(false)

// Drawer
const drawerOpen = ref(false)
const drawerRunId = ref('')
const drawerLoading = ref(false)
const drawerError = ref('')
const selectedRunDetail = ref<AutoDreamRunDetailResponse | null>(null)
const reverting = ref(false)
const lastRevertReport = ref<RevertAutoDreamResponse | null>(null)

let pollCancelled = false
let pollTimer: ReturnType<typeof setTimeout> | null = null

const knownGroupIds = computed<string[]>(() => {
  const ids = new Set<string>()
  for (const g of groupsData.value?.groups ?? []) ids.add(g.group_id)
  for (const r of runs.value) ids.add(r.group_id)
  return Array.from(ids).sort()
})

const filteredGroups = computed<AutoDreamGroupStatus[]>(() => {
  const list = groupsData.value?.groups ?? []
  const q = groupSearch.value.trim()
  if (!q) return list
  return list.filter(g => g.group_id.includes(q))
})

const canRevertSelectedRun = computed(() => {
  const run = selectedRunDetail.value?.run
  if (!run) return false
  return !run.dry_run && run.status !== 'running' && run.reverted_at === null
})

function switchLabel(g: AutoDreamGroupStatus): string {
  if (g.explicit_flag === true) return '显式开'
  if (g.explicit_flag === false) return '显式关'
  return g.effective_enabled ? '继承开' : '继承关'
}

function statusTagVariant(status: string): 'success' | 'warn' | 'danger' | 'info' {
  if (status === 'completed') return 'success'
  if (status === 'partial' || status === 'running') return 'warn'
  if (status === 'failed' || status === 'timeout') return 'danger'
  return 'info'
}

function actionTagVariant(action: string): 'success' | 'info' | 'danger' | 'warn' {
  if (action === 'create') return 'success'
  if (action === 'update') return 'info'
  if (action === 'delete') return 'danger'
  return 'warn'
}

function actionLabel(action: string): string {
  if (action === 'create') return '新增'
  if (action === 'update') return '更新'
  if (action === 'delete') return '删除'
  if (action === 'retire') return '归档退役'
  return action
}

function revertTagVariant(status: string): 'success' | 'warn' | 'danger' | 'info' {
  if (status === 'reverted') return 'success'
  if (status === 'skipped_conflict' || status === 'skipped_recalled') return 'warn'
  if (status === 'failed') return 'danger'
  return 'info'
}

function revertStatusLabel(status: string): string {
  if (status === 'reverted') return '已回滚'
  if (status === 'skipped_conflict') return '冲突跳过'
  if (status === 'skipped_recalled') return '撤回跳过'
  if (status === 'failed') return '回滚失败'
  return status
}

function deletedByLabel(deletedBy: string): string {
  if (deletedBy === 'command') return '/forget 指令'
  if (deletedBy === 'model') return '对话删除'
  if (deletedBy === 'web') return 'Web 管理台'
  return deletedBy || '未知'
}

function formatTs(ts: number | null | undefined): string {
  if (!ts) return '—'
  const d = new Date(ts * 1000)
  if (Number.isNaN(d.getTime())) return '—'
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
}

function formatSnapshot(snap: Record<string, unknown>): string {
  const picked: Record<string, unknown> = {}
  for (const key of ['title', 'description', 'content', 'category', 'status', 'version', 'writer', 'sticky_level']) {
    if (snap[key] !== undefined && snap[key] !== null && snap[key] !== '') {
      picked[key] = snap[key]
    }
  }
  return JSON.stringify(Object.keys(picked).length ? picked : snap, null, 2)
}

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

function resetAndLoadTombstones() {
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

function waitMs(ms: number): Promise<void> {
  return new Promise(resolve => {
    pollTimer = setTimeout(resolve, ms)
  })
}

async function pollActionAndRun(actionId: string, groupId: string, dryRun: boolean) {
  const modeLabel = dryRun ? '试跑' : '整理'
  activePollNotice.value = `群 ${groupId} 已入队${modeLabel}动作（${actionId.slice(0, 8)}），等待 Bot 接单…`
  let runId = ''

  for (let attempt = 0; attempt < 30 && !pollCancelled; attempt++) {
    try {
      const action = await getRuntimeAction(actionId)
      if (action.status === 'completed') {
        const res = action.result || {}
        if (res.ok && typeof res.run_id === 'string' && res.run_id) {
          runId = res.run_id
          break
        }
        const errMsg = typeof res.error === 'string' ? res.error : `派发被拒绝（${String(res.status || 'rejected')}）`
        activePollNotice.value = ''
        toast(errMsg, 'error')
        await loadGroups()
        return
      }
      if (action.status === 'failed') {
        activePollNotice.value = ''
        toast(action.error || 'Bot 执行触发动作失败', 'error')
        await loadGroups()
        return
      }
    } catch {
      // Transient network hiccup: keep polling briefly
    }
    await waitMs(1000)
  }

  if (pollCancelled) return
  if (!runId) {
    activePollNotice.value = ''
    toast('动作等待超时，请稍后在运行记录中查看结果', 'info')
    await loadGroups()
    return
  }

  activePollNotice.value = `群 ${groupId} 后台${modeLabel}运行中（Run ${runId.slice(0, 11)}）…`
  for (let attempt = 0; attempt < 90 && !pollCancelled; attempt++) {
    try {
      const detail = await getAutoDreamRunDetail(runId)
      if (detail.run.status !== 'running') {
        activePollNotice.value = ''
        toast(
          `群 ${groupId} ${modeLabel}已结束（${detail.run.status}）`,
          detail.run.status === 'completed' || detail.run.status === 'partial' ? 'info' : 'error',
        )
        await Promise.all([loadGroups(), loadRuns()])
        selectedRunDetail.value = detail
        drawerRunId.value = runId
        drawerOpen.value = true
        return
      }
    } catch {
      // Keep polling until terminal status
    }
    await waitMs(2000)
  }

  if (!pollCancelled) {
    activePollNotice.value = ''
    toast(`Run ${runId.slice(0, 11)} 仍在后台执行，可稍后在运行记录中查看`, 'info')
  }
}

async function onTrigger(groupId: string, dryRun: boolean) {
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

function openRunDrawerFromSummary(runId: string) {
  void openRunDrawer(runId)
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
      `确认对 Run ${run.id} 执行一键逆序回滚？\n将按逆序还原本次写入的长期记忆与成员事实（需验证 TOTP Sudo，且不会回退扫描游标）。`,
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

onBeforeUnmount(() => {
  pollCancelled = true
  if (pollTimer !== null) {
    clearTimeout(pollTimer)
    pollTimer = null
  }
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

.toolbar,
.filter-bar {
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

.filter-select {
  padding: 6px 10px;
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-sm);
  background: var(--qq-surface);
  color: var(--qq-text);
}

.checkbox-inline {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: var(--qq-text-sm);
  color: var(--qq-text-muted);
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

.pager {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 12px;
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

.spin {
  animation: qq-spin 1s linear infinite;
}

@keyframes qq-spin {
  from { transform: rotate(0deg); }
  to { transform: rotate(360deg); }
}

@media (max-width: 760px) {
  .diff-grid,
  .run-meta-grid {
    grid-template-columns: 1fr;
  }
}
</style>
