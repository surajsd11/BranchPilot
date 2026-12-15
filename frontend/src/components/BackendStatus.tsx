import { useBackendHealth, type BackendHealth } from "../lib/useBackendHealth";
import { Dot } from "./StatusBadge";

const CONFIG: Record<BackendHealth, { label: string; dot: string; text: string; pulse?: boolean }> = {
  checking: { label: "Checking backend…", dot: "bg-zinc-500", text: "text-zinc-400", pulse: true },
  online: { label: "Backend online", dot: "bg-emerald-500", text: "text-emerald-300" },
  offline: { label: "Backend unreachable", dot: "bg-red-500", text: "text-red-400" },
};

// Same pill visual as StatusBadge (session status), different domain --
// see useBackendHealth for the polling behavior this renders.
export function BackendStatus() {
  const health = useBackendHealth();
  const cfg = CONFIG[health];
  return (
    <span
      title={cfg.label}
      className={`inline-flex items-center gap-1.5 rounded-full border border-white/10 bg-white/[0.03] px-2.5 py-1 text-xs font-medium ${cfg.text}`}
    >
      <Dot color={cfg.dot} pulse={cfg.pulse} />
      {cfg.label}
    </span>
  );
}
