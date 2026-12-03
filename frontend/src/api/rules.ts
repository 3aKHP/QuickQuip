import { request } from './index'

export type RuleCategory = 'text_rule' | 'context_rule' | 'chain_game' | 'timezone' | 'builtin'

export interface RuleMeta {
  name: string
  category: RuleCategory
  subtype: string | null
  priority: number | null
  rate_limit_key: string | null
  probability: number | null
  patterns_count: number | null
}

export interface TimezoneSummary {
  enabled: boolean
  wake_target: string
  sleep_target: string
  max_message_length: number
  city_selection: string
}

export interface RulesResponse {
  disabled: Record<string, string[]>
  all_rules: string[]
  rules_meta?: RuleMeta[]
  timezone?: TimezoneSummary
}

export interface DryRunTrace {
  category: string
  rule_type?: string
  rule_name: string | null
  priority?: number | null
  rate_limit_key?: string | null
  probability?: number | null
  matched_pattern?: string
  captures?: {
    positional: string[]
    named: Record<string, string | null>
  }
  status: string
  reason: string
  reply_preview: string | null
  kind?: string | null
  enabled?: boolean
}

export interface RuleDryRunResponse {
  winner: DryRunTrace | null
  chain_traces: DryRunTrace[]
  text_traces: DryRunTrace[]
  context_traces: DryRunTrace[]
  timezone: DryRunTrace
}

export async function fetchRules(): Promise<RulesResponse> {
  return request('/api/rules')
}

export async function updateRule(groupId: string, ruleName: string, enabled: boolean) {
  return request(`/api/rules/${encodeURIComponent(groupId)}/${encodeURIComponent(ruleName)}`, {
    method: 'POST',
    body: JSON.stringify({ enabled }),
  })
}

export async function dryRunRules(payload: {
  text: string
  group_id?: string | null
  sender_name?: string
  recent_messages?: string[]
}): Promise<RuleDryRunResponse> {
  return request('/api/rules/dry-run', {
    method: 'POST',
    body: JSON.stringify(payload),
  })
}
