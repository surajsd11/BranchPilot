// The public "watch a real session" page (claude/replay-demo-plan.md).
//
// Everything below the transport bar is the product itself -- ChatView,
// PlanTab and TerminalTab, the same components /app renders -- driven by
// `useReplay` instead of an SSE connection. Nothing here reimplements a
// view; if it did, the page would slowly stop being evidence of anything.
//
// The Files tab is deliberately absent. It reads the sandbox over the
// API (useSandboxWorkspace), and the sandbox for a recorded session is
// long gone -- a tab that spins forever would undercut the one thing
// this page exists to establish.
import { useState } from "react";
import { Link } from "react-router-dom";
import { motion } from "framer-motion";
import { ChevronLeft, Pause, Play, RotateCcw, SquareTerminal, ListChecks } from "lucide-react";
import { ChatView } from "../components/ChatView";
import { PlanTab, TerminalTab } from "../components/SandboxPanel";
import { Logo } from "../components/Logo";
import { useReplay } from "../lib/useReplay";
import type { Session } from "../types";

const SOURCE = "/replay/retention-sweep.json";
const SPEEDS = [1, 2, 4];

function formatClock(ms: number): string {
  const total = Math.max(0, Math.round(ms / 1000));
  return `${Math.floor(total / 60)}:${String(total % 60).padStart(2, "0")}`;
}

