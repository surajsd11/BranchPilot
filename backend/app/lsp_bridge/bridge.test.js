'use strict';
// Run with: node --test backend/app/lsp_bridge
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { pathToFileURL } = require('url');

const {
  FrameParser,
  frame,
  verifyToken,
  resolveRepoPath,
  realInside,
  normalizeLocations,
  normalizeSymbols,
  hoverToMarkdown,
  parsePorcelain,
  Bridge,
} = require('./bridge.js');

// Minted by backend's lsp_service.mint_token -- see test_lsp_service.py,
// which asserts it produces exactly this string.
const VECTOR_TOKEN =
  'eyJ2IjoxLCJzYngiOiJzYngtMTIzIiwic2lkIjoic2Vzcy00NTYiLCJleHAiOjIwMDAwMDAwMDAsIm4iOiJub25jZS0xIn0.h09gIsoZ30D61t24UBonaPaUsAu84Ighx1T12DEUqGU';
const VECTOR = { secret: 'test-secret', sandboxId: 'sbx-123', now: 1_900_000_000 };

// -- framing ------------------------------------------------------------------

test('frames split across chunks and packed together both parse', () => {
  const got = [];
  const parser = new FrameParser((m) => got.push(m));
  const bytes = Buffer.concat([frame({ a: 1 }), frame({ b: 'é' })]);
  for (let i = 0; i < bytes.length; i += 7) parser.push(bytes.subarray(i, i + 7));
  assert.deepEqual(got, [{ a: 1 }, { b: 'é' }]);
});

test('a malformed header is skipped, not fatal', () => {
  const got = [];
  const parser = new FrameParser((m) => got.push(m));
  parser.push(Buffer.concat([Buffer.from('Garbage: yes\r\n\r\n'), frame({ ok: true })]));
  assert.deepEqual(got, [{ ok: true }]);
});

// -- tokens -------------------------------------------------------------------

test('the backend-minted vector verifies', () => {
  const payload = verifyToken(VECTOR_TOKEN, VECTOR);
  assert.equal(payload.sid, 'sess-456');
});

test('a token for another sandbox is refused', () => {
  assert.equal(verifyToken(VECTOR_TOKEN, { ...VECTOR, sandboxId: 'sbx-other' }), null);
});

test('an expired token is refused', () => {
  assert.equal(verifyToken(VECTOR_TOKEN, { ...VECTOR, now: 2_000_000_001 }), null);
});

test('a tampered token is refused', () => {
  const [body, sig] = VECTOR_TOKEN.split('.');
  const forged = Buffer.from(JSON.stringify({ v: 1, sbx: 'sbx-123', sid: 'other', exp: 2000000000, n: 'x' })).toString('base64url');
  assert.equal(verifyToken(`${forged}.${sig}`, VECTOR), null);
  assert.equal(verifyToken(`${body}.${sig.slice(0, -2)}AA`, VECTOR), null);
  assert.equal(verifyToken(`${body}.${sig}`, { ...VECTOR, secret: 'wrong' }), null);
  assert.equal(verifyToken('', VECTOR), null);
  assert.equal(verifyToken(undefined, VECTOR), null);
});

test('a token works once', () => {
  const seen = new Map();
  assert.ok(verifyToken(VECTOR_TOKEN, { ...VECTOR, seen }));
  assert.equal(verifyToken(VECTOR_TOKEN, { ...VECTOR, seen }), null);
});

// -- paths --------------------------------------------------------------------

test('paths cannot leave the repository', () => {
  const root = '/home/user/repo';
  assert.equal(resolveRepoPath(root, 'app/x.py'), '/home/user/repo/app/x.py');
  for (const bad of ['../.config/gh/hosts.yml', 'a/../../etc/passwd', '/etc/passwd', '~/x', '', 'a\0b', '..']) {
    assert.equal(resolveRepoPath(root, bad), null, bad);
  }
});

