import {
  ArrowRight,
  ChevronRight,
  Menu,
  Monitor,
  PanelLeftClose,
  PanelLeftOpen,
  Search,
  Settings2,
  Users,
  X,
} from 'lucide-react'
import {
  type ComponentType,
  type KeyboardEvent,
  type ReactNode,
  useCallback,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState
} from 'react'
import { NavLink, useLocation } from 'react-router'

import type { V2Motion, V2Theme } from './liveChoice'
import { V2AppearancePanel } from './V2AppearancePanel'
import { ChromeHintButton } from './ChromeHintButton'
import './shell.css'
import './liveShell.css'
import './interiorReadability.css'

export type V2NavItem = { path: string; label: string; icon: ComponentType<{ className?: string }>; group?: string }
export type LiveChromeProps = {
  actions?: ReactNode
  nav: readonly V2NavItem[]
  title: string
  onThemeChange: (theme: V2Theme) => void
  motion: V2Motion
  onMotionChange: (motion: V2Motion) => void
  switchControl: ReactNode
  workspaceControls: ReactNode
  railBrandSlot?: ReactNode
  railFooter?: ReactNode
  theme: V2Theme
  collapsed: boolean
  onCollapseChange: () => void
}

const fallbackGroups: Record<string, string> = {
  '/chat': 'Workspace',
  '/sessions': 'Workspace',
  '/analytics': 'Workspace',
  '/files': 'Workspace',
  '/models': 'Agent',
  '/skills': 'Agent',
  '/cron': 'Agent',
  '/channels': 'Connections',
  '/plugins': 'Connections',
  '/mcp': 'Connections',
  '/webhooks': 'Connections',
  '/pairing': 'Connections',
  '/profiles': 'Administration',
  '/profiles/new': 'Administration',
  '/config': 'Administration',
  '/env': 'Administration',
  '/logs': 'Administration',
  '/system': 'Administration',
  '/documentation': 'Administration',
  '/docs': 'Administration'
}
export function v2Group(item: V2NavItem) {
  return item.group || fallbackGroups[item.path] || 'Extensions'
}
export function filterV2Navigation(items: readonly V2NavItem[], query: string) {
  const tokens = query.toLocaleLowerCase().trim().split(/\s+/).filter(Boolean)
  if (!tokens.length) return items
  return items.filter(item => {
    const lookup = [item.label, v2Group(item), item.path].join(' ').toLocaleLowerCase()
    return tokens.every(word => lookup.includes(word))
  })
}
function groupV2Navigation(items: readonly V2NavItem[]) {
  const grouped = new Map<string, V2NavItem[]>()
  for (const item of items) {
    const group = v2Group(item)
    const entries = grouped.get(group) ?? []
    entries.push(item)
    grouped.set(group, entries)
  }
  return Array.from(grouped)
}

function HermesMark() {
  return (
    <svg className="hv2-mark" aria-hidden="true" width={35} height={35} viewBox="0 0 35 35" fill="none">
      <rect
        x=".65"
        y=".65"
        width="33.7"
        height="33.7"
        rx="10.35"
        fill="var(--v2-mark)"
        stroke="var(--v2-mark-line)"
        strokeWidth="1.3"
      />
      <path
        d="M11 10.7v13.6m13-13.6v13.6m-13-7h13m-7-4.1 3.1 4.1-3.1 4.2"
        stroke="var(--v2-mark-ink)"
        strokeWidth="1.7"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  )
}
function RailLinks({ nav, close }: { nav: readonly V2NavItem[]; close?: () => void }) {
  const groups = useMemo(() => groupV2Navigation(nav), [nav])
  return (
    <nav className="hv2-rail-links" aria-label="Dashboard navigation">
      {groups.map(([group, items]) => (
        <section className="hv2-rail-group" key={group} aria-label={group}>
          <h2>{group}</h2>
          {items.map(({ path, label, icon: Icon }) => (
            <NavLink
              className="hv2-rail-link"
              end
              to={path}
              key={path}
              aria-label={label}
              title={label}
              onClick={close}
            >
              <Icon className="hv2-destination-icon" />
              <span>{label}</span>
              <i aria-hidden="true" />
            </NavLink>
          ))}
        </section>
      ))}
    </nav>
  )
}

/** Native dialogs stay under the V2 root, so they inherit the current palette;
 * the browser provides modality, inert background, tab-loop and Escape. */