export function ReplayPage() {
  const replay = useReplay(SOURCE);
  const [tab, setTab] = useState<"plan" | "terminal">("plan");

  // ChatView renders a session's header from a real `Session`. The
  // recording carries the handful of fields that are actually shown,
  // so this is a projection of the recorded session rather than a
  // fabricated one -- the status is `done` because that is how the
  // recorded session genuinely ended.
  const session: Session = {
    id: "replay",
    title: replay.meta?.title ?? "Session replay",
    repo: {
      id: "replay-repo",
      owner: replay.meta?.repo.split("/")[0] ?? "TaniKroos",
      name: replay.meta?.repo.split("/")[1] ?? "Steve",
      defaultBranch: "master",
      private: false,
    },
    branchName: replay.meta?.branch ?? "",
    status: "done",
    updatedAt: replay.meta?.recordedOn ?? "",
    planMode: replay.planMode,
    planPhase: replay.planPhase,
    plans: replay.previousPlans,
  };

  if (replay.loadFailed) {
    return (
      <div className="flex h-screen items-center justify-center bg-zinc-950 p-8 text-center">
        <div className="max-w-md">
          <p className="text-sm text-zinc-300">The session recording could not be loaded.</p>
          <Link to="/docs" className="mt-3 inline-block text-sm text-emerald-400 hover:underline">
            Back to the docs
          </Link>
        </div>
      </div>
    );
  }

  return (
    <div className="relative flex h-screen flex-col overflow-hidden bg-zinc-950 text-zinc-100">
      <header className="flex flex-wrap items-center gap-3 border-b border-zinc-800 px-4 py-3">
        <Link to="/docs" className="flex items-center gap-1.5 text-sm text-zinc-400 hover:text-zinc-100">
          <ChevronLeft className="h-4 w-4" />
          Docs
        </Link>
        <Logo size="sm" />
        <div className="min-w-0 flex-1">
          <h1 className="truncate text-sm font-semibold">{replay.meta?.title ?? "Loading…"}</h1>
          {replay.meta && (
            <p className="truncate text-xs text-zinc-500">
              {replay.meta.repo} · recorded {replay.meta.recordedOn} · {replay.meta.sourceEventCount} events over{" "}
              {Math.round(replay.meta.realDurationSeconds / 60)} min
            </p>
          )}
        </div>
        {/* Stated plainly and up front. A page that let someone believe
            they were watching a live agent would be worse than no page. */}
        <span className="rounded-full border border-amber-500/40 bg-amber-500/10 px-2.5 py-1 text-xs font-medium text-amber-300">
          Recorded session · not live
        </span>
      </header>

      <div className="flex items-center gap-3 border-b border-zinc-800 bg-zinc-900/40 px-4 py-2">
        <button
          onClick={replay.toggle}
          disabled={!replay.ready}
          className="flex h-8 w-8 items-center justify-center rounded-full bg-emerald-500 text-zinc-950 transition hover:bg-emerald-400 disabled:opacity-40"
          aria-label={replay.playing ? "Pause" : "Play"}
        >
          {replay.playing ? <Pause className="h-4 w-4" /> : <Play className="ml-0.5 h-4 w-4" />}
        </button>
        <button
          onClick={replay.restart}
          disabled={!replay.ready}
          className="flex h-8 w-8 items-center justify-center rounded-full border border-zinc-700 text-zinc-400 transition hover:text-zinc-100 disabled:opacity-40"
          aria-label="Restart"
        >
          <RotateCcw className="h-3.5 w-3.5" />
        </button>

        <input
          type="range"
          min={0}
          max={replay.durationMs || 1}
          value={replay.positionMs}
          onChange={(event) => replay.seek(Number(event.target.value))}
          disabled={!replay.ready}
          className="h-1 flex-1 cursor-pointer appearance-none rounded-full bg-zinc-700 accent-emerald-500"
          aria-label="Seek"
        />

        <span className="tabular-nums text-xs text-zinc-500">
          {formatClock(replay.positionMs)} / {formatClock(replay.durationMs)}
        </span>

        <div className="flex overflow-hidden rounded-md border border-zinc-700">
          {SPEEDS.map((value) => (
            <button
              key={value}
              onClick={() => replay.setSpeed(value)}
              className={`px-2 py-1 text-xs transition ${
                replay.speed === value ? "bg-emerald-500 text-zinc-950" : "text-zinc-400 hover:text-zinc-100"
              }`}
            >
              {value}×
            </button>
          ))}
        </div>
      </div>

      <div className="flex min-h-0 flex-1 flex-col lg:flex-row">
        <div className="flex min-h-0 min-w-0 flex-1 flex-col">
          <ChatView
            session={session}
            messages={replay.messages}
            sandboxOpen={false}
            onToggleSandbox={() => {}}
            onSend={async () => {}}
            hideHeader
            readOnly
          />
        </div>

        <aside className="flex min-h-0 w-full flex-col border-t border-zinc-800 lg:w-[420px] lg:border-l lg:border-t-0">
          <div className="flex gap-1 border-b border-zinc-800 px-2 py-1.5">
            <TabButton icon={ListChecks} label="Plan" active={tab === "plan"} onClick={() => setTab("plan")} />
            <TabButton
              icon={SquareTerminal}
              label="Terminal"
              active={tab === "terminal"}
              onClick={() => setTab("terminal")}
            />
          </div>
          <div className="min-h-0 flex-1 overflow-hidden">
            {tab === "plan" ? (
              <PlanTab
                steps={replay.planSteps}
                phase={replay.planPhase}
                planMode={replay.planMode}
                previousPlans={replay.previousPlans}
                // The approval already happened, in the recording. These
                // are inert rather than hidden so the Approve affordance
                // is still visible at the moment the plan is proposed --
                // that gate is a real part of what this demonstrates.
                onApprove={() => {}}
                onRequestChanges={() => {}}
              />
            ) : (
              <TerminalTab lines={replay.terminalLines} />
            )}
          </div>
        </aside>
      </div>

      {replay.ready && !replay.playing && replay.positionMs === 0 && (
        <motion.button
          initial={{ opacity: 0 }}
          animate={{ opacity: 1 }}
          onClick={replay.toggle}
          className="absolute inset-x-0 bottom-0 top-[7.5rem] z-20 flex items-center justify-center bg-zinc-950/70 backdrop-blur-sm"
        >
          <span className="flex items-center gap-3 rounded-full bg-emerald-500 px-6 py-3 text-sm font-semibold text-zinc-950 shadow-xl">
            <Play className="h-4 w-4" />
            Play a real session
          </span>
        </motion.button>
      )}
    </div>
  );
}

function TabButton({
  icon: Icon,
  label,
  active,
  onClick,
}: {
  icon: typeof ListChecks;
  label: string;
  active: boolean;
  onClick: () => void;
}) {
  return (
    <button
      onClick={onClick}
      className={`flex items-center gap-1.5 rounded-md px-3 py-1.5 text-xs font-medium transition ${
        active ? "bg-zinc-800 text-zinc-100" : "text-zinc-500 hover:text-zinc-300"
      }`}
    >
      <Icon className="h-3.5 w-3.5" />
      {label}
    </button>
  );
}
