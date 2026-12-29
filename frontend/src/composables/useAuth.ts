import { ref } from 'vue'
import type { Ref } from 'vue'
import {
  getAuthOptions,
  getAuthState,
  login as apiLogin,
  logout as apiLogout,
  revokeSudo as apiRevokeSudo,
  type AuthStateResponse,
  type StepUpStatus,
  type SudoStatus,
} from '../api/auth'
import { setUnauthorizedHandler, type RequestGuardEpochs } from '../api/index'
import { triggerLightFieldSonar, triggerRouteWarp } from '../lib/lightFieldBus'
import { toast, toastMsg } from '../toast'

export type SensitiveCacheClearReason = 'revoked' | 'sudo_required'

interface ApiErrorLike {
  status?: number
  code?: string
  retryAfter?: number
  data?: { detail?: string; message?: string; code?: string; retry_after?: number }
  message?: string
}

function defaultStepUp(): StepUpStatus {
  return { state: 'uninitialized', enabled: false, methods: [] }
}

function defaultSudo(): SudoStatus {
  return {
    active: false,
    expires_at: null,
    remaining_seconds: 0,
    method: null,
    ttl_seconds: 7200,
  }
}

const authReady: Ref<boolean> = ref(false)
const authenticated: Ref<boolean> = ref(false)
const authBusy: Ref<boolean> = ref(false)
const authError: Ref<string> = ref('')
const authErrorCode: Ref<string> = ref('')
const stepUp: Ref<StepUpStatus> = ref(defaultStepUp())
const sudo: Ref<SudoStatus> = ref(defaultSudo())
const sudoRemainingSeconds: Ref<number> = ref(0)

const sensitiveCacheListeners = new Set<(reason: SensitiveCacheClearReason) => void>()
let sudoDeadlineMs: number | null = null
let sudoTimer: ReturnType<typeof setInterval> | null = null
let lastFocusRefreshAt = 0
let sudoGrantEpoch = 0
let authSessionEpoch = 0
let navigationEpoch = 0
let sensitiveLossEpoch = 0
let authStateSeq = 0
let optionsRefreshInFlight: Promise<void> | null = null

function stopSudoTimer(): void {
  if (sudoTimer !== null) {
    clearInterval(sudoTimer)
    sudoTimer = null
  }
}

export function getSudoGrantEpoch(): number {
  return sudoGrantEpoch
}

export function getAuthSessionEpoch(): number {
  return authSessionEpoch
}

export function bumpNavigationEpoch(): void {
  navigationEpoch += 1
}

export function bumpSensitiveLossEpoch(): void {
  sensitiveLossEpoch += 1
}

export function getRequestGuardEpochs(): RequestGuardEpochs {
  return {
    sessionEpoch: authSessionEpoch,
    navigationEpoch,
    sudoGrantEpoch,
    sensitiveLossEpoch,
  }
}

export function onSensitiveCacheClear(
  listener: (reason: SensitiveCacheClearReason) => void,
): () => void {
  sensitiveCacheListeners.add(listener)
  return () => {
    sensitiveCacheListeners.delete(listener)
  }
}

export function clearSensitiveCaches(reason: SensitiveCacheClearReason = 'revoked'): void {
  sensitiveLossEpoch += 1
  for (const listener of [...sensitiveCacheListeners]) {
    try {
      listener(reason)
    } catch {
      // Keep clearing remaining caches even if one listener fails.
    }
  }
}

function syncSudoCountdown(): void {
  if (!sudo.value.active || sudoDeadlineMs === null) {
    sudoRemainingSeconds.value = 0
    stopSudoTimer()
    return
  }
  const left = Math.max(0, Math.ceil((sudoDeadlineMs - Date.now()) / 1000))
  sudoRemainingSeconds.value = left
  if (left <= 0) {
    authStateSeq += 1
    sudoDeadlineMs = null
    stopSudoTimer()
    sudo.value = {
      ...sudo.value,
      active: false,
      expires_at: null,
      remaining_seconds: 0,
      method: null,
    }
    clearSensitiveCaches('revoked')
    if (authenticated.value) {
      void refreshAuthState({ force: true })
    }
  }
}

function startSudoTimer(): void {
  stopSudoTimer()
  if (!sudo.value.active || sudoDeadlineMs === null) return
  sudoTimer = setInterval(syncSudoCountdown, 1000)
}

function resetSudoState(clearMode: SensitiveCacheClearReason | false = 'revoked'): void {
  const wasActive = sudo.value.active
  sudoDeadlineMs = null
  stopSudoTimer()
  sudo.value = {
    ...defaultSudo(),
    ttl_seconds: sudo.value.ttl_seconds || 7200,
  }
  sudoRemainingSeconds.value = 0
  if (clearMode === 'revoked') {
    clearSensitiveCaches('revoked')
  } else if (clearMode === 'sudo_required') {
    sensitiveLossEpoch += 1
    if (wasActive) {
      clearSensitiveCaches('sudo_required')
    }
  }
}

