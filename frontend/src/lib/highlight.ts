// Syntax highlighting for the mobile code view (components/MobileCodeView.tsx)
// -- Prism, not Monaco. Monaco is several MB and built for a mouse; a phone
// needs colored, read-only lines it can scroll at 60fps. Prism's `tokenize`
// gives a token stream we split into per-line spans, so the view can render
// only the rows on screen.
//
// Loaded on demand (dynamic import), so desktop -- which has Monaco -- never
// downloads it.
import type { Token, TokenStream } from "prismjs";

export interface Span {
  text: string;
  color?: string;
}
export type HighlightedLines = Span[][];

// VS Code dark+ colors, to match the desktop editor.
const COLORS: Record<string, string> = {
  comment: "#6a9955",
  prolog: "#6a9955",
  doctype: "#6a9955",
  cdata: "#6a9955",
  string: "#ce9178",
  char: "#ce9178",
  "template-string": "#ce9178",
  "triple-quoted-string": "#ce9178",
  "attr-value": "#ce9178",
  regex: "#d16969",
  number: "#b5cea8",
  boolean: "#569cd6",
  keyword: "#569cd6",
  important: "#569cd6",
  tag: "#569cd6",
  builtin: "#4ec9b0",
  "class-name": "#4ec9b0",
  function: "#dcdcaa",
  "function-variable": "#dcdcaa",
  decorator: "#dcdcaa",
  annotation: "#dcdcaa",
  property: "#9cdcfe",
  parameter: "#9cdcfe",
  "attr-name": "#9cdcfe",
  variable: "#9cdcfe",
  constant: "#4fc1ff",
  symbol: "#4fc1ff",
  interpolation: "#d4d4d4",
  operator: "#d4d4d4",
  punctuation: "#a1a1aa",
  title: "#569cd6",
  url: "#ce9178",
};

const EXTENSION_GRAMMAR: Record<string, string> = {
  ts: "typescript",
  mts: "typescript",
  cts: "typescript",
  tsx: "tsx",
  js: "javascript",
  mjs: "javascript",
  cjs: "javascript",
  jsx: "jsx",
  py: "python",
  pyi: "python",
  json: "json",
  yml: "yaml",
  yaml: "yaml",
  md: "markdown",
  mdx: "markdown",
  css: "css",
  scss: "css",
  less: "css",
  html: "markup",
  htm: "markup",
  xml: "markup",
  svg: "markup",
  sh: "bash",
  bash: "bash",
  zsh: "bash",
  sql: "sql",
  toml: "toml",
  ini: "ini",
  go: "go",
  rs: "rust",
  java: "java",
};

export function grammarForPath(path: string): string | null {
  const name = path.split("/").pop() ?? path;
  if (name === "Dockerfile") return "bash";
  return EXTENSION_GRAMMAR[name.split(".").pop()?.toLowerCase() ?? ""] ?? null;
}

type PrismApi = typeof import("prismjs");
let loading: Promise<PrismApi> | null = null;

function loadPrism(): Promise<PrismApi> {
  loading ??= (async () => {
    const Prism = (await import("prismjs")).default;
    // Language components register onto the global Prism and some depend on
    // others, so they load in dependency order.
    await import("prismjs/components/prism-clike");
    await import("prismjs/components/prism-markup");
    await import("prismjs/components/prism-javascript");
    await Promise.all([
      import("prismjs/components/prism-typescript"),
      import("prismjs/components/prism-jsx"),
      import("prismjs/components/prism-python"),
      import("prismjs/components/prism-json"),
      import("prismjs/components/prism-yaml"),
      import("prismjs/components/prism-markdown"),
      import("prismjs/components/prism-css"),
      import("prismjs/components/prism-bash"),
      import("prismjs/components/prism-sql"),
      import("prismjs/components/prism-toml"),
      import("prismjs/components/prism-ini"),
      import("prismjs/components/prism-go"),
      import("prismjs/components/prism-rust"),
      import("prismjs/components/prism-java"),
    ]);
    await import("prismjs/components/prism-tsx");
    return Prism;
  })();
  return loading;
}

function colorFor(token: Token): string | undefined {
  const aliases = Array.isArray(token.alias) ? token.alias : token.alias ? [token.alias] : [];
  for (const name of [...aliases, token.type]) if (COLORS[name]) return COLORS[name];
  return undefined;
}

/** Flatten Prism's nested token stream into per-line spans. An inner
 * token's color wins over its parent's (a keyword inside an f-string). */
function toLines(stream: TokenStream): HighlightedLines {
  const lines: HighlightedLines = [[]];
  const push = (text: string, color?: string) => {
    const parts = text.split("\n");
    parts.forEach((part, i) => {
      if (i > 0) lines.push([]);
      if (part) lines[lines.length - 1].push({ text: part, color });
    });
  };
  const walk = (s: TokenStream, inherited?: string) => {
    if (typeof s === "string") return push(s, inherited);
    if (Array.isArray(s)) {
      for (const part of s) walk(part, inherited);
      return;
    }
    walk(s.content, colorFor(s) ?? inherited);
  };
  walk(stream);
  return lines;
}

// Beyond this, tokenizing would cost a visible pause on a phone for little
// gain; the view shows plain text instead.
const MAX_HIGHLIGHT_CHARS = 400_000;
const cache = new Map<string, HighlightedLines>();

// FNV-1a over the whole text: a few ms even for a large file, far below the
// cost of tokenizing it, and an edit anywhere changes it.
function hash(text: string): string {
  let h = 0x811c9dc5;
  for (let i = 0; i < text.length; i++) {
    h ^= text.charCodeAt(i);
    h = Math.imul(h, 0x01000193);
  }
  return `${text.length}:${(h >>> 0).toString(36)}`;
}

export async function highlight(path: string, text: string): Promise<HighlightedLines | null> {
  const grammar = grammarForPath(path);
  return grammar ? highlightGrammar(grammar, text) : null;
}

/** By Prism grammar name -- for code blocks inside hover text, whose fence
 * names (`python`, `typescript`) are grammar names already. */
export async function highlightGrammar(grammar: string, text: string): Promise<HighlightedLines | null> {
  if (text.length > MAX_HIGHLIGHT_CHARS) return null;
  const key = `${grammar}\u0000${hash(text)}`;
  const hit = cache.get(key);
  if (hit) return hit;
  const Prism = await loadPrism();
  const language = Prism.languages[grammar];
  if (!language) return null;
  const lines = toLines(Prism.tokenize(text, language));
  cache.set(key, lines);
  if (cache.size > 30) cache.delete(cache.keys().next().value!);
  return lines;
}
