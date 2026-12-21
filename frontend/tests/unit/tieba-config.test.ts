import { afterEach, expect, it, vi } from 'vitest'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import TiebaView from '@/views/TiebaView.vue'
import TiebaConfigDialog from '@/components/tieba/TiebaConfigDialog.vue'
import * as api from '@/api/tieba'
import type { TiebaConfig } from '@/api/tieba'

vi.mock('@/api/tieba', () => ({
  fetchTiebaConfig: vi.fn(),
  updateTiebaConfig: vi.fn(),
  listTiebaForums: vi.fn(),
  fetchTiebaThread: vi.fn(),
  fetchTiebaThreads: vi.fn(),
  peekTiebaThread: vi.fn(),
  startTiebaSync: vi.fn(),
  tiebaImgProxyUrl: vi.fn(),
}))
vi.mock('@/toast', () => ({ toast: vi.fn() }))

enableAutoUnmount(afterEach)
afterEach(() => vi.resetAllMocks())

it('keeps fallback values in the editor, retains edits on conflict, and refreshes on save', async () => {
  const fallback: TiebaConfig = {
    source: 'env_fallback', config_path: 'config/tieba.toml',
    enabled: true, forum_keywords: ['测试', '尾吧'],
    sync_interval_seconds: 600, max_pool_size: 120, detail_fetch_limit: 10,
    recent_sent_limit: 20, random_avoid_recent: 0, prefer_image_threads: false,
    browser_headless: true, browser_channel: '',
  }
  vi.mocked(api.fetchTiebaConfig).mockResolvedValue(fallback)
  vi.mocked(api.listTiebaForums).mockResolvedValue({ forums: [] })
  vi.mocked(api.updateTiebaConfig).mockRejectedValueOnce(new Error('409 配置维护中'))
  vi.mocked(api.updateTiebaConfig).mockResolvedValueOnce({ ...fallback, source: 'toml' })

  const view = mount(TiebaView, {
    global: {
      stubs: { teleport: true, UiPageHeader: { template: '<header><slot name="actions" /></header>' } },
    },
  })
  await view.findAll('button').find(button => button.text() === '贴吧配置')!.trigger('click')
  await flushPromises()
  expect(view.text()).toContain('.env 兼容回退')
  expect(view.get('textarea').element.value).toBe('测试吧\n尾吧吧')

  await view.get('textarea').setValue('测试吧\n尾吧吧\n新增吧')
  await view.get('form').trigger('submit')
  await flushPromises()
  expect(view.get('[role="alert"]').text()).toBe('409 配置维护中')
  expect(view.get('textarea').element.value).toContain('新增吧')
  expect(api.listTiebaForums).toHaveBeenCalledTimes(1)

  await view.get('form').trigger('submit')
  await flushPromises()
  expect(api.updateTiebaConfig).toHaveBeenLastCalledWith({
    enabled: true, forum_keywords: ['测试吧', '尾吧吧', '新增吧'],
    sync_interval_seconds: 600, max_pool_size: 120, detail_fetch_limit: 10,
    recent_sent_limit: 20, random_avoid_recent: 0, prefer_image_threads: false,
    browser_headless: true, browser_channel: '',
  })
  expect(view.findComponent(TiebaConfigDialog).exists()).toBe(false)
  expect(api.listTiebaForums).toHaveBeenCalledTimes(2)
})
