"""Dashboard users: roles, session login, the admin API by session, the read
APIs and developers' self-service keys."""

import asyncio
import secrets
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError

from mock_provider.app import create_app as create_mock_app
from tests.helpers import (
    ADMIN,
    TEST_PEPPER,
    TEST_PROVIDERS,
    MemoryLedger,
    issue_key,
    use_csrf_token,
)
from tests.integration.test_auth import CHAT, assert_error, bearer
from tollgate.auth.passwords import hash_password
from tollgate.config import DEV_SESSION_SECRET, Settings
from tollgate.db import users
from tollgate.db.models import User
from tollgate.db.session import create_engine, create_sessionmaker
from tollgate.main import create_app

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
async def dashboard(*, postgres_ledger: bool = False, **settings: Any) -> AsyncIterator[FastAPI]:
    """A gateway with login enabled, on the suite's Postgres and Redis; its
    usage goes to the Postgres ledger only if asked."""
    settings.setdefault("session_secret", SESSION_SECRET)
    app = create_app(
        Settings(providers_config=TEST_PROVIDERS, **settings),
        upstream_transport=httpx.ASGITransport(app=create_mock_app(env={})),
        ledger=None if postgres_ledger else MemoryLedger(),
    )
    async with app.router.lifespan_context(app):
        yield app


def client_for(app: FastAPI) -> httpx.AsyncClient:
    """A client with its own cookie jar, over HTTPS (the session cookie is
    Secure outside DEV_MODE), from an address of its own: failed logins are
    counted per address (auth/login.py), in the suite's one Redis."""
    address = f"10.{secrets.randbelow(256)}.{secrets.randbelow(256)}.{secrets.randbelow(254) + 1}"
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=(address, 50000)), base_url="https://t"
    )


@asynccontextmanager
async def browser(**settings: Any) -> AsyncIterator[httpx.AsyncClient]:
    async with dashboard(**settings) as app, client_for(app) as client:
        yield client


@asynccontextmanager
async def logged_in(app: FastAPI, user: User) -> AsyncIterator[httpx.AsyncClient]:
    async with client_for(app) as client:
        assert (await login(client, user.email)).status_code == 200
        yield client


async def login(client: httpx.AsyncClient, email: str, password: str = PASSWORD) -> httpx.Response:
    r = await client.post("/auth/login", json={"email": email, "password": password})
    if r.status_code == 200:
        use_csrf_token(client, r)
    return r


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


# --- developer self-service ------------------------------------------------------


async def test_developer_issues_uses_and_revokes_a_key() -> None:
    developer = await make_developer()
    async with dashboard() as app, logged_in(app, developer) as dev:
        r = await dev.post("/me/keys", json={"name": "laptop"})
        assert r.status_code == 201, r.text
        issued = r.json()
        assert set(issued) == {"id", "tenant_id", "name", "key_prefix", "created_at", "key"}
        assert issued["tenant_id"] == str(developer.tenant_id)
        listed = (await dev.get("/me/keys")).json()
        mine = [k for k in listed if k["id"] == issued["id"]]
        assert mine and set(mine[0]) == {
            "id",
            "name",
            "key_prefix",
            "created_at",
            "last_used_at",
            "revoked_at",
        }
        chat = await dev.post("/v1/chat/completions", json=CHAT, headers=bearer(issued["key"]))
        assert chat.status_code == 200, chat.text

        assert (await dev.delete(f"/me/keys/{issued['id']}")).status_code == 204
        chat = await dev.post("/v1/chat/completions", json=CHAT, headers=bearer(issued["key"]))
        assert_error(chat, 401, "invalid_api_key")
        assert issued["id"] not in [k["id"] for k in (await dev.get("/me/keys")).json()]


async def test_a_tenant_has_at_most_ten_active_keys() -> None:
    developer = await make_developer()  # its tenant has one key already
    async with dashboard() as app, logged_in(app, developer) as dev:
        for _ in range(9):
            assert (await dev.post("/me/keys")).status_code == 201
        assert_error(await dev.post("/me/keys"), 409, "too_many_keys")


async def test_developer_cannot_reach_another_tenant() -> None:
    developer = await make_developer()
    other = await issue_key()
    async with dashboard() as app, logged_in(app, developer) as dev:
        assert_error(await dev.delete(f"/me/keys/{other.key.id}"), 404, "key_not_found")
        assert_error(await dev.delete(f"/me/keys/{uuid.uuid4()}"), 404, "key_not_found")
        r = await dev.post("/v1/chat/completions", json=CHAT, headers=bearer(other.raw_key))
        assert r.status_code == 200  # still works
        r = await dev.get(f"/admin/tenants/{other.key.tenant_id}/usage")
        assert_error(r, 403, "forbidden")


