import { flushPromises, mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, h } from 'vue'
import {
  discoveryIgnoredKey,
  formatFactSourceBadge,
  isNumericScope,
  MAX_IMPORT_YAML_BYTES,
  memberExpectedVersion,
  readDiscoveryIgnored,
  validateAliasInput,
  validateImportYamlSize,
  validateQQInput,
  writeDiscoveryIgnored,
} from '@/lib/memberProfiles'
import {
  listMemberProfiles,
  patchMemberProfile,
  type EffectiveMember,
} from '@/api/memberProfiles'
import MemberProfilesView from '@/views/MemberProfilesView.vue'
import LlmAboutView from '@/views/LlmAboutView.vue'
import GroupSettingsView from '@/views/GroupSettingsView.vue'
import MemberProfilesConfigPanel from '@/components/llm-config/MemberProfilesConfigPanel.vue'
import SubAgentsConfigPanel from '@/components/llm-config/SubAgentsConfigPanel.vue'
import { createLlmConfigStore, provideLlmConfigStore } from '@/composables/useLlmConfigStore'
import type * as llmApi from '@/api/llmConfiguration'

function makeMember(overrides: Partial<EffectiveMember> = {}): EffectiveMember {
  return {
    id: 'm_001',
    owner_scope: 'global',
    view_scope: '123456',
    account_kind: 'person',
    canonical_name: '群内张三',
    bio: '群内覆写简介',
    status: 'active',
    version: 3,
    override_version: 2,
    has_override: true,
    is_override_deleted: false,
    is_hidden_in_scope: false,
    inherited: {
      canonical_name: '全局张三',
      bio: '全局简介',
      locked_level: 0,
      canonical_name_overridden: true,
      bio_overridden: true,
      locked_level_overridden: false,
    },
    locked_level: 0,
    name_sticky_level: 3,
    bio_sticky_level: 3,
    qq_ids: ['10001'],
    primary_qq: '10001',
    qq_bindings: [
      {
        id: 1,
        scope_key: 'global',
        qq_id: '10001',
        is_primary: true,
        status: 'active',
        sticky_level: 5,
        writer: 'web',
        source_kind: 'manual',
      },
    ],
    aliases: [
      {
        id: 10,
        scope_key: 'global',
        alias: '老张',
        status: 'active',
        sticky_level: 5,
        writer: 'web',
        source_kind: 'manual',
      },
    ],
    facts: [
      {
        id: 101,
        scope_key: '123456',
        category: 'interest',
        fact_key: '',
        content: '折腾本地 LLM',
        confidence: 1.0,
        status: 'active',
        version: 1,
        sticky_level: 2,
        source_message_id: 'msg_7788',
        writer: 'archivist',
        source_kind: 'chat_evidence',
        owner_user_id: '10001',
        evidence_refs: ['msg_7788'],
        last_verified_at: null,
        created_at: 1760428800,
        updated_at: 1760428800,
      },
    ],
    active_fact_count: 1,
    writer: 'web',
    source_kind: 'manual',
    created_at: 1760428800,
    updated_at: 1760428800,
    ...overrides,
  }
}

