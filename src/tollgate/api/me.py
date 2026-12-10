"""Developer self-service: a logged-in developer's own tenant, its keys and its
usage. Every route needs the developer role (an admin gets 403 and uses
/admin). A developer can issue and revoke their tenant's keys, and nothing
else: no route here changes limits, budgets or allowed models.
"""

import uuid
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Body, Depends, Response, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tollgate.api.admin.common import invalidate_cached_keys, not_found
from tollgate.api.admin.keys import IssuedKeyOut, KeyIn, KeyOut, issued_key_out
from tollgate.api.admin.tenants import budget_remaining
from tollgate.api.admin.usage import From, TenantGroupBy, To, UsageOut, usage_out
from tollgate.auth.cache import KeyCache
from tollgate.auth.users import developer_tenant_id, require_role
from tollgate.config import Settings
from tollgate.db import tenants
from tollgate.db.models import Tenant, User
from tollgate.deps import get_key_cache, get_sessions, get_settings
from tollgate.errors import TollgateError
from tollgate.usage import report

router = APIRouter(prefix="/me")

# A tenant's unrevoked keys, at most, for keys a developer issues.
MAX_ACTIVE_KEYS = 10

Developer = Annotated[User, Depends(require_role("developer"))]
Sessions = Annotated[async_sessionmaker[AsyncSession], Depends(get_sessions)]


class MyTenantOut(BaseModel):
    """The developer's tenant. Spend is from the ledger, which can lag the
    budget check by up to LEDGER_FLUSH_INTERVAL_S (usage/report.py)."""

    name: str
    rpm_limit: int
    tpm_limit: int
    monthly_budget_usd: Decimal | None  # None: unlimited
    month_to_date_spend_usd: Decimal
    budget_remaining_usd: Decimal | None
    allowed_models: list[str] | None  # None: every model


@router.get("/tenant")
async def my_tenant(developer: Developer, sessions: Sessions) -> MyTenantOut:
    tenant_id = developer_tenant_id(developer)
    async with sessions() as session:
        tenant = await session.get(Tenant, tenant_id)
        if tenant is None:  # deleted since: the user goes with it (ON DELETE CASCADE)
            raise not_found("tenant", "tenant_not_found")
        spent = await report.month_to_date_spend(session, tenant_id)
    return MyTenantOut(
        name=tenant.name,
        rpm_limit=tenant.rpm_limit,
        tpm_limit=tenant.tpm_limit,
        monthly_budget_usd=tenant.monthly_budget_usd,
        month_to_date_spend_usd=spent,
        budget_remaining_usd=budget_remaining(tenant.monthly_budget_usd, spent),
        allowed_models=tenant.allowed_models,
    )


@router.get("/keys")
async def my_keys(
    developer: Developer, sessions: Sessions, include_revoked: bool = False
) -> list[KeyOut]:
    async with sessions() as session:
        keys = await tenants.list_api_keys(
            session, developer_tenant_id(developer), include_revoked=include_revoked
        )
    return [KeyOut.model_validate(key) for key in keys]


@router.post("/keys", status_code=status.HTTP_201_CREATED)
async def create_my_key(
    developer: Developer,
    sessions: Sessions,
    settings: Annotated[Settings, Depends(get_settings)],
    body: Annotated[KeyIn | None, Body()] = None,
) -> IssuedKeyOut:
    """A key for the developer's own tenant, shown this once."""
    tenant_id = developer_tenant_id(developer)
    async with sessions() as session, session.begin():
        if await tenants.lock_tenant_and_count_active_keys(session, tenant_id) >= MAX_ACTIVE_KEYS:
            raise TollgateError(
                409,
                f"Your tenant already has {MAX_ACTIVE_KEYS} active keys; revoke one first.",
                "invalid_request_error",
                "too_many_keys",
            )
        issued = await tenants.create_api_key(
            session,
            tenant_id,
            pepper=settings.key_pepper.get_secret_value(),
            name=body.name if body else None,
        )
    if issued is None:
        raise not_found("tenant", "tenant_not_found")
    return issued_key_out(issued)


@router.delete("/keys/{key_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_my_key(
    key_id: uuid.UUID,
    developer: Developer,
    sessions: Sessions,
    cache: Annotated[KeyCache, Depends(get_key_cache)],
) -> Response:
    """Revoke one of the tenant's keys, on every replica, as the admin API does.
    Another tenant's key is 404, as if it didn't exist."""
    tenant_id = developer_tenant_id(developer)
    async with sessions() as session, session.begin():
        key = await tenants.get_api_key(session, key_id)
        if key is None or key.tenant_id != tenant_id:
            raise not_found("API key", "key_not_found")
        key = await tenants.revoke_api_key(session, key_id)
    assert key is not None  # found above, in the same transaction
    # Also for a key already revoked: a retry after a failed invalidation.
    await invalidate_cached_keys(cache, str(tenant_id), key_hash=key.key_hash)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/usage")
async def my_usage(
    developer: Developer,
    sessions: Sessions,
    start: From = None,
    end: To = None,
    group_by: TenantGroupBy = "day",
) -> UsageOut:
    """The tenant's usage, in the admin report's shape."""
    async with sessions() as session:
        return await usage_out(session, developer_tenant_id(developer), start, end, group_by)