function ScopedDialog({
  kind,
  title,
  close,
  children
}: {
  kind: 'nav' | 'command' | 'settings'
  title: string
  close: () => void
  children: ReactNode
}) {
  const modal = useRef<HTMLDialogElement>(null)
  const heading = useId()
  useEffect(() => {
    const dialog = modal.current
    if (!dialog) return
    const opener = document.activeElement
    if (!dialog.open) dialog.showModal()
    dialog.querySelector<HTMLElement>('[data-hv2-initial-focus]')?.focus()
    return () => {
      if (dialog.open) dialog.close()
      if (opener instanceof HTMLElement && opener.isConnected) opener.focus()
    }
  }, [])
  return (
    <dialog
      ref={modal}
      aria-labelledby={heading}
      className={'hv2-dialog hv2-dialog-' + kind}
      onClick={event => { if (event.target === event.currentTarget) close() }}
      onCancel={event => {
        event.preventDefault()
        close()
      }}
    >
      <div className="hv2-dialog-inner">
        <header className="hv2-dialog-head">
          <h2 id={heading}>{title}</h2>
          <button
            className="hv2-icon"
            type="button"
            data-hv2-initial-focus={kind === 'command' ? undefined : true}
            onClick={close}
            aria-label={'Close ' + title.toLocaleLowerCase()}
          >
            <X size={18} aria-hidden="true" />
          </button>
        </header>
        {children}
      </div>
    </dialog>
  )
}

function RouteSearch({ nav, close }: { nav: readonly V2NavItem[]; close: () => void }) {
  const [query, setQuery] = useState('')
  const [current, setCurrent] = useState(0)
  const resultId = useId()
  const resultsRef = useRef<HTMLUListElement>(null)
  const results = useMemo(() => filterV2Navigation(nav, query), [nav, query])
  const index = results.length ? Math.min(current, results.length - 1) : -1
  function handleKey(event: KeyboardEvent<HTMLInputElement>) {
    if (!results.length || event.nativeEvent.isComposing) return
    const row = resultsRef.current?.children
    if (event.key === 'Enter') {
      event.preventDefault()
      row?.[index]?.querySelector('a')?.click()
      return
    }
    let next = index
    if (event.key === 'ArrowDown') next = (index + 1) % results.length
    else if (event.key === 'ArrowUp') next = (index + results.length - 1) % results.length
    else return
    event.preventDefault()
    setCurrent(next)
    row?.[next]?.scrollIntoView?.({ block: 'nearest' })
  }
  return (
    <>
      <div className="hv2-search-field">
        <Search size={17} aria-hidden="true" />
        <input
          role="combobox"
          aria-expanded="true"
          aria-controls={resultId}
          aria-activedescendant={index < 0 ? undefined : resultId + '-' + index}
          aria-label="Search dashboard destinations"
          aria-autocomplete="list"
          placeholder="Find a destination…"
          autoComplete="off"
          data-hv2-initial-focus
          value={query}
          onKeyDown={handleKey}
          onChange={event => {
            setQuery(event.currentTarget.value)
            setCurrent(0)
          }}
        />
      </div>
      <ul
        className="hv2-search-results"
        role="listbox"
        id={resultId}
        ref={resultsRef}
        aria-label="Matching destinations"
      >
        {results.map(({ path, label, icon: Icon }, i) => (
          <li key={path} id={resultId + '-' + i} aria-selected={index === i} role="option">
            <NavLink end to={path} onClick={close} tabIndex={-1}>
              <Icon className="hv2-destination-icon" />
              <span>{label}</span>
              <small>{path}</small>
              <ArrowRight size={15} aria-hidden="true" />
            </NavLink>
          </li>
        ))}
      </ul>
      {!results.length && (
        <p className="hv2-search-empty" role="status">
          No destinations match that search.
        </p>
      )}
      <div className="hv2-search-footer">
        <span>
          <kbd>↑</kbd> <kbd>↓</kbd> Navigate
        </span>
        <span>
          <kbd>Enter</kbd> Open page
        </span>
      </div>
    </>
  )
}

