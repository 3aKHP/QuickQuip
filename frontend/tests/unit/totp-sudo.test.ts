import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { request, requestBlob, setSudoRequiredHandler, setUnauthorizedHandler } from '@/api/index'
import * as authApi from '@/api/auth'
import * as envApi from '@/api/environment'
import * as diagApi from '@/api/diagnostics'
import { fetchTraceCall } from '@/api/logs'
import { useAuth } from '@/composables/useAuth'
import { useSudo } from '@/composables/useSudo'
import LoginView from '@/views/LoginView.vue'
import StatusBar from '@/components/layout/StatusBar.vue'
import EnvironmentView from '@/views/EnvironmentView.vue'
import DiagSampleCard from '@/components/diagnostics/DiagSampleCard.vue'
import LogsTraceView from '@/views/LogsTraceView.vue'
import LogsLiveView from '@/views/LogsLiveView.vue'

vi.mock('vue-router', () => ({
  onBeforeRouteLeave: vi.fn(),
  useRoute: () => ({ path: '/environment', query: {} }),
}))

const fetchMock = vi.fn<typeof fetch>()

function fakeResponse(status: number, body: unknown, statusText = ''): Response {
  const ok = status >= 200 && status < 300
  const text = typeof body === 'string' ? body : body === undefined ? '' : JSON.stringify(body)
  return { status, ok, statusText, text: async () => text } as unknown as Response
}

const auth = useAuth()
const sudoCtrl = useSudo()

beforeEach(() => {
  vi.stubGlobal('fetch', fetchMock)
  auth.resetActiveSessionRef()
  auth.authenticated.value = true
  auth.authReady.value = true
  auth.authBusy.value = false
  auth.authError.value = ''
  auth.authErrorCode.value = ''
  auth.applyStepUpStatus({ state: 'uninitialized', enabled: false, methods: [] })
  auth.markSudoInactive()
  sudoCtrl.cancelSudoModal()
})

afterEach(() => {
  sudoCtrl.detachSudoHandlers()
  auth.detachUnauthorizedHandler()
  setUnauthorizedHandler(null)
  setSudoRequiredHandler(null)
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  fetchMock.mockReset()
})

describe('TOTP Sudo single-flight replay', () => {
  it('merges concurrent 403 sudo_required requests into one modal and replays each once', async () => {
    auth.applyStepUpStatus({ state: 'enabled', enabled: true, methods: ['totp'] })
    sudoCtrl.attachSudoHandlers()

    const elevateSpy = vi.spyOn(authApi, 'elevateSudo').mockResolvedValue({
      ok: true,
      authenticated: true,
      step_up: { state: 'enabled', enabled: true, methods: ['totp'] },
      sudo: { active: true, expires_at: 9999999999, remaining_seconds: 7200, method: 'totp', ttl_seconds: 7200 },
    })

    let call1 = 0
    let call2 = 0
    fetchMock.mockImplementation(async (input) => {
      const url = String(input)
      if (url.endsWith('/api/a')) {
        call1 += 1
        return call1 === 1
          ? fakeResponse(403, { code: 'sudo_required', message: 'Sudo required' })
          : fakeResponse(200, { id: 'a' })
      }
      if (url.endsWith('/api/b')) {
        call2 += 1
        return call2 === 1
          ? fakeResponse(403, { code: 'sudo_required', message: 'Sudo required' })
          : fakeResponse(200, { id: 'b' })
      }
      return fakeResponse(200, {})
    })

    const p1 = request<{ id: string }>('/api/a', { method: 'POST', body: JSON.stringify({ req: 1 }) })
    const p2 = request<{ id: string }>('/api/b', { method: 'POST', body: JSON.stringify({ req: 2 }) })
    await flushPromises()

    expect(sudoCtrl.sudoModalOpen.value).toBe(true)

    const ok = await sudoCtrl.submitSudoCode('123456')
    expect(ok).toBe(true)
    expect(elevateSpy).toHaveBeenCalledOnce()
    expect(sudoCtrl.sudoModalOpen.value).toBe(false)

    const [r1, r2] = await Promise.all([p1, p2])
    expect(r1).toEqual({ id: 'a' })
    expect(r2).toEqual({ id: 'b' })
    expect(call1).toBe(2)
    expect(call2).toBe(2)
  })

  it('keeps modal open on 401 invalid_totp without logging the user out', async () => {
    auth.applyStepUpStatus({ state: 'enabled', enabled: true, methods: ['totp'] })
    const onUnauthorized = vi.fn()
    setUnauthorizedHandler(onUnauthorized)
    sudoCtrl.attachSudoHandlers()

    fetchMock.mockResolvedValueOnce(fakeResponse(401, {
      code: 'invalid_totp',
      message: 'TOTP verification failed',
    }))

    const pending = sudoCtrl.openSudoModal()
    expect(sudoCtrl.sudoModalOpen.value).toBe(true)

    const ok = await sudoCtrl.submitSudoCode('000000')
    expect(ok).toBe(false)
    expect(sudoCtrl.sudoModalOpen.value).toBe(true)
    expect(sudoCtrl.sudoModalError.value).toContain('TOTP')
    expect(onUnauthorized).not.toHaveBeenCalled()

    sudoCtrl.cancelSudoModal()
    expect(await pending).toBe(false)
  })
})

describe('LoginView TOTP support', () => {
  it('hides TOTP field when uninitialized and shows it when enabled', async () => {
    const view = mount(LoginView, {
      props: { stepUp: { state: 'uninitialized', enabled: false, methods: [] } },
    })
    expect(view.find('input[name="totp_code"]').exists()).toBe(false)
    await view.setProps({ stepUp: { state: 'enabled', enabled: true, methods: ['totp'] } })
    expect(view.find('input[name="totp_code"]').exists()).toBe(true)
    view.unmount()
  })

  it('keeps password and clears only TOTP input when invalid_totp error arrives', async () => {
    const view = mount(LoginView, {
      props: { stepUp: { state: 'enabled', enabled: true, methods: ['totp'] } },
    })
    const pwInput = view.find('input[name="password"]')
    const totpInput = view.find('input[name="totp_code"]')
    await pwInput.setValue('my-password')
    await totpInput.setValue('123456')
    await view.find('form').trigger('submit')
    expect(view.emitted('submit')?.[0]).toEqual(['my-password', '123456'])

    await view.setProps({ error: 'TOTP 无效', errorCode: 'invalid_totp' })
    await flushPromises()
    expect((pwInput.element as HTMLInputElement).value).toBe('my-password')
    expect((totpInput.element as HTMLInputElement).value).toBe('')
    view.unmount()
  })

  it('shows warning banner when stepUp is unavailable', () => {
    const view = mount(LoginView, {
      props: { stepUp: { state: 'unavailable', enabled: false, methods: [] } },
    })
    expect(view.text()).toContain('qqtotp status')
    view.unmount()
  })
})

describe('StatusBar Sudo indicator', () => {
  it('shows unlock button when inactive and countdown + lock button when active', async () => {
    auth.applyStepUpStatus({ state: 'enabled', enabled: true, methods: ['totp'] })
    const bar = mount(StatusBar)
    expect(bar.text()).toContain('Sudo 未解锁')

    auth.applyAuthState({
      authenticated: true,
      step_up: { state: 'enabled', enabled: true, methods: ['totp'] },
      sudo: { active: true, expires_at: 9999999999, remaining_seconds: 5400, method: 'totp', ttl_seconds: 7200 },
    })
    await flushPromises()
    expect(bar.text()).toContain('Sudo · 剩余 01:30')
    expect(bar.find('button[aria-label="锁定 Sudo 权限"]').exists()).toBe(true)
    bar.unmount()
  })
})

