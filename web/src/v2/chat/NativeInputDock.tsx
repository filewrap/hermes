import { Keyboard, SquareTerminal } from 'lucide-react'
import type { ReactNode } from 'react'
import type { PtyConnectionState } from '@/lib/pty-reconnect'
import { useDashboardVersion } from '@/v2/dashboardVersion'

const inputLabel: Record<PtyConnectionState, string> = {
  open: 'Type in chat',
  connecting: 'Connecting to chat…',
  reconnecting: 'Reconnecting to chat…',
  ended: 'Session ended',
  closed: 'Chat disconnected',
}

/** A touch-sized focus target, not a second editor. The terminal keeps its
 * own caret, IME, history, shortcuts, paste handling and submit semantics. */
export function NativeInputDock({ children, state, unavailable = false, onFocusInput }: {
  children: ReactNode
  state: PtyConnectionState
  unavailable?: boolean
  onFocusInput: () => void
}) {
  if (useDashboardVersion() !== 'v2') return children
  const status = unavailable ? 'closed' : state
  return (
    <>
      {status === 'connecting' && (
        <div className="hv2-chat-awaiting" role="status">
          <SquareTerminal size={23} aria-hidden="true" />
          <span>Opening your terminal…</span>
        </div>
      )}
      <div className="hv2-chat-input-dock">
        <button type="button" className="hv2-chat-focus-input" onClick={onFocusInput} disabled={status !== 'open'}>
          <Keyboard aria-hidden="true" size={19} />
          <span>{inputLabel[status]}</span>
        </button>
        {children}
      </div>
    </>
  )
}