test('a symlink pointing out of the repository is refused', () => {
  const base = fs.mkdtempSync(path.join(os.tmpdir(), 'lsp-'));
  const root = path.join(base, 'repo');
  fs.mkdirSync(root);
  fs.writeFileSync(path.join(base, 'secret.txt'), 'nope');
  fs.writeFileSync(path.join(root, 'ok.py'), 'x = 1');
  fs.symlinkSync(path.join(base, 'secret.txt'), path.join(root, 'link.py'));
  const realRoot = fs.realpathSync(root);
  assert.ok(realInside(realRoot, path.join(realRoot, 'ok.py')));
  assert.equal(realInside(realRoot, path.join(realRoot, 'link.py')), null);
});

// -- translation --------------------------------------------------------------

test('locations become 1-based repo-relative paths, outside ones are dropped', () => {
  const root = '/home/user/repo';
  const out = normalizeLocations(root, [
    { uri: 'file:///home/user/repo/a/b.py', range: { start: { line: 0, character: 0 }, end: { line: 0, character: 2 } } },
    { targetUri: 'file:///home/user/repo/c.ts', targetRange: { start: { line: 9, character: 0 }, end: { line: 9, character: 9 } }, targetSelectionRange: { start: { line: 4, character: 2 }, end: { line: 4, character: 5 } } },
    { uri: 'file:///usr/lib/x.py', range: { start: { line: 0, character: 0 }, end: { line: 0, character: 1 } } },
    { uri: 'file:///home/user/repository-evil/x.py', range: { start: { line: 0, character: 0 }, end: { line: 0, character: 1 } } },
  ]);
  assert.deepEqual(out, [
    { path: 'a/b.py', range: { startLine: 1, startCol: 1, endLine: 1, endCol: 3 } },
    { path: 'c.ts', range: { startLine: 5, startCol: 3, endLine: 5, endCol: 6 } },
  ]);
  assert.deepEqual(normalizeLocations(root, null), []);
});

test('every hover content shape becomes markdown', () => {
  assert.equal(hoverToMarkdown('plain'), 'plain');
  assert.equal(hoverToMarkdown({ kind: 'markdown', value: '**x**' }), '**x**');
  assert.equal(hoverToMarkdown({ language: 'python', value: 'def f()' }), '```python\ndef f()\n```');
  assert.equal(hoverToMarkdown(['a', { language: 'ts', value: 'b' }]), 'a\n\n---\n\n```ts\nb\n```');
  assert.equal(hoverToMarkdown(null), '');
});

test('both document-symbol shapes are normalized', () => {
  const r = (l) => ({ start: { line: l, character: 0 }, end: { line: l, character: 3 } });
  const hierarchical = normalizeSymbols([{ name: 'A', kind: 5, range: r(0), selectionRange: r(0), children: [{ name: 'b', kind: 6, range: r(1), selectionRange: r(1) }] }]);
  assert.equal(hierarchical[0].children[0].name, 'b');
  assert.equal(hierarchical[0].range.startLine, 1);
  const flat = normalizeSymbols([{ name: 'f', kind: 12, location: { uri: 'file:///x', range: r(4) }, containerName: 'mod' }]);
  assert.deepEqual(flat[0].range, { startLine: 5, startCol: 1, endLine: 5, endCol: 4 });
  assert.equal(flat[0].detail, 'mod');
});

// -- the bridge against a real child process ----------------------------------

function fakeBridge() {
  const base = fs.mkdtempSync(path.join(os.tmpdir(), 'lsp-bridge-'));
  const root = fs.realpathSync(base);
  fs.mkdirSync(path.join(root, 'pkg'));
  fs.writeFileSync(path.join(root, 'pkg', 'mod.py'), 'class Foo:\n    def bar(self):\n        return 1\n');
  const cfg = {
    root,
    serverDir: '/nonexistent',
    maxServers: 1,
    nodeHeapMb: 128,
    tsServerMemoryMb: 128,
    serverIdleMs: 60_000,
    bridgeIdleMs: 60_000,
  };
  const bridge = new Bridge(cfg);
  for (const server of Object.values(bridge.servers)) {
    server.spec = { ...server.spec, command: process.execPath, args: [path.join(__dirname, 'fake_language_server.js')] };
  }
  return { bridge, root };
}

