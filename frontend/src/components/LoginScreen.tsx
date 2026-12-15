import { useEffect, useRef } from "react";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { AlertTriangle, GitPullRequest, Info, PlayCircle, Sparkles, Terminal } from "lucide-react";
import { motion, useMotionValue, useSpring } from "motion/react";
import { api } from "../lib/api";
import { BackendStatus } from "./BackendStatus";
import { GithubMark } from "./GithubMark";
import { HeroPreview } from "./HeroPreview";
import { Logo } from "./Logo";
import { ParticleField } from "./ParticleField";

// Keyed off the `?error=` code backend/app/routers/auth.py's /callback
// redirects back with on a failed login -- a top-level browser
// navigation, so it can't just return a JSON error body the way the
// SPA's own fetch calls do (see that file's docstring). Unknown/missing
// codes fall through to a generic message rather than showing nothing.
const ERROR_MESSAGES: Record<string, string> = {
  github_unavailable: "GitHub's API didn't respond just now. This is usually temporary -- try again in a moment.",
  invalid_state: "That login attempt expired or looked invalid. Please try again.",
  access_denied: "GitHub sign-in was cancelled. Sign in again whenever you're ready.",
};

const FEATURES = [
  {
    icon: Terminal,
    title: "Isolated cloud sandboxes",
    desc: "Every session gets its own microVM — shell, files, and git, cleanly separated from the agent loop.",
  },
  {
    icon: Sparkles,
    title: "Chat-driven, tool-calling agent",
    desc: "Describe the change. Watch it read code, edit files, and run commands in real time.",
  },
  {
    icon: GitPullRequest,
    title: "Ships as a real PR",
    desc: "Scoped GitHub App installation tokens — never a PAT — push a branch and open the PR for you.",
  },
];

// Hero entrance choreography (motion/react) -- replaces the old
// per-element `animate-fade-up` + arbitrary `[animation-delay:Nms]` CSS
// stagger with a single orchestrated sequence. `heroItem` is reused by
// every direct child of the `heroContainer` below; the headline's two
// lines get their own nested stagger so the reveal reads line-by-line,
// not as one block.
const heroContainer = {
  hidden: {},
  show: { transition: { staggerChildren: 0.09, delayChildren: 0.05 } },
};

const heroItem = {
  hidden: { opacity: 0, y: 16 },
  show: { opacity: 1, y: 0, transition: { duration: 0.6, ease: [0.16, 1, 0.3, 1] as const } },
};

const featureContainer = {
  hidden: {},
  show: { transition: { staggerChildren: 0.1 } },
};

