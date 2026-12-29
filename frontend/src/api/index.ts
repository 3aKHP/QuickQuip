import { notifyApiActivity, triggerLightFieldSonar } from '../lib/lightFieldBus'

export const BASE = import.meta.env.BASE_URL.replace(/\/$/, '')

const NON_SESSION_401_CODES = new Set(['invalid_totp', 'invalid_password'])
const SUDO_REPLAY_EXCLUDED_PATHS = new Set([
  '/api/auth/login',
  '/api/auth/logout',
  '/api/auth/sudo',
  '/api/auth/sudo/revoke',
])

export interface RequestOptions extends RequestInit {
  /** Per-attempt timeout in ms; does not expire while SudoModal awaits user input. */
  timeoutMs?: number
  /** Disable automatic single-flight replay on 403 sudo_required. */
  skipSudoReplay?: boolean
}

export class ApiError extends Error {
  status: number
  code?: string
  retryAfter?: number
  _isUnauthorized?: boolean
  data?: unknown
  constructor(message: string, status: number) {
    super(message)
    this.name = 'ApiError'
    this.status = status
  }
}

export interface SudoRequiredContext {
  startEpoch: number
  errorData?: unknown
}

let unauthorizedHandler: (() => void) | null = null
let sudoRequiredHandler: ((signal?: AbortSignal, context?: SudoRequiredContext) => Promise<boolean>) | null = null
let sudoEpochGetter: (() => number) | null = null
let stepUpUnavailableHandler: (() => void) | null = null

export function setUnauthorizedHandler(handler: (() => void) | null): void {
  unauthorizedHandler = handler
}

export function notifyUnauthorized(): void {
  if (unauthorizedHandler) unauthorizedHandler()
}

export function setSudoRequiredHandler(
  handler: ((signal?: AbortSignal, context?: SudoRequiredContext) => Promise<boolean>) | null,
): void {
  sudoRequiredHandler = handler
}

export function setSudoEpochGetter(getter: (() => number) | null): void {
  sudoEpochGetter = getter
}

export function setStepUpUnavailableHandler(handler: (() => void) | null): void {
  stepUpUnavailableHandler = handler
}

function formatErrorDetail(detail: unknown): string {
  if (typeof detail === 'string') return detail
  if (Array.isArray(detail)) {
    return detail.map(item => {
      if (typeof item === 'string') return item
      if (typeof item === 'object' && item !== null) {
        const record = item as Record<string, unknown>
        const loc = Array.isArray(record.loc) ? record.loc.join('.') : ''
        const msg = typeof record.msg === 'string' ? record.msg : JSON.stringify(record)
        return loc ? `${loc}: ${msg}` : msg
      }
      return String(item)
    }).join('; ')
  }
  if (typeof detail === 'object' && detail !== null) return JSON.stringify(detail)
  return String(detail)
}

function parseRetryAfter(res: Response, record?: Record<string, unknown>): number | undefined {
  if (record && typeof record.retry_after === 'number' && Number.isFinite(record.retry_after)) {
    return record.retry_after
  }
  const raw = res.headers?.get?.('retry-after')
  if (!raw) return undefined
  const parsed = Number(raw)
  return Number.isFinite(parsed) ? parsed : undefined
}

function extractRecordErrorDetail(record: Record<string, unknown>, fallback: string): unknown {
  if ('detail' in record && record.detail !== undefined && record.detail !== null && record.detail !== '') {
    return record.detail
  }
  if (typeof record.message === 'string' && record.message) {
    const fieldPath = typeof record.field_path === 'string' && record.field_path
      ? `${record.field_path}: `
      : ''
    return `${fieldPath}${record.message}`
  }
  return fallback
}

function buildAbortError(signal?: AbortSignal): Error {
  if (signal?.reason instanceof Error) return signal.reason
  if (typeof DOMException !== 'undefined') {
    return new DOMException('The operation was aborted.', 'AbortError')
  }
  const err = new Error('The operation was aborted.')
  err.name = 'AbortError'
  return err
}

function buildAttemptSignal(callerSignal?: AbortSignal | null, timeoutMs?: number): AbortSignal | undefined {
  if (timeoutMs == null || typeof AbortSignal === 'undefined' || typeof AbortSignal.timeout !== 'function') {
    return callerSignal ?? undefined
  }
  if (callerSignal && typeof AbortSignal.any !== 'function') {
    return callerSignal
  }
  const timeoutSignal = AbortSignal.timeout(timeoutMs)
  if (!callerSignal) return timeoutSignal
  return AbortSignal.any([timeoutSignal, callerSignal])
}

