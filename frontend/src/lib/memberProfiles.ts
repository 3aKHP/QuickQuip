import type { AccountKind, EffectiveMember, FactCategory, ImportPreviewItem } from '../api/memberProfiles'

export const MAX_IMPORT_YAML_BYTES = 512 * 1024
export const NAME_MAX_LENGTH = 24
export const ALIAS_MAX_LENGTH = 24
export const BIO_MAX_LENGTH = 80
export const FACT_MAX_LENGTH = 120

export const DISCOVERY_IGNORED_PREFIX = 'quickquip:member-discovery-ignored:'

const QQ_RE = /^[1-9][0-9]{4,11}$/
const NUMERIC_SCOPE_RE = /^\d{5,12}$/

export const ACCOUNT_KIND_LABELS: Record<AccountKind, string> = {
  person: '群友',
  special_account: '特殊账号',
}

export const FACT_CATEGORY_OPTIONS: Array<{ value: FactCategory; label: string }> = [
  { value: 'general', label: '常规' },
  { value: 'role', label: '角色/身份' },
  { value: 'interest', label: '兴趣爱好' },
  { value: 'trait', label: '性格特征' },
  { value: 'preference', label: '偏好习惯' },
  { value: 'relation', label: '群内关系' },
  { value: 'naming_hint', label: '称呼提示' },
]

export const FACT_CATEGORY_LABELS: Record<string, string> = Object.fromEntries(
  FACT_CATEGORY_OPTIONS.map(opt => [opt.value, opt.label]),
)

export const LOCK_LEVEL_OPTIONS: Array<{ value: number; label: string }> = [
  { value: 0, label: '0 · 不锁定' },
  { value: 3, label: '3 · 群管级锁定' },
  { value: 4, label: '4 · 群主级锁定' },
  { value: 5, label: '5 · 全局管理员锁定' },
]

export const WRITER_LABELS: Record<string, string> = {
  admin: '管理员',
  web: 'Web 管理台',
  command: '群指令',
  archivist: 'Archivist',
  auto_dream: 'Auto-Dream',
  migration: '迁移',
  yaml_import: 'YAML 导入',
}

export const SOURCE_KIND_LABELS: Record<string, string> = {
  manual: '人工维护',
  self_claim: '本人自述',
  chat_evidence: '对话实证',
  history_evidence: '历史归档',
  migration: '存量迁移',
  yaml_import: 'YAML 导入',
}

export const IMPORT_ACTION_LABELS: Record<ImportPreviewItem['action'], string> = {
  create: '新建',
  update: '更新',
  override: '群覆写',
  delete: '删除/隐藏',
  skip: '跳过',
}

export function isNumericScope(scope: string): boolean {
  return NUMERIC_SCOPE_RE.test(scope.trim())
}

export function discoveryIgnoredKey(scope: string): string {
  return `${DISCOVERY_IGNORED_PREFIX}${scope.trim()}`
}

export function readDiscoveryIgnored(
  scope: string,
  storage: Pick<Storage, 'getItem'> | null = typeof window !== 'undefined' ? window.localStorage : null,
): string[] {
  if (!storage || !scope.trim()) return []
  try {
    const raw = storage.getItem(discoveryIgnoredKey(scope))
    if (!raw) return []
    const parsed = JSON.parse(raw)
    if (!Array.isArray(parsed)) return []
    return [...new Set(parsed.map(item => String(item).trim()).filter(Boolean))]
  } catch {
    return []
  }
}

export function writeDiscoveryIgnored(
  scope: string,
  qqIds: string[],
  storage: Pick<Storage, 'setItem'> | null = typeof window !== 'undefined' ? window.localStorage : null,
): void {
  if (!storage || !scope.trim()) return
  try {
    const clean = [...new Set(qqIds.map(item => String(item).trim()).filter(Boolean))]
    storage.setItem(discoveryIgnoredKey(scope), JSON.stringify(clean))
  } catch {
    // Ignore storage quota or private-mode failures.
  }
}

export function validateAliasInput(raw: string): string | null {
  const value = raw.trim()
  if (!value) return '别名不能为空'
  if (value.includes('*')) return '别名不允许包含通配符 *'
  if (value.length > ALIAS_MAX_LENGTH) return `别名长度不能超过 ${ALIAS_MAX_LENGTH} 字`
  return null
}

export function validateQQInput(raw: string): string | null {
  const value = raw.trim()
  if (!value) return '请输入 QQ 号'
  if (!QQ_RE.test(value)) return 'QQ 号须为 5-12 位不以 0 开头的纯数字'
  return null
}

export function utf8ByteLength(text: string): number {
  return new TextEncoder().encode(text).length
}

export function validateImportYamlSize(text: string): string | null {
  const bytes = utf8ByteLength(text)
  if (bytes === 0) return '请粘贴或上传 YAML 内容'
  if (bytes > MAX_IMPORT_YAML_BYTES) {
    return `YAML 大小超出 512 KiB 上限（当前 ${(bytes / 1024).toFixed(1)} KiB）`
  }
  return null
}

export function formatMemberScopeLabel(scope: string): string {
  return scope === 'global' ? '全局档案（global）' : `群 ${scope}`
}

export function formatFactTimestamp(ts: number | null | undefined): string {
  if (!ts || !Number.isFinite(ts) || ts <= 0) return ''
  const d = new Date(ts < 1e11 ? ts * 1000 : ts)
  if (Number.isNaN(d.getTime())) return ''
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
}

export function formatFactSourceBadge(writer: string, sourceKind: string): string {
  const w = WRITER_LABELS[writer] || writer || '未知'
  const s = SOURCE_KIND_LABELS[sourceKind] || sourceKind
  return s && s !== w ? `${w} · ${s}` : w
}

export function memberExpectedVersion(member: Pick<EffectiveMember, 'version' | 'override_version'>): number {
  return member.override_version ?? member.version
}

export function memberNeedsSudoHint(
  member: Pick<EffectiveMember, 'owner_scope' | 'account_kind' | 'qq_ids'>,
  viewScope: string,
): boolean {
  if (member.account_kind === 'special_account') return true
  if (viewScope === 'global' || member.owner_scope === 'global') {
    return viewScope === 'global'
  }
  return false
}
