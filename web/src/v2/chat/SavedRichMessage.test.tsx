// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import SavedRichMessage from './SavedRichMessage'

const payload = [
  '## A saved reply', '', '**Bold** and *emphasis*. :badge[Recently saved]', '',
  '| Surface | Status |', '| --- | --- |', '| Chat | Active |', '',
  ':::details More context', 'A folded paragraph.', ':::', '',
  '```txt', 'code line', '```', '',
  '![An image](https://example.invalid/image.png)', '', '<mark>Literal markup</mark>',
].join('\n')
let child: HTMLDivElement
let root: ReturnType<typeof createRoot>
const write = vi.fn(async (_text: string) => undefined)
let clipboard: PropertyDescriptor | undefined

beforeEach(() => {
  ;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true
  clipboard = Object.getOwnPropertyDescriptor(navigator, 'clipboard')
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText: write } })
  write.mockClear()
  child = document.createElement('div')
  document.body.append(child)
  root = createRoot(child)
})
afterEach(() => {
  act(() => root.unmount())
  child.remove()
  if (clipboard) Object.defineProperty(navigator, 'clipboard', clipboard)
  else Reflect.deleteProperty(navigator, 'clipboard')
})
async function copy(label: string) {
  const button = [...child.querySelectorAll('button')].find(el => el.textContent === label)
  expect(button).toBeTruthy()
  await act(async () => button!.click())
  return write.mock.calls.at(-1)?.[0] ?? ''
}

describe('V2 presents authorized saved text without advertising an exact source', () => {
  it('renders CommonMark, GFM and supported rich details, with neither fetched images nor active HTML', () => {
    act(() => root.render(<SavedRichMessage text={payload} />))
    expect(child.querySelector('h2')?.textContent).toBe('A saved reply')
    expect(child.querySelector('strong')?.textContent).toBe('Bold')
    expect(child.querySelector('table tbody td')?.textContent).toBe('Chat')
    expect(child.querySelector('summary')?.textContent).toBe('More context')
    expect(child.querySelector('[aria-label="Tag: Recently saved"]')).not.toBeNull()
    expect(child.querySelector('img, mark')).toBeNull()
    expect(child.textContent).toContain('Image: An image (not loaded)')
  })
  it('copies the exact authorized saved string and never reconstructs source from the rendered DOM', async () => {
    act(() => root.render(<SavedRichMessage text={payload} />))
    expect(child.querySelector('details')?.open).toBe(false)
    expect(await copy('Copy saved text')).toBe(payload)
    expect(await copy('Copy rendered code')).toBe('code line')
    expect(child.textContent).toContain('may differ from the original live message')
    expect([...child.querySelectorAll('button')].map(el => el.textContent)).toEqual(['Copy rendered code', 'Copy saved text'])
  })
})