async function parseResponse(res: Response) {
  const text = await res.text()
  let data: unknown
  let parsedJson = false
  if (text) {
    try {
      data = JSON.parse(text)
      parsedJson = true
    } catch {
      parsedJson = false
    }
  }

  const record = parsedJson && typeof data === 'object' && data !== null
    ? (data as Record<string, unknown>)
    : undefined
  const code = record && typeof record.code === 'string' && record.code ? record.code : undefined
  const retryAfter = parseRetryAfter(res, record)

  if (res.status === 401) {
    if (!code || !NON_SESSION_401_CODES.has(code)) {
      notifyUnauthorized()
      const detail = record ? extractRecordErrorDetail(record, 'admin login required') : 'admin login required'
      const err = new ApiError(`401 ${formatErrorDetail(detail)}`, 401)
      err._isUnauthorized = true
      err.code = code
      err.retryAfter = retryAfter
      err.data = parsedJson ? data : undefined
      throw err
    }
    const detail = record ? extractRecordErrorDetail(record, res.statusText || 'Unauthorized') : (res.statusText || 'Unauthorized')
    const err = new ApiError(`401 ${formatErrorDetail(detail)}`, 401)
    err.code = code
    err.retryAfter = retryAfter
    err.data = data
    throw err
  }

  if (!text) {
    if (!res.ok) {
      const err = new ApiError(`${res.status}: ${res.statusText}`, res.status)
      err.retryAfter = retryAfter
      throw err
    }
    return null
  }

  if (!parsedJson) {
    if (!res.ok) throw new Error(`${res.status}: ${res.statusText}`)
    return text
  }

  if (!res.ok) {
    const detail = record ? extractRecordErrorDetail(record, res.statusText) : res.statusText
    const err = new ApiError(`${res.status} ${formatErrorDetail(detail)}`, res.status)
    err.code = code
    err.retryAfter = retryAfter
    err.data = data
    if (res.status === 503 && code === 'step_up_unavailable') {
      stepUpUnavailableHandler?.()
    }
    throw err
  }

  return data
}

function canReplayForSudo(path: string, skipSudoReplay?: boolean): boolean {
  if (skipSudoReplay || !sudoRequiredHandler) return false
  const barePath = path.split('?', 1)[0] || path
  return !SUDO_REPLAY_EXCLUDED_PATHS.has(barePath)
}

export async function request<T = any>(path: string, options: RequestOptions = {}): Promise<T> {
  const { timeoutMs, skipSudoReplay, signal: callerSignal, ...fetchOptions } = options
  const headers: Record<string, string> = {}
  const incoming = fetchOptions.headers
  if (incoming) {
    if (Array.isArray(incoming)) {
      for (const [k, v] of incoming) headers[k] = v
    } else if (incoming instanceof Headers) {
      incoming.forEach((v, k) => { headers[k] = v })
    } else {
      Object.assign(headers, incoming)
    }
  }
  const hasContentType = Object.keys(headers).some(k => k.toLowerCase() === 'content-type')
  const isFormData = typeof FormData !== 'undefined' && fetchOptions.body instanceof FormData
  if (fetchOptions.body !== undefined && !hasContentType && !isFormData) {
    headers['Content-Type'] = 'application/json'
  }

  const method = (fetchOptions.method || 'GET').toUpperCase()
  const isMutation = method !== 'GET' && method !== 'HEAD' && method !== 'OPTIONS'

  const executeAttempt = async (): Promise<T> => {
    const attemptSignal = buildAttemptSignal(callerSignal, timeoutMs)
    const init: RequestInit = {
      credentials: 'same-origin',
      ...fetchOptions,
      headers,
    }
    if (attemptSignal !== undefined) {
      init.signal = attemptSignal
    }
    const res = await fetch(BASE + path, init)
    // 网络边界唯一断言点：parseResponse 返回 unknown，由调用方声明的 T 承担契约
    return (await parseResponse(res)) as T
  }

  notifyApiActivity('start')
  let ok = false
  let aborted = false
  try {
    let parsed: T
    const startEpoch = sudoEpochGetter?.() ?? 0
    try {
      parsed = await executeAttempt()
    } catch (err) {
      if (
        err instanceof ApiError
        && err.status === 403
        && err.code === 'sudo_required'
        && canReplayForSudo(path, skipSudoReplay)
      ) {
        if (callerSignal?.aborted) {
          throw buildAbortError(callerSignal)
        }
        const elevated = await sudoRequiredHandler!(callerSignal ?? undefined, {
          startEpoch,
          errorData: err.data,
        })
        if (callerSignal?.aborted) {
          throw buildAbortError(callerSignal)
        }
        if (!elevated) {
          throw err
        }
        // Single-flight 提权成功后原样重放一次（保留 body / revision / request_id）
        parsed = await executeAttempt()
      } else {
        throw err
      }
    }
    ok = true
    if (isMutation && !path.endsWith('/auth/logout')) {
      triggerLightFieldSonar({ kind: 'success' })
    }
    return parsed
  } catch (err) {
    if (err instanceof Error && err.name === 'AbortError') {
      aborted = true
    }
    throw err
  } finally {
    // 路由切换等主动 abort 不计为网络异常，避免状态条闪烁红点
    notifyApiActivity('end', ok || aborted)
  }
}