export function LoginScreen() {
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const errorCode = searchParams.get("error");
  const errorMessage = errorCode ? (ERROR_MESSAGES[errorCode] ?? "Something went wrong signing you in. Please try again.") : null;

  useEffect(() => {
    // Covers landing back on "/" with an already-valid session cookie
    // (e.g. a bookmark, or a browser-back after logging in) -- skip
    // straight past the pitch page instead of asking for a redundant
    // login. A 401 here just means "not logged in," which is the
    // expected steady state for this page -- caught and discarded, not
    // left as an unhandled rejection. Skipped entirely when there's an
    // error to show -- a failed callback can still leave a stale-but-401
    // session state, and silently redirecting past the error the user
    // just landed here to see would be worse than the redundant check.
    if (errorCode) return;
    api
      .me()
      .then(() => navigate("/app", { replace: true }))
      .catch(() => {});
  }, [navigate, errorCode]);

  // Strip `?error=...` from the URL once it's been read into state, so
  // refreshing the page (or sharing the link) doesn't keep re-showing a
  // login failure that's already been dealt with.
  useEffect(() => {
    if (errorCode) setSearchParams({}, { replace: true });
  }, [errorCode, setSearchParams]);

  // Living background: the blurred orb tracks pointer position at a
  // small, subtle offset (a spring, not a direct follow, so it trails
  // rather than snapping) -- same gradient/opacity-breathing as before,
  // now feels alive instead of static. No-op on touch devices (no
  // mousemove events fire), which is fine -- the orb just stays centered.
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

  // Magnetic CTA: a small spring-based pull toward the pointer on hover,
  // plus a radial glow positioned at the pointer within the button.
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
      {/* ambient background */}
      <div className="pointer-events-none absolute inset-0 bg-grid [mask-image:radial-gradient(ellipse_70%_60%_at_50%_0%,black_10%,transparent_75%)]" />
      <motion.div
        style={{ x: springX, y: springY }}
        className="pointer-events-none absolute -top-40 left-1/2 h-[560px] w-[860px] -translate-x-1/2 rounded-full bg-gradient-to-br from-white/15 via-zinc-700/10 to-transparent blur-3xl animate-pulse-slow"
      />
      <div className="pointer-events-none absolute bottom-[-12rem] right-[-8rem] h-[420px] w-[420px] rounded-full bg-zinc-700/15 blur-3xl" />
      <ParticleField />

      <div className="relative z-10 flex min-h-screen flex-col">
        <header className="flex items-center justify-between px-6 py-6 sm:px-10">
          <Logo />
          <div className="flex items-center gap-4">
            <BackendStatus />
            <Link to="/docs" className="text-sm text-zinc-400 transition hover:text-zinc-200">
              Docs
            </Link>
          </div>
        </header>

        <main className="mx-auto flex w-full max-w-6xl flex-1 flex-col justify-center px-6 pb-24">
          <motion.div
            variants={heroContainer}
            initial="hidden"
            animate="show"
            className="flex flex-col items-center gap-12 lg:flex-row lg:items-center lg:justify-between lg:gap-10"
          >
            <div className="flex flex-col items-center text-center lg:items-start lg:text-left">
              <motion.div
                variants={heroItem}
                className="mb-5 inline-flex items-center gap-2 rounded-full border border-white/10 bg-white/[0.03] px-3 py-1 text-xs font-medium text-zinc-400"
              >
                <span className="h-1.5 w-1.5 rounded-full bg-zinc-200" />
                v1 · shell · editor · git
              </motion.div>

              <h1 className="text-4xl font-bold tracking-tight text-zinc-400 sm:text-6xl">
                <motion.span variants={heroItem} className="block">
                  Your codebase,
                </motion.span>
                <motion.span variants={heroItem} className="text-gradient block">
                  worked on while you sleep.
                </motion.span>
              </h1>

              <motion.p
                variants={heroItem}
                className="mt-6 max-w-xl text-balance text-base text-zinc-400 sm:text-lg"
              >
                Connect a repo, describe what needs to change, and let an agent fix it inside its own
                sandbox — then review the PR it opens for you.
              </motion.p>

              {/* This is a small team's project, currently a hands-on
                  showcase rather than open self-serve access -- see
                  PendingApproval.tsx for the matching note once someone's
                  actually signed in and is waiting on approval. */}
              <motion.div
                variants={heroItem}
                className="mt-6 flex max-w-md items-start gap-2.5 rounded-xl border border-white/10 bg-white/[0.03] px-4 py-3 text-left text-[13px] text-zinc-400"
              >
                <Info size={15} className="mt-0.5 shrink-0 text-zinc-400" />
                <span>
                  Built by a small team, so access is limited to a hands-on showcase for now — a full public
                  release is coming soon.
                </span>
              </motion.div>

              {errorMessage && (
                <motion.div
                  variants={heroItem}
                  className="mt-6 flex max-w-md items-start gap-2.5 rounded-xl border border-white/15 bg-white/[0.06] px-4 py-3 text-left text-[13px] text-zinc-200"
                >
                  <AlertTriangle size={15} className="mt-0.5 shrink-0 text-zinc-300" />
                  <span>{errorMessage}</span>
                </motion.div>
              )}

              {/*
                A real <a>, not an onClick + client-side navigate: this has
                to be a full page load. The browser needs to actually leave
                this SPA, go to GitHub, and come back -- see
                backend/app/routers/auth.py for the redirect chain this
                kicks off (/api/auth/login -> GitHub -> /api/auth/callback
                -> back to this app's root, now with a session cookie set).
              */}
              <motion.a
                ref={ctaRef}
                href={api.loginUrl}
                onMouseMove={handleCtaMouseMove}
                onMouseLeave={handleCtaMouseLeave}
                style={{ x: ctaSpringX, y: ctaSpringY }}
                variants={heroItem}
                whileTap={{ scale: 0.96 }}
                className="group relative mt-10 inline-flex items-center gap-2.5 overflow-hidden rounded-xl bg-zinc-200 px-6 py-3.5 text-sm font-semibold text-zinc-900 shadow-[0_0_0_1px_rgba(255,255,255,0.08)]"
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

              {/* The alternative for everyone who cannot take the button
                  above -- which, while access is invite-only, is most
                  people who ever reach this page. Deliberately a peer of
                  the sign-in rather than a link in the header: saying
                  "access is limited" is only fair if the next thing on
                  screen actually shows the product working
                  (claude/replay-demo-plan.md). */}
              <motion.div variants={heroItem} className="mt-4">
                <Link
                  to="/replay"
                  className="group inline-flex items-center gap-2 rounded-xl border border-white/12 bg-white/[0.03] px-5 py-3 text-sm font-medium text-zinc-300 transition hover:border-white/25 hover:bg-white/[0.06] hover:text-zinc-100"
                >
                  <PlayCircle size={17} className="shrink-0" />
                  <span>Watch a real session instead</span>
                  <span className="text-zinc-500 transition group-hover:translate-x-0.5">&rarr;</span>
                </Link>
              </motion.div>

              <motion.p variants={heroItem} className="mt-4 text-xs text-zinc-500">
                Installs as a GitHub App with scoped, short-lived tokens — no personal access tokens, ever.
              </motion.p>
            </div>

            <motion.div variants={heroItem} className="w-full max-w-md shrink-0">
              <HeroPreview />
            </motion.div>
          </motion.div>

          <motion.div
            variants={featureContainer}
            initial="hidden"
            whileInView="show"
            viewport={{ once: true, amount: 0.3 }}
            className="mt-20 grid w-full grid-cols-1 gap-4 text-left sm:grid-cols-3"
          >
            {FEATURES.map((f) => (
              <motion.div
                key={f.title}
                variants={heroItem}
                className="glass glow-ring rounded-2xl border border-white/[0.06] p-5 transition hover:border-white/[0.12]"
              >
                <div className="mb-3 inline-flex h-9 w-9 items-center justify-center rounded-lg bg-gradient-to-br from-white/[0.08] to-white/[0.02] text-accent-to">
                  <f.icon size={17} strokeWidth={2} />
                </div>
                <h3 className="text-sm font-semibold text-zinc-100">{f.title}</h3>
                <p className="mt-1.5 text-[13px] leading-relaxed text-zinc-500">{f.desc}</p>
              </motion.div>
            ))}
          </motion.div>
        </main>
      </div>
    </div>
  );
}
