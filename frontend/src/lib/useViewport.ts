import { useEffect, useState } from "react";

export interface Viewport {
  isDesktop: boolean;
  isTablet: boolean;
  isMobile: boolean;
}

// The line AppShell branches its whole layout on -- above this, the
// fixed 3-pane desktop shell (Sidebar 300px + SandboxPanel min 380px)
// has room to breathe; below it, Sidebar + SandboxPanel alone already
// eat ~680px, leaving too little for chat. Tablet (768-1023px) is
// treated identically to phone below -- see the UI-revamp plan for why
// tablet doesn't get its own bespoke layout -- but this hook still
// distinguishes it in case a caller wants the difference later.
const DESKTOP_QUERY = "(min-width: 1024px)";
const TABLET_QUERY = "(min-width: 768px) and (max-width: 1023px)";

export function useViewport(): Viewport {
  const [isDesktop, setIsDesktop] = useState(() => window.matchMedia(DESKTOP_QUERY).matches);
  const [isTablet, setIsTablet] = useState(() => window.matchMedia(TABLET_QUERY).matches);

  useEffect(() => {
    const desktopQuery = window.matchMedia(DESKTOP_QUERY);
    const tabletQuery = window.matchMedia(TABLET_QUERY);

    // The `change` event, not `resize` -- `resize` also fires on mobile
    // Safari when the on-screen keyboard opens/closes, which would
    // otherwise cause a spurious layout re-evaluation mid-typing.
    const handleDesktopChange = (e: MediaQueryListEvent) => setIsDesktop(e.matches);
    const handleTabletChange = (e: MediaQueryListEvent) => setIsTablet(e.matches);

    desktopQuery.addEventListener("change", handleDesktopChange);
    tabletQuery.addEventListener("change", handleTabletChange);
    return () => {
      desktopQuery.removeEventListener("change", handleDesktopChange);
      tabletQuery.removeEventListener("change", handleTabletChange);
    };
  }, []);

  return { isDesktop, isTablet, isMobile: !isDesktop && !isTablet };
}
