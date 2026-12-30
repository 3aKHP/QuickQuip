import { ref } from 'vue'
import { elevateSudo, type StepUpStatus } from '../api/auth'
import {
  ApiError,
  setRequestGuardEpochsGetter,
  setStepUpUnavailableHandler,
  setSudoEpochGetter,
  setSudoLostHandler,
  setSudoRequiredHandler,
  type SudoRequiredContext,
} from '../api/index'
import { useAuth } from './useAuth'
import { toast } from '../toast'

interface SudoFlight {
  promise: Promise<boolean>
  resolve: (elevated: boolean) => void
  waiters: number
}

const sudoModalOpen = ref(false)
const sudoSubmitting = ref(false)
const sudoModalError = ref('')
const sudoModalRetryAfter = ref<number | null>(null)

let activeFlight: SudoFlight | null = null
let submitSeq = 0
let detachSessionReplaced: (() => void) | null = null
let detachSudoRevoked: (() => void) | null = null

function settleFlight(flight: SudoFlight | null, elevated: boolean): void {
  if (!flight || activeFlight !== flight) return
  activeFlight = null
  submitSeq += 1
  sudoModalOpen.value = false
  sudoSubmitting.value = false
  sudoModalError.value = ''
  sudoModalRetryAfter.value = null
  if (!elevated) {
    useAuth().bumpSensitiveLossEpoch()
  }
  flight.resolve(elevated)
}

export function cancelSudoModal(): void {
  if (activeFlight) {
    settleFlight(activeFlight, false)
    return
  }
  if (sudoModalOpen.value || sudoSubmitting.value) {
    submitSeq += 1
    sudoModalOpen.value = false
    sudoSubmitting.value = false
    sudoModalError.value = ''
    sudoModalRetryAfter.value = null
    useAuth().bumpSensitiveLossEpoch()
  }
}

export function ensureSudo(signal?: AbortSignal): Promise<boolean> {
  const { stepUp, authenticated } = useAuth()
  if (!authenticated.value) return Promise.resolve(false)
  if (signal?.aborted) return Promise.resolve(false)
  if (stepUp.value.state === 'unavailable') {
    toast('TOTP 凭据状态异常，请在宿主机执行 qqtotp status 检查修复。', 'error')
    return Promise.resolve(false)
  }

  if (!activeFlight) {
    sudoModalError.value = ''
    sudoModalRetryAfter.value = null
    sudoModalOpen.value = true
    let resolveFn!: (elevated: boolean) => void
    const promise = new Promise<boolean>((resolve) => {
      resolveFn = resolve
    })
    activeFlight = { promise, resolve: resolveFn, waiters: 0 }
  }

  const flight = activeFlight
  flight.waiters += 1

  if (!signal) {
    return flight.promise.finally(() => {
      flight.waiters = Math.max(0, flight.waiters - 1)
    })
  }

  return new Promise<boolean>((resolve) => {
    let settled = false
    const cleanup = () => {
      signal.removeEventListener('abort', onAbort)
      flight.waiters = Math.max(0, flight.waiters - 1)
    }
    const onAbort = () => {
      if (settled) return
      settled = true
      cleanup()
      if (flight.waiters === 0 && activeFlight === flight) {
        settleFlight(flight, false)
      }
      resolve(false)
    }
    signal.addEventListener('abort', onAbort, { once: true })
    flight.promise.then((result) => {
      if (settled) return
      settled = true
      cleanup()
      resolve(result)
    })
  })
}

export function openSudoModal(): Promise<boolean> {
  return ensureSudo()
}