export function applyStepUpStatus(
  next?: StepUpStatus | null,
  options: { clearReason?: SensitiveCacheClearReason | false } = {},
): void {
  if (!next) return
  const prevState = stepUp.value.state
  stepUp.value = {
    state: next.state,
    enabled: Boolean(next.enabled),
    methods: Array.isArray(next.methods) ? [...next.methods] : [],
  }
  const clearReason = options.clearReason ?? 'revoked'
  const becameEnforced = (prevState === 'uninitialized' || prevState === 'disabled')
    && (next.state === 'enabled' || next.state === 'unavailable')
  if (clearReason && becameEnforced && !sudo.value.active) {
    clearSensitiveCaches(clearReason)
  }
}

export function applyAuthState(
  data?: AuthStateResponse | null,
  options: { authoritative?: boolean } = {},
): void {
  if (!data) return
  if (options.authoritative !== false) {
    authStateSeq += 1
  }
  let nextSudoActive = sudo.value.active
  if (data.sudo) {
    const wasActive = sudo.value.active
    const remaining = data.sudo.active
      ? Math.max(0, Math.floor(Number(data.sudo.remaining_seconds || 0)))
      : 0
    nextSudoActive = Boolean(data.sudo.active) && remaining > 0
    sudo.value = {
      active: nextSudoActive,
      expires_at: nextSudoActive ? data.sudo.expires_at : null,
      remaining_seconds: remaining,
      method: nextSudoActive ? data.sudo.method : null,
      ttl_seconds: Number(data.sudo.ttl_seconds || sudo.value.ttl_seconds || 7200),
    }
    if (nextSudoActive) {
      if (!wasActive) {
        sudoGrantEpoch += 1
      }
      sudoDeadlineMs = Date.now() + remaining * 1000
      sudoRemainingSeconds.value = remaining
      startSudoTimer()
    } else {
      sudoDeadlineMs = null
      sudoRemainingSeconds.value = 0
      stopSudoTimer()
      if (wasActive) {
        clearSensitiveCaches('revoked')
      }
    }
  }
  if (data.step_up) {
    applyStepUpStatus(data.step_up)
  }
}

export function markSudoInactive(): void {
  authStateSeq += 1
  resetSudoState('sudo_required')
}

export function markStepUpUnavailable(): void {
  authStateSeq += 1
  stepUp.value = { state: 'unavailable', enabled: false, methods: [] }
  resetSudoState('revoked')
}

async function fetchOptionsSilently(): Promise<void> {
  if (typeof getAuthOptions !== 'function') return
  if (optionsRefreshInFlight) return optionsRefreshInFlight
  const seq = authStateSeq
  let task: Promise<void> | null = null
  task = (async () => {
    try {
      const options = await getAuthOptions()
      if (options?.step_up && seq === authStateSeq) {
        applyStepUpStatus(options.step_up, { clearReason: false })
      }
    } catch {
      // /auth/options failure should not block checking /auth/me or rendering login.
    } finally {
      if (optionsRefreshInFlight === task) {
        optionsRefreshInFlight = null
      }
    }
  })()
  optionsRefreshInFlight = task
  return task
}

async function initializeAuth(): Promise<void> {
  authReady.value = false
  authError.value = ''
  authErrorCode.value = ''
  const sessionEpoch = ++authSessionEpoch
  const stateSeq = ++authStateSeq
  const optionsPromise = fetchOptionsSilently()
  try {
    const state = await getAuthState()
    if (sessionEpoch !== authSessionEpoch || stateSeq !== authStateSeq) return
    authenticated.value = true
    applyAuthState(state, { authoritative: false })
  } catch (error: unknown) {
    if (sessionEpoch !== authSessionEpoch) return
    const err = error as ApiErrorLike
    if (err.status !== 401) {
      authError.value = err.data?.detail || err.data?.message || err.message || '鉴权检查失败'
      authErrorCode.value = err.code || err.data?.code || ''
    }
    authenticated.value = false
    resetSudoState(false)
  } finally {
    await optionsPromise
    authReady.value = true
  }
}

async function refreshAuthState(opts: { force?: boolean } = {}): Promise<void> {
  if (!authenticated.value) return
  const now = Date.now()
  if (!opts.force && now - lastFocusRefreshAt < 3000) return
  lastFocusRefreshAt = now
  const sessionEpoch = authSessionEpoch
  const stateSeq = authStateSeq
  try {
    const state = await getAuthState()
    if (!authenticated.value || sessionEpoch !== authSessionEpoch || stateSeq !== authStateSeq) {
      return
    }
    applyAuthState(state, { authoritative: false })
  } catch {
    // 401 is handled by unauthorizedHandler; transient errors keep current view intact.
  }
}

