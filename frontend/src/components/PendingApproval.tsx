import { Clock } from "lucide-react";
import { motion } from "motion/react";
import { api } from "../lib/api";
import { Logo } from "./Logo";

// Shown by AppShell in place of the real app when `api.me()` succeeds
// but `approved` is false -- see backend/app/routers/auth.py's /approve
// for the admin-side half of this (a one-click link emailed on signup,
// see NotificationService). There's nothing to poll or refresh here:
// the admin's click flips the DB row, and the next full page load (or
// this screen's own "Check again") just re-reads it via /me.
export function PendingApproval({ githubLogin }: { githubLogin: string }) {
  return (
    <div className="relative flex min-h-screen flex-col items-center justify-center overflow-hidden bg-canvas px-6 text-center">
      <div className="pointer-events-none absolute inset-0 bg-grid [mask-image:radial-gradient(ellipse_70%_60%_at_50%_0%,black_10%,transparent_75%)]" />
      <motion.div
        initial={{ opacity: 0, y: 16 }}
        animate={{ opacity: 1, y: 0 }}
        transition={{ duration: 0.5, ease: [0.16, 1, 0.3, 1] }}
        className="relative z-10 flex flex-col items-center"
      >
        <Logo />
        <div className="glass glow-ring mt-10 flex w-full max-w-md flex-col items-center gap-3 rounded-2xl border border-white/[0.08] p-8">
          <span className="relative flex h-9 w-9 items-center justify-center">
            <span className="absolute inset-0 animate-pulse-slow rounded-full bg-accent-via/20" />
            <Clock size={22} className="relative text-zinc-300" />
          </span>
          <h1 className="text-lg font-semibold text-zinc-100">Waiting for approval</h1>
          <p className="text-sm leading-relaxed text-zinc-400">
            Signed in as <span className="text-zinc-200">{githubLogin}</span>. Built by a small team, so this is a
            hands-on showcase for now, not open self-serve access -- the project owner needs to approve your
            account before you can use it. A full public release is coming soon; you'll be able to get in as soon
            as you're approved.
          </p>
          <button
            type="button"
            onClick={() => window.location.reload()}
            className="mt-2 rounded-lg border border-white/10 bg-white/[0.04] px-4 py-2 text-xs font-medium text-zinc-300 transition active:scale-95 hover:bg-white/[0.08]"
          >
            Check again
          </button>
          <button
            type="button"
            onClick={() => api.logout().finally(() => window.location.assign("/"))}
            className="text-xs text-zinc-500 transition hover:text-zinc-300"
          >
            Log out
          </button>
        </div>
      </motion.div>
    </div>
  );
}
