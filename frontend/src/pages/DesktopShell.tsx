import { useState } from "react";
import { ChatView } from "../components/ChatView";
import { NewSessionModal } from "../components/NewSessionModal";
import { SandboxPanel } from "../components/SandboxPanel";
import { Sidebar } from "../components/Sidebar";
import type { ShellProps } from "./AppShell";

// The original fixed 3-pane desktop layout -- unchanged behavior from
// before the mobile split, just extracted into its own component so
// AppShell can branch between this and MobileShell without duplicating
// either one's internals. `sidebarCollapsed` stays local here (the
// desktop icon-rail collapse is a desktop-only concept -- MobileShell's
// drawer open/closed state is unrelated and doesn't share this).
export function DesktopShell(props: ShellProps) {
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);

  const {
    user,
    repos,
    sessions,
    sessionsLoaded,
    activeId,
    onSelect,
    onLogout,
    onNewSession,
    selectedSession,
    messages,
    liveStatus,
    sandboxOpen,
    onToggleSandbox,
    onSend,
    lastFileEdit,
    lastFileRemoved,
    fileEditLog,
    terminalLines,
    planSteps,
    planUpdatedAt,
    planPhase,
    planMode,
    previousPlans,
    onApprovePlan,
    onRequestPlanChanges,
    showNewSession,
    onCloseNewSession,
    onSessionCreated,
  } = props;

  return (
    <div className="flex h-screen w-screen overflow-hidden bg-canvas">
      <Sidebar
        sessions={sessions}
        sessionsLoaded={sessionsLoaded}
        activeId={activeId}
        onSelect={onSelect}
        user={user}
        onLogout={onLogout}
        repos={repos}
        onNewSession={onNewSession}
        collapsed={sidebarCollapsed}
        onToggleCollapse={() => setSidebarCollapsed((collapsed) => !collapsed)}
      />
      {selectedSession ? (
        <ChatView
          session={selectedSession}
          messages={messages}
          liveStatus={liveStatus}
          sandboxOpen={sandboxOpen}
          onToggleSandbox={onToggleSandbox}
          onSend={onSend}
        />
      ) : (
        <div className="flex flex-1 items-center justify-center text-[13px] text-zinc-600">
          {sessions.length === 0 ? "Start a new session to get going." : "Select a session."}
        </div>
      )}
      {selectedSession && sandboxOpen && (
        <SandboxPanel
          session={selectedSession}
          onClose={() => onToggleSandbox()}
          lastFileEdit={lastFileEdit}
          lastFileRemoved={lastFileRemoved}
          fileEditLog={fileEditLog}
          terminalLines={terminalLines}
          planSteps={planSteps}
          planUpdatedAt={planUpdatedAt}
          planPhase={planPhase}
          planMode={planMode}
          previousPlans={previousPlans}
          onApprovePlan={onApprovePlan}
          onRequestPlanChanges={onRequestPlanChanges}
        />
      )}
      {showNewSession && (
        <NewSessionModal repos={repos} onClose={onCloseNewSession} onCreated={onSessionCreated} />
      )}
    </div>
  );
}
