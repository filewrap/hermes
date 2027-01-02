import { History, SquareTerminal } from 'lucide-react'
import type { ReactNode } from 'react'
import { Link } from 'react-router'
import { useDashboardVersion } from '@/v2/dashboardVersion'
import './nativeChat.css'

export default function NativeChatFrame({ active, children }: { active: boolean; children: ReactNode }) {
  const v2 = useDashboardVersion() === 'v2'
  return (
    <div
      data-chat-active={active ? 'true' : 'false'}
      className={`min-h-0 min-w-0 ${active ? 'flex flex-1 flex-col' : 'hidden'}${v2 ? ' hv2-native-chat' : ''}`}
      aria-hidden={!active}
    >
      {v2 && active ? (
        <section className="hv2-native-chat-header" aria-label="Chat workspace">
          <div className="hv2-native-chat-intro">
            <SquareTerminal aria-hidden="true" size={16} />
            <span>Live terminal</span>
          </div>
          <Link to="/sessions" prefetch="none" className="hv2-native-chat-history">
            <History aria-hidden="true" size={15} />
            <span>Saved conversations</span>
          </Link>
        </section>
      ) : null}
      {children}
    </div>
  )
}
