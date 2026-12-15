import { useEffect, useState } from "react";
import { AnimatePresence, motion } from "motion/react";
import type { ChatMessage, SessionStatus } from "../types";
import { MessageBubble } from "./MessageBubble";
import { StatusBadge } from "./StatusBadge";

// A small, honest product preview for the landing page hero -- not a
// static screenshot or a hand-built mockup. Renders the *real*
// MessageBubble/ToolCallCard/StatusBadge components (same ones ChatView
// uses) against a short scripted, looping transcript, so it can never
// visually drift out of sync with what the product actually looks like.
// See claude/... UI revamp plan, Phase 2.
const FRAMES: { status: SessionStatus; messages: ChatMessage[] }[] = [
  {
    status: "starting",
    messages: [
      { id: "u1", role: "user", text: "Fix the flaky test in auth.spec.ts", createdAt: "" },
    ],
  },
  {
    status: "running",
    messages: [
      { id: "u1", role: "user", text: "Fix the flaky test in auth.spec.ts", createdAt: "" },
      {
        id: "a1",
        role: "assistant",
        text: "Reading the test file and the token-refresh mock it depends on.",
        createdAt: "",
        toolCalls: [
          { id: "t1", tool: "open_file", status: "success", summary: "src/auth.spec.ts" },
        ],
      },
    ],
  },
  {
    status: "running",
    messages: [
      { id: "u1", role: "user", text: "Fix the flaky test in auth.spec.ts", createdAt: "" },
      {
        id: "a1",
        role: "assistant",
        text: "Found it -- a race condition in the token-refresh mock. Fixing it now.",
        createdAt: "",
        toolCalls: [
          { id: "t1", tool: "open_file", status: "success", summary: "src/auth.spec.ts" },
          {
            id: "t2",
            tool: "str_replace",
            status: "success",
            summary: "src/mocks/refreshToken.ts",
            detail: "- await refreshToken()\n+ await refreshToken({ awaitQueue: true })",
          },
        ],
      },
    ],
  },
  {
    status: "idle",
    messages: [
      { id: "u1", role: "user", text: "Fix the flaky test in auth.spec.ts", createdAt: "" },
      {
        id: "a1",
        role: "assistant",
        text: "Fixed and verified -- opened PR #142.",
        createdAt: "",
        toolCalls: [
          { id: "t1", tool: "open_file", status: "success", summary: "src/auth.spec.ts" },
          {
            id: "t2",
            tool: "str_replace",
            status: "success",
            summary: "src/mocks/refreshToken.ts",
            detail: "- await refreshToken()\n+ await refreshToken({ awaitQueue: true })",
          },
          { id: "t3", tool: "git_create_pr", status: "success", summary: "Fix flaky auth test" },
        ],
      },
    ],
  },
];

const FRAME_MS = 2600;

export function HeroPreview() {
  const [frame, setFrame] = useState(0);

  useEffect(() => {
    const id = setInterval(() => setFrame((f) => (f + 1) % FRAMES.length), FRAME_MS);
    return () => clearInterval(id);
  }, []);

  const current = FRAMES[frame];

  return (
    <div className="glass glow-ring w-full max-w-md overflow-hidden rounded-2xl border border-white/[0.08]">
      <div className="flex items-center justify-between border-b border-white/[0.06] px-4 py-2.5">
        <div className="flex items-center gap-1.5 text-[11px] text-zinc-500">
          <span className="h-2 w-2 rounded-full bg-white/10" />
          <span className="font-mono">fix/flaky-auth-test</span>
        </div>
        <AnimatePresence mode="wait">
          <motion.div
            key={current.status}
            initial={{ opacity: 0, y: -4 }}
            animate={{ opacity: 1, y: 0 }}
            exit={{ opacity: 0, y: 4 }}
            transition={{ duration: 0.25 }}
          >
            <StatusBadge status={current.status} />
          </motion.div>
        </AnimatePresence>
      </div>

      <div className="flex min-h-[220px] flex-col justify-end gap-3 p-4">
        <AnimatePresence mode="popLayout">
          {current.messages.map((message) => (
            <motion.div
              key={message.id + frame}
              layout
              initial={{ opacity: 0, y: 10 }}
              animate={{ opacity: 1, y: 0 }}
              transition={{ duration: 0.4, ease: [0.16, 1, 0.3, 1] }}
            >
              <MessageBubble message={message} />
            </motion.div>
          ))}
        </AnimatePresence>
      </div>
    </div>
  );
}
