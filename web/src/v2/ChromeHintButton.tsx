import { useId, useState, type ReactNode } from "react";

export function ChromeHintButton({ label, hint, className, open, children }: {
  label: string;
  hint: string;
  className: string;
  open: () => void;
  children: ReactNode;
}) {
  const description = useId();
  const [dismissed, setDismissed] = useState(false);
  return (
    <span className="hv2-control-hint" data-dismissed={dismissed || undefined}
      onPointerLeave={() => setDismissed(false)}>
      <button type="button" aria-label={label} aria-describedby={description} aria-haspopup="dialog"
        className={"hv2-icon " + className} onClick={open} onBlur={() => setDismissed(false)}
        onKeyDown={event => {
          if (event.key === "Escape") setDismissed(true);
        }}>
        {children}
      </button>
      <span className="hv2-control-tooltip" id={description} role="tooltip"><span>{hint}</span></span>
    </span>
  );
}
