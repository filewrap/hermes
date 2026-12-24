// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { expect, it, vi } from 'vitest'
import type { PtyConnectionState } from '@/lib/pty-reconnect'
import { DashboardVersionContext } from '@/v2/dashboardVersion'
import { NativeInputDock } from './NativeInputDock'

it('exposes only a focus action on an open V2 terminal, never a second editor', () => {
  const host = document.createElement('div')
  const root = createRoot(host)
  const focus = vi.fn()
  const globals = globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }
  const previous = globals.IS_REACT_ACT_ENVIRONMENT
  globals.IS_REACT_ACT_ENVIRONMENT = true
  function render(version: 'v1' | 'v2', state: PtyConnectionState) {
    act(() => root.render(
      <DashboardVersionContext.Provider value={version}>
        <NativeInputDock state={state} onFocusInput={focus}><button>Copy last response</button></NativeInputDock>
      </DashboardVersionContext.Provider>,
    ))
    return host.querySelector<HTMLButtonElement>('.hv2-chat-focus-input')
  }
  try {
    expect(render('v1', 'open')).toBeNull()
    expect(host.childElementCount).toBe(1)
    for (const state of ['connecting', 'closed', 'reconnecting', 'ended'] as const) {
      const button = render('v2', state)!
      expect(button.disabled).toBe(true)
      button.click()
    }
    expect(focus).not.toHaveBeenCalled()
    render('v2', 'open')!.click()
    expect(focus).toHaveBeenCalledTimes(1)
    expect(host.querySelector('input,textarea,[contenteditable]')).toBeNull()
  } finally {
    act(() => root.unmount())
    globals.IS_REACT_ACT_ENVIRONMENT = previous
  }
})