describe('lib/memberProfiles helpers', () => {
  it('validates aliases, QQs, numeric scopes, and 512 KiB YAML size limit', () => {
    expect(validateAliasInput('')).toBeTruthy()
    expect(validateAliasInput('老张*')).toContain('*')
    expect(validateAliasInput('a'.repeat(25))).toContain('24')
    expect(validateAliasInput('老张')).toBeNull()

    expect(validateQQInput('012345')).toBeTruthy()
    expect(validateQQInput('1234')).toBeTruthy()
    expect(validateQQInput('123456789')).toBeNull()

    expect(isNumericScope('global')).toBe(false)
    expect(isNumericScope('123456')).toBe(true)

    expect(validateImportYamlSize('')).toBeTruthy()
    expect(validateImportYamlSize('a'.repeat(MAX_IMPORT_YAML_BYTES))).toBeNull()
    expect(validateImportYamlSize('a'.repeat(MAX_IMPORT_YAML_BYTES + 1))).toContain('512 KiB')
  })

  it('persists discovery ignored list under quickquip:member-discovery-ignored:<scope>', () => {
    const store = new Map<string, string>()
    const fakeStorage = {
      getItem: (k: string) => store.get(k) ?? null,
      setItem: (k: string, v: string) => { store.set(k, v) },
    }
    expect(discoveryIgnoredKey('123456')).toBe('quickquip:member-discovery-ignored:123456')
    expect(readDiscoveryIgnored('123456', fakeStorage)).toEqual([])
    writeDiscoveryIgnored('123456', ['10001', '10002', '10001'], fakeStorage)
    expect(readDiscoveryIgnored('123456', fakeStorage)).toEqual(['10001', '10002'])
    expect(store.has('quickquip:member-discovery-ignored:123456')).toBe(true)
  })

  it('computes expected version and source badges cleanly', () => {
    expect(memberExpectedVersion({ version: 4, override_version: null })).toBe(4)
    expect(memberExpectedVersion({ version: 4, override_version: 2 })).toBe(2)
    expect(formatFactSourceBadge('archivist', 'chat_evidence')).toBe('Archivist · 对话实证')
  })
})

describe('api/memberProfiles contract', () => {
  const fetchMock = vi.fn()

  beforeEach(() => {
    fetchMock.mockReset()
    vi.stubGlobal('fetch', fetchMock)
  })

  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('builds query strings for listMemberProfiles and preserves explicit null on patchMemberProfile', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ scope: '123456', revision: 7, total: 0, items: [] }), { status: 200 }),
    )
    await listMemberProfiles({ scope: '123456', q: '张三', account_kind: 'person', status: 'active' })
    expect(String(fetchMock.mock.calls[0]?.[0])).toContain(
      '/api/member-profiles?scope=123456&q=%E5%BC%A0%E4%B8%89&account_kind=person&status=active',
    )

    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ ok: true, member: makeMember() }), { status: 200 }),
    )
    const patched = await patchMemberProfile('m_001', {
      scope: '123456',
      expected_version: 2,
      canonical_name: null,
    })
    expect(patched.id).toBe('m_001')
    expect(patched.qq_ids).toEqual(['10001'])
    const [, init] = fetchMock.mock.calls[1]!
    expect((init as RequestInit).method).toBe('PATCH')
    expect(JSON.parse(String((init as RequestInit).body))).toEqual({
      scope: '123456',
      expected_version: 2,
      canonical_name: null,
    })
  })
})

