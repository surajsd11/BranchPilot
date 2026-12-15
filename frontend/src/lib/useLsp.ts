// Code navigation for the Files tab's Monaco editors: hover, go to
// definition, find references, outline. Two layers:
//
//   - the sandbox's language servers, over lib/lspSocket.ts (precise,
//     one ~300 ms round trip from India to E2B), and
//   - lib/regexOutline.ts (instant, local, works with no sandbox at all).
//
// Where "smooth" is actually won is hiding that round trip, not shaving it:
// a hover request is fired as soon as the mouse settles on a word (~60 ms),
// while Monaco is still running its own ~300 ms hover delay -- so by the time
// Monaco asks, the answer is usually already here. Holding Cmd/Ctrl does the
// same for go-to-definition. Answers are cached per model version, so the
// second hover on anything is free.
import { useEffect, useRef } from "react";
import { useMonaco } from "@monaco-editor/react";
import type { editor, IDisposable, IPosition, IRange, languages, Uri } from "monaco-editor";
import type { LspClient, LspHover, LspLocation, LspRange, LspStatus, LspSymbol } from "./lspSocket";
import { localDefinition, localSymbols, type LocalSymbol } from "./regexOutline";

type Monaco = NonNullable<ReturnType<typeof useMonaco>>;

const LANGUAGES = ["typescript", "javascript", "python"];
const HOVER_SETTLE_MS = 60;
const CACHE_LIMIT = 300;
const MAX_PEEK_MODELS = 25;
const WORD_SEPARATORS = "`~!@#$%^&*()-=+[{]}\\|;:'\",.<>/? \t";

// A DiffEditor's modified side gets `modified:///<path>` (SandboxPanel) so it
// never shares -- and on unmount disposes -- the plain editor's file model.
export const MODIFIED_SCHEME = "modified";
export const ORIGINAL_SCHEME = "original";

export function pathOfUri(uri: Uri): string | null {
  if (uri.scheme !== "file" && uri.scheme !== MODIFIED_SCHEME) return null;
  return uri.path.replace(/^\/+/, "") || null;
}

interface Ctx {
  monaco: Monaco | null;
  client: LspClient | null;
  readFile: (path: string) => Promise<string>;
  files: Set<string>;
  openFile: (path: string) => void;
  activePath: string | null;
  pendingReveal: { path: string; target: IRange | IPosition | undefined } | null;
  hovers: Map<string, Promise<LspHover | null>>;
  definitions: Map<string, Promise<LspLocation[]>>;
  symbols: Map<string, Promise<LspSymbol[]>>;
  peekModels: Map<string, Promise<void>>;
}

function remember<T>(cache: Map<string, Promise<T>>, key: string, make: () => Promise<T>): Promise<T> {
  let hit = cache.get(key);
  if (!hit) {
    hit = make();
    // A failed or cancelled request must not poison the cache.
    hit.catch(() => cache.delete(key));
    cache.set(key, hit);
    if (cache.size > CACHE_LIMIT) cache.delete(cache.keys().next().value!);
  }
  return hit;
}

function wordKey(model: editor.ITextModel, position: IPosition): string | null {
  const word = model.getWordAtPosition(position);
  if (!word) return null;
  return `${model.uri.toString()}@${model.getVersionId()}:${position.lineNumber}:${word.startColumn}`;
}

function syncModel(ctx: Ctx, model: editor.ITextModel): string | null {
  const path = pathOfUri(model.uri);
  if (path && LANGUAGES.includes(model.getLanguageId())) ctx.client?.sync(path, model.getValue());
  return path;
}

function hoverFor(ctx: Ctx, model: editor.ITextModel, position: IPosition): Promise<LspHover | null> | null {
  const key = wordKey(model, position);
  const client = ctx.client;
  if (!key || !client?.ready) return null;
  return remember(ctx.hovers, key, () => {
    const path = syncModel(ctx, model)!;
    return client.request<LspHover | null>("hover", { path, line: position.lineNumber, col: position.column });
  });
}

function definitionFor(ctx: Ctx, model: editor.ITextModel, position: IPosition): Promise<LspLocation[]> | null {
  const key = wordKey(model, position);
  const client = ctx.client;
  if (!key || !client?.ready) return null;
  return remember(ctx.definitions, key, () => {
    const path = syncModel(ctx, model)!;
    return client.request<LspLocation[]>("definition", { path, line: position.lineNumber, col: position.column }).then((r) => r ?? []);
  });
}

