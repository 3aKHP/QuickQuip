import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'
import StringListEditor from '@/components/llm-config/StringListEditor.vue'
import McpPanel from '@/components/llm-config/McpPanel.vue'
import CapabilityPacksPanel from '@/components/llm-config/CapabilityPacksPanel.vue'
import LlmConfigView from '@/views/LlmConfigView.vue'
import { createLlmConfigStore, getLlmConfigStore, LLM_CONFIG_STORE } from '@/composables/useLlmConfigStore'
import type * as llmApi from '@/api/llmConfiguration'
import type { McpDashboardResponse } from '@/api/mcpDashboard'
import type { JsonObject } from '@/lib/llmConfig'

const fetchMcpDashboardMock = vi.fn<() => Promise<McpDashboardResponse>>()
const listSkillsMock = vi.fn()

const llmConfigApiMocks = {
  fetchLlmConfiguration: vi.fn(),
  fetchLlmConfigMetadata: vi.fn(),
  fetchLlmConfigStatus: vi.fn(),
  fetchLlmConfigHistory: vi.fn(),
  fetchLlmConfigOperations: vi.fn(),
  fetchLlmConfigEnvironment: vi.fn(),
}

vi.mock('@/api/llmConfiguration', () => ({
  fetchLlmConfiguration: (...args: unknown[]) => llmConfigApiMocks.fetchLlmConfiguration(...args),
  fetchLlmConfigMetadata: (...args: unknown[]) => llmConfigApiMocks.fetchLlmConfigMetadata(...args),
  fetchLlmConfigStatus: (...args: unknown[]) => llmConfigApiMocks.fetchLlmConfigStatus(...args),
  fetchLlmConfigHistory: (...args: unknown[]) => llmConfigApiMocks.fetchLlmConfigHistory(...args),
  fetchLlmConfigOperations: (...args: unknown[]) => llmConfigApiMocks.fetchLlmConfigOperations(...args),
  fetchLlmConfigEnvironment: (...args: unknown[]) => llmConfigApiMocks.fetchLlmConfigEnvironment(...args),
}))

vi.mock('@/api/mcpDashboard', () => ({
  fetchMcpDashboard: () => fetchMcpDashboardMock(),
}))

vi.mock('@/api/skills', () => ({
  listSkills: () => listSkillsMock(),
}))

function makeStore(settings: JsonObject, opts: { draftRev?: number; publishedRev?: number } = {}) {
  const api = {
    fetchLlmConfigEnvironment: vi.fn(async () => ({ available: false, stale: false, variables: [] })),
    fetchLlmConfiguration: vi.fn(async () => ({
      revision: opts.draftRev ?? 1,
      document: { providers: [], settings },
    })),
    fetchLlmConfigMetadata: vi.fn(async () => ({
      protocols: ['openai'],
      client_fingerprints: [],
      settings: {
        mcp: { enabled: { type: 'boolean', default: false } },
        capability_packs: {
          enabled: { type: 'boolean', default: false },
          timeout_seconds: { type: 'integer', default: 90 },
          max_model_calls: { type: 'integer', default: 8 },
          max_tool_calls: { type: 'integer', default: 20 },
          allow_passive: { type: 'boolean', default: false },
        },
        runtime: { tool_calling_enabled: { type: 'boolean', default: true } },
        tools: { enabled_mode: { type: 'string', default: 'append' } },
        auto_search: { enabled: { type: 'boolean', default: false } },
        skills: { enabled: { type: 'boolean', default: true } },
      },
    })),
    fetchLlmConfigStatus: vi.fn(async () => ({
      schema_version: 4,
      draft_revision: opts.draftRev ?? 1,
      draft_version: { saved_at: 1797810000, note: '' },
      published_revision: opts.publishedRev ?? 1,
      published_version: { saved_at: 1797810000, note: '' },
      bot: { loaded_revision: opts.publishedRev ?? 1, stale: false, components: {} },
    })),
    listLlmConfigOperations: vi.fn(async () => ({ items: [] })),
  } as unknown as typeof llmApi

  const store = createLlmConfigStore(api)
  store.metadata.value = {
    protocols: ['openai'],
    client_fingerprints: [],
    settings: {
      mcp: { enabled: { type: 'boolean', default: false } },
      capability_packs: {
        enabled: { type: 'boolean', default: false },
        timeout_seconds: { type: 'integer', default: 90 },
        max_model_calls: { type: 'integer', default: 8 },
        max_tool_calls: { type: 'integer', default: 20 },
        allow_passive: { type: 'boolean', default: false },
      },
    },
  }
  store.status.value = {
    schema_version: 4,
    draft_revision: opts.draftRev ?? 1,
    draft_version: { saved_at: 1797810000, note: '新接入' },
    published_revision: opts.publishedRev ?? 1,
    published_version: { saved_at: 1797800000, note: '' },
    bot: { loaded_revision: opts.publishedRev ?? 1, stale: false, components: {} },
  } as unknown as typeof store.status.value
  store.accept({
    revision: opts.draftRev ?? 1,
    document: { providers: [], settings },
  })
  return store
}