export async function submitSudoCode(rawCode: string): Promise<boolean> {
  const code = rawCode.replace(/\s+/g, '')
  if (!code) {
    sudoModalError.value = '请输入 6 位 TOTP 验证码。'
    return false
  }
  if (sudoSubmitting.value || !activeFlight) return false

  const {
    authenticated,
    stepUp,
    getAuthSessionEpoch,
    getSudoRevocationEpoch,
    getActiveSessionRef,
    applyAuthState,
    notifySudoGranted,
    markStepUpUnavailable,
    refreshAuthState,
    reconcileAuthState,
  } = useAuth()
  const targetFlight = activeFlight
  const sessionEpoch = getAuthSessionEpoch()
  const startRevocationEpoch = getSudoRevocationEpoch()
  const startSessionRef = getActiveSessionRef()
  const seq = ++submitSeq

  sudoSubmitting.value = true
  sudoModalError.value = ''
  sudoModalRetryAfter.value = null

  try {
    const state = await elevateSudo(code)
    if (!authenticated.value || sessionEpoch !== getAuthSessionEpoch()) {
      return false
    }
    if (startRevocationEpoch !== getSudoRevocationEpoch()) {
      // Sudo was revoked (e.g. in another tab) while this elevation was in flight:
      // discard the delayed elevation response and reconcile with /auth/me.
      settleFlight(targetFlight, false)
      void refreshAuthState({ force: true })
      return false
    }
    const incomingRef = typeof state?.session_ref === 'string' && state.session_ref
      ? state.session_ref
      : null
    if (incomingRef !== null && startSessionRef !== null && incomingRef !== startSessionRef) {
      // Cross-tab session replacement occurred before elevation completed: apply new state
      // (which cancels the old flight and bumps session epoch) and never replay old work.
      applyAuthState(state, { authoritative: true })
      settleFlight(targetFlight, false)
      return false
    }
    if (seq !== submitSeq || activeFlight !== targetFlight) {
      // 导航取消弹窗期间服务端提权已完成：同步服务端最新 Sudo 状态
      applyAuthState(state, { authoritative: true })
      void refreshAuthState({ force: true })
      return false
    }
    applyAuthState(state, { authoritative: true })
    notifySudoGranted()
    settleFlight(targetFlight, true)
    toast('Sudo 权限已启用')
    return true
  } catch (error: unknown) {
    if (
      seq !== submitSeq
      || activeFlight !== targetFlight
      || sessionEpoch !== getAuthSessionEpoch()
    ) {
      return false
    }
    const err = error as Partial<ApiError> & {
      data?: { message?: string; detail?: string; code?: string; retry_after?: number }
    }
    if (err._isUnauthorized || !authenticated.value) {
      settleFlight(targetFlight, false)
      return false
    }
    const errCode = err.code || err.data?.code || ''
    if (errCode === 'invalid_totp') {
      sudoModalError.value = 'TOTP 验证码无效或已使用，请重试。'
      return false
    }
    if (errCode === 'totp_rate_limited' || err.status === 429) {
      const retryAfter = err.retryAfter ?? err.data?.retry_after ?? null
      sudoModalRetryAfter.value = typeof retryAfter === 'number' ? Math.max(0, Math.ceil(retryAfter)) : null
      sudoModalError.value = typeof retryAfter === 'number' && retryAfter > 0
        ? `验证尝试过于频繁，请在 ${Math.ceil(retryAfter)} 秒后重试。`
        : '验证尝试过于频繁，请稍后重试。'
      return false
    }
    if (errCode === 'step_up_not_enabled' || err.status === 409) {
      await refreshAuthState({ force: true })
      if (seq !== submitSeq || activeFlight !== targetFlight) return false
      const disabledNow = stepUp.value.state === 'disabled' || stepUp.value.state === 'uninitialized'
      settleFlight(targetFlight, disabledNow)
      if (disabledNow) {
        toast('TOTP 步进鉴权已停用，正在继续操作')
      }
      return disabledNow
    }
    if (errCode === 'step_up_unavailable' || err.status === 503) {
      const stepUpFromError = extractStepUpFromError(err.data)
      if (stepUpFromError?.state === 'unavailable') {
        markStepUpUnavailable()
        settleFlight(targetFlight, false)
        toast('TOTP 凭据状态异常，请在宿主机执行 qqtotp status 检查修复。', 'error')
        return false
      }
      sudoModalError.value = err.data?.message || err.data?.detail || '认证存储暂时繁忙，请稍后重试。'
      void reconcileAuthState()
      return false
    }
    sudoModalError.value = err.data?.message || err.data?.detail || err.message || '验证失败，请重试。'
    return false
  } finally {
    if (seq === submitSeq && activeFlight === targetFlight) {
      sudoSubmitting.value = false
    }
  }
}

