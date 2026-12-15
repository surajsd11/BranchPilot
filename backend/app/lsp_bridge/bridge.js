'use strict';
/*
 * LSP bridge -- runs INSIDE a session's E2B sandbox, as the unprivileged
 * `lsp` user, next to the checked-out repo (the px0 model: the daemon lives
 * with the code, the browser talks to it directly).
 *
 *   browser ==wss (E2B port proxy)==> this bridge ==stdio JSON-RPC==> language servers
 *
 * Backend is deliberately not in that path: it only installs/starts this
 * process (setup.sh) and mints the one-time token a browser needs to open a
 * connection. See backend/app/services/lsp_service.py.
 *
 * The browser does NOT speak LSP to us. It speaks a small fixed protocol --
 * code navigation (sync, close, hover, definition, references, symbols,
 * cancel) and read-only workspace reads (files, changed, read, original,
 * diff) -- and this bridge is the only LSP client. That is the security boundary: a language
 * server's config, plugins and `workspace/executeCommand` are all routes to
 * running code, and none of them is reachable from a socket -- there is no
 * message a browser can send that becomes one. Positions arrive and leave
 * 1-based (Monaco's convention) and paths repo-relative; every LSP detail
 * (0-based positions, file:// URIs, Location vs LocationLink, MarkedString vs
 * MarkupContent) is resolved here, once.
 *
 * Usage: node bridge.js /home/lsp/bridge.json
 * The config file (0600, owned by lsp) carries the per-sandbox secret, so it
 * never appears in argv or the environment of anything else.
 */

const crypto = require('crypto');
const fs = require('fs');
const http = require('http');
const os = require('os');
const path = require('path');
const { execFile, spawn } = require('child_process');
const { pathToFileURL, fileURLToPath } = require('url');
const { EventEmitter } = require('events');

const PROTOCOL = 'cloudagent-lsp.v1';
const MAX_HEADER_BYTES = 8 * 1024;
const MAX_DOC_BYTES = 2 * 1024 * 1024;
const MAX_CONNECTIONS = 8;
const MAX_PENDING_PER_CONNECTION = 64;
const REQUEST_TIMEOUT_MS = 15_000;
const INIT_TIMEOUT_MS = 90_000;
const MAX_LOCATIONS = 1000;
const LSP_OPS = new Set(['hover', 'definition', 'references', 'symbols']);
const WORKSPACE_OPS = new Set(['files', 'changed', 'read', 'original', 'diff']);

// ---------------------------------------------------------------------------
// Pure helpers (exported for tests)
// ---------------------------------------------------------------------------

/** Content-Length framed JSON-RPC over a byte stream. Resyncs past a
 * malformed header instead of stopping: a parser that wedges on one bad
 * frame silently kills every later response. */
class FrameParser {
  constructor(onMessage) {
    this.buf = Buffer.alloc(0);
    this.onMessage = onMessage;
  }

  push(chunk) {
    this.buf = this.buf.length ? Buffer.concat([this.buf, chunk]) : chunk;
    for (;;) {
      const sep = this.buf.indexOf('\r\n\r\n');
      if (sep < 0) {
        if (this.buf.length > MAX_HEADER_BYTES && this.buf.indexOf('Content-Length') < 0) this.buf = Buffer.alloc(0);
        return;
      }
      const header = this.buf.subarray(0, sep).toString('ascii');
      const match = /Content-Length:\s*(\d+)/i.exec(header);
      if (!match) {
        this.buf = this.buf.subarray(sep + 4);
        continue;
      }
      const start = sep + 4;
      const length = Number(match[1]);
      if (this.buf.length < start + length) return;
      const body = this.buf.subarray(start, start + length);
      this.buf = this.buf.subarray(start + length);
      let message;
      try {
        message = JSON.parse(body.toString('utf8'));
      } catch {
        continue;
      }
      this.onMessage(message);
    }
  }
}

function frame(message) {
  const body = Buffer.from(JSON.stringify(message), 'utf8');
  return Buffer.concat([Buffer.from(`Content-Length: ${body.length}\r\n\r\n`, 'ascii'), body]);
}

/** Verifies a backend-minted token: `b64url(payload).b64url(hmac)`.
 * Must stay byte-compatible with lsp_service.mint_token. `seen` makes each
 * token single-use; entries are pruned once they would have expired anyway. */