export default function LiveChrome({
  actions, nav, title, onThemeChange, motion, onMotionChange, switchControl, workspaceControls,
  railBrandSlot, railFooter, theme, collapsed, onCollapseChange,
}: LiveChromeProps) {
  const [dialog, setDialog] = useState<'nav' | 'command' | 'settings' | null>(null)
  const [mobileNav, setMobileNav] = useState(() => typeof matchMedia !== 'undefined' && matchMedia('(max-width: 760px)').matches)
  const workspaceMenu = useRef<HTMLDetailsElement>(null)
  const route = useLocation()
  const close = useCallback(() => setDialog(null), [])
  const item = nav.find(entry => entry.path === route.pathname.replace(/\/$/, ''))
  const section = item ? v2Group(item) : 'Workspace'

  useEffect(() => {
    close()
    workspaceMenu.current?.removeAttribute('open')
  }, [route.pathname, close])
  useEffect(() => {
    function dismiss(event: PointerEvent) {
      const menu = workspaceMenu.current
      if (menu?.open && event.target instanceof Node && !menu.contains(event.target) &&
          !(event.target instanceof Element && event.target.closest('[role="dialog"]'))) {
        menu.open = false
      }
    }
    function dismissOnEscape(event: globalThis.KeyboardEvent) {
      const menu = workspaceMenu.current
      if (!event.defaultPrevented && event.key === 'Escape' && menu?.open) {
        menu.open = false
        menu.querySelector('summary')?.focus()
      }
    }
    document.addEventListener('pointerdown', dismiss)
    document.addEventListener('keydown', dismissOnEscape)
    return () => {
      document.removeEventListener('pointerdown', dismiss)
      document.removeEventListener('keydown', dismissOnEscape)
    }
  }, [])
  useEffect(() => {
    const mq = matchMedia('(max-width: 760px)')
    const collapseSheet = () => {
      setMobileNav(mq.matches)
      if (!mq.matches) setDialog(prev => prev === 'nav' ? null : prev)
    }
    mq.addEventListener('change', collapseSheet)
    return () => mq.removeEventListener('change', collapseSheet)
  }, [])
  useEffect(() => {
    const onKey = (event: globalThis.KeyboardEvent) => {
      if (event.defaultPrevented || event.isComposing || event.repeat ||
          event.key.toLowerCase() !== 'k' || !(event.ctrlKey || event.metaKey) ||
          event.altKey || event.shiftKey || dialog ||
          document.querySelector('dialog[open], [role="dialog"][aria-modal="true"]')) return
      const target = event.target instanceof Element ? event.target : null
      if (target?.closest("textarea, input, [contenteditable], [role='textbox'], .xterm")) return
      event.preventDefault()
      setDialog('command')
    }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [dialog])

  function focusWorkspace() {
    document.getElementById('hv2-main')?.focus()
  }
  function toggleNavigation() {
    if (mobileNav) setDialog('nav')
    else onCollapseChange()
  }
  return (
    <>
      <a className="hv2-skip" href="#hv2-main" onClick={event => {
        event.preventDefault()
        focusWorkspace()
      }}>Skip to main content</a>
      <aside className="hv2-rail">
        <div className="hv2-brand">
          <HermesMark />
          <span><strong>Hermes</strong><small>OPERATOR CONSOLE</small></span>
          {railBrandSlot}
        </div>
        <RailLinks nav={nav} />
        <div className="hv2-rail-credits">{railFooter}</div>
        <div className="hv2-rail-foot">
          <div className="hv2-edition"><Monitor size={13} aria-hidden="true"/><span>Dashboard V2</span></div>
        </div>
      </aside>
      <header className="hv2-topbar">
        <button className="hv2-icon hv2-nav-trigger" type="button" onClick={toggleNavigation}
          aria-label={mobileNav ? 'Open navigation' : collapsed ? 'Expand navigation' : 'Collapse navigation'}
          aria-haspopup={mobileNav ? 'dialog' : undefined} aria-expanded={mobileNav ? dialog === 'nav' : !collapsed}>
          <Menu size={19} className="hv2-mobile-icon" aria-hidden="true"/>
          {collapsed
            ? <PanelLeftOpen size={18} className="hv2-desktop-icon" aria-hidden="true"/>
            : <PanelLeftClose size={18} className="hv2-desktop-icon" aria-hidden="true"/>}
        </button>
        <div className="hv2-crumb"><span>{section}</span><ChevronRight size={13} aria-hidden="true"/><b>{title}</b></div>
        <div className="hv2-top-tools">
          {actions}
          <details className="hv2-workspace-popover" ref={workspaceMenu}>
            <summary className="hv2-icon" aria-label="Workspace and account" title="Workspace and account">
              <Users size={17} aria-hidden="true"/>
            </summary>
            <div className="hv2-workspace-menu">{workspaceControls}</div>
          </details>
          <ChromeHintButton label="Search dashboard destinations" hint="Find a page · Ctrl or ⌘ K"
            className="hv2-top-search" open={() => setDialog('command')}><Search size={17} aria-hidden="true"/></ChromeHintButton>
          <ChromeHintButton label="V2 appearance settings" hint="Change color palette and motion"
            className="hv2-top-settings" open={() => setDialog('settings')}><Settings2 size={17} aria-hidden="true"/></ChromeHintButton>
        </div>
      </header>
      {dialog === 'nav' && (
        <ScopedDialog kind="nav" title="Navigation" close={close}>
          <RailLinks nav={nav} close={close} />
        </ScopedDialog>
      )}
      {dialog === 'command' && (
        <ScopedDialog kind="command" title="Find a destination" close={close}>
          <RouteSearch nav={nav} close={close} />
        </ScopedDialog>
      )}
      {dialog === 'settings' && (
        <ScopedDialog kind="settings" title="V2 appearance settings" close={close}>
          <V2AppearancePanel theme={theme} onThemeChange={onThemeChange}
            motion={motion} onMotionChange={onMotionChange} switchControl={switchControl} />
        </ScopedDialog>
      )}
    </>
  )
}
