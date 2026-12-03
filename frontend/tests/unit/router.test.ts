import { describe, expect, it } from 'vitest'
import { groupNavItems, NAV_ITEMS, NAV_SECTIONS } from '@/config/nav'
import { router } from '@/router/index'

describe('router redirects', () => {
  it('/logs redirects to /logs-live', async () => {
    await router.push('/logs')
    expect(router.currentRoute.value.path).toBe('/logs-live')
  })

  it('/mcp-dashboard redirects to /llm-config?section=tools', async () => {
    await router.push('/mcp-dashboard')
    expect(router.currentRoute.value.path).toBe('/llm-config')
    expect(router.currentRoute.value.query).toEqual({ section: 'tools' })
  })

  it('/mcp redirects to the same tools section', async () => {
    await router.push('/mcp')
    expect(router.currentRoute.value.path).toBe('/llm-config')
    expect(router.currentRoute.value.query).toEqual({ section: 'tools' })
  })

  it('unknown paths fall through the catch-all back to /', async () => {
    await router.push('/definitely-not-a-page/deep')
    expect(router.currentRoute.value.path).toBe('/')
    expect(router.currentRoute.value.name).toBe('home')
  })
})

describe('NAV_ITEMS routes', () => {
  it('every nav entry resolves to a route named after its key', () => {
    for (const item of NAV_ITEMS) {
      const resolved = router.resolve(item.path)
      expect(resolved.name, `route for ${item.path}`).toBe(item.key)
    }
  })

  it('every nav route component loads (dynamic imports work under vitest)', async () => {
    for (const item of NAV_ITEMS) {
      const resolved = router.resolve(item.path)
      const record = resolved.matched[resolved.matched.length - 1]
      const component = record?.components?.default
      expect(component, `component for ${item.path}`).toBeDefined()
      if (typeof component === 'function') {
        const loaded = await (component as () => Promise<{ default: unknown }>)()
        expect(loaded?.default ?? loaded, `lazy component for ${item.path}`).toBeTruthy()
      }
    }
  }, 15_000)

  it('NAV_ITEMS invariants hold (unique keys/paths, home first, all sections populated)', () => {
    expect(NAV_ITEMS[0].key).toBe('home')
    expect(NAV_ITEMS[0].path).toBe('/')
    expect(new Set(NAV_ITEMS.map(i => i.key)).size).toBe(NAV_ITEMS.length)
    expect(new Set(NAV_ITEMS.map(i => i.path)).size).toBe(NAV_ITEMS.length)

    const sectionKeys = new Set(NAV_SECTIONS.map(s => s.key))
    for (const item of NAV_ITEMS) {
      expect(sectionKeys.has(item.section), `section ${item.section} for ${item.key}`).toBe(true)
    }
    for (const section of NAV_SECTIONS) {
      const items = NAV_ITEMS.filter(i => i.section === section.key)
      expect(items.length, `section ${section.key} should not be empty`).toBeGreaterThan(0)
    }
  })

  it('groupNavItems handles grouped, ungrouped, empty, mixed, and non-consecutive inputs', () => {
    expect(groupNavItems([])).toEqual([])

    const observeItems = NAV_ITEMS.filter(i => i.section === 'observe')
    const grouped = groupNavItems(observeItems)
    expect(grouped.map(g => g.group)).toEqual(['LLM 排障', '运行监控'])
    expect(grouped.flatMap(g => g.items).map(i => i.key)).toEqual(observeItems.map(i => i.key))

    const overviewItems = NAV_ITEMS.filter(i => i.section === 'overview')
    const flat = groupNavItems(overviewItems)
    expect(flat).toHaveLength(1)
    expect(flat[0].group).toBeUndefined()
    expect(flat[0].items.map(i => i.key)).toEqual(overviewItems.map(i => i.key))

    const stub = NAV_ITEMS[0]
    const mixed = groupNavItems([
      { ...stub, key: 'a', group: 'G1' },
      { ...stub, key: 'b', group: '' },
      { ...stub, key: 'c', group: undefined },
      { ...stub, key: 'd', group: 'G1' },
    ])
    expect(mixed.map(g => [g.group, g.items.map(i => i.key)])).toEqual([
      ['G1', ['a']],
      [undefined, ['b', 'c']],
      ['G1', ['d']],
    ])
  })
})
