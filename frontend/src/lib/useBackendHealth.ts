import { useEffect, useState } from "react";
import { api } from "./api";

export type BackendHealth = "checking" | "online" | "offline";

// 20s, not tighter -- this is a background connectivity indicator, not a
// realtime status feed; SSE (useSessionChat) is what actually needs low
// latency, this just needs to notice a down backend within a reasonable
// glance interval.
const POLL_INTERVAL_MS = 20_000;

export function useBackendHealth(): BackendHealth {
  const [health, setHealth] = useState<BackendHealth>("checking");

  useEffect(() => {
    let cancelled = false;

    const check = () => {
      api
        .health()
        .then(() => {
          if (!cancelled) setHealth("online");
        })
        .catch(() => {
          // Covers both a real HTTP error and a network-level failure
          // (unreachable host, DNS failure, CORS block) -- either way
          // the backend isn't answering, which is all this indicator
          // promises to report.
          if (!cancelled) setHealth("offline");
        });
    };

    check();
    const interval = setInterval(check, POLL_INTERVAL_MS);
    return () => {
      cancelled = true;
      clearInterval(interval);
    };
  }, []);

  return health;
}
