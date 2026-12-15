// The phone's code viewer, and its code navigation.
//
// Monaco is the desktop editor; on a phone it is several MB, built around a
// mouse (hover, Cmd+click) and fights touch scrolling. This is the opposite
// trade: read-only, Prism-highlighted rows, and only the rows on screen are
// in the DOM, so a 5,000-line file scrolls like a 50-line one.
//
// Navigation is built for a thumb, not a pointer. There is no hover on a
// touch screen, so a *tap* on a symbol opens a bottom sheet: what it is
// (the language server's hover), Go to definition, References. The sheet
// opens instantly with what we know locally (lib/regexOutline.ts) and fills
// in the sandbox's answers as they arrive (~300 ms) -- both requests are
// fired the moment you tap, so pressing a button rarely waits.
import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { AnimatePresence, motion } from "motion/react";
import { ArrowRight, Braces, CornerDownRight, FileCode2, Loader2, Search, X } from "lucide-react";
import { highlight, highlightGrammar, type HighlightedLines, type Span } from "../lib/highlight";
import type { LspClient, LspHover, LspLocation, LspSymbol } from "../lib/lspSocket";
import { localDefinition, localSymbols, type LocalSymbol } from "../lib/regexOutline";

const ROW_HEIGHT = 20;
const OVERSCAN_ROWS = 30;
// Monaco language ids that have a language server behind them.
const LSP_LANGUAGES = new Set(["typescript", "javascript", "python"]);

export interface CodeTarget {
  path: string;
  line: number;
  col?: number;
}

/** A place to scroll to once `path` is on screen. `nonce` makes revealing
 * the same line twice (back, then forward again) still count as a change. */
export interface RevealRequest extends CodeTarget {
  nonce: number;
}

interface Selection {
  line: number;
  start: number; // 0-based, inclusive
  end: number; // 0-based, exclusive
  word: string;
}

// ---------------------------------------------------------------------------
// Rendering helpers
// ---------------------------------------------------------------------------

/** Split a line's spans at the selected word so it can be marked. */
function renderSpans(spans: Span[], mark: { start: number; end: number } | null): ReactNode[] {
  const out: ReactNode[] = [];
  let col = 0;
  spans.forEach((span, i) => {
    const from = col;
    const to = col + span.text.length;
    col = to;
    const style = span.color ? { color: span.color } : undefined;
    if (!mark || mark.end <= from || mark.start >= to) {
      out.push(
        <span key={i} style={style}>
          {span.text}
        </span>,
      );
      return;
    }
    const a = Math.max(mark.start, from) - from;
    const b = Math.min(mark.end, to) - from;
    if (a > 0) out.push(<span key={`${i}a`} style={style}>{span.text.slice(0, a)}</span>);
    out.push(
      <mark key={`${i}b`} style={style} className="rounded-[3px] bg-accent-to/35 text-inherit">
        {span.text.slice(a, b)}
      </mark>,
    );
    if (b < span.text.length) out.push(<span key={`${i}c`} style={style}>{span.text.slice(b)}</span>);
  });
  return out;
}

/** The text position under a tap. Two APIs: Chrome/Safari and Firefox. */
function caretAt(x: number, y: number): { node: Node; offset: number } | null {
  const doc = document as Document & {
    caretPositionFromPoint?: (x: number, y: number) => { offsetNode: Node; offset: number } | null;
    caretRangeFromPoint?: (x: number, y: number) => Range | null;
  };
  if (doc.caretPositionFromPoint) {
    const p = doc.caretPositionFromPoint(x, y);
    return p ? { node: p.offsetNode, offset: p.offset } : null;
  }
  const r = doc.caretRangeFromPoint?.(x, y);
  return r ? { node: r.startContainer, offset: r.startOffset } : null;
}

const WORD_CHAR = /[A-Za-z0-9_$]/;

function wordAt(text: string, index: number): Omit<Selection, "line"> | null {
  let i = index;
  if (!WORD_CHAR.test(text[i] ?? "") && WORD_CHAR.test(text[i - 1] ?? "")) i -= 1;
  if (!WORD_CHAR.test(text[i] ?? "")) return null;
  let start = i;
  let end = i + 1;
  while (start > 0 && WORD_CHAR.test(text[start - 1])) start--;
  while (end < text.length && WORD_CHAR.test(text[end])) end++;
  const word = text.slice(start, end);
  return /^[A-Za-z_$]/.test(word) ? { start, end, word } : null;
}

