"""The web dashboard: page access by role, the HTML login, CSRF protection,
the login rate limit, static files, and the pages' own writes."""

import re
import uuid

import httpx

from tests.helpers import ADMIN
from tests.integration.test_auth import CHAT, assert_error, bearer
from tests.integration.test_users_rbac import (
    PASSWORD,
    client_for,
    dashboard,
    logged_in,
    login,
    make_developer,
    make_user,
)


def page_csrf_token(page: httpx.Response) -> str:
    match = re.search(r'<meta name="csrf-token" content="([^"]+)">', page.text)
    assert match, page.text
    return match.group(1)


async def test_pages_need_login_and_the_right_role() -> None:
    developer, admin = await make_developer(), await make_user("admin")
    async with dashboard() as app:
        async with client_for(app) as anonymous:
            r = await anonymous.get("/dash/admin")
            assert (r.status_code, r.headers["location"]) == (303, "/login?next=/dash/admin")
            assert (await anonymous.get("/")).headers["location"] == "/login"
            assert (await anonymous.get("/login")).status_code == 200
        async with logged_in(app, developer) as dev:
            r = await dev.get("/dash/admin")
            assert r.status_code == 403
            assert r.headers["content-type"].startswith("text/html")
            assert "Not allowed" in r.text
            assert (await dev.get("/")).headers["location"] == "/dash/me"
        async with logged_in(app, admin) as adm:
            r = await adm.get("/dash/admin")
            assert r.status_code == 200
            assert 'id="kpis"' in r.text
            assert r.headers["cache-control"] == "no-store"
            for page in ("/dash/admin/tenants", "/dash/admin/users", "/dash/admin/providers"):
                assert (await adm.get(page)).status_code == 200, page
            assert (await adm.get("/dash/me")).status_code == 403


async def test_html_login_logout_and_next() -> None:
    admin = await make_user("admin")
    async with dashboard() as app, client_for(app) as client:
        form = {"email": admin.email, "password": "wrong password", "next": "/dash/admin/users"}
        r = await client.post("/login", data=form)
        assert r.status_code == 401
        assert "Invalid email or password." in r.text
        # Only paths on this site: anything else goes to the user's home page.
        r = await client.post("/login", data={**form, "password": PASSWORD, "next": "//evil.test/"})
        assert (r.status_code, r.headers["location"]) == (303, "/dash/admin")
        r = await client.post("/login", data={**form, "password": PASSWORD})
        assert r.headers["location"] == "/dash/admin/users"
        page = await client.get("/dash/admin/users")
        assert page.status_code == 200 and admin.email in page.text

        assert_error(await client.post("/logout"), 403, "csrf_failed")
        r = await client.post("/logout", data={"csrf_token": page_csrf_token(page)})
        assert (r.status_code, r.headers["location"]) == (303, "/login")
        assert (await client.get("/dash/admin")).status_code == 303


async def test_csrf_guards_writes_a_session_authenticates() -> None:
    developer, admin = await make_developer(), await make_user("admin")
    async with dashboard() as app:
        async with logged_in(app, developer) as dev:
            token = dev.headers.pop("X-CSRF-Token")
            assert_error(await dev.post("/me/keys"), 403, "csrf_failed")
            r = await dev.post("/me/keys", headers={"X-CSRF-Token": "not-the-token"})
            assert_error(r, 403, "csrf_failed")
            assert_error(await dev.post("/dash/me/keys", data={"name": "x"}), 403, "csrf_failed")
            r = await dev.post("/me/keys", headers={"X-CSRF-Token": token})
            assert r.status_code == 201, r.text
        async with logged_in(app, admin) as adm:
            adm.headers.pop("X-CSRF-Token")
            r = await adm.post("/admin/tenants", json={"name": f"csrf-{uuid.uuid4().hex[:8]}"})
            assert_error(r, 403, "csrf_failed")
        async with client_for(app) as script:  # a bearer token needs no CSRF token
            r = await script.post(
                "/admin/tenants", json={"name": f"csrf-{uuid.uuid4().hex[:8]}"}, headers=ADMIN
            )
            assert r.status_code == 201, r.text


