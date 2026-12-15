// Owns everything about "the currently open session's conversation":
// loading its real history (GET .../messages), opening a live SSE
// connection for whatever's still in flight (GET .../events), merging
// the two into one message list, and sending follow-up replies. Kept as
// one hook (not split into a separate "just the SSE plumbing" hook)
// because the two are never used independently -- the live event stream
// only makes sense layered on top of a loaded history.
//
// What the events *do* once they arrive lives in useLiveSessionState --
// shared with the docs-page replay, which produces the same events from
// a recording instead of a socket (claude/replay-demo-plan.md). This
// file is the transport half: fetch, connect, send.
import { useEffect, useState } from "react";
import { api } from "./api";
import { toChatMessages } from "./transform";
import { useLiveSessionState } from "./useLiveSessionState";
import type { SessionEvent, SessionStatus } from "../types";

export function useSessionChat(
  sessionId: string | null,
  onSessionUpdate: (prUrl: string, prNumber: number) => void,
  onStatusChange: (status: SessionStatus) => void,
) {
  const [loading, setLoading] = useState(false);
  const live = useLiveSessionState({ onSessionUpdate, onStatusChange });
  const {
    apply,
    resetStreamState,
    appendUserMessage,
    setHistory,
    setLiveStatus,
    setPlanSteps,
    setPlanUpdatedAt,
    setPlanPhase,
    setPlanMode,
    setPreviousPlans,
  } = live;

  // Load real history whenever the selected session changes. Any
  // in-progress draft/live-status from the *previous* session gets
  // dropped here too -- it belongs to a connection that's about to close.
  useEffect(() => {
    resetStreamState();
    if (!sessionId) {
      setHistory([]);
      return;
    }
    let cancelled = false;
    setLoading(true);
    // Fetched alongside the message history, not from a `plan_update`
    // event: the plan is persisted on the session row precisely so it
    // survives a refresh or a reopened session. Before this, switching
    // sessions (or just pressing F5) left the Plan tab blank until the
    // agent happened to call update_plan again -- the concrete bug that
    // motivated persisting plans at all.
    api
      .session(sessionId)
      .then((remote) => {
        if (cancelled) return;
        setPlanMode(remote.plan_mode ?? false);
        setPlanPhase(remote.plan_phase ?? "researching");
        const plans = remote.plans ?? [];
        const active = plans[plans.length - 1];
        if (active) {
          setPlanSteps(active.steps ?? []);
          setPlanUpdatedAt(Date.now());
        }
        setPreviousPlans(plans.slice(0, -1));
      })
      .catch(() => {
        /* the plan panel is an accessory -- never block the chat on it */
      });

    api
      .messages(sessionId)
      .then((remote) => {
        if (!cancelled) setHistory(toChatMessages(remote));
      })
      .catch(() => {
        if (!cancelled) setHistory([]);
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [
    sessionId,
    resetStreamState,
    setHistory,
    setPlanMode,
    setPlanPhase,
    setPlanSteps,
    setPlanUpdatedAt,
    setPreviousPlans,
  ]);

  // The live SSE connection. Reopened only when `sessionId` itself
  // changes -- `apply` is referentially stable (see useLiveSessionState's
  // handler refs), so listing it here doesn't cost reconnections.
  useEffect(() => {
    if (!sessionId) return;

    const source = new EventSource(api.eventsUrl(sessionId), { withCredentials: true });

    source.onmessage = (raw) => {
      let event: SessionEvent;
      try {
        event = JSON.parse(raw.data);
      } catch {
        return; // malformed payload -- ignore rather than crash the connection
      }
      apply(event);
    };

    // EventSource retries transient drops on its own; nothing to do here
    // beyond letting the browser handle it -- explicit close (below) is
    // what actually ends the connection for good.
    source.onerror = () => {};

    return () => source.close();
  }, [sessionId, apply]);

  const send = async (text: string, isResume = false) => {
    if (!sessionId) return;
    // Optimistic append -- the real row will also come back through
    // history on the next session load, but showing it immediately
    // means the composer doesn't feel like it swallowed the message.
    appendUserMessage(text);
    if (isResume) {
      // Waking a genuinely-ended session back up (claude/session-resume-plan.md)
      // means minting a fresh token and standing up a new sandbox before
      // Agent Loop's own progress events ("preparing sandbox...",
      // "cloning repository...") start arriving -- that can take a few
      // real seconds with zero feedback otherwise. This is overwritten
      // the moment the first genuine status event lands.
      setLiveStatus("Resuming session…");
    }
    await api.sendMessage(sessionId, text);
  };

  return {
    messages: live.messages,
    liveStatus: live.liveStatus,
    loading,
    send,
    fileEditLog: live.fileEditLog,
    lastFileEdit: live.lastFileEdit,
    lastFileRemoved: live.lastFileRemoved,
    terminalLines: live.terminalLines,
    planSteps: live.planSteps,
    planUpdatedAt: live.planUpdatedAt,
    planPhase: live.planPhase,
    planMode: live.planMode,
    previousPlans: live.previousPlans,
  };
}