function classifyLoginError(err: ApiErrorLike): { code: string; message: string } {
  const code = err.code || err.data?.code || ''
  const retryAfter = err.retryAfter ?? err.data?.retry_after
  if (code === 'invalid_totp') {
    return {
      code,
      message: 'TOTP 验证码无效或已使用，请重试，或清空验证码以普通会话登录。',
    }
  }
  if (code === 'totp_rate_limited' || err.status === 429) {
    const waitHint = typeof retryAfter === 'number' && retryAfter > 0
      ? `请在 ${Math.ceil(retryAfter)} 秒后重试。`
      : '请稍后重试。'
    return {
      code: code || 'totp_rate_limited',
      message: `尝试过于频繁，${waitHint}`,
    }
  }
  if (code === 'step_up_unavailable' || err.status === 503) {
    return {
      code: 'step_up_unavailable',
      message: 'TOTP 凭据状态异常，请在宿主机执行 qqtotp status 检查修复。',
    }
  }
  if (code === 'invalid_password' || err.status === 401) {
    return {
      code: code || 'invalid_password',
      message: '口令错误，请重试。',
    }
  }
  return {
    code,
    message: err.data?.detail || err.data?.message || err.message || '登录失败',
  }
}

async function handleLogin(password: string, totpCode?: string): Promise<void> {
  authBusy.value = true
  authError.value = ''
  authErrorCode.value = ''
  const sessionEpoch = ++authSessionEpoch
  authStateSeq += 1
  try {
    const trimmedCode = totpCode?.trim()
    const state = trimmedCode ? await apiLogin(password, trimmedCode) : await apiLogin(password)
    if (sessionEpoch !== authSessionEpoch) return
    authenticated.value = true
    applyAuthState(state, { authoritative: true })
    // 登录解锁瞬间触发星海跃迁与中心能量环，配合工作台空间展开
    triggerRouteWarp('forward', 1.9)
    triggerLightFieldSonar({ kind: 'success', scale: 1.45 })
    toastMsg.value = null
  } catch (error: unknown) {
    if (sessionEpoch !== authSessionEpoch) return
    const err = error as ApiErrorLike
    authenticated.value = false
    const classified = classifyLoginError(err)
    authErrorCode.value = classified.code
    authError.value = classified.message
    if (classified.code === 'step_up_unavailable') {
      void fetchOptionsSilently()
    }
  } finally {
    if (sessionEpoch === authSessionEpoch) {
      authBusy.value = false
    }
  }
}

async function handleLogout(): Promise<void> {
  authBusy.value = true
  authError.value = ''
  authErrorCode.value = ''
  try {
    await apiLogout()
    authSessionEpoch += 1
    authStateSeq += 1
    authenticated.value = false
    resetSudoState('revoked')
    void fetchOptionsSilently()
  } catch (error: unknown) {
    const err = error as ApiErrorLike
    // 若登出时服务端已返回 401，unauthorizedHandler 已完成登出，不再提示矛盾的退出失败
    if (err.status === 401) return
    // 退出请求失败时服务端会话可能仍有效，保留登录态并如实提示
    toast(`退出失败，当前会话仍有效：${err.data?.detail || err.data?.message || err.message || '请稍后重试'}`, 'error')
  } finally {
    authBusy.value = false
  }
}

async function handleRevokeSudo(): Promise<void> {
  if (!authenticated.value || !sudo.value.active) return
  authBusy.value = true
  const sessionEpoch = authSessionEpoch
  try {
    const state = await apiRevokeSudo()
    if (!authenticated.value || sessionEpoch !== authSessionEpoch) return
    applyAuthState(state, { authoritative: true })
    clearSensitiveCaches('revoked')
    toast('已锁定 Sudo 权限')
  } catch (error: unknown) {
    const err = error as ApiErrorLike
    if (err.status === 401) return
    toast(`锁定 Sudo 失败：${err.data?.message || err.data?.detail || err.message || '请稍后重试'}`, 'error')
  } finally {
    authBusy.value = false
  }
}

function attachUnauthorizedHandler(): void {
  setUnauthorizedHandler(() => {
    // 仅此前已登录（会话真的失效）才提示；并发 401 到达时不覆盖已写入的失效提示
    const wasAuthenticated = authenticated.value
    authSessionEpoch += 1
    authStateSeq += 1
    authenticated.value = false
    authReady.value = true
    authBusy.value = false
    resetSudoState('revoked')
    if (wasAuthenticated) {
      authError.value = '登录状态已失效，请重新登录。'
      authErrorCode.value = 'unauthorized'
    }
    void fetchOptionsSilently()
  })
}

function detachUnauthorizedHandler(): void {
  setUnauthorizedHandler(null)
  stopSudoTimer()
}

export function useAuth() {
  return {
    authReady,
    authenticated,
    authBusy,
    authError,
    authErrorCode,
    stepUp,
    sudo,
    sudoRemainingSeconds,
    getSudoGrantEpoch,
    getAuthSessionEpoch,
    bumpNavigationEpoch,
    bumpSensitiveLossEpoch,
    getRequestGuardEpochs,
    initializeAuth,
    refreshAuthState,
    handleLogin,
    handleLogout,
    handleRevokeSudo,
    applyAuthState,
    applyStepUpStatus,
    markSudoInactive,
    markStepUpUnavailable,
    onSensitiveCacheClear,
    clearSensitiveCaches,
    attachUnauthorizedHandler,
    detachUnauthorizedHandler,
  }
}
