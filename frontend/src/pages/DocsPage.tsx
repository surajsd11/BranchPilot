// Public, unauthenticated docs page -- no api.me() gate like AppShell,
// intentionally so: linked straight from LoginScreen's header so a
// visitor can see how the product works before signing in with GitHub.
// Purely instructional -- no real backend URLs, tokens, or infra details.
import { useEffect, useRef } from "react";
import { Link, useNavigate } from "react-router-dom";
import {
  ArrowLeft,
  Eye,
  FolderTree,
  GitBranch,
  GitPullRequest,
  MessageSquare,
  PlayCircle,
  Plug,
} from "lucide-react";
import { motion, useMotionValue, useSpring } from "motion/react";
import { GithubMark } from "../components/GithubMark";
import { Logo } from "../components/Logo";
import { ParticleField } from "../components/ParticleField";
import { api } from "../lib/api";

const STEPS = [
  {
    icon: GithubMark,
    title: "Sign in with GitHub",
    body: "Continue with GitHub on the home screen. smudgee installs as a GitHub App with scoped, short-lived tokens -- never a personal access token -- so it only ever sees what you explicitly grant it.",
  },
  {
    icon: Plug,
    title: "Connect a repository",
    body: "From the sidebar, connect a repo through the GitHub App install flow. Only repos you grant the app access to show up here, and you can add or remove repos any time from GitHub's own app settings.",
  },
  {
    icon: GitBranch,
    title: "Start a session",
    body: "Pick a repo, a base branch, and a name for a new branch, then describe what you want done in plain language. Every session works on its own dedicated branch created off the base -- nothing is ever committed directly to an existing branch, base included.",
  },
  {
    icon: MessageSquare,
    title: "Chat with the agent",
    body: "Watch the agent read code, edit files, and run commands in real time. If it needs a decision only you can make, the session status flips to \"Needs you\" and waits for a reply -- send one and it picks up right where it left off, even if the session had gone idle.",
  },
  {
    icon: FolderTree,
    title: "Watch it work",
    body: "The workspace panel gives you a live, read-only view into the sandbox: a file tree with diffs, a terminal transcript, and the agent's running plan -- all streamed from the session's own isolated sandbox, not a shared machine.",
  },
  {
    icon: GitPullRequest,
    title: "Review the PR",
    body: "When the agent's done, it pushes its branch and opens a real pull request on GitHub. Review, comment, and merge it exactly like you would any other PR -- smudgee's job ends at the PR, yours takes it from there.",
  },
];

// Same entrance/scroll vocabulary as LoginScreen.tsx -- kept in sync
// deliberately (not extracted to a shared module yet, since only two
// pages use it) so both public pages read as one consistent product.
const heroContainer = {
  hidden: {},
  show: { transition: { staggerChildren: 0.09, delayChildren: 0.05 } },
};

const heroItem = {
  hidden: { opacity: 0, y: 16 },
  show: { opacity: 1, y: 0, transition: { duration: 0.6, ease: [0.16, 1, 0.3, 1] as const } },
};

const stepContainer = {
  hidden: {},
  show: { transition: { staggerChildren: 0.08 } },
};

