"""CoreSettings: required-field validation and defaults."""

import pytest
from cloudagent_core.settings import CoreSettings
from pydantic import ValidationError


def test_raises_clearly_when_a_required_field_is_missing(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("GITHUB_APP_ID", raising=False)
    monkeypatch.delenv("GITHUB_APP_PRIVATE_KEY_PATH", raising=False)

    with pytest.raises(ValidationError) as exc_info:
        CoreSettings(_env_file=None)  # type: ignore[call-arg]

    missing_fields = {error["loc"][0] for error in exc_info.value.errors()}
    assert missing_fields == {"database_url", "github_app_id", "github_app_private_key_path"}


def test_reads_required_fields_from_the_environment(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://u:p@host/db")
    monkeypatch.setenv("GITHUB_APP_ID", "42")
    monkeypatch.setenv("GITHUB_APP_PRIVATE_KEY_PATH", "/path/to/key.pem")

    settings = CoreSettings(_env_file=None)  # type: ignore[call-arg]

    assert settings.database_url == "postgresql+asyncpg://u:p@host/db"
    assert settings.github_app_id == "42"
    assert settings.github_app_private_key_path == "/path/to/key.pem"


def test_axiom_settings_default_to_disabled(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://u:p@host/db")
    monkeypatch.setenv("GITHUB_APP_ID", "42")
    monkeypatch.setenv("GITHUB_APP_PRIVATE_KEY_PATH", "/path/to/key.pem")
    monkeypatch.delenv("AXIOM_TOKEN", raising=False)

    settings = CoreSettings(_env_file=None)  # type: ignore[call-arg]

    assert settings.axiom_token is None
    assert settings.axiom_dataset == "cloudagent"


def test_unknown_env_vars_are_ignored_not_rejected(monkeypatch):
    """A subclass (backend's/agent_loop's own Settings) adds fields
    CoreSettings itself knows nothing about -- `extra="ignore"` is what
    lets CoreSettings be instantiated on its own (as these tests do)
    without those extra env vars being treated as an error."""
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://u:p@host/db")
    monkeypatch.setenv("GITHUB_APP_ID", "42")
    monkeypatch.setenv("GITHUB_APP_PRIVATE_KEY_PATH", "/path/to/key.pem")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")

    settings = CoreSettings(_env_file=None)  # type: ignore[call-arg]

    assert not hasattr(settings, "redis_url")
