"""Usage reports for the dashboard, read from the ledger (usage_events).

Read-only and off the request path. The ledger is written in batches
(usage/ledger.py), so everything here, month-to-date spend included, can lag
by up to LEDGER_FLUSH_INTERVAL_S behind the requests themselves; the spend
the budget check enforces lives in Redis (usage/budget.py) and is never late.
"""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import Date, Float, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from tollgate.db.models import ApiKey, Tenant, UsageEventRow
from tollgate.errors import TollgateError
from tollgate.usage.budget import month_bounds

GroupBy = Literal["day", "model", "key", "tenant", "none"]
DEFAULT_RANGE = timedelta(days=30)
MAX_RANGE = timedelta(days=92)


@dataclass(frozen=True)
class UsageGroup:
    """One group's totals. Only the fields of the grouping asked for are set:
    `day` (UTC), `model`, the key (`api_key_id`, and its `key_name` and
    `key_prefix` while the key row exists), or the tenant."""

    requests: int
    success_requests: int
    error_requests: int  # any status but 'success': refusals included
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cost_usd: Decimal
    saved_cost_usd: Decimal
    cache_hits: int
    cache_hit_rate: float  # cache_hits / requests; 0 with no requests
    p50_latency_ms: float | None  # None when no request recorded a latency
    day: date | None = None
    model: str | None = None
    api_key_id: uuid.UUID | None = None
    key_name: str | None = None
    key_prefix: str | None = None
    tenant_id: uuid.UUID | None = None
    tenant_name: str | None = None


def as_utc(moment: datetime) -> datetime:
    """A naive time is taken to be UTC."""
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)


def usage_range(
    start: datetime | None, end: datetime | None, *, now: datetime | None = None
) -> tuple[datetime, datetime]:
    """[start, end) in UTC: by default the 30 days up to now (or up to `end`).
    Refused unless start < end and the range spans at most 92 days."""
    end = as_utc(end) if end is not None else as_utc(now or datetime.now(UTC))
    start = as_utc(start) if start is not None else end - DEFAULT_RANGE
    if start >= end:
        raise _invalid_range("'from' must be before 'to'.")
    if end - start > MAX_RANGE:
        raise _invalid_range(f"A usage range spans at most {MAX_RANGE.days} days.")
    return start, end


def _invalid_range(message: str) -> TollgateError:
    return TollgateError(400, message, "invalid_request_error", "invalid_usage_range")


async def usage_report(
    session: AsyncSession,
    tenant_id: uuid.UUID | None,
    start: datetime,
    end: datetime,
    group_by: GroupBy,
) -> list[UsageGroup]:
    """Totals of one tenant's usage (every tenant's with None) in [start, end),
    per group: by UTC day (oldest first), otherwise by cost, largest first.
    One query. Across every tenant it scans the whole range of the ledger."""
    e = UsageEventRow
    requests = func.count()
    metrics: list[Any] = [
        requests.label("requests"),
        func.count().filter(e.status == "success").label("success_requests"),
        func.count().filter(e.status != "success").label("error_requests"),
        func.coalesce(func.sum(e.prompt_tokens), 0).label("prompt_tokens"),
        func.coalesce(func.sum(e.completion_tokens), 0).label("completion_tokens"),
        func.coalesce(func.sum(e.cost_usd), 0).label("cost_usd"),
        func.coalesce(func.sum(e.saved_cost_usd), 0).label("saved_cost_usd"),
        func.count().filter(e.cache_status == "HIT").label("cache_hits"),
        cast(func.percentile_cont(0.5).within_group(e.latency_ms), Float).label("p50_latency_ms"),
    ]
    groups: list[Any] = []
    if group_by == "day":
        groups = [cast(func.timezone("UTC", e.created_at), Date).label("day")]
    elif group_by == "model":
        groups = [e.model.label("model")]
    elif group_by == "key":
        groups = [
            e.api_key_id.label("api_key_id"),
            ApiKey.name.label("key_name"),
            ApiKey.key_prefix.label("key_prefix"),
        ]
    elif group_by == "tenant":
        groups = [e.tenant_id.label("tenant_id"), Tenant.name.label("tenant_name")]
    stmt = select(*groups, *metrics).select_from(e)
    if group_by == "key":  # a key's row may be gone: its usage still shows, by id
        stmt = stmt.outerjoin(ApiKey, ApiKey.id == e.api_key_id)
    elif group_by == "tenant":
        stmt = stmt.outerjoin(Tenant, Tenant.id == e.tenant_id)
    stmt = stmt.where(e.created_at >= start, e.created_at < end)
    if tenant_id is not None:
        stmt = stmt.where(e.tenant_id == tenant_id)
    if groups:
        stmt = stmt.group_by(*groups)
        if group_by == "day":
            stmt = stmt.order_by(groups[0])
        else:
            stmt = stmt.order_by(func.sum(e.cost_usd).desc(), requests.desc(), groups[0])
    rows = (await session.execute(stmt)).mappings().all()
    # Grouped, a range without usage has no rows; ungrouped, one row of zeros.
    return [_group(row) for row in rows]


def _group(row: Any) -> UsageGroup:
    fields = dict(row)
    prompt, completion = int(fields["prompt_tokens"]), int(fields["completion_tokens"])
    requests, hits = fields["requests"], fields["cache_hits"]
    fields.update(
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=prompt + completion,
        cost_usd=Decimal(fields["cost_usd"]),
        saved_cost_usd=Decimal(fields["saved_cost_usd"]),
        cache_hit_rate=hits / requests if requests else 0.0,
    )
    return UsageGroup(**fields)


def current_month_bounds(now: datetime | None = None) -> tuple[datetime, datetime]:
    """The UTC calendar month containing `now`, as the budget counts it."""
    return month_bounds(as_utc(now or datetime.now(UTC)).strftime("%Y%m"))


async def month_to_date_spends(
    session: AsyncSession, tenant_ids: Sequence[uuid.UUID], *, now: datetime | None = None
) -> dict[uuid.UUID, Decimal]:
    """Each tenant's spend this UTC month, from the ledger: one query, using the
    ledger's (tenant_id, created_at) index. Tenants with none are left out.
    Lags the budget's own counter by up to LEDGER_FLUSH_INTERVAL_S."""
    if not tenant_ids:
        return {}
    start, end = current_month_bounds(now)
    e = UsageEventRow
    rows = await session.execute(
        select(e.tenant_id, func.sum(e.cost_usd))
        .where(e.tenant_id.in_(tenant_ids), e.created_at >= start, e.created_at < end)
        .group_by(e.tenant_id)
    )
    return {tenant: Decimal(spent) for tenant, spent in rows.all()}


async def month_to_date_spend(
    session: AsyncSession, tenant_id: uuid.UUID, *, now: datetime | None = None
) -> Decimal:
    """The tenant's spend this UTC month, from the ledger (see month_to_date_spends)."""
    spends = await month_to_date_spends(session, [tenant_id], now=now)
    return spends.get(tenant_id, Decimal(0))