function extractStepUpFromError(errorData: unknown): StepUpStatus | null {
  if (!errorData || typeof errorData !== 'object') return null
  const record = errorData as Record<string, unknown>
  const candidate = record.step_up
  if (!candidate || typeof candidate !== 'object') return null
  const obj = candidate as Record<string, unknown>
  if (typeof obj.state !== 'string') return null
  return {
    state: obj.state as StepUpStatus['state'],
    enabled: Boolean(obj.enabled),
    methods: Array.isArray(obj.methods) ? obj.methods.map(String) : [],
  }
}

export function attachSudoHandlers(): void {
  const {
    sudo,
    getSudoGrantEpoch,
    getRequestGuardEpochs,
    onSessionReplaced,
    onSudoRevoked,
    bumpSensitiveLossEpoch,
    reconcileAuthState,
    applyStepUpStatus,
    markSudoInactive,
    markStepUpUnavailable,
  } = useAuth()
  detachSessionReplaced?.()
  detachSessionReplaced = onSessionReplaced(() => {
    cancelSudoModal()
  })
  detachSudoRevoked?.()
  detachSudoRevoked = onSudoRevoked(() => {
    cancelSudoModal()
  })
  setSudoEpochGetter(() => getSudoGrantEpoch())
  setRequestGuardEpochsGetter(() => getRequestGuardEpochs())
  setSudoLostHandler((errorData?: unknown) => {
    const stepUpFromError = extractStepUpFromError(errorData)
    if (stepUpFromError) {
      applyStepUpStatus(stepUpFromError, { clearReason: 'revoked' })
    }
    markSudoInactive()
    useAuth().clearSensitiveCaches('revoked')
  })
  setSudoRequiredHandler(async (signal?: AbortSignal, context?: SudoRequiredContext) => {
    const stepUpFromError = extractStepUpFromError(context?.errorData)
    if (stepUpFromError) {
      applyStepUpStatus(stepUpFromError, { clearReason: 'sudo_required' })
    }
    // 并发请求在本次提权之前发出并迟到返回 403：若本会话已新获 Sudo，直接单次重放，避免清空刚获授权
    if (
      context !== undefined
      && getSudoGrantEpoch() > context.startEpoch
      && sudo.value.active
    ) {
      return true
    }
    markSudoInactive()
    return ensureSudo(signal)
  })
  setStepUpUnavailableHandler((errorData?: unknown) => {
    const stepUpFromError = extractStepUpFromError(errorData)
    if (stepUpFromError?.state === 'unavailable') {
      markStepUpUnavailable()
      cancelSudoModal()
      return
    }
    // Transient session-store failure (no explicit step_up=unavailable): prevent stale
    // sensitive cache writes and reconcile authoritatively with /auth/me (bounded & coalesced).
    bumpSensitiveLossEpoch()
    void reconcileAuthState()
  })
}

export function detachSudoHandlers(): void {
  detachSessionReplaced?.()
  detachSessionReplaced = null
  detachSudoRevoked?.()
  detachSudoRevoked = null
  setRequestGuardEpochsGetter(null)
  setSudoEpochGetter(null)
  setSudoLostHandler(null)
  setSudoRequiredHandler(null)
  setStepUpUnavailableHandler(null)
  cancelSudoModal()
}

export function useSudo() {
  return {
    sudoModalOpen,
    sudoSubmitting,
    sudoModalError,
    sudoModalRetryAfter,
    ensureSudo,
    openSudoModal,
    submitSudoCode,
    cancelSudoModal,
    attachSudoHandlers,
    detachSudoHandlers,
  }
}