describe('MemberProfilesView 3-tab workflow', () => {
  const fetchMock = vi.fn()

  beforeEach(() => {
    fetchMock.mockReset()
    window.localStorage.clear()
    vi.stubGlobal('fetch', fetchMock)
    const memberOverridden = makeMember()
    const memberHidden = makeMember({
      id: 'm_002',
      canonical_name: '已隐藏成员',
      is_override_deleted: true,
      is_hidden_in_scope: true,
      qq_ids: ['10002'],
      primary_qq: '10002',
    })
    const memberZeroQQ = makeMember({
      id: 'm_003',
      owner_scope: '123456',
      canonical_name: '无QQ成员',
      has_override: false,
      override_version: null,
      inherited: null,
      is_override_deleted: false,
      qq_ids: [],
      primary_qq: null,
      qq_bindings: [],
      aliases: [],
      facts: [],
      active_fact_count: 0,
    })

    fetchMock.mockImplementation(async (url: string, init?: RequestInit) => {
      const u = String(url)
      if (u.includes('/api/member-profiles/scopes')) {
        return new Response(
          JSON.stringify({
            scopes: [
              { scope: 'global', label: '全局档案', global: true, member_count: 2 },
              { scope: '123456', label: '123456', global: false, member_count: 3 },
            ],
          }),
          { status: 200 },
        )
      }
      if (u.includes('/api/member-profiles/discovery/123456/20001/recent-messages')) {
        return new Response(
          JSON.stringify({
            scope: '123456',
            qq_id: '20001',
            items: [
              {
                message_id: 'm1',
                sender_name: '阿伟',
                content: '今天代码又跑通了',
                created_at: '2026-11-10 12:00',
              },
            ],
          }),
          { status: 200 },
        )
      }
      if (u.includes('/api/member-profiles/discovery')) {
        return new Response(
          JSON.stringify({
            scope: '123456',
            min_messages: 5,
            items: [
              { qq_id: '20001', display_name: '阿伟', msg_count: 42 },
              { qq_id: '20002', display_name: '路人甲', msg_count: 12 },
            ],
          }),
          { status: 200 },
        )
      }
      if (u.includes('/api/member-profiles/import/preview')) {
        return new Response(
          JSON.stringify({
            scope_key: 'global',
            mode: 'merge',
            dry_run: true,
            format_version: 'v2',
            created: 1,
            updated: 0,
            overridden: 0,
            deleted: 0,
            skipped: 0,
            warnings: ['演示警告'],
            items: [{ action: 'create', canonical_name: '新人', member_id: '', qq_ids: ['30001'], detail: '' }],
          }),
          { status: 200 },
        )
      }
      if (u.includes('/api/member-profiles/m_001') && (!init?.method || init.method === 'GET')) {
        return new Response(JSON.stringify({ member: memberOverridden }), { status: 200 })
      }
      if (u.includes('/api/member-profiles/m_001') && init?.method === 'PATCH') {
        return new Response(
          JSON.stringify({
            ok: true,
            member: {
              ...memberOverridden,
              canonical_name: '全局张三',
              override_version: 3,
              inherited: {
                ...memberOverridden.inherited!,
                canonical_name_overridden: false,
              },
            },
          }),
          { status: 200 },
        )
      }
      if (u.includes('/api/member-profiles?')) {
        return new Response(
          JSON.stringify({
            scope: '123456',
            revision: 9,
            total: 3,
            items: [memberOverridden, memberHidden, memberZeroQQ],
          }),
          { status: 200 },
        )
      }
      return new Response(JSON.stringify({ ok: true }), { status: 200 })
    })
  })

  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('distinguishes hidden override vs 0-QQ, reverts inherited field via null PATCH, and supports localStorage ignore + lazy recent messages', async () => {
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/members', component: MemberProfilesView }],
    })
    await router.push('/members')
    await router.isReady()

    const wrapper = mount(MemberProfilesView, { global: { plugins: [router] } })
    await flushPromises()

    // Tab 1 distinguishes is_override_deleted vs 0-QQ
    expect(wrapper.text()).toContain('本群已隐藏')
    expect(wrapper.text()).toContain('0 活跃 QQ')

    // Switch scope to group 123456 and open m_001 drawer
    await wrapper.get('select[aria-label="选择作用域"]').setValue('123456')
    await flushPromises()
    await wrapper.findAll('tr.member-row')[0]!.trigger('click')
    await flushPromises()

    // Drawer displays .field--overridden, fact source badge, and per-field revert sending explicit null
    expect(wrapper.findAll('.field--overridden').length).toBeGreaterThanOrEqual(2)
    expect(wrapper.text()).toContain('Archivist · 对话实证')
    expect(wrapper.text()).toContain('msg:msg_7788')
    const revertBtn = wrapper.findAll('button.revert-link')[0]!
    await revertBtn.trigger('click')
    await flushPromises()
    const patchCall = fetchMock.mock.calls.find(
      ([u, init]) => String(u).includes('/api/member-profiles/m_001') && (init as RequestInit)?.method === 'PATCH',
    )
    expect(patchCall).toBeDefined()
    expect(JSON.parse(String((patchCall![1] as RequestInit).body))).toEqual({
      scope: '123456',
      expected_version: 2,
      canonical_name: null,
    })

    // Close drawer and switch to Tab 2 (待建档发现)
    await wrapper.get('button[title="关闭"]').trigger('click')
    await wrapper.findAll('button[role="tab"]')[1]!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('20001')
    expect(wrapper.text()).toContain('20002')

    // Lazy load recent messages for 20001
    const recentBtn = wrapper.findAll('button').find(b => b.text().includes('查看最近发言'))!
    await recentBtn.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('今天代码又跑通了')

    // Ignore 20002 -> saved in localStorage only (no backend POST/DELETE)
    const beforeCallCount = fetchMock.mock.calls.length
    const ignoreBtns = wrapper.findAll('button').filter(b => b.text().trim() === '忽略')
    await ignoreBtns[1]!.trigger('click')
    await flushPromises()
    expect(fetchMock.mock.calls.length).toBe(beforeCallCount)
    expect(readDiscoveryIgnored('123456')).toEqual(['20002'])
    expect(wrapper.text()).not.toContain('20002')

    // One-click create prefills QQ & display name
    const quickCreateBtn = wrapper.findAll('button').find(b => b.text().includes('一键建档'))!
    await quickCreateBtn.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('新建成员档案')

    // Switch to Tab 3 (导入导出) and preview YAML
    await wrapper.get('button[title="关闭"]').trigger('click')
    await wrapper.findAll('button[role="tab"]')[2]!.trigger('click')
    await flushPromises()
    const yamlInput = wrapper.findAll('textarea')[0]!
    await yamlInput.setValue('schema_version: 2\nmembers: []\n')
    const previewBtn = wrapper.findAll('button').find(b => b.text().includes('预览差异'))!
    await previewBtn.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('新建 1')
    expect(wrapper.text()).toContain('演示警告')

    // Editing YAML invalidates stale preview
    await yamlInput.setValue('schema_version: 2\nmembers:\n  - canonical_name: B\n')
    await flushPromises()
    expect(wrapper.text()).not.toContain('演示警告')

    wrapper.unmount()
  })
})

