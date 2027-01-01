import { request } from './index'

export type AccountKind = 'person' | 'special_account'
export type FactCategory =
  | 'role'
  | 'interest'
  | 'trait'
  | 'preference'
  | 'relation'
  | 'naming_hint'
  | 'general'

export interface MemberScopeSummary {
  scope: string
  label: string
  global: boolean
  member_count: number
}

export interface InheritedMemberInfo {
  canonical_name: string
  bio: string
  locked_level: number
  canonical_name_overridden: boolean
  bio_overridden: boolean
  locked_level_overridden: boolean
}

export interface MemberQQBinding {
  id: number
  scope_key: string
  qq_id: string
  is_primary: boolean
  status: string
  sticky_level: number
  writer: string
  source_kind: string
}

export interface MemberAliasRecord {
  id: number
  scope_key: string
  alias: string
  status: string
  sticky_level: number
  writer: string
  source_kind: string
}

export interface MemberFactRecord {
  id: number
  scope_key: string
  category: FactCategory | string
  fact_key: string
  content: string
  confidence: number
  status: string
  version: number
  sticky_level: number
  source_message_id: string
  writer: string
  source_kind: string
  owner_user_id: string
  evidence_refs: string[]
  last_verified_at: number | null
  created_at: number
  updated_at: number
}

export interface EffectiveMember {
  id: string
  owner_scope: string
  view_scope: string
  account_kind: AccountKind
  canonical_name: string
  bio: string
  status: string
  version: number
  override_version: number | null
  has_override: boolean
  is_override_deleted: boolean
  is_hidden_in_scope: boolean
  inherited: InheritedMemberInfo | null
  locked_level: number
  name_sticky_level: number
  bio_sticky_level: number
  qq_ids: string[]
  primary_qq: string | null
  qq_bindings: MemberQQBinding[]
  aliases: MemberAliasRecord[]
  facts: MemberFactRecord[]
  active_fact_count: number
  writer: string
  source_kind: string
  created_at: number
  updated_at: number
}

export interface MemberListResponse {
  scope: string
  revision: number
  total: number
  items: EffectiveMember[]
}

export interface ListMemberProfilesQuery {
  scope?: string
  q?: string
  account_kind?: 'all' | AccountKind
  status?: 'active' | 'hidden' | 'all' | string
  include_inactive_facts?: boolean
}

export interface CreateMemberProfileBody {
  scope: string
  canonical_name: string
  account_kind?: AccountKind
  bio?: string
  qq_ids?: string[]
  aliases?: string[]
  locked_level?: number
}

export interface PatchMemberProfileBody {
  scope: string
  expected_version: number
  canonical_name?: string | null
  bio?: string | null
  account_kind?: AccountKind
  locked_level?: number | null
}

export interface DiscoveryCandidate {
  qq_id: string
  display_name: string
  msg_count: number
}

export interface DiscoveryResponse {
  scope: string
  min_messages: number
  items: DiscoveryCandidate[]
}

export interface DiscoveryRecentMessage {
  message_id: string
  sender_name: string
  content: string
  created_at: string
}

export interface DiscoveryRecentMessagesResponse {
  scope: string
  qq_id: string
  items: DiscoveryRecentMessage[]
}

export type ExportFormat = 'v2' | 'v1_compat'
export type ImportMode = 'merge' | 'replace_scope'

export interface ExportProfilesResponse {
  scope: string
  format: ExportFormat
  yaml: string
  filename: string
}

export interface ImportPreviewItem {
  action: 'create' | 'update' | 'override' | 'delete' | 'skip'
  canonical_name: string
  member_id: string
  qq_ids: string[]
  detail: string
}

export interface ImportPreview {
  scope_key: string
  mode: ImportMode
  dry_run: boolean
  format_version: string
  created: number
  updated: number
  overridden: number
  deleted: number
  skipped: number
  warnings: string[]
  items: ImportPreviewItem[]
}

export async function listMemberProfileScopes(): Promise<{ scopes: MemberScopeSummary[] }> {
  return request('/api/member-profiles/scopes')
}

