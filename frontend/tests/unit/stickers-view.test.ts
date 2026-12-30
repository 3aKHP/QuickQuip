import { flushPromises, mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { stickerBlobUrl, type StickerItem } from '@/api/stickers'
import StickersView from '@/views/StickersView.vue'

async function mountStickersView() {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/stickers', name: 'stickers', component: StickersView }],
  })
  await router.push('/stickers')
  await router.isReady()
  return mount(StickersView, { global: { plugins: [router] } })
}

function makeSticker(id: number, overrides: Partial<StickerItem> = {}): StickerItem {
  const sha = String(id).padStart(64, 'a')
  return {
    id,
    scope_key: 'public',
    label: `表情_${id}`,
    display_label: `pub:表情_${id}`,
    sha256: sha,
    file_ext: 'gif',
    mime_type: 'image/gif',
    byte_size: 12345,
    width: 128,
    height: 128,
    is_animated: true,
    frame_count: 12,
    preview_truncated: false,
    pinned: false,
    desc: `描述 ${id}`,
    tags: ['梗图'],
    emotion: '搞笑',
    use_when: '聊天吐槽',
    avoid: '',
    status: 'active',
    source_kind: 'admin_upload',
    source_message_id: '',
    owner_user_id: '',
    owner_role: 'global_admin',
    promoted_from_id: null,
    use_count: id,
    last_used_at: null,
    version: 1,
    created_at: 1700000000,
    updated_at: 1700000000,
    ...overrides,
  }
}

describe('stickerBlobUrl', () => {
  it('appends version query for derived variants and omits it for original', () => {
    const sha = 'a'.repeat(64)
    expect(stickerBlobUrl(sha, 'thumb')).toContain(`/api/stickers/blobs/${sha}?variant=thumb&v=1`)
    expect(stickerBlobUrl(sha, 'vlm_preview')).toContain('variant=vlm_preview&v=1')
    expect(stickerBlobUrl(sha, 'original')).toContain(`/api/stickers/blobs/${sha}?variant=original`)
    expect(stickerBlobUrl(sha, 'original')).not.toContain('&v=')
  })
})