async def test_failed_logins_are_rate_limited() -> None:
    user = await make_user("admin")
    async with dashboard() as app, client_for(app) as client:
        wrong = {"email": user.email, "password": "wrong password"}
        for _ in range(5):
            assert_error(await client.post("/auth/login", json=wrong), 401, "invalid_credentials")
        r = await client.post("/auth/login", json=wrong)
        assert_error(r, 429, "too_many_login_attempts")
        assert 0 < int(r.headers["retry-after"]) <= 300
        # Checked before the password: the right one is refused too, here and in the form.
        r = await client.post("/auth/login", json={**wrong, "password": PASSWORD})
        assert_error(r, 429, "too_many_login_attempts")
        r = await client.post("/login", data={**wrong, "password": PASSWORD})
        assert r.status_code == 429 and "Too many failed attempts" in r.text
        async with client_for(app) as elsewhere:  # another address isn't affected
            assert (await login(elsewhere, user.email)).status_code == 200


async def test_static_files_are_served() -> None:
    async with dashboard() as app, client_for(app) as client:
        for path in (
            "/static/vendor/htmx-2.0.11.min.js",
            "/static/vendor/chart-4.6.3.umd.min.js",
            "/static/vendor/pico-2.1.1.min.css",
            "/static/app.js",
            "/static/app.css",
        ):
            r = await client.get(path)
            assert r.status_code == 200, path
            assert len(r.content) > 1000, path


async def test_developer_page_shows_a_new_key_once() -> None:
    developer = await make_developer()
    async with dashboard() as app, logged_in(app, developer) as dev:
        page = await dev.get("/dash/me")
        assert page.status_code == 200
        assert 'base_url="https://t/v1"' in page.text  # the Quickstart, for this host
        r = await dev.post("/dash/me/keys", data={"name": "demo"})
        assert r.status_code == 200, r.text
        assert "This key will not be shown again." in r.text
        match = re.search(r'id="new-key-value">([^<]+)<', r.text)
        assert match
        raw_key = match.group(1)
        assert raw_key not in (await dev.get("/dash/me")).text
        assert (await dev.get("/dash/me/usage")).status_code == 200

        chat = await dev.post("/v1/chat/completions", json=CHAT, headers=bearer(raw_key))
        assert chat.status_code == 200
        (key,) = [k for k in (await dev.get("/me/keys")).json() if k["name"] == "demo"]
        r = await dev.delete(f"/dash/me/keys/{key['id']}")
        assert r.status_code == 200 and "revoked" in r.headers["hx-trigger"]
        chat = await dev.post("/v1/chat/completions", json=CHAT, headers=bearer(raw_key))
        assert_error(chat, 401, "invalid_api_key")


async def test_admin_pages_write_through_the_api_code() -> None:
    admin = await make_user("admin")
    name = f"dash-{uuid.uuid4().hex[:8]}"
    async with dashboard() as app, logged_in(app, admin) as adm:
        form = {"name": name, "rpm_limit": "60", "tpm_limit": "1000", "monthly_budget_usd": "5"}
        r = await adm.post("/dash/admin/tenants", data={**form, "rpm_limit": "0"})
        assert_error(r, 400, "invalid_form")
        r = await adm.post(
            "/dash/admin/tenants",
            data={**form, "allowed_models": ["gpt-4o-mini"], "cache_enabled": "on"},
        )
        assert r.status_code == 200 and name in r.text
        (tenant,) = [t for t in (await adm.get("/admin/tenants")).json() if t["name"] == name]
        assert (tenant["allowed_models"], tenant["cache_enabled"]) == (["gpt-4o-mini"], True)
        tenant_url = f"/dash/admin/tenants/{tenant['id']}"
        assert (await adm.get(tenant_url)).status_code == 200

        r = await adm.patch(
            tenant_url, data={"rpm_limit": "120", "tpm_limit": "1000", "monthly_budget_usd": ""}
        )
        assert r.status_code == 200 and "tenant-changed" in r.headers["hx-trigger"]
        assert "Currently allowed:" in r.text and "all models" in r.text  # the form, as saved
        tenant = (await adm.get(f"/admin/tenants/{tenant['id']}")).json()
        assert tenant["rpm_limit"] == 120
        assert (tenant["monthly_budget_usd"], tenant["allowed_models"]) == (None, None)
        assert tenant["cache_enabled"] is False

        r = await adm.post(f"{tenant_url}/keys", data={"name": "ci"})
        assert "This key will not be shown again." in r.text
        assert "tenant-changed" in r.headers["hx-trigger"]  # the page's tiles reload
        email = f"dev-{uuid.uuid4().hex[:8]}@example.com"
        r = await adm.post(f"{tenant_url}/developers", data={"email": email, "password": PASSWORD})
        assert r.status_code == 200 and email in r.text
        assert "tenant-changed" in r.headers["hx-trigger"]
        tiles = await adm.get(f"{tenant_url}/summary")
        assert "of unlimited budget" in tiles.text
        assert email in (await adm.get("/dash/admin/users")).text
