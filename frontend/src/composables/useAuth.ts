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

const AUTH_SYNC_STORAGE_KEY = 'quickquip_web_auth_sync_v1'

interface OptionsFlight {
  stateSeq: number
  reqSeq: number
  promise: Promise<void>
}

interface AuthSyncMessage {
  event: 'login' | 'logout' | 'sudo_revoked' | 'sudo_granted'
  sessionRef: string | null
  ts: number
  nonce: string
}

const sensitiveCacheListeners = new Set<(reason: SensitiveCacheClearReason) => void>()
const sessionReplacedListeners = new Set<() => void>()
const sudoRevokedListeners = new Set<() => void>()
let sudoDeadlineMs: number | null = null
let sudoTimer: ReturnType<typeof setInterval> | null = null
let lastFocusRefreshAt = 0
let sudoGrantEpoch = 0
let sudoRevocationEpoch = 0
let authSessionEpoch = 0
let activeSessionRef: string | null = null
let navigationEpoch = 0
let sensitiveLossEpoch = 0
let authStateSeq = 0
let refreshReqSeq = 0
let reconcileInFlight: Promise<void> | null = null
let lastReconcileFailureAt = 0
const RECONCILE_BACKOFF_MS = 2000
let optionsRefreshSeq = 0
let optionsInFlight: OptionsFlight | null = null
let storageListenerAttached = false

function notifySessionReplaced(): void {
  for (const listener of [...sessionReplacedListeners]) {
    try {
      listener()
    } catch {
      // Keep notifying remaining listeners.
    }
  }
}

function notifySudoRevoked(): void {
  for (const listener of [...sudoRevokedListeners]) {
    try {
      listener()
    } catch {
      // Keep notifying remaining listeners.
    }
  }
}

function broadcastAuthSync(
  event: AuthSyncMessage['event'],
  sessionRef: string | null,
): void {
  if (typeof window === 'undefined') return
  try {
    const storage = window.localStorage
    if (!storage || typeof storage.setItem !== 'function') return
    const payload: AuthSyncMessage = {
      event,
      sessionRef,
      ts: Date.now(),
      nonce: Math.random().toString(36).slice(2),
    }
    storage.setItem(AUTH_SYNC_STORAGE_KEY, JSON.stringify(payload))
  } catch {
    // Ignore storage quota or private-mode restrictions; server session_ref still enforces isolation.
  }
}

function handleCrossTabStorageEvent(ev: StorageEvent): void {
  if (ev.key !== AUTH_SYNC_STORAGE_KEY || !ev.newValue) return
  let msg: Partial<AuthSyncMessage>
  try {
    msg = JSON.parse(ev.newValue) as Partial<AuthSyncMessage>
  } catch {
    return
  }
  const incomingRef = typeof msg.sessionRef === 'string' && msg.sessionRef ? msg.sessionRef : null
  if (msg.event === 'logout') {
    if (authenticated.value || activeSessionRef !== null) {
      authSessionEpoch += 1
      authStateSeq += 1
      sudoRevocationEpoch += 1
      activeSessionRef = null
      authenticated.value = false
      authReady.value = true
      authBusy.value = false
      resetSudoState('revoked')
      notifySudoRevoked()
      notifySessionReplaced()
      void fetchOptionsSilently()
    }
    return
  }
  if (msg.event === 'login') {
    if (incomingRef !== null && incomingRef !== activeSessionRef) {
      authSessionEpoch += 1
      authStateSeq += 1
      sudoRevocationEpoch += 1
      authBusy.value = false
      resetSudoState('revoked')
      notifySudoRevoked()
      notifySessionReplaced()
      if (authenticated.value) {
        activeSessionRef = incomingRef
        void refreshAuthState({ force: true })
      } else {
        activeSessionRef = null
        void initializeAuth()
      }
    }
    return
  }
  if (msg.event === 'sudo_revoked') {
    if (
      authenticated.value
      && (incomingRef === null || activeSessionRef === null || incomingRef === activeSessionRef)
    ) {
      sudoRevocationEpoch += 1
      markSudoInactive()
      clearSensitiveCaches('revoked')
      notifySudoRevoked()
      void refreshAuthState({ force: true })
    }
    return
  }
  if (msg.event === 'sudo_granted') {
    if (authenticated.value) {
      void refreshAuthState({ force: true })
    }
  }
}

function stopSudoTimer(): void {
  if (sudoTimer !== null) {
    clearInterval(sudoTimer)
    sudoTimer = null
  }
}

export function getSudoGrantEpoch(): number {
  return sudoGrantEpoch
}

export function getSudoRevocationEpoch(): number {
  return sudoRevocationEpoch
}