describe('StickersView anti-OOM invariants', () => {
  const fetchMock = vi.fn()
  const originalCreateObjectURL = URL.createObjectURL
  const originalRevokeObjectURL = URL.revokeObjectURL
  const createdUrls: string[] = []
  const revokedUrls: string[] = []

  beforeEach(() => {
    vi.useFakeTimers()
    createdUrls.length = 0
    revokedUrls.length = 0
    document.documentElement.removeAttribute('data-motion')
    vi.stubGlobal('fetch', fetchMock)
    URL.createObjectURL = vi.fn(() => {
      const url = `blob:mock-${createdUrls.length + 1}`
      createdUrls.push(url)
      return url
    })
    URL.revokeObjectURL = vi.fn((url: string) => {
      revokedUrls.push(url)
    })

    const page1Items = Array.from({ length: 48 }, (_, i) => makeSticker(i + 1))
    const page2Items = Array.from({ length: 12 }, (_, i) => makeSticker(i + 49))

    fetchMock.mockImplementation(async (url: string) => {
      const u = String(url)
      if (u.includes('/api/stickers/scopes')) {
        return new Response(
          JSON.stringify({
            scopes: [{ scope_key: 'public', total: 60, active: 60, uncertain: 0, disabled: 0 }],
          }),
          { status: 200 },
        )
      }
      if (u.includes('/api/stickers/negatives')) {
        return new Response(
          JSON.stringify({ items: [], total: 0, page: 1, page_size: 48, total_pages: 1 }),
          { status: 200 },
        )
      }
      if (u.includes('/api/stickers?')) {
        const isPage2 = u.includes('page=2')
        return new Response(
          JSON.stringify({
            items: isPage2 ? page2Items : page1Items,
            total: 60,
            page: isPage2 ? 2 : 1,
            page_size: 48,
            total_pages: 2,
          }),
          { status: 200 },
        )
      }
      if (u.includes('/api/auth/me')) {
        return new Response(JSON.stringify({ authenticated: true }), { status: 200 })
      }
      return new Response(JSON.stringify({ ok: true }), { status: 200 })
    })
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllGlobals()
    URL.createObjectURL = originalCreateObjectURL
    URL.revokeObjectURL = originalRevokeObjectURL
  })

  it('renders only static thumbnails in grid and strictly mounts at most one animated original overlay on hover', async () => {
    const wrapper = await mountStickersView()
    await flushPromises()

    // Layer 1 & 3: 48 static thumb imgs, 0 original overlays initially
    const thumbs = wrapper.findAll('img.sticker-thumb')
    expect(thumbs).toHaveLength(48)
    for (const img of thumbs) {
      expect(img.attributes('src')).toContain('variant=thumb&v=1')
      expect(img.attributes('loading')).toBe('lazy')
      expect(img.attributes('decoding')).toBe('async')
    }
    expect(wrapper.findAll('img.sticker-orig-overlay')).toHaveLength(0)

    // Layer 2: hover card 1 -> 250ms debounce -> single overlay mounted
    const cards = wrapper.findAll('article.sticker-card')
    await cards[0]!.trigger('mouseenter')
    vi.advanceTimersByTime(200)
    await flushPromises()
    expect(wrapper.findAll('img.sticker-orig-overlay')).toHaveLength(0)

    vi.advanceTimersByTime(60)
    await flushPromises()
    let overlays = wrapper.findAll('img.sticker-orig-overlay')
    expect(overlays).toHaveLength(1)
    expect(overlays[0]!.attributes('src')).toContain(`${'a'.repeat(63)}1?variant=original`)

    // Hover card 2 -> still strictly <= 1 overlay (previous destroyed)
    await cards[1]!.trigger('mouseenter')
    vi.advanceTimersByTime(260)
    await flushPromises()
    overlays = wrapper.findAll('img.sticker-orig-overlay')
    expect(overlays).toHaveLength(1)
    expect(overlays[0]!.attributes('src')).toContain(`${'a'.repeat(63)}2?variant=original`)

    // Mouseleave -> overlay destroyed immediately
    await cards[1]!.trigger('mouseleave')
    await flushPromises()
    expect(wrapper.findAll('img.sticker-orig-overlay')).toHaveLength(0)

    // Pagination destroys page 1 DOM and renders only page 2 (12 cards)
    const nextBtn = wrapper.findAll('button').find(b => b.text().includes('下一页'))
    expect(nextBtn).toBeDefined()
    await nextBtn!.trigger('click')
    await flushPromises()
    expect(wrapper.findAll('article.sticker-card')).toHaveLength(12)
    expect(wrapper.findAll('img.sticker-orig-overlay')).toHaveLength(0)

    wrapper.unmount()
  })

  it('disables hover original animation playback when data-motion="reduced"', async () => {
    document.documentElement.dataset.motion = 'reduced'
    const wrapper = await mountStickersView()
    await flushPromises()

    await wrapper.find('article.sticker-card').trigger('mouseenter')
    vi.advanceTimersByTime(400)
    await flushPromises()
    expect(wrapper.findAll('img.sticker-orig-overlay')).toHaveLength(0)

    wrapper.unmount()
  })

  it('debounces blob @error auth probes to at most one /api/auth/me call per burst', async () => {
    const wrapper = await mountStickersView()
    await flushPromises()

    const thumbs = wrapper.findAll('img.sticker-thumb')
    await thumbs[0]!.trigger('error')
    await thumbs[1]!.trigger('error')
    await thumbs[2]!.trigger('error')
    await flushPromises()

    const authProbeCalls = fetchMock.mock.calls.filter(c => String(c[0]).includes('/api/auth/me'))
    expect(authProbeCalls).toHaveLength(1)

    wrapper.unmount()
  })

  it('revokes every created ObjectURL when closing the upload modal or unmounting', async () => {
    const wrapper = await mountStickersView()
    await flushPromises()

    const openBtn = wrapper.findAll('button').find(b => b.text().includes('上传表情'))
    await openBtn!.trigger('click')
    await flushPromises()

    const input = wrapper.get('input[type="file"]')
    const f1 = new File([new Uint8Array([1, 2, 3])], 'a.png', { type: 'image/png' })
    const f2 = new File([new Uint8Array([4, 5, 6])], 'b.gif', { type: 'image/gif' })
    Object.defineProperty(input.element, 'files', { value: [f1, f2], configurable: true })
    await input.trigger('change')
    await flushPromises()

    expect(createdUrls).toHaveLength(2)
    expect(revokedUrls).toHaveLength(0)

    wrapper.unmount()
    expect(revokedUrls).toEqual(createdUrls)
  })
})
