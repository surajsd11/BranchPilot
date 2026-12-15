"""
backend/app/main.py builds the real FastAPI `app` object at *import* time
(constructs middleware, calls `get_settings()`, `configure_logging(...)`)
-- so every required Settings field needs a throwaway value in the
environment before anything imports `app.main`, never the real `.env`
(that points at the dev DB and the real GitHub App key in secrets/).
"""

import os

import pytest

from tests.conftest_db import (  # noqa: F401 -- re-exported as fixtures
    db_connection,
    db_session,
    db_session_factory,
    migrated_test_db,
)


@pytest.fixture(scope="session", autouse=True)
def _backend_test_env(tmp_path_factory):
    fake_key_path = tmp_path_factory.mktemp("github-app") / "unused-private-key.pem"
    fake_key_path.write_text("not-a-real-key-just-needs-to-exist-for-Path.read_text()")

    os.environ.update(
        {
            "DATABASE_URL": "postgresql+asyncpg://cloudagent:cloudagent@localhost:5432/cloudagent_test",
            "GITHUB_APP_ID": "123456",
            "GITHUB_APP_PRIVATE_KEY_PATH": str(fake_key_path),
            "REDIS_URL": "redis://localhost:6379/0",
            "SESSION_SECRET_KEY": "test-session-secret",
            "GITHUB_OAUTH_CLIENT_ID": "test-oauth-client-id",
            "GITHUB_OAUTH_CLIENT_SECRET": "test-oauth-client-secret",
            "GITHUB_APP_WEBHOOK_SECRET": "test-webhook-secret",
            "GITHUB_APP_SLUG": "cloudagent-test",
            "ADMIN_GITHUB_LOGIN": "test-admin",
            "ADMIN_NOTIFICATION_EMAIL": "admin@example.com",
            "RESEND_API_KEY": "test-resend-key",
            "E2B_API_KEY": "test-e2b-key",
            "E2B_SANDBOX_TEMPLATE": "test-template",
            "AGENT_LOOP_BASE_URL": "http://localhost:8001",
            "INTERNAL_SHARED_SECRET": "test-internal-secret",
            "FRONTEND_BASE_URL": "http://localhost:5173",
            "BACKEND_BASE_URL": "http://localhost:8000",
        }
    )
    yield
