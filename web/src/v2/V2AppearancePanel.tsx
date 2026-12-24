import { Moon, Sun } from "lucide-react";
import { useId, type ReactNode } from "react";
import type { V2Motion, V2Theme } from "./liveChoice";

type AppearanceProps = {
  theme: V2Theme;
  motion: V2Motion;
  onThemeChange: (theme: V2Theme) => void;
  onMotionChange: (motion: V2Motion) => void;
  switchControl: ReactNode;
};

function Segment<Value extends string>({ label, value, options, onChange }: {
  label: string;
  value: Value;
  options: readonly { value: Value; name: string; icon?: ReactNode }[];
  onChange: (value: Value) => void;
}) {
  const name = useId();
  return (
    <fieldset className="hv2-segment-field">
      <legend>{label}</legend>
      <div className="hv2-segment" data-leading={value === options[0]?.value ? "true" : "false"}>
        {options.map(option => (
          <label key={option.value}>
            <input type="radio" name={name} value={option.value} checked={value === option.value}
              onChange={() => onChange(option.value)} />
            <span>{option.icon}{option.name}</span>
          </label>
        ))}
      </div>
    </fieldset>
  );
}

export function V2AppearancePanel({ theme, motion, onThemeChange, onMotionChange, switchControl }: AppearanceProps) {
  return (
    <div className="hv2-settings-body">
      <p className="hv2-settings-description">Preferences apply to V2 in this browser, not to your profile or history.</p>
      <Segment label="Color palette" value={theme} onChange={onThemeChange} options={[
        { value: "charcoal", name: "Charcoal", icon: <Moon size={15} aria-hidden="true" /> },
        { value: "light", name: "Light", icon: <Sun size={15} aria-hidden="true" /> },
      ]} />
      <Segment label="Motion" value={motion} onChange={onMotionChange} options={[
        { value: "system", name: "Follow device" },
        { value: "reduced", name: "Reduce" },
      ]} />
      <section className="hv2-version-settings" aria-label="Dashboard version">
        <h3>Dashboard version</h3>
        <p>Return to the original interface without interrupting your chat.</p>
        {switchControl}
      </section>
    </div>
  );
}
