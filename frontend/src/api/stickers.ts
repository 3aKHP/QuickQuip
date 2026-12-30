import { BASE, request } from './index'

export type StickerStatus = 'active' | 'uncertain' | 'disabled'
export type StickerSourceKind = 'auto' | 'tool' | 'admin_upload' | 'promoted'
export type StickerBlobVariant = 'thumb' | 'vlm_preview' | 'vlm_preview_first' | 'original'

export interface StickerItem {
  id: number
  scope_key: string
  label: string
  display_label: string
  sha256: string
  file_ext: string
  mime_type: string
  byte_size: number
  width: number
  height: number
  is_animated: boolean
  frame_count: number
  preview_truncated: boolean
  pinned: boolean
  desc: string
  tags: string[]
  emotion: string
  use_when: string
  avoid: string
  status: StickerStatus
  source_kind: StickerSourceKind
  source_message_id: string
  owner_user_id: string
  owner_role: string
  promoted_from_id: number | null
  use_count: number
  last_used_at: number | null
  version: number
  created_at: number
  updated_at: number
}

export interface StickerListResponse {
  items: StickerItem[]
  total: number
  page: number
  page_size: number
  total_pages: number
}

export interface StickerScopeSummary {
  scope_key: string
  total: number
  active: number
  uncertain: number
  disabled: number
}

export interface StickerNegativeItem {
  id: number
  scope_key: string
  sha256: string
  dhash: string
  is_animated: boolean
  media_key: string
  reason: string
  expires_at: number
  created_at: number
}

export interface StickerNegativeListResponse {
  items: StickerNegativeItem[]
  total: number
  page: number
  page_size: number
  total_pages: number
}

export interface StickerPatchPayload {
  version: number
  label?: string
  desc?: string
  tags?: string[]
  emotion?: string
  use_when?: string
  avoid?: string
  status?: StickerStatus
  pinned?: boolean
}

export interface StickerUploadPayload {
  file: File
  scope_key: string
  auto_tag?: boolean
  label?: string
  desc?: string
  tags?: string[]
  emotion?: string
  use_when?: string
  avoid?: string
  pinned?: boolean
}

export interface StickerUploadResponse {
  ok: boolean
  status: string
  sticker: StickerItem | null
  auto_tag_queued?: boolean
  auto_tag_error?: string
  preview_truncated?: boolean
  detail?: string
}

export const STICKER_BLOB_DERIVED_VERSION = '1'

/** 构建受鉴权 Blob 流式下载 URL（网格固定 thumb&v=1，避免原动图批量解码 OOM） */
export function stickerBlobUrl(sha256: string, variant: StickerBlobVariant = 'thumb'): string {
  const qs = new URLSearchParams({ variant })
  if (variant !== 'original') {
    qs.set('v', STICKER_BLOB_DERIVED_VERSION)
  }
  return `${BASE}/api/stickers/blobs/${encodeURIComponent(sha256)}?${qs.toString()}`
}

export async function listStickers(params: {
  scope_key?: string
  status?: StickerStatus | ''
  is_animated?: boolean | null
  q?: string
  page?: number
  page_size?: number
} = {}): Promise<StickerListResponse> {
  const qs = new URLSearchParams()
  if (params.scope_key) qs.set('scope_key', params.scope_key)
  if (params.status) qs.set('status', params.status)
  if (params.is_animated === true) qs.set('is_animated', 'true')
  else if (params.is_animated === false) qs.set('is_animated', 'false')
  if (params.q && params.q.trim()) qs.set('q', params.q.trim())
  qs.set('page', String(params.page ?? 1))
  qs.set('page_size', String(params.page_size ?? 48))
  return request(`/api/stickers?${qs.toString()}`)
}

export async function listStickerScopes(): Promise<{ scopes: StickerScopeSummary[] }> {
  return request('/api/stickers/scopes')
}

export async function fetchStickerDetail(id: number): Promise<{ sticker: StickerItem }> {
  return request(`/api/stickers/${id}`)
}

export async function patchSticker(
  id: number,
  payload: StickerPatchPayload,
): Promise<{ ok: boolean; sticker: StickerItem }> {
  return request(`/api/stickers/${id}`, {
    method: 'PATCH',
    body: JSON.stringify(payload),
  })
}

export async function promoteSticker(
  id: number,
  publicLabel?: string,
): Promise<{ ok: boolean; sticker: StickerItem }> {
  const body = publicLabel && publicLabel.trim() ? { public_label: publicLabel.trim() } : {}
  return request(`/api/stickers/${id}/promote`, {
    method: 'POST',
    body: JSON.stringify(body),
  })
}

export async function deleteSticker(id: number): Promise<{ ok: boolean; deleted_id: number }> {
  return request(`/api/stickers/${id}`, { method: 'DELETE' })
}

export async function listStickerNegatives(params: {
  scope_key?: string
  page?: number
  page_size?: number
} = {}): Promise<StickerNegativeListResponse> {
  const qs = new URLSearchParams()
  if (params.scope_key) qs.set('scope_key', params.scope_key)
  qs.set('page', String(params.page ?? 1))
  qs.set('page_size', String(params.page_size ?? 48))
  return request(`/api/stickers/negatives?${qs.toString()}`)
}

export async function deleteStickerNegative(
  id: number,
): Promise<{ ok: boolean; deleted_id: number }> {
  return request(`/api/stickers/negatives/${id}`, { method: 'DELETE' })
}

export async function uploadStickerFile(
  payload: StickerUploadPayload,
): Promise<StickerUploadResponse> {
  const form = new FormData()
  form.append('file', payload.file)
  form.append('scope_key', payload.scope_key)
  form.append('auto_tag', payload.auto_tag ? 'true' : 'false')
  if (payload.label) form.append('label', payload.label)
  if (payload.desc) form.append('desc', payload.desc)
  if (payload.tags && payload.tags.length) form.append('tags', JSON.stringify(payload.tags))
  if (payload.emotion) form.append('emotion', payload.emotion)
  if (payload.use_when) form.append('use_when', payload.use_when)
  if (payload.avoid) form.append('avoid', payload.avoid)
  if (payload.pinned) form.append('pinned', 'true')
  return request('/api/stickers/upload', {
    method: 'POST',
    body: form,
  })
}

/** 探测登录态是否仍有效（供 Blob 图片 @error 退避防抖调用） */
export async function probeAuthSession(): Promise<void> {
  await request('/api/auth/me', { skipStepUpUnavailableHandler: true })
}
