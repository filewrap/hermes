// @vitest-environment jsdom
import { act, useEffect } from 'react'
import { createRoot } from 'react-dom/client'
import { MemoryRouter } from 'react-router'
import { expect, it, vi } from 'vitest'
import { DashboardVersionContext } from '@/v2/dashboardVersion'
import NativeChatFrame from './NativeChatFrame'

it('adds only a visible workspace shell and explicit history link without remounting its native child', () => {
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const mount = vi.fn(), dispose = vi.fn()
  const prior = (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT
  ;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true
  function TerminalSlot() {
    useEffect(() => { mount(); return () => { dispose() } }, [])
    return <div aria-label="Chat terminal" data-terminal-child />
  }
  const show = (version: 'v1' | 'v2', active: boolean) => act(() => {
    root.render(
      <MemoryRouter initialEntries={['/chat']}>
        <DashboardVersionContext.Provider value={version}>
          <NativeChatFrame active={active}><TerminalSlot /></NativeChatFrame>
        </DashboardVersionContext.Provider>
      </MemoryRouter>,
    )
  })
  try {
    show('v1', true)
    const child = host.querySelector('[data-terminal-child]')
    expect(child).not.toBeNull()
    expect(host.querySelector('a')).toBeNull()
    show('v2', true)
    expect(host.querySelector('[data-terminal-child]')).toBe(child)
    expect(host.querySelector('a')?.getAttribute('href')).toBe('/sessions')
    expect(host.querySelector('a')?.textContent).toBe('Saved conversations')
    show('v2', false)
    expect(host.querySelector('[data-chat-active=false]')?.getAttribute('aria-hidden')).toBe('true')
    expect(host.querySelector('[data-terminal-child]')).toBe(child)
    expect(host.querySelector('a')).toBeNull()
    show('v1', true)
    expect(host.querySelector('[data-terminal-child]')).toBe(child)
    expect(mount).toHaveBeenCalledTimes(1)
    expect(dispose).not.toHaveBeenCalled()
  } finally {
    act(() => root.unmount())
    host.remove()
    ;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = prior
  }
  expect(dispose).toHaveBeenCalledTimes(1)
})