export function DocsPage() {
  const navigate = useNavigate();

  // Living background -- identical treatment to LoginScreen.tsx's orb.
  const orbX = useMotionValue(0);
  const orbY = useMotionValue(0);
  const springX = useSpring(orbX, { stiffness: 40, damping: 20 });
  const springY = useSpring(orbY, { stiffness: 40, damping: 20 });

  useEffect(() => {
    function handlePointerMove(e: PointerEvent) {
      orbX.set((e.clientX / window.innerWidth - 0.5) * 50);
      orbY.set((e.clientY / window.innerHeight - 0.5) * 50);
    }
    window.addEventListener("pointermove", handlePointerMove);
    return () => window.removeEventListener("pointermove", handlePointerMove);
  }, [orbX, orbY]);

  // Magnetic CTA -- identical treatment to LoginScreen.tsx's.
  const ctaRef = useRef<HTMLAnchorElement>(null);
  const ctaX = useMotionValue(0);
  const ctaY = useMotionValue(0);
  const ctaSpringX = useSpring(ctaX, { stiffness: 300, damping: 20 });
  const ctaSpringY = useSpring(ctaY, { stiffness: 300, damping: 20 });
  const glowX = useMotionValue(50);
  const glowY = useMotionValue(50);

  function handleCtaMouseMove(e: React.MouseEvent<HTMLAnchorElement>) {
    const rect = ctaRef.current?.getBoundingClientRect();
    if (!rect) return;
    const relX = e.clientX - rect.left;
    const relY = e.clientY - rect.top;
    ctaX.set((relX / rect.width - 0.5) * 10);
    ctaY.set((relY / rect.height - 0.5) * 10);
    glowX.set((relX / rect.width) * 100);
    glowY.set((relY / rect.height) * 100);
  }

  function handleCtaMouseLeave() {
    ctaX.set(0);
    ctaY.set(0);
  }

  return (
    <div className="relative min-h-screen overflow-hidden bg-canvas">
      <div className="pointer-events-none absolute inset-0 bg-grid [mask-image:radial-gradient(ellipse_70%_60%_at_50%_0%,black_10%,transparent_75%)]" />
      <motion.div
        style={{ x: springX, y: springY }}
        className="pointer-events-none absolute -top-40 left-1/2 h-[560px] w-[860px] -translate-x-1/2 rounded-full bg-gradient-to-br from-white/15 via-zinc-700/10 to-transparent blur-3xl animate-pulse-slow"
      />
      <ParticleField />

      <div className="relative z-10 flex min-h-screen flex-col">
        <header className="flex items-center justify-between px-6 py-6 sm:px-10">
          <Logo />
          <button
            onClick={() => navigate("/")}
            className="flex items-center gap-1.5 text-sm text-zinc-400 transition hover:text-zinc-200"
          >
            <ArrowLeft size={15} />
            Back
          </button>
        </header>

        <main className="mx-auto flex w-full max-w-3xl flex-1 flex-col px-6 pb-24">
          <motion.div variants={heroContainer} initial="hidden" animate="show">
            <motion.div
              variants={heroItem}
              className="mb-3 inline-flex w-fit items-center gap-2 rounded-full border border-white/10 bg-white/[0.03] px-3 py-1 text-xs font-medium text-zinc-400"
            >
              <Eye size={12} />
              How it works
            </motion.div>

            <motion.h1
              variants={heroItem}
              className="text-3xl font-bold tracking-tight text-zinc-400 sm:text-4xl"
            >
              From a repo to a
              <span className="text-gradient"> reviewed PR</span>
            </motion.h1>

            <motion.p variants={heroItem} className="mt-4 max-w-xl text-balance text-base text-zinc-400">
              smudgee connects to a GitHub repo, works inside its own cloud sandbox, and hands the
              result back as a pull request. Here's the whole flow, start to finish.
            </motion.p>
          </motion.div>

          {/* First thing on the page, above the how-it-works steps.
              The app is invite-only, so for most arrivals this is the
              only way to see it work at all -- making them read the
              whole flow before finding that out gets the order wrong
              (claude/replay-demo-plan.md). */}
          <motion.div
            initial={{ opacity: 0, y: 16 }}
            whileInView={{ opacity: 1, y: 0 }}
            viewport={{ once: true }}
            className="glass glow-ring mt-10 rounded-2xl border border-white/[0.06] p-5"
          >
            <div className="flex flex-wrap items-center gap-4">
              <div className="flex h-10 w-10 shrink-0 items-center justify-center rounded-lg bg-gradient-to-br from-white/[0.08] to-white/[0.02] text-accent-to">
                <PlayCircle size={19} strokeWidth={2} />
              </div>
              <div className="min-w-0 flex-1">
                <h3 className="text-sm font-semibold text-zinc-100">Watch a real session</h3>
                <p className="mt-1 text-[13px] leading-relaxed text-zinc-500">
                  A session that actually ran on this repo, replayed through the real interface —
                  plan, tool calls, terminal, the failures it hit and how it recovered. Not a video:
                  the recording drives the same components the live app uses.
                </p>
              </div>
              <Link
                to="/replay"
                className="shrink-0 rounded-lg border border-white/[0.12] px-4 py-2 text-[13px] font-medium text-zinc-100 transition hover:border-white/25 hover:bg-white/[0.04]"
              >
                Play replay
              </Link>
            </div>
          </motion.div>

          <motion.ol
            variants={stepContainer}
            initial="hidden"
            whileInView="show"
            viewport={{ once: true, amount: 0.15 }}
            className="mt-12 flex flex-col gap-3"
          >
            {STEPS.map((step, i) => (
              <motion.li
                key={step.title}
                variants={heroItem}
                className="glass glow-ring flex gap-4 rounded-2xl border border-white/[0.06] p-5 transition hover:border-white/[0.12]"
              >
                <div className="flex shrink-0 flex-col items-center">
                  <div className="flex h-9 w-9 items-center justify-center rounded-lg bg-gradient-to-br from-white/[0.08] to-white/[0.02] text-accent-to">
                    <step.icon size={17} strokeWidth={2} />
                  </div>
                  {i < STEPS.length - 1 && <div className="mt-2 w-px flex-1 bg-white/[0.06]" />}
                </div>
                <div className="pb-1">
                  <div className="mb-1 flex items-center gap-2">
                    <span className="text-[11px] font-semibold text-zinc-600">
                      {String(i + 1).padStart(2, "0")}
                    </span>
                    <h3 className="text-sm font-semibold text-zinc-100">{step.title}</h3>
                  </div>
                  <p className="text-[13px] leading-relaxed text-zinc-500">{step.body}</p>
                </div>
              </motion.li>
            ))}
          </motion.ol>

          <motion.a
            ref={ctaRef}
            href={api.loginUrl}
            onMouseMove={handleCtaMouseMove}
            onMouseLeave={handleCtaMouseLeave}
            style={{ x: ctaSpringX, y: ctaSpringY }}
            initial={{ opacity: 0, y: 16 }}
            whileInView={{ opacity: 1, y: 0 }}
            viewport={{ once: true }}
            transition={{ duration: 0.6, ease: [0.16, 1, 0.3, 1] }}
            whileTap={{ scale: 0.96 }}
            className="group relative mt-12 inline-flex w-fit items-center gap-2.5 overflow-hidden rounded-xl bg-zinc-200 px-6 py-3.5 text-sm font-semibold text-zinc-900 shadow-[0_0_0_1px_rgba(255,255,255,0.08)]"
          >
            <motion.span
              aria-hidden
              className="pointer-events-none absolute inset-0 opacity-0 transition-opacity duration-300 group-hover:opacity-100"
              style={{
                background: `radial-gradient(120px circle at ${glowX}% ${glowY}%, rgba(147,197,253,0.35), transparent 70%)`,
              }}
            />
            <GithubMark size={18} />
            <span className="relative">Continue with GitHub</span>
          </motion.a>
        </main>
      </div>
    </div>
  );
}
