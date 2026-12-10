"""Dashboard login over JSON: a user's email and password for a session cookie.

The login response, and /auth/me's, carry the session's CSRF token in an
X-CSRF-Token header: send it back in that header with every request that
changes anything (auth/csrf.py).
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tollgate.auth.csrf import csrf_token, verify_csrf
from tollgate.auth.login import log_in
from tollgate.auth.users import SESSION_USER_ID, current_user, sessions_enabled
from tollgate.config import Settings
from tollgate.db.models import User
from tollgate.deps import get_redis, get_sessions, get_settings

router = APIRouter(prefix="/auth")

CSRF_HEADER = "X-CSRF-Token"


class LoginIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=1, max_length=320)
    # Bounded: a hash of a megabyte-long password is CPU for nothing.
    password: str = Field(min_length=1, max_length=1024)


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    email: str
    role: str
    tenant_id: uuid.UUID | None


@router.post("/login")
async def login(
    body: LoginIn,
    request: Request,
    response: Response,
    sessions: Annotated[async_sessionmaker[AsyncSession], Depends(get_sessions)],
    redis: Annotated[Redis, Depends(get_redis)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> UserOut:
    """401 invalid_credentials, the same for any wrong email or password; 429
    too_many_login_attempts after repeated failures (auth/login.py)."""
    user = await log_in(
        request, body.email, body.password, sessions=sessions, redis=redis, settings=settings
    )
    response.headers[CSRF_HEADER] = csrf_token(request)
    return UserOut.model_validate(user)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(request: Request) -> Response:
    if sessions_enabled(request):
        if SESSION_USER_ID in request.session:
            await verify_csrf(request)
        request.session.clear()  # the middleware then expires the cookie
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/me")
async def me(
    request: Request, response: Response, user: Annotated[User, Depends(current_user)]
) -> UserOut:
    response.headers[CSRF_HEADER] = csrf_token(request)
    return UserOut.model_validate(user)