afterEach(() => {
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  fetchMcpDashboardMock.mockReset()
  listSkillsMock.mockReset()
})

describe('StringListEditor batch input', () => {
  it('splits comma/semicolon/newline values when splitCommas is enabled and deduplicates', async () => {
    const wrapper = mount(StringListEditor, {
      props: { modelValue: ['ef_search'], splitCommas: true },
    })
    const input = wrapper.get('input')
    await input.setValue('ef_catalog, ef_story，ef_search; ef_document')
    await wrapper.get('form').trigger('submit')

    expect(wrapper.emitted('update:modelValue')?.[0]?.[0]).toEqual([
      'ef_search',
      'ef_catalog',
      'ef_story',
      'ef_document',
    ])
    wrapper.unmount()
  })

  it('adds multi-line pasted values immediately on paste', async () => {
    const wrapper = mount(StringListEditor, {
      props: { modelValue: ['a'], splitCommas: false },
    })
    await wrapper.get('input').trigger('paste', {
      clipboardData: { getData: () => 'b\nc\na\n' },
    })
    expect(wrapper.emitted('update:modelValue')?.[0]?.[0]).toEqual(['a', 'b', 'c'])
    wrapper.unmount()
  })

  it('preserves commas inside a single item when splitCommas is false', async () => {
    const wrapper = mount(StringListEditor, {
      props: { modelValue: [], splitCommas: false },
    })
    await wrapper.get('input').setValue('--mount=type=bind,src=/a,dst=/b')
    await wrapper.get('form').trigger('submit')
    expect(wrapper.emitted('update:modelValue')?.[0]?.[0]).toEqual(['--mount=type=bind,src=/a,dst=/b'])
    wrapper.unmount()
  })
})

