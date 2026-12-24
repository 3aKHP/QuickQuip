import { Marked } from 'marked'
import DOMPurify from 'dompurify'

const ALLOWED_TAGS = [
  'p', 'br', 'strong', 'em', 'del', 's', 'code', 'pre', 'blockquote',
  'ul', 'ol', 'li', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'hr',
  'table', 'thead', 'tbody', 'tr', 'th', 'td',
  'a', 'img', 'span', 'sup', 'sub', 'details', 'summary',
]

const ALLOWED_ATTR = ['href', 'title', 'src', 'alt', 'target', 'rel']

const ALLOWED_PROTOCOLS = new Set(['http:', 'https:'])

function escapeHtml(text: string): string {
  return text
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
}

const markdown = new Marked({
  breaks: true,
  gfm: true,
  renderer: {
    html({ text }) {
      return escapeHtml(text)
    },
  },
})

function isSafeExternalUrl(raw: string): boolean {
  const value = raw.trim()
  if (!/^https?:\/\//i.test(value)) {
    return false
  }
  let parsed: URL
  try {
    parsed = new URL(value)
  } catch {
    return false
  }
  if (!ALLOWED_PROTOCOLS.has(parsed.protocol)) {
    return false
  }
  if (
    typeof window !== 'undefined'
    && window.location?.origin
    && parsed.origin === window.location.origin
  ) {
    return false
  }
  let path = parsed.pathname
  for (let i = 0; i < 3 && /%[0-9a-f]{2}/i.test(path); i += 1) {
    try {
      path = decodeURIComponent(path)
    } catch {
      return false
    }
  }
  if (/%/.test(path)) {
    return false
  }
  if (path.includes('\\') || /[\u0000-\u001f\u007f-\u009f]/.test(path)) {
    return false
  }
  const collapsed = path.replace(/\/+/g, '/')
  const normalized = new URL(collapsed, 'https://example.invalid').pathname.toLowerCase()
  if (normalized === '/ops' || normalized.startsWith('/ops/')) {
    return false
  }
  return true
}

function enforceSafeAttributes(node: Element): void {
  const tag = node.tagName.toLowerCase()
  if (tag === 'a') {
    const href = node.getAttribute('href')
    if (href === null || !isSafeExternalUrl(href)) {
      node.removeAttribute('href')
      node.removeAttribute('target')
      node.removeAttribute('rel')
    } else {
      node.setAttribute('target', '_blank')
      node.setAttribute('rel', 'noopener noreferrer')
    }
    return
  }
  node.removeAttribute('target')
  node.removeAttribute('rel')
  if (tag === 'img') {
    const src = node.getAttribute('src')
    if (src === null || !isSafeExternalUrl(src)) {
      node.removeAttribute('src')
    }
  }
}

export function renderMarkdown(text: string): string {
  const raw = markdown.parse(text, { async: false }) as string
  DOMPurify.addHook('afterSanitizeAttributes', enforceSafeAttributes)
  try {
    return DOMPurify.sanitize(raw, {
      ALLOWED_TAGS,
      ALLOWED_ATTR,
      ALLOW_DATA_ATTR: false,
    })
  } finally {
    DOMPurify.removeHook('afterSanitizeAttributes', enforceSafeAttributes)
  }
}
