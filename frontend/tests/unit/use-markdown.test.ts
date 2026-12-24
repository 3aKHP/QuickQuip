import { beforeAll, describe, expect, it } from 'vitest'

// happy-dom@21.0.4 returns "" from Node.prototype.nodeName (it places the real
// getter on Element.prototype), while dompurify@3.5.1 caches the descriptor on
// Node.prototype when initialized. Patch Node.prototype.nodeName to match the
// DOM Standard before loading useMarkdown so tests exercise real DOMPurify.
function ensureSpecNodeName(): void {
  const origDesc = Object.getOwnPropertyDescriptor(Node.prototype, 'nodeName')
  const elGetter = Object.getOwnPropertyDescriptor(Element.prototype, 'nodeName')?.get
  if (!origDesc?.get || !elGetter) {
    return
  }
  const probe = document.createElement('div')
  if (origDesc.get.call(probe) === 'DIV') {
    return
  }
  Object.defineProperty(Node.prototype, 'nodeName', {
    configurable: true,
    enumerable: origDesc.enumerable,
    get(this: Node) {
      if (this.nodeType === Node.ELEMENT_NODE) return elGetter.call(this)
      if (this.nodeType === Node.TEXT_NODE) return '#text'
      if (this.nodeType === Node.COMMENT_NODE) return '#comment'
      if (this.nodeType === Node.DOCUMENT_NODE) return '#document'
      if (this.nodeType === Node.DOCUMENT_FRAGMENT_NODE) return '#document-fragment'
      return origDesc.get!.call(this)
    },
  })
}

let renderMarkdown: (text: string) => string

beforeAll(async () => {
  ensureSpecNodeName()
  ;({ renderMarkdown } = await import('@/composables/useMarkdown'))
})

function parseHtml(html: string): HTMLElement {
  const container = document.createElement('div')
  container.innerHTML = html
  return container
}

describe('renderMarkdown security hardening', () => {
  it('renders standard markdown elements cleanly', () => {
    const root = parseHtml(
      renderMarkdown('# 标题\n\n**粗体** *斜体* `代码`\n\n| A | B |\n| - | - |\n| 1 | 2 |'),
    )
    expect(root.querySelector('h1')?.textContent).toBe('标题')
    expect(root.querySelector('strong')?.textContent).toBe('粗体')
    expect(root.querySelector('em')?.textContent).toBe('斜体')
    expect(root.querySelector('code')?.textContent).toBe('代码')
    expect(root.querySelectorAll('td')).toHaveLength(2)
  })

  it('escapes raw HTML tags instead of rendering active DOM elements', () => {
    const payload = [
      '<form action="/ops/api/auth/logout"><input name="x"><button>go</button></form>',
      '<style>body { display: none }</style>',
      '<script>alert(1)</script>',
      '<iframe src="https://evil.example"></iframe>',
      '<svg onload="alert(1)"></svg>',
      '<object data="x"></object>',
      '<embed src="x">',
      '<select><option>a</option></select>',
      '<textarea>t</textarea>',
      '<math></math>',
    ].join('\n\n')

    const html = renderMarkdown(payload)
    const root = parseHtml(html)
    for (const forbidden of [
      'form', 'input', 'button', 'style', 'script', 'iframe',
      'svg', 'object', 'embed', 'select', 'textarea', 'math',
    ]) {
      expect(root.querySelector(forbidden)).toBeNull()
    }
    expect(html).toContain('&lt;form')
    expect(html).toContain('&lt;style')
    expect(html).toContain('&lt;script')
    expect(html).toContain('&lt;iframe')
  })

  it('strips relative, /ops/ (including encoded/dot/case variants), same-origin, protocol-relative, and non-http(s) URLs', () => {
    const sameOrigin = `${window.location.origin}/anything`
    const samples = [
      '/ops/api/tieba/imgproxy?url=https%3A%2F%2Fimgsrc.baidu.com%2Fa.png',
      'https://example.com/ops/api/tieba/imgproxy?url=https%3A%2F%2Fimgsrc.baidu.com%2Fa.png',
      'https://example.com/%6fps/api/tieba/imgproxy?url=https%3A%2F%2Fimgsrc.baidu.com%2Fa.png',
      'https://example.com/o%70s/api/tieba/imgproxy?url=https%3A%2F%2Fimgsrc.baidu.com%2Fa.png',
      'https://example.com/ops%2fapi/tieba/imgproxy?url=https%3A%2F%2Fimgsrc.baidu.com%2Fa.png',
      'https://example.com//ops/api/tieba/imgproxy?url=https%3A%2F%2Fimgsrc.baidu.com%2Fa.png',
      'https://example.com/OPS/api/tieba/imgproxy?url=https%3A%2F%2Fimgsrc.baidu.com%2Fa.png',
      'https://example.com/ops',
      'https://example.com/a/../ops/api/tieba/imgproxy',
      'https://example.com/%256fps/api/tieba/imgproxy',
      'https://example.com/%2525256fps/api/tieba/imgproxy',
      sameOrigin,
      '/relative/path',
      '//evil.example/payload.png',
      'javascript:alert(1)',
      'data:image/svg+xml,<svg/>',
      'blob:https://example.com/1234',
    ]
    for (const url of samples) {
      const root = parseHtml(renderMarkdown(`[x](${url}) ![y](${url})`))
      const link = root.querySelector('a')
      const img = root.querySelector('img')
      expect(link?.getAttribute('href') ?? null).toBeNull()
      expect(link?.getAttribute('target') ?? null).toBeNull()
      expect(link?.getAttribute('rel') ?? null).toBeNull()
      expect(img?.getAttribute('src') ?? null).toBeNull()
    }
  })

  it('allows explicit http(s) links and enforces target=_blank and rel=noopener noreferrer', () => {
    const root = parseHtml(
      renderMarkdown('[ok](https://example.com/docs) ![pic](https://example.com/a.png)'),
    )
    const link = root.querySelector('a')!
    expect(link.getAttribute('href')).toBe('https://example.com/docs')
    expect(link.getAttribute('target')).toBe('_blank')
    expect(link.getAttribute('rel')).toBe('noopener noreferrer')
    const img = root.querySelector('img')!
    expect(img.getAttribute('src')).toBe('https://example.com/a.png')
  })

  it('does not leak DOMPurify hooks across repeated calls', () => {
    for (let i = 0; i < 5; i += 1) {
      const root = parseHtml(renderMarkdown('[ok](https://example.com/)'))
      expect(root.querySelector('a')?.getAttribute('rel')).toBe('noopener noreferrer')
    }
  })
})