describe('SubAgentsConfigPanel & MemberProfilesConfigPanel', () => {
  it('edits settings.subagents + roles.archivist and roles.auto_dream while preserving sibling roles', async () => {
    const store = createLlmConfigStore({} as unknown as typeof llmApi)
    store.accept({
      revision: 1,
      document: {
        format_version: 3,
        providers: [{ id: 'p1', enabled: true, models: [{ model: 'm-fast' }] }],
        settings: {
          member_profiles: { enabled: true, archivist_write_enabled: true, envelope_max_participants: 6 },
          subagents: {
            enabled: true,
            default_provider_id: '',
            default_model: '',
            default_reasoning_effort: '',
            timeout_seconds: 30,
            max_model_calls: 5,
            max_tool_calls: 10,
            max_input_tokens: 24000,
            max_total_tokens: 64000,
            max_concurrent_global: 4,
            max_concurrent_per_scope: 1,
            roles: { future_role: { enabled: true } },
          },
        },
      },
    })

    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/llm-config', component: { template: '<div />' } },
        { path: '/members', component: { template: '<div />' } },
      ],
    })
    await router.push('/llm-config')
    await router.isReady()

    const Host = defineComponent({
      setup() {
        provideLlmConfigStore(store)
        return () => h('div', [h(MemberProfilesConfigPanel), h(SubAgentsConfigPanel)])
      },
    })

    const wrapper = mount(Host, { global: { plugins: [router] } })
    await flushPromises()

    expect(wrapper.text()).toContain('成员档案')
    expect(wrapper.text()).toContain('Archivist 角色覆盖')
    expect(wrapper.text()).toContain('roles.auto_dream')

    // Change Archivist role timeout override
    const timeoutInput = wrapper.find<HTMLInputElement>('input[placeholder="默认 18 秒"]')
    await timeoutInput.setValue('25')
    await flushPromises()
    const subagentsDoc = (store.document.value?.settings as Record<string, unknown>)?.subagents as Record<string, unknown>
    const rolesDoc = subagentsDoc.roles as Record<string, Record<string, unknown>>
    expect(rolesDoc.archivist?.timeout_seconds).toBe(25)
    expect(rolesDoc.future_role).toEqual({ enabled: true })

    wrapper.unmount()
  })
})

