import { useEffect, useState } from "react";
import { Plus } from "lucide-react";
import { AnimatePresence, motion } from "motion/react";
import { ChatView } from "../components/ChatView";
import { MobileTopBar } from "../components/MobileTopBar";
import { NewSessionModal } from "../components/NewSessionModal";
import { SandboxPanel } from "../components/SandboxPanel";
import { Sidebar } from "../components/Sidebar";
import type { ShellProps } from "./AppShell";

// Phone/tablet layout (<1024px, see useViewport): a single full-screen
// active view -- chat or workspace -- plus a hamburger-triggered
// slide-over sidebar drawer, instead of DesktopShell's fixed 3-pane row.
// Reuses the exact same Sidebar/ChatView/SandboxPanel components
// DesktopShell does -- it wraps them differently, it doesn't fork them
// (see the UI-revamp plan, Phases 3-4).
export function MobileShell(props: ShellProps) {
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

  const [drawerOpen, setDrawerOpen] = useState(false);
  // The two view states this shell switches between -- reusing
  // ChatHeader's existing toggle icon/affordance conceptually (see
  // MobileTopBar), just repointed to swap the full-screen view instead
  // of showing/hiding a docked side panel the way DesktopShell does.
  const [mobileView, setMobileView] = useState<"chat" | "workspace">("chat");

  // Dropping back to chat whenever the selected session changes (picking
  // a different one from the drawer, or the list re-selecting after a
  // session ends) -- staying on a stale session's workspace view after
  // switching sessions would be disorienting.
  useEffect(() => {
    setMobileView("chat");
  }, [activeId]);

  if (selectedSession && mobileView === "workspace") {
    return (
      <div className="flex h-dvh w-screen flex-col overflow-hidden bg-canvas">
        <SandboxPanel
          session={selectedSession}
          onClose={() => setMobileView("chat")}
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
          isMobile
        />
      </div>
    );
  }

  return (
    <div className="relative flex h-dvh w-screen flex-col overflow-hidden bg-canvas">
      <MobileTopBar
        session={selectedSession}
        onOpenDrawer={() => setDrawerOpen(true)}
        onOpenWorkspace={selectedSession ? () => setMobileView("workspace") : undefined}
      />

      {selectedSession ? (
        <ChatView
          session={selectedSession}
          messages={messages}
          liveStatus={liveStatus}
          sandboxOpen={false}
          onToggleSandbox={() => setMobileView("workspace")}
          onSend={onSend}
          hideHeader
        />
      ) : (
        <div className="flex flex-1 flex-col items-center justify-center gap-4 px-6 text-center">
          <p className="text-[13px] text-zinc-600">
            {sessions.length === 0 ? "Start a new session to get going." : "Open the menu to pick a session."}
          </p>
          <button
            onClick={onNewSession}
            className="flex items-center gap-2 rounded-xl bg-zinc-200 px-5 py-2.5 text-sm font-semibold text-zinc-900 transition active:scale-[0.97]"
          >
            <Plus size={16} strokeWidth={2.5} />
            New session
          </button>
        </div>
      )}

      <AnimatePresence>
        {drawerOpen && (
          <>
            <motion.div
              key="backdrop"
              initial={{ opacity: 0 }}
              animate={{ opacity: 1 }}
              exit={{ opacity: 0 }}
              transition={{ duration: 0.2 }}
              onClick={() => setDrawerOpen(false)}
              className="fixed inset-0 z-40 bg-black/60"
            />
            <motion.div
              key="drawer"
              initial={{ x: "-100%" }}
              animate={{ x: 0 }}
              exit={{ x: "-100%" }}
              transition={{ duration: 0.28, ease: [0.16, 1, 0.3, 1] }}
              className="fixed inset-y-0 left-0 z-50"
            >
              <Sidebar
                sessions={sessions}
                sessionsLoaded={sessionsLoaded}
                activeId={activeId}
                onSelect={(id) => {
                  onSelect(id);
                  setDrawerOpen(false);
                }}
                user={user}
                onLogout={onLogout}
                repos={repos}
                onNewSession={() => {
                  setDrawerOpen(false);
                  onNewSession();
                }}
                // Always expanded -- the desktop icon-rail collapsed state
                // is a different concept from a drawer being open/closed
                // (see Sidebar.tsx). Its collapse button doubles as this
                // drawer's close affordance.
                collapsed={false}
                onToggleCollapse={() => setDrawerOpen(false)}
              />
            </motion.div>
          </>
        )}
      </AnimatePresence>

      <AnimatePresence>
        {showNewSession && (
          <NewSessionModal repos={repos} onClose={onCloseNewSession} onCreated={onSessionCreated} variant="sheet" />
        )}
      </AnimatePresence>
    </div>
  );
}
