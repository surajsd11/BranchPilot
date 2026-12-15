"""`GET /api/auth/callback` when the user declines GitHub's consent screen
(claude/Bugs/bug.md #9).

GitHub sends the browser back with `?error=access_denied&state=...` and no
`code`. That used to be a raw 422 JSON body -- the exact outcome this route's
docstring says every failure path is designed to avoid. Driven through the
real `/login` so the state round-trips through the real session cookie.
"""

from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient


def _start_login(client: TestClient) -> str:
    response = client.get("/api/auth/login", follow_redirects=False)
    return parse_qs(urlparse(response.headers["location"]).query)["state"][0]


def test_declining_on_github_redirects_back_instead_of_422():
    from app.main import app

    with TestClient(app) as client:
        state = _start_login(client)
        response = client.get(
            "/api/auth/callback", params={"error": "access_denied", "state": state}, follow_redirects=False
        )

    assert response.status_code == 307
    assert response.headers["location"].endswith("/?error=access_denied")


def test_a_denial_with_a_forged_state_is_still_an_invalid_state():
    from app.main import app

    with TestClient(app) as client:
        _start_login(client)
        response = client.get(
            "/api/auth/callback", params={"error": "access_denied", "state": "forged"}, follow_redirects=False
        )

    assert response.headers["location"].endswith("/?error=invalid_state")


def test_a_callback_with_no_params_at_all_redirects():
    from app.main import app

    with TestClient(app) as client:
        response = client.get("/api/auth/callback", follow_redirects=False)

    assert response.status_code == 307
    assert response.headers["location"].endswith("/?error=invalid_state")