test('a request starts the server, opens the file from disk, and translates the answer', async (t) => {
  const { bridge } = fakeBridge();
  t.after(() => Object.values(bridge.servers).forEach((s) => s.kill()));
  const track = () => {};

  const hover = await bridge.handleRequest('hover', { path: 'pkg/mod.py', line: 2, col: 5 }, track);
  assert.equal(hover.markdown, 'line:     def bar(self):');
  assert.deepEqual(hover.range, { startLine: 2, startCol: 5, endLine: 2, endCol: 6 });
  assert.equal(bridge.servers.python.status.state, 'ready');

  const defs = await bridge.handleRequest('definition', { path: 'pkg/mod.py', line: 1, col: 7 }, track);
  assert.deepEqual(defs, [{ path: 'pkg/mod.py', range: { startLine: 1, startCol: 5, endLine: 1, endCol: 8 } }]);

  const symbols = await bridge.handleRequest('symbols', { path: 'pkg/mod.py' }, track);
  assert.equal(symbols[0].name, 'Foo');
  assert.equal(symbols[0].children[0].name, 'bar');
});

test('text the browser synced wins over disk, and disk edits are picked up for unsynced files', async (t) => {
  const { bridge, root } = fakeBridge();
  t.after(() => Object.values(bridge.servers).forEach((s) => s.kill()));
  const track = () => {};

  await bridge.handleSync({ path: 'pkg/mod.py', text: 'what the user sees\n' });
  const synced = await bridge.handleRequest('hover', { path: 'pkg/mod.py', line: 1, col: 1 }, track);
  assert.equal(synced.markdown, 'line: what the user sees');

  fs.writeFileSync(path.join(root, 'pkg', 'other.py'), 'v1\n');
  assert.equal((await bridge.handleRequest('hover', { path: 'pkg/other.py', line: 1, col: 1 }, track)).markdown, 'line: v1');
  // an agent edit: same file, new content, later mtime
  const later = new Date(Date.now() + 5000);
  fs.writeFileSync(path.join(root, 'pkg', 'other.py'), 'v2\n');
  fs.utimesSync(path.join(root, 'pkg', 'other.py'), later, later);
  assert.equal((await bridge.handleRequest('hover', { path: 'pkg/other.py', line: 1, col: 1 }, track)).markdown, 'line: v2');
});

test('requests for paths outside the repo fail, and unknown languages are declined', async (t) => {
  const { bridge } = fakeBridge();
  t.after(() => Object.values(bridge.servers).forEach((s) => s.kill()));
  await assert.rejects(bridge.handleRequest('hover', { path: '../escape.py', line: 1, col: 1 }, () => {}), /outside/);
  assert.deepEqual(await bridge.handleRequest('hover', { path: 'notes.md', line: 1, col: 1 }, () => {}), { unsupported: true });
});

test('the server is answered with the analysis settings we choose, not ones a client sent', async (t) => {
  const { bridge } = fakeBridge();
  t.after(() => Object.values(bridge.servers).forEach((s) => s.kill()));
  const server = bridge.servers.python;
  assert.deepEqual(server.answerServerRequest({ method: 'workspace/configuration', params: { items: [{ section: 'python.analysis' }] } }).result[0].diagnosticMode, 'openFilesOnly');
  assert.ok(server.answerServerRequest({ method: 'workspace/applyEdit', params: {} }).error, 'a server must not be able to edit files through us');
});

test('the uri helper used for documents matches what the server reports back', () => {
  const root = '/home/user/repo';
  const uri = pathToFileURL(path.join(root, 'a b/c.py')).href;
  assert.deepEqual(normalizeLocations(root, { uri, range: { start: { line: 0, character: 0 }, end: { line: 0, character: 0 } } })[0].path, 'a b/c.py');
});

// -- workspace reads (what the Files tab shows) ------------------------------

const { execFileSync } = require('child_process');

