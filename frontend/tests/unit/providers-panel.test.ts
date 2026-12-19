import { mount } from '@vue/test-utils'
import { expect, it, vi } from 'vitest'
import ProvidersPanel from '@/components/llm-config/ProvidersPanel.vue'
import { createLlmConfigStore, LLM_CONFIG_STORE } from '@/composables/useLlmConfigStore'
import type * as apiModule from '@/api/llmConfiguration'
import type { JsonObject } from '@/lib/llmConfig'

function createTestStore(providers: JsonObject[]) {
  const api = {
    fetchLlmConfigEnvironment: vi.fn(async () => ({ available: false, stale: false, variables: [] })),
  } as unknown as typeof apiModule
  const store = createLlmConfigStore(api)
  store.metadata.value = {
    protocols: ['openai', 'openai_responses'],
    client_fingerprints: [
      { id: 'default', label: '协议默认', protocols: ['openai', 'openai_responses'], supports_pack_cache: true },
    ],
  }
  store.environment.value = { available: false, stale: false, variables: [] }
  store.accept({
    revision: 1,
    document: {
      providers,
      settings: { runtime: { default_provider: String(providers[0]?.id ?? '') } },
    },
  })
  return store
}

it('renders Responses toggles as minimalist SettingField rows without nested labels', async () => {
  const store = createTestStore([
    {
      id: 'openai-main',
      protocol: 'openai_responses',
      client_fingerprint: 'default',
      parameters: { responses_profile: 'codex-relay-hosted-tools' },
      models: [{ model: 'gpt-5', enabled: true, vision: true }],
    },
  ])
  const wrapper = mount(ProvidersPanel, {
    global: { provide: { [LLM_CONFIG_STORE as symbol]: store } },
  })

  expect(wrapper.find('label label').exists()).toBe(false)

  const toggleList = wrapper.get('.toggle-list')
  const rows = toggleList.findAll('.setting-field--row')
  expect(rows).toHaveLength(3)
  expect(toggleList.find('small').exists()).toBe(false)
  expect(toggleList.findAll('.ui-info-tip')).toHaveLength(3)

  const packCache = wrapper.get<HTMLInputElement>('input[role="switch"][aria-label="能力包跨任务缓存复用"]')
  const imageGen = wrapper.get<HTMLInputElement>('input[role="switch"][aria-label="Responses 托管生图"]')
  const hostedSearch = wrapper.get<HTMLInputElement>('input[role="switch"][aria-label="Responses 托管联网搜索"]')

  expect(packCache.element.checked).toBe(false)
  expect(imageGen.element.checked).toBe(true)
  expect(hostedSearch.element.checked).toBe(true)

  await packCache.setValue(true)
  await imageGen.setValue(false)
  await hostedSearch.setValue(false)

  const provider = (store.document.value?.providers as JsonObject[])[0]!
  expect(provider.responses_capability_pack_cache).toBe(true)
  expect(provider.responses_image_generation).toBe(false)
  expect(provider.responses_hosted_search).toBe(false)

  await packCache.setValue(false)
  await imageGen.setValue(true)
  await hostedSearch.setValue(true)

  const resetProvider = (store.document.value?.providers as JsonObject[])[0]!
  expect('responses_capability_pack_cache' in resetProvider).toBe(false)
  expect('responses_image_generation' in resetProvider).toBe(false)
  expect('responses_hosted_search' in resetProvider).toBe(false)

  wrapper.unmount()
})

it('hides the Responses toggle list for non-Responses providers', () => {
  const store = createTestStore([
    {
      id: 'openai-chat',
      protocol: 'openai',
      models: [{ model: 'gpt-4o', enabled: true, vision: true }],
    },
  ])
  const wrapper = mount(ProvidersPanel, {
    global: { provide: { [LLM_CONFIG_STORE as symbol]: store } },
  })

  expect(wrapper.find('.toggle-list').exists()).toBe(false)
  expect(wrapper.find('label label').exists()).toBe(false)

  wrapper.unmount()
})

it('renders Responses instructions placeholder outside toggle-list when developer_input is enabled', async () => {
  const store = createTestStore([
    {
      id: 'openai-plain',
      protocol: 'openai_responses',
      client_fingerprint: 'custom',
      parameters: { responses_profile: 'openai-public' },
      models: [
        {
          model: 'gpt-6.3-astra',
          enabled: true,
          vision: true,
          parameters: { responses_system_prompt_placement: 'developer_input' },
        },
      ],
    },
  ])
  store.metadata.value.provider_fields = {
    responses_instructions_placeholder: { type: 'string', nullable: true, default: '', maxLength: 256 },
  }
  const wrapper = mount(ProvidersPanel, {
    global: { provide: { [LLM_CONFIG_STORE as symbol]: store } },
  })

  // Even without .toggle-list, the placeholder input renders cleanly
  expect(wrapper.find('.toggle-list').exists()).toBe(false)
  const input = wrapper.get<HTMLInputElement>('input[placeholder="Follow the developer instructions."]')
  expect(input.element.value).toBe('')

  await input.setValue('Follow the developer instructions.')
  const provider = (store.document.value?.providers as JsonObject[])[0]!
  expect(provider.responses_instructions_placeholder).toBe('Follow the developer instructions.')

  await input.setValue('')
  const cleared = (store.document.value?.providers as JsonObject[])[0]!
  expect('responses_instructions_placeholder' in cleared).toBe(false)

  wrapper.unmount()
})

it('keeps existing placeholder editable with inactive hint when switched back to top-level instructions', async () => {
  const store = createTestStore([
    {
      id: 'openai-fallback',
      protocol: 'openai_responses',
      responses_instructions_placeholder: 'Follow the developer instructions.',
      parameters: { responses_system_prompt_placement: 'instructions' },
      models: [{ model: 'gpt-6.3-astra', enabled: true, vision: true, parameters: {} }],
    },
  ])
  const wrapper = mount(ProvidersPanel, {
    global: { provide: { [LLM_CONFIG_STORE as symbol]: store } },
  })

  const input = wrapper.get<HTMLInputElement>('input[placeholder="Follow the developer instructions."]')
  expect(input.element.value).toBe('Follow the developer instructions.')
  expect(wrapper.text()).toContain('当前渠道及模型均使用顶层 instructions，此占位暂不生效')

  await input.setValue('')
  expect(wrapper.find('input[placeholder="Follow the developer instructions."]').exists()).toBe(false)

  wrapper.unmount()
})
