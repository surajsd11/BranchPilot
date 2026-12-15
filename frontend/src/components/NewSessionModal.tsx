import { useEffect, useState } from "react";
import { ArrowUp, GitBranch, Loader2, X } from "lucide-react";
import { motion } from "motion/react";
import { ApiError, api } from "../lib/api";
import type { GithubRepo, RemoteSession } from "../types";

export function NewSessionModal({
  repos,
  onClose,
  onCreated,
  variant = "center",
}: {
  repos: GithubRepo[];
  onClose: () => void;
  // Passes the typed instruction back too -- `Session.title` has no
  // writer yet server-side (a known, pre-existing gap), so the caller
  // uses this to show something better than a placeholder immediately.
  onCreated: (session: RemoteSession, initialMessage: string) => void;
  // "sheet" (MobileShell) slides up from the bottom with `--radius-sheet`
  // top corners instead of the desktop centered-backdrop dialog -- same
  // form, same fields, just a different outer container/entrance for a
  // surface that assumes it doesn't have horizontal room to spare. See
  // the UI-revamp plan, Phase 3.
  variant?: "center" | "sheet";
}) {
  const [repoId, setRepoId] = useState(repos[0]?.id ?? "");
  const [message, setMessage] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // Every session always gets its own dedicated branch, created from
  // `baseBranch` and named `branchName` -- never commits land directly
  // on an existing branch, base included (claude/session-resume-plan.md).
  const selectedRepo = repos.find((r) => r.id === repoId);
  const [branches, setBranches] = useState<string[]>([]);
  const [branchesLoading, setBranchesLoading] = useState(false);
  const [baseBranch, setBaseBranch] = useState("");
  const [branchName, setBranchName] = useState("");
  // Plan mode (claude/plan-mode-plan.md): on by default. The gate is made
  // cheap rather than optional -- a one-step plan is a legitimate plan and
  // approving is one click -- but it is still a real extra round trip, so
  // a user who knows the task is trivial can turn it off here.
  const [planMode, setPlanMode] = useState(true);

  // Refetched from GitHub every time the selected repo changes -- always
  // live, never cached (see api.branches's own comment for why).
  useEffect(() => {
    if (!repoId || !selectedRepo) {
      setBranches([]);
      return;
    }
    let cancelled = false;
    setBranchesLoading(true);
    setBaseBranch(selectedRepo.default_branch);
    api
      .branches(repoId)
      .then((remote) => {
        if (!cancelled) setBranches(remote);
      })
      .catch(() => {
        // Best-effort -- the picker just falls back to the repo's own
        // known default branch as the only option (still set above),
        // rather than blocking session creation entirely over this.
        if (!cancelled) setBranches([]);
      })
      .finally(() => {
        if (!cancelled) setBranchesLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [repoId, selectedRepo]);

  const handleSubmit = async () => {
    if (!repoId || !message.trim() || !baseBranch || !branchName.trim()) return;
    setSubmitting(true);
    setError(null);
    try {
      const trimmed = message.trim();
      const session = await api.createSession(repoId, trimmed, baseBranch, branchName.trim(), planMode);
      onCreated(session, trimmed);
    } catch (err) {
      // A 503 here means Agent Loop rejected or couldn't be reached for
      // the hand-off -- see SessionService.create_session and
      // app/exceptions.py's AgentLoopUnavailable. The sandbox that was
      // provisioned for this attempt is already torn down by the time
      // this error surfaces, so this isn't a leak -- just a failed attempt.
      if (err instanceof ApiError && err.status === 503) {
        setError("Agent Loop couldn't start this session (it may be down, or hit an error connecting to the sandbox). The sandbox was cleaned up automatically -- check agent_loop's logs and try again.");
      } else {
        setError(err instanceof Error ? err.message : "Something went wrong.");
      }
    } finally {
      setSubmitting(false);
    }
  };

  const isSheet = variant === "sheet";

  return (
    <div
      className={`fixed inset-0 z-50 flex bg-black/60 backdrop-blur-sm ${
        isSheet ? "items-end justify-center" : "items-center justify-center"
      }`}
      onClick={onClose}
    >
      <motion.div
        onClick={(e) => e.stopPropagation()}
        initial={isSheet ? { y: "100%" } : { opacity: 0, y: 12 }}
        animate={isSheet ? { y: 0 } : { opacity: 1, y: 0 }}
        exit={isSheet ? { y: "100%" } : { opacity: 0, y: 12 }}
        transition={{ duration: 0.28, ease: [0.16, 1, 0.3, 1] }}
        className={`glow-ring w-full border border-white/[0.08] bg-surface p-5 shadow-2xl ${
          isSheet
            ? "max-h-[85dvh] overflow-y-auto rounded-t-sheet pb-safe"
            : "max-w-lg rounded-2xl"
        }`}
      >
        <div className="mb-4 flex items-center justify-between">
          <h2 className="text-sm font-semibold text-zinc-100">New session</h2>
          <button
            onClick={onClose}
            className="flex h-7 w-7 items-center justify-center rounded-lg text-zinc-500 transition hover:bg-white/[0.06] hover:text-zinc-300"
          >
            <X size={15} />
          </button>
        </div>

        {repos.length === 0 ? (
          <p className="rounded-lg border border-dashed border-white/[0.08] px-3 py-4 text-center text-[13px] text-zinc-500">
            Connect a repo first -- see the sidebar.
          </p>
        ) : (
          <div className="flex flex-col gap-3">
            <div>
              <label className="mb-1.5 block text-[11px] font-semibold uppercase tracking-wider text-zinc-600">
                Repository
              </label>
              <div className="flex items-center gap-2 rounded-lg border border-white/[0.08] bg-white/[0.02] px-2.5 py-2">
                <GitBranch size={14} className="shrink-0 text-zinc-600" />
                <select
                  value={repoId}
                  onChange={(e) => setRepoId(e.target.value)}
                  disabled={submitting}
                  className="w-full bg-transparent text-[13px] text-zinc-200 focus:outline-none"
                >
                  {repos.map((r) => (
                    <option key={r.id} value={r.id} className="bg-surface">
                      {r.owner}/{r.name}
                    </option>
                  ))}
                </select>
              </div>
            </div>

            <div className="flex gap-3">
              <div className="flex-1">
                <label className="mb-1.5 block text-[11px] font-semibold uppercase tracking-wider text-zinc-600">
                  Base branch
                </label>
                <div className="flex items-center gap-2 rounded-lg border border-white/[0.08] bg-white/[0.02] px-2.5 py-2">
                  <GitBranch size={14} className="shrink-0 text-zinc-600" />
                  <select
                    value={baseBranch}
                    onChange={(e) => setBaseBranch(e.target.value)}
                    disabled={submitting || branchesLoading}
                    className="w-full bg-transparent text-[13px] text-zinc-200 focus:outline-none disabled:opacity-50"
                  >
                    {/* The repo's own known default is always a valid option, even before (or if)
                        the live fetch above resolves -- and de-duped below in case it's also in
                        the fetched list, which it usually is. */}
                    {selectedRepo &&
                      [selectedRepo.default_branch, ...branches.filter((b) => b !== selectedRepo.default_branch)].map(
                        (b) => (
                          <option key={b} value={b} className="bg-surface">
                            {b}
                          </option>
                        ),
                      )}
                  </select>
                </div>
              </div>

              <div className="flex-1">
                <label className="mb-1.5 block text-[11px] font-semibold uppercase tracking-wider text-zinc-600">
                  New branch name
                </label>
                <input
                  value={branchName}
                  onChange={(e) => setBranchName(e.target.value)}
                  disabled={submitting}
                  placeholder="feature/my-change"
                  className="w-full rounded-lg border border-white/[0.08] bg-white/[0.02] px-2.5 py-2 text-[13px] text-zinc-200 placeholder:text-zinc-600 focus:border-white/[0.16] focus:outline-none"
                />
              </div>
            </div>

            <div>
              <label className="mb-1.5 block text-[11px] font-semibold uppercase tracking-wider text-zinc-600">
                What should the agent do?
              </label>
              <textarea
                value={message}
                onChange={(e) => setMessage(e.target.value)}
                disabled={submitting}
                rows={3}
                placeholder="Fix the failing test in..., add a health check endpoint, ..."
                className="w-full resize-none rounded-lg border border-white/[0.08] bg-white/[0.02] px-3 py-2.5 text-[13px] text-zinc-100 placeholder:text-zinc-600 focus:border-white/[0.16] focus:outline-none"
              />
            </div>

            <label className="flex cursor-pointer items-start gap-2.5 rounded-lg border border-white/[0.08] bg-white/[0.02] px-3 py-2.5">
              <input
                type="checkbox"
                checked={planMode}
                onChange={(e) => setPlanMode(e.target.checked)}
                disabled={submitting}
                className="mt-0.5 h-3.5 w-3.5 shrink-0 accent-zinc-200"
              />
              <span className="text-[12.5px] leading-snug text-zinc-300">
                Review the plan before any code changes
                <span className="mt-0.5 block text-[11.5px] text-zinc-500">
                  The agent explores the repo and proposes a plan first. It gets no file-editing, commit or
                  PR tools until you approve it.
                </span>
              </span>
            </label>

            {error && (
              <p className="rounded-lg border border-white/15 bg-white/[0.06] px-3 py-2.5 text-[12.5px] leading-relaxed text-zinc-200">
                {error}
              </p>
            )}

            <button
              onClick={handleSubmit}
              disabled={submitting || !repoId || !message.trim() || !baseBranch || !branchName.trim()}
              className="flex w-full items-center justify-center gap-2 rounded-xl bg-zinc-200 py-2.5 text-sm font-semibold text-zinc-900 transition disabled:opacity-40 enabled:hover:scale-[1.01] enabled:hover:bg-zinc-100"
            >
              {submitting ? (
                <Loader2 size={16} className="animate-spin" />
              ) : (
                <ArrowUp size={16} strokeWidth={2.5} />
              )}
              Start session
            </button>
          </div>
        )}
      </motion.div>
    </div>
  );
}
