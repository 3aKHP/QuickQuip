import { mount } from '@vue/test-utils'
import { expect, it } from 'vitest'
import ParamsEditor from '@/components/llm-config/ParamsEditor.vue'
import type { JsonObject } from '@/lib/llmConfig'

it('edits moderation patterns as lines and distinguishes disabled from inherited', async () => {
  const name = 'moderation_rejection_patterns'
  const editor = mount(ParamsEditor, {
    props: {
      level: 'model',
      modelValue: { [name]: null },
      metadata: { [name]: { type: 'array', nullable: true, default: null } },
    },
  })
  const applyUpdate = async (expected: JsonObject) => {
    const value = editor.emitted<[JsonObject]>('update:modelValue')?.at(-1)?.[0]
    expect(value).toEqual(expected)
    await editor.setProps({ modelValue: value })
  }

  const retryGroup = editor.get('.params-group')
  expect(retryGroup.get('h4').text()).toBe('重试')
  expect(retryGroup.find('textarea').exists()).toBe(false)
  await retryGroup.get('button').trigger('click')
  await applyUpdate({ [name]: [] })

  const input = editor.get<HTMLTextAreaElement>('textarea[aria-label="上游审核拦截特征"]')
  await input.setValue('  first rule  \n\nsecond rule\n   ')
  await applyUpdate({ [name]: ['first rule', 'second rule'] })
  expect(input.element.value).toBe('first rule\nsecond rule')
  await input.setValue('')
  await applyUpdate({ [name]: [] })
  expect(input.element.value).toBe('')

  await editor.get('button[title="恢复为跟随上层"]').trigger('click')
  await applyUpdate({ [name]: null })
  expect(editor.find('textarea').exists()).toBe(false)
  editor.unmount()
})
