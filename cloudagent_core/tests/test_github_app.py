"""GithubApp: App-JWT signing and installation-token minting.

Never talks to real GitHub -- `mint_app_jwt` is pure/local, and
`mint_installation_token`'s httpx call is intercepted via
`httpx.MockTransport` rather than mocking `GithubApp` itself, so the test
still exercises the real request construction (URL, headers, body).
"""

import time

import httpx
import jwt
import pytest
from cloudagent_core.github_app import GithubApp
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa


@pytest.fixture
def rsa_keypair(tmp_path):
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    key_path = tmp_path / "app-private-key.pem"
    key_path.write_bytes(private_pem)

    public_pem = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return str(key_path), public_pem


@pytest.fixture
def github_app(rsa_keypair):
    key_path, _public_pem = rsa_keypair
    return GithubApp(app_id="987654", private_key_path=key_path)


def _mock_github_transport(monkeypatch, handler):
    """Redirect `httpx.AsyncClient()` (called with no args, exactly how
    `mint_installation_token` calls it) to one wired with a
    `MockTransport`, without ever making a real network call."""
    real_async_client = httpx.AsyncClient

    def _patched(**kwargs):
        return real_async_client(**kwargs, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(httpx, "AsyncClient", _patched)


def test_mint_app_jwt_is_signed_with_the_apps_own_key_and_carries_its_identity(github_app, rsa_keypair):
    _key_path, public_pem = rsa_keypair

    token = github_app.mint_app_jwt()
    payload = jwt.decode(token, public_pem, algorithms=["RS256"])

    assert payload["iss"] == "987654"


def test_mint_app_jwt_backdates_iat_and_caps_exp_at_ten_minutes(github_app, rsa_keypair):
    _key_path, public_pem = rsa_keypair
    now = int(time.time())

    token = github_app.mint_app_jwt()
    payload = jwt.decode(token, public_pem, algorithms=["RS256"])

    # Backdated ~60s for clock drift tolerance (see the module docstring),
    # not exactly `now` and not unbounded.
    assert now - payload["iat"] == pytest.approx(60, abs=2)
    # exp is 10 minutes from `now`, iat is backdated 60s from `now` -- so
    # the gap between them is 10 minutes *plus* that same 60s.
    assert payload["exp"] - payload["iat"] == 10 * 60 + 60


@pytest.mark.asyncio
async def test_mint_installation_token_posts_the_apps_own_jwt_and_returns_the_token(
    github_app, rsa_keypair, monkeypatch
):
    _key_path, public_pem = rsa_keypair
    captured_request: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured_request["request"] = request
        captured_request["body"] = request.read()
        return httpx.Response(200, json={"token": "ghs_installation_token"})

    _mock_github_transport(monkeypatch, handler)

    token = await github_app.mint_installation_token(installation_id=42, repository_ids=[1, 2])

    assert token == "ghs_installation_token"
    request = captured_request["request"]
    assert request.url == "https://api.github.com/app/installations/42/access_tokens"
    auth_header = request.headers["authorization"]
    assert auth_header.startswith("Bearer ")
    app_jwt = auth_header.removeprefix("Bearer ")
    payload = jwt.decode(app_jwt, public_pem, algorithms=["RS256"])
    assert payload["iss"] == "987654"
    import json

    assert json.loads(captured_request["body"]) == {"repository_ids": [1, 2]}


@pytest.mark.asyncio
async def test_mint_installation_token_omits_repository_ids_when_not_scoped(github_app, monkeypatch):
    captured_request: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured_request["body"] = request.read()
        return httpx.Response(200, json={"token": "ghs_unscoped"})

    _mock_github_transport(monkeypatch, handler)

    await github_app.mint_installation_token(installation_id=42)

    import json

    assert json.loads(captured_request["body"]) == {}


@pytest.mark.asyncio
async def test_mint_installation_token_raises_on_a_github_error_response(github_app, monkeypatch):
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"message": "Bad credentials"})

    _mock_github_transport(monkeypatch, handler)

    with pytest.raises(httpx.HTTPStatusError):
        await github_app.mint_installation_token(installation_id=42)