describe('EnvironmentView Sudo mode', () => {
  it('hides repeated password input when TOTP step-up is enabled and saves without password', async () => {
    auth.applyStepUpStatus({ state: 'enabled', enabled: true, methods: ['totp'] })
    vi.spyOn(envApi, 'loadEnvironment').mockResolvedValue({
      enabled: true,
      restart_required: false,
      backend_available: true,
      reason: null,
      version: 'v1',
      consumers: {},
      variables: [{ name: 'TEST_API_KEY', assigned: true, mode: 'credential', warning: '' }],
    })
    vi.spyOn(envApi, 'previewEnvironment').mockResolvedValue({
      id: '', phase: 'preview', version: 'v1', changes: [], consumers: {},
    })
    const saveSpy = vi.spyOn(envApi, 'saveEnvironment').mockResolvedValue({
      id: 'op-1', phase: 'saved', version: 'v2', changes: [], consumers: {},
    })

    const view = mount(EnvironmentView)
    await flushPromises()
    await view.find('textarea[aria-label="TEST_API_KEY 新值"]').setValue('secret-v2')
    await view.findAll('button').find(b => b.text() === '预览修改')!.trigger('click')
    await flushPromises()

    expect(view.find('input[autocomplete="current-password"]').exists()).toBe(false)
    const confirmBtn = view.findAll('button').find(b => b.text() === '确认并保存')!
    expect(confirmBtn.attributes('disabled')).toBeUndefined()
    await confirmBtn.trigger('click')
    await flushPromises()

    expect(saveSpy).toHaveBeenCalledOnce()
    expect(saveSpy.mock.calls[0]?.[2]).toBeUndefined()
    view.unmount()
  })
})

describe('DiagSampleCard on-demand trace details and cache clearing', () => {
  it('loads raw HTTP trace bodies on demand and clears them when Sudo is revoked', async () => {
    vi.spyOn(diagApi, 'fetchProviders').mockResolvedValue({
      revision: 1,
      version: { saved_at: 1700000000, note: 'live' },
      providers: [{ id: 'p1', models: ['m1'], default_model: 'm1' }],
    })
    vi.spyOn(diagApi, 'runSampleRequest').mockResolvedValue({
      id: 'op-sample-1',
      kind: 'probe',
      target_revision: 1,
      status: 'succeeded',
      stage: 'done',
      created_at: 1700000000,
      error: null,
      result: {
        text: 'Hello!',
        model: 'm1',
        finish_reason: 'stop',
        input_tokens: 10,
        output_tokens: 5,
        thinking_blocks: [],
        duration_ms: 120,
        trace_calls: [{
          id: 1,
          call_id: 'call-1',
          agent_loop_id: 'loop-1',
          loop_sequence: 1,
          started_at: '2026-12-30T00:00:00Z',
          completed_at: '2026-12-30T00:00:01Z',
          provider_id: 'p1',
          protocol: 'openai',
          model: 'm1',
          stream: false,
          method: 'POST',
          url: 'https://api.example.com/v1/chat',
          request_bytes: 42,
          response_status: 200,
          response_bytes: 64,
          response_raw_bytes: 64,
          duration_ms: 120,
          state: 'success',
          error_type: null,
          error_message: null,
        } as never],
      },
    })
    const fetchOpSpy = vi.spyOn(diagApi, 'fetchDiagnosticOperation').mockResolvedValue({
      id: 'op-sample-1',
      kind: 'probe',
      target_revision: 1,
      status: 'succeeded',
      stage: 'done',
      created_at: 1700000000,
      error: null,
      result: {
        text: 'Hello!',
        model: 'm1',
        finish_reason: 'stop',
        input_tokens: 10,
        output_tokens: 5,
        thinking_blocks: [],
        duration_ms: 120,
        trace_calls: [{
          id: 1,
          call_id: 'call-1',
          agent_loop_id: 'loop-1',
          loop_sequence: 1,
          started_at: '2026-12-30T00:00:00Z',
          completed_at: '2026-12-30T00:00:01Z',
          provider_id: 'p1',
          protocol: 'openai',
          model: 'm1',
          stream: false,
          method: 'POST',
          url: 'https://api.example.com/v1/chat',
          request_bytes: 42,
          response_status: 200,
          response_bytes: 64,
          response_raw_bytes: 64,
          duration_ms: 120,
          state: 'success',
          error_type: null,
          error_message: null,
          request_headers: '{}',
          request_text: '{"secret":"raw-body"}',
          response_headers: '{}',
          response_text: '{"answer":"ok"}',
          response_raw_text: '',
        }],
      },
    })

    const card = mount(DiagSampleCard)
    await flushPromises()
    await card.findAll('button').find(b => b.text() === '发送一次请求')!.trigger('click')
    await flushPromises()

    expect(card.text()).toContain('加载完整 HTTP 报文')
    expect(card.text()).not.toContain('raw-body')

    await card.findAll('button').find(b => b.text() === '加载完整 HTTP 报文')!.trigger('click')
    await flushPromises()
    expect(fetchOpSpy).toHaveBeenCalledWith('op-sample-1', undefined, { includeTraceDetails: true })
    expect(card.text()).toContain('raw-body')

    auth.clearSensitiveCaches()
    await flushPromises()
    expect(card.text()).not.toContain('raw-body')
    expect(card.text()).toContain('加载完整 HTTP 报文')
    card.unmount()
  })

  it('renders DiagSampleCard raw trace bodies on first click after real 403 sudo_required replay', async () => {
    auth.applyStepUpStatus({ state: 'enabled', enabled: true, methods: ['totp'] })
    sudoCtrl.attachSudoHandlers()
    vi.spyOn(diagApi, 'fetchProviders').mockResolvedValue({
      revision: 1,
      version: { saved_at: 1700000000, note: 'live' },
      providers: [{ id: 'p1', models: ['m1'], default_model: 'm1' }],
    })
    vi.spyOn(diagApi, 'runSampleRequest').mockResolvedValue({
      id: 'op-sample-2',
      kind: 'probe',
      target_revision: 1,
      status: 'succeeded',
      stage: 'done',
      created_at: 1700000000,
      error: null,
      result: {
        text: 'Hi!',
        model: 'm1',
        finish_reason: 'stop',
        input_tokens: 4,
        output_tokens: 2,
        thinking_blocks: [],
        duration_ms: 80,
        trace_calls: [{
          id: 1,
          call_id: 'call-2',
          agent_loop_id: 'loop-2',
          loop_sequence: 1,
          started_at: '2026-12-30T00:00:00Z',
          completed_at: '2026-12-30T00:00:01Z',
          provider_id: 'p1',
          protocol: 'openai',
          model: 'm1',
          stream: false,
          method: 'POST',
          url: 'https://api.example.com/v1/chat',
          request_bytes: 20,
          response_status: 200,
          response_bytes: 30,
          response_raw_bytes: 30,
          duration_ms: 80,
          state: 'success',
          error_type: null,
          error_message: null,
        } as never],
      },
    })

    let opDetailCalls = 0
    fetchMock.mockImplementation(async (input) => {
      const url = String(input)
      if (url.includes('/api/llm-configuration/operations/op-sample-2?include_trace_details=true')) {
        opDetailCalls += 1
        if (opDetailCalls === 1) {
          return fakeResponse(403, {
            code: 'sudo_required',
            message: 'Sudo required',
            step_up: { state: 'enabled', enabled: true, methods: ['totp'] },
          })
        }
        return fakeResponse(200, {
          id: 'op-sample-2',
          kind: 'probe',
          target_revision: 1,
          status: 'succeeded',
          stage: 'done',
          created_at: 1700000000,
          error: null,
          result: {
            text: 'Hi!',
            model: 'm1',
            finish_reason: 'stop',
            input_tokens: 4,
            output_tokens: 2,
            thinking_blocks: [],
            duration_ms: 80,
            trace_calls: [{
              id: 1,
              call_id: 'call-2',
              agent_loop_id: 'loop-2',
              loop_sequence: 1,
              started_at: '2026-12-30T00:00:00Z',
              completed_at: '2026-12-30T00:00:01Z',
              provider_id: 'p1',
              protocol: 'openai',
              model: 'm1',
              stream: false,
              method: 'POST',
              url: 'https://api.example.com/v1/chat',
              request_bytes: 20,
              response_status: 200,
              response_bytes: 30,
              response_raw_bytes: 30,
              duration_ms: 80,
              state: 'success',
              error_type: null,
              error_message: null,
              request_headers: '{}',
              request_text: '{"first_click":"replayed-ok"}',
              response_headers: '{}',
              response_text: '{"reply":"yes"}',
              response_raw_text: '',
            }],
          },
        })
      }
      if (url.endsWith('/api/auth/sudo')) {
        return fakeResponse(200, {
          ok: true,
          authenticated: true,
          step_up: { state: 'enabled', enabled: true, methods: ['totp'] },
          sudo: { active: true, expires_at: '2026-12-30T10:00:00+00:00', remaining_seconds: 7200, method: 'totp', ttl_seconds: 7200 },
        })
      }
      return fakeResponse(200, {})
    })

    const card = mount(DiagSampleCard)
    await flushPromises()
    await card.findAll('button').find(b => b.text() === '发送一次请求')!.trigger('click')
    await flushPromises()

    await card.findAll('button').find(b => b.text() === '加载完整 HTTP 报文')!.trigger('click')
    await flushPromises()
    expect(sudoCtrl.sudoModalOpen.value).toBe(true)

    expect(await sudoCtrl.submitSudoCode('123456')).toBe(true)
    await flushPromises()
    expect(opDetailCalls).toBe(2)
    expect(card.text()).toContain('replayed-ok')
    card.unmount()
  })
})

