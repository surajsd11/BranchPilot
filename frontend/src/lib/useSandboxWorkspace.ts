// Live workspace view (claude/live-workspace-view-plan.md, extended by
// claude/live-workspace-v2.md) -- the pull-only half of the panel's
// data. Deliberately separate from useSessionChat.ts (which owns the
// SSE connection itself): this hook only ever reacts to `lastFileEdit`/
// `lastFileRemoved` as plain input values, it never opens its own
// EventSource (plan §6 -- one connection, shared).
//
// Reads go through the sandbox's LSP bridge when its socket is up
// (lib/useLspConnection.ts): one round trip, instead of browser -> backend ->
// agent_loop -> sandbox, and it works while the session waits on the user,
// when agent_loop holds no lease to serve reads from (backend then falls back
// to GitHub, which cannot see unpushed work). HTTP stays as the fallback for
// everything.
import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, api } from "./api";
import type { WorkspaceReader } from "./useLspConnection";
import type { FileEditEntry, FileRemovedEntry } from "../types";

interface OpenFileState {
  content: string | null;
  // The file's content as of HEAD -- the "before" half of Monaco's
  // DiffEditor (v2 plan §4.1). Fetched *after* the content is already on
  // screen, and only for files that actually differ from HEAD when that is
  // known, so opening a file waits for exactly one read.
  original: string | null;
  loading: boolean;
}

