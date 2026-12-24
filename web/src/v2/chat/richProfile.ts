import { fromMarkdown } from 'mdast-util-from-markdown'
import { gfmFromMarkdown } from 'mdast-util-gfm'
import { gfm } from 'micromark-extension-gfm'

type Point = { offset?: number; line: number; column: number }
export type RichNode = {
  type: string
  value?: string
  children?: readonly RichNode[]
  position?: { start: Point; end: Point }
  identifier?: string
  url?: string
  alt?: string | null
  title?: string | null
  lang?: string | null
  depth?: number
  ordered?: boolean | null
  start?: number | null
  checked?: boolean | null
}
export type Piece = { title?: string; nodes: readonly RichNode[]; source: string; base: number }
const options = { extensions: [gfm({ singleTilde: false })], mdastExtensions: [gfmFromMarkdown()] }
const parse = (s: string): readonly RichNode[] => fromMarkdown(s, options).children

// Only top-level text spans can supply a directive, never raw HTML, code,
// blockquotes, list content, reference definitions, or their nested text nodes.
export function documentParts(source: string) {
  const nodes = parse(source)
  const definitions = new Map<string, string>()
  const defLines: string[] = []
  const collect = (items: readonly RichNode[]) => {
    for (const n of items) {
      if (n.type === 'definition' && n.identifier && n.url && !definitions.has(n.identifier)) {
        definitions.set(n.identifier, n.url)
        // Isolated slices still need the document's original reference definitions.
        // Never render the artificial preamble or include it in a copied message.
        const raw = rawOf(n, source)
        if (raw) defLines.push(raw)
      }
      if (n.children) collect(n.children)
    }
  }
  collect(nodes)
  const preamble = defLines.length ? defLines.join('\n') + '\n\n' : ''
  let additionalParse = 0
  function part(s: string, base: number, title?: string): Piece {
    const header = s.includes('[') ? preamble : ''
    additionalParse += header.length
    if (additionalParse > 96000) throw new Error('Plain text presentation')
    const full = header + s,
      children = parse(full)
    return {
      title,
      source: full,
      base,
      nodes: header ? children.filter(n => (n.position?.start.offset ?? 0) >= header.length) : children
    }
  }
  const closingSpans: Array<readonly [number, number]> = []
  // A column-one closing line after a list can be classified by CommonMark
  // as a lazy continuation of its last item, even though the rich directive
  // itself was opened at document level. Never allow code/quoted text here.
  function listText(n: RichNode) {
    if (n.type === 'text' && n.position) {
      closingSpans.push([n.position.start.offset!, n.position.end.offset!])
      return
    }
    if (['list', 'listItem', 'paragraph'].includes(n.type)) n.children?.forEach(listText)
  }
  nodes.filter(n => n.type === 'list').forEach(listText)
  const spans = nodes
    .filter(n => n.type === 'paragraph')
    .flatMap(n =>
      (n.children ?? [])
        .filter(c => c.type === 'text' && c.position)
        .map(c => [c.position!.start.offset!, c.position!.end.offset!] as const)
    )
  const lines = source.matchAll(/^(:{3}(?:details ([^\p{Cc}]{1,96}))?)[ \t]*(?:\r\n|\n|\r|$)/gmu)
  const pieces: Piece[] = []
  let left = 0,
    span = 0,
    tail = 0,
    depth = 0,
    nested = false,
    open = 0,
    body = 0,
    title = ''
  for (const match of lines) {
    const i = match.index
    while (span < spans.length && spans[span][1] <= i) span++
    while (tail < closingSpans.length && closingSpans[tail][1] <= i) tail++
    const end = i + match[1].trimEnd().length
    const fits = (r: readonly [number, number] | undefined) => !!r && i >= r[0] && end <= r[1]
    if (!fits(spans[span]) && !(depth > 0 && !match[2] && fits(closingSpans[tail]))) continue
    if (match[2]) {
      if (!match[2].trim()) continue
      if (depth++ === 0) {
        nested = false
        open = i
        body = i + match[0].length
        title = match[2].trim()
      } else nested = true
    } else if (depth > 0 && --depth === 0 && !nested) {
      if (left < open) {
        const s = source.slice(left, open)
        pieces.push(part(s, left))
      }
      const s = source.slice(body, i)
      pieces.push(part(s, body, title))
      left = i + match[0].length
    }
  }
  if (!pieces.length) pieces.push({ nodes, source, base: 0 })
  else if (left < source.length) {
    const s = source.slice(left)
    pieces.push(part(s, left))
  }
  return { pieces, definitions }
}
export function rawOf(node: RichNode, source: string) {
  const { start, end } = node.position ?? {}
  return start?.offset === undefined || end?.offset === undefined ? null : source.slice(start.offset, end.offset)
}

// For nested containers and indented blocks there is no verified body mapping:
// offer Copy rendered code, never guess the source or normalize CRLF.
export function safeLink(value: string, origin: string) {
  if (!value || /[\p{Cc}\s\\]/u.test(value) || value.startsWith('//')) return null
  if (!/^https:\/\//i.test(value) && !value.startsWith('/') && !value.startsWith('#')) return null
  try {
    const u = new URL(value, origin)
    if (u.username || u.password) return null
    if (u.origin === origin)
      return /^#[A-Za-z][\w-]*$/.test(value) || /^\/docs(?:\/|$)/.test(u.pathname) ? u.href : null
    return u.protocol === 'https:' ? u.href : null
  } catch {
    return null
  }
}

// Match only literal badge syntax in an mdast text leaf. Compare occurrences in
// the original range and the decoded text to avoid interpreting an escaped or
// entity-assembled token. Conflicting mappings remain plain selectable text.
export function badges(value: string, raw: string | null): Array<string | { label: string }> {
  const pattern = /:badge\[([\p{L}\p{N}][\p{L}\p{N} ._/-]{0,39})\]/gu
  if (!raw || !value.includes(':badge[')) return [value]
  const hits = [...raw.matchAll(pattern)],
    cooked = [...value.matchAll(pattern)]
  if (hits.length !== cooked.length || hits.some((h, i) => h[0] !== cooked[i][0])) return [value]
  let last = 0
  const parts: Array<string | { label: string }> = []
  for (let i = 0; i < hits.length; i++) {
    if (/(?:^|[^\\])(?:\\\\)*\\$/.test(raw.slice(0, hits[i].index))) continue
    const c = cooked[i]
    if (/^(?:verified|owner|approval|approved|system|admin|security)(?:\s|$)/i.test(c[1])) continue
    parts.push(value.slice(last, c.index), { label: c[1] })
    last = c.index + c[0].length
  }
  parts.push(value.slice(last))
  return parts
}