export async function listMemberProfiles(
  params: ListMemberProfilesQuery = {},
): Promise<MemberListResponse> {
  const qs = new URLSearchParams()
  qs.set('scope', params.scope || 'global')
  if (params.q?.trim()) qs.set('q', params.q.trim())
  if (params.account_kind) qs.set('account_kind', params.account_kind)
  if (params.status) qs.set('status', params.status)
  if (params.include_inactive_facts !== undefined) {
    qs.set('include_inactive_facts', params.include_inactive_facts ? 'true' : 'false')
  }
  return request(`/api/member-profiles?${qs.toString()}`)
}

interface MemberEnvelopeResponse {
  ok?: boolean
  member: EffectiveMember
}

async function unwrapMember(promise: Promise<MemberEnvelopeResponse>): Promise<EffectiveMember> {
  const data = await promise
  return data.member
}

export async function fetchMemberProfile(
  memberId: string,
  scope = 'global',
  includeInactiveFacts = false,
): Promise<EffectiveMember> {
  const qs = new URLSearchParams({
    scope,
    include_inactive_facts: includeInactiveFacts ? 'true' : 'false',
  })
  return unwrapMember(
    request<MemberEnvelopeResponse>(
      `/api/member-profiles/${encodeURIComponent(memberId)}?${qs.toString()}`,
    ),
  )
}

export async function createMemberProfile(
  body: CreateMemberProfileBody,
): Promise<EffectiveMember> {
  return unwrapMember(
    request<MemberEnvelopeResponse>('/api/member-profiles', {
      method: 'POST',
      body: JSON.stringify(body),
    }),
  )
}

export async function patchMemberProfile(
  memberId: string,
  body: PatchMemberProfileBody,
): Promise<EffectiveMember> {
  return unwrapMember(
    request<MemberEnvelopeResponse>(`/api/member-profiles/${encodeURIComponent(memberId)}`, {
      method: 'PATCH',
      body: JSON.stringify(body),
    }),
  )
}

export async function deleteMemberProfile(
  memberId: string,
  scope: string,
  expectedVersion: number,
): Promise<{ ok: boolean }> {
  const qs = new URLSearchParams({
    scope,
    expected_version: String(expectedVersion),
  })
  return request(`/api/member-profiles/${encodeURIComponent(memberId)}?${qs.toString()}`, {
    method: 'DELETE',
  })
}

export async function resetMemberProfileOverride(
  memberId: string,
  scope: string,
): Promise<EffectiveMember> {
  return unwrapMember(
    request<MemberEnvelopeResponse>(
      `/api/member-profiles/${encodeURIComponent(memberId)}/reset-override`,
      {
        method: 'POST',
        body: JSON.stringify({ scope }),
      },
    ),
  )
}

export async function addMemberQQ(
  memberId: string,
  body: { scope: string; qq_id: string; is_primary?: boolean },
): Promise<EffectiveMember> {
  return unwrapMember(
    request<MemberEnvelopeResponse>(`/api/member-profiles/${encodeURIComponent(memberId)}/qqs`, {
      method: 'POST',
      body: JSON.stringify({
        scope: body.scope,
        qq_id: body.qq_id,
        is_primary: Boolean(body.is_primary),
      }),
    }),
  )
}

export async function setPrimaryMemberQQ(
  memberId: string,
  qqId: string,
  scope: string,
): Promise<EffectiveMember> {
  return unwrapMember(
    request<MemberEnvelopeResponse>(
      `/api/member-profiles/${encodeURIComponent(memberId)}/qqs/${encodeURIComponent(qqId)}/primary`,
      {
        method: 'PUT',
        body: JSON.stringify({ scope }),
      },
    ),
  )
}

export async function deleteMemberQQ(
  memberId: string,
  qqId: string,
  scope: string,
): Promise<EffectiveMember> {
  const qs = new URLSearchParams({ scope })
  return unwrapMember(
    request<MemberEnvelopeResponse>(
      `/api/member-profiles/${encodeURIComponent(memberId)}/qqs/${encodeURIComponent(qqId)}?${qs.toString()}`,
      { method: 'DELETE' },
    ),
  )
}

