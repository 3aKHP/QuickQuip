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
  /** Do not trigger global unauthorized logout handler on 401 (e.g. anonymous /auth/options). */
  skipUnauthorizedHandler?: boolean
  /** Do not trigger global step-up unavailable handler on 503 (e.g. /auth/me reconciliation). */
  skipStepUpUnavailableHandler?: boolean
  /** Reject stale 2xx plaintext responses if Sudo authorization was lost after attempt start. */
  requireSensitiveAuth?: boolean
}

export interface RequestGuardEpochs {
  sessionEpoch: number
  sessionRef: string | null
  navigationEpoch: number
  sudoGrantEpoch: number
  sensitiveLossEpoch: number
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
let sudoLostHandler: ((errorData?: unknown) => void) | null = null
let sudoEpochGetter: (() => number) | null = null
let requestGuardEpochsGetter: (() => RequestGuardEpochs) | null = null
let stepUpUnavailableHandler: ((errorData?: unknown) => void) | null = null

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

export function setSudoLostHandler(handler: ((errorData?: unknown) => void) | null): void {
  sudoLostHandler = handler
}

export function setSudoEpochGetter(getter: (() => number) | null): void {
  sudoEpochGetter = getter
}

export function setRequestGuardEpochsGetter(
  getter: (() => RequestGuardEpochs) | null,
): void {
  requestGuardEpochsGetter = getter
}

export function setStepUpUnavailableHandler(
  handler: ((errorData?: unknown) => void) | null,
): void {
  stepUpUnavailableHandler = handler
}

function readGuardEpochs(): RequestGuardEpochs {
  if (requestGuardEpochsGetter) return requestGuardEpochsGetter()
  return {
    sessionEpoch: 0,
    sessionRef: null,
    navigationEpoch: 0,
    sudoGrantEpoch: sudoEpochGetter?.() ?? 0,
    sensitiveLossEpoch: 0,
  }
}

function isSameSession(start: RequestGuardEpochs, current: RequestGuardEpochs): boolean {
  return (
    current.sessionEpoch === start.sessionEpoch
    && current.sessionRef === start.sessionRef
  )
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

async function parseErrorResponse(
  res: Response,
  opts: {
    skipUnauthorizedHandler?: boolean
    skipStepUpUnavailableHandler?: boolean
    startEpochs: RequestGuardEpochs
  },
): Promise<never> {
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
    const isSessionInvalid = !code || !NON_SESSION_401_CODES.has(code)
    if (isSessionInvalid) {
      const sameSession = isSameSession(opts.startEpochs, readGuardEpochs())
      if (!opts.skipUnauthorizedHandler && sameSession) {
        notifyUnauthorized()
      }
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
    const err = new ApiError(`${res.status}: ${res.statusText}`, res.status)
    err.retryAfter = retryAfter
    throw err
  }

  if (!parsedJson) {
    throw new Error(`${res.status}: ${res.statusText}`)
  }

  const detail = record ? extractRecordErrorDetail(record, res.statusText) : res.statusText
  const err = new ApiError(`${res.status} ${formatErrorDetail(detail)}`, res.status)
  err.code = code
  err.retryAfter = retryAfter
  err.data = data
  if (
    res.status === 503
    && code === 'step_up_unavailable'
    && !opts.skipStepUpUnavailableHandler
    && isSameSession(opts.startEpochs, readGuardEpochs())
  ) {
    stepUpUnavailableHandler?.(data)
  }
  throw err
}

async function parseResponse(
  res: Response,
  opts: {
    skipUnauthorizedHandler?: boolean
    skipStepUpUnavailableHandler?: boolean
    startEpochs: RequestGuardEpochs
  },
) {
  if (!res.ok) {
    return parseErrorResponse(res, opts)
  }

  const text = await res.text()
  if (!text) return null

  try {
    return JSON.parse(text)
  } catch {
    return text
  }
}

function canReplayForSudo(path: string, skipSudoReplay?: boolean): boolean {
  if (skipSudoReplay || !sudoRequiredHandler) return false
  const barePath = path.split('?', 1)[0] || path
  return !SUDO_REPLAY_EXCLUDED_PATHS.has(barePath)
}

function normalizeHeaders(fetchOptions: RequestInit): Record<string, string> {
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
  return headers
}

async function runAuthenticatedRequest<T>(
  path: string,
  options: RequestOptions,
  parseSuccess: (res: Response) => Promise<T>,
): Promise<T> {
  const {
    timeoutMs,
    skipSudoReplay,
    skipUnauthorizedHandler,
    skipStepUpUnavailableHandler,
    requireSensitiveAuth,
    signal: callerSignal,
    ...fetchOptions
  } = options
  const headers = normalizeHeaders(fetchOptions)
  const method = (fetchOptions.method || 'GET').toUpperCase()
  const isMutation = method !== 'GET' && method !== 'HEAD' && method !== 'OPTIONS'
  const startEpochs = readGuardEpochs()

  const executeAttempt = async (): Promise<T> => {
    const attemptLossEpoch = readGuardEpochs().sensitiveLossEpoch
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
    if (!res.ok) {
      await parseErrorResponse(res, {
        skipUnauthorizedHandler,
        skipStepUpUnavailableHandler,
        startEpochs,
      })
    }
    const parsed = await parseSuccess(res)
    if (
      requireSensitiveAuth
      && (readGuardEpochs().sensitiveLossEpoch !== attemptLossEpoch
        || !isSameSession(startEpochs, readGuardEpochs()))
    ) {
      const staleErr = new ApiError('403 Sudo authorization invalidated', 403)
      staleErr.code = 'sudo_authorization_invalidated'
      throw staleErr
    }
    return parsed
  }

  notifyApiActivity('start')
  let ok = false
  let aborted = false
  try {
    let parsed: T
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
        const beforeElevateEpochs = readGuardEpochs()
        if (
          !isSameSession(startEpochs, beforeElevateEpochs)
          || beforeElevateEpochs.navigationEpoch !== startEpochs.navigationEpoch
        ) {
          // 会话切换（含跨标签页替换）或页面导航后迟到的 403 绝不弹窗，也不跨会话重放
          throw err
        }
        const elevated = await sudoRequiredHandler!(callerSignal ?? undefined, {
          startEpoch: startEpochs.sudoGrantEpoch,
          errorData: err.data,
        })
        if (callerSignal?.aborted) {
          throw buildAbortError(callerSignal)
        }
        if (!elevated) {
          throw err
        }
        const beforeReplayEpochs = readGuardEpochs()
        if (
          !isSameSession(startEpochs, beforeReplayEpochs)
          || beforeReplayEpochs.navigationEpoch !== startEpochs.navigationEpoch
        ) {
          throw buildAbortError(callerSignal ?? undefined)
        }
        // Single-flight 提权成功后原样重放一次（保留 body / revision / request_id）
        try {
          parsed = await executeAttempt()
        } catch (replayErr) {
          if (
            replayErr instanceof ApiError
            && replayErr.status === 403
            && replayErr.code === 'sudo_required'
            && isSameSession(startEpochs, readGuardEpochs())
          ) {
            // 重放仍返回 403（例如代次刚被轮换）：仅在同一会话内清理本地 Sudo 态与敏感缓存
            sudoLostHandler?.(replayErr.data)
          }
          throw replayErr
        }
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

export async function request<T = any>(path: string, options: RequestOptions = {}): Promise<T> {
  return runAuthenticatedRequest<T>(path, options, async (res) => {
    const parsed = await parseResponse(res, {
      skipUnauthorizedHandler: options.skipUnauthorizedHandler,
      skipStepUpUnavailableHandler: options.skipStepUpUnavailableHandler,
      startEpochs: readGuardEpochs(),
    })
    return parsed as T
  })
}

export interface BinaryResponse {
  blob: Blob
  contentType: string
}

export async function requestBlob(
  path: string,
  options: RequestOptions = {},
): Promise<BinaryResponse> {
  return runAuthenticatedRequest<BinaryResponse>(path, options, async (res) => {
    const blob = await res.blob()
    const contentType = res.headers?.get?.('content-type') || blob.type || 'application/octet-stream'
    return { blob, contentType }
  })
}
