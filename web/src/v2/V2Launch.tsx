import type { ReactNode } from "react";
import { Sparkles } from "lucide-react";

export function V2Loading({ label, variant }: { label: string; variant?: "boot" | "progress" }) {
  return (
    <div className="hv2-launch-status" data-variant={variant} role="status">
      <span className="hv2-activity-ring" aria-hidden="true">
        {Array.from({ length: 12 }, (_, spoke) => <i key={spoke} />)}
      </span>
      <span>{label}</span>
    </div>
  );
}

export function V2Startup({ loading, children }: { loading: boolean; children: ReactNode }) {
  return loading ? <V2Loading label="Opening Dashboard V2…" variant="boot" /> : children;
}

export function V2LaunchProgress({ loading }: { loading: boolean }) {
  return loading ? <V2Loading label="Opening Dashboard V2…" variant="progress" /> : null;
}

export function V2LaunchButton({ loading, failed, collapsed, onClick }: {
  loading: boolean;
  failed: boolean;
  collapsed: boolean;
  onClick: () => void;
}) {
  const label = loading ? "Opening Dashboard V2" : failed ? "Reload to try V2" : "Open Dashboard V2";
  return (
    <button className="hv2-launch-cta" data-collapsed={collapsed || undefined} type="button"
      aria-label={label} title={label} disabled={loading} onClick={onClick}>
      <Sparkles size={14} aria-hidden="true" />
      <span>{loading ? "Opening V2…" : failed ? "Reload V2" : "Dashboard V2"}</span>
      <strong>{failed ? "Retry" : "V2"}</strong>
    </button>
  );
}
