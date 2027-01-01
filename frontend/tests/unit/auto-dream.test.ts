import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, h, ref } from 'vue'
import AutoDreamView from '@/views/AutoDreamView.vue'
import GroupSettingsView from '@/views/GroupSettingsView.vue'
import AutoDreamConfigPanel from '@/components/llm-config/AutoDreamConfigPanel.vue'
import SubAgentsConfigPanel from '@/components/llm-config/SubAgentsConfigPanel.vue'
import { provideLlmConfigStore, type LlmConfigStore } from '@/composables/useLlmConfigStore'
import type { JsonObject } from '@/lib/llmConfig'

const routerPushMock = vi.fn()
vi.mock('vue-router', async () => {
  const actual = await vi.importActual<typeof import('vue-router')>('vue-router')
  return {
    ...actual,
    useRouter: () => ({ push: routerPushMock }),
  }
})

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

function sampleGroupsEnvelope() {
  return {
    global_enabled: false,
    subagents_enabled: true,
    role_enabled: true,
    today_bj: '2027-01-02',
    global_daily_runs: 1,
    max_global_runs_per_day: 10,
    max_group_runs_per_day: 2,
    min_new_messages: 25,
    max_scan_messages: 300,
    groups: [
      {
        group_id: '10001',
        effective_enabled: true,
        explicit_flag: true,
        can_write_memory: true,
        can_write_profiles: true,
        last_archive_id: 120,
        cleared_before_archive_id: 10,
        archive_max_row_id: 160,
        archive_uuid_drifted: true,
        role_synced_at: 1700000000,
        last_run_at: 1700000100,
        last_run_id: 'dr_0123456789abcdef01234567',
        last_status: 'completed',
        daily_runs: 1,
        max_group_runs_per_day: 2,
        consecutive_failures: 0,
        next_retry_after: 0,
        is_running: false,
        active_tombstone_count: 1,
        latest_run: {
          id: 'dr_0123456789abcdef01234567',
          group_id: '10001',
          trigger_kind: 'manual',
          dry_run: false,
          status: 'completed',
          cursor_start_id: 10,
          cursor_end_id: 120,
          scanned_messages: 32,
          skipped_older: 0,
          model_calls: 2,
          tool_calls: 3,
          total_tokens: 4500,
          memory_created: 1,
          memory_updated: 0,
          memory_deleted: 0,
          fact_created: 1,
          fact_updated: 0,
          fact_retired: 0,
          skipped_conflict: 0,
          skipped_tombstone: 0,
          skipped_recalled: 0,
          summary_text: '补录了 1 条群约与 1 条成员偏好。',
          error_code: '',
          error_message: '',
          started_at: 1700000090,
          finished_at: 1700000100,
          duration_seconds: 10,
          reverted_at: null,
          reverted_by: '',
        },
      },
    ],
  }
}

function sampleRunDetailEnvelope(revertedAt: number | null = null) {
  return {
    run: {
      ...sampleGroupsEnvelope().groups[0].latest_run!,
      reverted_at: revertedAt,
      reverted_by: revertedAt ? 'web_admin' : '',
    },
    indeterminate_mutations: 1,
    mutations: [
      {
        id: 101,
        run_id: 'dr_0123456789abcdef01234567',
        seq: 1,
        group_id: '10001',
        target_domain: 'memory',
        action: 'create',
        target_id: '42',
        member_id: '',
        before: null,
        after: { id: 42, title: '每周五打团', content: '群内约定每周五晚八点开团', version: 1, writer: 'auto_dream' },
        evidence_refs: ['hr1.abcd1234.55'],
        reason: '群聊明确约定了例行活动',
        dry_run: false,
        applied: true,
        revert_status: revertedAt ? 'reverted' : 'none',
        revert_detail: '',
        indeterminate: false,
        created_at: 1700000095,
      },
      {
        id: 102,
        run_id: 'dr_0123456789abcdef01234567',
        seq: 2,
        group_id: '10001',
        target_domain: 'member_fact',
        action: 'create',
        target_id: '88',
        member_id: 'mem_001',
        before: null,
        after: { content: '喜欢喝乌龙茶', category: 'preference', version: 1 },
        evidence_refs: ['hr1.abcd1234.56'],
        reason: '本人亲口提及偏好',
        dry_run: false,
        applied: false,
        revert_status: 'failed',
        revert_detail: 'indeterminate_before_commit_ack',
        indeterminate: true,
        created_at: 1700000098,
      },
    ],
  }
}

