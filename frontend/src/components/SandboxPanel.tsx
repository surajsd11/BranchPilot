// Live workspace view (claude/live-workspace-view-plan.md, editor
// surface rebuilt per claude/live-workspace-v2.md). Two tabs, switched
// manually only -- no auto-switching (plan §6): both keep updating live
// off the same SSE connection underneath regardless of which one is on
// screen (`useSessionChat.ts`), but the user decides when to look at
// which. Files/content/diffs are pull-only, fetched via
// `useSandboxWorkspace.ts` -- never pushed over SSE (plan §2/§3).
import { useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowLeft,
  CheckCircle2,
  ChevronLeft,
  ChevronRight,
  ChevronsDownUp,
  Circle,
  Code2,
  File,
  FileCode2,
  FileJson,
  FileText,
  Folder,
  FolderOpen,
  GitBranch,
  Image as ImageIcon,
  ListTodo,
  ListTree,
  Loader2,
  Lock,
  Palette,
  RefreshCw,
  Settings2,
  Terminal as TerminalIcon,
  Undo2,
  WrapText,
  X,
} from "lucide-react";
import { DiffEditor, Editor } from "@monaco-editor/react";
import type { editor as MonacoEditor } from "monaco-editor";
import type { LspClient, LspStatus } from "../lib/lspSocket";
import { MODIFIED_SCHEME, ORIGINAL_SCHEME, useLsp } from "../lib/useLsp";
import { useLspConnection } from "../lib/useLspConnection";
import { useResizable } from "../lib/useResizable";
import { useSandboxWorkspace } from "../lib/useSandboxWorkspace";
import type {
  FileEditEntry,
  FileRemovedEntry,
  PlanPhase,
  PlanStep,
  RemotePlan,
  Session,
  TerminalLine,
} from "../types";
import { DiffLines } from "./DiffLines";
import { EditorTabs } from "./EditorTabs";
import { MobileCodeView, type CodeTarget, type RevealRequest } from "./MobileCodeView";

type Tab = "files" | "terminal" | "plan";

const PANEL_MIN = 380;
const PANEL_MAX = 880;
const PANEL_DEFAULT = 460;
const EXPLORER_MIN = 140;
const EXPLORER_MAX = 480;
const EXPLORER_DEFAULT = 200;

// Read-only everywhere -- this is a viewer, not a co-editor (v2 plan
// §2: CloudAgent is a supervised IDE, the agent edits and the user
// reviews/redirects through chat, never types directly into a file).
const EDITOR_OPTIONS = {
  readOnly: true,
  domReadOnly: true,
  minimap: { enabled: true },
  fontSize: 12,
  scrollBeyondLastLine: false,
  // Re-measures on container resize automatically -- load-bearing given
  // the panel and the Explorer column are both drag-resizable.
  automaticLayout: true,
};