function gitRepo() {
  const root = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'lsp-ws-')));
  const git = (...args) => execFileSync('git', ['-c', 'user.email=t@t', '-c', 'user.name=t', ...args], { cwd: root });
  git('init', '-q');
  fs.mkdirSync(path.join(root, 'src'));
  fs.writeFileSync(path.join(root, 'src', 'a.py'), 'x = 1\n');
  fs.writeFileSync(path.join(root, 'src', 'old_name.py'), 'y = 2\n');
  fs.writeFileSync(path.join(root, '.gitignore'), 'build/\n');
  git('add', '.');
  git('commit', '-qm', 'base');
  fs.writeFileSync(path.join(root, 'src', 'a.py'), 'x = 42\n'); // modified
  fs.writeFileSync(path.join(root, 'src', 'new.py'), 'z = 3\n'); // untracked
  git('mv', 'src/old_name.py', 'src/new_name.py'); // renamed
  fs.mkdirSync(path.join(root, 'build'));
  fs.writeFileSync(path.join(root, 'build', 'out.js'), 'ignored'); // ignored
  const bridge = new Bridge({ root, serverDir: '/nonexistent', maxServers: 1, nodeHeapMb: 128, tsServerMemoryMb: 128, serverIdleMs: 1, bridgeIdleMs: 1 });
  return { bridge, root };
}

test('the file list matches agent_loop: tracked plus untracked, minus ignored', async () => {
  const { bridge } = gitRepo();
  const files = await bridge.handleWorkspace('files', {});
  assert.deepEqual([...files].sort(), ['.gitignore', 'src/a.py', 'src/new.py', 'src/new_name.py']);
});

test('changed lists modified, new and renamed files under their current names', async () => {
  const { bridge } = gitRepo();
  assert.deepEqual((await bridge.handleWorkspace('changed', {})).sort(), ['src/a.py', 'src/new.py', 'src/new_name.py']);
});

test('read is the working tree, original is HEAD, and a new file has an empty original', async () => {
  const { bridge } = gitRepo();
  assert.equal(await bridge.handleWorkspace('read', { path: 'src/a.py' }), 'x = 42\n');
  assert.equal(await bridge.handleWorkspace('original', { path: 'src/a.py' }), 'x = 1\n');
  assert.equal(await bridge.handleWorkspace('original', { path: 'src/new.py' }), '');
  assert.match(await bridge.handleWorkspace('diff', { path: 'src/a.py' }), /-x = 1\n\+x = 42/);
});

test('workspace reads cannot leave the repository', async () => {
  const { bridge } = gitRepo();
  for (const op of ['read', 'original', 'diff']) {
    await assert.rejects(bridge.handleWorkspace(op, { path: '../../etc/passwd' }), /outside/);
    await assert.rejects(bridge.handleWorkspace(op, { path: '/etc/passwd' }), /outside/);
  }
});

test('porcelain parsing skips a rename source', () => {
  assert.deepEqual(parsePorcelain(' M a.py\0R  new.py\0old.py\0?? b.py\0'), ['a.py', 'new.py', 'b.py']);
});


test('prewarm starts the servers the repo needs when they all fit', async (t) => {
  const { bridge } = fakeBridge();
  t.after(() => Object.values(bridge.servers).forEach((s) => s.kill()));
  bridge.handleWorkspace = async (op) => (op === 'changed' ? [] : ['pkg/mod.py', 'README.md']);
  bridge.cfg.maxServers = 2;
  await bridge.prewarm();
  assert.equal(bridge.servers.python.status.state, 'ready');
  assert.ok(bridge.servers.python.docs.has('pkg/mod.py'), 'a file is opened so the project gets analysed up front');
  assert.equal(bridge.servers.typescript.status.state, 'stopped', 'no .ts files, so no TypeScript server');
});

test('prewarm stays lazy when the repo needs more servers than the box holds', async (t) => {
  const { bridge } = fakeBridge();
  t.after(() => Object.values(bridge.servers).forEach((s) => s.kill()));
  bridge.handleWorkspace = async (op) => (op === 'changed' ? [] : ['pkg/mod.py', 'web/app.ts']);
  bridge.cfg.maxServers = 1;
  await bridge.prewarm();
  assert.equal(bridge.servers.python.status.state, 'stopped');
  assert.equal(bridge.servers.typescript.status.state, 'stopped');
});