// ---------------------------------------------------------------------------
// The viewer
// ---------------------------------------------------------------------------

export function MobileCodeView({
  path,
  text,
  language,
  wrap,
  client,
  lspReady,
  knownFiles,
  readFile,
  reveal,
  onNavigate,
  outlineOpen,
  onCloseOutline,
}: {
  path: string;
  text: string;
  language: string;
  wrap: boolean;
  client: LspClient | null;
  lspReady: boolean;
  knownFiles: Set<string>;
  readFile: (path: string) => Promise<string>;
  reveal: RevealRequest | null;
  onNavigate: (to: CodeTarget, from: CodeTarget) => void;
  outlineOpen: boolean;
  onCloseOutline: () => void;
}) {
  const lines = useMemo(() => text.split("\n"), [text]);
  const longest = useMemo(() => lines.reduce((m, l) => Math.max(m, l.length), 0), [lines]);
  const gutterCh = String(lines.length).length + 2;
  const [highlighted, setHighlighted] = useState<HighlightedLines | null>(null);
  const [selection, setSelection] = useState<Selection | null>(null);
  const [flashLine, setFlashLine] = useState<number | null>(null);
  const scroller = useRef<HTMLDivElement>(null);
  const [view, setView] = useState({ top: 0, height: 800 });
  const lsp = lspReady && client && LSP_LANGUAGES.has(language) ? client : null;

  useEffect(() => {
    let cancelled = false;
    setHighlighted(null);
    void highlight(path, text).then((result) => {
      if (!cancelled) setHighlighted(result);
    });
    return () => {
      cancelled = true;
    };
  }, [path, text]);

  // A new file: no stale selection, back to the top unless a reveal says otherwise.
  useEffect(() => {
    setSelection(null);
    if (scroller.current) {
      scroller.current.scrollTop = 0;
      scroller.current.scrollLeft = 0;
    }
  }, [path]);

  // Tell the bridge what this screen shows, so answers match it exactly.
  useEffect(() => {
    lsp?.sync(path, text);
  }, [lsp, path, text]);

  // Track the viewport (rAF-throttled) for windowing.
  useEffect(() => {
    const el = scroller.current;
    if (!el) return;
    let frame = 0;
    const update = () => {
      frame = 0;
      setView({ top: el.scrollTop, height: el.clientHeight });
    };
    const onScroll = () => {
      if (!frame) frame = requestAnimationFrame(update);
    };
    update();
    el.addEventListener("scroll", onScroll, { passive: true });
    const resize = new ResizeObserver(update);
    resize.observe(el);
    return () => {
      el.removeEventListener("scroll", onScroll);
      resize.disconnect();
      if (frame) cancelAnimationFrame(frame);
    };
  }, []);

  const scrollToLine = (line: number, col?: number) => {
    const el = scroller.current;
    if (!el) return;
    if (wrap) {
      el.querySelector(`[data-line="${line}"]`)?.scrollIntoView({ block: "center" });
    } else {
      el.scrollTop = Math.max(0, (line - 1) * ROW_HEIGHT - el.clientHeight / 3);
      const charWidth = 7.2;
      el.scrollLeft = col && col > 30 ? (col - 12) * charWidth : 0;
    }
    setFlashLine(line);
  };

  useEffect(() => {
    if (!reveal || reveal.path !== path) return;
    // After the new text has laid out.
    const frame = requestAnimationFrame(() => scrollToLine(reveal.line, reveal.col));
    return () => cancelAnimationFrame(frame);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- only a new reveal (or new file) should scroll
  }, [reveal, path, text]);

  useEffect(() => {
    if (flashLine === null) return;
    const timer = setTimeout(() => setFlashLine(null), 1400);
    return () => clearTimeout(timer);
  }, [flashLine]);

  const onTap = (e: React.MouseEvent) => {
    if (window.getSelection()?.toString()) return; // a long-press text selection, not a tap
    const hit = caretAt(e.clientX, e.clientY);
    const el = hit && (hit.node.nodeType === Node.TEXT_NODE ? hit.node.parentElement : (hit.node as Element));
    const row = el?.closest("[data-line]");
    const code = row?.querySelector("[data-code]");
    if (!hit || !row || !code || !code.contains(hit.node)) return setSelection(null);
    let offset = 0;
    const walker = document.createTreeWalker(code, NodeFilter.SHOW_TEXT);
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      if (node === hit.node) {
        offset += hit.offset;
        break;
      }
      offset += node.textContent?.length ?? 0;
    }
    const line = Number(row.getAttribute("data-line"));
    const word = wordAt(lines[line - 1] ?? "", offset);
    setSelection(word ? { line, ...word } : null);
  };

  const first = wrap ? 0 : Math.max(0, Math.floor(view.top / ROW_HEIGHT) - OVERSCAN_ROWS);
  const last = wrap ? lines.length : Math.min(lines.length, Math.ceil((view.top + view.height) / ROW_HEIGHT) + OVERSCAN_ROWS);

  const rows: ReactNode[] = [];
  for (let i = first; i < last; i++) {
    const lineNo = i + 1;
    const spans = highlighted?.[i] ?? [{ text: lines[i] }];
    const mark = selection?.line === lineNo ? { start: selection.start, end: selection.end } : null;
    rows.push(
      <div
        key={lineNo}
        data-line={lineNo}
        className={`flex ${wrap ? "min-h-5" : "h-5"} ${flashLine === lineNo ? "bg-accent-to/20 transition-colors" : ""}`}
        style={wrap ? { contentVisibility: "auto", containIntrinsicSize: `auto ${ROW_HEIGHT}px` } : undefined}
      >
        <span
          className="sticky left-0 z-[1] shrink-0 select-none bg-[#0c0c0f] pr-3 text-right text-zinc-600"
          style={{ width: `${gutterCh}ch` }}
        >
          {lineNo}
        </span>
        <span data-code className={wrap ? "min-w-0 flex-1 whitespace-pre-wrap break-words pr-3" : "whitespace-pre pr-6"}>
          {renderSpans(spans, mark)}
          {lines[i] === "" ? " " : null}
        </span>
      </div>,
    );
  }

  return (
    <>
      <div
        ref={scroller}
        className="relative h-full overflow-auto overscroll-contain bg-[#0c0c0f] font-mono text-[12px] leading-5 text-zinc-300"
        data-testid="mobile-code"
      >
        {wrap ? (
          <div onClick={onTap}>{rows}</div>
        ) : (
          <div
            onClick={onTap}
            style={{ height: lines.length * ROW_HEIGHT, width: `calc(${gutterCh + longest + 4}ch)`, minWidth: "100%" }}
            className="relative"
          >
            <div style={{ transform: `translateY(${first * ROW_HEIGHT}px)` }}>{rows}</div>
          </div>
        )}
      </div>

      <AnimatePresence>
        {selection && (
          <SymbolSheet
            key={`${path}:${selection.line}:${selection.start}`}
            path={path}
            text={text}
            language={language}
            selection={selection}
            lsp={lsp}
            knownFiles={knownFiles}
            readFile={readFile}
            onClose={() => setSelection(null)}
            onNavigate={(to) => {
              setSelection(null);
              const from = { path, line: selection.line, col: selection.start + 1 };
              if (to.path === path) scrollToLine(to.line, to.col);
              onNavigate(to, from);
            }}
          />
        )}
        {outlineOpen && (
          <OutlineSheet
            key="outline"
            path={path}
            text={text}
            language={language}
            lsp={lsp}
            onClose={onCloseOutline}
            onJump={(line) => {
              onCloseOutline();
              scrollToLine(line);
            }}
          />
        )}
      </AnimatePresence>
    </>
  );
}

