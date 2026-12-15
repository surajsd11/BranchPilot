// The browser end of code navigation: one WebSocket straight to the LSP
// bridge inside the session's sandbox (backend/app/lsp_bridge/bridge.js).
// Backend is not on this path -- it is asked once per connection, for a
// one-time token (`api.lspConnect`), and that same call every couple of
// minutes is the keep-alive that stops a resting session's sandbox from
// pausing while someone is reading code in it.
//
// The bridge speaks a tiny protocol, not LSP: `sync` (the text this editor
// shows), `close`, four navigation requests, five read-only workspace reads
// (the Files tab's tree, changed paths, file content, HEAD version, diff)
// and `cancel`. Positions are 1-based and paths repo-relative, so nothing
// here translates.
import { ApiError, api } from "./api";

export const LSP_PROTOCOL = "cloudagent-lsp.v1";

export type ServerState = "stopped" | "starting" | "indexing" | "ready" | "failed";
// connecting: asking backend / opening the socket. starting: the bridge is
// being installed or started in the sandbox. ready: socket open.
// unavailable: no live sandbox (the session ended) -- local navigation only,
// and we stop asking. offline: lost it, retrying with backoff. asleep: the
// user has been away, so we let the socket go and do not reconnect -- every
// reconnect wakes a resting sandbox, and an untouched tab must not keep one
// awake forever. The next interaction (`touch`) reconnects.
export type LspPhase = "idle" | "connecting" | "starting" | "ready" | "unavailable" | "offline" | "asleep";

export interface LspStatus {
  phase: LspPhase;
  reason?: string;
  servers: Record<string, { state: ServerState; detail?: string }>;
}

export interface LspRange {
  startLine: number;
  startCol: number;
  endLine: number;
  endCol: number;
}
export interface LspLocation {
  path: string;
  range: LspRange;
}
export interface LspHover {
  markdown: string;
  range: LspRange | null;
}
export interface LspSymbol {
  name: string;
  detail: string;
  kind: number; // LSP SymbolKind (1-based)
  range: LspRange;
  selectionRange: LspRange;
  children: LspSymbol[];
}

export type LspConnectResponse =
  | { status: "ready"; url: string; token: string; expiresAt: number }
  | { status: "starting"; reason?: string }
  | { status: "unavailable"; reason?: string };

type Op = "hover" | "definition" | "references" | "symbols" | "files" | "changed" | "read" | "original" | "diff";

interface Pending {
  resolve: (value: unknown) => void;
  reject: (err: Error) => void;
  timer: ReturnType<typeof setTimeout>;
}

const REQUEST_TIMEOUT_MS = 15_000;
const KEEPALIVE_MS = 120_000;
// Only keep a resting sandbox awake for someone actually using it.
const ACTIVE_WINDOW_MS = 5 * 60_000;
// The bridge's first install takes ~10-20s; give it a minute and a half of
// quick polls before backing off.
const STARTING_POLL_MS = 1500;
const STARTING_POLL_LIMIT = 60;

export class LspClient {
  private readonly sessionId: string;
  private ws: WebSocket | null = null;
  private stopped = true;
  private nextId = 1;
  private pending = new Map<number, Pending>();
  // Text last sent per path on *this* socket; cleared on reconnect, since a
  // fresh socket may be talking to a restarted bridge.
  private synced = new Map<string, string>();
  private listeners = new Set<(status: LspStatus) => void>();
  private status: LspStatus = { phase: "idle", servers: {} };
  private retryTimer: ReturnType<typeof setTimeout> | null = null;
  private keepaliveTimer: ReturnType<typeof setInterval> | null = null;
  private failures = 0;
  private startingPolls = 0;
  private lastActivity = Date.now();

  constructor(sessionId: string) {
    this.sessionId = sessionId;
  }

  start(): void {
    if (!this.stopped) return;
    this.stopped = false;
    this.setStatus({ phase: "connecting" });
    void this.connect();
    this.keepaliveTimer = setInterval(() => void this.keepalive(), KEEPALIVE_MS);
  }

  stop(): void {
    this.stopped = true;
    if (this.retryTimer) clearTimeout(this.retryTimer);
    if (this.keepaliveTimer) clearInterval(this.keepaliveTimer);
    this.retryTimer = this.keepaliveTimer = null;
    const ws = this.ws;
    this.ws = null;
    ws?.close();
    this.failPending("stopped");
  }

  subscribe(listener: (status: LspStatus) => void): () => void {
    this.listeners.add(listener);
    listener(this.status);
    return () => this.listeners.delete(listener);
  }

  /** Marks the user as active: the keep-alive and every reconnect are gated
   * on it, and it wakes a client that went to sleep while they were away. */
  touch(): void {
    this.lastActivity = Date.now();
    if (!this.stopped && this.status.phase === "asleep") {
      this.setStatus({ phase: "connecting" });
      void this.connect();
    }
  }

  private get away(): boolean {
    return document.hidden || Date.now() - this.lastActivity > ACTIVE_WINDOW_MS;
  }

  get ready(): boolean {
    return this.ws !== null && this.ws.readyState === WebSocket.OPEN;
  }

