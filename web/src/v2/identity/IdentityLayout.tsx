import type { ReactNode } from "react";
import "./identity.css";

/** Use a route-specific V2 presentation value without changing the native one. */
export function identityVariant<T>(enabled: boolean, v2: T, native: T): T;
export function identityVariant<T>(enabled: boolean, v2: T): T | undefined;
export function identityVariant<T>(enabled: boolean, v2: T, native?: T): T | undefined {
  return enabled ? v2 : native;
}

export function identityAnchor(enabled: boolean, id: string) {
  return enabled ? { id, tabIndex: -1 } : {};
}

export function IdentityHeader({ enabled = true, label, title, description, actions }: {
  enabled?: boolean;
  label?: string;
  title: string;
  description: string;
  actions?: ReactNode;
}) {
  if (!enabled) return null;
  return (
    <header className="hi-header">
      <div>
        {label && <p className="hi-kicker">{label}</p>}
        <h2>{title}</h2>
        <p>{description}</p>
      </div>
      {actions && <div className="hi-actions">{actions}</div>}
    </header>
  );
}

export function IdentityFacts({ entries }: { entries: { label: string; value: ReactNode }[] }) {
  return (
    <dl className="hi-facts">
      {entries.map(({ label, value }) => (
        <div key={label}><dt>{label}</dt><dd>{value}</dd></div>
      ))}
    </dl>
  );
}

export function IdentityLayout({ enabled, sidebar, children }: {
  enabled: boolean;
  sidebar: ReactNode;
  children: ReactNode;
}) {
  if (!enabled) return <>{children}</>;
  return (
    <div className="hi-layout">
      <div className="hi-sidebar">{sidebar}</div>
      <div className="hi-body">{children}</div>
    </div>
  );
}

export function IdentityIndex({ label, sections }: {
  label: string;
  sections: ReadonlyArray<{ id: string; label: string }>;
}) {
  function go(id: string) {
    const section = document.getElementById(id);
    if (!section) return;
    section.scrollIntoView({ block: "start" });
    section.focus({ preventScroll: true });
  }
  return (
    <nav className="hi-index" aria-label={label}>
      <p className="hi-kicker">{label}</p>
      {sections.map(({ id, label }) => (
        <button key={id} type="button" onClick={() => go(id)}>
          <span>{label}</span><span aria-hidden="true">↗</span>
        </button>
      ))}
    </nav>
  );
}
