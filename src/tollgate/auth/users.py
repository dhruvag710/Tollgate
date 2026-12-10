"""Dashboard users' sessions: who is logged in, and what their role lets them do.

An unsafe request a session authenticates must carry its CSRF token
(auth/csrf.py). The session is a signed cookie (Starlette's SessionMiddleware, installed in
main.py when SESSION_SECRET is set) holding only the user's id. Every request
loads the user from Postgres, so deactivating a user ends their sessions at once.
"""

import logging
import uuid
from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tollgate.auth.csrf import verify_csrf
from tollgate.db import users
from tollgate.db.models import User
from tollgate.deps import get_sessions
from tollgate.errors import TollgateError

log = logging.getLogger(__name__)

SESSION_USER_ID = "user_id"


def sessions_enabled(request: Request) -> bool:
    """Whether this request went through the session middleware."""
    return "session" in request.scope


def users_unavailable(exc: Exception) -> TollgateError:
    # Fail closed: without Postgres nobody can be checked.
    log.warning("user store unavailable: %s", type(exc).__name__)
    return TollgateError(
        503,
        "Authentication is temporarily unavailable; retry the request.",
        "api_error",
        "auth_unavailable",
    )


def forbidden() -> TollgateError:
    return TollgateError(
        403, "Your role does not allow this.", "invalid_request_error", "forbidden"
    )


async def session_user(request: Request, sessions: async_sessionmaker[AsyncSession]) -> User | None:
    """The active user this request's session belongs to; None if it has no
    session, or its user no longer exists or was deactivated."""
    if not sessions_enabled(request):
        return None
    raw_id = request.session.get(SESSION_USER_ID)
    if not isinstance(raw_id, str):
        return None
    try:
        user_id = uuid.UUID(raw_id)
    except ValueError:
        return None
    try:
        async with sessions() as session:
            user = await users.get_user(session, user_id)
    except (SQLAlchemyError, OSError, TimeoutError) as exc:
        raise users_unavailable(exc) from exc
    if user is None or not user.is_active:
        return None
    return user


async def current_user(
    request: Request,
    sessions: Annotated[async_sessionmaker[AsyncSession], Depends(get_sessions)],
) -> User:
    """The logged-in user; an unsafe request must also carry the session's
    CSRF token (auth/csrf.py)."""
    user = await session_user(request, sessions)
    if user is None:
        raise TollgateError(401, "You are not logged in.", "invalid_request_error", "not_logged_in")
    await verify_csrf(request)
    return user


def require_role(*roles: str) -> Callable[[User], Awaitable[User]]:
    """A dependency: the logged-in user, if their role is one of `roles`."""

    async def dependency(user: Annotated[User, Depends(current_user)]) -> User:
        if user.role not in roles:
            raise forbidden()
        return user

    return dependency


def developer_tenant_id(user: User) -> uuid.UUID:
    """The tenant a developer belongs to; anyone else is refused."""
    if user.role != "developer" or user.tenant_id is None:
        raise forbidden()
    return user.tenant_id