export function SandboxPanel({
  session,
  onClose,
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
  isMobile,
}: {
  session: Session;
  onClose: () => void;
  lastFileEdit: FileEditEntry | null;
  lastFileRemoved: FileRemovedEntry | null;
  fileEditLog: FileEditEntry[];
  terminalLines: TerminalLine[];
  planSteps: PlanStep[];
  planUpdatedAt: number | null;
  planPhase: PlanPhase;
  planMode: boolean;
  previousPlans: RemotePlan[];
  onApprovePlan: () => void;
  onRequestPlanChanges: (text: string) => void;
  // MobileShell renders this full-screen (its own "Workspace" view) as
  // an alternative to ChatView, not docked alongside it -- no drag
  // resize, no fixed width, and `onClose`'s icon reads as "back" instead
  // of "close". See the UI-revamp plan, Phase 4.
  isMobile?: boolean;
}) {
  const [tab, setTab] = useState<Tab>("files");
  const live = session.status === "running" || session.status === "blocked";

  // One socket to the sandbox's bridge (lib/useLspConnection.ts), shared by
  // code navigation on both layouts and by file loading. Only while the
  // Files tab is on screen -- connecting is what wakes a resting sandbox.
  const { client: lspClient, status: lspStatus, reader } = useLspConnection({
    sessionId: session.id,
    sessionStatus: session.status,
    enabled: tab === "files",
  });

  const {
    files,
    filesUnavailable,
    filesGone,
    filesLoading,
    refresh,
    tabs,
    activePath,
    activeContent,
    activeOriginal,
    activeLoading,
    deletedNotice,
    openFile,
    closeTab,
    readFile,
    fileDiff,
    reviewDiff,
  } = useSandboxWorkspace(session.id, session.status, lastFileEdit, lastFileRemoved, reader);

  const [editorInstance, setEditorInstance] = useState<MonacoEditor.ICodeEditor | null>(null);

  // The panel is docked to the right edge of the screen -- its own drag
  // handle lives on its *left* edge, so growing it means dragging left
  // (`invert: true`, see useResizable.ts's comment on why that flip
  // lives in the hook, not duplicated at every call site). Mobile has no
  // drag-resize at all (full width instead), so this hook's result is
  // simply unused in that mode rather than conditionally called --
  // hooks can't be conditional, and the hook itself is cheap (a bit of
  // local state) when its output goes nowhere.
  const { size: panelWidth, isDragging: resizingPanel, onMouseDown: onPanelResizeStart } = useResizable(
    PANEL_DEFAULT,
    { min: PANEL_MIN, max: PANEL_MAX, storageKey: "cloudagent:sandbox-panel-width", invert: true },
  );

  // Manual tabs only (plan §6) -- but a small unread-style dot on the
  // tab the user isn't currently looking at restores some of the
  // "something happened" signal auto-switching used to provide, without
  // reintroducing auto-switching itself.
  const seenEditCount = useRef(0);
  const seenTerminalCount = useRef(0);
  // Plan steps get replaced wholesale on every update (not appended to
  // like the two logs above), so there's no length to compare -- track
  // the timestamp of the last update this tab was actually looked at
  // instead, same role `at: Date.now()` plays for file edits.
  const seenPlanUpdatedAt = useRef<number | null>(null);
  useEffect(() => {
    if (tab === "files") seenEditCount.current = fileEditLog.length;
    if (tab === "terminal") seenTerminalCount.current = terminalLines.length;
    if (tab === "plan") seenPlanUpdatedAt.current = planUpdatedAt;
  }, [tab, fileEditLog.length, terminalLines.length, planUpdatedAt]);
  const filesHaveActivity = tab !== "files" && fileEditLog.length > seenEditCount.current;
  const terminalHasActivity = tab !== "terminal" && terminalLines.length > seenTerminalCount.current;
  const planHasActivity =
    tab !== "plan" && planUpdatedAt !== null && planUpdatedAt !== seenPlanUpdatedAt.current;

  const dirtyPaths = new Set(fileEditLog.map((e) => e.path));

  return (
    <aside
      style={isMobile ? undefined : { width: panelWidth }}
      className={`relative flex flex-col border-white/[0.06] bg-surface ${
        isMobile
          ? "h-full w-full flex-1 border-l-0"
          : `h-screen shrink-0 border-l ${resizingPanel ? "" : "transition-[width] duration-75"}`
      }`}
    >
      {!isMobile && <ResizeHandle onMouseDown={onPanelResizeStart} active={resizingPanel} side="left" />}

      <div className={`flex items-center gap-1 border-b border-white/[0.06] px-3 ${isMobile ? "py-2" : "py-2.5"}`}>
        {isMobile && (
          <button
            onClick={onClose}
            aria-label="Back to chat"
            className="mr-1 flex h-10 w-10 shrink-0 items-center justify-center rounded-lg text-zinc-400 transition hover:bg-white/[0.06] hover:text-zinc-200"
          >
            <ArrowLeft size={18} />
          </button>
        )}
        <TabButton
          icon={Code2}
          label="Files"
          active={tab === "files"}
          showDot={filesHaveActivity}
          onClick={() => setTab("files")}
          mobile={isMobile}
        />
        <TabButton
          icon={TerminalIcon}
          label="Terminal"
          active={tab === "terminal"}
          showDot={terminalHasActivity}
          onClick={() => setTab("terminal")}
          mobile={isMobile}
        />
        <TabButton
          icon={ListTodo}
          label="Plan"
          active={tab === "plan"}
          showDot={planHasActivity}
          onClick={() => setTab("plan")}
          mobile={isMobile}
        />

        <div className="ml-auto flex items-center gap-2">
          <span
            className={`inline-flex items-center gap-1.5 rounded-full border border-white/10 bg-white/[0.03] px-2 py-0.5 text-[10.5px] font-medium ${
              live ? "text-accent-to" : "text-zinc-500"
            }`}
          >
            <span className="relative flex h-1.5 w-1.5">
              {live && (
                <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-accent-to opacity-60" />
              )}
              <span className={`relative inline-flex h-1.5 w-1.5 rounded-full ${live ? "bg-accent-to" : "bg-zinc-600"}`} />
            </span>
            {live ? "Live" : "Idle"}
          </span>
          {!isMobile && (
            <button onClick={onClose} className="text-zinc-500 transition hover:text-zinc-200">
              <X size={15} />
            </button>
          )}
        </div>
      </div>

      <div className="min-h-0 flex-1">
        {tab === "files" ? (
          <FilesTab
            session={session}
            files={files}
            filesUnavailable={filesUnavailable}
            filesGone={filesGone}
            // Once a session is no longer live its sandbox is gone, so the
            // backend serves these from the pushed branch on GitHub
            // instead (services/github_workspace.py). Worth saying out
            // loud: a user who sees an edit missing and isn't told the
            // source will read it as lost work, rather than as work that
            // never made it out of the sandbox.
            fromGithub={!live}
            filesLoading={filesLoading}
            dirtyPaths={dirtyPaths}
            tabs={tabs}
            activePath={activePath}
            activeContent={activeContent}
            activeOriginal={activeOriginal}
            activeLoading={activeLoading}
            deletedNotice={deletedNotice}
            openFile={openFile}
            closeTab={closeTab}
            reviewDiff={session.status === "blocked" ? reviewDiff : null}
            onRefresh={refresh}
            isMobile={isMobile}
            onEditorMount={setEditorInstance}
            lspStatus={lspStatus}
            lspClient={lspClient}
            readFile={readFile}
            fileDiff={fileDiff}
          />
        ) : tab === "terminal" ? (
          <TerminalTab lines={terminalLines} isMobile={isMobile} />
        ) : (
          <PlanTab
            steps={planSteps}
            phase={planPhase}
            planMode={planMode}
            previousPlans={previousPlans}
            onApprove={onApprovePlan}
            onRequestChanges={onRequestPlanChanges}
          />
        )}
      </div>
      {/* Monaco's code navigation: desktop only. Rendered as its own
          component because `useMonaco` downloads Monaco on mount -- several
          MB a phone, which never shows a Monaco editor, should not pay. */}
      {!isMobile && (
        <MonacoNavigation
          client={lspClient}
          status={lspStatus}
          readFile={readFile}
          files={files}
          openFile={openFile}
          editorInstance={editorInstance}
          activePath={activePath}
          activeContent={activeContent}
        />
      )}
    </aside>
  );
}

function MonacoNavigation(props: Parameters<typeof useLsp>[0]) {
  useLsp(props);
  return null;
}

