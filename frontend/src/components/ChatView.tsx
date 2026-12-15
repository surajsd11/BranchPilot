import { useEffect, useLayoutEffect, useRef } from "react";
import { motion } from "motion/react";
import type { ChatMessage, Session, SessionStatus } from "../types";
import { ChatHeader } from "./ChatHeader";
import { Composer } from "./Composer";
import { MessageBubble } from "./MessageBubble";

// The resting states a returning user can write to. Mirrors the backend's
// own ACCEPTS_MESSAGES (backend/app/repositories/event_repository.py) minus
// the states only the backend ever sees.
const ENDED_STATUSES: SessionStatus[] = ["idle", "failed", "done"];

export function ChatView({
  session,
  messages,
  liveStatus,
  sandboxOpen,
  onToggleSandbox,
  onSend,
  hideHeader,
  readOnly,
}: {
  session: Session;
  messages: ChatMessage[];
  liveStatus?: string | null;
  sandboxOpen: boolean;
  onToggleSandbox: () => void;
  onSend: (text: string, isResume?: boolean) => Promise<void>;
  // MobileShell builds its own top app-bar (session title/status folded
  // in alongside the hamburger menu, per the UI-revamp plan) rather than
  // stacking two header bars on a phone-width screen -- this just skips
  // ChatHeader in that case instead of forking this component.
  hideHeader?: boolean;
  // The docs-page replay renders a *recording* through this component
  // (claude/replay-demo-plan.md). There is nothing to reply to, so the
  // composer is dropped entirely rather than shown disabled -- a greyed
  // input box invites a click and then explains nothing.
  readOnly?: boolean;
}) {
  // FR-9 + session resume (claude/session-resume-plan.md): a reply while
  // `blocked` gets delivered to the still-running worker directly; a
  // reply to a session that has come to rest instead wakes a fresh worker
  // back up with the full prior conversation reloaded from Postgres --
  // backend picks between the two transparently (SessionService.forward_message),
  // so the frontend just needs to stop hard-blocking the composer for
  // the ended states too.
  //
  // `done` belongs in this list and was missing from it. A session the
  // agent finished cleanly (message_user(DONE)) is released as `done`,
  // while one that merely stopped is `idle` -- so leaving `done` out
  // disabled the composer on exactly the sessions that went *well*, and
  // "pick this back up" was only offered after a session petered out.
  // `done` arrived with the Postgres-coordination rework, after this line
  // was written; the backend's own guard had the same gap.
  const isResume = ENDED_STATUSES.includes(session.status);
  const canReply = session.status === "blocked" || isResume;
  const composerPlaceholder =
    session.status === "blocked"
      ? undefined
      : session.status === "idle" || session.status === "done"
        ? "Send a message to pick this session back up…"
        : session.status === "failed"
          ? "Session failed — send a message to try again…"
          : "Waiting for the agent…";

  // Follow the conversation as it grows. Scrolls this container's own
  // scrollTop rather than calling `scrollIntoView` on the last bubble --
  // same reasoning as TerminalTab's comment: scrollIntoView walks up every
  // scrollable ancestor, which on mobile drags the whole shell around.
  //
  // Guarded on "was already near the bottom". Someone scrolled up reading
  // what the agent did ten tool calls ago should not be yanked back down
  // every time a chunk of text streams in -- that is the behaviour that
  // makes a live transcript unreadable rather than helpful.
  const scrollRef = useRef<HTMLDivElement>(null);
  const stickToBottom = useRef(true);

  useEffect(() => {
    const el = scrollRef.current;
    if (!el) return;
    const onScroll = () => {
      // 64px of slack: "near enough the bottom that they are following
      // along", not "pixel-exactly at the end", which streaming output
      // would fall out of constantly.
      stickToBottom.current = el.scrollHeight - el.scrollTop - el.clientHeight < 64;
    };
    el.addEventListener("scroll", onScroll, { passive: true });
    return () => el.removeEventListener("scroll", onScroll);
  }, []);

  // Layout effect, not effect: this runs after the DOM has the new content
  // but before paint, so the transcript never visibly jumps.
  useLayoutEffect(() => {
    const el = scrollRef.current;
    if (el && stickToBottom.current) el.scrollTop = el.scrollHeight;
  }, [messages]);

  return (
    // min-w-0 is load-bearing, not decorative: without it this flex item
    // refuses to shrink below its content's intrinsic width (long
    // unwrapped tool-call command text, mainly) once Sidebar + this +
    // SandboxPanel's combined width exceeds the viewport -- which forces
    // the whole AppShell row to silently overflow (clipped by its own
    // overflow-hidden, so invisible at rest) instead of this column
    // actually shrinking to its allotted space the way flex-1 implies it
    // should.
    //
    // Deliberately no explicit height class here (no `h-screen`/`h-dvh`)
    // -- flexbox's default `align-items: stretch` already gives this its
    // full height from whichever parent row wraps it (DesktopShell's
    // `h-screen` row or MobileShell's `h-dvh` one), so it's correct under
    // both without a mobile-only special case.
    //
    // `min-h-0` is the vertical twin of the `min-w-0` above, and just as
    // load-bearing: a flex item's default `min-height: auto` refuses to
    // shrink below its content, so without it this column grows to fit the
    // whole transcript instead of staying the height of its row. The
    // message list's `overflow-y-auto` then has nothing to scroll -- its
    // content always fits -- and the conversation silently overflows the
    // viewport rather than scrolling inside it.
    <div className="relative flex min-h-0 min-w-0 flex-1 flex-col bg-canvas">
      <div className="pointer-events-none absolute inset-x-0 top-0 h-64 bg-gradient-to-b from-white/[0.04] to-transparent" />

      {!hideHeader && (
        <ChatHeader session={session} sandboxOpen={sandboxOpen} onToggleSandbox={onToggleSandbox} />
      )}

      {liveStatus && (
        <div className="border-b border-white/[0.06] bg-accent-via/[0.06] px-6 py-1.5 text-center text-[11.5px] text-accent-to">
          {liveStatus}
        </div>
      )}

      <div ref={scrollRef} className="relative flex-1 overflow-y-auto">
        <div className="mx-auto flex max-w-3xl flex-col gap-5 px-6 py-6">
          {messages.length === 0 ? (
            <p className="pt-12 text-center text-[13px] text-zinc-600">No messages yet.</p>
          ) : (
            // Each bubble animates in once on mount (stable `key={m.id}`
            // means React never remounts an existing message just
            // because the list re-renders mid-stream) -- extends the
            // `fade-up` choreography already used on the marketing pages
            // into the authenticated app.
            messages.map((m) => (
              <motion.div
                key={m.id}
                initial={{ opacity: 0, y: 8 }}
                animate={{ opacity: 1, y: 0 }}
                transition={{ duration: 0.35, ease: [0.16, 1, 0.3, 1] }}
              >
                <MessageBubble message={m} />
              </motion.div>
            ))
          )}
        </div>
      </div>

      {!readOnly && (
        <Composer
          disabled={!canReply}
          placeholder={composerPlaceholder}
          onSend={(text) => onSend(text, isResume)}
        />
      )}
    </div>
  );
}