function toRange(r: LspRange): IRange {
  return { startLineNumber: r.startLine, startColumn: r.startCol, endLineNumber: r.endLine, endColumn: r.endCol };
}

function localRange(symbol: LocalSymbol): { range: IRange; selectionRange: IRange } {
  const selectionRange = { startLineNumber: symbol.line, startColumn: symbol.col, endLineNumber: symbol.line, endColumn: symbol.col + symbol.name.length };
  return { selectionRange, range: { startLineNumber: symbol.line, startColumn: 1, endLineNumber: symbol.endLine, endColumn: 1 } };
}

/** Monaco's peek widget can only show files it has a model for. Fetch the
 * targets' content (through the same endpoint the Files tab uses) and create
 * models for them; the plain editor reuses them if one is then opened. */
function ensurePeekModels(ctx: Ctx, paths: string[]): Promise<void> {
  const monaco = ctx.monaco;
  if (!monaco) return Promise.resolve();
  const wanted = [...new Set(paths)].slice(0, MAX_PEEK_MODELS).filter((p) => !monaco.editor.getModel(monaco.Uri.parse(p)));
  const loads = wanted.map((path) =>
    remember(ctx.peekModels, path, async () => {
      // Through the workspace's own cache: a file peeked here opens
      // instantly afterwards, instead of being fetched a second time.
      const content = await ctx.readFile(path);
      const uri = monaco.Uri.parse(path);
      if (!monaco.editor.getModel(uri)) monaco.editor.createModel(content, undefined, uri);
    }),
  );
  // Never hold a peek hostage to one slow file.
  return Promise.race([Promise.allSettled(loads).then(() => undefined), new Promise<void>((r) => setTimeout(r, 4000))]);
}

function reveal(target: editor.ICodeEditor, where: IRange | IPosition | undefined): void {
  if (!where) return;
  if ("startLineNumber" in where) {
    target.setSelection(where);
    target.revealRangeInCenterIfOutsideViewport(where);
  } else {
    target.setPosition(where);
    target.revealPositionInCenterIfOutsideViewport(where);
  }
  target.focus();
}

/** Monaco's built-in TypeScript service answers hover/definition for TS/JS
 * too -- from this one file alone, so wrongly (every import is `any`), and
 * its answers would sit next to ours. Turn those features off while the
 * Files tab is mounted. */
function silenceBuiltinTypescript(monaco: Monaco): () => void {
  const ts = (monaco as unknown as { typescript?: unknown }).typescript ?? (monaco.languages as unknown as { typescript?: unknown }).typescript;
  type Defaults = { modeConfiguration: Record<string, boolean>; setModeConfiguration: (c: Record<string, boolean>) => void };
  const all = ts as { typescriptDefaults?: Defaults; javascriptDefaults?: Defaults } | undefined;
  const restores: (() => void)[] = [];
  for (const defaults of [all?.typescriptDefaults, all?.javascriptDefaults]) {
    if (!defaults?.setModeConfiguration) continue;
    const previous = { ...defaults.modeConfiguration };
    defaults.setModeConfiguration({ ...previous, hovers: false, definitions: false, references: false, documentSymbols: false });
    restores.push(() => defaults.setModeConfiguration(previous));
  }
  return () => restores.forEach((restore) => restore());
}