describe('AutoDream UI & Config Panels', () => {
  const fetchMock = vi.fn()
  const confirmMock = vi.fn()

  beforeEach(() => {
    vi.clearAllMocks()
    vi.stubGlobal('fetch', fetchMock)
    vi.stubGlobal('confirm', confirmMock)
    confirmMock.mockReturnValue(true)
  })

  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('renders groups, polls non-blocking dry-run action to terminal run detail, reverts run, and manages tombstones', async () => {
    let reverted = false
    let tombstones = [
      {
        id: 7,
        group_id: '10001',
        content_sha256: 'abcdef0123456789abcdef0123456789',
        title_hint: '旧群梗',
        summary_hint: '已忘记的旧内容',
        deleted_by: 'command',
        source_memory_id: 12,
        created_at: 1700000000,
        expires_at: 1707776000,
      },
    ]

    fetchMock.mockImplementation(async (url: string, init?: RequestInit) => {
      const u = String(url)
      const method = (init?.method || 'GET').toUpperCase()

      if (u.endsWith('/api/auto-dream/groups') && method === 'GET') {
        return jsonResponse(sampleGroupsEnvelope())
      }
      if (u.includes('/api/auto-dream/runs?') || u.endsWith('/api/auto-dream/runs')) {
        return jsonResponse({
          total: 1,
          limit: 20,
          offset: 0,
          items: [sampleRunDetailEnvelope(reverted ? 1700000500 : null).run],
        })
      }
      if (u.endsWith('/api/auto-dream/10001/trigger') && method === 'POST') {
        return jsonResponse(
          { ok: true, action_id: 'act_999', group_id: '10001', dry_run: true, rescan_tail: false },
          202,
        )
      }
      if (u.endsWith('/api/llm-runtime/actions/act_999') && method === 'GET') {
        return jsonResponse({
          action: {
            id: 'act_999',
            action_type: 'auto_dream_now',
            status: 'completed',
            result: {
              ok: true,
              run_id: 'dr_0123456789abcdef01234567',
              status: 'started',
              dry_run: true,
            },
          },
        })
      }
      if (u.endsWith('/api/auto-dream/runs/dr_0123456789abcdef01234567') && method === 'GET') {
        return jsonResponse(sampleRunDetailEnvelope(reverted ? 1700000500 : null))
      }
      if (u.endsWith('/api/auto-dream/runs/dr_0123456789abcdef01234567/revert') && method === 'POST') {
        reverted = true
        return jsonResponse({
          ok: true,
          run_id: 'dr_0123456789abcdef01234567',
          group_id: '10001',
          reverted: 1,
          skipped_conflict: 0,
          skipped_recalled: 0,
          failed: 0,
          reverted_at: 1700000500,
          reverted_by: 'web_admin',
          outcomes: [
            {
              mutation_id: 101,
              seq: 1,
              target_domain: 'memory',
              action: 'create',
              target_id: '42',
              status: 'reverted',
              detail: '',
              remapped_id: '',
            },
          ],
        })
      }
      if (u.includes('/api/auto-dream/10001/tombstones/7') && method === 'DELETE') {
        tombstones = []
        return jsonResponse({ ok: true, group_id: '10001', deleted_id: 7 })
      }
      if (u.includes('/api/auto-dream/10001/tombstones') && method === 'GET') {
        return jsonResponse({
          group_id: '10001',
          cleared_before_archive_id: 10,
          total: tombstones.length,
          limit: 50,
          offset: 0,
          items: tombstones,
        })
      }
      return jsonResponse({}, 404)
    })

    const wrapper = mount(AutoDreamView, {
      global: { stubs: { UiPageHeader: true, RouterLink: true } },
    })
    await flushPromises()

    // Tab 1: Group status renders cursor, watermark, drift badge, and quota
    expect(wrapper.text()).toContain('10001')
    expect(wrapper.text()).toContain('归档库已漂移')
    expect(wrapper.text()).toContain('游标 120 / 头 160')
    expect(wrapper.text()).toContain('清空水位 10')

    // Trigger Dry-Run -> polls action -> polls run detail -> opens drawer
    const dryRunBtn = wrapper.findAll('button').find(b => b.text().includes('试跑（Dry-Run）'))!
    await dryRunBtn.trigger('click')
    await flushPromises()

    expect(wrapper.text()).toContain('跨库回写中断·状态未确认')
    expect(wrapper.text()).toContain('hr1.abcd1234.55')
    expect(wrapper.text()).toContain('每周五打团')

    // Click one-click reverse revert inside drawer
    const revertBtn = wrapper.findAll('button').find(b => b.text().includes('一键逆序回滚'))!
    await revertBtn.trigger('click')
    await flushPromises()

    expect(confirmMock).toHaveBeenCalled()
    expect(wrapper.text()).toContain('回滚完成')

    // Close drawer and switch to Tombstones tab
    const closeBtn = wrapper.findAll('button').find(b => b.text() === '关闭')!
    await closeBtn.trigger('click')
    await flushPromises()

    const tombstoneTab = wrapper.findAll('button[role="tab"]').find(b => b.text().includes('遗忘墓碑'))!
    await tombstoneTab.trigger('click')
    await flushPromises()

    expect(wrapper.text()).toContain('cleared_before_archive_id：10')
    expect(wrapper.text()).toContain('旧群梗')

    const removeBtn = wrapper.findAll('button').find(b => b.text().includes('移除'))!
    await removeBtn.trigger('click')
    await flushPromises()

    expect(wrapper.text()).toContain('当前群暂无未过期遗忘墓碑')
    wrapper.unmount()
  })

  it('AutoDreamConfigPanel renders all 12 fields, warns on min_new_messages > max_scan_messages, and resets defaults', async () => {
    const doc = ref<JsonObject>({
      settings: {
        auto_dream: {
          enabled: true,
          tick_interval_minutes: 15,
          min_new_messages: 400,
          idle_minutes: 20,
          min_interval_hours: 12,
          max_scan_messages: 200,
          max_group_runs_per_day: 2,
          max_global_runs_per_day: 10,
          idle_consolidation_enabled: false,
          tombstone_ttl_days: 90,
          tombstone_prompt_limit: 50,
          run_retention_days: 90,
        },
      },
    })
    const updateSettingsSection = vi.fn((section: string, next: JsonObject) => {
      ;(doc.value.settings as JsonObject)[section] = next
    })
    const fakeStore = {
      document: doc,
      metadata: ref({ settings: {} }),
      updateSettingsSection,
    } as unknown as LlmConfigStore

    const Host = defineComponent({
      setup() {
        provideLlmConfigStore(fakeStore)
        return () => h(AutoDreamConfigPanel)
      },
    })

    const wrapper = mount(Host)

    expect(wrapper.text()).toContain('后台静默整理（Auto-Dream）')
    expect(wrapper.text()).toContain('建议保持')
    expect(wrapper.text()).toContain('巡检调度间隔')
    expect(wrapper.text()).toContain('运行记录保留天数')

    const resetBtn = wrapper.findAll('button').find(b => b.text().includes('重置默认'))!
    await resetBtn.trigger('click')
    expect(updateSettingsSection).toHaveBeenCalledWith(
      'auto_dream',
      expect.objectContaining({ enabled: false, min_new_messages: 25, max_scan_messages: 300 }),
    )
    wrapper.unmount()
  })

  it('SubAgentsConfigPanel renders roles.auto_dream override card and supports reset', async () => {
    const doc = ref<JsonObject>({
      providers: [{ id: 'p1', default_model: 'm1', models: [{ model: 'm1', enabled: true }] }],
      settings: {
        subagents: {
          enabled: true,
          roles: {
            auto_dream: {
              enabled: true,
              provider_id: 'p1',
              model: 'm1',
              reasoning_effort: 'low',
              timeout_seconds: 180,
            },
          },
        },
      },
    })
    const updateSettingsSection = vi.fn((section: string, next: JsonObject) => {
      ;(doc.value.settings as JsonObject)[section] = next
    })
    const fakeStore = {
      document: doc,
      metadata: ref({ settings: {} }),
      updateSettingsSection,
    } as unknown as LlmConfigStore

    const Host = defineComponent({
      setup() {
        provideLlmConfigStore(fakeStore)
        return () => h(SubAgentsConfigPanel)
      },
    })

    const wrapper = mount(Host)

    expect(wrapper.text()).toContain('roles.auto_dream')
    expect(wrapper.text()).toContain('120s / 12 model / 24 tool / 32k in / 96k total')

    const resetButtons = wrapper.findAll('button').filter(b => b.text().includes('恢复默认'))
    expect(resetButtons.length).toBeGreaterThan(0)
    await resetButtons[resetButtons.length - 1]!.trigger('click')
    expect(updateSettingsSection).toHaveBeenCalledWith(
      'subagents',
      expect.objectContaining({ roles: {} }),
    )
    wrapper.unmount()
  })

  it('GroupSettingsView exposes auto_dream_enabled only for numeric groups and hides it for private scopes', async () => {
    fetchMock.mockImplementation(async (url: string) => {
      const u = String(url)
      if (u.includes('/api/group-settings/options')) {
        return jsonResponse({
          providers: [],
          personas: [],
          defaults: { auto_dream_enabled: false },
          load_error: null,
        })
      }
      if (u.endsWith('/api/group-settings')) {
        return jsonResponse({
          groups: [
            { group_id: '10001', type: 'group', auto_dream_enabled: true, updated_at: null },
            { group_id: 'private:20001', type: 'private', session_active: true, auto_dream_enabled: null, updated_at: null },
          ],
        })
      }
      return jsonResponse({ auto_dream_enabled: null })
    })

    const wrapper = mount(GroupSettingsView, { global: { stubs: { UiPageHeader: true } } })
    await flushPromises()

    await wrapper.findAll('button.group-item')[0]!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('后台静默整理（Auto-Dream）')

    await wrapper.findAll('button.group-item')[1]!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).not.toContain('后台静默整理（Auto-Dream）')

    wrapper.unmount()
  })
})
