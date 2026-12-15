// Instant, local navigation -- px0's "regex outline" idea. Answers in
// microseconds with no sandbox at all, so the outline and in-file
// go-to-definition work for an ended session (served from GitHub), while the
// LSP bridge is still starting, and if it is ever down. When the bridge is
// ready its answers replace these (lib/useLsp.ts); this never pretends to be
// type-aware.
//
// Deliberately line-based and forgiving: a missed or extra symbol in a
// strange file costs nothing, while a real parser per language would cost a
// dependency each.

export interface LocalSymbol {
  name: string;
  kind: number; // LSP SymbolKind (1-based), same as the bridge returns
  line: number; // 1-based
  col: number; // 1-based, start of the name
  endLine: number;
  children: LocalSymbol[];
}

const KIND = { Class: 5, Method: 6, Enum: 10, Interface: 11, Function: 12, Variable: 13, Constant: 14, TypeParameter: 26 };

const PY_DEF = /^(\s*)(?:async\s+)?(def|class)\s+([A-Za-z_]\w*)/;
const PY_CONST = /^([A-Z][A-Z0-9_]*)\s*(?::[^=]*)?=/;

function pythonSymbols(lines: string[]): LocalSymbol[] {
  const root: LocalSymbol[] = [];
  const stack: { indent: number; symbol: LocalSymbol }[] = [];
  const all: { indent: number; symbol: LocalSymbol }[] = [];

  lines.forEach((text, i) => {
    const def = PY_DEF.exec(text);
    const constant = def ? null : PY_CONST.exec(text);
    if (!def && !constant) return;
    const indent = def ? def[1].replace(/\t/g, "    ").length : 0;
    const name = def ? def[3] : constant![1];
    while (stack.length && stack[stack.length - 1].indent >= indent) stack.pop();
    const parent = stack[stack.length - 1]?.symbol;
    const kind = !def ? KIND.Constant : def[2] === "class" ? KIND.Class : parent?.kind === KIND.Class ? KIND.Method : KIND.Function;
    const symbol: LocalSymbol = { name, kind, line: i + 1, col: text.indexOf(name) + 1, endLine: i + 1, children: [] };
    (parent ? parent.children : root).push(symbol);
    if (def) stack.push({ indent, symbol });
    all.push({ indent, symbol });
  });

  // A block ends where the next line at the same or lower indentation starts.
  for (const { indent, symbol } of all) {
    let end = symbol.line;
    for (let j = symbol.line; j < lines.length; j++) {
      const text = lines[j];
      if (!text.trim()) continue;
      if (text.replace(/\t/g, "    ").search(/\S/) <= indent) break;
      end = j + 1;
    }
    symbol.endLine = end;
  }
  return root;
}

const ID = "[A-Za-z_$][\\w$]*";
const TS_PATTERNS: [RegExp, number][] = [
  [new RegExp(`^\\s*(?:export\\s+)?(?:default\\s+)?(?:declare\\s+)?(?:abstract\\s+)?class\\s+(${ID})`), KIND.Class],
  [new RegExp(`^\\s*(?:export\\s+)?(?:default\\s+)?(?:declare\\s+)?(?:async\\s+)?function\\s*\\*?\\s*(${ID})`), KIND.Function],
  [new RegExp(`^\\s*(?:export\\s+)?(?:declare\\s+)?interface\\s+(${ID})`), KIND.Interface],
  [new RegExp(`^\\s*(?:export\\s+)?(?:declare\\s+)?type\\s+(${ID})\\s*(?:<[^=]*>)?\\s*=`), KIND.TypeParameter],
  [new RegExp(`^\\s*(?:export\\s+)?(?:declare\\s+)?(?:const\\s+)?enum\\s+(${ID})`), KIND.Enum],
];
const TS_TOP_VAR = new RegExp(`^(?:export\\s+)?(?:const|let|var)\\s+(${ID})`);
const TS_METHOD = new RegExp(
  `^\\s+(?:(?:public|private|protected|static|readonly|async|override|get|set)\\s+)*(${ID})\\s*(?:<[^>]*>)?\\s*\\(`,
);
const NOT_METHODS = new Set(["if", "for", "while", "switch", "catch", "return", "function", "constructor"]);

function braceDelta(text: string): number {
  let delta = 0;
  for (const ch of text) {
    if (ch === "{") delta++;
    else if (ch === "}") delta--;
  }
  return delta;
}

function scriptSymbols(lines: string[]): LocalSymbol[] {
  const root: LocalSymbol[] = [];
  let depth = 0;
  let openClass: { symbol: LocalSymbol; depth: number } | null = null;
  const open: { symbol: LocalSymbol; depth: number }[] = [];

  lines.forEach((text, i) => {
    let symbol: LocalSymbol | null = null;
    for (const [pattern, kind] of TS_PATTERNS) {
      const m = pattern.exec(text);
      if (m) {
        symbol = { name: m[1], kind, line: i + 1, col: text.indexOf(m[1]) + 1, endLine: i + 1, children: [] };
        break;
      }
    }
    if (!symbol && depth === 0) {
      const m = TS_TOP_VAR.exec(text);
      if (m) {
        const kind = /=>|function\b/.test(text) ? KIND.Function : /^[A-Z0-9_]+$/.test(m[1]) ? KIND.Constant : KIND.Variable;
        symbol = { name: m[1], kind, line: i + 1, col: text.indexOf(m[1]) + 1, endLine: i + 1, children: [] };
      }
    }
    if (!symbol && openClass && depth === openClass.depth + 1) {
      const m = TS_METHOD.exec(text);
      if (m && !NOT_METHODS.has(m[1])) {
        symbol = { name: m[1], kind: KIND.Method, line: i + 1, col: text.indexOf(m[1]) + 1, endLine: i + 1, children: [] };
      }
    }

    if (symbol) {
      if (symbol.kind === KIND.Method && openClass) openClass.symbol.children.push(symbol);
      else if (depth === 0 || symbol.kind === KIND.Class) root.push(symbol);
      else symbol = null; // nested helpers inside function bodies: noise in an outline
    }
    if (symbol) {
      open.push({ symbol, depth });
      if (symbol.kind === KIND.Class) openClass = { symbol, depth };
    }

    // A declaration ends on the line its braces close -- the same line when
    // it never opened any (`type X = ...`, `const a = 1`).
    depth = Math.max(0, depth + braceDelta(text));
    for (let k = open.length - 1; k >= 0; k--) {
      const entry = open[k];
      if (depth <= entry.depth) {
        entry.symbol.endLine = i + 1;
        open.splice(k, 1);
        if (openClass && openClass.symbol === entry.symbol) openClass = null;
      }
    }
  });
  return root;
}

export function localSymbols(language: string, text: string): LocalSymbol[] {
  const lines = text.split("\n");
  if (language === "python") return pythonSymbols(lines);
  if (language === "typescript" || language === "javascript") return scriptSymbols(lines);
  return [];
}

/** In-file "definition": the declaration of `word` in this file, if any. */
export function localDefinition(language: string, text: string, word: string): LocalSymbol | null {
  const stack = [...localSymbols(language, text)];
  while (stack.length) {
    const symbol = stack.shift()!;
    if (symbol.name === word) return symbol;
    stack.push(...symbol.children);
  }
  return null;
}