function verifyToken(token, { secret, sandboxId, now = Date.now() / 1000, seen = null }) {
  if (typeof token !== 'string' || token.length > 2048) return null;
  const dot = token.indexOf('.');
  if (dot <= 0) return null;
  const body = token.slice(0, dot);
  const expected = crypto.createHmac('sha256', secret).update(body).digest();
  const given = Buffer.from(token.slice(dot + 1), 'base64url');
  if (given.length !== expected.length || !crypto.timingSafeEqual(given, expected)) return null;
  let payload;
  try {
    payload = JSON.parse(Buffer.from(body, 'base64url').toString('utf8'));
  } catch {
    return null;
  }
  if (!payload || payload.v !== 1 || payload.sbx !== sandboxId) return null;
  if (typeof payload.exp !== 'number' || payload.exp < now) return null;
  if (typeof payload.n !== 'string' || !payload.n) return null;
  if (seen) {
    for (const [nonce, exp] of seen) if (exp < now) seen.delete(nonce);
    if (seen.has(payload.n)) return null;
    seen.set(payload.n, payload.exp);
  }
  return payload;
}

/** A repo-relative path from the browser -> an absolute path inside the
 * repo, or null. Lexical check here; `realInside` re-checks after symlinks. */
function resolveRepoPath(root, rel) {
  if (typeof rel !== 'string' || !rel || rel.length > 1024 || rel.includes('\0')) return null;
  if (path.isAbsolute(rel) || rel.startsWith('~')) return null;
  const abs = path.resolve(root, rel);
  return abs.startsWith(root + path.sep) ? abs : null;
}

function realInside(root, abs) {
  try {
    const real = fs.realpathSync(abs);
    return real.startsWith(root + path.sep) ? real : null;
  } catch {
    return null;
  }
}

function toRange(r) {
  return {
    startLine: r.start.line + 1,
    startCol: r.start.character + 1,
    endLine: r.end.line + 1,
    endCol: r.end.character + 1,
  };
}

function uriToRel(root, uri) {
  if (typeof uri !== 'string' || !uri.startsWith('file://')) return null;
  let abs;
  try {
    abs = fileURLToPath(uri);
  } catch {
    return null;
  }
  return abs.startsWith(root + path.sep) ? path.relative(root, abs).split(path.sep).join('/') : null;
}

/** Location | Location[] | LocationLink[] -> [{path, range}] inside the repo.
 * Anything outside it (typeshed, lib.d.ts, site-packages) is dropped: the
 * Files tab cannot open it, so offering a jump there would be a dead link. */
function normalizeLocations(root, result) {
  if (!result) return [];
  const items = Array.isArray(result) ? result : [result];
  const out = [];
  for (const item of items) {
    if (out.length >= MAX_LOCATIONS) break;
    const uri = item.targetUri ?? item.uri;
    const range = item.targetSelectionRange ?? item.range;
    const rel = uriToRel(root, uri);
    if (rel && range) out.push({ path: rel, range: toRange(range) });
  }
  return out;
}

function hoverToMarkdown(contents) {
  if (!contents) return '';
  if (typeof contents === 'string') return contents;
  if (Array.isArray(contents)) return contents.map(hoverToMarkdown).filter(Boolean).join('\n\n---\n\n');
  if (typeof contents.kind === 'string') return contents.value ?? '';
  if (typeof contents.language === 'string') return '```' + contents.language + '\n' + contents.value + '\n```';
  return '';
}

function normalizeSymbols(result) {
  if (!Array.isArray(result)) return [];
  return result.map((s) =>
    s.location
      ? { name: s.name, detail: s.containerName ?? '', kind: s.kind, range: toRange(s.location.range), selectionRange: toRange(s.location.range), children: [] }
      : {
          name: s.name,
          detail: s.detail ?? '',
          kind: s.kind,
          range: toRange(s.range),
          selectionRange: toRange(s.selectionRange ?? s.range),
          children: normalizeSymbols(s.children ?? []),
        },
  );
}

/** `git status --porcelain -z` -> paths that differ from HEAD. A rename
 * entry carries its old path as an extra NUL-separated field; the new path
 * is the one the Files tab shows. */
