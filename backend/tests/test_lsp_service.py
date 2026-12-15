"""Backend's part of the Files tab's code navigation (services/lsp_service.py):
deciding whether there is a sandbox to talk to, waking it with a bounded
keep-alive, starting the bridge, and minting the token the bridge accepts.

E2B and the bridge's /healthz are faked: what matters here is the decisions,
and the one invariant that keeps the whole design safe -- nothing of ours is
ever handed to a sandbox."""

import base64
import json
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from cloudagent_core.db.models import Sandbox, Session

from app.services import lsp_service
from app.services.lsp_service import (
    BRIDGE_PORT,
    BRIDGE_VERSION,
    KEEPALIVE_SECONDS,
    LspService,
    bridge_setup_env,
    derive_bridge_secret,
    mint_token,
)

# Shared with backend/app/lsp_bridge/bridge.test.js, which verifies this exact
# string with the bridge's own verifier: the two sides are different
# languages, and a single shared vector is what proves they agree byte for byte.
VECTOR_SECRET = "test-secret"
VECTOR_TOKEN = (
    "eyJ2IjoxLCJzYngiOiJzYngtMTIzIiwic2lkIjoic2Vzcy00NTYiLCJleHAiOjIwMDAwMDAwMDAsIm4iOiJub25jZS0xIn0"
    ".h09gIsoZ30D61t24UBonaPaUsAu84Ighx1T12DEUqGU"
)


def test_token_matches_the_vector_the_bridge_verifies():
    token = mint_token(VECTOR_SECRET, e2b_sandbox_id="sbx-123", session_id="sess-456", exp=2_000_000_000, nonce="nonce-1")
    assert token == VECTOR_TOKEN


def test_bridge_secret_is_per_sandbox_and_hides_the_master():
    a = derive_bridge_secret("master", "sbx-a")
    assert a == derive_bridge_secret("master", "sbx-a")
    assert a != derive_bridge_secret("master", "sbx-b")
    assert "master" not in a


PLATFORM_SECRETS = {
    "internal_shared_secret": "internal-shared-secret-value",
    "e2b_api_key": "e2b_live_key_value",
    "session_secret_key": "session-cookie-signing-key",
    "github_oauth_client_secret": "oauth-client-secret",
    "azure_openai_api_key": "azure-openai-key",
}


def test_nothing_of_ours_ever_crosses_into_the_sandbox():
    """The fact the security model rests on: a sandbox holds nothing of
    ours, so a user who gets code running in their own sandbox gains
    nothing. This is the one place the bridge's inputs are built."""
    env = bridge_setup_env(
        master=PLATFORM_SECRETS["internal_shared_secret"], e2b_sandbox_id="sbx-1", allowed_origins=["https://www.smudgee.xyz"]
    )
    assert set(env) == {"LSP_DEPS", "LSP_CONFIG_JSON", "LSP_PORT"}
    blob = json.dumps(env)
    for name, value in PLATFORM_SECRETS.items():
        assert value not in blob, f"{name} leaked into the sandbox"
    config = json.loads(env["LSP_CONFIG_JSON"])
    assert set(config) == {"secret", "sandboxId", "origins", "root", "port", "version"}


# -- the connect decision ---------------------------------------------------


class _Sandboxes:
    def __init__(self, row: Sandbox | None) -> None:
        self.row = row

    async def latest_live_for_session(self, session_id):
        return self.row


class _Files:
    def __init__(self) -> None:
        self.written: dict[str, str] = {}

    async def write(self, path, content):
        self.written[path] = content


class _Commands:
    def __init__(self) -> None:
        self.runs: list[dict] = []

    async def run(self, cmd, **kwargs):
        self.runs.append({"cmd": cmd, **kwargs})


class _FakeSandbox:
    def __init__(self) -> None:
        self.files = _Files()
        self.commands = _Commands()

    def get_host(self, port):
        return f"{port}-sbx-live.e2b.app"


class _Connector:
    def __init__(self, fail: bool = False) -> None:
        self.calls: list[dict] = []
        self.sandbox = _FakeSandbox()
        self.fail = fail

    async def __call__(self, sandbox_id, **kwargs):
        self.calls.append({"sandbox_id": sandbox_id, **kwargs})
        if self.fail:
            raise RuntimeError("sandbox not found")
        return self.sandbox


def _http(version: str | None) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if version is None:
            return httpx.Response(502)
        return httpx.Response(200, json={"ok": True, "version": version})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _session(status: str) -> Session:
    return Session(id=uuid.uuid4(), status=status)


