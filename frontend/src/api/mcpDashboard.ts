import { request } from './index'

export interface McpTool {
  name: string
  tool_name?: string
  alias?: string
  legacy_alias?: string
  admitted_to_main?: boolean | null
  description: string
}

export interface McpServer {
  id: string
  transport: string
  enabled: boolean
  connected: boolean
  tool_count: number
  discovered_count?: number
  registered_count?: number
  main_admitted_count?: number | null
  unmatched_exclude_tools?: string[]
  bindings_pending?: boolean
  error: string | null
  detail: string
  server_identity?: string
  negotiation?: string
  era?: string
  /** 服务端 format_mcp_era_tag 下发的唯一 era 标签；config-only 为空字符串 */
  era_tag?: string
  failure_kind?: string
  negotiated_protocol_version?: string
  tools: McpTool[]
  runtime_available?: boolean
}

export interface McpDashboardResponse {
  servers: McpServer[]
  surface?: {
    revision: number
    chat_type: string
    history_enabled: boolean
    provider: string
    model: string
    admitted_count: number
    mcp_admitted_count: number
    estimated_schema_tokens: number
    skipped_groups: string[]
  } | null
}

export async function fetchMcpDashboard(): Promise<McpDashboardResponse> {
  return request('/api/mcp-dashboard')
}