function parsePorcelain(stdout) {
  const fields = stdout.split('\0');
  const paths = [];
  for (let i = 0; i < fields.length; i++) {
    const entry = fields[i];
    if (entry.length < 4) continue;
    const code = entry.slice(0, 2);
    paths.push(entry.slice(3));
    if (code[0] === 'R' || code[0] === 'C') i++; // skip the rename source
  }
  return paths;
}

// ---------------------------------------------------------------------------
// Language servers
// ---------------------------------------------------------------------------

const TS_LANGUAGE_IDS = { '.ts': 'typescript', '.mts': 'typescript', '.cts': 'typescript', '.tsx': 'typescriptreact', '.js': 'javascript', '.mjs': 'javascript', '.cjs': 'javascript', '.jsx': 'javascriptreact' };

function languageSpecs(cfg) {
  const bin = (name) => path.join(cfg.serverDir, 'node_modules', '.bin', name);
  return {
    typescript: {
      extensions: Object.keys(TS_LANGUAGE_IDS),
      languageIdFor: (ext) => TS_LANGUAGE_IDS[ext],
      command: bin('typescript-language-server'),
      args: ['--stdio'],
      initializationOptions: {
        // Falls back to our copy only when the repo has no TypeScript of its own.
        // One tsserver, not the default syntax+semantic pair: measured on a
        // 473 MB sandbox, the pair plus the typings installer took ~380 MB
        // and left 6 MB free for the agent's own work.
        tsserver: { fallbackPath: path.join(cfg.serverDir, 'node_modules', 'typescript', 'lib'), useSyntaxServer: 'never' },
        // Typings acquisition downloads @types packages in the background:
        // network, disk and memory, for a read-only viewer that never needs it.
        disableAutomaticTypingAcquisition: true,
        maxTsServerMemory: cfg.tsServerMemoryMb,
      },
    },
    python: {
      extensions: ['.py', '.pyi'],
      languageIdFor: () => 'python',
      command: bin('pyright-langserver'),
      args: ['--stdio'],
      initializationOptions: {},
    },
  };
}

class LanguageServer extends EventEmitter {
  constructor(name, spec, cfg) {
    super();
    this.name = name;
    this.spec = spec;
    this.cfg = cfg;
    this.state = 'stopped';
    this.detail = '';
    this.proc = null;
    this.pending = new Map();
    this.nextId = 1;
    this.docs = new Map(); // rel -> {version, text, source, mtimeMs}
    this.progress = new Set();
    this.lastUsed = Date.now();
    this.startPromise = null;
    this.crashes = [];
  }

  get status() {
    const state = this.state === 'ready' && this.progress.size > 0 ? 'indexing' : this.state;
    return { state, detail: this.detail };
  }

  setState(state, detail = '') {
    this.state = state;
    this.detail = detail;
    this.emit('status');
  }

  ensureStarted() {
    this.lastUsed = Date.now();
    if (this.state === 'ready') return Promise.resolve();
    if (!this.startPromise) {
      this.startPromise = this.start().finally(() => {
        this.startPromise = null;
      });
    }
    return this.startPromise;
  }