def _row(expires_in: timedelta | None = timedelta(hours=2)) -> Sandbox:
    expires_at = datetime.now(timezone.utc) + expires_in if expires_in is not None else None
    return Sandbox(id=uuid.uuid4(), session_id=uuid.uuid4(), e2b_sandbox_id="sbx-live", expires_at=expires_at)


def _service(row, connector, http) -> LspService:
    return LspService(
        _Sandboxes(row),
        http,
        e2b_api_key="e2b-key",
        master_secret="master",
        allowed_origins=["http://localhost:5173"],
        connect=connector,
    )


@pytest.fixture(autouse=True)
def _fresh_setup_memory():
    lsp_service.LspService._setup_started_at.clear()
    yield
    lsp_service.LspService._setup_started_at.clear()


@pytest.mark.parametrize("status", ["idle", "done", "failed"])
async def test_an_ended_session_is_never_resurrected(status):
    connector = _Connector()
    result = await _service(_row(), connector, _http(BRIDGE_VERSION)).connect(_session(status))

    assert result.status == "unavailable"
    assert result.reason == "session_ended"
    assert connector.calls == [], "an ended session's sandbox must not be woken for navigation"


async def test_a_brand_new_session_waits_for_its_sandbox():
    result = await _service(None, _Connector(), _http(BRIDGE_VERSION)).connect(_session("runnable"))
    assert result.status == "starting"


async def test_a_resting_session_with_no_sandbox_is_unavailable():
    result = await _service(None, _Connector(), _http(BRIDGE_VERSION)).connect(_session("blocked"))
    assert result.status == "unavailable"


async def test_a_current_bridge_gets_a_token_and_a_bounded_keepalive():
    connector = _Connector()
    session = _session("blocked")

    result = await _service(_row(), connector, _http(BRIDGE_VERSION)).connect(session)

    assert result.status == "ready"
    assert result.url == f"wss://{BRIDGE_PORT}-sbx-live.e2b.app"
    assert connector.calls[0]["timeout"] == KEEPALIVE_SECONDS
    body = json.loads(base64.urlsafe_b64decode(result.token.split(".")[0] + "=="))
    assert body["sbx"] == "sbx-live"
    assert body["sid"] == str(session.id)
    assert connector.sandbox.commands.runs == [], "a healthy bridge must not be restarted"


async def test_the_keepalive_never_outlives_the_sandbox_hard_cap():
    connector = _Connector()
    await _service(_row(timedelta(seconds=40)), connector, _http(BRIDGE_VERSION)).connect(_session("blocked"))
    assert connector.calls[0]["timeout"] <= 40


async def test_an_expired_sandbox_is_not_woken():
    connector = _Connector()
    result = await _service(_row(timedelta(seconds=-5)), connector, _http(BRIDGE_VERSION)).connect(_session("blocked"))
    assert result.status == "unavailable"
    assert connector.calls == []


async def test_a_missing_or_stale_bridge_is_started_once_and_the_browser_retries():
    connector = _Connector()
    service = _service(_row(), connector, _http("an-older-version"))

    first = await service.connect(_session("running"))
    second = await service.connect(_session("running"))

    assert first.status == second.status == "starting"
    assert len(connector.sandbox.commands.runs) == 1, "a retry poll must not start a second setup"
    run = connector.sandbox.commands.runs[0]
    assert "setsid nohup sh" in run["cmd"]
    assert set(run["envs"]) == {"LSP_DEPS", "LSP_CONFIG_JSON", "LSP_PORT"}
    assert connector.sandbox.files.written.keys() == {
        "/home/user/.cloudagent-lsp/bridge.js",
        "/home/user/.cloudagent-lsp/setup.sh",
    }


async def test_a_sandbox_paused_mid_setup_is_a_retry_not_a_500():
    """Seen in the e2e run: the agent paused its sandbox between our connect
    and the bridge upload, and the upload raised."""
    connector = _Connector()

    async def paused(path, content):
        raise RuntimeError("The sandbox was not found")

    connector.sandbox.files.write = paused
    service = _service(_row(), connector, _http(None))

    result = await service.connect(_session("blocked"))

    assert result.status == "starting"
    assert "sbx-live" not in lsp_service.LspService._setup_started_at, "the next poll must try the setup again"


async def test_a_vanished_sandbox_is_unavailable_not_an_error():
    result = await _service(_row(), _Connector(fail=True), _http(BRIDGE_VERSION)).connect(_session("blocked"))
    assert result.status == "unavailable"
    assert result.reason == "sandbox_gone"


def test_the_route_requires_login():
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as client:
        response = client.post(f"/api/sessions/{uuid.uuid4()}/lsp/connect")

    assert response.status_code == 401
