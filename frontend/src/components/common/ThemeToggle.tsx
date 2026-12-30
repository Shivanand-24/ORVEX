import { Monitor, Moon, Sun } from "lucide-react";
import { useTheme, type ThemeMode } from "../../contexts/ThemeContext";

const OPTIONS: { mode: ThemeMode; label: string; icon: typeof Sun }[] = [
  { mode: "light", label: "Light theme", icon: Sun },
  { mode: "dark", label: "Dark theme", icon: Moon },
  { mode: "system", label: "System theme", icon: Monitor },
];

function ThemeToggle() {
  const { theme, setTheme } = useTheme();

  return (
    <div className="orvex-theme-toggle" role="group" aria-label="Color theme">
      {OPTIONS.map(({ mode, label, icon: Icon }) => {
        const active = theme === mode;
        return (
          <button
            key={mode}
            type="button"
            className={`orvex-theme-btn${active ? " active" : ""}`}
            aria-label={label}
            aria-pressed={active}
            title={label}
            onClick={() => setTheme(mode)}
          >
            <Icon size={14} strokeWidth={2} />
          </button>
        );
      })}
    </div>
  );
}

export default ThemeToggle;