  async start() {
    const now = Date.now();
    this.crashes = this.crashes.filter((t) => now - t < 5 * 60_000);
    if (this.crashes.length >= 3) {
      this.setState('failed', 'crashed repeatedly; will retry later');
      throw new Error('language server crashed repeatedly');
    }
    this.setState('starting');
    const env = {
      PATH: process.env.PATH,
      HOME: process.env.HOME,
      NODE_OPTIONS: `--max-old-space-size=${this.cfg.nodeHeapMb}`,
    };
    const proc = spawn(this.spec.command, this.spec.args, { cwd: this.cfg.root, env, stdio: ['pipe', 'pipe', 'pipe'] });
    this.proc = proc;
    const parser = new FrameParser((msg) => this.onMessage(msg));
    proc.stdout.on('data', (chunk) => parser.push(chunk));
    proc.stderr.on('data', (chunk) => {
      this.lastStderr = (this.lastStderr ?? '') + chunk.toString('utf8');
      if (this.lastStderr.length > 4000) this.lastStderr = this.lastStderr.slice(-4000);
    });
    proc.stdin.on('error', () => {});
    proc.on('exit', (code, signal) => {
      if (this.proc !== proc) return;
      this.proc = null;
      this.docs.clear();
      this.progress.clear();
      for (const { reject, timer } of this.pending.values()) {
        clearTimeout(timer);
        reject(new Error('language server exited'));
      }
      this.pending.clear();
      if (this.stopping) {
        this.stopping = false;
        this.setState('stopped');
      } else {
        this.crashes.push(Date.now());
        this.setState('stopped', `exited (${signal ?? code})`);
      }
    });

    const rootUri = pathToFileURL(this.cfg.root).href;
    try {
      await this.request(
        'initialize',
        {
          processId: process.pid,
          rootUri,
          rootPath: this.cfg.root,
          workspaceFolders: [{ uri: rootUri, name: path.basename(this.cfg.root) }],
          initializationOptions: this.spec.initializationOptions,
          capabilities: {
            general: { positionEncodings: ['utf-16'] },
            window: { workDoneProgress: true },
            workspace: { configuration: true, workspaceFolders: true },
            textDocument: {
              synchronization: { dynamicRegistration: false, didSave: false },
              hover: { contentFormat: ['markdown', 'plaintext'] },
              definition: { linkSupport: true },
              references: {},
              documentSymbol: { hierarchicalDocumentSymbolSupport: true },
            },
          },
        },
        INIT_TIMEOUT_MS,
      ).promise;
    } catch (err) {
      this.kill();
      this.setState('failed', String(err.message || err));
      throw err;
    }
    this.notify('initialized', {});
    this.setState('ready');
  }

  request(method, params, timeoutMs = REQUEST_TIMEOUT_MS) {
    const id = this.nextId++;
    const promise = new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        this.notify('$/cancelRequest', { id });
        reject(new Error('timeout'));
      }, timeoutMs);
      this.pending.set(id, { resolve, reject, timer });
    });
    this.write({ jsonrpc: '2.0', id, method, params });
    return { id, promise };
  }

  cancel(id) {
    const entry = this.pending.get(id);
    if (!entry) return;
    clearTimeout(entry.timer);
    this.pending.delete(id);
    entry.reject(new Error('cancelled'));
    this.notify('$/cancelRequest', { id });
  }

  notify(method, params) {
    this.write({ jsonrpc: '2.0', method, params });
  }

  write(message) {
    if (this.proc && this.proc.stdin.writable) this.proc.stdin.write(frame(message));
  }

  onMessage(msg) {
    if (msg.id !== undefined && msg.method === undefined) {
      const entry = this.pending.get(msg.id);
      if (!entry) return;
      clearTimeout(entry.timer);
      this.pending.delete(msg.id);
      if (msg.error) entry.reject(new Error(msg.error.message || 'language server error'));
      else entry.resolve(msg.result ?? null);
      return;
    }
    if (msg.id !== undefined) {
      this.write({ jsonrpc: '2.0', id: msg.id, ...this.answerServerRequest(msg) });
      return;
    }
    if (msg.method === '$/progress' && msg.params) {
      const kind = msg.params.value && msg.params.value.kind;
      if (kind === 'begin') this.progress.add(msg.params.token);
      else if (kind === 'end') this.progress.delete(msg.params.token);
      else return;
      this.emit('status');
    }
  }

  /** The server asking us something. We answer the handful a server needs
   * to work and refuse the rest -- including anything that would apply an
   * edit or show UI. */
  answerServerRequest(msg) {
    switch (msg.method) {
      case 'workspace/configuration':
        return { result: (msg.params?.items ?? []).map((item) => this.configFor(item.section)) };
      case 'workspace/workspaceFolders': {
        const uri = pathToFileURL(this.cfg.root).href;
        return { result: [{ uri, name: path.basename(this.cfg.root) }] };
      }
      case 'client/registerCapability':
      case 'client/unregisterCapability':
      case 'window/workDoneProgress/create':
        return { result: null };
      default:
        return { error: { code: -32601, message: 'not supported by this client' } };
    }
  }

  configFor(section) {
    if (section === 'python') {
      const venvPython = path.join(this.cfg.root, '.venv', 'bin', 'python');
      return fs.existsSync(venvPython) ? { pythonPath: venvPython } : {};
    }
    if (section === 'python.analysis') {
      return { diagnosticMode: 'openFilesOnly', autoSearchPaths: true, useLibraryCodeForTypes: true, typeCheckingMode: 'off' };
    }
    return null;
  }

  /** Make the server see `text` for `rel`. Full-text sync: the browser's
   * models are read-only, so a whole-document replace is both simplest and
   * exactly right. */
  syncDoc(rel, text, source, mtimeMs = 0) {
    const uri = pathToFileURL(path.join(this.cfg.root, rel)).href;
    const doc = this.docs.get(rel);
    if (!doc) {
      const languageId = this.spec.languageIdFor(path.extname(rel).toLowerCase());
      this.notify('textDocument/didOpen', { textDocument: { uri, languageId, version: 1, text } });
      this.docs.set(rel, { version: 1, text, source, mtimeMs });
      return;
    }
    doc.source = source;
    doc.mtimeMs = mtimeMs;
    if (doc.text === text) return;
    doc.version += 1;
    doc.text = text;
    this.notify('textDocument/didChange', { textDocument: { uri, version: doc.version }, contentChanges: [{ text }] });
  }

  closeDoc(rel) {
    if (!this.docs.has(rel)) return;
    this.docs.delete(rel);
    this.notify('textDocument/didClose', { textDocument: { uri: pathToFileURL(path.join(this.cfg.root, rel)).href } });
  }

  async stop() {
    if (!this.proc) return;
    this.stopping = true;
    const proc = this.proc;
    try {
      await Promise.race([this.request('shutdown', null, 2000).promise, new Promise((r) => setTimeout(r, 2000))]);
      this.notify('exit', null);
    } catch {
      // fall through to the kill below
    }
    setTimeout(() => {
      if (this.proc === proc) this.kill();
    }, 1000);
  }

  kill() {
    if (this.proc) {
      try {
        this.proc.kill('SIGKILL');
      } catch {
        // already gone
      }
    }
  }
}

