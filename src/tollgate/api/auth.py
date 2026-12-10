"""Dashboard login: a user's email and password for a session cookie."""

import uuid
from typing import Annotated

import anyio
from fastapi import APIRouter, Depends, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tollgate.auth import passwords
from tollgate.auth.users import SESSION_USER_ID, current_user, sessions_enabled, users_unavailable
from tollgate.db import users
from tollgate.db.models import User
from tollgate.deps import get_sessions
from tollgate.errors import TollgateError

router = APIRouter(prefix="/auth")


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


def _invalid_credentials() -> TollgateError:
    # One answer for an unknown email, a wrong password and a deactivated user,
    # so nobody can find out which emails have accounts.
    return TollgateError(
        401, "Invalid email or password.", "invalid_request_error", "invalid_credentials"
    )


@router.post("/login")
async def login(
    body: LoginIn,
    request: Request,
    sessions: Annotated[async_sessionmaker[AsyncSession], Depends(get_sessions)],
) -> UserOut:
    if not sessions_enabled(request):
        raise TollgateError(
            503,
            "Login is disabled; set SESSION_SECRET to enable it.",
            "api_error",
            "login_disabled",
        )
    try:
        async with sessions() as session:
            user = await users.get_user_by_email(session, body.email)
    except (SQLAlchemyError, OSError, TimeoutError) as exc:
        raise users_unavailable(exc) from exc
    # Off the event loop: a hash takes tens of milliseconds of CPU.
    matches = await anyio.to_thread.run_sync(
        passwords.verify_or_waste_time,
        None if user is None else user.password_hash,
        body.password,
    )
    if user is None or not matches or not user.is_active:
        raise _invalid_credentials()
    try:
        async with sessions() as session, session.begin():
            await users.touch_last_login(session, user.id)
    except (SQLAlchemyError, OSError, TimeoutError) as exc:
        raise users_unavailable(exc) from exc
    request.session.clear()  # nothing of an earlier session carries over
    request.session[SESSION_USER_ID] = str(user.id)
    return UserOut.model_validate(user)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(request: Request) -> Response:
    if sessions_enabled(request):
        request.session.clear()  # the middleware then expires the cookie
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/me")
async def me(user: Annotated[User, Depends(current_user)]) -> UserOut:
    return UserOut.model_validate(user)