  /** Tell the bridge what this editor shows for `path`. Cheap to call
   * repeatedly: identical text is never resent. */
  sync(path: string, text: string): void {
    if (!this.ready || this.synced.get(path) === text) return;
    this.synced.set(path, text);
    this.send({ op: "sync", path, text });
  }

  request<T>(op: Op, params: { path?: string; line?: number; col?: number }, signal?: AbortSignal): Promise<T> {
    if (!this.ready) return Promise.reject(new Error("not connected"));
    this.touch();
    const id = this.nextId++;
    return new Promise<T>((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error("timeout"));
      }, REQUEST_TIMEOUT_MS);
      this.pending.set(id, { resolve: resolve as (value: unknown) => void, reject, timer });
      if (signal) {
        if (signal.aborted) return this.cancel(id, reject);
        signal.addEventListener("abort", () => this.cancel(id, reject), { once: true });
      }
      this.send({ id, op, ...params });
    });
  }

  private cancel(id: number, reject: (err: Error) => void): void {
    const entry = this.pending.get(id);
    if (!entry) return;
    clearTimeout(entry.timer);
    this.pending.delete(id);
    this.send({ op: "cancel", id });
    reject(new Error("cancelled"));
  }

  private send(message: object): void {
    if (this.ready) this.ws!.send(JSON.stringify(message));
  }

  private setStatus(patch: Partial<LspStatus>): void {
    this.status = { ...this.status, ...patch };
    for (const listener of this.listeners) listener(this.status);
  }

  private failPending(reason: string): void {
    for (const entry of this.pending.values()) {
      clearTimeout(entry.timer);
      entry.reject(new Error(reason));
    }
    this.pending.clear();
  }

  private schedule(ms: number): void {
    if (this.stopped) return;
    if (this.away) {
      this.setStatus({ phase: "asleep" });
      return;
    }
    if (this.retryTimer) clearTimeout(this.retryTimer);
    this.retryTimer = setTimeout(() => void this.connect(), ms);
  }

  private backoff(): number {
    this.failures += 1;
    return Math.min(15_000, 1000 * 2 ** Math.min(this.failures - 1, 4));
  }

  private async connect(): Promise<void> {
    if (this.stopped) return;
    let res: LspConnectResponse;
    try {
      res = await api.lspConnect(this.sessionId);
    } catch (err) {
      if (this.stopped) return;
      // 404: the session is not ours / gone. Anything else is worth retrying.
      if (err instanceof ApiError && err.status === 404) {
        this.setStatus({ phase: "unavailable", reason: "not_found" });
        return;
      }
      this.setStatus({ phase: "offline" });
      this.schedule(this.backoff());
      return;
    }
    if (this.stopped) return;

    if (res.status === "unavailable") {
      this.setStatus({ phase: "unavailable", reason: res.reason });
      return;
    }
    if (res.status === "starting") {
      this.setStatus({ phase: "starting", reason: res.reason });
      this.startingPolls += 1;
      this.schedule(this.startingPolls <= STARTING_POLL_LIMIT ? STARTING_POLL_MS : this.backoff());
      return;
    }
    this.startingPolls = 0;
    this.open(res.url, res.token);
  }

  private open(url: string, token: string): void {
    // The token rides in the subprotocol list -- the one header a browser
    // lets a WebSocket set -- so it never lands in a URL, a proxy log or
    // browser history.
    const ws = new WebSocket(url, [LSP_PROTOCOL, token]);
    this.ws = ws;
    ws.onopen = () => {
      if (this.ws !== ws) return;
      this.failures = 0;
      this.synced.clear();
      this.setStatus({ phase: "ready", reason: undefined });
    };
    ws.onmessage = (event) => {
      let msg: { id?: number; ok?: boolean; result?: unknown; error?: string; op?: string; servers?: LspStatus["servers"] };
      try {
        msg = JSON.parse(String(event.data));
      } catch {
        return;
      }
      if (typeof msg.id === "number") {
        const entry = this.pending.get(msg.id);
        if (!entry) return;
        clearTimeout(entry.timer);
        this.pending.delete(msg.id);
        if (msg.ok) entry.resolve(msg.result ?? null);
        else entry.reject(new Error(msg.error ?? "error"));
        return;
      }
      if (msg.op === "status" && msg.servers) this.setStatus({ servers: msg.servers });
    };
    ws.onclose = () => {
      if (this.ws !== ws) return;
      this.ws = null;
      this.failPending("disconnected");
      if (this.stopped) return;
      this.setStatus({ phase: "offline" });
      this.schedule(this.backoff());
    };
  }

  /** Re-ask backend while the user is active: that call extends a resting
   * sandbox's short timeout (backend clamps it to the sandbox's hard cap). It
   * also notices a session that has ended in the meantime. */
  private async keepalive(): Promise<void> {
    if (this.stopped || this.status.phase === "unavailable" || this.status.phase === "asleep") return;
    if (this.away) return;
    try {
      const res = await api.lspConnect(this.sessionId);
      if (res.status === "unavailable" && !this.stopped) {
        this.setStatus({ phase: "unavailable", reason: res.reason });
        const ws = this.ws;
        this.ws = null;
        ws?.close();
        this.failPending("unavailable");
      }
    } catch {
      // The socket's own close handling covers real outages.
    }
  }
}