// ---------------------------------------------------------------------------
// The bridge
// ---------------------------------------------------------------------------

class Bridge extends EventEmitter {
  constructor(cfg) {
    super();
    this.cfg = cfg;
    const specs = languageSpecs(cfg);
    this.servers = {};
    for (const [name, spec] of Object.entries(specs)) {
      const server = new LanguageServer(name, spec, cfg);
      server.on('status', () => this.emit('status'));
      this.servers[name] = server;
    }
    this.extToServer = {};
    for (const server of Object.values(this.servers)) for (const ext of server.spec.extensions) this.extToServer[ext] = server;
  }

  serverFor(rel) {
    return this.extToServer[path.extname(rel).toLowerCase()] ?? null;
  }

  statusPayload() {
    const servers = {};
    for (const [name, server] of Object.entries(this.servers)) servers[name] = server.status;
    return { op: 'status', servers };
  }

  /** Start `server`, first stopping the least recently used other one if
   * the box cannot hold both (a 512 MB sandbox holds one comfortably). */
  async acquire(server) {
    if (server.state !== 'ready') {
      const running = Object.values(this.servers).filter((s) => s !== server && s.proc);
      if (running.length >= this.cfg.maxServers) {
        running.sort((a, b) => a.lastUsed - b.lastUsed);
        await running[0].stop();
      }
    }
    await server.ensureStarted();
  }

  /** Before a request: make sure the server has *some* text for the file.
   * Files the browser synced are trusted as-is (that is the text the user
   * sees); files read from disk are re-read when their mtime moves, so an
   * agent edit to an unopened file is never answered from stale text. */
  async ensureDoc(server, rel) {
    const abs = resolveRepoPath(this.cfg.root, rel);
    const real = abs && realInside(this.cfg.root, abs);
    if (!real) throw new Error('path outside the repository');
    const doc = server.docs.get(rel);
    if (doc && doc.source === 'client') return;
    const stat = fs.statSync(real);
    if (doc && doc.mtimeMs === stat.mtimeMs) return;
    if (stat.size > MAX_DOC_BYTES) throw new Error('file too large');
    server.syncDoc(rel, fs.readFileSync(real, 'utf8'), 'disk', stat.mtimeMs);
  }

