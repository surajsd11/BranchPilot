// Everything a session's live event stream *does to the screen*, with no
// opinion about where those events came from.
//
// Extracted from useSessionChat.ts when the docs-page session replay
// (claude/replay-demo-plan.md) needed a second producer for the same
// events: the replay walks a recorded timeline on a timer instead of
// reading an `EventSource`, but it has to land in exactly the same state
// or it stops being a demo of the real product and becomes a second,
// drifting implementation of one.
//
// So the split is by *source*, not by feature: this file owns the
// reducer and every piece of state the reducer touches; the callers own
// the transport (useSessionChat: REST history + SSE; useReplay: a
// recorded array + setTimeout).
import { useCallback, useRef, useState } from "react";
import type {
  ChatMessage,
  FileEditEntry,
  FileRemovedEntry,
  PlanPhase,
  PlanStep,
  RemotePlan,
  SessionEvent,
  SessionStatus,
  TerminalLine,
  ToolCall,
} from "../types";

interface Options {
  onSessionUpdate: (prUrl: string, prNumber: number) => void;
  onStatusChange: (status: SessionStatus) => void;
}

export function useLiveSessionState({ onSessionUpdate, onStatusChange }: Options) {
  const [history, setHistory] = useState<ChatMessage[]>([]);
  const [draft, setDraft] = useState<ChatMessage | null>(null);
  const [liveStatus, setLiveStatus] = useState<string | null>(null);

  // Live workspace view state (claude/live-workspace-view-plan.md) --
  // parsed off this same event stream, deliberately not a second
  // `EventSource` (plan §6). `fileEditLog` is an ever-growing
  // this-session activity list (tree dirty-markers, tab activity dots);
  // `lastFileEdit` is just its most recent entry, kept separately so
  // `useSandboxWorkspace` can cheaply watch "did the file I have open
  // just change" without re-scanning the whole log on every event.
  const [fileEditLog, setFileEditLog] = useState<FileEditEntry[]>([]);
  const [lastFileEdit, setLastFileEdit] = useState<FileEditEntry | null>(null);
  // Deletions detected by the git-status-diff sync (claude/live-workspace-v2.md
  // §3) -- kept separate from fileEditLog/lastFileEdit rather than
  // folded in, since a removal needs materially different handling
  // downstream (drop from the tree, close the tab) than an edit does.
  const [lastFileRemoved, setLastFileRemoved] = useState<FileRemovedEntry | null>(null);
  const [terminalLines, setTerminalLines] = useState<TerminalLine[]>([]);
  // The agent's own plan (agent_loop/app/tools/plan.py's update_plan tool) --
  // replaced wholesale on every plan_update event (the model resends its
  // full current plan each call), not appended to like fileEditLog/
  // terminalLines above. `planUpdatedAt` exists purely so SandboxPanel's
  // unread-dot logic has a "did this change since last viewed" signal to
  // compare against, the same role `at: Date.now()` plays on
  // FileEditEntry/FileRemovedEntry -- steps themselves carry no timestamp.
  const [planSteps, setPlanSteps] = useState<PlanStep[]>([]);
  const [planUpdatedAt, setPlanUpdatedAt] = useState<number | null>(null);
  const [planPhase, setPlanPhase] = useState<PlanPhase>("researching");
  const [planMode, setPlanMode] = useState(false);
  const [previousPlans, setPreviousPlans] = useState<RemotePlan[]>([]);

  // Routed through refs so `apply` can stay referentially stable across
  // renders -- callers put it in effect dependency lists (the SSE effect
  // is keyed only on `sessionId`, and the replay driver's timer must not
  // be torn down and rebuilt on every parent render).
  const onSessionUpdateRef = useRef(onSessionUpdate);
  onSessionUpdateRef.current = onSessionUpdate;
  const onStatusChangeRef = useRef(onStatusChange);
  onStatusChangeRef.current = onStatusChange;

  // Clears everything the *stream* produced. Deliberately does not touch
  // `history`: the caller decides whether history is being replaced
  // (switching sessions) or rebuilt from zero (a replay seeking back to
  // the start), and those want different things.
  const resetStreamState = useCallback(() => {
    setDraft(null);
    setLiveStatus(null);
    setFileEditLog([]);
    setLastFileEdit(null);
    setLastFileRemoved(null);
    setTerminalLines([]);
    setPlanSteps([]);
    setPlanUpdatedAt(null);
    setPlanPhase("researching");
    setPlanMode(false);
    setPreviousPlans([]);
  }, []);

  const appendUserMessage = useCallback((text: string) => {
    setHistory((h) => [
      ...h,
      { id: `local-${Date.now()}-${h.length}`, role: "user", text, createdAt: new Date().toISOString() },
    ]);
  }, []);

  const apply = useCallback((event: SessionEvent) => {
    const emptyDraft = (): ChatMessage => ({
      id: `draft-${Date.now()}`,
      role: "assistant",
      createdAt: new Date().toISOString(),
      streaming: true,
    });

    switch (event.type) {
      case "text_delta":
        setDraft((current) => {
          const base = current ?? emptyDraft();
          return { ...base, text: (base.text ?? "") + event.text };
        });
        break;

      case "tool_call":
        setDraft((current) => {
          const base = current ?? emptyDraft();
          const toolCalls: ToolCall[] = [...(base.toolCalls ?? [])];
          const existing = toolCalls.findIndex((tc) => tc.id === event.id);
          const updated: ToolCall = {
            id: event.id,
            tool: event.tool,
            status: event.status,
            summary: event.summary,
            detail: existing >= 0 ? toolCalls[existing].detail : undefined,
          };
          if (existing >= 0) toolCalls[existing] = updated;
          else toolCalls.push(updated);
          return { ...base, toolCalls };
        });
        break;

      case "shell_output":
        // Best-effort: append into whichever tool call is currently
        // last in the draft's list. Correct as long as tool dispatch
        // is sequential (it is -- see SessionWorker._dispatch_all),
        // so there's never more than one "running" shell at a time to
        // disambiguate against by shell_id.
        setDraft((current) => {
          if (!current?.toolCalls?.length) return current;
          const toolCalls = [...current.toolCalls];
          const last = toolCalls[toolCalls.length - 1];
          toolCalls[toolCalls.length - 1] = { ...last, detail: (last.detail ?? "") + event.chunk };
          return { ...current, toolCalls };
        });
        // Separately, the Terminal tab's own raw buffer -- independent
        // of which chat bubble/tool call this chunk belongs to, and
        // kept regardless of whether the panel's Terminal tab is even
        // the one on screen right now (tabs are manual, not
        // auto-switching -- see claude/live-workspace-view-plan.md §6).
        setTerminalLines((lines) => [...lines, { stream: event.stream, chunk: event.chunk }]);
        break;

      case "file_edit":
        setLastFileEdit({ path: event.path, tool: event.tool, at: Date.now() });
        setFileEditLog((log) => [...log, { path: event.path, tool: event.tool, at: Date.now() }]);
        break;

      case "file_removed":
        setLastFileRemoved({ path: event.path, at: Date.now() });
        // Also counted as Files-tab activity (the unread-dot logic in
        // SandboxPanel just counts fileEditLog's length) -- a deletion
        // is exactly as much "something happened" as an edit is. The
        // removed path won't render in the tree anymore regardless, so
        // tagging it here has no other effect.
        setFileEditLog((log) => [...log, { path: event.path, tool: "removed", at: Date.now() }]);
        break;

      case "message_complete":
        setDraft((current) => {
          if (current) setHistory((h) => [...h, { ...current, streaming: false }]);
          return null;
        });
        break;

      case "plan_update":
        setPlanSteps(event.steps);
        setPlanUpdatedAt(Date.now());
        if (event.phase) setPlanPhase(event.phase);
        break;

      case "status":
        // Usage updates are telemetry, not progress messages. Keeping
        // them out of this single live-status slot avoids replacing a
        // meaningful banner such as "cloning repository...".
        if (event.kind !== "usage") setLiveStatus(event.text);
        break;

      case "session_status":
        onStatusChangeRef.current(event.status);
        break;

      case "done":
        setLiveStatus(null);
        onSessionUpdateRef.current(event.pr_url, event.pr_number);
        break;
    }
  }, []);

  return {
    // Derived view the chat renders -- the draft is the in-flight
    // assistant turn, appended after everything already settled.
    messages: draft ? [...history, draft] : history,
    apply,
    resetStreamState,
    appendUserMessage,
    setHistory,
    liveStatus,
    setLiveStatus,
    fileEditLog,
    lastFileEdit,
    lastFileRemoved,
    terminalLines,
    planSteps,
    setPlanSteps,
    planUpdatedAt,
    setPlanUpdatedAt,
    planPhase,
    setPlanPhase,
    planMode,
    setPlanMode,
    previousPlans,
    setPreviousPlans,
  };
}
