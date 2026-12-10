"""The dashboard's pages (Jinja2, with HTMX for partial updates).

Pages never call the gateway's HTTP API: they call the same functions the JSON
routes do, often the route functions themselves, so the dashboard and the API
validate, invalidate cached keys and fail the same way. Their errors are
OpenAI-shaped JSON, which static/app.js shows as a toast.
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel, ValidationError
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.datastructures import FormData

from tollgate.api import me as me_api
from tollgate.api.admin import keys as admin_keys
from tollgate.api.admin import tenants as admin_tenants
from tollgate.api.admin import users as admin_users
from tollgate.api.admin.common import not_found
from tollgate.auth.cache import KeyCache
from tollgate.auth.csrf import verify_csrf
from tollgate.auth.login import log_in
from tollgate.auth.users import developer_tenant_id, session_user, sessions_enabled
from tollgate.config import Settings
from tollgate.db import tenants, users
from tollgate.db.models import User
from tollgate.deps import get_key_cache, get_redis, get_router, get_sessions, get_settings
from tollgate.errors import TollgateError
from tollgate.routing.router import Router
from tollgate.usage import report
from tollgate.web.pages import Admin, Developer, home, safe_next
from tollgate.web.templating import TENANT_CHANGED, render, toast

router = APIRouter(include_in_schema=False)

Sessions = Annotated[async_sessionmaker[AsyncSession], Depends(get_sessions)]
RouterDep = Annotated[Router, Depends(get_router)]
Cache = Annotated[KeyCache, Depends(get_key_cache)]
SettingsDep = Annotated[Settings, Depends(get_settings)]

CHART_DAYS = 30
TOP_TENANTS = 10
FIELD_LABELS = {
    "name": "Name",
    "rpm_limit": "RPM limit",
    "tpm_limit": "TPM limit",
    "monthly_budget_usd": "Monthly budget",
    "allowed_models": "Allowed models",
    "email": "Email",
    "password": "Password",
}


# --- helpers -------------------------------------------------------------------


def _text(form: FormData, name: str) -> str:
    value = form.get(name)
    return value.strip() if isinstance(value, str) else ""


def _validated[M: BaseModel](model: type[M], data: dict[str, Any]) -> M:
    """The form's data as the JSON API's own model, or a 400 naming the field."""
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        error = exc.errors()[0]
        field = str(error["loc"][0]) if error["loc"] else ""
        label = FIELD_LABELS.get(field, field.replace("_", " ").capitalize())
        message = f"{label}: {error['msg']}" if label else str(error["msg"])
        raise TollgateError(400, message, "invalid_request_error", "invalid_form") from exc


def _tenant_fields(form: FormData) -> dict[str, Any]:
    """A tenant form's limits. An empty budget is unlimited; no models
    selected allows every model."""
    return {
        "rpm_limit": _text(form, "rpm_limit"),
        "tpm_limit": _text(form, "tpm_limit"),
        "monthly_budget_usd": _text(form, "monthly_budget_usd") or None,
        "allowed_models": [m for m in form.getlist("allowed_models") if isinstance(m, str)] or None,
        "cache_enabled": form.get("cache_enabled") is not None,
    }


@dataclass(frozen=True)
class Window:
    """The last CHART_DAYS UTC days, today included."""

    start: datetime
    end: datetime
    days: list[date]


def _window() -> Window:
    now = datetime.now(UTC)
    first = now.date() - timedelta(days=CHART_DAYS - 1)
    days = [first + timedelta(days=i) for i in range(CHART_DAYS)]
    return Window(datetime.combine(first, time(), UTC), now, days)


def _month() -> tuple[datetime, datetime]:
    """This UTC month so far."""
    start, _ = report.current_month_bounds()
    return start, max(datetime.now(UTC), start + timedelta(microseconds=1))


def _daily_chart(groups: list[report.UsageGroup], window: Window) -> dict[str, Any]:
    by_day = {g.day: g for g in groups}
    return {
        "type": "line",
        "labels": [d.strftime("%b %d") for d in window.days],
        "datasets": [
            {
                "label": "Requests",
                "data": [by_day[d].requests if d in by_day else 0 for d in window.days],
                "axis": "y",
            },
            {
                "label": "Cost (USD)",
                "data": [float(by_day[d].cost_usd) if d in by_day else 0 for d in window.days],
                "axis": "y1",
            },
        ],
    }


def _total(groups: list[report.UsageGroup]) -> report.UsageGroup:
    (total,) = groups  # an ungrouped report is one row
    return total


async def _provider_states(router_: Router) -> list[Any] | None:
    try:
        return list(await router_.breakers.states(router_.registry.providers))
    except (RedisError, OSError, TimeoutError):
        return None


def _models(router_: Router) -> list[str]:
    return sorted(router_.registry.models)


# --- login -------------------------------------------------------------------------


@router.get("/")
async def root(request: Request, sessions: Sessions) -> Response:
    user = await session_user(request, sessions)
    return RedirectResponse(home(user) if user else "/login", status_code=303)


@router.get("/login")
async def login_page(request: Request, sessions: Sessions, next: str | None = None) -> Response:
    user = await session_user(request, sessions)
    if user is not None:
        return RedirectResponse(safe_next(next) or home(user), status_code=303)
    error = None if sessions_enabled(request) else "Login is disabled: SESSION_SECRET is not set."
    return render(request, "login.html", next=safe_next(next) or "", error=error, email="")


@router.post("/login")
async def login_submit(
    request: Request,
    sessions: Sessions,
    redis: Annotated[Redis, Depends(get_redis)],
    settings: SettingsDep,
) -> Response:
    form = await request.form()
    email, password = _text(form, "email"), form.get("password")
    next_ = safe_next(_text(form, "next"))
    try:
        if not email or not isinstance(password, str) or not password:
            raise TollgateError(401, "", "invalid_request_error", "invalid_credentials")
        user = await log_in(
            request, email[:320], password[:1024], sessions=sessions, redis=redis, settings=settings
        )
    except TollgateError as exc:
        messages = {
            "invalid_credentials": "Invalid email or password.",
            "too_many_login_attempts": "Too many failed attempts. Please wait a few minutes "
            "and try again.",
            "login_disabled": "Login is disabled: SESSION_SECRET is not set.",
        }
        error = messages.get(exc.code or "", "Login is temporarily unavailable. Try again shortly.")
        return render(
            request,
            "login.html",
            status_code=exc.status_code,
            headers=exc.headers,
            next=next_ or "",
            error=error,
            email=email,
        )
    return RedirectResponse(next_ or home(user), status_code=303)


@router.post("/logout")
async def logout(request: Request, sessions: Sessions) -> Response:
    if await session_user(request, sessions) is not None:
        await verify_csrf(request)
    if sessions_enabled(request):
        request.session.clear()
    return RedirectResponse("/login", status_code=303)


# --- admin: overview ---------------------------------------------------------------


@router.get("/dash/admin")
async def admin_overview(
    request: Request, admin: Admin, sessions: Sessions, router_: RouterDep
) -> HTMLResponse:
    month_start, month_end = _month()
    window = _window()
    async with sessions() as session:
        month = _total(await report.usage_report(session, None, month_start, month_end, "none"))
        daily = await report.usage_report(session, None, window.start, window.end, "day")
        by_tenant = await report.usage_report(session, None, month_start, month_end, "tenant")
        tenant_count = len(await tenants.tenant_summaries(session))
    top = by_tenant[:TOP_TENANTS]
    return render(
        request,
        "admin_overview.html",
        admin,
        month=month,
        month_label=month_start.strftime("%B %Y"),
        tenant_count=tenant_count,
        error_rate=month.error_requests / month.requests if month.requests else 0.0,
        daily_chart=_daily_chart(daily, window),
        tenant_chart={
            "type": "bar",
            "labels": [g.tenant_name or str(g.tenant_id)[:8] for g in top],
            "datasets": [{"label": "Cost (USD)", "data": [float(g.cost_usd) for g in top]}],
        },
        providers=await _provider_states(router_),
    )


@router.get("/dash/admin/providers")
async def admin_providers(request: Request, admin: Admin, router_: RouterDep) -> HTMLResponse:
    return render(
        request, "partials/providers.html", admin, providers=await _provider_states(router_)
    )


# --- admin: tenants ----------------------------------------------------------------


async def _newest_first(sessions: Sessions) -> list[admin_tenants.TenantSummaryOut]:
    """Newest first: a tenant just created shows at the top."""
    async with sessions() as session:
        return list(reversed(await admin_tenants.summaries(session)))


async def _tenants_table(request: Request, admin: User, sessions: Sessions) -> HTMLResponse:
    rows = await _newest_first(sessions)
    return render(request, "partials/tenants_table.html", admin, tenants=rows)


@router.get("/dash/admin/tenants")
async def admin_tenants_page(
    request: Request, admin: Admin, sessions: Sessions, router_: RouterDep
) -> HTMLResponse:
    rows = await _newest_first(sessions)
    return render(request, "admin_tenants.html", admin, tenants=rows, models=_models(router_))


@router.post("/dash/admin/tenants")
async def admin_create_tenant(
    request: Request, admin: Admin, sessions: Sessions, router_: RouterDep
) -> HTMLResponse:
    form = await request.form()
    body = _validated(admin_tenants.TenantIn, {"name": _text(form, "name"), **_tenant_fields(form)})
    created = await admin_tenants.create_tenant(body, sessions, router_)
    response = await _tenants_table(request, admin, sessions)
    response.headers.update(toast(f"Tenant {created.name} created."))
    return response


async def _tenant_summary(
    session: AsyncSession, tenant_id: uuid.UUID
) -> admin_tenants.TenantSummaryOut:
    found = await admin_tenants.summaries(session, tenant_id)
    if not found:
        raise not_found("tenant", "tenant_not_found")
    return found[0]


@router.get("/dash/admin/tenants/{tenant_id}")
async def admin_tenant_page(
    request: Request, tenant_id: uuid.UUID, admin: Admin, sessions: Sessions, router_: RouterDep
) -> HTMLResponse:
    window = _window()
    async with sessions() as session:
        found = await admin_tenants.summaries(session, tenant_id)
        if not found:
            return render(
                request,
                "error.html",
                admin,
                status_code=404,
                title="Tenant not found",
                message="It may have been deleted.",
                home="/dash/admin/tenants",
            )
        keys = await tenants.list_api_keys(session, tenant_id)
        developers = await users.list_users(session, tenant_id)
        daily = await report.usage_report(session, tenant_id, window.start, window.end, "day")
        by_model = await report.usage_report(session, tenant_id, window.start, window.end, "model")
        by_key = await report.usage_report(session, tenant_id, window.start, window.end, "key")
    return render(
        request,
        "admin_tenant.html",
        admin,
        tenant=found[0],
        models=_models(router_),
        keys=keys,
        new_key=None,
        keys_url=f"/dash/admin/tenants/{tenant_id}/keys",
        developers=developers,
        daily_chart=_daily_chart(daily, window),
        by_model=by_model,
        by_key=by_key,
    )


@router.get("/dash/admin/tenants/{tenant_id}/summary")
async def admin_tenant_summary(
    request: Request, tenant_id: uuid.UUID, admin: Admin, sessions: Sessions
) -> HTMLResponse:
    async with sessions() as session:
        tenant = await _tenant_summary(session, tenant_id)
    return render(request, "partials/tenant_summary.html", admin, tenant=tenant)


@router.patch("/dash/admin/tenants/{tenant_id}")
async def admin_update_tenant(
    request: Request,
    tenant_id: uuid.UUID,
    admin: Admin,
    sessions: Sessions,
    router_: RouterDep,
    cache: Cache,
) -> Response:
    """Saves, then shows the form again as saved (its "currently allowed"
    models included)."""
    body = _validated(admin_tenants.TenantPatch, _tenant_fields(await request.form()))
    tenant = await admin_tenants.update_tenant(tenant_id, body, sessions, router_, cache)
    return render(
        request,
        "partials/tenant_form.html",
        admin,
        tenant=tenant,
        models=_models(router_),
        headers=toast("Tenant saved.", also=TENANT_CHANGED),
    )


async def _keys_partial(
    request: Request, user: User, sessions: Sessions, tenant_id: uuid.UUID, url: str, **extra: Any
) -> HTMLResponse:
    async with sessions() as session:
        keys = await tenants.list_api_keys(session, tenant_id)
    return render(request, "partials/keys.html", user, keys=keys, keys_url=url, **extra)


@router.post("/dash/admin/tenants/{tenant_id}/keys")
async def admin_issue_key(
    request: Request, tenant_id: uuid.UUID, admin: Admin, sessions: Sessions, settings: SettingsDep
) -> HTMLResponse:
    body = _validated(admin_keys.KeyIn, {"name": _text(await request.form(), "name") or None})
    issued = await admin_keys.create_key(tenant_id, sessions, settings, body)
    url = f"/dash/admin/tenants/{tenant_id}/keys"
    response = await _keys_partial(request, admin, sessions, tenant_id, url, new_key=issued)
    response.headers.update(toast("Key issued: copy it now.", also=TENANT_CHANGED))
    return response


@router.delete("/dash/admin/tenants/{tenant_id}/keys/{key_id}")
async def admin_revoke_key(
    request: Request,
    tenant_id: uuid.UUID,
    key_id: uuid.UUID,
    admin: Admin,
    sessions: Sessions,
    cache: Cache,
) -> HTMLResponse:
    async with sessions() as session:
        key = await tenants.get_api_key(session, key_id)
    if key is None or key.tenant_id != tenant_id:
        raise not_found("API key", "key_not_found")
    await admin_keys.revoke_key(key_id, sessions, cache)
    url = f"/dash/admin/tenants/{tenant_id}/keys"
    response = await _keys_partial(request, admin, sessions, tenant_id, url)
    response.headers.update(toast(f"Key {key.key_prefix}… revoked.", also=TENANT_CHANGED))
    return response


@router.post("/dash/admin/tenants/{tenant_id}/developers")
async def admin_add_developer(
    request: Request, tenant_id: uuid.UUID, admin: Admin, sessions: Sessions
) -> HTMLResponse:
    form = await request.form()
    body = _validated(
        admin_users.UserIn,
        {
            "email": _text(form, "email"),
            "password": form.get("password") or "",
            "role": "developer",
            "tenant_id": str(tenant_id),
        },
    )
    created = await admin_users.create_user(body, sessions)
    async with sessions() as session:
        developers = await users.list_users(session, tenant_id)
    return render(
        request,
        "partials/developers.html",
        admin,
        developers=developers,
        tenant_id=tenant_id,
        headers=toast(f"Developer {created.email} added.", also=TENANT_CHANGED),
    )


# --- admin: users ------------------------------------------------------------------


@router.get("/dash/admin/users")
async def admin_users_page(request: Request, admin: Admin, sessions: Sessions) -> HTMLResponse:
    async with sessions() as session:
        everyone = await users.list_users(session)
        names = {s.tenant.id: s.tenant.name for s in await tenants.tenant_summaries(session)}
    return render(request, "admin_users.html", admin, users=everyone, tenant_names=names)


@router.post("/dash/admin/users/{user_id}/active")
async def admin_set_active(
    request: Request, user_id: uuid.UUID, admin: Admin, sessions: Sessions
) -> HTMLResponse:
    active = _text(await request.form(), "is_active") == "true"
    if user_id == admin.id and not active:
        raise TollgateError(
            400, "You can't deactivate yourself.", "invalid_request_error", "invalid_form"
        )
    updated = await admin_users.update_user(
        user_id, admin_users.UserPatch(is_active=active), sessions
    )
    async with sessions() as session:
        user = await users.get_user(session, updated.id)
        names = {s.tenant.id: s.tenant.name for s in await tenants.tenant_summaries(session)}
    verb = "reactivated" if active else "deactivated"
    return render(
        request,
        "partials/user_row.html",
        admin,
        u=user,
        tenant_names=names,
        headers=toast(f"{updated.email} {verb}."),
    )


@router.post("/dash/admin/users/{user_id}/password")
async def admin_reset_password(
    request: Request, user_id: uuid.UUID, admin: Admin, sessions: Sessions
) -> Response:
    body = _validated(admin_users.UserPatch, {"password": (await request.form()).get("password")})
    updated = await admin_users.update_user(user_id, body, sessions)
    return Response(status_code=200, headers=toast(f"Password reset for {updated.email}."))


# --- developer -----------------------------------------------------------------------


async def _my_usage(session: AsyncSession, tenant_id: uuid.UUID) -> dict[str, Any]:
    month_start, month_end = _month()
    window = _window()
    month = _total(await report.usage_report(session, tenant_id, month_start, month_end, "none"))
    daily = await report.usage_report(session, tenant_id, window.start, window.end, "day")
    by_model = await report.usage_report(session, tenant_id, window.start, window.end, "model")
    return {
        "tenant": await _tenant_summary(session, tenant_id),
        "month": month,
        "month_label": month_start.strftime("%B %Y"),
        "daily_chart": _daily_chart(daily, window),
        "by_model": by_model,
    }


@router.get("/dash/me")
async def my_page(
    request: Request, developer: Developer, sessions: Sessions, router_: RouterDep
) -> HTMLResponse:
    tenant_id = developer_tenant_id(developer)
    async with sessions() as session:
        usage = await _my_usage(session, tenant_id)
        keys = await tenants.list_api_keys(session, tenant_id)
    allowed = usage["tenant"].allowed_models
    return render(
        request,
        "me.html",
        developer,
        **usage,
        keys=keys,
        new_key=None,
        keys_url="/dash/me/keys",
        base_url=str(request.base_url).rstrip("/") + "/v1",
        example_model=(allowed or _models(router_) or ["gpt-4o-mini"])[0],
    )


@router.get("/dash/me/usage")
async def my_usage(request: Request, developer: Developer, sessions: Sessions) -> HTMLResponse:
    async with sessions() as session:
        usage = await _my_usage(session, developer_tenant_id(developer))
    return render(request, "partials/me_usage.html", developer, **usage)


@router.post("/dash/me/keys")
async def my_create_key(
    request: Request, developer: Developer, sessions: Sessions, settings: SettingsDep
) -> HTMLResponse:
    body = _validated(admin_keys.KeyIn, {"name": _text(await request.form(), "name") or None})
    issued = await me_api.create_my_key(developer, sessions, settings, body)
    tenant_id = developer_tenant_id(developer)
    return await _keys_partial(
        request, developer, sessions, tenant_id, "/dash/me/keys", new_key=issued
    )


@router.delete("/dash/me/keys/{key_id}")
async def my_revoke_key(
    request: Request, key_id: uuid.UUID, developer: Developer, sessions: Sessions, cache: Cache
) -> HTMLResponse:
    await me_api.revoke_my_key(key_id, developer, sessions, cache)
    tenant_id = developer_tenant_id(developer)
    response = await _keys_partial(request, developer, sessions, tenant_id, "/dash/me/keys")
    response.headers.update(toast("Key revoked. It stops working on every replica at once."))
    return response