  async handleRequest(op, msg, track) {
    const server = this.serverFor(msg.path ?? '');
    if (!server) return { unsupported: true };
    await this.acquire(server);
    await this.ensureDoc(server, msg.path);
    const uri = pathToFileURL(path.join(this.cfg.root, msg.path)).href;
    const position = { line: (msg.line | 0) - 1, character: (msg.col | 0) - 1 };
    const run = (method, params) => {
      const req = server.request(method, params);
      track(server, req.id);
      return req.promise;
    };
    switch (op) {
      case 'hover': {
        const result = await run('textDocument/hover', { textDocument: { uri }, position });
        if (!result) return null;
        return { markdown: hoverToMarkdown(result.contents), range: result.range ? toRange(result.range) : null };
      }
      case 'definition':
        return normalizeLocations(this.cfg.root, await run('textDocument/definition', { textDocument: { uri }, position }));
      case 'references':
        return normalizeLocations(
          this.cfg.root,
          await run('textDocument/references', { textDocument: { uri }, position, context: { includeDeclaration: true } }),
        );
      case 'symbols':
        return normalizeSymbols(await run('textDocument/documentSymbol', { textDocument: { uri } }));
      default:
        throw new Error('unknown operation');
    }
  }

  async handleSync(msg) {
    const server = this.serverFor(msg.path ?? '');
    if (!server || typeof msg.text !== 'string' || Buffer.byteLength(msg.text) > MAX_DOC_BYTES) return;
    const abs = resolveRepoPath(this.cfg.root, msg.path);
    if (!abs) return;
    await this.acquire(server);
    server.syncDoc(msg.path, msg.text, 'client');
  }

  // -- workspace reads -------------------------------------------------------
  // What the Files tab shows, read straight from the checkout. The same data
  // backend serves by proxying to agent_loop, minus three hops -- and it
  // works while the session waits on the user, when agent_loop holds no
  // lease to serve it from.

  git(args, maxBuffer = 32 * 1024 * 1024) {
    // safe.directory: the repo belongs to the sandbox user, we run as `lsp`,
    // and git refuses repos owned by someone else without it. setup.sh also
    // adds it to lsp's global config for gits that ignore it on the CLI.
    // --no-optional-locks: never write .git/index as a side effect.
    const argv = ['-c', `safe.directory=${this.cfg.root}`, '--no-optional-locks', ...args];
    return new Promise((resolve, reject) => {
      execFile('git', argv, { cwd: this.cfg.root, maxBuffer, timeout: 15_000, encoding: 'utf8' }, (err, stdout) =>
        err ? reject(err) : resolve(stdout),
      );
    });
  }

  async handleWorkspace(op, msg) {
    if (op === 'files') {
      const out = await this.git(['ls-files', '--cached', '--others', '--exclude-standard', '-z']);
      return out.split('\0').filter(Boolean);
    }
    if (op === 'changed') return parsePorcelain(await this.git(['status', '--porcelain=v1', '-z', '--untracked-files=all']));
    const abs = resolveRepoPath(this.cfg.root, msg.path);
    if (!abs) throw new Error('path outside the repository');
    const rel = path.relative(this.cfg.root, abs).split(path.sep).join('/');
    if (op === 'read') {
      const real = realInside(this.cfg.root, abs);
      if (!real) throw new Error('not found');
      if (fs.statSync(real).size > MAX_DOC_BYTES) throw new Error('file too large');
      return fs.readFileSync(real, 'utf8');
    }
    if (op === 'original') {
      // Empty for a file HEAD does not have (created since the last
      // commit), matching agent_loop's file_content_at_ref.
      return this.git(['show', `HEAD:${rel}`], MAX_DOC_BYTES * 2).catch(() => '');
    }
    if (op === 'diff') return this.git(['diff', '--', rel]);
    throw new Error('unknown operation');
  }

