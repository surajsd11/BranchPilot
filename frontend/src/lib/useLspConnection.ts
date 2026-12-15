// The one socket to the session's sandbox bridge, shared by everything in the
// workspace panel: Monaco's providers (lib/useLsp.ts), the mobile code view,
// and file loading (lib/useSandboxWorkspace.ts reads through it when it can,
// skipping backend -> agent_loop -> sandbox for every file).
import { useEffect, useMemo, useState } from "react";
import { LspClient, type LspStatus } from "./lspSocket";

// Sessions that have a sandbox (or are about to). Every other status has had
// its sandbox torn down, so only local navigation is possible.
export const LIVE_STATUSES = new Set(["running", "blocked", "starting", "runnable"]);

/** What the Files tab needs to read, served by the bridge. */
export interface WorkspaceReader {
  files(): Promise<string[]>;
  changed(): Promise<string[]>;
  read(path: string): Promise<string>;
  original(path: string): Promise<string>;
  diff(path: string): Promise<string>;
}

export function useLspConnection({
  sessionId,
  sessionStatus,
  enabled,
}: {
  sessionId: string;
  sessionStatus: string | undefined;
  enabled: boolean;
}): { client: LspClient | null; status: LspStatus; reader: WorkspaceReader | null } {
  const live = LIVE_STATUSES.has(sessionStatus ?? "");
  const [client, setClient] = useState<LspClient | null>(null);
  const [status, setStatus] = useState<LspStatus>({ phase: "idle", servers: {} });

  // Only while the workspace panel is showing a live session: connecting is
  // what wakes a resting sandbox, so nothing connects for a session nobody
  // is looking at.
  useEffect(() => {
    if (!enabled || !live) {
      setClient(null);
      setStatus({ phase: live ? "idle" : "unavailable", reason: live ? undefined : "session_ended", servers: {} });
      return;
    }
    const next = new LspClient(sessionId);
    setClient(next);
    const unsubscribe = next.subscribe(setStatus);
    next.start();
    return () => {
      unsubscribe();
      next.stop();
    };
  }, [sessionId, enabled, live]);

  const ready = status.phase === "ready";
  const reader = useMemo<WorkspaceReader | null>(
    () =>
      client && ready
        ? {
            files: () => client.request<string[]>("files", {}),
            changed: () => client.request<string[]>("changed", {}),
            read: (path) => client.request<string>("read", { path }),
            original: (path) => client.request<string>("original", { path }),
            diff: (path) => client.request<string>("diff", { path }),
          }
        : null,
    [client, ready],
  );

  return { client, status, reader };
}