export function onSudoRevoked(listener: () => void): () => void {
  sudoRevokedListeners.add(listener)
  return () => {
    sudoRevokedListeners.delete(listener)
  }
}

export function getAuthSessionEpoch(): number {
  return authSessionEpoch
}

export function getActiveSessionRef(): string | null {
  return activeSessionRef
}

export function resetActiveSessionRef(): void {
  activeSessionRef = null
}

export function notifySudoGranted(): void {
  broadcastAuthSync('sudo_granted', activeSessionRef)
}

export function onSessionReplaced(listener: () => void): () => void {
  sessionReplacedListeners.add(listener)
  return () => {
    sessionReplacedListeners.delete(listener)
  }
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
    sessionRef: activeSessionRef,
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
  let sessionSwapped = false
  const incomingRef = typeof data.session_ref === 'string' && data.session_ref
    ? data.session_ref
    : null
  if (incomingRef !== null) {
    if (activeSessionRef !== null && incomingRef !== activeSessionRef) {
      sessionSwapped = true
      authSessionEpoch += 1
      authStateSeq += 1
      activeSessionRef = incomingRef
      clearSensitiveCaches('revoked')
      notifySessionReplaced()
    } else if (activeSessionRef === null) {
      activeSessionRef = incomingRef
    }
  }
  if (options.authoritative !== false && !sessionSwapped) {
    authStateSeq += 1
  }
  let nextSudoActive = sudo.value.active
  if (data.sudo) {
    const wasActive = sessionSwapped ? false : sudo.value.active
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
  } else if (sessionSwapped) {
    resetSudoState(false)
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
  const stateSeq = authStateSeq
  if (optionsInFlight && optionsInFlight.stateSeq === stateSeq) {
    return optionsInFlight.promise
  }
  const reqSeq = ++optionsRefreshSeq
  let flight: OptionsFlight | null = null
  const promise = (async () => {
    try {
      const options = await getAuthOptions()
      if (options?.step_up && reqSeq === optionsRefreshSeq && stateSeq === authStateSeq) {
        applyStepUpStatus(options.step_up, { clearReason: false })
      }
    } catch {
      // /auth/options failure should not block checking /auth/me or rendering login.
    } finally {
      if (optionsInFlight === flight) {
        optionsInFlight = null
      }
    }
  })()
  flight = { stateSeq, reqSeq, promise }
  optionsInFlight = flight
  return promise
}

async function initializeAuth(): Promise<void> {
  authReady.value = false
  authError.value = ''
  authErrorCode.value = ''
  activeSessionRef = null
  const sessionEpoch = ++authSessionEpoch
  const stateSeq = ++authStateSeq
  const optionsPromise = fetchOptionsSilently()
  try {
    const state = await getAuthState()
    if (sessionEpoch !== authSessionEpoch || stateSeq !== authStateSeq) return
    authenticated.value = true
    applyAuthState(state, { authoritative: true })
  } catch (error: unknown) {
    if (sessionEpoch !== authSessionEpoch) return
    const err = error as ApiErrorLike
    if (err.status !== 401) {
      authError.value = err.data?.detail || err.data?.message || err.message || '鉴权检查失败'
      authErrorCode.value = err.code || err.data?.code || ''
    }
    authenticated.value = false
    activeSessionRef = null
    resetSudoState(false)
  } finally {
    await optionsPromise
    if (optionsInFlight) {
      await optionsInFlight.promise
    }
    authReady.value = true
  }
}

async function refreshAuthState(opts: { force?: boolean } = {}): Promise<void> {
  if (!authenticated.value) return
  const now = Date.now()
  if (!opts.force && now - lastFocusRefreshAt < 3000) return
  lastFocusRefreshAt = now
  const reqSeq = ++refreshReqSeq
  const sessionEpoch = authSessionEpoch
  const stateSeq = authStateSeq
  try {
    const state = await getAuthState()
    if (
      !authenticated.value
      || reqSeq !== refreshReqSeq
      || sessionEpoch !== authSessionEpoch
      || stateSeq !== authStateSeq
    ) {
      return
    }
    lastReconcileFailureAt = 0
    applyAuthState(state, { authoritative: false })
  } catch (error: unknown) {
    const err = error as ApiErrorLike
    if (err?.status === 503) {
      lastReconcileFailureAt = Date.now()
    }
    // 401 is handled by unauthorizedHandler; transient errors keep current view intact.
  }
}

async function reconcileAuthState(): Promise<void> {
  if (!authenticated.value) return
  if (reconcileInFlight) return reconcileInFlight
  const now = Date.now()
  if (lastReconcileFailureAt > 0 && now - lastReconcileFailureAt < RECONCILE_BACKOFF_MS) {
    return
  }
  let task: Promise<void> | null = null
  task = refreshAuthState({ force: true }).finally(() => {
    if (reconcileInFlight === task) {
      reconcileInFlight = null
    }
  })
  reconcileInFlight = task
  return task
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
    const dataRecord = err.data as { step_up?: { state?: string }; detail?: string } | undefined
    const stepUpState = dataRecord?.step_up?.state
    if (stepUpState === 'unavailable') {
      return {
        code: 'step_up_unavailable',
        message: 'TOTP 凭据状态异常，请在宿主机执行 qqtotp status 检查修复。',
      }
    }
    if (stepUpState === 'disabled' || stepUpState === 'uninitialized') {
      return {
        code: 'step_up_unavailable',
        message: 'TOTP 步进鉴权状态已变更，请重试登录。',
      }
    }
    if (code === 'step_up_unavailable') {
      if (dataRecord?.detail?.includes('credentials are unavailable')) {
        return {
          code: 'step_up_unavailable',
          message: 'TOTP 凭据状态异常，请在宿主机执行 qqtotp status 检查修复。',
        }
      }
      return {
        code: 'step_up_unavailable',
        message: '认证存储暂时繁忙，请稍后重试。',
      }
    }
    return {
      code: code || 'service_unavailable',
      message: '服务暂时不可用（503），请稍后重试。',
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
  activeSessionRef = null
  const sessionEpoch = ++authSessionEpoch
  authStateSeq += 1
  try {
    const trimmedCode = totpCode?.trim()
    const state = trimmedCode ? await apiLogin(password, trimmedCode) : await apiLogin(password)
    if (sessionEpoch !== authSessionEpoch) return
    authenticated.value = true
    applyAuthState(state, { authoritative: true })
    broadcastAuthSync('login', activeSessionRef)
    // 登录解锁瞬间触发星海跃迁与中心能量环，配合工作台空间展开
    triggerRouteWarp('forward', 1.9)
    triggerLightFieldSonar({ kind: 'success', scale: 1.45 })
    toastMsg.value = null
  } catch (error: unknown) {
    if (sessionEpoch !== authSessionEpoch) return
    const err = error as ApiErrorLike
    authenticated.value = false
    activeSessionRef = null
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
    activeSessionRef = null
    authenticated.value = false
    resetSudoState('revoked')
    notifySessionReplaced()
    broadcastAuthSync('logout', null)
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
    sudoRevocationEpoch += 1
    applyAuthState(state, { authoritative: true })
    clearSensitiveCaches('revoked')
    notifySudoRevoked()
    broadcastAuthSync('sudo_revoked', activeSessionRef)
    toast('已锁定 Sudo 权限')
  } catch (error: unknown) {
    const err = error as ApiErrorLike
    if (err.status === 401) return
    // 撤销请求因瞬时存储/网络异常失败时，不丢失可能仍有效的服务端倒计时与手动锁定入口，
    // 但阻塞未决敏感响应并以防抖合并方式与 /auth/me 对账。
    sensitiveLossEpoch += 1
    void reconcileAuthState()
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
    sudoRevocationEpoch += 1
    activeSessionRef = null
    authenticated.value = false
    authReady.value = true
    authBusy.value = false
    resetSudoState('revoked')
    notifySudoRevoked()
    notifySessionReplaced()
    if (wasAuthenticated) {
      authError.value = '登录状态已失效，请重新登录。'
      authErrorCode.value = 'unauthorized'
    }
    void fetchOptionsSilently()
  })
  if (
    !storageListenerAttached
    && typeof window !== 'undefined'
    && typeof window.addEventListener === 'function'
  ) {
    window.addEventListener('storage', handleCrossTabStorageEvent)
    storageListenerAttached = true
  }
}

function detachUnauthorizedHandler(): void {
  setUnauthorizedHandler(null)
  if (
    storageListenerAttached
    && typeof window !== 'undefined'
    && typeof window.removeEventListener === 'function'
  ) {
    window.removeEventListener('storage', handleCrossTabStorageEvent)
    storageListenerAttached = false
  }
  stopSudoTimer()
  activeSessionRef = null
  reconcileInFlight = null
  lastReconcileFailureAt = 0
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
    getSudoRevocationEpoch,
    onSudoRevoked,
    getAuthSessionEpoch,
    getActiveSessionRef,
    resetActiveSessionRef,
    notifySudoGranted,
    onSessionReplaced,
    bumpNavigationEpoch,
    bumpSensitiveLossEpoch,
    getRequestGuardEpochs,
    initializeAuth,
    refreshAuthState,
    reconcileAuthState,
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
