"""The dashboard's templates and their formatting filters."""

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.responses import HTMLResponse
from starlette.templating import Jinja2Templates

from tollgate.auth.csrf import csrf_token
from tollgate.db.models import User

HERE = Path(__file__).parent
templates = Jinja2Templates(directory=HERE / "templates")


def usd(value: Decimal | float | int | None) -> str:
    """Dollars: cents for a dollar or more, up to six decimals below that
    (the cost of one small request is a fraction of a cent)."""
    if value is None:
        return "—"
    amount = Decimal(str(value))
    if amount == 0:
        return "$0.00"
    if abs(amount) >= 1:
        return f"${amount:,.2f}"
    text = f"{amount:.6f}".rstrip("0")
    if len(text.split(".")[1]) < 2:
        text = f"{amount:.2f}"
    return f"${text}" if amount > 0 else f"-${text[1:]}"


def number(value: int | float | None) -> str:
    return "—" if value is None else f"{int(value):,}"


def percent(value: float | None) -> str:
    return "—" if value is None else f"{value * 100:.1f}%"


def utc(value: datetime | None, empty: str = "—") -> str:
    if value is None:
        return empty
    return value.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


def share(part: Decimal | None, whole: Decimal | None) -> float:
    """part / whole as a fraction from 0 to 1, for progress bars."""
    if not part or not whole:
        return 0.0
    return float(min(part / whole, Decimal(1)))


def current_month() -> str:
    """This UTC month, as budgets count it: 'December 2026'."""
    return datetime.now(UTC).strftime("%B %Y")


templates.env.filters.update(usd=usd, number=number, percent=percent, utc=utc)
templates.env.globals.update(share=share, current_month=current_month)


def toast(
    message: str, kind: str = "success", *, also: Mapping[str, Any] | None = None
) -> dict[str, str]:
    """An HX-Trigger header showing a toast (static/app.js), and any other
    events in `also`."""
    return hx_events({"toast": {"message": message, "kind": kind}, **(also or {})})


def hx_events(events: Mapping[str, Any]) -> dict[str, str]:
    """An HX-Trigger header firing `events` on the page. ASCII-only JSON:
    header values can't carry anything else."""
    return {"HX-Trigger": json.dumps(events)}


# Fired by whatever changes a tenant's page (its limits, keys, developers): the
# page's summary tiles reload on it.
TENANT_CHANGED = {"tenant-changed": True}


def render(
    request: Request,
    name: str,
    user: User | None = None,
    *,
    status_code: int = 200,
    headers: Mapping[str, str] | None = None,
    **context: Any,
) -> HTMLResponse:
    """A page or partial. Never cached: pages show what a session may see, and
    a new key appears once."""
    context.update(
        user=user,
        csrf_token=csrf_token(request) if user is not None else "",
        path=request.url.path,
    )
    return templates.TemplateResponse(
        request,
        name,
        context,
        status_code=status_code,
        headers={"Cache-Control": "no-store", **(headers or {})},
    )