function TabButton({
  icon: Icon,
  label,
  active,
  showDot,
  onClick,
  mobile,
}: {
  icon: typeof Code2;
  label: string;
  active: boolean;
  showDot: boolean;
  onClick: () => void;
  // Taller hit target (Apple HIG's 44px minimum) -- the desktop sizing
  // is comfortable for a mouse but too small to reliably tap.
  mobile?: boolean;
}) {
  return (
    <button
      onClick={onClick}
      className={`flex items-center gap-1.5 rounded-lg font-medium transition ${
        mobile ? "px-2.5 py-2.5 text-[13px]" : "px-2.5 py-1.5 text-[12.5px]"
      } ${active ? "bg-white/[0.07] text-zinc-100" : "text-zinc-500 hover:text-zinc-300"}`}
    >
      <Icon size={13} strokeWidth={2.25} />
      {label}
      {showDot && <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-accent-to" />}
    </button>
  );
}

// A thin drag-to-resize rail: a wide invisible hit target with a 1px
// line centered inside it (so the line stays subtle but the click/drag
// target is comfortable), highlighting on hover and while actively
// dragging -- standard editor-pane affordance.
function ResizeHandle({
  onMouseDown,
  active,
  side,
}: {
  onMouseDown: (e: React.MouseEvent) => void;
  active: boolean;
  side: "left" | "right";
}) {
  return (
    <div
      onMouseDown={onMouseDown}
      className={`group absolute top-0 bottom-0 z-10 w-2.5 cursor-col-resize ${side === "left" ? "-left-1" : "-right-1"}`}
    >
      <div
        className={`absolute inset-y-0 left-1/2 w-px -translate-x-1/2 transition-colors ${
          active ? "bg-accent-to" : "bg-transparent group-hover:bg-accent-to/50"
        }`}
      />
    </div>
  );
}

// ---------------------------------------------------------------------
// Files tab: real file tree (git ls-files, via useSandboxWorkspace),
// a multi-tab Monaco viewer (read-only) for open files -- rendering a
// real side-by-side DiffEditor in place of the plain view whenever the
// active tab has uncommitted changes -- plus a pre-PR full-diff review
// banner when the session is blocked awaiting confirmation (plan
// §4/§7; editor surface per claude/live-workspace-v2.md §4.1).
// ---------------------------------------------------------------------

interface TreeNode {
  name: string;
  path: string;
  dir: boolean;
  children?: TreeNode[];
}

function buildTree(paths: string[]): TreeNode[] {
  const root: TreeNode[] = [];
  for (const path of paths) {
    const parts = path.split("/").filter(Boolean);
    let level = root;
    let accumulated = "";
    parts.forEach((part, i) => {
      accumulated = accumulated ? `${accumulated}/${part}` : part;
      const isLast = i === parts.length - 1;
      let node = level.find((n) => n.name === part && n.dir === !isLast);
      if (!node) {
        node = { name: part, path: accumulated, dir: !isLast, children: isLast ? undefined : [] };
        level.push(node);
      }
      if (!isLast) level = node.children!;
    });
  }
  const sortRec = (nodes: TreeNode[]) => {
    nodes.sort((a, b) => (a.dir === b.dir ? a.name.localeCompare(b.name) : a.dir ? -1 : 1));
    for (const n of nodes) if (n.children) sortRec(n.children);
  };
  sortRec(root);
  return root;
}

// Every directory path in the tree, depth-first -- what "collapse all"
// needs to seed its collapsed-set with, since collapsed state is a flat
// set of paths (§ FileTree below), not something the tree structure
// tracks itself.
function allDirPaths(nodes: TreeNode[]): string[] {
  const paths: string[] = [];
  for (const node of nodes) {
    if (node.dir) {
      paths.push(node.path);
      if (node.children) paths.push(...allDirPaths(node.children));
    }
  }
  return paths;
}

// Monaco's built-in language ids -- a real, different vocabulary from
// Prism's (the syntax highlighter this replaced), e.g. "shell" not
// "bash", "html" not "markup". No dedicated "toml" language ships with
// Monaco; "ini" is a reasonable stand-in (both are line-oriented
// key=value/[section] formats).
const EXTENSION_LANGUAGE: Record<string, string> = {
  ts: "typescript",
  tsx: "typescript",
  js: "javascript",
  jsx: "javascript",
  mjs: "javascript",
  cjs: "javascript",
  py: "python",
  go: "go",
  rs: "rust",
  rb: "ruby",
  java: "java",
  json: "json",
  yml: "yaml",
  yaml: "yaml",
  md: "markdown",
  mdx: "markdown",
  css: "css",
  scss: "scss",
  less: "less",
  html: "html",
  htm: "html",
  sh: "shell",
  bash: "shell",
  zsh: "shell",
  sql: "sql",
  toml: "ini",
  ini: "ini",
};

function languageForPath(path: string): string {
  const ext = path.split(".").pop()?.toLowerCase() ?? "";
  return EXTENSION_LANGUAGE[ext] ?? "plaintext";
}

// File-type icon + color, keyed off extension (with a couple of
// filename-exact overrides for lockfiles, which carry no useful
// extension of their own) -- the "actual editor feel" this was asked
// for leans heavily on an IDE's file tree reading as color-coded at a
// glance rather than every file looking the same.
const LOCKFILE_NAMES = new Set(["package-lock.json", "yarn.lock", "pnpm-lock.yaml", "uv.lock", "Cargo.lock", "poetry.lock"]);

function fileIconFor(name: string): { Icon: typeof File; className: string } {
  if (LOCKFILE_NAMES.has(name) || name.endsWith(".lock")) {
    return { Icon: Lock, className: "text-zinc-500" };
  }
  const ext = name.split(".").pop()?.toLowerCase() ?? "";
  switch (ext) {
    case "ts":
    case "tsx":
    case "js":
    case "jsx":
    case "mjs":
    case "cjs":
      return { Icon: FileCode2, className: "text-sky-400/90" };
    case "json":
      return { Icon: FileJson, className: "text-zinc-300/80" };
    case "py":
    case "go":
    case "rs":
    case "rb":
    case "java":
    case "c":
    case "cpp":
      return { Icon: FileCode2, className: "text-zinc-200/80" };
    case "css":
    case "scss":
    case "less":
      return { Icon: Palette, className: "text-pink-400/80" };
    case "html":
    case "htm":
      return { Icon: Code2, className: "text-orange-400/80" };
    case "md":
    case "mdx":
      return { Icon: FileText, className: "text-zinc-400" };
    case "yml":
    case "yaml":
    case "toml":
    case "ini":
    case "env":
      return { Icon: Settings2, className: "text-violet-400/80" };
    case "sh":
    case "bash":
    case "zsh":
      return { Icon: TerminalIcon, className: "text-zinc-400" };
    case "png":
    case "jpg":
    case "jpeg":
    case "gif":
    case "svg":
    case "webp":
    case "ico":
      return { Icon: ImageIcon, className: "text-teal-400/80" };
    default:
      return { Icon: File, className: "text-accent-to" };
  }
}

function FilesTab({
  session,
  files,
  filesUnavailable,
  filesGone,
  fromGithub,
  filesLoading,
  dirtyPaths,
  tabs,
  activePath,
  activeContent,
  activeOriginal,
  activeLoading,
  deletedNotice,
  openFile,
  closeTab,
  reviewDiff,
  onRefresh,
  isMobile,
  onEditorMount,
  lspStatus,
  lspClient,
  readFile,
  fileDiff,
}: {
  session: Session;
  files: string[];
  filesUnavailable: boolean;
  filesGone: string | null;
  fromGithub: boolean;
  filesLoading: boolean;
  dirtyPaths: Set<string>;
  tabs: string[];
  activePath: string | null;
  activeContent: string | null;
  activeOriginal: string | null;
  activeLoading: boolean;
  deletedNotice: string | null;
  openFile: (path: string) => void;
  closeTab: (path: string) => void;
  reviewDiff: string | null;
  onRefresh: () => void;
  isMobile?: boolean;
  onEditorMount: (editor: MonacoEditor.ICodeEditor) => void;
  lspStatus: LspStatus;
  lspClient: LspClient | null;
  readFile: (path: string) => Promise<string>;
  fileDiff: (path: string) => Promise<string>;
}) {
  const tree = buildTree(files);
  const knownFiles = useMemo(() => new Set(files), [files]);

  // Mobile navigation state. A phone has no room for tabs, so jumps keep a
  // history instead -- every Go to definition / reference pushes where you
  // were, and Back returns there.
  const [history, setHistory] = useState<CodeTarget[]>([]);
  const [reveal, setReveal] = useState<RevealRequest | null>(null);
  const [outlineOpen, setOutlineOpen] = useState(false);
  const [wrap, setWrap] = useState(false);
  const [mobileShowCode, setMobileShowCode] = useState(false);
  const navigate = (to: CodeTarget, from: CodeTarget) => {
    setHistory((h) => [...h.slice(-49), from]);
    if (to.path !== activePath) openFile(to.path);
    setReveal({ ...to, nonce: Date.now() });
  };
  const goBack = () => {
    const previous = history[history.length - 1];
    if (!previous) return;
    setHistory((h) => h.slice(0, -1));
    if (previous.path !== activePath) openFile(previous.path);
    setReveal({ ...previous, nonce: Date.now() });
  };
  useEffect(() => setMobileShowCode(false), [activePath]);

  // Desktop: keep showing the previous file while the next one loads,
  // instead of tearing the editor down for a spinner. Monaco then swaps
  // models in the same instance, which is instant, and code navigation keeps
  // its editor.
  const lastReady = useRef<{ path: string; content: string; original: string | null } | null>(null);
  if (activePath && !activeLoading && activeContent !== null) {
    lastReady.current = { path: activePath, content: activeContent, original: activeOriginal };
  }

  // Drill-down navigation (plan, Phase 4): 375px isn't enough to show the
  // tree and a file's content at once, so mobile shows one or the other,
  // never both -- tapping a file drills in, the back button drills out.
  // Decoupled from `activePath` on purpose: going "back" just hides the
  // content view, it doesn't clear the loaded file, so returning to it
  // is instant rather than a re-fetch.
  const [mobileShowingFile, setMobileShowingFile] = useState(false);

  // Lifted above FileTree (rather than each recursive level owning its
  // own local state) so "collapse all" has one flat set of every
  // directory path to seed, instead of needing to reach into N separate
  // component instances -- see allDirPaths above.
  const [collapsed, setCollapsed] = useState<Set<string>>(new Set());
  const toggle = (path: string) =>
    setCollapsed((c) => {
      const next = new Set(c);
      if (next.has(path)) next.delete(path);
      else next.add(path);
      return next;
    });
  const collapseAll = () => setCollapsed(new Set(allDirPaths(tree)));

  const {
    size: explorerWidth,
    isDragging: resizingExplorer,
    onMouseDown: onExplorerResizeStart,
  } = useResizable(EXPLORER_DEFAULT, {
    min: EXPLORER_MIN,
    max: EXPLORER_MAX,
    storageKey: "cloudagent:explorer-width",
  });

  // A real diff (not just "has uncommitted changes" in the abstract) --
  // both halves have to have actually loaded, and differ, for the
  // DiffEditor to make sense over the plain viewer.
  const showDiff = activeOriginal !== null && activeContent !== null && activeOriginal !== activeContent;
  // What the desktop editor shows: the active file, or -- while it loads --
  // the previous one, so the editor is never torn down for a spinner.
  const shown =
    activePath && !activeLoading && activeContent !== null
      ? { path: activePath, content: activeContent, original: activeOriginal }
      : activeLoading
        ? lastReady.current
        : null;
  const shownDiff = !!shown && shown.original !== null && shown.original !== shown.content;

  // Mobile's diff view: Monaco's DiffEditor is a poor touch/small-screen
  // experience, and it's not worth adding a client-side diff library
  // just for this -- `api.fileDiff` (already used nowhere else in this
  // hook, which fetches the two raw content blobs instead) gives real
  // unified-diff text straight from the backend, rendered through the
  // same `DiffLines` component the pre-PR review banner above already
  // uses. Falls back to the plain content view if the fetch fails.
  const [mobileDiffText, setMobileDiffText] = useState<string | null>(null);
  const [mobileDiffLoading, setMobileDiffLoading] = useState(false);
  useEffect(() => {
    if (!isMobile || !activePath || !showDiff) {
      setMobileDiffText(null);
      return;
    }
    let cancelled = false;
    setMobileDiffLoading(true);
    fileDiff(activePath)
      .then((diff) => {
        if (!cancelled) setMobileDiffText(diff);
      })
      .catch(() => {
        if (!cancelled) setMobileDiffText(null);
      })
      .finally(() => {
        if (!cancelled) setMobileDiffLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [isMobile, activePath, showDiff, fileDiff]);

  return (
    <div className="flex h-full flex-col text-[12px]">
      {reviewDiff && (
        <div className="shrink-0 border-b border-white/15 bg-white/[0.06]">
          <div className="px-3 py-2 text-[11px] font-semibold uppercase tracking-wide text-zinc-300">
            Ready for your review -- full diff vs {session.branchName}
          </div>
          <pre className="max-h-40 overflow-auto pb-2 font-mono text-[11.5px] leading-relaxed">
            <DiffLines text={reviewDiff || "(no changes yet)"} />
          </pre>
        </div>
      )}

      {isMobile ? (
        !mobileShowingFile ? (
          <div className="relative flex min-h-0 flex-1 flex-col overflow-y-auto bg-black/10 py-1.5">
            <div className="mb-1 flex shrink-0 items-center gap-1.5 px-3 pt-0.5 text-[10px] font-semibold uppercase tracking-wide text-zinc-500">
              Explorer
              <span className="text-zinc-700">{files.length > 0 ? files.length : ""}</span>
              <div className="ml-auto flex items-center gap-3">
                <button onClick={onRefresh} title="Refresh file tree" className="p-1 text-zinc-500 transition hover:text-zinc-300">
                  <RefreshCw size={13} />
                </button>
                <button onClick={collapseAll} title="Collapse all" className="p-1 text-zinc-500 transition hover:text-zinc-300">
                  <ChevronsDownUp size={13} />
                </button>
              </div>
            </div>
            {fromGithub && !filesGone && !filesUnavailable && !filesLoading && (
              <GithubSourceNote />
            )}
            {filesLoading ? (
              <FileTreeSkeleton mobile />
            ) : filesGone ? (
              <p className="px-3 text-[12px] leading-relaxed text-zinc-600">{filesGone}</p>
            ) : filesUnavailable ? (
              <p className="px-3 text-[12px] text-zinc-600">not available right now</p>
            ) : tree.length === 0 ? (
              <p className="px-3 text-[12px] text-zinc-600">no files yet</p>
            ) : (
              <FileTree
                nodes={tree}
                activePath={activePath}
                dirtyPaths={dirtyPaths}
                onSelect={(path) => {
                  openFile(path);
                  setMobileShowingFile(true);
                }}
                collapsed={collapsed}
                onToggle={toggle}
                mobile
              />
            )}
          </div>
        ) : (
          <div className="flex min-h-0 flex-1 flex-col">
            <div className="flex shrink-0 items-center gap-2 border-b border-white/[0.06] bg-black/10 px-2 py-2">
              <button
                onClick={() => setMobileShowingFile(false)}
                aria-label="Back to file tree"
                className="flex h-9 w-9 shrink-0 items-center justify-center rounded-lg text-zinc-400 transition hover:bg-white/[0.06] hover:text-zinc-200"
              >
                <ChevronLeft size={18} />
              </button>
              {activePath &&
                (() => {
                  const { Icon: TabIcon, className: tabIconClass } = fileIconFor(activePath.split("/").pop() ?? activePath);
                  const slash = activePath.lastIndexOf("/");
                  return (
                    <>
                      <TabIcon size={13} className={`shrink-0 ${tabIconClass}`} />
                      <span className="min-w-0 flex-1 leading-tight" title={activePath}>
                        <span className="block truncate text-[12.5px] text-zinc-200">{activePath.slice(slash + 1)}</span>
                        {slash > 0 && <span className="block truncate text-[10.5px] text-zinc-500">{activePath.slice(0, slash)}</span>}
                      </span>
                      {dirtyPaths.has(activePath) && <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-accent-to" />}
                    </>
                  );
                })()}
              {history.length > 0 && (
                <button
                  onClick={goBack}
                  aria-label="Back to previous location"
                  title="Back"
                  className="flex h-9 w-9 shrink-0 items-center justify-center rounded-lg text-zinc-300 transition active:bg-white/[0.08]"
                >
                  <Undo2 size={17} />
                </button>
              )}
              <button
                onClick={() => setOutlineOpen(true)}
                aria-label="Outline"
                title="Outline"
                disabled={!activePath || activeContent === null}
                className="flex h-9 w-9 shrink-0 items-center justify-center rounded-lg text-zinc-300 transition active:bg-white/[0.08] disabled:text-zinc-700"
              >
                <ListTree size={17} />
              </button>
              <button
                onClick={() => setWrap((w) => !w)}
                aria-label={wrap ? "Don't wrap lines" : "Wrap lines"}
                aria-pressed={wrap}
                title="Wrap lines"
                className={`flex h-9 w-9 shrink-0 items-center justify-center rounded-lg transition active:bg-white/[0.08] ${wrap ? "bg-white/[0.08] text-zinc-100" : "text-zinc-500"}`}
              >
                <WrapText size={17} />
              </button>
            </div>
            {showDiff && activeContent !== null && (
              // An edited file opens on its changes, but code navigation lives
              // in the code view -- one tap away rather than unreachable.
              <div className="flex shrink-0 gap-1 border-b border-white/[0.06] bg-black/10 px-2 py-1.5" role="tablist">
                {(["Changes", "Code"] as const).map((label) => {
                  const selected = (label === "Code") === mobileShowCode;
                  return (
                    <button
                      key={label}
                      role="tab"
                      aria-selected={selected}
                      onClick={() => setMobileShowCode(label === "Code")}
                      className={`min-h-8 rounded-lg px-3 text-[12px] font-medium ${selected ? "bg-white/[0.1] text-zinc-100" : "text-zinc-500"}`}
                    >
                      {label}
                    </button>
                  );
                })}
              </div>
            )}
            <div className="relative min-h-0 flex-1 overflow-hidden bg-black/20">
              {!activePath ? null : activeLoading ? (
                <div className="flex items-center gap-2 p-4 text-[12px] text-zinc-500">
                  <Loader2 size={13} className="animate-spin" />
                  loading...
                </div>
              ) : activeContent === null ? (
                <p className="p-4 text-[12px] text-zinc-600">Couldn't load this file.</p>
              ) : showDiff && !mobileShowCode ? (
                mobileDiffLoading ? (
                  <div className="flex items-center gap-2 p-4 text-[12px] text-zinc-500">
                    <Loader2 size={13} className="animate-spin" />
                    loading diff...
                  </div>
                ) : mobileDiffText ? (
                  <pre className="h-full overflow-auto p-2 font-mono text-[11.5px] leading-relaxed">
                    <DiffLines text={mobileDiffText} />
                  </pre>
                ) : (
                  <MobileCodeView
                    path={activePath}
                    text={activeContent}
                    language={languageForPath(activePath)}
                    wrap={wrap}
                    client={lspClient}
                    lspReady={lspStatus.phase === "ready"}
                    knownFiles={knownFiles}
                    readFile={readFile}
                    reveal={reveal}
                    onNavigate={navigate}
                    outlineOpen={outlineOpen}
                    onCloseOutline={() => setOutlineOpen(false)}
                  />
                )
              ) : (
                <MobileCodeView
                  path={activePath}
                  text={activeContent}
                  language={languageForPath(activePath)}
                  wrap={wrap}
                  client={lspClient}
                  lspReady={lspStatus.phase === "ready"}
                  knownFiles={knownFiles}
                  readFile={readFile}
                  reveal={reveal}
                  onNavigate={navigate}
                  outlineOpen={outlineOpen}
                  onCloseOutline={() => setOutlineOpen(false)}
                />
              )}
            </div>
          </div>
        )
      ) : (
        <div className="flex min-h-0 flex-1">
          <div
            style={{ width: explorerWidth }}
            className="relative flex shrink-0 flex-col overflow-y-auto bg-black/10 py-1.5"
          >
            <div className="mb-1 flex shrink-0 items-center gap-1.5 px-2.5 pt-0.5 text-[10px] font-semibold uppercase tracking-wide text-zinc-500">
              Explorer
              <span className="text-zinc-700">{files.length > 0 ? files.length : ""}</span>
              <div className="ml-auto flex items-center gap-2">
                <button
                  onClick={onRefresh}
                  title="Refresh file tree"
                  className="text-zinc-600 transition hover:text-zinc-300"
                >
                  <RefreshCw size={11} />
                </button>
                <button onClick={collapseAll} title="Collapse all" className="text-zinc-600 transition hover:text-zinc-300">
                  <ChevronsDownUp size={11} />
                </button>
              </div>
            </div>
            {fromGithub && !filesGone && !filesUnavailable && !filesLoading && (
              <GithubSourceNote />
            )}
            {filesLoading ? (
              <FileTreeSkeleton />
            ) : filesGone ? (
              <p className="px-2.5 text-[11px] leading-relaxed text-zinc-600">{filesGone}</p>
            ) : filesUnavailable ? (
              <p className="px-2.5 text-[11px] text-zinc-600">not available right now</p>
            ) : tree.length === 0 ? (
              <p className="px-2.5 text-[11px] text-zinc-600">no files yet</p>
            ) : (
              <FileTree
                nodes={tree}
                activePath={activePath}
                dirtyPaths={dirtyPaths}
                onSelect={openFile}
                collapsed={collapsed}
                onToggle={toggle}
              />
            )}
            <ResizeHandle onMouseDown={onExplorerResizeStart} active={resizingExplorer} side="right" />
          </div>

          <div className="flex min-w-0 flex-1 flex-col">
            <EditorTabs
              tabs={tabs}
              activePath={activePath}
              dirtyPaths={dirtyPaths}
              iconFor={fileIconFor}
              onSelect={openFile}
              onClose={closeTab}
            />

            <div className="relative min-h-0 flex-1 bg-black/20">
              {!activePath ? (
                <p className="p-4 text-[12px] text-zinc-600">
                  {deletedNotice ? (
                    <>
                      <span className="text-zinc-400">{deletedNotice}</span> was deleted.
                    </>
                  ) : (
                    "Select a file to view it."
                  )}
                </p>
              ) : activeLoading && !shown ? (
                <div className="flex items-center gap-2 p-4 text-[12px] text-zinc-500">
                  <Loader2 size={13} className="animate-spin" />
                  loading...
                </div>
              ) : !shown ? (
                <p className="p-4 text-[12px] text-zinc-600">Couldn't load this file.</p>
              ) : shownDiff ? (
                <DiffEditor
                  key={shown.path}
                  original={shown.original ?? ""}
                  modified={shown.content}
                  // Own URIs for both sides: the modified side still maps to
                  // this repo path for code navigation (useLsp.pathOfUri),
                  // but never shares -- and on unmount disposes -- the
                  // plain editor's model for the same file.
                  originalModelPath={`${ORIGINAL_SCHEME}:///${shown.path}`}
                  modifiedModelPath={`${MODIFIED_SCHEME}:///${shown.path}`}
                  language={languageForPath(shown.path)}
                  theme="vs-dark"
                  options={{ ...EDITOR_OPTIONS, renderSideBySide: true }}
                  onMount={(diffEditor) => onEditorMount(diffEditor.getModifiedEditor())}
                />
              ) : (
                <Editor
                  path={shown.path}
                  value={shown.content}
                  language={languageForPath(shown.path)}
                  theme="vs-dark"
                  options={EDITOR_OPTIONS}
                  onMount={(codeEditor) => onEditorMount(codeEditor)}
                />
              )}
              {activeLoading && shown && (
                <div className="pointer-events-none absolute inset-x-0 top-0 h-0.5 overflow-hidden" aria-label="Loading file">
                  <div className="h-full w-1/3 animate-[lsp-load_0.9s_ease-in-out_infinite] bg-accent-to/80" />
                </div>
              )}
            </div>
          </div>
        </div>
      )}

      <div className="flex shrink-0 items-center gap-3 border-t border-white/[0.06] bg-accent-via/90 px-3 py-1 text-[10.5px] text-white/90">
        <span className="flex items-center gap-1">
          <GitBranch size={10} />
          {session.branchName}
        </span>
        <LspChip status={lspStatus} />
        <span className="ml-auto flex items-center gap-1">
          <Settings2 size={10} />
          sandbox: {session.repo.name}
        </span>
      </div>
    </div>
  );
}

const LANGUAGE_LABEL: Record<string, string> = { typescript: "TS/JS", python: "Python" };

// Honest about which layer is answering: the sandbox's language servers
// (precise), or the local outline (instant, but not type-aware) when there is
// no live sandbox to ask.
function LspChip({ status }: { status: LspStatus }) {
  const servers = Object.entries(status.servers);
  const busy = servers.find(([, s]) => s.state === "starting" || s.state === "indexing");
  const ready = servers.filter(([, s]) => s.state === "ready").map(([name]) => LANGUAGE_LABEL[name] ?? name);
  let label: string;
  let title: string;
  let spinning = false;
  switch (status.phase) {
    case "ready":
      if (busy) {
        label = `${busy[1].state === "indexing" ? "Indexing" : "Starting"} ${LANGUAGE_LABEL[busy[0]] ?? busy[0]}…`;
        spinning = true;
      } else {
        label = ready.length ? `Navigation: ${ready.join(", ")}` : "Navigation ready";
      }
      title = "Hover, go to definition (Cmd/Ctrl+click), references and outline come from language servers in the sandbox.";
      break;
    case "connecting":
    case "starting":
      label = "Starting navigation…";
      title = "Starting language servers in the sandbox. The outline and in-file jumps already work.";
      spinning = true;
      break;
    case "offline":
      label = "Navigation reconnecting…";
      title = "Lost the connection to the sandbox; retrying. Local outline still works.";
      spinning = true;
      break;
    case "asleep":
      label = "Navigation paused";
      title = "Paused while you were away so the sandbox can sleep. Move the mouse over the code to resume.";
      break;
    case "unavailable":
      label = "Basic navigation";
      title = "This session's sandbox has ended, so there are no language servers to ask. Outline and in-file jumps still work.";
      break;
    default:
      return null;
  }
  return (
    <span className="flex items-center gap-1" title={title} data-testid="lsp-status">
      {spinning ? <Loader2 size={10} className="animate-spin" /> : <Code2 size={10} />}
      {label}
    </span>
  );
}

// Shown for the brief window between the panel opening and the real
// `git ls-files` tree arriving -- without this, that gap reads as "no
// files yet" (a genuine empty-tree message) rather than "still loading".
function GithubSourceNote() {
  return (
    <p className="mx-2.5 mb-2 rounded border border-white/[0.06] bg-white/[0.02] px-2 py-1.5 text-[11px] leading-snug text-zinc-500">
      This session has ended, so its sandbox is gone. Showing the pushed branch from GitHub -- anything
      the agent never committed and pushed is not here.
    </p>
  );
}

function FileTreeSkeleton({ mobile }: { mobile?: boolean }) {
  const widths = ["55%", "70%", "40%", "80%", "60%"];
  return (
    <div className={`flex flex-col gap-2 ${mobile ? "px-3 pt-2" : "px-2.5 pt-1"}`}>
      {widths.map((w, i) => (
        <div
          key={i}
          className="h-3 animate-pulse rounded bg-white/[0.05]"
          style={{ width: w, animationDelay: `${i * 100}ms` }}
        />
      ))}
    </div>
  );
}

const INDENT_BASE = 8; // px, left padding before depth-0's own icon
const INDENT_STEP = 15; // px, per nesting level
const GUIDE_OFFSET = INDENT_BASE + 7; // px, centers each guide line under its ancestor's icon column

function FileTree({
  nodes,
  activePath,
  dirtyPaths,
  onSelect,
  collapsed,
  onToggle,
  depth = 0,
  mobile,
}: {
  nodes: TreeNode[];
  activePath: string | null;
  dirtyPaths: Set<string>;
  onSelect: (path: string) => void;
  collapsed: Set<string>;
  onToggle: (path: string) => void;
  depth?: number;
  // Taller rows (closer to a 44px touch target) -- the desktop density
  // is tuned for a mouse, too tight to reliably tap.
  mobile?: boolean;
}) {
  return (
    <>
      {nodes.map((node) => {
        const isOpen = node.dir && !collapsed.has(node.path);
        const isActive = node.path === activePath;
        const { Icon: FileIcon, className: fileIconClass } = node.dir ? { Icon: Folder, className: "" } : fileIconFor(node.name);

        return (
          <div key={node.path}>
            <div
              style={{ paddingLeft: `${INDENT_BASE + depth * INDENT_STEP}px` }}
              className={`group relative flex cursor-pointer items-center gap-1.5 pr-2 ${mobile ? "py-2" : "py-[3px]"} ${
                isActive ? "bg-white/[0.07] text-zinc-100" : "text-zinc-400 hover:bg-white/[0.03]"
              }`}
              onClick={() => (node.dir ? onToggle(node.path) : onSelect(node.path))}
            >
              {isActive && <span className="absolute inset-y-0 left-0 w-[2px] bg-accent-to" />}

              {/* Indent guides -- one faint vertical line per ancestor
                  depth level, each row drawing only its own segment so
                  consecutive rows read as one continuous rule (no need
                  for a single tall absolutely-positioned line spanning
                  a whole subtree). */}
              {Array.from({ length: depth }).map((_, i) => (
                <span
                  key={i}
                  className="absolute top-0 bottom-0 w-px bg-white/[0.05]"
                  style={{ left: `${GUIDE_OFFSET + i * INDENT_STEP}px` }}
                />
              ))}

              {node.dir ? (
                <ChevronRight
                  size={10}
                  strokeWidth={2.5}
                  className={`shrink-0 text-zinc-600 transition-transform duration-100 ${isOpen ? "rotate-90" : ""}`}
                />
              ) : (
                <span className="w-2.5 shrink-0" />
              )}
              {node.dir ? (
                isOpen ? (
                  <FolderOpen size={12} className="shrink-0 text-accent-to/70" />
                ) : (
                  <Folder size={12} className="shrink-0 text-zinc-500" />
                )
              ) : (
                <FileIcon size={12} className={`shrink-0 ${fileIconClass}`} />
              )}
              <span className="truncate text-[11.5px]">{node.name}</span>
              {dirtyPaths.has(node.path) && <span className="ml-auto h-1.5 w-1.5 shrink-0 rounded-full bg-accent-to" />}
            </div>
            {node.dir && node.children && isOpen && (
              <FileTree
                nodes={node.children}
                activePath={activePath}
                dirtyPaths={dirtyPaths}
                onSelect={onSelect}
                collapsed={collapsed}
                onToggle={onToggle}
                depth={depth + 1}
                mobile={mobile}
              />
            )}
          </div>
        );
      })}
    </>
  );
}

// ---------------------------------------------------------------------
// Terminal tab: live shell_output, needs no backend change -- the data
// already flows (plan §8 step 6). Plain rendering, no ANSI parsing yet
// (deferred per the plan until real output volume/noise is visible).
// ---------------------------------------------------------------------

export function TerminalTab({ lines, isMobile }: { lines: TerminalLine[]; isMobile?: boolean }) {
  // Scrolls this container's own scrollTop directly -- deliberately not
  // `element.scrollIntoView()`, which walks up *every* scrollable
  // ancestor (including AppShell's root flex row, an overflow-hidden
  // container that's a legitimate scroll target even with no visible
  // scrollbar) and was actually scrolling that ancestor sideways to
  // bring this element into view, permanently shifting the whole page
  // layout the first time the Terminal tab mounted. Scoping the scroll
  // to exactly this element removes any chance of touching an ancestor.
  const containerRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const el = containerRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [lines.length]);

  return (
    <div
      ref={containerRef}
      className={`h-full overflow-auto bg-black/30 p-3 font-mono text-[12px] leading-relaxed ${
        // Wrapped text, not horizontal scroll -- dragging a log
        // sideways on touch is painful, and this is read-only, so
        // wrapping a long line costs nothing. Desktop keeps today's
        // behavior (no wrap class) unchanged.
        isMobile ? "whitespace-pre-wrap wrap-break-word" : ""
      }`}
    >
      {lines.length === 0 ? (
        <p className="text-zinc-600">No shell output yet.</p>
      ) : (
        lines.map((line, i) => (
          <span key={i} className={line.stream === "stderr" ? "text-zinc-400" : "text-zinc-300"}>
            {line.chunk}
          </span>
        ))
      )}
    </div>
  );
}

// Mobile's plain (non-diff) file view -- plain monospace text with a
// line-number gutter, no syntax highlighting. Deliberately not reusing
// DiffLines here: that component has no line-number gutter and changing
// it to add one would risk the two places it's already used (ToolCallCard's
// detail pane, the pre-PR review banner above). Kept dependency-free, per
// the plan -- no syntax highlighter, just the simplest workable thing.
// ---------------------------------------------------------------------
// Plan tab: the agent's own plan (agent_loop/app/tools/plan.py's
// update_plan tool), pushed live over the same SSE connection as
// everything else in this panel. Read-only, same as every other tab
// here -- the plan is the agent's own working state, not something the
// user edits directly.
// ---------------------------------------------------------------------

export function PlanTab({
  steps,
  phase,
  planMode,
  previousPlans,
  onApprove,
  onRequestChanges,
}: {
  steps: PlanStep[];
  phase: PlanPhase;
  planMode: boolean;
  previousPlans: RemotePlan[];
  onApprove: () => void;
  onRequestChanges: (text: string) => void;
}) {
  // Revision was specified alongside Approve and then not built -- so the
  // only affordance on screen was "approve", and the banner told the user
  // to go and type in the chat instead. That's a bad gate: the cheap path
  // was to accept, and pushing back meant leaving the panel (and on mobile
  // the composer isn't even on screen, since the workspace is its own
  // full-screen view). Rejecting has to be as easy as accepting.
  const [revising, setRevising] = useState(false);
  const [feedback, setFeedback] = useState("");
  // Only `proposed` is actionable. In `researching` the agent is still
  // reading code and hasn't proposed anything; in `approved` the plan is
  // just a progress checklist again.
  const awaitingApproval = planMode && phase === "proposed";

  if (steps.length === 0) {
    return (
      <div className="flex h-full items-center justify-center p-4 text-center text-[12px] text-zinc-600">
        {planMode
          ? "The agent is researching the repo. Its plan will appear here for your approval before it changes anything."
          : "No plan yet -- one will appear here once the agent forms one for this task."}
      </div>
    );
  }

  return (
    <div className="flex h-full flex-col">
      <div className="min-h-0 flex-1 overflow-auto p-3">
        {awaitingApproval && (
          <div className="mb-3 rounded-md border border-accent-to/40 bg-accent-to/5 px-3 py-2 text-[12px] text-zinc-300">
            The agent is waiting for your approval. It has no file-editing, commit or PR tools until you
            approve.
          </div>
        )}
        <ul className="space-y-2">
          {steps.map((step, i) => (
            <li key={step.id ?? i} className="flex items-start gap-2 text-[12.5px] leading-snug">
              <PlanStepIcon status={step.status} />
              <span className={step.status === "done" ? "text-zinc-500 line-through" : "text-zinc-300"}>
                {step.text}
              </span>
            </li>
          ))}
        </ul>

        {/* Earlier tasks in this same session. Collapsed rather than merged
            into the list above: a checklist that accumulates every step from
            every task stops answering "what is it doing now", which is this
            tab's only job. */}
        {previousPlans.length > 0 && (
          <details className="mt-4 border-t border-zinc-800 pt-3">
            <summary className="cursor-pointer text-[11.5px] text-zinc-500">
              {previousPlans.length} previous task{previousPlans.length === 1 ? "" : "s"} in this session
            </summary>
            <div className="mt-2 space-y-3">
              {previousPlans.map((plan, planIndex) => (
                <ul key={planIndex} className="space-y-1.5 opacity-60">
                  {(plan.steps ?? []).map((step, i) => (
                    <li key={step.id ?? i} className="flex items-start gap-2 text-[12px] leading-snug">
                      <PlanStepIcon status={step.status} />
                      <span className="text-zinc-500">{step.text}</span>
                    </li>
                  ))}
                </ul>
              ))}
            </div>
          </details>
        )}
      </div>

      {awaitingApproval && (
        <div className="shrink-0 border-t border-zinc-800 p-3">
          {revising ? (
            <div className="space-y-2">
              <textarea
                autoFocus
                value={feedback}
                onChange={(e) => setFeedback(e.target.value)}
                rows={3}
                placeholder="What should change? e.g. 'don't touch the verifier's own calls' — or just say 'propose a different approach'."
                className="w-full resize-none rounded-md border border-zinc-700 bg-black/30 px-2.5 py-2 text-[12.5px] text-zinc-200 placeholder:text-zinc-600 focus:border-zinc-500 focus:outline-none"
              />
              <div className="flex gap-2">
                <button
                  type="button"
                  disabled={!feedback.trim()}
                  onClick={() => {
                    // Sent as an ordinary message, deliberately without the
                    // approval marker -- so the session stays gated and the
                    // agent revises and re-proposes rather than starting work.
                    onRequestChanges(feedback.trim());
                    setFeedback("");
                    setRevising(false);
                  }}
                  className="flex-1 rounded-md bg-zinc-200 px-3 py-2 text-[12.5px] font-medium text-zinc-900 transition disabled:opacity-40 enabled:hover:bg-white"
                >
                  Send feedback
                </button>
                <button
                  type="button"
                  onClick={() => setRevising(false)}
                  className="rounded-md border border-zinc-700 px-3 py-2 text-[12.5px] text-zinc-400 transition hover:text-zinc-200"
                >
                  Cancel
                </button>
              </div>
            </div>
          ) : (
            <div className="flex gap-2">
              <button
                type="button"
                onClick={onApprove}
                className="flex-1 rounded-md bg-accent-to px-3 py-2 text-[12.5px] font-medium text-black transition hover:opacity-90"
              >
                Approve &amp; start work
              </button>
              <button
                type="button"
                onClick={() => setRevising(true)}
                className="rounded-md border border-zinc-700 px-3 py-2 text-[12.5px] text-zinc-300 transition hover:border-zinc-500 hover:text-zinc-100"
              >
                Request changes
              </button>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

function PlanStepIcon({ status }: { status: PlanStep["status"] }) {
  if (status === "done") return <CheckCircle2 size={13} className="mt-0.5 shrink-0 text-accent-to" />;
  if (status === "in_progress") return <Loader2 size={13} className="mt-0.5 shrink-0 animate-spin text-accent-to" />;
  return <Circle size={13} className="mt-0.5 shrink-0 text-zinc-600" />;
}
