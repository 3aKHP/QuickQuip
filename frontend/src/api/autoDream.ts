import { request } from './index'
import type { RuntimeActionStatus } from './llmRuntime'

export type { RuntimeActionStatus }

export type AutoDreamRunStatus =
  | 'running'
  | 'completed'
  | 'partial'
  | 'failed'
  | 'timeout'
  | 'cancelled'

export type AutoDreamTriggerKind = 'scheduled' | 'manual'
export type AutoDreamTargetDomain = 'memory' | 'member_fact' | 'member'
export type AutoDreamMutationAction = 'create' | 'update' | 'delete' | 'retire'
export type AutoDreamRevertStatus =
  | 'none'
  | 'reverted'
  | 'skipped_conflict'
  | 'skipped_recalled'
  | 'failed'

export interface AutoDreamRunSummary {
  id: string
  group_id: string
  trigger_kind: AutoDreamTriggerKind | string
  dry_run: boolean
  status: AutoDreamRunStatus | string
  cursor_start_id: number
  cursor_end_id: number
  scanned_messages: number
  skipped_older: number
  model_calls: number
  tool_calls: number
  total_tokens: number
  memory_created: number
  memory_updated: number
  memory_deleted: number
  member_created: number
  fact_created: number
  fact_updated: number
  fact_retired: number
  skipped_conflict: number
  skipped_tombstone: number
  skipped_recalled: number
  summary_text: string
  error_code: string
  error_message: string
  started_at: number
  finished_at: number | null
  duration_seconds: number | null
  reverted_at: number | null
  reverted_by: string
}

export interface AutoDreamGroupStatus {
  group_id: string
  effective_enabled: boolean
  explicit_flag: boolean | null
  can_write_memory: boolean
  can_write_profiles: boolean
  last_archive_id: number
  cleared_before_archive_id: number
  archive_max_row_id: number
  archive_uuid_drifted: boolean
  role_synced_at: number | null
  last_run_at: number
  last_run_id: string
  last_status: string
  daily_runs: number
  max_group_runs_per_day: number
  consecutive_failures: number
  next_retry_after: number
  is_running: boolean
  active_tombstone_count: number
  latest_run: AutoDreamRunSummary | null
}

export interface AutoDreamGroupsResponse {
  global_enabled: boolean
  subagents_enabled: boolean
  role_enabled: boolean
  today_bj: string
  global_daily_runs: number
  max_global_runs_per_day: number
  max_group_runs_per_day: number
  min_new_messages: number
  max_scan_messages: number
  groups: AutoDreamGroupStatus[]
}

export interface ListAutoDreamRunsQuery {
  group_id?: string
  status?: string
  dry_run?: boolean | null
  trigger_kind?: string
  limit?: number
  offset?: number
}

export interface AutoDreamRunListResponse {
  total: number
  limit: number
  offset: number
  items: AutoDreamRunSummary[]
}

export interface AutoDreamMutationRecord {
  id: number
  run_id: string
  seq: number
  group_id: string
  target_domain: AutoDreamTargetDomain | string
  action: AutoDreamMutationAction | string
  target_id: string
  member_id: string
  before: Record<string, unknown> | null
  after: Record<string, unknown> | null
  evidence_refs: string[]
  reason: string
  dry_run: boolean
  applied: boolean
  revert_status: AutoDreamRevertStatus | string
  revert_detail: string
  indeterminate: boolean
  created_at: number
}

export interface AutoDreamRunDetailResponse {
  run: AutoDreamRunSummary
  indeterminate_mutations: number
  mutations: AutoDreamMutationRecord[]
}

export interface TriggerAutoDreamBody {
  dry_run?: boolean
  rescan_tail?: boolean
  max_scan_messages?: number | null
}

export interface TriggerAutoDreamResponse {
  ok: boolean
  action_id: string
  group_id: string
  dry_run: boolean
  rescan_tail: boolean
}

export interface RuntimeActionRecord {
  id: string
  action_type: string
  status: RuntimeActionStatus | string
  result?: Record<string, unknown> | null
  error?: string
  created_at?: string
  updated_at?: string
}

export interface RevertMutationOutcome {
  mutation_id: number
  seq: number
  target_domain: string
  action: string
  target_id: string
  status: AutoDreamRevertStatus | string
  detail: string
  remapped_id: string
}