// ---------------------------------------------------------------------------
// Bottom sheets
// ---------------------------------------------------------------------------

// Portaled to <body>: `position: fixed` is relative to the nearest
// transformed ancestor, and the mobile shell animates its panels with
// transforms -- inside it, a "full-screen" sheet would cover only its panel.
function Sheet({ title, onClose, children, testId }: { title: ReactNode; onClose: () => void; children: ReactNode; testId: string }) {
  return createPortal(
    <div className="fixed inset-0 z-50 flex flex-col justify-end" data-testid={testId}>
      <motion.div
        className="absolute inset-0 bg-black/50"
        initial={{ opacity: 0 }}
        animate={{ opacity: 1 }}
        exit={{ opacity: 0 }}
        onClick={onClose}
      />
      <motion.div
        role="dialog"
        className="relative flex max-h-[72dvh] flex-col rounded-t-[var(--radius-sheet)] border-t border-white/10 bg-[#141418] pb-[env(safe-area-inset-bottom)] shadow-2xl"
        initial={{ y: "100%" }}
        animate={{ y: 0 }}
        exit={{ y: "100%" }}
        transition={{ type: "spring", damping: 32, stiffness: 380 }}
        drag="y"
        dragConstraints={{ top: 0, bottom: 0 }}
        dragElastic={{ top: 0, bottom: 0.6 }}
        onDragEnd={(_, info) => {
          if (info.offset.y > 90 || info.velocity.y > 600) onClose();
        }}
      >
        <div className="mx-auto mt-2 h-1 w-10 shrink-0 rounded-full bg-white/20" />
        <div className="flex shrink-0 items-center gap-2 px-4 pt-2 pb-2">
          <div className="min-w-0 flex-1">{title}</div>
          <button onClick={onClose} aria-label="Close" className="flex h-9 w-9 items-center justify-center rounded-lg text-zinc-400 hover:bg-white/10">
            <X size={18} />
          </button>
        </div>
        <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain px-4 pb-4">{children}</div>
      </motion.div>
    </div>,
    document.body,
  );
}

