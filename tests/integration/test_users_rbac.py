"""Dashboard users: roles, session login, and the admin API by session."""

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError

from tests.helpers import ADMIN, TEST_PEPPER, TEST_PROVIDERS, issue_key
from tests.integration.test_auth import assert_error, replica
from tollgate.auth.passwords import hash_password
from tollgate.config import DEV_SESSION_SECRET, Settings
from tollgate.db import users
from tollgate.db.models import User
from tollgate.db.session import create_engine, create_sessionmaker

SESSION_SECRET = "integration-suite-session-secret"
PASSWORD = "correct horse battery"
# One hash for every user here: argon2 is slow on purpose.
PASSWORD_HASH = hash_password(PASSWORD)


async def make_user(
    role: str, *, tenant_id: uuid.UUID | None = None, is_active: bool = True
) -> User:
    engine = create_engine(Settings(providers_config=TEST_PROVIDERS))
    try:
        async with create_sessionmaker(engine)() as session, session.begin():
            user = await users.create_user(
                session,
                email=f"User-{uuid.uuid4().hex[:12]}@Example.com",
                password_hash=PASSWORD_HASH,
                role=role,
                tenant_id=tenant_id,
            )
            user.is_active = is_active
            return user
    finally:
        await engine.dispose()


async def get_user(user_id: uuid.UUID) -> User | None:
    engine = create_engine(Settings(providers_config=TEST_PROVIDERS))
    try:
        async with create_sessionmaker(engine)() as session:
            return await users.get_user(session, user_id)
    finally:
        await engine.dispose()


async def make_developer() -> User:
    issued = await issue_key()
    return await make_user("developer", tenant_id=issued.key.tenant_id)


@asynccontextmanager
async def browser(**settings: Any) -> AsyncIterator[httpx.AsyncClient]:
    """A client with a cookie jar, over HTTPS (the session cookie is Secure
    outside DEV_MODE), talking to a gateway with login enabled."""
    settings.setdefault("session_secret", SESSION_SECRET)
    async with (
        replica(**settings) as (app, _),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://t") as client,
    ):
        yield client


async def login(client: httpx.AsyncClient, email: str, password: str = PASSWORD) -> httpx.Response:
    return await client.post("/auth/login", json={"email": email, "password": password})


def tenant_body() -> dict[str, str]:
    return {"name": f"rbac-{uuid.uuid4().hex[:12]}"}


# --- login ---------------------------------------------------------------------


async def test_login_sets_a_session_cookie() -> None:
    user = await make_user("admin")
    async with browser() as client:
        r = await login(client, user.email.upper())  # emails match whatever their case
    assert r.status_code == 200, r.text
    assert r.json() == {"id": str(user.id), "email": user.email, "role": "admin", "tenant_id": None}
    cookie = r.headers["set-cookie"]
    assert cookie.startswith("tollgate_session=")
    attributes = {part.strip().lower() for part in cookie.split(";")[1:]}
    assert {"httponly", "samesite=lax", "secure", "max-age=28800"} <= attributes
    reloaded = await get_user(user.id)
    assert reloaded is not None and reloaded.last_login_at is not None


async def test_dev_mode_cookie_is_not_secure() -> None:
    user = await make_user("admin")
    async with browser(dev_mode=True) as client:
        r = await login(client, user.email)
    assert r.status_code == 200
    assert "secure" not in r.headers["set-cookie"].lower()


@pytest.mark.parametrize("case", ["wrong password", "unknown email", "deactivated"])
async def test_bad_credentials_all_look_the_same(case: str) -> None:
    user = await make_user("admin", is_active=case != "deactivated")
    email = f"nobody-{uuid.uuid4().hex}@example.com" if case == "unknown email" else user.email
    password = "not the password" if case == "wrong password" else PASSWORD
    async with browser() as client:
        r = await login(client, email, password)
    assert_error(r, 401, "invalid_credentials")
    assert r.json()["error"]["message"] == "Invalid email or password."
    assert "set-cookie" not in r.headers


async def test_me_after_login_and_after_logout() -> None:
    user = await make_developer()
    async with browser() as client:
        assert_error(await client.get("/auth/me"), 401, "not_logged_in")
        assert (await login(client, user.email)).status_code == 200
        r = await client.get("/auth/me")
        assert r.status_code == 200
        assert r.json() == {
            "id": str(user.id),
            "email": user.email,
            "role": "developer",
            "tenant_id": str(user.tenant_id),
        }
        assert (await client.post("/auth/logout")).status_code == 204
        assert_error(await client.get("/auth/me"), 401, "not_logged_in")


async def test_login_disabled_without_a_session_secret() -> None:
    user = await make_user("admin")
    async with browser(session_secret=None) as client:
        assert_error(await login(client, user.email), 503, "login_disabled")


def test_development_session_secret_needs_dev_mode() -> None:
    with pytest.raises(ValidationError, match="SESSION_SECRET"):
        Settings(key_pepper=TEST_PEPPER, session_secret=DEV_SESSION_SECRET)  # type: ignore[arg-type]


# --- the admin API by role ---------------------------------------------------


async def test_admin_session_can_create_tenants() -> None:
    user = await make_user("admin")
    async with browser() as client:
        assert (await login(client, user.email)).status_code == 200
        r = await client.post("/admin/tenants", json=tenant_body())
    assert r.status_code == 201, r.text


async def test_admin_session_works_without_an_admin_token() -> None:
    user = await make_user("admin")
    async with browser(admin_token=None) as client:
        assert (await login(client, user.email)).status_code == 200
        r = await client.post("/admin/tenants", json=tenant_body())
        assert r.status_code == 201, r.text
        # The bearer path is still the one disabled.
        r = await client.post("/admin/tenants", json=tenant_body(), headers=ADMIN)
        assert_error(r, 503, "admin_disabled")


async def test_developer_session_is_forbidden_the_admin_api() -> None:
    user = await make_developer()
    async with browser() as client:
        assert (await login(client, user.email)).status_code == 200
        r = await client.post("/admin/tenants", json=tenant_body())
    assert_error(r, 403, "forbidden")


async def test_admin_token_still_works_without_a_session() -> None:
    async with browser() as client:
        r = await client.post("/admin/tenants", json=tenant_body(), headers=ADMIN)
    assert r.status_code == 201, r.text


async def test_logged_out_admin_session_is_refused() -> None:
    user = await make_user("admin")
    async with browser() as client:
        assert (await login(client, user.email)).status_code == 200
        assert (await client.post("/auth/logout")).status_code == 204
        r = await client.post("/admin/tenants", json=tenant_body())
    assert_error(r, 401, "invalid_admin_token")


# --- the schema ------------------------------------------------------------------


@pytest.mark.parametrize("role", ["admin", "developer"])
async def test_database_rejects_a_role_with_the_wrong_tenant(role: str) -> None:
    """An admin with a tenant, or a developer without one (ck_users_role_tenant)."""
    tenant_id = (await issue_key()).key.tenant_id if role == "admin" else None
    with pytest.raises(IntegrityError, match="ck_users_role_tenant"):
        await make_user(role, tenant_id=tenant_id)
