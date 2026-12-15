import { useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { DesktopShell } from "./DesktopShell";
import { MobileShell } from "./MobileShell";
import { PendingApproval } from "../components/PendingApproval";
import { api } from "../lib/api";
import { toUiSession } from "../lib/transform";
import { useSessionChat } from "../lib/useSessionChat";
import { PLAN_APPROVAL_MARKER } from "../lib/plan";
import { useViewport } from "../lib/useViewport";
import type { ChatMessage, CurrentUser, GithubRepo, RemoteSession, Session } from "../types";

// How often the session list re-fetches while at least one session isn't
// in a terminal-ish state -- there's no push channel for "a session's
// status/PR fields changed" the way there is for chat content (that's
// what the per-session SSE connection in useSessionChat is for), so a
// short poll is the simplest thing that keeps the sidebar and header
// honest without adding a second live channel just for this.
const SESSION_POLL_MS = 5000;

type SessionChatState = ReturnType<typeof useSessionChat>;

// The shared contract both DesktopShell and MobileShell render from --
// both wrap the *same* Sidebar/ChatView/SandboxPanel components around
// this same data, they just lay them out differently (a fixed 3-pane row
// vs. a full-screen single-active-view + drawer). Shell-specific concerns
// (desktop's sidebar-collapse state, mobile's drawer-open/view state)
// stay local to each shell instead of living here.
export interface ShellProps {
  user: CurrentUser;
  repos: GithubRepo[];
  sessions: Session[];
  sessionsLoaded: boolean;
  activeId: string | null;
  onSelect: (id: string) => void;
  onLogout: () => void;
  onNewSession: () => void;
  selectedSession: Session | null;
  messages: ChatMessage[];
  liveStatus?: string | null;
  sandboxOpen: boolean;
  onToggleSandbox: () => void;
  onSend: (text: string, isResume?: boolean) => Promise<void>;
  lastFileEdit: SessionChatState["lastFileEdit"];
  lastFileRemoved: SessionChatState["lastFileRemoved"];
  fileEditLog: SessionChatState["fileEditLog"];
  terminalLines: SessionChatState["terminalLines"];
  planSteps: SessionChatState["planSteps"];
  planUpdatedAt: SessionChatState["planUpdatedAt"];
  planPhase: SessionChatState["planPhase"];
  planMode: SessionChatState["planMode"];
  previousPlans: SessionChatState["previousPlans"];
  onApprovePlan: () => void;
  onRequestPlanChanges: (text: string) => void;
  showNewSession: boolean;
  onCloseNewSession: () => void;
  onSessionCreated: (session: RemoteSession, initialMessage: string) => void;
}

export function AppShell() {
  const navigate = useNavigate();
  const { isDesktop } = useViewport();

  // `undefined` = still checking, `null` = checked and not logged in.
  const [user, setUser] = useState<CurrentUser | null | undefined>(undefined);

  useEffect(() => {
    api
      .me()
      .then(setUser)
      .catch(() => {
        setUser(null);
        navigate("/", { replace: true });
      });
  }, [navigate]);

  const [repos, setRepos] = useState<GithubRepo[]>([]);

  useEffect(() => {
    // Everything past this point (repos, sessions, SSE) is 403'd by
    // `get_approved_user` on the backend for a pending account -- no
    // point firing those requests before the admin's approved them.
    if (!user || !user.approved) return;
    api.repos().then(setRepos).catch(() => setRepos([]));
  }, [user]);

  const [sessions, setSessions] = useState<RemoteSession[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  // Fallback titles for sessions created this tab session, keyed by id --
  // see NewSessionModal's onCreated below. Not persisted anywhere; a
  // page refresh loses it and falls back to the repo-name title instead,
  // which is an acceptable trade for not touching the backend schema
  // just for this.
  const fallbackTitles = useRef<Record<string, string>>({});
  // Distinguishes "still fetching" from "genuinely no sessions yet" --
  // without this, Sidebar/MobileShell briefly show the real empty-state
  // copy for the one render before the fetch resolves, every page load.
  const [sessionsLoaded, setSessionsLoaded] = useState(false);

  useEffect(() => {
    if (!user || !user.approved) return;
    let cancelled = false;
    api
      .sessions()
      .then((remote) => {
        if (cancelled) return;
        setSessions(remote);
        setSelectedId((current) => current ?? remote[0]?.id ?? null);
      })
      .catch(() => {})
      .finally(() => {
        if (!cancelled) setSessionsLoaded(true);
      });
    return () => {
      cancelled = true;
    };
  }, [user]);

  // Keep the list fresh -- see SESSION_POLL_MS's comment above for why
  // this is a poll rather than another SSE connection.
  useEffect(() => {
    if (!user) return;
    // `runnable` counts as live: creating a session flips it there almost
    // immediately (the message is appended and the row queued), and a worker
    // claims it a moment later. Leaving it out meant a brand-new session
    // showed as queued and the poll never started, so the sidebar never
    // noticed it begin working.
    // Deliberately a Set<string>: `RemoteSession.status` is whatever the API
    // sent, not a value TypeScript has verified against `SessionStatus`.
    const LIVE = new Set<string>(["starting", "runnable", "running", "blocked"]);
    const hasLiveSession = sessions.some((s) => LIVE.has(s.status));
    if (!hasLiveSession) return;
    const interval = setInterval(() => {
      api.sessions().then(setSessions).catch(() => {});
    }, SESSION_POLL_MS);
    return () => clearInterval(interval);
  }, [user, sessions]);

  const patchSession = (id: string, patch: Partial<RemoteSession>) => {
    setSessions((current) => current.map((s) => (s.id === id ? { ...s, ...patch } : s)));
  };

  const {
    messages,
    liveStatus,
    send,
    lastFileEdit,
    lastFileRemoved,
    fileEditLog,
    terminalLines,
    planSteps,
    planUpdatedAt,
    planPhase,
    planMode,
    previousPlans,
  } = useSessionChat(
    selectedId,
    (prUrl, prNumber) => {
      if (selectedId) patchSession(selectedId, { pr_url: prUrl, pr_number: prNumber });
    },
    (status) => {
      // Previously the sidebar's status dot only ever updated via the
      // list poll below, which is gated on *already knowing* a session
      // is live -- a session that was idle and just got resumed never
      // tripped that gate, so it could stay stuck showing "Idle"
      // indefinitely. This is the real-time fix (session_status SSE
      // event, agent_loop's SessionWorker._update_status).
      if (selectedId) patchSession(selectedId, { status });
    },
  );

  const [sandboxOpen, setSandboxOpen] = useState(true);
  const [showNewSession, setShowNewSession] = useState(false);

  const uiSessions = sessions.map((s) => toUiSession(s, repos, fallbackTitles.current[s.id]));
  const selectedSession = uiSessions.find((s) => s.id === selectedId) ?? null;

  const handleLogout = () => {
    api.logout().finally(() => navigate("/", { replace: true }));
  };

  if (!user) {
    return <div className="flex h-screen w-screen items-center justify-center bg-canvas text-zinc-500" />;
  }

  if (!user.approved) {
    return <PendingApproval githubLogin={user.github_login} />;
  }

  const shellProps: ShellProps = {
    user,
    repos,
    sessions: uiSessions,
    sessionsLoaded,
    activeId: selectedId,
    onSelect: setSelectedId,
    onLogout: handleLogout,
    onNewSession: () => setShowNewSession(true),
    selectedSession,
    messages,
    liveStatus,
    sandboxOpen,
    onToggleSandbox: () => setSandboxOpen((o) => !o),
    onSend: send,
    lastFileEdit,
    lastFileRemoved,
    fileEditLog,
    terminalLines,
    planSteps,
    planUpdatedAt,
    planPhase,
    planMode,
    previousPlans,
    // Approval is sent as an ordinary follow-up message carrying an
    // explicit marker, not through a dedicated endpoint: it reuses the
    // exact path a `message_user(BLOCK)` reply already takes, so there is
    // no second way to wake a blocked worker, and the approval and the
    // message it arrives with are one atomic append to the event log.
    onApprovePlan: () => {
      void send(`${PLAN_APPROVAL_MARKER} Approved -- go ahead.`);
    },
    // No marker, so the gate stays shut: the agent revises and proposes
    // again rather than reading this as permission to start.
    onRequestPlanChanges: (text: string) => {
      void send(text);
    },
    showNewSession,
    onCloseNewSession: () => setShowNewSession(false),
    onSessionCreated: (session, initialMessage) => {
      fallbackTitles.current[session.id] = initialMessage.length > 60 ? `${initialMessage.slice(0, 57)}...` : initialMessage;
      setSessions((current) => [session, ...current]);
      setSelectedId(session.id);
      setShowNewSession(false);
    },
  };

  return isDesktop ? <DesktopShell {...shellProps} /> : <MobileShell {...shellProps} />;
}