async def test_roles_keep_to_their_own_apis() -> None:
    developer, admin = await make_developer(), await make_user("admin")
    async with (
        dashboard() as app,
        logged_in(app, developer) as dev,
        logged_in(app, admin) as adm,
    ):
        assert_error(await dev.get("/admin/tenants"), 403, "forbidden")
        new_user = {"email": "x@example.com", "password": PASSWORD, "role": "admin"}
        assert_error(await dev.post("/admin/users", json=new_user), 403, "forbidden")
        assert_error(await adm.get("/me/keys"), 403, "forbidden")
        async with client_for(app) as anonymous:
            assert_error(await anonymous.get("/me/keys"), 401, "not_logged_in")


async def test_admin_manages_users() -> None:
    tenant_id = (await issue_key()).key.tenant_id
    email = f"dev-{uuid.uuid4().hex[:12]}@example.com"
    developer = {"email": email, "password": PASSWORD, "role": "developer"}
    async with browser() as client:
        r = await client.post("/admin/users", json=developer, headers=ADMIN)
        assert_error(r, 400, "invalid_role_tenant")
        developer["tenant_id"] = str(tenant_id)
        r = await client.post("/admin/users", json=developer, headers=ADMIN)
        assert r.status_code == 201, r.text
        created = r.json()
        assert "password_hash" not in created and created["is_active"] is True
        r = await client.post(
            "/admin/users", json={**developer, "email": email.upper()}, headers=ADMIN
        )
        assert_error(r, 409, "user_exists")
        listed = (await client.get(f"/admin/users?tenant_id={tenant_id}", headers=ADMIN)).json()
        assert [u["email"] for u in listed] == [email]

        assert (await login(client, email)).status_code == 200
        r = await client.patch(
            f"/admin/users/{created['id']}", json={"is_active": False}, headers=ADMIN
        )
        assert r.status_code == 200 and r.json()["is_active"] is False
        assert_error(await client.get("/me/keys"), 401, "not_logged_in")  # session ended


# --- usage reports ---------------------------------------------------------------


async def eventually(client: httpx.AsyncClient, url: str, requests: int) -> dict[str, Any]:
    """The report at `url` once the ledger's batched writer has caught up."""
    for _ in range(100):
        body: dict[str, Any] = (await client.get(url)).json()
        if sum(g["requests"] for g in body["groups"]) >= requests:
            return body
        await asyncio.sleep(0.05)
    raise AssertionError(f"the ledger never showed {requests} requests: {body}")


async def test_usage_reports_agree() -> None:
    issued = await issue_key(monthly_budget_usd="10")
    other = await issue_key()
    tenant_id = issued.key.tenant_id
    developer = await make_user("developer", tenant_id=tenant_id)
    admin = await make_user("admin")
    async with (
        dashboard(postgres_ledger=True) as app,
        logged_in(app, developer) as dev,
        logged_in(app, admin) as adm,
    ):
        for key in (issued.raw_key, issued.raw_key, other.raw_key):
            r = await dev.post("/v1/chat/completions", json=CHAT, headers=bearer(key))
            assert r.status_code == 200, r.text
        await app.state.metering.wait_idle()

        mine = await eventually(dev, "/me/usage?group_by=day", 2)
        theirs = await eventually(adm, f"/admin/tenants/{tenant_id}/usage?group_by=day", 2)
        assert mine["groups"] == theirs["groups"]  # "to" defaults to each one's now
        (today,) = mine["groups"]
        assert (today["requests"], today["success_requests"], today["error_requests"]) == (2, 2, 0)
        assert today["prompt_tokens"] > 0 and today["completion_tokens"] > 0
        assert today["total_tokens"] == today["prompt_tokens"] + today["completion_tokens"]

        by_key = (await dev.get("/me/usage?group_by=key")).json()["groups"]
        assert [(g["api_key_id"], g["key_prefix"]) for g in by_key] == [
            (str(issued.key.id), issued.key.key_prefix)
        ]
        tenant = (await adm.get(f"/admin/tenants/{tenant_id}")).json()
        spent = Decimal(tenant["month_to_date_spend_usd"])
        assert spent == Decimal(today["cost_usd"]) > 0
        assert Decimal(tenant["budget_remaining_usd"]) == Decimal("10") - spent
        assert (tenant["active_key_count"], tenant["developer_count"]) == (1, 1)
        me = (await dev.get("/me/tenant")).json()
        assert Decimal(me["month_to_date_spend_usd"]) == spent

        r = await adm.get("/admin/usage?from=2026-01-01T00:00:00Z&to=2025-12-01T00:00:00Z")
        assert_error(r, 400, "invalid_usage_range")
        r = await adm.get("/admin/usage?from=2026-01-01T00:00:00Z&to=2026-06-01T00:00:00Z")
        assert_error(r, 400, "invalid_usage_range")
