"""Signs the user id embedded in an approval-email link, so clicking it
doesn't require the admin to be logged in as themselves on whatever
device they're reading email on -- the signature itself is the
credential. Reuses `session_secret_key` rather than a second secret:
this token and the session cookie protect the same asset (who's allowed
to act as/on a given account), so rotating one without the other buys
nothing. See NotificationService (mints) and routers/auth.py's /approve
(verifies).
"""

from itsdangerous import URLSafeTimedSerializer

_SALT = "approve-user"
_MAX_AGE_SECONDS = 60 * 60 * 24 * 30  # 30 days -- generous; a stale link just 403s past this


def make_approval_token(secret_key: str, user_id: str) -> str:
    return URLSafeTimedSerializer(secret_key, salt=_SALT).dumps(user_id)


def verify_approval_token(secret_key: str, token: str) -> str:
    """Returns the embedded user id, or raises `itsdangerous.BadSignature`
    (also the base class of `BadTimeSignature`/`SignatureExpired`) for a
    forged or expired token -- callers catch that one class, not three."""
    return URLSafeTimedSerializer(secret_key, salt=_SALT).loads(token, max_age=_MAX_AGE_SECONDS)
