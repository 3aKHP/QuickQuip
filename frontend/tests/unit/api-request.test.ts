import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import {
  BASE,
  request,
  setStepUpUnavailableHandler,
  setSudoRequiredHandler,
  setUnauthorizedHandler,
} from '@/api/index'

function fakeResponse(status: number, body: unknown, statusText = ''): Response {
  const ok = status >= 200 && status < 300
  const text = typeof body === 'string' ? body : body === undefined ? '' : JSON.stringify(body)
  return { status, ok, statusText, text: async () => text } as unknown as Response
}

const fetchMock = vi.fn<typeof fetch>()

beforeEach(() => {
  vi.stubGlobal('fetch', fetchMock)
})

afterEach(() => {
  setUnauthorizedHandler(null)
  setSudoRequiredHandler(null)
  setStepUpUnavailableHandler(null)
  vi.unstubAllGlobals()
  fetchMock.mockReset()
})

describe('request', () => {
  it('returns parsed JSON on success and prefixes BASE', async () => {
    fetchMock.mockResolvedValue(fakeResponse(200, { hello: 'world' }))
    const data = await request<{ hello: string }>('/api/ping')
    expect(data).toEqual({ hello: 'world' })
    expect(fetchMock).toHaveBeenCalledOnce()
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit]
    expect(url).toBe(`${BASE}/api/ping`)
    expect(init.credentials).toBe('same-origin')
  })

  it('sets Content-Type: application/json when a body is sent', async () => {
    fetchMock.mockResolvedValue(fakeResponse(200, {}))
    await request('/api/ping', { method: 'POST', body: JSON.stringify({ a: 1 }) })
    const [, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit]
    expect((init.headers as Record<string, string>)['Content-Type']).toBe('application/json')
  })

  it('on 401 invokes the unauthorized handler and rejects with a marked ApiError', async () => {
    const onUnauthorized = vi.fn()
    setUnauthorizedHandler(onUnauthorized)
    fetchMock.mockResolvedValue(fakeResponse(401, ''))

    const err = await request('/api/protected').catch((e: unknown) => e)
    expect(onUnauthorized).toHaveBeenCalledOnce()
    expect(err).toBeInstanceOf(Error)
    const apiErr = err as { status: number; _isUnauthorized?: boolean; message: string }
    expect(apiErr.status).toBe(401)
    expect(apiErr._isUnauthorized).toBe(true)
    expect(apiErr.message).toContain('401')
  })

  it('on non-401 error rejects with ApiError carrying status, data and formatted detail', async () => {
    const body = { detail: [{ loc: ['body', 'name'], msg: 'field required' }] }
    fetchMock.mockResolvedValue(fakeResponse(422, body))

    const err = await request('/api/submit', { method: 'POST', body: '{}' }).catch((e: unknown) => e)
    const apiErr = err as { status: number; data?: unknown; message: string; _isUnauthorized?: boolean }
    expect(apiErr.status).toBe(422)
    expect(apiErr.data).toEqual(body)
    expect(apiErr.message).toContain('422')
    expect(apiErr.message).toContain('body.name: field required')
    expect(apiErr._isUnauthorized).toBeUndefined()
  })

  it('on error with string detail uses the detail as message', async () => {
    fetchMock.mockResolvedValue(fakeResponse(400, { detail: 'bad param' }))
    const err = await request('/api/x').catch((e: unknown) => e) as { status: number; message: string }
    expect(err.status).toBe(400)
    expect(err.message).toBe('400 bad param')
  })

  it('on ConfigurationRoute error extracts message and field_path when detail is absent', async () => {
    fetchMock.mockResolvedValue(fakeResponse(422, {
      code: 'validation_error',
      message: 'history_limit 必须在 0 到 200 之间',
      field_path: 'history_limit',
    }, 'Unprocessable Entity'))
    const err = await request('/api/group-settings/12345').catch((e: unknown) => e) as { status: number; message: string }
    expect(err.status).toBe(422)
    expect(err.message).toBe('422 history_limit: history_limit 必须在 0 到 200 之间')
  })

  it('on non-JSON error body rejects with ApiError preserving status and statusText', async () => {
    fetchMock.mockResolvedValue(fakeResponse(502, '<html>bad gateway</html>', 'Bad Gateway'))
    const err = await request('/api/x').catch((e: unknown) => e) as { status?: number; message: string }
    expect(err.message).toBe('502: Bad Gateway')
    expect(err.status).toBe(502)
  })

  it('propagates network-layer failures without invoking the unauthorized handler', async () => {
    const onUnauthorized = vi.fn()
    setUnauthorizedHandler(onUnauthorized)
    const networkError = new TypeError('fetch failed')
    fetchMock.mockRejectedValue(networkError)

    const err = await request('/api/x').catch((e: unknown) => e)
    expect(err).toBe(networkError)
    expect((err as { status?: number }).status).toBeUndefined()
    expect(onUnauthorized).not.toHaveBeenCalled()
  })

  it('on 401 invalid_totp or invalid_password does not invoke unauthorizedHandler', async () => {
    const onUnauthorized = vi.fn()
    setUnauthorizedHandler(onUnauthorized)
    fetchMock.mockResolvedValueOnce(fakeResponse(401, {
      code: 'invalid_totp',
      message: 'TOTP verification failed',
    }))

    const err = await request('/api/auth/sudo', { method: 'POST', body: '{}' }).catch((e: unknown) => e) as {
      status: number
      code?: string
      _isUnauthorized?: boolean
    }
    expect(err.status).toBe(401)
    expect(err.code).toBe('invalid_totp')
    expect(err._isUnauthorized).toBeUndefined()
    expect(onUnauthorized).not.toHaveBeenCalled()
  })

  it('on 403 sudo_required invokes handler and replays the exact request at most once', async () => {
    const sudoHandler = vi.fn(async () => true)
    setSudoRequiredHandler(sudoHandler)
    fetchMock
      .mockResolvedValueOnce(fakeResponse(403, { code: 'sudo_required', message: 'Sudo required' }))
      .mockResolvedValueOnce(fakeResponse(200, { saved: true }))

    const payload = JSON.stringify({ expected_draft_revision: 3, request_id: 'req-1' })
    const result = await request<{ saved: boolean }>('/api/llm-configuration/apply', {
      method: 'POST',
      body: payload,
    })

    expect(result).toEqual({ saved: true })
    expect(sudoHandler).toHaveBeenCalledOnce()
    expect(fetchMock).toHaveBeenCalledTimes(2)
    expect((fetchMock.mock.calls[1] as unknown as [string, RequestInit])[1].body).toBe(payload)
  })

  it('does not loop when the replayed request still returns 403 sudo_required', async () => {
    const sudoHandler = vi.fn(async () => true)
    setSudoRequiredHandler(sudoHandler)
    fetchMock
      .mockResolvedValueOnce(fakeResponse(403, { code: 'sudo_required', message: 'Sudo required' }))
      .mockResolvedValueOnce(fakeResponse(403, { code: 'sudo_required', message: 'Still required' }))

    const err = await request('/api/logs/trace/calls/c1').catch((e: unknown) => e) as {
      status: number
      code?: string
    }
    expect(err.status).toBe(403)
    expect(err.code).toBe('sudo_required')
    expect(sudoHandler).toHaveBeenCalledOnce()
    expect(fetchMock).toHaveBeenCalledTimes(2)
  })

  it('notifies stepUpUnavailableHandler on 503 step_up_unavailable', async () => {
    const onUnavailable = vi.fn()
    setStepUpUnavailableHandler(onUnavailable)
    fetchMock.mockResolvedValueOnce(fakeResponse(503, {
      code: 'step_up_unavailable',
      message: 'Step-up credentials unavailable',
    }))

    const err = await request('/api/diagnostics/trace-status', { method: 'POST', body: '{}' }).catch((e: unknown) => e) as {
      status: number
      code?: string
    }
    expect(err.status).toBe(503)
    expect(err.code).toBe('step_up_unavailable')
    expect(onUnavailable).toHaveBeenCalledOnce()
  })
})
