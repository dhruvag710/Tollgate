"""Admin API: usage reports from the ledger (SPEC §6). The developer's own
report (api/me.py) has the same shape."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import Depends, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tollgate.api.admin.common import admin_router, not_found
from tollgate.db.models import Tenant
from tollgate.deps import get_sessions
from tollgate.usage import report

router = admin_router()

TenantGroupBy = Literal["day", "model", "key"]
OverviewGroupBy = Literal["day", "tenant", "model"]
# `from` is a Python keyword: the parameters are read by alias.
From = Annotated[datetime | None, Query(alias="from", description="UTC; default: to - 30 days")]
To = Annotated[datetime | None, Query(alias="to", description="UTC, exclusive; default: now")]


class UsageGroupOut(BaseModel):
    """One group's totals; only its own grouping's fields are set."""

    model_config = ConfigDict(from_attributes=True)

    day: date | None
    model: str | None
    api_key_id: uuid.UUID | None
    key_name: str | None
    key_prefix: str | None
    tenant_id: uuid.UUID | None
    tenant_name: str | None
    requests: int
    success_requests: int
    error_requests: int
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cost_usd: Decimal
    saved_cost_usd: Decimal
    cache_hits: int
    cache_hit_rate: float
    p50_latency_ms: float | None


class UsageOut(BaseModel):
    """Usage from the ledger, which lags requests by up to LEDGER_FLUSH_INTERVAL_S."""

    from_: datetime = Field(serialization_alias="from")
    to: datetime
    group_by: str
    groups: list[UsageGroupOut]


async def usage_out(
    session: AsyncSession,
    tenant_id: uuid.UUID | None,
    start: datetime | None,
    end: datetime | None,
    group_by: report.GroupBy,
) -> UsageOut:
    start, end = report.usage_range(start, end)
    groups = await report.usage_report(session, tenant_id, start, end, group_by)
    return UsageOut(
        from_=start,
        to=end,
        group_by=group_by,
        groups=[UsageGroupOut.model_validate(g) for g in groups],
    )


@router.get("/tenants/{tenant_id}/usage")
async def tenant_usage(
    tenant_id: uuid.UUID,
    sessions: Annotated[async_sessionmaker[AsyncSession], Depends(get_sessions)],
    start: From = None,
    end: To = None,
    group_by: TenantGroupBy = "day",
) -> UsageOut:
    async with sessions() as session:
        if await session.get(Tenant, tenant_id) is None:
            raise not_found("tenant", "tenant_not_found")
        return await usage_out(session, tenant_id, start, end, group_by)


@router.get("/usage")
async def overall_usage(
    sessions: Annotated[async_sessionmaker[AsyncSession], Depends(get_sessions)],
    start: From = None,
    end: To = None,
    group_by: OverviewGroupBy = "day",
) -> UsageOut:
    """Every tenant's usage together, for the admin overview."""
    async with sessions() as session:
        return await usage_out(session, None, start, end, group_by)
