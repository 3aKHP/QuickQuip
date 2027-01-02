import type { AutoDreamGroupStatus } from '../../api/autoDream'

export function switchLabel(g: AutoDreamGroupStatus): string {
  if (g.explicit_flag === true) return '显式开'
  if (g.explicit_flag === false) return '显式关'
  return g.effective_enabled ? '继承开' : '继承关'
}

export function statusTagVariant(status: string): 'success' | 'warn' | 'danger' | 'info' {
  if (status === 'completed') return 'success'
  if (status === 'partial' || status === 'running') return 'warn'
  if (status === 'failed' || status === 'timeout') return 'danger'
  return 'info'
}

export function domainLabel(domain: string): string {
  if (domain === 'memory') return '长期记忆'
  if (domain === 'member') return '成员档案'
  if (domain === 'member_fact') return '成员事实'
  return domain
}

export function domainTagVariant(domain: string): 'info' | 'cyan' | 'accent' {
  if (domain === 'memory') return 'info'
  if (domain === 'member') return 'cyan'
  return 'accent'
}

export function actionTagVariant(action: string): 'success' | 'info' | 'danger' | 'warn' {
  if (action === 'create') return 'success'
  if (action === 'update') return 'info'
  if (action === 'delete') return 'danger'
  return 'warn'
}

export function actionLabel(action: string): string {
  if (action === 'create') return '新增'
  if (action === 'update') return '更新'
  if (action === 'delete') return '删除'
  if (action === 'retire') return '归档退役'
  return action
}

export function revertTagVariant(status: string): 'success' | 'warn' | 'danger' | 'info' {
  if (status === 'reverted') return 'success'
  if (status === 'skipped_conflict' || status === 'skipped_recalled') return 'warn'
  if (status === 'failed') return 'danger'
  return 'info'
}

export function revertStatusLabel(status: string): string {
  if (status === 'reverted') return '已回滚'
  if (status === 'skipped_conflict') return '冲突跳过'
  if (status === 'skipped_recalled') return '撤回跳过'
  if (status === 'failed') return '回滚失败'
  return status
}

export function deletedByLabel(deletedBy: string): string {
  if (deletedBy === 'command') return '/forget 指令'
  if (deletedBy === 'model') return '对话删除'
  if (deletedBy === 'web') return 'Web 管理台'
  return deletedBy || '未知'
}

export function formatTs(ts: number | null | undefined): string {
  if (!ts) return '—'
  const d = new Date(ts * 1000)
  if (Number.isNaN(d.getTime())) return '—'
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
}

export function formatSnapshot(snap: Record<string, unknown>): string {
  const picked: Record<string, unknown> = {}
  for (const key of [
    'canonical_name',
    'qq_ids',
    'aliases',
    'bio',
    'account_kind',
    'title',
    'description',
    'content',
    'category',
    'status',
    'version',
    'writer',
    'sticky_level',
  ]) {
    const val = snap[key]
    if (val === undefined || val === null || val === '') continue
    if (Array.isArray(val) && val.length === 0) continue
    picked[key] = val
  }
  return JSON.stringify(Object.keys(picked).length ? picked : snap, null, 2)
}