describe('LogsTraceView first-click Sudo replay and cache clearing', () => {
  it('renders trace detail on first click after 403 sudo_required replay even after prior sudo rotation', async () => {
    class FakeEventSource {
      onopen: (() => void) | null = null
      onerror: (() => void) | null = null
      onmessage: ((e: MessageEvent) => void) | null = null
      addEventListener() {}
      close() {}
    }
    vi.stubGlobal('EventSource', FakeEventSource)

    auth.applyAuthState({
      authenticated: true,
      step_up: { state: 'enabled', enabled: true, methods: ['totp'] },
      sudo: { active: true, expires_at: '2026-12-30T10:00:00+00:00', remaining_seconds: 3600, method: 'totp', ttl_seconds: 7200 },
    })
    sudoCtrl.attachSudoHandlers()

    let detailFetches = 0
    fetchMock.mockImplementation(async (input) => {
      const url = String(input)
      if (url.includes('/api/diagnostics/trace-status')) {
        return fakeResponse(200, { active: true, flag_file: '/tmp/flag', entry_count: 1, latest_event_id: 1, storage_bytes: 100 })
      }
      if (url.includes('/api/logs/trace/calls?')) {
        return fakeResponse(200, {
          calls: [{
            id: 1,
            call_id: 'call-trace-1',
            agent_loop_id: 'loop-1',
            loop_sequence: 1,
            started_at: '2026-12-30T00:00:00Z',
            completed_at: '2026-12-30T00:00:01Z',
            provider_id: 'openai',
            protocol: 'openai',
            model: 'gpt-4',
            stream: false,
            method: 'POST',
            url: 'https://api.example.com/v1/chat',
            request_bytes: 12,
            response_status: 200,
            response_bytes: 12,
            response_raw_bytes: 12,
            duration_ms: 42,
            state: 'success',
            error_type: null,
            error_message: null,
          }],
          next_before_id: null,
        })
      }
      if (url.includes('/api/logs/trace/calls/call-trace-1')) {
        detailFetches += 1
        if (detailFetches === 1) {
          return fakeResponse(403, { code: 'sudo_required', message: 'Sudo required' })
        }
        return fakeResponse(200, {
          id: 1,
          call_id: 'call-trace-1',
          agent_loop_id: 'loop-1',
          loop_sequence: 1,
          started_at: '2026-12-30T00:00:00Z',
          completed_at: '2026-12-30T00:00:01Z',
          provider_id: 'openai',
          protocol: 'openai',
          model: 'gpt-4',
          stream: false,
          method: 'POST',
          url: 'https://api.example.com/v1/chat',
          request_bytes: 12,
          response_status: 200,
          response_bytes: 12,
          response_raw_bytes: 12,
          duration_ms: 42,
          state: 'success',
          error_type: null,
          error_message: null,
          request_headers: '{}',
          request_text: '{"trace_payload":"visible-after-sudo"}',
          response_headers: '{}',
          response_text: '{"ok":true}',
          response_raw_text: '',
        })
      }
      if (url.endsWith('/api/auth/sudo')) {
        return fakeResponse(200, {
          ok: true,
          authenticated: true,
          step_up: { state: 'enabled', enabled: true, methods: ['totp'] },
          sudo: { active: true, expires_at: '2026-12-30T11:00:00+00:00', remaining_seconds: 7200, method: 'totp', ttl_seconds: 7200 },
        })
      }
      return fakeResponse(200, {})
    })

    const view = mount(LogsTraceView)
    await flushPromises()
    await view.find('button.call-row').trigger('click')
    await flushPromises()

    expect(sudoCtrl.sudoModalOpen.value).toBe(true)
    expect(await sudoCtrl.submitSudoCode('654321')).toBe(true)
    await flushPromises()

    expect(detailFetches).toBe(2)
    expect(view.text()).toContain('visible-after-sudo')

    auth.clearSensitiveCaches('revoked')
    await flushPromises()
    expect(view.text()).not.toContain('visible-after-sudo')
    view.unmount()
  })

  it('replays a late pre-elevation 403 without wiping newly granted Sudo or reopening modal', async () => {
    auth.applyStepUpStatus({ state: 'enabled', enabled: true, methods: ['totp'] })
    sudoCtrl.attachSudoHandlers()

    let releaseLate403!: (res: Response) => void
    let lateCalls = 0
    fetchMock.mockImplementation(async (input) => {
      const url = String(input)
      if (url.endsWith('/api/late')) {
        lateCalls += 1
        if (lateCalls === 1) {
          return new Promise<Response>((resolve) => { releaseLate403 = resolve })
        }
        return fakeResponse(200, { ok: 'replayed-without-reprompt' })
      }
      if (url.endsWith('/api/auth/sudo')) {
        return fakeResponse(200, {
          ok: true,
          authenticated: true,
          step_up: { state: 'enabled', enabled: true, methods: ['totp'] },
          sudo: { active: true, expires_at: '2026-12-30T11:00:00+00:00', remaining_seconds: 7200, method: 'totp', ttl_seconds: 7200 },
        })
      }
      return fakeResponse(200, {})
    })

    const lateReq = request<{ ok: string }>('/api/late')
    const modalPromise = sudoCtrl.openSudoModal()
    expect(await sudoCtrl.submitSudoCode('123456')).toBe(true)
    expect(await modalPromise).toBe(true)
    expect(auth.sudo.value.active).toBe(true)

    releaseLate403(fakeResponse(403, { code: 'sudo_required', message: 'Sudo required' }))
    const res = await lateReq
    expect(res).toEqual({ ok: 'replayed-without-reprompt' })
    expect(auth.sudo.value.active).toBe(true)
    expect(sudoCtrl.sudoModalOpen.value).toBe(false)
  })
})

