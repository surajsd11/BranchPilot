import { AnimatePresence, motion } from "motion/react";
import type { SessionStatus } from "../types";

// Real per-status hue, not just brightness -- a monochrome palette
// collapsed every status into shades of the same gray, which is what
// made sessions hard to tell apart at a glance in the sidebar.
// Conventional status-color semantics: blue for in-progress (matches the
// app's own accent color, so "blue = active" reads as one consistent
// idea), amber for "needs a human," red for a real failure, gray for
// settled/no-action-needed.
type StatusStyle = { label: string; dot: string; text: string; pulse?: boolean };

const STATUS_CONFIG: Record<SessionStatus, StatusStyle> = {
  starting: { label: "Starting", dot: "bg-blue-400", text: "text-blue-300", pulse: true },
  // Queued: the message is in the log and some worker will claim it, usually
  // within a second. Reads as in-progress because from the user's side it is.
  runnable: { label: "Queued", dot: "bg-blue-400", text: "text-blue-300", pulse: true },
  running: { label: "Working", dot: "bg-blue-500", text: "text-blue-300", pulse: true },
  blocked: { label: "Needs you", dot: "bg-amber-400", text: "text-amber-300", pulse: true },
  idle: { label: "Idle", dot: "bg-zinc-500", text: "text-zinc-400" },
  // Distinct from idle on purpose: idle is resumable, done is finished.
  done: { label: "Done", dot: "bg-emerald-500", text: "text-emerald-300" },
  failed: { label: "Failed", dot: "bg-red-500", text: "text-red-400" },
};

// A status the frontend has never heard of must not take the UI down with it.
// It happened: the backend gained `runnable` and `done`, this map did not, and
// `STATUS_CONFIG[status]` returned undefined -- so reading `.dot` threw and the
// whole session view unmounted. TypeScript could not help, because the value
// arrives as JSON at runtime and the union above is only an assertion about it.
// Rendering something neutral is always better than rendering nothing.
const UNKNOWN_STATUS: StatusStyle = { label: "Unknown", dot: "bg-zinc-600", text: "text-zinc-400" };

function styleFor(status: SessionStatus): StatusStyle {
  return STATUS_CONFIG[status] ?? UNKNOWN_STATUS;
}

// Split out from StatusDot so BackendStatus (backend connectivity, not
// session status) can render the identical dot/pulse visual without a
// SessionStatus in hand -- same look, different domain.
export function Dot({ color, pulse }: { color: string; pulse?: boolean }) {
  return (
    <span className="relative flex h-2 w-2 shrink-0">
      {pulse && <span className={`absolute inline-flex h-full w-full animate-ping rounded-full ${color} opacity-60`} />}
      <span className={`relative inline-flex h-2 w-2 rounded-full ${color}`} />
    </span>
  );
}

export function StatusDot({ status }: { status: SessionStatus }) {
  const cfg = styleFor(status);
  return <Dot color={cfg.dot} pulse={cfg.pulse} />;
}

export function StatusBadge({ status }: { status: SessionStatus }) {
  const cfg = styleFor(status);
  return (
    // Crossfades label+color on every status change (starting -> running
    // -> blocked etc.) instead of an instant swap -- one of the more
    // frequent state transitions a user watches, worth making feel
    // deliberate. `mode="wait"` so the old label fully exits before the
    // new one enters, rather than overlapping mid-crossfade.
    <AnimatePresence mode="wait" initial={false}>
      <motion.span
        key={status}
        initial={{ opacity: 0, y: -2 }}
        animate={{ opacity: 1, y: 0 }}
        exit={{ opacity: 0, y: 2 }}
        transition={{ duration: 0.18 }}
        className={`inline-flex items-center gap-1.5 rounded-full border border-white/10 bg-white/[0.03] px-2.5 py-1 text-xs font-medium ${cfg.text}`}
      >
        <StatusDot status={status} />
        {cfg.label}
      </motion.span>
    </AnimatePresence>
  );
}