  /** Start the servers this repo needs before anyone asks, so the first
   * hover does not pay a server's start-up and project load (2-3 s measured
   * on a 1 GB sandbox). Only when every needed server fits at once: on a
   * small box warming one would just get evicted by the other, so there it
   * stays lazy. Runs once per bridge, on the first connection. */
  async prewarm() {
    if (this.prewarmed) return;
    this.prewarmed = true;
    let paths;
    try {
      paths = await this.handleWorkspace('files', {});
    } catch {
      return;
    }
    // One file per language to warm with -- a changed one if there is one,
    // since that is what the user is about to review.
    let changed = [];
    try {
      changed = await this.handleWorkspace('changed', {});
    } catch {
      // fine: fall back to any file of that language
    }
    const warmWith = new Map();
    for (const p of [...changed, ...paths]) {
      const server = this.serverFor(p);
      if (server && !warmWith.has(server)) warmWith.set(server, p);
    }
    if (warmWith.size === 0 || warmWith.size > this.cfg.maxServers) return;
    // Starting a server is not the slow part; its first look at the project
    // is (tsserver loads the whole tsconfig project, pyright resolves
    // imports). Opening a file and asking for its symbols makes that happen
    // now, while the user is still picking a file, instead of on first hover.
    await Promise.allSettled(
      [...warmWith].map(async ([server, file]) => {
        await server.ensureStarted();
        await this.ensureDoc(server, file);
        const uri = pathToFileURL(path.join(this.cfg.root, file)).href;
        await server.request('textDocument/documentSymbol', { textDocument: { uri } }, 60_000).promise;
      }),
    );
  }

  /** Language servers nobody has asked anything for a while give their
   * memory back; the bridge itself exits once there is nothing to serve. */
  sweepIdle(connections) {
    const now = Date.now();
    for (const server of Object.values(this.servers)) {
      if (server.proc && now - server.lastUsed > this.cfg.serverIdleMs) server.stop();
    }
    const anyRunning = Object.values(this.servers).some((s) => s.proc);
    if (connections === 0 && !anyRunning) {
      this.idleSince ??= now;
      if (now - this.idleSince > this.cfg.bridgeIdleMs) process.exit(0);
    } else {
      this.idleSince = null;
    }
  }
}

// ---------------------------------------------------------------------------
// Network: /healthz over HTTP, the protocol over WebSocket
// ---------------------------------------------------------------------------

function loadConfig(file) {
  const raw = JSON.parse(fs.readFileSync(file, 'utf8'));
  const memTotal = os.totalmem();
  // Sized to the box. `base` is 512 MB (one server at a time); the
  // cloudagent-sandbox template is 1 GB (infra/e2b/build_template.py), which
  // holds the Python and TypeScript servers together -- measured ~100 MB and
  // ~205 MB -- with room left for the agent's own builds and tests.
  const tier = memTotal >= 1.5e9 ? 'large' : memTotal >= 0.9e9 ? 'medium' : 'small';
  const heapMb = { large: 768, medium: 448, small: 320 }[tier];
  const root = fs.realpathSync(raw.root);
  return {
    secret: raw.secret,
    sandboxId: raw.sandboxId,
    origins: new Set(raw.origins),
    root,
    port: raw.port ?? 7801,
    version: raw.version ?? 'dev',
    serverDir: raw.serverDir ?? '/opt/cloudagent-lsp',
    maxServers: raw.maxServers ?? (tier === 'small' ? 1 : 2),
    nodeHeapMb: raw.nodeHeapMb ?? heapMb,
    tsServerMemoryMb: raw.tsServerMemoryMb ?? heapMb,
    serverIdleMs: raw.serverIdleMs ?? 10 * 60_000,
    bridgeIdleMs: raw.bridgeIdleMs ?? 30 * 60_000,
  };
}

function offeredProtocols(req) {
  return String(req.headers['sec-websocket-protocol'] ?? '')
    .split(',')
    .map((s) => s.trim())
    .filter(Boolean);
}

