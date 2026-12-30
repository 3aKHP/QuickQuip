import { request } from './index'

export type StepUpStateValue = 'uninitialized' | 'disabled' | 'enabled' | 'unavailable'

export interface StepUpStatus {
  state: StepUpStateValue
  enabled: boolean
  methods: string[]
}

export interface SudoStatus {
  active: boolean
  expires_at: string | number | null
  remaining_seconds: number
  method: string | null
  ttl_seconds: number
}

export interface AuthOptionsResponse {
  step_up: StepUpStatus
}

export interface AuthStateResponse {
  ok?: boolean
  authenticated: boolean
  session_ref?: string | null
  expires_at?: number | string | null
  sudo?: SudoStatus
  step_up?: StepUpStatus
}

export async function getAuthOptions(): Promise<AuthOptionsResponse> {
  return request<AuthOptionsResponse>('/api/auth/options', {
    skipSudoReplay: true,
    skipUnauthorizedHandler: true,
    skipStepUpUnavailableHandler: true,
  })
}

export async function login(password: string, totpCode?: string): Promise<AuthStateResponse> {
  const payload: { password: string; totp_code?: string } = { password }
  if (totpCode !== undefined && totpCode.trim() !== '') {
    payload.totp_code = totpCode.trim()
  }
  return request<AuthStateResponse>('/api/auth/login', {
    method: 'POST',
    body: JSON.stringify(payload),
    skipSudoReplay: true,
  })
}

export async function logout(): Promise<void> {
  await request('/api/auth/logout', {
    method: 'POST',
    body: JSON.stringify({}),
    skipSudoReplay: true,
  })
}

export async function getAuthState(): Promise<AuthStateResponse> {
  return request<AuthStateResponse>('/api/auth/me', {
    skipSudoReplay: true,
    skipStepUpUnavailableHandler: true,
  })
}

export async function elevateSudo(code: string): Promise<AuthStateResponse> {
  return request<AuthStateResponse>('/api/auth/sudo', {
    method: 'POST',
    body: JSON.stringify({ method: 'totp', code: code.trim() }),
    skipSudoReplay: true,
  })
}

export async function revokeSudo(): Promise<AuthStateResponse> {
  return request<AuthStateResponse>('/api/auth/sudo/revoke', {
    method: 'POST',
    body: JSON.stringify({}),
    skipSudoReplay: true,
  })
}
