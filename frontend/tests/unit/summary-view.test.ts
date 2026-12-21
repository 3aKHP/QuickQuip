import { expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import SummaryView from '@/views/SummaryView.vue'

vi.mock('@/api/summaries', () => {
  const report = {
    group_id: '10001', summary_date: '2026-05-03', model_used: 'a/m1',
    published_at: null, publication_blocked: true, char_count: 4,
  }
  return {
    fetchSummaryGroups: async () => [report.group_id],
    fetchSummaries: async () => [report],
    fetchSummaryDetail: async () => ({ ...report, content: '原始正文' }),
    fetchSummariesHealth: async () => ({
      days: 7,
      features: ['discarded_sensitive', 'accepted'].map(outcome => ({
        feature: 'summary', outcome, calls: 1, cost_usd: 0.2, avg_duration_ms: 100,
      })),
    }),
  }
})

it('counts the cost of rejected attempts and distinguishes blocked delivery from pending', async () => {
  const view = mount(SummaryView, { global: { stubs: { UiPageHeader: true } } })
  await flushPromises()
  expect(view.get('.health-accept').text()).toContain('50%')
  expect(view.get('.health-issues').text()).toContain('敏感词拦截')
  expect(view.get('.health-table').text()).toContain('$0.40')
  expect(view.get('.status-tag').text()).toBe('发布受阻')
  await view.get('.sum-actions button').trigger('click')
  await flushPromises()
  expect(view.get('.detail-scroll').text()).toContain('发布受阻')
  expect(view.get('.sum-body').text()).toContain('原始正文')
  view.unmount()
})
