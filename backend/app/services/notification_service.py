"""Sends the one email this service ever sends: "someone new signed up,
here's a one-click link to approve them" -- via Resend's HTTP API. See
AuthService.handle_oauth_callback (the only caller) and
app/approval_token.py (builds the link this emails out).
"""

import logging

import httpx

logger = logging.getLogger(__name__)

_RESEND_URL = "https://api.resend.com/emails"
# Resend's shared test sender -- works with zero setup (no domain to
# verify) as long as the recipient is the same address the Resend
# account itself was created with. That's `admin_notification_email` by
# construction here (see Settings.admin_notification_email's docstring).
_FROM = "CloudAgent <onboarding@resend.dev>"


class NotificationService:
    def __init__(self, http_client: httpx.AsyncClient, resend_api_key: str, admin_email: str) -> None:
        self._http = http_client
        self._api_key = resend_api_key
        self._admin_email = admin_email

    async def notify_pending_signup(self, github_login: str, approve_url: str) -> None:
        """Best-effort: a failed send shouldn't break login for the person
        signing up -- they land on the pending screen either way, and the
        admin can still approve later once the email problem's noticed
        (logged here, not silently swallowed)."""
        try:
            response = await self._http.post(
                _RESEND_URL,
                headers={"Authorization": f"Bearer {self._api_key}"},
                json={
                    "from": _FROM,
                    "to": [self._admin_email],
                    "subject": f"CloudAgent: approve {github_login}?",
                    "html": (
                        f"<p><strong>{github_login}</strong> just signed in to CloudAgent and is "
                        "waiting for approval.</p>"
                        f'<p><a href="{approve_url}">Approve {github_login}</a></p>'
                    ),
                },
                timeout=10.0,
            )
            response.raise_for_status()
        except httpx.HTTPError:
            logger.warning("failed to send approval-request email for %s", github_login, exc_info=True)