type Load<T> = { state: "idle" | "loading" | "done" | "error"; value?: T };

function SymbolSheet({
  path,
  text,
  language,
  selection,
  lsp,
  knownFiles,
  readFile,
  onClose,
  onNavigate,
}: {
  path: string;
  text: string;
  language: string;
  selection: Selection;
  lsp: LspClient | null;
  knownFiles: Set<string>;
  readFile: (path: string) => Promise<string>;
  onClose: () => void;
  onNavigate: (to: CodeTarget) => void;
}) {
  const local = useMemo(() => localDefinition(language, text, selection.word), [language, text, selection.word]);
  const [hover, setHover] = useState<Load<LspHover | null>>({ state: lsp ? "loading" : "idle" });
  const [defs, setDefs] = useState<Load<LspLocation[]>>({ state: lsp ? "loading" : "idle" });
  const [refs, setRefs] = useState<Load<LspLocation[]>>({ state: "idle" });
  const [showDefs, setShowDefs] = useState(false);
  const position = { path, line: selection.line, col: selection.start + 1 };
  const usable = (locations: LspLocation[]) => locations.filter((l) => l.path === path || knownFiles.has(l.path));

  // Both fired at tap time, so "Go to definition" is usually already answered
  // by the time a thumb reaches it.
  useEffect(() => {
    if (!lsp) return;
    const abort = new AbortController();
    lsp
      .request<LspHover | null>("hover", position, abort.signal)
      .then((value) => setHover({ state: "done", value }))
      .catch(() => !abort.signal.aborted && setHover({ state: "error" }));
    lsp
      .request<LspLocation[]>("definition", position, abort.signal)
      .then((value) => setDefs({ state: "done", value: usable(value ?? []) }))
      .catch(() => !abort.signal.aborted && setDefs({ state: "error" }));
    return () => abort.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps -- one round of requests per tapped symbol
  }, [lsp]);

  const localTarget: LspLocation[] =
    local && local.line !== selection.line
      ? [{ path, range: { startLine: local.line, startCol: local.col, endLine: local.line, endCol: local.col + local.name.length } }]
      : [];
  const definitions = defs.state === "done" && defs.value!.length ? defs.value! : localTarget;
  const definitionsPending = defs.state === "loading" && !localTarget.length;

  const goToDefinition = () => {
    if (definitions.length === 1) {
      const d = definitions[0];
      onNavigate({ path: d.path, line: d.range.startLine, col: d.range.startCol });
    } else if (definitions.length > 1) {
      setShowDefs(true);
    }
  };

  const findReferences = () => {
    if (!lsp || refs.state === "loading") return;
    setRefs({ state: "loading" });
    lsp
      .request<LspLocation[]>("references", position)
      .then((value) => setRefs({ state: "done", value: usable(value ?? []) }))
      .catch(() => setRefs({ state: "error" }));
  };

  return (
    <Sheet
      testId="symbol-sheet"
      onClose={onClose}
      title={
        <>
          <div className="truncate font-mono text-[15px] font-semibold text-zinc-100">{selection.word}</div>
          <div className="truncate text-[11.5px] text-zinc-500">
            line {selection.line} · {path.split("/").pop()}
          </div>
        </>
      }
    >
      <div className="mb-3 min-h-[2.5rem]">
        {hover.state === "loading" ? (
          <div className="space-y-2" aria-label="Loading type information">
            <div className="h-3.5 w-3/4 animate-pulse rounded bg-white/10" />
            <div className="h-3.5 w-1/2 animate-pulse rounded bg-white/10" />
          </div>
        ) : hover.state === "done" && hover.value?.markdown ? (
          <HoverMarkdown markdown={hover.value.markdown} />
        ) : local ? (
          <p className="text-[12.5px] text-zinc-400">
            {local.line === selection.line ? "Declared here" : `Declared in this file at line ${local.line}`}
            {!lsp && <span className="text-zinc-600"> · type info appears while the sandbox is connected</span>}
          </p>
        ) : (
          <p className="text-[12.5px] text-zinc-500">
            {lsp ? "No type information for this symbol." : "Type info appears while the sandbox is connected."}
          </p>
        )}
      </div>

      <div className="grid grid-cols-2 gap-2">
        <button
          onClick={goToDefinition}
          disabled={!definitions.length}
          data-testid="go-to-definition"
          className="flex min-h-11 items-center justify-center gap-2 rounded-xl bg-white/[0.08] px-3 text-[13px] font-medium text-zinc-100 transition active:scale-[0.98] disabled:text-zinc-600"
        >
          {definitionsPending ? <Loader2 size={15} className="animate-spin" /> : <ArrowRight size={15} />}
          {definitionsPending || definitions.length ? "Definition" : "No definition"}
          {definitions.length > 1 && <span className="text-zinc-500">({definitions.length})</span>}
        </button>
        <button
          onClick={findReferences}
          disabled={!lsp}
          data-testid="find-references"
          className="flex min-h-11 items-center justify-center gap-2 rounded-xl bg-white/[0.08] px-3 text-[13px] font-medium text-zinc-100 transition active:scale-[0.98] disabled:text-zinc-600"
        >
          {refs.state === "loading" ? <Loader2 size={15} className="animate-spin" /> : <CornerDownRight size={15} />}
          References
          {refs.state === "done" && <span className="text-zinc-500">({refs.value!.length})</span>}
        </button>
      </div>

      {showDefs && definitions.length > 1 && (
        <LocationList title="Definitions" locations={definitions} currentPath={path} currentText={text} readFile={readFile} onPick={onNavigate} />
      )}
      {refs.state === "done" && (
        <LocationList title="References" locations={refs.value!} currentPath={path} currentText={text} readFile={readFile} onPick={onNavigate} />
      )}
      {refs.state === "error" && <p className="mt-3 text-[12px] text-zinc-500">Couldn't load references -- try again.</p>}
    </Sheet>
  );
}

/** Locations grouped by file, each with the line it points at -- read through
 * the workspace cache, so opening one afterwards is instant. */
function LocationList({
  title,
  locations,
  currentPath,
  currentText,
  readFile,
  onPick,
}: {
  title: string;
  locations: LspLocation[];
  currentPath: string;
  currentText: string;
  readFile: (path: string) => Promise<string>;
  onPick: (to: CodeTarget) => void;
}) {
  const [texts, setTexts] = useState<Record<string, string[]>>({ [currentPath]: currentText.split("\n") });
  const byFile = useMemo(() => {
    const groups = new Map<string, LspLocation[]>();
    for (const loc of locations) groups.set(loc.path, [...(groups.get(loc.path) ?? []), loc]);
    return [...groups.entries()].sort(([a], [b]) => (a === currentPath ? -1 : b === currentPath ? 1 : a.localeCompare(b)));
  }, [locations, currentPath]);

  useEffect(() => {
    let cancelled = false;
    for (const [file] of byFile.slice(0, 20)) {
      if (file === currentPath) continue;
      readFile(file)
        .then((content) => !cancelled && setTexts((t) => ({ ...t, [file]: content.split("\n") })))
        .catch(() => {});
    }
    return () => {
      cancelled = true;
    };
  }, [byFile, currentPath, readFile]);

  if (!locations.length) return <p className="mt-3 text-[12px] text-zinc-500">No {title.toLowerCase()} found.</p>;
  return (
    <div className="mt-4" data-testid="location-list">
      <div className="mb-1.5 text-[10.5px] font-semibold uppercase tracking-wide text-zinc-500">
        {title} · {locations.length}
      </div>
      {byFile.map(([file, locs]) => (
        <div key={file} className="mb-2">
          <div className="flex items-center gap-1.5 py-1 text-[12px] text-zinc-300">
            <FileCode2 size={12} className="text-zinc-500" />
            <span className="truncate">{file === currentPath ? `${file.split("/").pop()} (this file)` : file}</span>
          </div>
          {locs.map((loc) => (
            <button
              key={`${loc.range.startLine}:${loc.range.startCol}`}
              onClick={() => onPick({ path: loc.path, line: loc.range.startLine, col: loc.range.startCol })}
              className="flex min-h-10 w-full items-center gap-2 rounded-lg px-2 text-left active:bg-white/[0.06]"
            >
              <span className="w-9 shrink-0 text-right font-mono text-[11px] text-zinc-600">{loc.range.startLine}</span>
              <span className="min-w-0 flex-1 truncate font-mono text-[11.5px] text-zinc-300">
                {texts[file]?.[loc.range.startLine - 1]?.trim() ?? "…"}
              </span>
            </button>
          ))}
        </div>
      ))}
    </div>
  );
}

const KIND_LABEL: Record<number, string> = { 5: "class", 6: "method", 10: "enum", 11: "interface", 12: "function", 13: "var", 14: "const", 26: "type", 9: "constructor", 7: "property", 8: "field" };

interface FlatSymbol {
  name: string;
  kind: number;
  line: number;
  depth: number;
}

function flattenLsp(symbols: LspSymbol[], depth = 0, out: FlatSymbol[] = []): FlatSymbol[] {
  for (const s of symbols) {
    // Parameters and locals make an outline noise on a small screen.
    if (s.kind === 13 && depth > 0) continue;
    out.push({ name: s.name, kind: s.kind, line: s.selectionRange.startLine, depth });
    flattenLsp(s.children, depth + 1, out);
  }
  return out;
}

function flattenLocal(symbols: LocalSymbol[], depth = 0, out: FlatSymbol[] = []): FlatSymbol[] {
  for (const s of symbols) {
    out.push({ name: s.name, kind: s.kind, line: s.line, depth });
    flattenLocal(s.children, depth + 1, out);
  }
  return out;
}

function OutlineSheet({
  path,
  text,
  language,
  lsp,
  onClose,
  onJump,
}: {
  path: string;
  text: string;
  language: string;
  lsp: LspClient | null;
  onClose: () => void;
  onJump: (line: number) => void;
}) {
  const local = useMemo(() => flattenLocal(localSymbols(language, text)), [language, text]);
  const [fromLsp, setFromLsp] = useState<FlatSymbol[] | null>(null);
  const [query, setQuery] = useState("");

  useEffect(() => {
    if (!lsp) return;
    const abort = new AbortController();
    lsp
      .request<LspSymbol[]>("symbols", { path }, abort.signal)
      .then((symbols) => symbols?.length && setFromLsp(flattenLsp(symbols)))
      .catch(() => {});
    return () => abort.abort();
  }, [lsp, path]);

  const symbols = fromLsp ?? local;
  const q = query.trim().toLowerCase();
  const shown = q ? symbols.filter((s) => s.name.toLowerCase().includes(q)) : symbols;

  return (
    <Sheet
      testId="outline-sheet"
      onClose={onClose}
      title={
        <div className="flex items-center gap-2 text-[14px] font-semibold text-zinc-100">
          <Braces size={15} className="text-zinc-400" />
          Outline <span className="font-normal text-zinc-500">{symbols.length}</span>
        </div>
      }
    >
      <label className="sticky top-0 z-[1] mb-2 flex items-center gap-2 rounded-xl bg-white/[0.06] px-3 py-2">
        <Search size={14} className="text-zinc-500" />
        <input
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          placeholder="Filter symbols"
          className="min-w-0 flex-1 bg-transparent text-[14px] text-zinc-100 outline-none placeholder:text-zinc-600"
        />
      </label>
      {shown.length === 0 && <p className="py-3 text-[12px] text-zinc-500">No symbols.</p>}
      {shown.map((s, i) => (
        <button
          key={`${s.line}:${s.name}:${i}`}
          onClick={() => onJump(s.line)}
          className="flex min-h-10 w-full items-center gap-2 rounded-lg pr-2 text-left active:bg-white/[0.06]"
          style={{ paddingLeft: 8 + (q ? 0 : s.depth) * 14 }}
        >
          <span className="w-16 shrink-0 text-[10.5px] text-zinc-500">{KIND_LABEL[s.kind] ?? ""}</span>
          <span className="min-w-0 flex-1 truncate font-mono text-[12.5px] text-zinc-200">{s.name}</span>
          <span className="shrink-0 font-mono text-[11px] text-zinc-600">{s.line}</span>
        </button>
      ))}
    </Sheet>
  );
}

// ---------------------------------------------------------------------------
// Hover text: language servers answer in markdown, mostly a fenced signature
// and a docstring. A full markdown renderer would be a dependency for that;
// fences, inline code and paragraphs cover it.
// ---------------------------------------------------------------------------

function CodeBlock({ code, grammar }: { code: string; grammar: string }) {
  const [lines, setLines] = useState<HighlightedLines | null>(null);
  useEffect(() => {
    let cancelled = false;
    void highlightGrammar(grammar, code).then((r) => !cancelled && setLines(r));
    return () => {
      cancelled = true;
    };
  }, [code, grammar]);
  return (
    <pre className="mb-2 overflow-x-auto rounded-lg bg-black/40 px-3 py-2 font-mono text-[12px] leading-5 text-zinc-200">
      {(lines ?? code.split("\n").map((t) => [{ text: t }])).map((spans, i) => (
        <div key={i}>{renderSpans(spans, null)}</div>
      ))}
    </pre>
  );
}

function InlineText({ text }: { text: string }) {
  return (
    <>
      {text.split(/(`[^`]+`)/).map((part, i) =>
        part.startsWith("`") && part.endsWith("`") ? (
          <code key={i} className="rounded bg-white/10 px-1 font-mono text-[11.5px] text-zinc-200">
            {part.slice(1, -1)}
          </code>
        ) : (
          <span key={i}>{part}</span>
        ),
      )}
    </>
  );
}

export function HoverMarkdown({ markdown }: { markdown: string }) {
  const parts: ReactNode[] = [];
  const fence = /```(\w+)?\n?([\s\S]*?)```/g;
  let last = 0;
  let key = 0;
  const pushText = (chunk: string) => {
    // A rule on its own line (pyright puts one between a signature and its
    // docstring) is a divider even without blank lines around it.
    for (const para of chunk.split(/\n{2,}|\n(?=-{3,}\s*(?:\n|$))|(?<=^\s*-{3,})\n/m)) {
      const trimmed = para.trim();
      if (!trimmed) continue;
      if (/^-{3,}$/.test(trimmed)) {
        parts.push(<hr key={key++} className="my-2 border-white/10" />);
        continue;
      }
      parts.push(
        <p key={key++} className="mb-2 whitespace-pre-wrap text-[12.5px] leading-relaxed text-zinc-300">
          <InlineText text={trimmed} />
        </p>,
      );
    }
  };
  for (const m of markdown.matchAll(fence)) {
    pushText(markdown.slice(last, m.index));
    parts.push(<CodeBlock key={key++} code={m[2].replace(/\n$/, "")} grammar={m[1] ?? "plaintext"} />);
    last = m.index! + m[0].length;
  }
  pushText(markdown.slice(last));
  return <div data-testid="hover-markdown">{parts}</div>;
}