describe('LlmAboutView vocab-only & GroupSettingsView member profile switches', () => {
  const fetchMock = vi.fn()

  beforeEach(() => {
    fetchMock.mockReset()
    vi.stubGlobal('fetch', fetchMock)
  })

  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('LlmAboutView shows migration banner to /members and saves empty vocab.yaml cleanly', async () => {
    fetchMock.mockImplementation(async (url: string, init?: RequestInit) => {
      const u = String(url)
      if (u.endsWith('/api/llm-about')) {
        return new Response(
          JSON.stringify({
            base_path: 'llm_about',
            scopes: [
              {
                scope: 'global',
                label: '全局词表',
                global: true,
                path: 'llm_about/',
                files: [{ scope: 'global', kind: 'vocab', filename: 'vocab.yaml', label: '词表', path: 'llm_about/vocab.yaml', exists: true }],
                existing_files: 1,
                total_files: 1,
              },
            ],
            kinds: [{ kind: 'vocab', filename: 'vocab.yaml', label: '词表', description: '' }],
          }),
          { status: 200 },
        )
      }
      if (u.includes('/api/llm-about/global/vocab') && (!init?.method || init.method === 'GET')) {
        return new Response(JSON.stringify({ scope: 'global', kind: 'vocab', content: '部分黑话解析:\n  foo: bar\n', missing: false }), { status: 200 })
      }
      if (u.includes('/api/llm-about/global/vocab') && init?.method === 'PUT') {
        return new Response(JSON.stringify({ ok: true }), { status: 200 })
      }
      return new Response(JSON.stringify({ ok: true }), { status: 200 })
    })

    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/llm-about', component: LlmAboutView },
        { path: '/members', component: { template: '<div />' } },
      ],
    })
    await router.push('/llm-about')
    await router.isReady()

    const wrapper = mount(LlmAboutView, { global: { plugins: [router] } })
    await flushPromises()

    expect(wrapper.text()).toContain('群黑话词表')
    expect(wrapper.text()).toContain('前往成员档案')
    expect(wrapper.text()).not.toContain('identities.yaml')

    await wrapper.get('textarea.yaml-editor').setValue('{}')
    const saveBtn = wrapper.findAll('button').find(b => b.text().trim() === '保存')!
    await saveBtn.trigger('click')
    await flushPromises()
    const putCall = fetchMock.mock.calls.find(
      ([u, init]) => String(u).includes('/api/llm-about/global/vocab') && (init as RequestInit)?.method === 'PUT',
    )
    expect(putCall).toBeDefined()
    expect(JSON.parse(String((putCall![1] as RequestInit).body))).toEqual({ content: '{}' })

    wrapper.unmount()
  })

  it('GroupSettingsView exposes member profile switches only for numeric groups and hides them for private scopes', async () => {
    fetchMock.mockImplementation(async (url: string) => {
      const u = String(url)
      if (u.includes('/api/group-settings/options')) {
        return new Response(
          JSON.stringify({
            providers: [],
            personas: [],
            defaults: { member_profiles_enabled: true, member_profiles_archivist_write_enabled: true },
            load_error: null,
          }),
          { status: 200 },
        )
      }
      if (u.endsWith('/api/group-settings')) {
        return new Response(
          JSON.stringify({
            groups: [
              { group_id: '123456', type: 'group', member_profiles_enabled: null, member_profiles_archivist_write_enabled: null, updated_at: null },
              { group_id: 'private:99999', type: 'private', session_active: true, member_profiles_enabled: null, member_profiles_archivist_write_enabled: null, updated_at: null },
            ],
          }),
          { status: 200 },
        )
      }
      return new Response(
        JSON.stringify({
          member_profiles_enabled: null,
          member_profiles_archivist_write_enabled: null,
        }),
        { status: 200 },
      )
    })

    const wrapper = mount(GroupSettingsView, { global: { stubs: { UiPageHeader: true } } })
    await flushPromises()

    // Select numeric group
    await wrapper.findAll('button.group-item')[0]!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('成员档案开关')
    expect(wrapper.text()).toContain('对话自动维护档案（Archivist）')

    // Select private scope -> hidden
    await wrapper.findAll('button.group-item')[1]!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).not.toContain('成员档案开关')
    expect(wrapper.text()).not.toContain('对话自动维护档案（Archivist）')

    wrapper.unmount()
  })
})
