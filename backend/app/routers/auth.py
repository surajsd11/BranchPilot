"""Login flow: FR-1/FR-2. See flow 01 in .Arch/backend-class-map.html.

Five routes: `/login` kicks off the GitHub OAuth redirect, `/callback` is
where GitHub sends the browser back to after the user approves, `/me`
lets the frontend ask "who (if anyone) is logged in right now", `/logout`
clears the session cookie, and `/approve` is the one-click link the
admin gets emailed for a new signup (see NotificationService) -- there's
no explicit "reject": leaving someone unapproved already denies them
everything but `/me`/`/logout` (see dependencies.get_approved_user).

Note what's deliberately absent: there is no frontend-side "callback"
route in this design. GitHub redirects straight to *this* backend
(`redirect_uri` below points at `/api/auth/callback`, not the SPA) --
the frontend never sees the OAuth `code` at all. Once this router has
turned that code into a session cookie, it redirects the browser to the
frontend's plain root URL; the frontend's only job from there is to call
`GET /me` to find out it's now logged in.
"""

import secrets
import uuid
from urllib.parse import urlencode

from cloudagent_core.db.models import User
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import HTMLResponse, RedirectResponse
from itsdangerous import BadSignature

from app.approval_token import verify_approval_token
from app.config import Settings, get_settings
from app.dependencies import get_auth_service, get_current_user, get_user_repo
from app.exceptions import GithubUnavailable
from app.repositories.user_repository import UserRepository
from app.schemas.auth import UserResponse
from app.services.auth_service import AuthService

router = APIRouter(prefix="/api/auth", tags=["auth"])

_GITHUB_AUTHORIZE_URL = "https://github.com/login/oauth/authorize"


@router.get("/login")
async def login(request: Request, settings: Settings = Depends(get_settings)) -> RedirectResponse:
    # A random, unguessable value we can later confirm came back
    # unmodified -- this is what stops an attacker from tricking a
    # victim's browser into completing an OAuth flow the attacker
    # initiated (a login CSRF attack). Stored in the session cookie,
    # which only this browser holds.
    state = secrets.token_urlsafe(32)
    request.session["oauth_state"] = state

    query = urlencode(
        {
            "client_id": settings.github_oauth_client_id,
            "redirect_uri": f"{settings.backend_base_url}/api/auth/callback",
            "state": state,
            # `read:user` for the profile, `user:email` in case the
            # primary email isn't public on the profile response itself.
            "scope": "read:user user:email",
        }
    )
    return RedirectResponse(f"{_GITHUB_AUTHORIZE_URL}?{query}")


@router.get("/callback")
async def callback(
    request: Request,
    # Both optional on purpose. A user who clicks "Cancel" on GitHub's
    # consent screen comes back with `?error=access_denied&state=...` and no
    # `code` at all (RFC 6749 §4.1.2.1) -- with required params, FastAPI
    # 422'd that with a raw JSON body before this function ran, on the one
    # failure path that happens in completely normal use.
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    settings: Settings = Depends(get_settings),
    auth_service: AuthService = Depends(get_auth_service),
) -> RedirectResponse:
    # This whole route is a top-level browser navigation (GitHub
    # redirects the browser straight here, per this module's docstring),
    # never something the SPA calls via fetch -- so every failure path
    # below redirects back to the frontend with an `?error=` code for
    # LoginScreen to render as a real page instead of raising an
    # HTTPException, which would just show a raw JSON body in the
    # browser for a navigation like this.
    expected_state = request.session.pop("oauth_state", None)
    if state is None or expected_state is None or not secrets.compare_digest(state, expected_state):
        return RedirectResponse(f"{settings.frontend_base_url}/?error=invalid_state")

    # After the state check, not before: the state is what proves this
    # redirect belongs to a login this browser actually started.
    if error is not None or code is None:
        return RedirectResponse(f"{settings.frontend_base_url}/?error=access_denied")

    try:
        user = await auth_service.handle_oauth_callback(code)
    except GithubUnavailable:
        return RedirectResponse(f"{settings.frontend_base_url}/?error=github_unavailable")

    # This is the entire "you are logged in" mechanism -- a value in the
    # signed session cookie. See dependencies.get_current_user for the
    # other end of this.
    request.session["user_id"] = str(user.id)
    # Stashed alongside user_id so the correlation-logging middleware
    # (main.py) can read it straight from the cookie on every request --
    # no DB lookup needed just to tag a log line with who made the request.
    request.session["github_login"] = user.github_login

    # Straight to the app view, not the marketing/login root -- the
    # frontend route at "/" would otherwise show the login screen again
    # for one extra click even though the cookie's already set.
    return RedirectResponse(f"{settings.frontend_base_url}/app")


@router.get("/me", response_model=UserResponse)
async def me(user: User = Depends(get_current_user)) -> UserResponse:
    """What the frontend calls on every page load to answer "am I logged
    in, and as whom" -- `get_current_user` already does the cookie
    check and raises a 401 if there's no valid session, so by the time
    this function body runs, `user` is guaranteed real."""
    return UserResponse.model_validate(user)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(request: Request) -> Response:
    # Clearing the whole session dict (not just "user_id") also drops any
    # stray oauth_state/install_state left over from an abandoned flow.
    request.session.clear()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _verify_approval(settings: Settings, user_id: uuid.UUID, token: str) -> None:
    try:
        token_user_id = verify_approval_token(settings.session_secret_key, token)
    except BadSignature:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This approval link is invalid or has expired.")
    if token_user_id != str(user_id):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This approval link is invalid or has expired.")


@router.get("/approve/{user_id}")
async def approve_confirm(
    user_id: uuid.UUID,
    token: str,
    settings: Settings = Depends(get_settings),
    user_repo: UserRepository = Depends(get_user_repo),
) -> HTMLResponse:
    """Where NotificationService's emailed link points -- a confirmation
    page, not the approval itself. Some mail clients and corporate link
    scanners prefetch `href`s in an email body to check them for safety,
    which would silently flip `approved` before the admin ever reads the
    email if GET did the mutation directly; the actual write only
    happens in `approve_submit` below, behind a POST the button on this
    page issues. Deliberately not behind `get_current_user`/
    `get_approved_user` -- the admin is reading this from an email
    client, not necessarily logged into the app on that device, so the
    signed `token` (see app/approval_token.py) *is* the credential.
    """
    _verify_approval(settings, user_id, token)
    user = await user_repo.get(user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "That user no longer exists.")
    if user.approved:
        return HTMLResponse(f"<p>{user.github_login} is already approved.</p>")
    return HTMLResponse(
        f"<p>Approve <strong>{user.github_login}</strong> for CloudAgent?</p>"
        f'<form method="post" action="/api/auth/approve/{user_id}?token={token}">'
        '<button type="submit">Approve</button></form>'
    )


@router.post("/approve/{user_id}")
async def approve_submit(
    user_id: uuid.UUID,
    token: str,
    settings: Settings = Depends(get_settings),
    user_repo: UserRepository = Depends(get_user_repo),
) -> HTMLResponse:
    """The actual mutation -- only reachable by submitting the form
    `approve_confirm` above renders, never by a bare GET. See that
    function's docstring for why this split exists."""
    _verify_approval(settings, user_id, token)
    user = await user_repo.get(user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "That user no longer exists.")
    user.approved = True
    return HTMLResponse(f"<p>{user.github_login} is approved. They can go back to CloudAgent now.</p>")