export function useSandboxWorkspace(
  sessionId: string | null,
  sessionStatus: string | undefined,
  lastFileEdit: FileEditEntry | null,
  lastFileRemoved: FileRemovedEntry | null,
  reader: WorkspaceReader | null = null,
) {
  const [files, setFiles] = useState<string[]>([]);
  // True on a 409 (SessionNotActive -- no live Agent Loop owner to ask
  // right now) or any other fetch failure; the panel shows "not
  // available" rather than an empty tree or a crash.
  const [filesUnavailable, setFilesUnavailable] = useState(false);
  // Set from a 410 (SessionFilesGone): the session's branch no longer
  // exists on GitHub, almost always because it was auto-deleted when its
  // PR merged. Deliberately distinct from `filesUnavailable`, which means
  // "not right now" and is worth retrying.
  const [filesGone, setFilesGone] = useState<string | null>(null);
  // Distinguishes "still fetching the tree" from "genuinely no files".
  const [filesLoading, setFilesLoading] = useState(true);

  // Multi-tab editor state (v2 plan §4.1) -- `tabs` is every path opened
  // this session, in open order; `activePath` is whichever one is
  // currently shown; `cache` holds each file's fetched content + HEAD
  // version keyed by path, so switching back to a visited tab is instant.
  const [tabs, setTabs] = useState<string[]>([]);
  const [activePath, setActivePath] = useState<string | null>(null);
  const [cache, setCache] = useState<Record<string, OpenFileState>>({});
  // A path that was just deleted while it was the tab on screen.
  const [deletedNotice, setDeletedNotice] = useState<string | null>(null);
  // Paths that differ from HEAD, when the bridge can tell us. `null` means
  // unknown: then every opened file also fetches its HEAD version.
  const [changed, setChanged] = useState<Set<string> | null>(null);
  // The full diff vs. the default branch -- the confirm-before-PR
  // review view (plan §4/§7), pulled once whenever status flips to blocked.
  const [reviewDiff, setReviewDiff] = useState<string | null>(null);

  // Read through refs so the loaders below keep a stable identity while the
  // socket comes and goes.
  const readerRef = useRef(reader);
  readerRef.current = reader;
  const inflight = useRef(new Map<string, Promise<string>>());
  // The SSE-driven effects below react to *new events* only. Reading tabs
  // and the active path through refs (not deps) is what stops them from
  // re-running -- and re-invalidating an already-fresh file -- every time
  // a tab is merely opened or switched after an edit.
  const tabsRef = useRef<string[]>([]);
  const activePathRef = useRef<string | null>(null);
  const originalRequested = useRef(new Set<string>());

  useEffect(() => {
    setFiles([]);
    setFilesUnavailable(false);
    setFilesGone(null);
    setFilesLoading(true);
    setTabs([]);
    setActivePath(null);
    setCache({});
    setChanged(null);
    setDeletedNotice(null);
    setReviewDiff(null);
    inflight.current.clear();
    originalRequested.current.clear();
  }, [sessionId]);

  /** One read per key at a time, bridge first, HTTP if the bridge fails. */
  const dedupe = useCallback((key: string, viaBridge: (() => Promise<string>) | null, viaHttp: () => Promise<string>) => {
    const existing = inflight.current.get(key);
    if (existing) return existing;
    const run = (viaBridge ? viaBridge().catch(viaHttp) : viaHttp()).finally(() => inflight.current.delete(key));
    inflight.current.set(key, run);
    return run;
  }, []);

  const loadContent = useCallback(
    (path: string) => {
      const r = readerRef.current;
      return dedupe(
        `c:${path}`,
        r ? () => r.read(path) : null,
        () => api.fileContent(sessionId!, path).then((res) => res.content),
      );
    },
    [sessionId, dedupe],
  );

  const loadOriginal = useCallback(
    (path: string) => {
      const r = readerRef.current;
      return dedupe(
        `o:${path}`,
        r ? () => r.original(path) : null,
        () => api.fileOriginal(sessionId!, path).then((res) => res.content),
      );
    },
    [sessionId, dedupe],
  );

  const loadTree = useCallback((): Promise<string[]> => {
    const r = readerRef.current;
    const http = () => api.listFiles(sessionId!);
    return r ? r.files().catch(http) : http();
  }, [sessionId]);

  // Exposed as `refresh` too, for the Explorer header's manual refresh
  // button. Deliberately doesn't touch `filesLoading` -- a manual refresh
  // keeps showing the existing tree while it re-fetches.
  const refresh = useCallback(() => {
    if (!sessionId) return;
    loadTree()
      .then((paths) => {
        setFiles(paths);
        setFilesUnavailable(false);
        setFilesGone(null);
      })
      .catch((err) => {
        if (err instanceof ApiError && err.status === 410) setFilesGone(err.message);
        else setFilesUnavailable(true);
      });
  }, [sessionId, loadTree]);

  useEffect(() => {
    if (!sessionId) return;
    let cancelled = false;
    loadTree()
      .then((paths) => {
        if (!cancelled) setFiles(paths);
      })
      .catch((err) => {
        if (cancelled) return;
        if (err instanceof ApiError && err.status === 410) setFilesGone(err.message);
        else setFilesUnavailable(true);
      })
      .finally(() => {
        if (!cancelled) setFilesLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [sessionId, loadTree]);

  // The bridge just came up: it sees the real checkout, so it can fill in a
  // tree backend could not serve (a waiting session's unpushed branch), and
  // tell us which files are worth fetching a HEAD version for. Files that
  // failed to load over HTTP get another chance through it.
  useEffect(() => {
    if (!reader || !sessionId) return;
    let cancelled = false;
    reader
      .files()
      .then((paths) => {
        if (cancelled) return;
        setFiles(paths);
        setFilesUnavailable(false);
        setFilesGone(null);
        setFilesLoading(false);
      })
      .catch(() => {});
    reader
      .changed()
      .then((paths) => !cancelled && setChanged(new Set(paths)))
      .catch(() => {});
    setCache((current) => {
      let next = current;
      for (const [path, entry] of Object.entries(current)) {
        if (!entry.loading && entry.content === null) {
          next = next === current ? { ...current } : next;
          next[path] = { content: null, original: null, loading: true };
        }
      }
      return next;
    });
    return () => {
      cancelled = true;
    };
  }, [reader, sessionId]);

  // Keep the Explorer tree in sync with files created mid-session, and the
  // changed-paths set with what the agent just touched.
  useEffect(() => {
    if (!lastFileEdit) return;
    setFiles((current) => (current.includes(lastFileEdit.path) ? current : [...current, lastFileEdit.path]));
    setChanged((current) => (current && !current.has(lastFileEdit.path) ? new Set(current).add(lastFileEdit.path) : current));
  }, [lastFileEdit]);

  // Opens a tab (or activates it if already open). Only marks it as
  // needing a fetch if it isn't cached yet -- re-activating a cached tab
  // never re-fetches.
  const openFile = useCallback((path: string) => {
    setDeletedNotice(null);
    setActivePath(path);
    setTabs((current) => (current.includes(path) ? current : [...current, path]));
    setCache((current) =>
      current[path] ? current : { ...current, [path]: { content: null, original: null, loading: true } },
    );
  }, []);

  const closeTab = useCallback((path: string) => {
    setTabs((current) => {
      const closedIndex = current.indexOf(path);
      const next = current.filter((p) => p !== path);
      setActivePath((active) => {
        if (active !== path) return active;
        return next[closedIndex - 1] ?? next[0] ?? null;
      });
      return next;
    });
  }, []);

  /** A file's current content through the same cache the tabs use -- for
   * code navigation's peeks and previews, so a file looked at there opens
   * instantly afterwards instead of being fetched again. */
  const readFile = useCallback(
    async (path: string): Promise<string> => {
      const content = await loadContent(path);
      setCache((current) =>
        current[path]?.content != null ? current : { ...current, [path]: { content, original: null, loading: false } },
      );
      return content;
    },
    [loadContent],
  );

  // Load the active tab's content -- the only thing a file open waits for.
  useEffect(() => {
    if (!sessionId || !activePath) return;
    const entry = cache[activePath];
    if (!entry || !entry.loading) return;
    let cancelled = false;
    const path = activePath;
    originalRequested.current.delete(path);
    loadContent(path)
      .then((content) => {
        if (!cancelled) setCache((current) => ({ ...current, [path]: { content, original: null, loading: false } }));
      })
      .catch(() => {
        if (!cancelled) setCache((current) => ({ ...current, [path]: { content: null, original: null, loading: false } }));
      });
    return () => {
      cancelled = true;
    };
  }, [sessionId, activePath, cache, loadContent]);

  // Then its HEAD version, in the background -- skipped when the bridge has
  // told us the file is unchanged (the original *is* the content then).
  useEffect(() => {
    if (!sessionId || !activePath) return;
    const entry = cache[activePath];
    if (!entry || entry.loading || entry.content === null || originalRequested.current.has(activePath)) return;
    const path = activePath;
    originalRequested.current.add(path);
    if (changed && !changed.has(path)) {
      setCache((current) => ({ ...current, [path]: { ...current[path], original: current[path].content } }));
      return;
    }
    loadOriginal(path)
      .then((original) => setCache((current) => (current[path] ? { ...current, [path]: { ...current[path], original } } : current)))
      .catch(() => {});
  }, [sessionId, activePath, cache, changed, loadOriginal]);

  // A `file_edit` notification for an open tab (or a file read for a peek)
  // -- invalidate its cache entry so it re-fetches.
  useEffect(() => {
    if (!lastFileEdit) return;
    const path = lastFileEdit.path;
    originalRequested.current.delete(path);
    setCache((current) => {
      if (!(path in current)) return current;
      if (!tabsRef.current.includes(path)) {
        const next = { ...current };
        delete next[path];
        return next;
      }
      return { ...current, [path]: { content: null, original: null, loading: true } };
    });
  }, [lastFileEdit]);

  // A `file_removed` notification -- drop it from the tree, and if it was an
  // open tab, close that tab too.
  useEffect(() => {
    if (!lastFileRemoved) return;
    setFiles((current) => current.filter((p) => p !== lastFileRemoved.path));
    if (!tabsRef.current.includes(lastFileRemoved.path)) return;
    if (activePathRef.current === lastFileRemoved.path) setDeletedNotice(lastFileRemoved.path);
    closeTab(lastFileRemoved.path);
    setCache((current) => {
      if (!(lastFileRemoved.path in current)) return current;
      const next = { ...current };
      delete next[lastFileRemoved.path];
      return next;
    });
  }, [lastFileRemoved, closeTab]);

  useEffect(() => {
    if (!sessionId || sessionStatus !== "blocked") return;
    api
      .cumulativeDiff(sessionId)
      .then((res) => setReviewDiff(res.diff))
      .catch(() => setReviewDiff(null));
  }, [sessionId, sessionStatus]);

  /** One file's uncommitted changes as a unified diff (the mobile diff view). */
  const fileDiff = useCallback(
    (path: string) => {
      const r = readerRef.current;
      const http = () => api.fileDiff(sessionId!, path).then((res) => res.diff);
      return r ? r.diff(path).catch(http) : http();
    },
    [sessionId],
  );

  tabsRef.current = tabs;
  activePathRef.current = activePath;
  const active = activePath ? cache[activePath] : undefined;

  return {
    files,
    filesUnavailable,
    filesGone,
    filesLoading,
    refresh,
    tabs,
    activePath,
    activeContent: active?.content ?? null,
    activeOriginal: active?.original ?? null,
    activeLoading: active?.loading ?? false,
    deletedNotice,
    openFile,
    closeTab,
    readFile,
    fileDiff,
    reviewDiff,
  };
}
