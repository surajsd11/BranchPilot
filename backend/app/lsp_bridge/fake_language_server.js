#!/usr/bin/env node
'use strict';
// A stand-in language server for bridge.test.js: speaks real Content-Length
// framed JSON-RPC over stdio, asks the client for configuration the way
// pyright does, and answers hover/definition/references/documentSymbol from
// whatever text the client opened -- enough to exercise the bridge's process
// handling, framing and translation without installing a real server.
const { FrameParser, frame } = require('./bridge.js');

const docs = new Map();
let nextId = 1000;
const send = (msg) => process.stdout.write(frame({ jsonrpc: '2.0', ...msg }));
const range = (l1, c1, l2, c2) => ({ start: { line: l1, character: c1 }, end: { line: l2, character: c2 } });

function handle(msg) {
  if (msg.method === 'initialize') {
    send({ id: nextId++, method: 'workspace/configuration', params: { items: [{ section: 'python.analysis' }] } });
    send({ id: msg.id, result: { capabilities: { hoverProvider: true } } });
    return;
  }
  if (msg.method === 'textDocument/didOpen') {
    docs.set(msg.params.textDocument.uri, msg.params.textDocument.text);
    return;
  }
  if (msg.method === 'textDocument/didChange') {
    docs.set(msg.params.textDocument.uri, msg.params.contentChanges[0].text);
    return;
  }
  if (msg.method === 'exit') process.exit(0);
  if (msg.id === undefined || !msg.method) return; // notifications, and replies to our own requests

  const uri = msg.params?.textDocument?.uri;
  const text = docs.get(uri);
  const pos = msg.params?.position;
  switch (msg.method) {
    case 'textDocument/hover': {
      const line = text === undefined ? null : text.split('\n')[pos.line];
      send({
        id: msg.id,
        result: line == null ? null : { contents: { kind: 'markdown', value: `line: ${line}` }, range: range(pos.line, pos.character, pos.line, pos.character + 1) },
      });
      return;
    }
    case 'textDocument/definition':
      send({
        id: msg.id,
        result: [
          { targetUri: uri, targetRange: range(0, 0, 0, 3), targetSelectionRange: range(0, 4, 0, 7) },
          { targetUri: 'file:///usr/lib/python3/typing.py', targetRange: range(1, 0, 1, 1) },
        ],
      });
      return;
    case 'textDocument/references':
      send({ id: msg.id, result: [{ uri, range: range(2, 1, 2, 4) }] });
      return;
    case 'textDocument/documentSymbol':
      send({
        id: msg.id,
        result: [
          { name: 'Foo', kind: 5, range: range(0, 0, 3, 0), selectionRange: range(0, 6, 0, 9), children: [{ name: 'bar', kind: 6, range: range(1, 2, 2, 0), selectionRange: range(1, 6, 1, 9) }] },
        ],
      });
      return;
    case 'shutdown':
      send({ id: msg.id, result: null });
      return;
    default:
      send({ id: msg.id, error: { code: -32601, message: 'unsupported' } });
  }
}

const parser = new FrameParser(handle);
process.stdin.on('data', (chunk) => parser.push(chunk));
process.stdin.on('end', () => process.exit(0));
