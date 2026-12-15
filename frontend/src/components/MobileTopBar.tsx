import { GitBranch, Lock, Menu, PanelRightOpen } from "lucide-react";
import type { Session } from "../types";
import { Logo } from "./Logo";
import { StatusBadge } from "./StatusBadge";

// MobileShell's single header strip -- folds in what ChatHeader shows on
// desktop (title, repo/branch, status) alongside the hamburger that opens
// the sidebar drawer, rather than stacking two header bars on a
// phone-width screen. No session selected yet -> just the wordmark, so
// the empty state still has a coherent top bar. See the UI-revamp plan,
// Phases 3-4.
export function MobileTopBar({
  session,
  onOpenDrawer,
  onOpenWorkspace,
}: {
  session: Session | null;
  onOpenDrawer: () => void;
  // Undefined while there's no session yet (nothing to view a workspace
  // for) -- the button just doesn't render, same as ChatHeader's desktop
  // toggle has nothing to gate on to begin with in that state.
  onOpenWorkspace?: () => void;
}) {
  return (
    <div className="flex shrink-0 items-center gap-3 border-b border-white/[0.06] bg-surface-2/80 px-3 py-3">
      <button
        onClick={onOpenDrawer}
        aria-label="Open menu"
        className="flex h-10 w-10 shrink-0 items-center justify-center rounded-lg text-zinc-400 transition hover:bg-white/[0.06] hover:text-zinc-200"
      >
        <Menu size={19} />
      </button>

      {session ? (
        <div className="flex min-w-0 flex-1 items-center justify-between gap-2">
          <div className="min-w-0">
            <h1 className="truncate text-[13.5px] font-semibold text-zinc-100">{session.title}</h1>
            <div className="flex items-center gap-1.5 text-[11px] text-zinc-500">
              {session.repo.private && <Lock size={9} />}
              <span className="truncate">
                {session.repo.owner}/{session.repo.name}
              </span>
              {session.branchName && (
                <>
                  <span className="text-zinc-700">·</span>
                  <span className="flex shrink-0 items-center gap-1 font-mono text-[10.5px] text-zinc-500">
                    <GitBranch size={9} />
                    {session.branchName}
                  </span>
                </>
              )}
            </div>
          </div>
          <div className="flex shrink-0 items-center gap-2">
            <StatusBadge status={session.status} />
            {onOpenWorkspace && (
              <button
                onClick={onOpenWorkspace}
                aria-label="Open workspace"
                title="Files, terminal, and plan"
                className="flex h-9 w-9 shrink-0 items-center justify-center rounded-lg border border-white/10 bg-white/[0.03] text-zinc-400 transition hover:text-zinc-200"
              >
                <PanelRightOpen size={15} />
              </button>
            )}
          </div>
        </div>
      ) : (
        <Logo size="sm" />
      )}
    </div>
  );
}