function registerProviders(monaco: Monaco, ctx: Ctx): IDisposable[] {
  const toLocation = (model: editor.ITextModel, loc: LspLocation): languages.Location => ({
    // Same file: answer in the model being looked at (it may be a diff's
    // modified side), so Monaco jumps in place instead of "opening" it.
    uri: loc.path === pathOfUri(model.uri) ? model.uri : monaco.Uri.parse(loc.path),
    range: toRange(loc.range),
  });
  const usable = (model: editor.ITextModel, locations: LspLocation[]) =>
    locations.filter((loc) => loc.path === pathOfUri(model.uri) || ctx.files.has(loc.path));

  const toDocumentSymbol = (s: LspSymbol): languages.DocumentSymbol => ({
    name: s.name,
    detail: s.detail,
    kind: (s.kind - 1) as languages.SymbolKind, // LSP SymbolKind is 1-based, Monaco's 0-based
    tags: [],
    range: toRange(s.range),
    selectionRange: toRange(s.selectionRange),
    children: s.children.map(toDocumentSymbol),
  });
  const toLocalDocumentSymbol = (s: LocalSymbol): languages.DocumentSymbol => ({
    name: s.name,
    detail: "",
    kind: (s.kind - 1) as languages.SymbolKind,
    tags: [],
    ...localRange(s),
    children: s.children.map(toLocalDocumentSymbol),
  });

  return LANGUAGES.flatMap((language) => [
    monaco.languages.registerHoverProvider(language, {
      provideHover: async (model, position) => {
        try {
          const hover = await hoverFor(ctx, model, position);
          if (!hover?.markdown) return null;
          return { contents: [{ value: hover.markdown }], range: hover.range ? toRange(hover.range) : undefined };
        } catch {
          return null;
        }
      },
    }),

    monaco.languages.registerDefinitionProvider(language, {
      provideDefinition: async (model, position) => {
        const word = model.getWordAtPosition(position);
        if (!word) return null;
        try {
          const found = usable(model, (await definitionFor(ctx, model, position)) ?? []);
          if (found.length) {
            void ensurePeekModels(ctx, found.map((l) => l.path).filter((p) => p !== pathOfUri(model.uri)));
            return found.map((loc) => toLocation(model, loc));
          }
        } catch {
          // fall through to the local answer
        }
        const symbol = localDefinition(model.getLanguageId(), model.getValue(), word.word);
        return symbol ? { uri: model.uri, range: localRange(symbol).selectionRange } : null;
      },
    }),

    monaco.languages.registerReferenceProvider(language, {
      provideReferences: async (model, position) => {
        const word = model.getWordAtPosition(position);
        const path = pathOfUri(model.uri);
        if (!word || !path) return null;
        const client = ctx.client;
        if (client?.ready) {
          try {
            syncModel(ctx, model);
            const found = usable(model, (await client.request<LspLocation[]>("references", { path, line: position.lineNumber, col: position.column })) ?? []);
            await ensurePeekModels(ctx, found.map((l) => l.path).filter((p) => p !== path));
            return found
              .filter((loc) => loc.path === path || monaco.editor.getModel(monaco.Uri.parse(loc.path)))
              .map((loc) => toLocation(model, loc));
          } catch {
            // fall through
          }
        }
        // Local: every whole-word occurrence in this file.
        return model
          .findMatches(word.word, false, false, true, WORD_SEPARATORS, false)
          .map((match) => ({ uri: model.uri, range: match.range }));
      },
    }),

    monaco.languages.registerDocumentSymbolProvider(language, {
      displayName: "smudgee",
      provideDocumentSymbols: async (model) => {
        const path = pathOfUri(model.uri);
        const client = ctx.client;
        if (path && client?.ready) {
          try {
            const key = `${model.uri.toString()}@${model.getVersionId()}`;
            const symbols = await remember(ctx.symbols, key, () => {
              syncModel(ctx, model);
              return client.request<LspSymbol[]>("symbols", { path }).then((r) => r ?? []);
            });
            if (symbols.length) return symbols.map(toDocumentSymbol);
          } catch {
            // fall through
          }
        }
        return localSymbols(model.getLanguageId(), model.getValue()).map(toLocalDocumentSymbol);
      },
    }),
  ]);
}