function main() {
  const cfg = loadConfig(process.argv[2]);
  const { WebSocketServer } = require(path.join(cfg.serverDir, 'node_modules', 'ws'));
  const bridge = new Bridge(cfg);
  const seenNonces = new Map();
  const connections = new Set();

  const httpServer = http.createServer((req, res) => {
    if (req.method === 'GET' && req.url === '/healthz') {
      const servers = {};
      for (const [name, server] of Object.entries(bridge.servers)) servers[name] = server.status.state;
      res.writeHead(200, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' });
      res.end(JSON.stringify({ ok: true, version: cfg.version, servers, connections: connections.size }));
      return;
    }
    res.writeHead(404);
    res.end();
  });

  const wss = new WebSocketServer({
    server: httpServer,
    maxPayload: MAX_DOC_BYTES + 64 * 1024,
    handleProtocols: (protocols) => (protocols.has(PROTOCOL) ? PROTOCOL : false),
    verifyClient: (info, done) => {
      if (!cfg.origins.has(info.origin)) return done(false, 403, 'origin not allowed');
      if (connections.size >= MAX_CONNECTIONS) return done(false, 429, 'too many connections');
      const offered = offeredProtocols(info.req);
      const token = offered.find((p) => p !== PROTOCOL);
      if (!offered.includes(PROTOCOL) || !verifyToken(token, { secret: cfg.secret, sandboxId: cfg.sandboxId, seen: seenNonces })) {
        return done(false, 401, 'invalid token');
      }
      return done(true);
    },
  });

  const broadcastStatus = () => {
    const payload = JSON.stringify(bridge.statusPayload());
    for (const ws of connections) if (ws.readyState === 1) ws.send(payload);
  };
  bridge.on('status', broadcastStatus);

  wss.on('connection', (ws) => {
    connections.add(ws);
    bridge.prewarm().catch(() => {});
    const inflight = new Map(); // client id -> {server, serverId}
    let tokens = 200;
    let refilledAt = Date.now();
    ws.isAlive = true;
    ws.on('pong', () => {
      ws.isAlive = true;
    });

    const reply = (id, body) => {
      if (ws.readyState === 1) ws.send(JSON.stringify({ id, ...body }));
    };

    ws.send(JSON.stringify({ op: 'hello', version: cfg.version, languages: Object.keys(bridge.servers) }));
    ws.send(JSON.stringify(bridge.statusPayload()));

    ws.on('message', async (data) => {
      const now = Date.now();
      tokens = Math.min(200, tokens + ((now - refilledAt) / 1000) * 100);
      refilledAt = now;
      let msg;
      try {
        msg = JSON.parse(data.toString('utf8'));
      } catch {
        return;
      }
      if (!msg || typeof msg.op !== 'string') return;

      if (msg.op === 'cancel') {
        const entry = inflight.get(msg.id);
        if (entry) entry.server.cancel(entry.serverId);
        return;
      }
      if (msg.op === 'sync') {
        bridge.handleSync(msg).catch(() => {});
        return;
      }
      if (msg.op === 'close') {
        const server = bridge.serverFor(msg.path ?? '');
        if (server) server.closeDoc(msg.path);
        return;
      }
      const workspaceOp = WORKSPACE_OPS.has(msg.op);
      if ((!LSP_OPS.has(msg.op) && !workspaceOp) || typeof msg.id !== 'number') return;
      if (tokens < 1) return reply(msg.id, { ok: false, error: 'rate_limited' });
      if (inflight.size >= MAX_PENDING_PER_CONNECTION) return reply(msg.id, { ok: false, error: 'too_many_pending' });
      tokens -= 1;
      inflight.set(msg.id, null);
      try {
        const result = workspaceOp
          ? await bridge.handleWorkspace(msg.op, msg)
          : await bridge.handleRequest(msg.op, msg, (server, serverId) => inflight.set(msg.id, { server, serverId }));
        reply(msg.id, { ok: true, result });
      } catch (err) {
        reply(msg.id, { ok: false, error: String(err.message || err) });
      } finally {
        inflight.delete(msg.id);
      }
    });

    ws.on('close', () => {
      connections.delete(ws);
      for (const entry of inflight.values()) if (entry) entry.server.cancel(entry.serverId);
    });
  });

  // E2B's edge proxy drops idle connections; a ping every 25s keeps a quiet
  // editor's socket open, and reaps sockets whose browser vanished.
  setInterval(() => {
    for (const ws of connections) {
      if (!ws.isAlive) {
        ws.terminate();
        continue;
      }
      ws.isAlive = false;
      ws.ping();
    }
  }, 25_000).unref();
  setInterval(() => bridge.sweepIdle(connections.size), 60_000).unref();

  httpServer.listen(cfg.port, '0.0.0.0', () => {
    process.stdout.write(`lsp bridge ${cfg.version} listening on ${cfg.port}, root ${cfg.root}, maxServers ${cfg.maxServers}\n`);
  });
}

if (require.main === module) main();

module.exports = {
  FrameParser,
  frame,
  verifyToken,
  resolveRepoPath,
  realInside,
  uriToRel,
  normalizeLocations,
  normalizeSymbols,
  hoverToMarkdown,
  parsePorcelain,
  toRange,
  LanguageServer,
  Bridge,
  PROTOCOL,
};