export interface RevertAutoDreamResponse {
  ok: boolean
  run_id: string
  group_id: string
  reverted: number
  skipped_conflict: number
  skipped_recalled: number
  failed: number
  reverted_at: number
  reverted_by: string
  outcomes: RevertMutationOutcome[]
}

export interface AutoDreamTombstoneRecord {
  id: number
  group_id: string
  content_sha256: string
  title_hint: string
  summary_hint: string
  deleted_by: string
  source_memory_id: number | null
  created_at: number
  expires_at: number
}

export interface AutoDreamTombstonesResponse {
  group_id: string
  cleared_before_archive_id: number
  total: number
  limit: number
  offset: number
  items: AutoDreamTombstoneRecord[]
}

export async function listAutoDreamGroups(): Promise<AutoDreamGroupsResponse> {
  return request('/api/auto-dream/groups')
}

export async function listAutoDreamRuns(
  params: ListAutoDreamRunsQuery = {},
): Promise<AutoDreamRunListResponse> {
  const qs = new URLSearchParams()
  if (params.group_id?.trim()) qs.set('group_id', params.group_id.trim())
  if (params.status?.trim()) qs.set('status', params.status.trim())
  if (params.dry_run !== undefined && params.dry_run !== null) {
    qs.set('dry_run', params.dry_run ? 'true' : 'false')
  }
  if (params.trigger_kind?.trim()) qs.set('trigger_kind', params.trigger_kind.trim())
  if (params.limit !== undefined) qs.set('limit', String(params.limit))
  if (params.offset !== undefined) qs.set('offset', String(params.offset))
  const suffix = qs.toString() ? `?${qs.toString()}` : ''
  return request(`/api/auto-dream/runs${suffix}`)
}

export async function getAutoDreamRunDetail(
  runId: string,
): Promise<AutoDreamRunDetailResponse> {
  return request(`/api/auto-dream/runs/${encodeURIComponent(runId)}`)
}

export async function triggerAutoDream(
  groupId: string,
  body: TriggerAutoDreamBody = {},
): Promise<TriggerAutoDreamResponse> {
  return request(`/api/auto-dream/${encodeURIComponent(groupId)}/trigger`, {
    method: 'POST',
    body: JSON.stringify({
      dry_run: Boolean(body.dry_run),
      rescan_tail: Boolean(body.rescan_tail),
      ...(body.max_scan_messages != null ? { max_scan_messages: body.max_scan_messages } : {}),
    }),
  })
}

export async function getRuntimeAction(actionId: string): Promise<RuntimeActionRecord> {
  const envelope = await request<{ action: RuntimeActionRecord }>(
    `/api/llm-runtime/actions/${encodeURIComponent(actionId)}`,
  )
  return envelope.action
}

export async function revertAutoDreamRun(runId: string): Promise<RevertAutoDreamResponse> {
  return request(`/api/auto-dream/runs/${encodeURIComponent(runId)}/revert`, {
    method: 'POST',
  })
}

export async function listAutoDreamTombstones(
  groupId: string,
  params: { limit?: number; offset?: number } = {},
): Promise<AutoDreamTombstonesResponse> {
  const qs = new URLSearchParams()
  if (params.limit !== undefined) qs.set('limit', String(params.limit))
  if (params.offset !== undefined) qs.set('offset', String(params.offset))
  const suffix = qs.toString() ? `?${qs.toString()}` : ''
  return request(`/api/auto-dream/${encodeURIComponent(groupId)}/tombstones${suffix}`)
}

export async function deleteAutoDreamTombstone(
  groupId: string,
  tombstoneId: number,
): Promise<{ ok: boolean; group_id: string; deleted_id: number }> {
  return request(
    `/api/auto-dream/${encodeURIComponent(groupId)}/tombstones/${encodeURIComponent(String(tombstoneId))}`,
    { method: 'DELETE' },
  )
}

export async function clearAutoDreamTombstones(
  groupId: string,
): Promise<{ ok: boolean; group_id: string; deleted: number }> {
  return request(`/api/auto-dream/${encodeURIComponent(groupId)}/tombstones`, {
    method: 'DELETE',
  })
}