describe('McpPanel master-detail UX', () => {
  it('shows one detail pane at a time, creates http servers selected immediately, and supports quick actions', async () => {
    fetchMcpDashboardMock.mockResolvedValue({
      servers: [
        {
          id: 'endfield',
          transport: 'http',
          enabled: true,
          connected: true,
          tool_count: 2,
          discovered_count: 2,
          registered_count: 2,
          main_admitted_count: 0,
          error: null,
          detail: 'Endfield_Wiki_Assistant 0.5.2',
          negotiation: 'legacy',
          era: 'legacy',
          negotiated_protocol_version: '2025-03-26',
          tools: [
            { name: 'ef_search', tool_name: 'ef_search', alias: 'mcp_ef_search', description: '搜索文本' },
            { name: 'ef_catalog', tool_name: 'ef_catalog', alias: 'mcp_ef_catalog', description: '浏览目录' },
          ],
        },
      ],
      surface: null,
    })

    const store = makeStore({
      mcp: {
        enabled: true,
        servers: [
          { id: 'prts_wiki', enabled: true, transport: 'http', url: 'https://example.com/prts/mcp', headers: {} },
          { id: 'endfield', enabled: true, transport: 'http', url: 'https://example.com/endfield/mcp', headers: {} },
        ],
      },
      capability_packs: {
        enabled: true,
        packs: [{ id: 'prts_wiki', mcp_server_id: 'prts_wiki', allowed_tools: ['search'] }],
      },
    })

    const wrapper = mount(McpPanel, {
      global: { provide: { [LLM_CONFIG_STORE as symbol]: store } },
    })
    await flushPromises()

    // Master-detail: sidebar shows 2 items, detail pane shows only 1 server ID input
    expect(wrapper.findAll('.mcp-item')).toHaveLength(2)
    expect(wrapper.findAll('#mcp-server-id-input')).toHaveLength(1)
    expect((wrapper.get('#mcp-server-id-input').element as HTMLInputElement).value).toBe('prts_wiki')

    // Existing pack link button emits open-pack
    const openPackBtn = wrapper.findAll('button').find(b => b.text().includes('查看能力包'))
    expect(openPackBtn).toBeDefined()
    await openPackBtn!.trigger('click')
    expect(wrapper.emitted('open-pack')?.[0]).toEqual(['prts_wiki'])

    // Switch to second server (endfield)
    await wrapper.findAll('.mcp-item')[1]!.trigger('click')
    expect((wrapper.get('#mcp-server-id-input').element as HTMLInputElement).value).toBe('endfield')

    // Quick Bearer header insertion
    const bearerBtn = wrapper.findAll('button').find(b => b.text().includes('插入 Bearer 鉴权头'))
    expect(bearerBtn).toBeDefined()
    await bearerBtn!.trigger('click')
    const serversAfterBearer = ((store.document.value?.settings as JsonObject).mcp as JsonObject).servers as JsonObject[]
    expect((serversAfterBearer[1]!.headers as JsonObject).Authorization).toBe('Bearer ${MCP_TOKEN}')

    // One-click fill include_tools from live discovered tools
    const fillBtn = wrapper.findAll('button').find(b => b.text().includes('填入当前已发现的 2 个工具'))
    expect(fillBtn).toBeDefined()
    await fillBtn!.trigger('click')
    const serversAfterFill = ((store.document.value?.settings as JsonObject).mcp as JsonObject).servers as JsonObject[]
    expect(serversAfterFill[1]!.include_tools).toEqual(['ef_search', 'ef_catalog'])

    // Quick create capability pack emits serverId + live toolNames
    const createPackBtn = wrapper.findAll('button').find(b => b.text().includes('新建能力包'))
    expect(createPackBtn).toBeDefined()
    await createPackBtn!.trigger('click')
    expect(wrapper.emitted('create-pack')?.[0]?.[0]).toEqual({
      serverId: 'endfield',
      toolNames: ['ef_search', 'ef_catalog'],
    })

    // Clicking "添加服务" appends an HTTP server and immediately selects it
    const addBtn = wrapper.findAll('button').find(b => b.text().includes('添加服务'))
    await addBtn!.trigger('click')
    const serversAfterAdd = ((store.document.value?.settings as JsonObject).mcp as JsonObject).servers as JsonObject[]
    expect(serversAfterAdd).toHaveLength(3)
    expect(serversAfterAdd[2]!.transport).toBe('http')
    expect((wrapper.get('#mcp-server-id-input').element as HTMLInputElement).value).toBe('')

    wrapper.unmount()
  })

  it('keeps filter details open when removing the last filter item and avoids remount on unrelated edits', async () => {
    fetchMcpDashboardMock.mockResolvedValue({ servers: [], surface: null })
    const store = makeStore({
      mcp: {
        enabled: true,
        servers: [
          { id: 'endfield', enabled: true, transport: 'http', url: 'https://example.com/ef', headers: {}, include_tools: ['ef_search'] },
        ],
      },
      capability_packs: { enabled: true, packs: [] },
    })
    const wrapper = mount(McpPanel, {
      global: { provide: { [LLM_CONFIG_STORE as symbol]: store } },
    })
    await flushPromises()

    const detailsEl = wrapper.get<HTMLDetailsElement>('.filter-details')
    expect(detailsEl.attributes('open')).toBeDefined()

    // Add a blank uncommitted KeyValueEditor row, then toggle global MCP enabled and mutate another section
    const addHeaderBtn = wrapper.findAll('button').find(b => b.text().includes('添加一行'))
    await addHeaderBtn!.trigger('click')
    expect(wrapper.findAll('.kv-editor__row')).toHaveLength(1)

    const globalToggle = wrapper.get<HTMLInputElement>('input[role="switch"][aria-label="启用 MCP 工具服务"]')
    await globalToggle.setValue(false)
    store.updateSettingsSection('tools', { enabled_mode: 'append' })
    await flushPromises()
    // Detail pane was NOT remounted: uncommitted blank header row survives
    expect(wrapper.findAll('.kv-editor__row')).toHaveLength(1)

    // Removing the last include_tools chip keeps filter-details open mid-edit
    await wrapper.get('button[aria-label="移除 ef_search"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('.filter-details').attributes('open')).toBeDefined()

    wrapper.unmount()
  })
})

describe('CapabilityPacksPanel master-detail UX', () => {
  it('uses dropdown for MCP server, collapses manual list when online, toggles installed skills, and confirms deletion', async () => {
    fetchMcpDashboardMock.mockResolvedValue({
      servers: [
        {
          id: 'endfield',
          transport: 'http',
          enabled: true,
          connected: true,
          tool_count: 2,
          error: null,
          detail: 'Endfield 0.5.2',
          tools: [
            { name: 'ef_search', alias: 'mcp_ef_search', description: '搜索文本' },
            { name: 'ef_catalog', alias: 'mcp_ef_catalog', description: '浏览目录' },
          ],
        },
      ],
      surface: null,
    })
    listSkillsMock.mockResolvedValue({
      skills: [
        { name: 'knowledge-base', ok: true, description: '知识库指导' },
        { name: 'broken-skill', ok: false, description: '损坏' },
      ],
    })

    const store = makeStore({
      mcp: {
        enabled: true,
        servers: [
          { id: 'prts_wiki', enabled: true, transport: 'http', url: 'https://example.com/prts' },
          { id: 'endfield', enabled: true, transport: 'http', url: 'https://example.com/ef' },
        ],
      },
      capability_packs: {
        enabled: true,
        timeout_seconds: 90,
        max_model_calls: 8,
        max_tool_calls: 20,
        packs: [
          {
            id: 'endfield',
            mcp_server_id: 'endfield',
            description: '终末地',
            enabled: true,
            hide_from_main: true,
            max_tools: 32,
            instructions: '',
            skills: [],
            allowed_tools: ['ef_search'],
          },
        ],
      },
    })

    const wrapper = mount(CapabilityPacksPanel, {
      global: { provide: { [LLM_CONFIG_STORE as symbol]: store } },
    })
    await flushPromises()

    // Global budget settings are collapsed by default
    expect(wrapper.get('.packs-global-details').attributes('open')).toBeUndefined()

    // MCP server ID uses a <select> listing configured servers
    const serverSelect = wrapper.get<HTMLSelectElement>('#pack-server-select')
    expect(serverSelect.element.tagName).toBe('SELECT')
    expect(serverSelect.findAll('option').map(o => o.element.value)).toEqual(['', 'prts_wiki', 'endfield'])

    // Online server renders checklist and hides redundant StringListEditor inside closed <details>
    expect(wrapper.findAll('.pack-tool')).toHaveLength(2)
    expect(wrapper.get('.manual-tools-details').attributes('open')).toBeUndefined()

    // Installed healthy skill appears as clickable toggle chip
    const skillChips = wrapper.findAll('.skill-chip')
    expect(skillChips).toHaveLength(1)
    expect(skillChips[0]!.text()).toContain('knowledge-base')
    await skillChips[0]!.trigger('click')
    const packsAfterSkill = ((store.document.value?.settings as JsonObject).capability_packs as JsonObject).packs as JsonObject[]
    expect(packsAfterSkill[0]!.skills).toEqual(['knowledge-base'])

    // Add pack immediately selects the newly created pack
    const addBtn = wrapper.findAll('button').find(b => b.text().includes('新增能力包'))
    await addBtn!.trigger('click')
    expect(wrapper.findAll('.pack-item')).toHaveLength(2)
    expect((wrapper.get('#pack-id-input').element as HTMLInputElement).value).toBe('')

    // Delete pack asks for confirmation
    const confirmSpy = vi.fn().mockReturnValueOnce(false).mockReturnValueOnce(true)
    vi.stubGlobal('confirm', confirmSpy)
    const delBtn = wrapper.findAll('button').find(b => b.text().includes('删除能力包'))
    await delBtn!.trigger('click')
    expect(confirmSpy).toHaveBeenCalledTimes(1)
    expect(wrapper.findAll('.pack-item')).toHaveLength(2)

    await delBtn!.trigger('click')
    expect(confirmSpy).toHaveBeenCalledTimes(2)
    expect(wrapper.findAll('.pack-item')).toHaveLength(1)

    // Toggling global capability_packs.enabled must NOT remount detail pane (preserves toolSearch)
    const searchInput = wrapper.get<HTMLInputElement>('.tool-picker-bar__search')
    await searchInput.setValue('ef_search')
    const globalToggle = wrapper.get<HTMLInputElement>('input[role="switch"][aria-label="启用能力包委派"]')
    await globalToggle.setValue(false)
    await flushPromises()
    expect(wrapper.get<HTMLInputElement>('.tool-picker-bar__search').element.value).toBe('ef_search')

    wrapper.unmount()
  })
})

describe('LlmConfigView tools sub-tabs and sticky apply bar', () => {
  it('defaults tools section to mcp tab, offers dedicated packs tab, creates pack from MCP, and shows sticky apply bar when out of sync', async () => {
    fetchMcpDashboardMock.mockResolvedValue({
      servers: [
        {
          id: 'endfield',
          transport: 'http',
          enabled: true,
          connected: true,
          tool_count: 1,
          error: null,
          detail: 'Endfield 0.5.2',
          tools: [{ name: 'ef_search', alias: 'mcp_ef_search', description: '搜索' }],
        },
      ],
      surface: null,
    })
    listSkillsMock.mockResolvedValue({ skills: [] })
    llmConfigApiMocks.fetchLlmConfiguration.mockResolvedValue({
      revision: 5,
      document: {
        providers: [],
        settings: {
          mcp: {
            enabled: true,
            servers: [{ id: 'endfield', enabled: true, transport: 'http', url: 'https://example.com/ef/mcp', headers: {} }],
          },
          capability_packs: { enabled: true, packs: [] },
        },
      },
    })
    llmConfigApiMocks.fetchLlmConfigMetadata.mockResolvedValue({
      protocols: ['openai'],
      client_fingerprints: [],
      settings: {
        mcp: { enabled: { type: 'boolean', default: false } },
        capability_packs: { enabled: { type: 'boolean', default: false } },
        runtime: { tool_calling_enabled: { type: 'boolean', default: true } },
        tools: { enabled_mode: { type: 'string', default: 'append' } },
        auto_search: { enabled: { type: 'boolean', default: false } },
        skills: { enabled: { type: 'boolean', default: true } },
      },
    })
    llmConfigApiMocks.fetchLlmConfigStatus.mockResolvedValue({
      schema_version: 4,
      draft_revision: 5,
      draft_version: { saved_at: 1797810000, note: '新增终末地' },
      published_revision: 4,
      published_version: { saved_at: 1797800000, note: '' },
      bot: { loaded_revision: 4, stale: false, components: {} },
    })
    llmConfigApiMocks.fetchLlmConfigHistory.mockResolvedValue({ snapshots: [] })
    llmConfigApiMocks.fetchLlmConfigOperations.mockResolvedValue({ operations: [] })
    llmConfigApiMocks.fetchLlmConfigEnvironment.mockResolvedValue({ available: false, stale: false, variables: [] })

    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/llm-config', component: LlmConfigView }],
    })
    await router.push('/llm-config?section=tools')
    await router.isReady()

    const wrapper = mount(LlmConfigView, {
      global: { plugins: [router] },
    })
    await flushPromises()

    // Dedicated sub-tabs present and 'MCP 服务与状态' is active by default
    const subtabs = wrapper.findAll('.section-subtab')
    expect(subtabs.map(t => t.text())).toEqual(['MCP 服务与状态', '能力包', '工具与搜索', 'Skill 运行时', '表情包', 'SubAgent', '全部视图'])
    expect(subtabs[0]!.classes()).toContain('active')

    // Saved draft (rev 5) != published (rev 4) => sticky bottom bar offers '应用到 Bot' without scrolling to top
    const stickyBar = wrapper.get('.unsaved-bar')
    expect(stickyBar.text()).toContain('尚未应用到 Bot')
    expect(stickyBar.text()).toContain('应用到 Bot')

    // Clicking '新建能力包' from McpPanel switches directly to '能力包' sub-tab and pre-populates the new pack
    const createPackBtn = wrapper.findAll('button').find(b => b.text().includes('新建能力包'))
    expect(createPackBtn).toBeDefined()
    await createPackBtn!.trigger('click')
    await flushPromises()

    expect(wrapper.findAll('.section-subtab')[1]!.classes()).toContain('active')
    expect((wrapper.get('#pack-id-input').element as HTMLInputElement).value).toBe('endfield')
    expect((wrapper.get('#pack-server-select').element as HTMLSelectElement).value).toBe('endfield')

    // Now dirty => sticky bottom bar switches to '保存草稿'
    expect(wrapper.get('.unsaved-bar').text()).toContain('草稿有未保存修改')
    expect(wrapper.get('.unsaved-bar').text()).toContain('保存草稿')

    // Clean draft with null status (before /status resolves or after /status failure) hides sticky bar
    const singleton = getLlmConfigStore(llmConfigApiMocks as unknown as typeof llmApi)
    singleton.accept({ revision: 5, document: singleton.document.value! })
    singleton.status.value = null
    await flushPromises()
    expect(wrapper.find('.unsaved-bar').exists()).toBe(false)

    wrapper.unmount()
  })
})
