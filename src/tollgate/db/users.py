"""Dashboard user storage. Callers own the transaction; emails are matched and
stored lowercased."""

import uuid

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from tollgate.db.models import User


def normalize_email(email: str) -> str:
    return email.strip().lower()


async def create_user(
    session: AsyncSession,
    *,
    email: str,
    password_hash: str,
    role: str,
    tenant_id: uuid.UUID | None = None,
) -> User:
    """Takes a hash, not a password (auth/passwords.py). Raises IntegrityError if
    the email is taken, the tenant doesn't exist, or the role and tenant don't
    go together (an admin has no tenant; a developer has one)."""
    user = User(
        email=normalize_email(email), password_hash=password_hash, role=role, tenant_id=tenant_id
    )
    session.add(user)
    await session.flush()
    await session.refresh(user)  # load the server-side defaults
    return user


async def get_user_by_email(session: AsyncSession, email: str) -> User | None:
    user: User | None = await session.scalar(
        select(User).where(User.email == normalize_email(email))
    )
    return user


async def get_user(session: AsyncSession, user_id: uuid.UUID) -> User | None:
    return await session.get(User, user_id)


async def touch_last_login(session: AsyncSession, user_id: uuid.UUID) -> None:
    await session.execute(update(User).where(User.id == user_id).values(last_login_at=func.now()))


async def list_users(session: AsyncSession, tenant_id: uuid.UUID | None = None) -> list[User]:
    """Every user (or the tenant's developers), oldest first."""
    stmt = select(User).order_by(User.created_at, User.id)
    if tenant_id is not None:
        stmt = stmt.where(User.tenant_id == tenant_id)
    return list(await session.scalars(stmt))


async def update_user(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    is_active: bool | None = None,
    password_hash: str | None = None,
) -> User | None:
    """Change what is given; None if the user doesn't exist."""
    user = await session.get(User, user_id, with_for_update=True)
    if user is None:
        return None
    if is_active is not None:
        user.is_active = is_active
    if password_hash is not None:
        user.password_hash = password_hash
    await session.flush()
    return user