export async function addMemberAlias(
  memberId: string,
  body: { scope: string; alias: string },
): Promise<EffectiveMember> {
  return unwrapMember(
    request<MemberEnvelopeResponse>(
      `/api/member-profiles/${encodeURIComponent(memberId)}/aliases`,
      {
        method: 'POST',
        body: JSON.stringify(body),
      },
    ),
  )
}

export async function deleteMemberAlias(
  memberId: string,
  alias: string,
  scope: string,
): Promise<EffectiveMember> {
  const qs = new URLSearchParams({ scope })
  return unwrapMember(
    request<MemberEnvelopeResponse>(
      `/api/member-profiles/${encodeURIComponent(memberId)}/aliases/${encodeURIComponent(alias)}?${qs.toString()}`,
      { method: 'DELETE' },
    ),
  )
}

export async function addMemberFact(
  memberId: string,
  body: { scope: string; content: string; category?: FactCategory | string; fact_key?: string },
): Promise<EffectiveMember> {
  return unwrapMember(
    request<MemberEnvelopeResponse>(
      `/api/member-profiles/${encodeURIComponent(memberId)}/facts`,
      {
        method: 'POST',
        body: JSON.stringify({
          scope: body.scope,
          content: body.content,
          category: body.category || 'general',
          fact_key: body.fact_key || '',
        }),
      },
    ),
  )
}

export async function patchMemberFact(
  memberId: string,
  factId: number,
  body: { scope: string; expected_version: number; content: string; category?: FactCategory | string },
): Promise<EffectiveMember> {
  return unwrapMember(
    request<MemberEnvelopeResponse>(
      `/api/member-profiles/${encodeURIComponent(memberId)}/facts/${factId}`,
      {
        method: 'PATCH',
        body: JSON.stringify(body),
      },
    ),
  )
}

export async function deleteMemberFact(
  memberId: string,
  factId: number,
  scope: string,
  expectedVersion: number,
): Promise<EffectiveMember> {
  const qs = new URLSearchParams({
    scope,
    expected_version: String(expectedVersion),
  })
  return unwrapMember(
    request<MemberEnvelopeResponse>(
      `/api/member-profiles/${encodeURIComponent(memberId)}/facts/${factId}?${qs.toString()}`,
      { method: 'DELETE' },
    ),
  )
}

export async function fetchMemberDiscovery(params: {
  scope: string
  min_messages?: number
  q?: string
}): Promise<DiscoveryResponse> {
  const qs = new URLSearchParams({
    scope: params.scope,
    min_messages: String(params.min_messages ?? 5),
  })
  if (params.q?.trim()) qs.set('q', params.q.trim())
  return request(`/api/member-profiles/discovery?${qs.toString()}`)
}

export async function fetchDiscoveryRecentMessages(
  scope: string,
  qqId: string,
  limit = 10,
): Promise<DiscoveryRecentMessagesResponse> {
  const qs = new URLSearchParams({ limit: String(limit) })
  return request(
    `/api/member-profiles/discovery/${encodeURIComponent(scope)}/${encodeURIComponent(qqId)}/recent-messages?${qs.toString()}`,
  )
}

export async function exportMemberProfiles(
  scope: string,
  format: ExportFormat = 'v2',
): Promise<ExportProfilesResponse> {
  const qs = new URLSearchParams({ scope, format })
  return request(`/api/member-profiles/export?${qs.toString()}`)
}

export async function previewMemberProfilesImport(body: {
  scope: string
  mode: ImportMode
  yaml: string
}): Promise<ImportPreview> {
  return request('/api/member-profiles/import/preview', {
    method: 'POST',
    body: JSON.stringify(body),
  })
}

export async function commitMemberProfilesImport(body: {
  scope: string
  mode: ImportMode
  yaml: string
}): Promise<ImportPreview> {
  return request('/api/member-profiles/import', {
    method: 'POST',
    body: JSON.stringify(body),
  })
}

export async function clearMemberProfileScope(
  scope: string,
): Promise<{ ok: boolean; scope: string; deleted_count: number }> {
  return request(`/api/member-profiles/scopes/${encodeURIComponent(scope)}`, {
    method: 'DELETE',
  })
}
