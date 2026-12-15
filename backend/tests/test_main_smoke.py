"""Proves the app itself boots under pytest: settings validate, every
router/middleware/exception-handler registers without error, and the
lifespan (DB engine, Redis client, GithubApp, the sandbox sweep task) runs
start-to-finish -- all without touching a real DB/Redis query, which
`/healthz` deliberately never does (see its own docstring in main.py).

`app.main` builds the FastAPI `app` object at import time, so importing
it must happen inside the test body, *after* the autouse
`_backend_test_env` fixture (conftest.py) has set every required env var
-- importing it at module level here would run before that fixture ever
gets a chance to.
"""

from fastapi.testclient import TestClient


def test_app_boots_and_healthz_reports_ok():
    from app.main import app

    with TestClient(app) as client:
        response = client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_permission_denied_is_translated_to_a_bare_404():
    """Exercises the actual exception-handler wiring in main.py, not just
    that the app boots -- PermissionDenied must come back as a 404 with no
    detail beyond "not found" (see app/exceptions.py: deliberately
    identical to a genuinely missing row, so an attacker probing IDs can't
    tell "exists but not yours" from "doesn't exist")."""
    from app.exceptions import PermissionDenied
    from app.main import app

    @app.get("/__test_permission_denied")
    async def _raise_permission_denied():
        raise PermissionDenied()

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/__test_permission_denied")

    assert response.status_code == 404
    assert response.json() == {"detail": "not found"}