describe('Aggregation hardening regressions (B7, B8, S3, S4, S5, S13, S15)', () => {
  it('B7: delayed 403 from a previous session never replays under a new elevated login', async () => {
    auth.applyStepUpStatus({ state: 'enabled', enabled: true, methods: ['totp'] })
    sudoCtrl.attachSudoHandlers()

    let releaseOld403!: (res: Response) => void
    let clearCalls = 0
    fetchMock.mockImplementation(async (input) => {
      const url = String(input)
      if (url.endsWith('/api/diagnostics/trace/clear')) {
        clearCalls += 1
        return new Promise<Response>((resolve) => { releaseOld403 = resolve })
      }
      if (url.endsWith('/api/auth/logout')) return fakeResponse(200, { ok: true })
      if (url.endsWith('/api/auth/options')) {
        return fakeResponse(200, { step_up: { state: 'enabled', enabled: true, methods: ['totp'] } })
      }
      if (url.endsWith('/api/auth/login')) {
        return fakeResponse(200, {
          ok: true,
          authenticated: true,
          step_up: { state: 'enabled', enabled: true, methods: ['totp'] },
          sudo: { active: true, expires_at: '2026-12-30T12:00:00+00:00', remaining_seconds: 7200, method: 'totp', ttl_seconds: 7200 },
        })
      }
      return fakeResponse(200, {})
    })

    const oldReq = request('/api/diagnostics/trace/clear', { method: 'POST' })
    await auth.handleLogout()
    await auth.handleLogin('pw', '123456')
    expect(auth.authenticated.value).toBe(true)
    expect(auth.sudo.value.active).toBe(true)

    releaseOld403(fakeResponse(403, { code: 'sudo_required', message: 'Sudo required' }))
    const err = await oldReq.catch((e: unknown) => e) as { status: number }
    expect(err.status).toBe(403)
    expect(clearCalls).toBe(1)
  })

  it('B8: pending sensitive trace detail 200 is rejected after authorization loss and modal cancel', async () => {
    auth.applyAuthState({
      authenticated: true,
      step_up: { state: 'enabled', enabled: true, methods: ['totp'] },
      sudo: { active: true, expires_at: '2026-12-30T12:00:00+00:00', remaining_seconds: 7200, method: 'totp', ttl_seconds: 7200 },
    })
    sudoCtrl.attachSudoHandlers()

    let releasePending200!: (res: Response) => void
    fetchMock.mockImplementationOnce(() => new Promise<Response>((resolve) => { releasePending200 = resolve }))

    const pendingDetail = fetchTraceCall('call-b8')
    auth.markSudoInactive()
    sudoCtrl.cancelSudoModal()

    releasePending200(fakeResponse(200, { call_id: 'call-b8', request_text: '{"secret":"must-not-show"}' }))
    const err = await pendingDetail.catch((e: unknown) => e) as { status: number; code?: string }
    expect(err.status).toBe(403)
    expect(err.code).toBe('sudo_authorization_invalidated')
    expect(sudoCtrl.sudoModalOpen.value).toBe(false)
  })

  it('S3: stale /auth/me refresh cannot overwrite a newer Sudo grant or manual lock', async () => {
    let releaseStaleMe!: (res: Response) => void
    fetchMock.mockImplementation(async (input) => {
      const url = String(input)
      if (url.endsWith('/api/auth/me')) {
        return new Promise<Response>((resolve) => { releaseStaleMe = resolve })
      }
      if (url.endsWith('/api/auth/sudo/revoke')) {
        return fakeResponse(200, {
          ok: true,
          authenticated: true,
          step_up: { state: 'enabled', enabled: true, methods: ['totp'] },
          sudo: { active: false, expires_at: null, remaining_seconds: 0, method: null, ttl_seconds: 7200 },
        })
      }
      return fakeResponse(200, {})
    })

    auth.applyAuthState({
      authenticated: true,
      step_up: { state: 'enabled', enabled: true, methods: ['totp'] },
      sudo: { active: true, expires_at: '2026-12-30T12:00:00+00:00', remaining_seconds: 3600, method: 'totp', ttl_seconds: 7200 },
    })
    const staleRefresh = auth.refreshAuthState({ force: true })
    await auth.handleRevokeSudo()
    expect(auth.sudo.value.active).toBe(false)

    releaseStaleMe(fakeResponse(200, {
      authenticated: true,
      step_up: { state: 'enabled', enabled: true, methods: ['totp'] },
      sudo: { active: true, expires_at: '2026-12-30T12:00:00+00:00', remaining_seconds: 3500, method: 'totp', ttl_seconds: 7200 },
    }))
    await staleRefresh
    expect(auth.sudo.value.active).toBe(false)
  })

  it('S4: 401 on /auth/options never triggers global unauthorized logout loop', async () => {
    const onUnauthorized = vi.fn()
    setUnauthorizedHandler(onUnauthorized)
    fetchMock.mockResolvedValue(fakeResponse(401, { detail: 'proxy auth' }))

    await authApi.getAuthOptions().catch(() => {})
    expect(onUnauthorized).not.toHaveBeenCalled()
    expect(fetchMock).toHaveBeenCalledOnce()
  })

  it('S5: second 403 sudo_required on replay clears sudo badge and sensitive caches', async () => {
    auth.applyStepUpStatus({ state: 'enabled', enabled: true, methods: ['totp'] })
    sudoCtrl.attachSudoHandlers()
    const onClear = vi.fn()
    const unsub = auth.onSensitiveCacheClear(onClear)

    fetchMock.mockImplementation(async (input) => {
      const url = String(input)
      if (url.endsWith('/api/auth/sudo')) {
        return fakeResponse(200, {
          ok: true,
          authenticated: true,
          step_up: { state: 'enabled', enabled: true, methods: ['totp'] },
          sudo: { active: true, expires_at: '2026-12-30T12:00:00+00:00', remaining_seconds: 7200, method: 'totp', ttl_seconds: 7200 },
        })
      }
      return fakeResponse(403, { code: 'sudo_required', message: 'Rotated' })
    })

    const req = request('/api/logs/trace/calls/c1')
    await flushPromises()
    expect(await sudoCtrl.submitSudoCode('123456')).toBe(true)
    const err = await req.catch((e: unknown) => e) as { status: number }
    unsub()
    expect(err.status).toBe(403)
    expect(auth.sudo.value.active).toBe(false)
    expect(onClear).toHaveBeenCalledWith('revoked')
  })

  it('S15: requestBlob replays once after Sudo elevation and returns binary Blob', async () => {
    auth.applyStepUpStatus({ state: 'enabled', enabled: true, methods: ['totp'] })
    sudoCtrl.attachSudoHandlers()
    let blobCalls = 0
    fetchMock.mockImplementation(async (input) => {
      const url = String(input)
      if (url.includes('/api/logs/trace/blobs/')) {
        blobCalls += 1
        if (blobCalls === 1) {
          return fakeResponse(403, { code: 'sudo_required', message: 'Sudo required' })
        }
        return {
          status: 200,
          ok: true,
          statusText: 'OK',
          headers: new Headers({ 'content-type': 'image/png' }),
          blob: async () => new Blob([new Uint8Array([1, 2, 3])], { type: 'image/png' }),
        } as unknown as Response
      }
      if (url.endsWith('/api/auth/sudo')) {
        return fakeResponse(200, {
          ok: true,
          authenticated: true,
          step_up: { state: 'enabled', enabled: true, methods: ['totp'] },
          sudo: { active: true, expires_at: '2026-12-30T12:00:00+00:00', remaining_seconds: 7200, method: 'totp', ttl_seconds: 7200 },
        })
      }
      return fakeResponse(200, {})
    })

    const blobPromise = requestBlob('/api/logs/trace/blobs/' + 'a'.repeat(64), { requireSensitiveAuth: true })
    await flushPromises()
    expect(await sudoCtrl.submitSudoCode('123456')).toBe(true)
    const result = await blobPromise
    expect(blobCalls).toBe(2)
    expect(result.contentType).toBe('image/png')
    expect(result.blob.size).toBe(3)
  })

  it('R2-B4: cross-tab session_ref replacement blocks delayed 403 mutation replay under new session', async () => {
    auth.applyAuthState({
      authenticated: true,
      session_ref: 'session-ref-aaaaaaaaaaaa',
      step_up: { state: 'enabled', enabled: true, methods: ['totp'] },
      sudo: { active: false, expires_at: null, remaining_seconds: 0, method: null, ttl_seconds: 7200 },
    })
    sudoCtrl.attachSudoHandlers()

    let releaseSessionA403!: (res: Response) => void
    let deleteAttempts = 0
    fetchMock.mockImplementation(async (input) => {
      const url = String(input)
      if (url.endsWith('/api/skills/danger')) {
        deleteAttempts += 1
        return new Promise<Response>((resolve) => { releaseSessionA403 = resolve })
      }
      if (url.endsWith('/api/auth/me')) {
        // Tab 2 replaced the shared browser cookie with Session B (already elevated)
        return fakeResponse(200, {
          authenticated: true,
          session_ref: 'session-ref-bbbbbbbbbbbb',
          step_up: { state: 'enabled', enabled: true, methods: ['totp'] },
          sudo: { active: true, expires_at: '2026-12-30T12:00:00+00:00', remaining_seconds: 7200, method: 'totp', ttl_seconds: 7200 },
        })
      }
      return fakeResponse(200, {})
    })

    const onClear = vi.fn()
    const unsub = auth.onSensitiveCacheClear(onClear)

    // Session A issues a destructive request before Tab 2 swaps the cookie
    const reqA = request('/api/skills/danger', { method: 'DELETE' })
    // Focus refresh imports Session B's session_ref + active Sudo grant
    await auth.refreshAuthState({ force: true })
    expect(auth.getActiveSessionRef()).toBe('session-ref-bbbbbbbbbbbb')
    expect(auth.sudo.value.active).toBe(true)
    expect(onClear).toHaveBeenCalledWith('revoked')

    // Session A's delayed 403 arrives; must NOT auto-replay under Session B or open modal
    releaseSessionA403(fakeResponse(403, { code: 'sudo_required', message: 'Sudo required' }))
    const err = await reqA.catch((e: unknown) => e) as { status: number }
    unsub()
    expect(err.status).toBe(403)
    expect(deleteAttempts).toBe(1)
    expect(sudoCtrl.sudoModalOpen.value).toBe(false)
  })

  it('R2-B4: cross-tab storage event cancels open SudoModal and blocks replay', async () => {
    auth.attachUnauthorizedHandler()
    sudoCtrl.attachSudoHandlers()
    auth.applyAuthState({
      authenticated: true,
      session_ref: 'session-ref-tab1aaaaaaaa',
      step_up: { state: 'enabled', enabled: true, methods: ['totp'] },
      sudo: { active: false, expires_at: null, remaining_seconds: 0, method: null, ttl_seconds: 7200 },
    })

    const modalPromise = sudoCtrl.openSudoModal()
    expect(sudoCtrl.sudoModalOpen.value).toBe(true)

    window.dispatchEvent(new StorageEvent('storage', {
      key: 'quickquip_web_auth_sync_v1',
      newValue: JSON.stringify({
        event: 'login',
        sessionRef: 'session-ref-tab2bbbbbbbb',
        ts: Date.now(),
        nonce: 'n1',
      }),
    }))

    expect(await modalPromise).toBe(false)
    expect(sudoCtrl.sudoModalOpen.value).toBe(false)
    expect(auth.getActiveSessionRef()).toBe('session-ref-tab2bbbbbbbb')
  })

  it('R2-B4: cross-tab login storage event during in-flight login never wedges authBusy', async () => {
    auth.authenticated.value = false
    auth.resetActiveSessionRef()
    auth.attachUnauthorizedHandler()

    let releaseTab1Login!: (res: Response) => void
    fetchMock.mockImplementation(async (input) => {
      const url = String(input)
      if (url.endsWith('/api/auth/login')) {
        return new Promise<Response>((resolve) => { releaseTab1Login = resolve })
      }
      if (url.endsWith('/api/auth/me')) {
        return fakeResponse(200, {
          authenticated: true,
          session_ref: 'session-ref-tab2cccccccc',
          step_up: { state: 'enabled', enabled: true, methods: ['totp'] },
          sudo: { active: false, expires_at: null, remaining_seconds: 0, method: null, ttl_seconds: 7200 },
        })
      }
      return fakeResponse(200, { step_up: { state: 'enabled', enabled: true, methods: ['totp'] } })
    })

    const loginPromise = auth.handleLogin('pw')
    expect(auth.authBusy.value).toBe(true)

    window.dispatchEvent(new StorageEvent('storage', {
      key: 'quickquip_web_auth_sync_v1',
      newValue: JSON.stringify({
        event: 'login',
        sessionRef: 'session-ref-tab2cccccccc',
        ts: Date.now(),
        nonce: 'n2',
      }),
    }))

    expect(auth.authBusy.value).toBe(false)
    releaseTab1Login(fakeResponse(200, {
      ok: true,
      authenticated: true,
      session_ref: 'session-ref-tab1dddddddd',
      step_up: { state: 'enabled', enabled: true, methods: ['totp'] },
      sudo: { active: false, expires_at: null, remaining_seconds: 0, method: null, ttl_seconds: 7200 },
    }))
    await loginPromise
    await flushPromises()
    expect(auth.authBusy.value).toBe(false)
    expect(auth.authenticated.value).toBe(true)
    expect(auth.getActiveSessionRef()).toBe('session-ref-tab2cccccccc')
  })

  it('R2-S5: anonymous startup preserves enabled TOTP options regardless of /auth/me vs /auth/options order', async () => {
    auth.attachUnauthorizedHandler()

    // Order 1: /auth/me 401 arrives BEFORE first /auth/options completes
    let resolveFirstOptions!: (res: Response) => void
    let optionsCalls = 0
    fetchMock.mockImplementation(async (input) => {
      const url = String(input)
      if (url.endsWith('/api/auth/me')) {
        return fakeResponse(401, { code: 'unauthorized', detail: 'admin login required' })
      }
      if (url.endsWith('/api/auth/options')) {
        optionsCalls += 1
        if (optionsCalls === 1) {
          return new Promise<Response>((resolve) => { resolveFirstOptions = resolve })
        }
        return fakeResponse(200, {
          step_up: { state: 'enabled', enabled: true, methods: ['totp'] },
        })
      }
      return fakeResponse(200, {})
    })

    const initP = auth.initializeAuth()
    await flushPromises()
    resolveFirstOptions(fakeResponse(200, {
      step_up: { state: 'enabled', enabled: true, methods: ['totp'] },
    }))
    await initP
    expect(auth.authenticated.value).toBe(false)
    expect(auth.stepUp.value.state).toBe('enabled')
    expect(auth.stepUp.value.enabled).toBe(true)

    // Order 2: /auth/options completes BEFORE /auth/me 401 arrives
    auth.applyStepUpStatus({ state: 'uninitialized', enabled: false, methods: [] })
    let resolveMe401!: (res: Response) => void
    fetchMock.mockImplementation(async (input) => {
      const url = String(input)
      if (url.endsWith('/api/auth/options')) {
        return fakeResponse(200, {
          step_up: { state: 'enabled', enabled: true, methods: ['totp'] },
        })
      }
      if (url.endsWith('/api/auth/me')) {
        return new Promise<Response>((resolve) => { resolveMe401 = resolve })
      }
      return fakeResponse(200, {})
    })
    const initP2 = auth.initializeAuth()
    await flushPromises()
    resolveMe401(fakeResponse(401, { code: 'unauthorized', detail: 'admin login required' }))
    await initP2
    expect(auth.authenticated.value).toBe(false)
    expect(auth.stepUp.value.state).toBe('enabled')
  })

  it('R2-S6: overlapping /auth/me refreshes and delayed 503 cannot overwrite newer state', async () => {
    auth.applyAuthState({
      authenticated: true,
      session_ref: 'session-ref-s6aaaaaaaaaa',
      step_up: { state: 'enabled', enabled: true, methods: ['totp'] },
      sudo: { active: true, expires_at: '2026-12-30T12:00:00+00:00', remaining_seconds: 3600, method: 'totp', ttl_seconds: 7200 },
    })
    sudoCtrl.attachSudoHandlers()

    let resolveOlderMe!: (res: Response) => void
    let meCalls = 0
    let releaseOld503!: (res: Response) => void
    fetchMock.mockImplementation(async (input) => {
      const url = String(input)
      if (url.endsWith('/api/auth/me')) {
        meCalls += 1
        if (meCalls === 1) {
          return new Promise<Response>((resolve) => { resolveOlderMe = resolve })
        }
        return fakeResponse(200, {
          authenticated: true,
          session_ref: 'session-ref-s6aaaaaaaaaa',
          step_up: { state: 'enabled', enabled: true, methods: ['totp'] },
          sudo: { active: false, expires_at: null, remaining_seconds: 0, method: null, ttl_seconds: 7200 },
        })
      }
      if (url.endsWith('/api/slow-503')) {
        return new Promise<Response>((resolve) => { releaseOld503 = resolve })
      }
      if (url.endsWith('/api/auth/logout')) {
        return fakeResponse(200, { ok: true })
      }
      if (url.endsWith('/api/auth/login')) {
        return fakeResponse(200, {
          ok: true,
          authenticated: true,
          session_ref: 'session-ref-s6bbbbbbbbbb',
          step_up: { state: 'enabled', enabled: true, methods: ['totp'] },
          sudo: { active: true, expires_at: '2026-12-30T12:00:00+00:00', remaining_seconds: 7200, method: 'totp', ttl_seconds: 7200 },
        })
      }
      return fakeResponse(200, { step_up: { state: 'enabled', enabled: true, methods: ['totp'] } })
    })

    // Overlapping refreshes: newer refresh (inactive) finishes before older refresh (active)
    const olderRefresh = auth.refreshAuthState({ force: true })
    const newerRefresh = auth.refreshAuthState({ force: true })
    await newerRefresh
    expect(auth.sudo.value.active).toBe(false)
    resolveOlderMe(fakeResponse(200, {
      authenticated: true,
      session_ref: 'session-ref-s6aaaaaaaaaa',
      step_up: { state: 'enabled', enabled: true, methods: ['totp'] },
      sudo: { active: true, expires_at: '2026-12-30T12:00:00+00:00', remaining_seconds: 3500, method: 'totp', ttl_seconds: 7200 },
    }))
    await olderRefresh
    expect(auth.sudo.value.active).toBe(false)

    // Delayed 503 from old session cannot clear newly logged-in session's sudo state
    const slow503 = request('/api/slow-503')
    await auth.handleLogout()
    await auth.handleLogin('pw', '123456')
    expect(auth.sudo.value.active).toBe(true)
    expect(auth.stepUp.value.state).toBe('enabled')

    releaseOld503(fakeResponse(503, {
      code: 'step_up_unavailable',
      detail: 'stale error',
      step_up: { state: 'unavailable', enabled: false, methods: [] },
    }))
    await slow503.catch(() => {})
    expect(auth.sudo.value.active).toBe(true)
    expect(auth.stepUp.value.state).toBe('enabled')
  })

  it('R3-S3: transient 503 during sudo revoke keeps countdown active, blocks stale sensitive 2xx, and reconciles', async () => {
    auth.applyAuthState({
      authenticated: true,
      session_ref: 'session-ref-s3aaaaaaaaaa',
      step_up: { state: 'enabled', enabled: true, methods: ['totp'] },
      sudo: { active: true, expires_at: '2026-12-30T12:00:00+00:00', remaining_seconds: 3600, method: 'totp', ttl_seconds: 7200 },
    })
    sudoCtrl.attachSudoHandlers()

    let releasePendingDetail!: (res: Response) => void
    let meCalls = 0
    fetchMock.mockImplementation(async (input) => {
      const url = String(input)
      if (url.includes('/api/logs/trace/calls/c-s3')) {
        return new Promise<Response>((resolve) => { releasePendingDetail = resolve })
      }
      if (url.endsWith('/api/auth/sudo/revoke')) {
        return fakeResponse(503, {
          code: 'step_up_unavailable',
          detail: 'Session store temporarily unavailable; please retry',
        })
      }
      if (url.endsWith('/api/auth/me')) {
        meCalls += 1
        return fakeResponse(200, {
          authenticated: true,
          session_ref: 'session-ref-s3aaaaaaaaaa',
          step_up: { state: 'enabled', enabled: true, methods: ['totp'] },
          sudo: { active: true, expires_at: '2026-12-30T12:00:00+00:00', remaining_seconds: 3590, method: 'totp', ttl_seconds: 7200 },
        })
      }
      return fakeResponse(200, {})
    })

    const pendingDetail = fetchTraceCall('c-s3')
    await auth.handleRevokeSudo()
    await flushPromises()

    // Local Sudo countdown & stepUp stay intact (not turned into unavailable) and /auth/me reconciled
    expect(auth.sudo.value.active).toBe(true)
    expect(auth.stepUp.value.state).toBe('enabled')
    expect(meCalls).toBeGreaterThanOrEqual(1)

    // In-flight sensitive 2xx response from before transient failure is rejected
    releasePendingDetail(fakeResponse(200, { call_id: 'c-s3', request_text: 'secret' }))
    const err = await pendingDetail.catch((e: unknown) => e) as { status: number; code?: string }
    expect(err.status).toBe(403)
    expect(err.code).toBe('sudo_authorization_invalidated')

    // Transient 503 when sudo.active is false or during submitSudoCode keeps stepUp enabled
    auth.markSudoInactive()
    fetchMock.mockImplementation(async (input) => {
      const url = String(input)
      if (url.endsWith('/api/auth/sudo')) {
        return fakeResponse(503, {
          code: 'step_up_unavailable',
          detail: 'Authentication storage temporarily busy, please retry',
          step_up: { state: 'enabled', enabled: true, methods: ['totp'] },
        })
      }
      if (url.endsWith('/api/auth/me')) {
        return fakeResponse(200, {
          authenticated: true,
          session_ref: 'session-ref-s3aaaaaaaaaa',
          step_up: { state: 'enabled', enabled: true, methods: ['totp'] },
          sudo: { active: false, expires_at: null, remaining_seconds: 0, method: null, ttl_seconds: 7200 },
        })
      }
      return fakeResponse(503, {
        code: 'step_up_unavailable',
        detail: 'Session store temporarily unavailable; please retry',
      })
    })
    await request('/api/any-protected').catch(() => {})
    await flushPromises()
    expect(auth.stepUp.value.state).toBe('enabled')

    const modalP = sudoCtrl.openSudoModal()
    expect(await sudoCtrl.submitSudoCode('123456')).toBe(false)
    expect(auth.stepUp.value.state).toBe('enabled')
    expect(sudoCtrl.sudoModalOpen.value).toBe(true)
    expect(sudoCtrl.sudoModalError.value).toContain('busy')
    sudoCtrl.cancelSudoModal()
    expect(await modalP).toBe(false)
  })

  it('R3-S4: cross-tab sudo_revoked cancels open modal and discards delayed elevation response', async () => {
    auth.attachUnauthorizedHandler()
    sudoCtrl.attachSudoHandlers()
    auth.applyAuthState({
      authenticated: true,
      session_ref: 'session-ref-s4aaaaaaaaaa',
      step_up: { state: 'enabled', enabled: true, methods: ['totp'] },
      sudo: { active: false, expires_at: null, remaining_seconds: 0, method: null, ttl_seconds: 7200 },
    })

    let releaseDelayedElevate!: (res: Response) => void
    fetchMock.mockImplementation(async (input) => {
      const url = String(input)
      if (url.endsWith('/api/auth/sudo')) {
        return new Promise<Response>((resolve) => { releaseDelayedElevate = resolve })
      }
      if (url.endsWith('/api/auth/me')) {
        return fakeResponse(200, {
          authenticated: true,
          session_ref: 'session-ref-s4aaaaaaaaaa',
          step_up: { state: 'enabled', enabled: true, methods: ['totp'] },
          sudo: { active: false, expires_at: null, remaining_seconds: 0, method: null, ttl_seconds: 7200 },
        })
      }
      return fakeResponse(200, {})
    })

    const modalPromise = sudoCtrl.openSudoModal()
    const submitPromise = sudoCtrl.submitSudoCode('123456')

    // Tab 2 revokes Sudo before Tab 1's elevateSudo HTTP response returns
    window.dispatchEvent(new StorageEvent('storage', {
      key: 'quickquip_web_auth_sync_v1',
      newValue: JSON.stringify({
        event: 'sudo_revoked',
        sessionRef: 'session-ref-s4aaaaaaaaaa',
        ts: Date.now(),
        nonce: 'rev1',
      }),
    }))

    expect(await modalPromise).toBe(false)
    expect(sudoCtrl.sudoModalOpen.value).toBe(false)

    // Delayed elevation response arrives: must NOT restore active Sudo badge
    releaseDelayedElevate(fakeResponse(200, {
      ok: true,
      authenticated: true,
      session_ref: 'session-ref-s4aaaaaaaaaa',
      step_up: { state: 'enabled', enabled: true, methods: ['totp'] },
      sudo: { active: true, expires_at: '2026-12-30T12:00:00+00:00', remaining_seconds: 7200, method: 'totp', ttl_seconds: 7200 },
    }))
    expect(await submitPromise).toBe(false)
    await flushPromises()
    expect(auth.sudo.value.active).toBe(false)
  })

  it('R3-S5: old SSE EventSource session_expired cannot log out a replacement session', async () => {
    auth.attachUnauthorizedHandler()
    auth.applyAuthState({
      authenticated: true,
      session_ref: 'session-ref-s5aaaaaaaaaa',
      step_up: { state: 'uninitialized', enabled: false, methods: [] },
      sudo: { active: false, expires_at: null, remaining_seconds: 0, method: null, ttl_seconds: 7200 },
    })

    class FakeEventSource {
      static instances: FakeEventSource[] = []
      url: string
      closed = false
      onopen: (() => void) | null = null
      onerror: (() => void) | null = null
      onmessage: ((ev: MessageEvent) => void) | null = null
      private listeners = new Map<string, Array<(ev: MessageEvent) => void>>()

      constructor(url: string) {
        this.url = url
        FakeEventSource.instances.push(this)
      }

      addEventListener(type: string, fn: (ev: MessageEvent) => void) {
        const list = this.listeners.get(type) || []
        list.push(fn)
        this.listeners.set(type, list)
      }

      emit(type: string, data = '') {
        for (const fn of this.listeners.get(type) || []) {
          fn({ data } as MessageEvent)
        }
      }

      close() {
        this.closed = true
      }
    }

    vi.stubGlobal('EventSource', FakeEventSource)
    fetchMock.mockResolvedValue(fakeResponse(200, {
      calls: [],
      next_before_id: null,
      total_count: 0,
      storage_bytes: 0,
      active: false,
      flag_file: '',
      current_file: 'quickquip.log',
      files: [],
    }))

    const traceWrapper = mount(LogsTraceView)
    const liveWrapper = mount(LogsLiveView)
    await flushPromises()

    expect(FakeEventSource.instances.length).toBeGreaterThanOrEqual(2)
    const oldSources = [...FakeEventSource.instances]

    // Adopt replacement session B (simulating cross-tab login)
    auth.applyAuthState({
      authenticated: true,
      session_ref: 'session-ref-s5bbbbbbbbbb',
      step_up: { state: 'uninitialized', enabled: false, methods: [] },
      sudo: { active: false, expires_at: null, remaining_seconds: 0, method: null, ttl_seconds: 7200 },
    })
    await flushPromises()

    // Old EventSources were closed and new ones connected
    for (const src of oldSources) {
      expect(src.closed).toBe(true)
    }
    expect(FakeEventSource.instances.length).toBeGreaterThan(oldSources.length)

    // Firing session_expired on the obsolete EventSources must NOT log out Session B
    for (const src of oldSources) {
      src.emit('session_expired')
    }
    expect(auth.authenticated.value).toBe(true)
    expect(auth.getActiveSessionRef()).toBe('session-ref-s5bbbbbbbbbb')

    traceWrapper.unmount()
    liveWrapper.unmount()
  })

  it('R4-B1: persistent 503 on /auth/me never triggers recursive unbounded refresh loop', async () => {
    auth.applyAuthState({
      authenticated: true,
      session_ref: 'session-ref-r4b1aaaaaaaa',
      step_up: { state: 'uninitialized', enabled: false, methods: [] },
      sudo: { active: false, expires_at: null, remaining_seconds: 0, method: null, ttl_seconds: 7200 },
    })
    sudoCtrl.attachSudoHandlers()

    let meCalls = 0
    fetchMock.mockImplementation(async (input) => {
      const url = String(input)
      if (url.endsWith('/api/auth/me')) {
        meCalls += 1
      }
      return fakeResponse(503, {
        code: 'step_up_unavailable',
        detail: 'Session store temporarily unavailable; please retry',
      })
    })

    // Trigger multiple concurrent transient 503s while /auth/me itself returns 503
    await Promise.all([
      request('/api/one').catch(() => {}),
      request('/api/two').catch(() => {}),
      request('/api/three').catch(() => {}),
    ])
    await flushPromises()
    await flushPromises()

    // Coalesced & non-recursive: strictly 1 /auth/me reconciliation call, no loop
    expect(meCalls).toBe(1)
    expect(auth.authenticated.value).toBe(true)
  })

  it('R5-S3: non-JSON 503 engages reconcile backoff and empty/plain 503 login avoids TOTP credential fault copy', async () => {
    auth.applyAuthState({
      authenticated: true,
      session_ref: 'session-ref-r5s3aaaaaaaa',
      step_up: { state: 'enabled', enabled: true, methods: ['totp'] },
      sudo: { active: false, expires_at: null, remaining_seconds: 0, method: null, ttl_seconds: 7200 },
    })
    sudoCtrl.attachSudoHandlers()

    let meCalls = 0
    fetchMock.mockImplementation(async (input) => {
      const url = String(input)
      if (url.endsWith('/api/auth/me')) {
        meCalls += 1
        return {
          status: 503,
          ok: false,
          statusText: 'Service Unavailable',
          headers: new Headers({ 'content-type': 'text/plain' }),
          text: async () => 'upstream overloaded',
        } as unknown as Response
      }
      return fakeResponse(503, {
        code: 'step_up_unavailable',
        detail: 'Session store temporarily unavailable; please retry',
      })
    })

    // First 503 triggers /auth/me which returns plain-text 503 -> must record backoff
    await request('/api/first-503').catch(() => {})
    await flushPromises()
    expect(meCalls).toBe(1)

    // Subsequent 503 within cooldown window must NOT spam /auth/me
    await request('/api/second-503').catch(() => {})
    await request('/api/third-503').catch(() => {})
    await flushPromises()
    expect(meCalls).toBe(1)

    // Empty-body and plain-text 503 on /auth/login should show generic 503 copy, not host qqtotp fault
    auth.authenticated.value = false
    fetchMock.mockResolvedValueOnce({
      status: 503,
      ok: false,
      statusText: 'Service Unavailable',
      headers: new Headers(),
      text: async () => '',
    } as unknown as Response)
    await auth.handleLogin('pw')
    expect(auth.authError.value).toContain('503')
    expect(auth.authError.value).not.toContain('qqtotp')

    fetchMock.mockResolvedValueOnce({
      status: 503,
      ok: false,
      statusText: 'Service Unavailable',
      headers: new Headers({ 'content-type': 'text/html' }),
      text: async () => '<html>503 Service Unavailable</html>',
    } as unknown as Response)
    await auth.handleLogin('pw')
    expect(auth.authError.value).toContain('503')
    expect(auth.authError.value).not.toContain('qqtotp')

    // Explicit step_up.state === 'unavailable' still shows host qqtotp guidance
    fetchMock.mockResolvedValueOnce(fakeResponse(503, {
      code: 'step_up_unavailable',
      detail: 'Step-up authentication credentials are unavailable',
      step_up: { state: 'unavailable', enabled: false, methods: [] },
    }))
    await auth.handleLogin('pw', '123456')
    expect(auth.authError.value).toContain('qqtotp status')
  })

  it('R5-S4: DiagSampleCard hides reload button for truncated traces without global Trace and loads via guarded Trace API when persisted', async () => {
    auth.applyAuthState({
      authenticated: true,
      session_ref: 'session-ref-r5s4aaaaaaaa',
      step_up: { state: 'uninitialized', enabled: false, methods: [] },
      sudo: { active: false, expires_at: null, remaining_seconds: 0, method: null, ttl_seconds: 7200 },
    })

    // Case 1: oversized trace truncated with global Trace OFF (trace_call_ids: [])
    fetchMock.mockImplementation(async (input) => {
      const url = String(input)
      if (url.endsWith('/api/diagnostics/providers')) {
        return fakeResponse(200, {
          revision: 1,
          version: { saved_at: 1735550000, note: '' },
          providers: [{ id: 'demo', models: ['m1'], default_model: 'm1' }],
        })
      }
      if (url.endsWith('/api/diagnostics/sample-request')) {
        return fakeResponse(202, {
          id: 'op-trunc-no-trace',
          status: 'succeeded',
          stage: 'finished',
          result: {
            text: 'ok',
            model: 'm1',
            finish_reason: 'stop',
            input_tokens: 10,
            output_tokens: 5,
            thinking_blocks: [],
            duration_ms: 120,
            trace_call_ids: [],
            trace_calls: [{
              call_id: 'call-trunc-1',
              state: 'success',
              method: 'POST',
              url: 'https://example.test/v1/chat',
              request_bytes: 90000,
              response_bytes: 2000,
              truncated: true,
            }],
          },
        })
      }
      return fakeResponse(200, {})
    })

    const w1 = mount(DiagSampleCard)
    await flushPromises()
    const sendBtn1 = w1.findAll('button').find(b => b.text().includes('发送一次请求'))
    expect(sendBtn1).toBeTruthy()
    await sendBtn1!.trigger('click')
    await flushPromises()

    expect(w1.text()).not.toContain('加载完整 HTTP 报文')
    expect(w1.text()).not.toContain('从全局 Trace 读取完整报文')
    expect(w1.text()).toContain('未开启全局 Trace')
    w1.unmount()

    // Case 2: oversized trace truncated with global Trace ON (trace_call_ids populated) -> loads via /api/logs/trace/calls/{id}
    let traceDetailCalls = 0
    fetchMock.mockImplementation(async (input) => {
      const url = String(input)
      if (url.endsWith('/api/diagnostics/providers')) {
        return fakeResponse(200, {
          revision: 1,
          version: { saved_at: 1735550000, note: '' },
          providers: [{ id: 'demo', models: ['m1'], default_model: 'm1' }],
        })
      }
      if (url.endsWith('/api/diagnostics/sample-request')) {
        return fakeResponse(202, {
          id: 'op-trunc-with-trace',
          status: 'succeeded',
          stage: 'finished',
          result: {
            text: 'ok',
            model: 'm1',
            finish_reason: 'stop',
            input_tokens: 10,
            output_tokens: 5,
            thinking_blocks: [],
            duration_ms: 120,
            trace_call_ids: ['call-persisted-1'],
            trace_calls: [{
              call_id: 'call-persisted-1',
              state: 'success',
              method: 'POST',
              url: 'https://example.test/v1/chat',
              request_bytes: 90000,
              response_bytes: 2000,
              truncated: true,
            }],
          },
        })
      }
      if (url.endsWith('/api/logs/trace/calls/call-persisted-1')) {
        traceDetailCalls += 1
        return fakeResponse(200, {
          call_id: 'call-persisted-1',
          state: 'success',
          method: 'POST',
          url: 'https://example.test/v1/chat',
          request_bytes: 90000,
          response_bytes: 2000,
          request_text: '{"full":"persisted-request"}',
          response_text: '{"full":"persisted-response"}',
        })
      }
      return fakeResponse(200, {})
    })

    const w2 = mount(DiagSampleCard)
    await flushPromises()
    const sendBtn2 = w2.findAll('button').find(b => b.text().includes('发送一次请求'))
    await sendBtn2!.trigger('click')
    await flushPromises()

    expect(w2.text()).not.toContain('加载完整 HTTP 报文')
    const loadPersistedBtn = w2.findAll('button').find(b => b.text().includes('从全局 Trace 读取完整报文'))
    expect(loadPersistedBtn).toBeTruthy()
    await loadPersistedBtn!.trigger('click')
    await flushPromises()

    expect(traceDetailCalls).toBe(1)
    expect(w2.text()).toContain('persisted-request')
    expect(w2.text()).toContain('persisted-response')

    // Clearing sensitive caches wipes loaded persisted details immediately
    auth.clearSensitiveCaches('revoked')
    await flushPromises()
    expect(w2.text()).not.toContain('persisted-request')
    w2.unmount()
  })
})
