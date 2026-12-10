"""Admin API: dashboard users. A password's hash is never returned."""

import uuid
from datetime import datetime
from typing import Annotated, Literal, Self

import anyio
from fastapi import Depends, Query, status
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tollgate.api.admin.common import admin_router, not_found
from tollgate.auth.passwords import MIN_PASSWORD_LENGTH, hash_password
from tollgate.db import users
from tollgate.db.models import Tenant
from tollgate.deps import get_sessions
from tollgate.errors import TollgateError

router = admin_router()

Password = Annotated[str, Field(min_length=MIN_PASSWORD_LENGTH, max_length=1024)]


class UserIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=3, max_length=320, pattern=r"^[^@\s]+@[^@\s]+$")
    password: Password
    role: Literal["admin", "developer"]
    tenant_id: uuid.UUID | None = None  # a developer's tenant; an admin has none


class UserPatch(BaseModel):
    """Only the fields sent change; neither can be null."""

    model_config = ConfigDict(extra="forbid")

    is_active: bool | None = None
    password: Password | None = None

    @model_validator(mode="after")
    def _no_nulls(self) -> Self:
        for field in self.model_fields_set:
            if getattr(self, field) is None:
                raise ValueError(f"{field} can't be null")
        return self


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    email: str
    role: str
    tenant_id: uuid.UUID | None
    is_active: bool
    created_at: datetime
    last_login_at: datetime | None


def _check_role_tenant(body: UserIn) -> None:
    if body.role == "admin" and body.tenant_id is not None:
        raise TollgateError(
            400, "An admin belongs to no tenant.", "invalid_request_error", "invalid_role_tenant"
        )
    if body.role == "developer" and body.tenant_id is None:
        raise TollgateError(
            400, "A developer needs a tenant_id.", "invalid_request_error", "invalid_role_tenant"
        )


@router.post("/users", status_code=status.HTTP_201_CREATED)
async def create_user(
    body: UserIn,
    sessions: Annotated[async_sessionmaker[AsyncSession], Depends(get_sessions)],
) -> UserOut:
    _check_role_tenant(body)
    # Off the event loop: a hash takes tens of milliseconds of CPU.
    password_hash = await anyio.to_thread.run_sync(hash_password, body.password)
    try:
        async with sessions() as session, session.begin():
            if body.tenant_id is not None and await session.get(Tenant, body.tenant_id) is None:
                raise not_found("tenant", "tenant_not_found")
            user = await users.create_user(
                session,
                email=body.email,
                password_hash=password_hash,
                role=body.role,
                tenant_id=body.tenant_id,
            )
    except IntegrityError as exc:
        # The role and tenant were checked above: what's left is the email.
        raise TollgateError(
            409,
            f"A user with email {users.normalize_email(body.email)!r} already exists.",
            "invalid_request_error",
            "user_exists",
        ) from exc
    return UserOut.model_validate(user)


@router.get("/users")
async def list_users(
    sessions: Annotated[async_sessionmaker[AsyncSession], Depends(get_sessions)],
    tenant_id: Annotated[uuid.UUID | None, Query()] = None,
) -> list[UserOut]:
    async with sessions() as session:
        found = await users.list_users(session, tenant_id)
    return [UserOut.model_validate(user) for user in found]


@router.patch("/users/{user_id}")
async def update_user(
    user_id: uuid.UUID,
    body: UserPatch,
    sessions: Annotated[async_sessionmaker[AsyncSession], Depends(get_sessions)],
) -> UserOut:
    """Deactivating a user ends their sessions at once (auth/users.py). A new
    password doesn't: sessions are signed cookies, not stored ones."""
    password_hash = None
    if body.password is not None:
        password_hash = await anyio.to_thread.run_sync(hash_password, body.password)
    async with sessions() as session, session.begin():
        user = await users.update_user(
            session, user_id, is_active=body.is_active, password_hash=password_hash
        )
    if user is None:
        raise not_found("user", "user_not_found")
    return UserOut.model_validate(user)
