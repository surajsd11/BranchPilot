"""
Code navigation (LSP) for the Files tab -- backend's whole part in it.

The browser talks to a bridge running *inside* the session's sandbox
(app/lsp_bridge/bridge.js), directly over a WebSocket through E2B's port
proxy. Backend never carries that traffic: a relay here would add a hop to
every hover and put a long-lived socket per open editor on a 1 GB VM. What
backend does instead, once per connection:

1. Decide whether there is a live sandbox at all. Ended sessions have none
   (`teardown_sandbox` killed it) and are never resurrected for this -- the
   browser falls back to its local regex navigation.
2. Make sure it is running. A blocked session's sandbox is paused;
   `AsyncSandbox.connect(timeout=...)` resumes it, and that same timeout is
   the keep-alive. It is short (a few minutes), clamped to the sandbox's
   hard `expires_at`, and E2B only ever *lengthens* a running sandbox's
   timeout -- so this can never cut short an agent mid-turn. When it lapses
   the sandbox pauses again (verified: the pause-on-timeout lifecycle
   survives a resume, and so do the bridge's processes).
3. Make sure the bridge is up and current (`/healthz` reports its version);
   if not, upload it and run setup.sh detached, and tell the browser to retry.
4. Mint a one-time token the bridge will accept.

Why the sandbox never extends its own life: that takes our E2B API key, and
nothing of ours ever enters a sandbox. The bridge gets exactly one secret --
derived per sandbox from INTERNAL_SHARED_SECRET, so it unlocks that one
sandbox's bridge and nothing else, and reveals nothing about the master key.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
import shlex
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

import httpx
from cloudagent_core.db.models import Session
from e2b import AsyncSandbox

from app.repositories.sandbox_repository import SandboxRepository

logger = logging.getLogger(__name__)

BRIDGE_PORT = 7801
# Pinned exactly: every sandbox runs the same servers, and the bridge version
# below changes whenever these do, which is what triggers a reinstall.
LSP_DEPS = "ws@8.22.0 typescript-language-server@4.4.1 typescript@5.9.3 pyright@1.1.414"

_ASSETS = Path(__file__).resolve().parent.parent / "lsp_bridge"
_BRIDGE_JS = (_ASSETS / "bridge.js").read_text()
_SETUP_SH = (_ASSETS / "setup.sh").read_text()
BRIDGE_VERSION = hashlib.sha256((_BRIDGE_JS + _SETUP_SH + LSP_DEPS).encode()).hexdigest()[:12]

_STAGE_DIR = "/home/user/.cloudagent-lsp"
_REPO_DIR = "/home/user/repo"
_TOKEN_TTL_SECONDS = 60
# How long one connect keeps a resting (blocked) sandbox awake. The browser
# calls connect again about every two minutes while the user is active.
KEEPALIVE_SECONDS = 180
# A setup run that is already in flight must not be started again by every
# retry poll in the meantime; the script's own lock covers the rest.
_SETUP_COOLDOWN_SECONDS = 45
_HEALTH_TIMEOUT_SECONDS = 4.0

# Sessions whose sandbox `teardown_sandbox` has already killed.
_ENDED_STATUSES = frozenset({"idle", "done", "failed"})


def derive_bridge_secret(master: str, e2b_sandbox_id: str) -> str:
    return hmac.new(master.encode(), f"lsp-bridge:{e2b_sandbox_id}".encode(), hashlib.sha256).hexdigest()


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def mint_token(secret: str, *, e2b_sandbox_id: str, session_id: str, exp: int, nonce: str) -> str:
    """Byte-compatible with bridge.js `verifyToken`: b64url(json).b64url(hmac)."""
    payload = json.dumps({"v": 1, "sbx": e2b_sandbox_id, "sid": session_id, "exp": exp, "n": nonce}, separators=(",", ":"))
    body = _b64url(payload.encode())
    sig = hmac.new(secret.encode(), body.encode(), hashlib.sha256).digest()
    return f"{body}.{_b64url(sig)}"


def bridge_setup_env(*, master: str, e2b_sandbox_id: str, allowed_origins: list[str]) -> dict[str, str]:
    """Everything that crosses into the sandbox for the bridge -- and the one
    place a test can assert nothing of ours ever does (test_lsp_service.py)."""
    config = {
        "secret": derive_bridge_secret(master, e2b_sandbox_id),
        "sandboxId": e2b_sandbox_id,
        "origins": allowed_origins,
        "root": _REPO_DIR,
        "port": BRIDGE_PORT,
        "version": BRIDGE_VERSION,
    }
    return {"LSP_DEPS": LSP_DEPS, "LSP_CONFIG_JSON": json.dumps(config), "LSP_PORT": str(BRIDGE_PORT)}


@dataclass
class LspEndpoint:
    status: Literal["ready", "starting", "unavailable"]
    url: str | None = None
    token: str | None = None
    expires_at: int | None = None
    reason: str | None = None

    def as_dict(self) -> dict:
        body: dict = {"status": self.status}
        if self.status == "ready":
            body.update(url=self.url, token=self.token, expiresAt=self.expires_at)
        if self.reason:
            body["reason"] = self.reason
        return body


SandboxConnect = Callable[..., Awaitable[AsyncSandbox]]


class LspService:
    # Per-process memory of in-flight setups, keyed by sandbox. Two backend
    # workers may each start one; setup.sh's lock makes the second a no-op.
    _setup_started_at: dict[str, float] = {}

    def __init__(
        self,
        sandbox_repo: SandboxRepository,
        http: httpx.AsyncClient,
        *,
        e2b_api_key: str,
        master_secret: str,
        allowed_origins: list[str],
        connect: SandboxConnect = AsyncSandbox.connect,
    ) -> None:
        self._sandboxes = sandbox_repo
        self._http = http
        self._e2b_api_key = e2b_api_key
        self._master = master_secret
        self._origins = allowed_origins
        self._connect = connect

    async def connect(self, session: Session) -> LspEndpoint:
        if session.status in _ENDED_STATUSES:
            return LspEndpoint("unavailable", reason="session_ended")
        row = await self._sandboxes.latest_live_for_session(session.id)
        if row is None:
            # A brand-new session gets its sandbox a moment after creation.
            if session.status in ("starting", "runnable"):
                return LspEndpoint("starting", reason="sandbox_provisioning")
            return LspEndpoint("unavailable", reason="no_sandbox")

        keepalive = KEEPALIVE_SECONDS
        if row.expires_at is not None:
            remaining = int((row.expires_at - datetime.now(timezone.utc)).total_seconds())
            if remaining <= 5:
                return LspEndpoint("unavailable", reason="sandbox_expired")
            keepalive = min(keepalive, remaining)

        try:
            sandbox = await self._connect(row.e2b_sandbox_id, api_key=self._e2b_api_key, timeout=keepalive)
        except Exception:
            logger.warning("lsp: could not connect to sandbox %s", row.e2b_sandbox_id, exc_info=True)
            return LspEndpoint("unavailable", reason="sandbox_gone")

        host = sandbox.get_host(BRIDGE_PORT)
        if await self._bridge_is_current(host):
            return self._ready(host, row.e2b_sandbox_id, str(session.id))

        try:
            await self._start_bridge(sandbox, row.e2b_sandbox_id)
        except Exception:
            # The sandbox can change state between our connect and this
            # upload -- seen for real: the agent paused it while going back to
            # waiting on the user. That is a retry, not a failure: the
            # browser's next connect resumes it.
            self._setup_started_at.pop(row.e2b_sandbox_id, None)
            logger.warning("lsp: could not start the bridge in %s; will retry", row.e2b_sandbox_id, exc_info=True)
            return LspEndpoint("starting", reason="sandbox_busy")
        return LspEndpoint("starting", reason="bridge_starting")

    def _ready(self, host: str, e2b_sandbox_id: str, session_id: str) -> LspEndpoint:
        exp = int(time.time()) + _TOKEN_TTL_SECONDS
        token = mint_token(
            derive_bridge_secret(self._master, e2b_sandbox_id),
            e2b_sandbox_id=e2b_sandbox_id,
            session_id=session_id,
            exp=exp,
            nonce=secrets.token_urlsafe(12),
        )
        return LspEndpoint("ready", url=f"wss://{host}", token=token, expires_at=exp)

    async def _bridge_is_current(self, host: str) -> bool:
        try:
            response = await self._http.get(f"https://{host}/healthz", timeout=_HEALTH_TIMEOUT_SECONDS)
            return response.status_code == 200 and response.json().get("version") == BRIDGE_VERSION
        except (httpx.HTTPError, ValueError):
            return False

    async def _start_bridge(self, sandbox: AsyncSandbox, e2b_sandbox_id: str) -> None:
        started = self._setup_started_at.get(e2b_sandbox_id)
        if started is not None and time.monotonic() - started < _SETUP_COOLDOWN_SECONDS:
            return
        self._setup_started_at[e2b_sandbox_id] = time.monotonic()
        await sandbox.files.write(f"{_STAGE_DIR}/bridge.js", _BRIDGE_JS)
        await sandbox.files.write(f"{_STAGE_DIR}/setup.sh", _SETUP_SH)
        # Detached: a first install takes ~10-20s, far longer than an HTTP
        # request should hold. The browser polls connect until /healthz
        # reports this version.
        log = f"{_STAGE_DIR}/setup.log"
        await sandbox.commands.run(
            f"setsid nohup sh {shlex.quote(_STAGE_DIR + '/setup.sh')} > {shlex.quote(log)} 2>&1 < /dev/null &",
            envs=bridge_setup_env(master=self._master, e2b_sandbox_id=e2b_sandbox_id, allowed_origins=self._origins),
            cwd="/home/user",
            timeout=30,
        )
