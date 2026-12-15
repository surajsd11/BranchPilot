"""DTOs for the login flow (see routers/auth.py, services/auth_service.py)."""

import uuid

from pydantic import BaseModel, ConfigDict


class UserResponse(BaseModel):
    # `from_attributes=True` (Pydantic v2's replacement for v1's
    # `orm_mode`) lets us build this straight from a SQLAlchemy `User`
    # object -- `UserResponse.model_validate(user_row)` -- instead of
    # manually copying each field across.
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    github_login: str
    email: str | None
    avatar_url: str | None
    # False until the admin approves this account -- see the `approved`
    # column's docstring on User (cloudagent_core/db/models.py). The
    # frontend uses this alone to decide whether to show the app or a
    # "waiting for approval" screen; nothing else in this response
    # changes based on it.
    approved: bool
