import { request } from './index'
import type { PeriodReportDetail, PeriodReportRow } from './period_reports'

/** 对应 GET /api/summaries/{group_id} 列表元素（summaries 表投影，无 content） */
export interface SummaryRow {
  group_id: string
  summary_date: string
  generated_at: string
  published_at: string | null
  publication_blocked: boolean
  model_used: string | null
  char_count: number | null
}

/** 对应 GET /api/summaries/{group_id}/{date}（SELECT *，含 content 与自增 id） */
export interface SummaryDetail extends SummaryRow {
  id: number
  content: string
}

/** SummaryView 跨 tab 共用的列表行：每日总结或周期报告 */
export type SummaryListRow = SummaryRow | PeriodReportRow

/** SummaryView 详情行：对应两类详情响应的并集 */
export type SummaryDetailRow = SummaryDetail | PeriodReportDetail

export async function fetchSummaryGroups(): Promise<string[]> {
  return request('/api/summaries-groups')
}

/** 对应 GET /api/summaries-health：总结族生成健康度聚合（feature × outcome 桶） */
export interface HealthFeatureRow {
  feature: string
  outcome: 'accepted' | 'discarded_finish' | 'discarded_empty' | 'discarded_sensitive' | 'discarded_scan_error' | 'provider_error' | 'cancelled' | 'unknown'
  calls: number
  cost_usd: number | null
  avg_duration_ms: number | null
}

export interface SummariesHealth {
  days: number
  features: HealthFeatureRow[]
}

export async function fetchSummariesHealth(days: number): Promise<SummariesHealth> {
  return request(`/api/summaries-health?days=${days}`)
}

/** 生成日志的一跳：对应 usage_store.list_generation_hops 的行投影 */
export interface GenerationHop {
  ts: string
  provider_id: string
  model: string
  duration_ms: number | null
  input_tokens: number | null
  output_tokens: number | null
  total_tokens: number | null
  cost_usd: number | null
  finish_reason: string | null
  state: 'ok' | 'error' | 'cancelled'
  error_message: string | null
  response_outcome: string | null
}

/** 对应 GET .../generation-log：attribution = run_id 精确归因 / time_window 历史兜底 */
export interface GenerationLog {
  ok: boolean
  attribution: 'run_id' | 'time_window'
  run_id: string | null
  hops: GenerationHop[]
}

export async function fetchSummaryGenerationLog(groupId: string, date: string): Promise<GenerationLog> {
  return request(`/api/summaries/${encodeURIComponent(groupId)}/${encodeURIComponent(date)}/generation-log`)
}

export async function fetchSummaries(groupId: string): Promise<SummaryRow[]> {
  return request(`/api/summaries/${encodeURIComponent(groupId)}`)
}

export async function fetchSummaryDetail(groupId: string, date: string): Promise<SummaryDetail> {
  return request(`/api/summaries/${encodeURIComponent(groupId)}/${encodeURIComponent(date)}`)
}

export async function deleteSummary(groupId: string, date: string): Promise<{ ok: boolean }> {
  return request(`/api/summaries/${encodeURIComponent(groupId)}/${encodeURIComponent(date)}`, { method: 'DELETE' })
}
