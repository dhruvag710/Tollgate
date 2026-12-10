"""CSRF protection for whatever a session cookie authenticates.

Each session holds a random token, made at login. A request that changes
anything (any method but GET, HEAD and OPTIONS) and is authenticated by the
session must carry it: in the X-CSRF-Token header (the dashboard's HTMX
requests, JSON clients) or, from a plain HTML form, in a `csrf_token` field.
Requests authenticated by a bearer token (ADMIN_TOKEN, API keys) never check
it: a browser can't be made to send one.
"""

import hmac
import secrets

from fastapi import Request

from tollgate.errors import TollgateError

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
SESSION_KEY = "csrf"
HEADER = "x-csrf-token"
FORM_FIELD = "csrf_token"
FORM_TYPES = ("application/x-www-form-urlencoded", "multipart/form-data")


def new_csrf_token(request: Request) -> str:
    """A fresh token for the session (at login: one per session)."""
    token = secrets.token_urlsafe(32)
    request.session[SESSION_KEY] = token
    return token


def csrf_token(request: Request) -> str:
    """The session's token, made now if the session predates them."""
    token = request.session.get(SESSION_KEY)
    return token if isinstance(token, str) else new_csrf_token(request)


async def verify_csrf(request: Request) -> None:
    """Refuse an unsafe request whose token is missing or isn't the session's."""
    if request.method in SAFE_METHODS:
        return
    expected = request.session.get(SESSION_KEY) if "session" in request.scope else None
    presented: object = request.headers.get(HEADER)
    if presented is None and request.headers.get("content-type", "").startswith(FORM_TYPES):
        presented = (await request.form()).get(FORM_FIELD)
    if not (
        isinstance(expected, str)
        and isinstance(presented, str)
        and hmac.compare_digest(expected.encode(), presented.encode())
    ):
        raise TollgateError(
            403,
            "Missing or invalid CSRF token: reload the page and try again.",
            "invalid_request_error",
            "csrf_failed",
        )