export function useLsp({
  client,
  status,
  readFile,
  files,
  openFile,
  editorInstance,
  activePath,
  activeContent,
}: {
  client: LspClient | null;
  status: LspStatus;
  readFile: (path: string) => Promise<string>;
  files: string[];
  openFile: (path: string) => void;
  editorInstance: editor.ICodeEditor | null;
  activePath: string | null;
  activeContent: string | null;
}): void {
  const monaco = useMonaco();

  const ctxRef = useRef<Ctx>({
    monaco: null,
    client: null,
    readFile,
    files: new Set(),
    openFile,
    activePath,
    pendingReveal: null,
    hovers: new Map(),
    definitions: new Map(),
    symbols: new Map(),
    peekModels: new Map(),
  });
  const ctx = ctxRef.current;
  ctx.monaco = monaco;
  ctx.client = client;
  ctx.readFile = readFile;
  ctx.files = new Set(files);
  ctx.openFile = openFile;
  ctx.activePath = activePath;

  // Answers belong to one connection's bridge; a new client starts clean.
  useEffect(() => {
    ctx.hovers.clear();
    ctx.definitions.clear();
    ctx.symbols.clear();
  }, [client, ctx]);

  // A reconnected socket may be a restarted bridge: cached answers from the
  // old one are fine, but the new one has to be told what each editor shows.
  useEffect(() => {
    if (status.phase !== "ready" || !editorInstance) return;
    const model = editorInstance.getModel();
    if (model) syncModel(ctx, model);
  }, [status.phase, editorInstance, ctx]);

  // Providers and the cross-file opener, once per Monaco instance.
  useEffect(() => {
    if (!monaco) return;
    const restoreBuiltin = silenceBuiltinTypescript(monaco);
    const disposables = registerProviders(monaco, ctx);
    disposables.push(
      monaco.editor.registerEditorOpener({
        openCodeEditor: (source, resource, selectionOrPosition) => {
          const path = pathOfUri(resource);
          if (!path) return false;
          if (path === ctx.activePath) {
            reveal(source, selectionOrPosition);
            return true;
          }
          if (!ctx.files.has(path)) return false;
          ctx.pendingReveal = { path, target: selectionOrPosition };
          ctx.openFile(path);
          return true;
        },
      }),
    );
    return () => {
      disposables.forEach((d) => d.dispose());
      restoreBuiltin();
    };
  }, [monaco, ctx]);

  // Per editor instance: finish a pending cross-file jump, keep the bridge in
  // sync with what is shown, and the two speculative prefetches.
  useEffect(() => {
    if (!monaco || !editorInstance) return;
    const target = editorInstance;
    const finishReveal = () => {
      const model = target.getModel();
      const pending = ctx.pendingReveal;
      if (model && pending && pathOfUri(model.uri) === pending.path) {
        ctx.pendingReveal = null;
        // After the editor has laid the new model out.
        requestAnimationFrame(() => reveal(target, pending.target));
      }
    };
    finishReveal();
    // Opening a file is activity too (and wakes a sleeping client).
    ctx.client?.touch();

    let syncTimer: ReturnType<typeof setTimeout> | undefined;
    let hoverTimer: ReturnType<typeof setTimeout> | undefined;
    let lastMouse: IPosition | null = null;
    const syncSoon = () => {
      clearTimeout(syncTimer);
      syncTimer = setTimeout(() => {
        const model = target.getModel();
        if (model) syncModel(ctx, model);
      }, 250);
    };
    syncSoon();

    const subscriptions = [
      target.onDidChangeModel(() => {
        finishReveal();
        syncSoon();
      }),
      target.onDidChangeModelContent(syncSoon),
      target.onMouseMove((e) => {
        ctx.client?.touch();
        if (e.target.type !== monaco.editor.MouseTargetType.CONTENT_TEXT || !e.target.position) return;
        const position = e.target.position;
        lastMouse = position;
        clearTimeout(hoverTimer);
        hoverTimer = setTimeout(() => {
          const model = target.getModel();
          if (model && LANGUAGES.includes(model.getLanguageId())) hoverFor(ctx, model, position)?.catch(() => {});
        }, HOVER_SETTLE_MS);
      }),
      target.onKeyDown((e) => {
        if (e.keyCode !== monaco.KeyCode.Ctrl && e.keyCode !== monaco.KeyCode.Meta) return;
        const model = target.getModel();
        if (model && lastMouse && LANGUAGES.includes(model.getLanguageId())) definitionFor(ctx, model, lastMouse)?.catch(() => {});
      }),
    ];
    return () => {
      clearTimeout(syncTimer);
      clearTimeout(hoverTimer);
      subscriptions.forEach((s) => s.dispose());
    };
  }, [monaco, editorInstance, ctx]);

  // A model this hook created for a peek can outlive an agent edit to that
  // file; when the file is then opened, make the model match what the Files
  // tab fetched.
  useEffect(() => {
    if (!monaco || !activePath || activeContent === null) return;
    const model = monaco.editor.getModel(monaco.Uri.parse(activePath));
    if (model && model.getValue() !== activeContent) model.setValue(activeContent);
  }, [monaco, activePath, activeContent]);
}
