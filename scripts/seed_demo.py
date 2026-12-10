"""Seed the demo deployment: an admin, three tenants and a developer login for
each. Safe to run again: what exists is brought back to the settings below,
and nothing is created twice.

    python scripts/seed_demo.py [--admin-password ...] [--developer-password ...]

On the server, in the gateway container:

    docker compose -f docker-compose.yml -f docker-compose.prod.yml \\
        exec gateway python scripts/seed_demo.py

A user created now gets the password given, or a generated one; either is
printed once, here. An existing user's password is never changed (reset it
from the Users page). A tenant with no active API key gets one, also printed
once. Reads DATABASE_URL, REDIS_URL, KEY_PEPPER and PROVIDERS_CONFIG like the
gateway does; every model named below must be in PROVIDERS_CONFIG.
"""

import argparse
import asyncio
import secrets
import sys
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from sqlalchemy import select

from tollgate.auth.cache import KeyCache
from tollgate.auth.passwords import MIN_PASSWORD_LENGTH, hash_password
from tollgate.config import Settings, load_providers_file
from tollgate.db import tenants, users
from tollgate.db.models import Tenant
from tollgate.db.session import create_engine, create_sessionmaker
from tollgate.redis_pool import create_redis

ADMIN_EMAIL = "admin@tollgate.demo"
DOMAIN = "tollgate.demo"

# Model names as in config/providers.demo.yaml.
GEMINI = "gemini-3.1-flash-lite"  # Gemini only
FAILOVER = "gemini-3.5-flash-lite"  # mock first, then Gemini
MOCK = "mock-fast"  # the mocks only, free


@dataclass(frozen=True)
class DemoTenant:
    name: str
    rpm_limit: int
    tpm_limit: int
    monthly_budget_usd: Decimal | None
    allowed_models: list[str] | None  # None: every model

    def fields(self) -> dict[str, Any]:
        return {
            "rpm_limit": self.rpm_limit,
            "tpm_limit": self.tpm_limit,
            "monthly_budget_usd": self.monthly_budget_usd,
            "allowed_models": self.allowed_models,
        }


TENANTS = [
    # A small budget that real Gemini traffic can run out of during the demo.
    DemoTenant("rahul", 20, 20_000, Decimal("0.05"), [GEMINI, FAILOVER]),
    DemoTenant("priya", 60, 100_000, Decimal("1"), None),
    # A low rate limit to hit on purpose; no budget.
    DemoTenant("aman", 5, 100_000, None, [MOCK, FAILOVER]),
]


@dataclass
class Report:
    lines: list[str]
    secrets: list[str]


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Seed the demo's users and tenants.")
    parser.add_argument("--admin-password", help="for a new admin (default: generated)")
    parser.add_argument(
        "--developer-password", help="for every new developer (default: one generated each)"
    )
    args = parser.parse_args(argv)
    for name in ("admin_password", "developer_password"):
        value = getattr(args, name)
        if value is not None and len(value) < MIN_PASSWORD_LENGTH:
            parser.error(f"--{name.replace('_', '-')} needs at least {MIN_PASSWORD_LENGTH} chars")
    return args


def generated_password() -> str:
    return secrets.token_urlsafe(12)


async def ensure_user(
    session: Any,
    report: Report,
    *,
    email: str,
    role: str,
    tenant_id: Any,
    password: str | None,
) -> None:
    user = await users.get_user_by_email(session, email)
    if user is not None:
        if user.role != role or user.tenant_id != tenant_id:
            raise SystemExit(f"error: {email} exists with another role or tenant; fix it by hand")
        state = "exists" if user.is_active else "reactivated"
        await users.update_user(session, user.id, is_active=True)
        report.lines.append(f"user   {email:<26} {role:<9} {state}, password unchanged")
        return
    password = password or generated_password()
    await users.create_user(
        session,
        email=email,
        password_hash=hash_password(password),
        role=role,
        tenant_id=tenant_id,
    )
    report.lines.append(f"user   {email:<26} {role:<9} created")
    report.secrets.append(f"login    {email:<26} {password}")


async def ensure_tenant(
    session: Any, report: Report, spec: DemoTenant, pepper: str
) -> tuple[Tenant, bool]:
    """The tenant, and whether an existing one was changed."""
    tenant = (await session.execute(select(Tenant).where(Tenant.name == spec.name))).scalar()
    changed = False
    if tenant is None:
        tenant = await tenants.create_tenant(session, name=spec.name, **spec.fields())
        report.lines.append(f"tenant {spec.name:<26} created")
    else:
        current = {name: getattr(tenant, name) for name in spec.fields()}
        if current != spec.fields():
            await tenants.update_tenant(session, tenant.id, spec.fields())
            changed = True
            report.lines.append(f"tenant {spec.name:<26} updated to the demo settings")
        else:
            report.lines.append(f"tenant {spec.name:<26} exists")
    if not await tenants.list_api_keys(session, tenant.id):
        issued = await tenants.create_api_key(session, tenant.id, pepper=pepper, name="demo")
        assert issued is not None  # the tenant exists in this transaction
        report.secrets.append(f"api key  {spec.name:<26} {issued.raw_key}")
    return tenant, changed


async def seed(settings: Settings, args: argparse.Namespace) -> Report:
    known = load_providers_file(settings.providers_config).models.keys()
    wanted = {m for t in TENANTS for m in t.allowed_models or ()}
    if unknown := sorted(wanted - known):
        raise SystemExit(
            f"error: {settings.providers_config} has no model(s) {', '.join(unknown)}; "
            "run with PROVIDERS_CONFIG=config/providers.demo.yaml"
        )
    pepper = settings.key_pepper.get_secret_value()
    report = Report([], [])
    changed: list[str] = []
    engine = create_engine(settings)
    try:
        async with create_sessionmaker(engine)() as session, session.begin():
            await ensure_user(
                session,
                report,
                email=ADMIN_EMAIL,
                role="admin",
                tenant_id=None,
                password=args.admin_password,
            )
            for spec in TENANTS:
                tenant, was_changed = await ensure_tenant(session, report, spec, pepper)
                if was_changed:
                    changed.append(str(tenant.id))
                await ensure_user(
                    session,
                    report,
                    email=f"{spec.name}@{DOMAIN}",
                    role="developer",
                    tenant_id=tenant.id,
                    password=args.developer_password,
                )
    finally:
        await engine.dispose()
    if changed:
        # Keys cached by the gateway still carry the old limits: drop them, as
        # the admin API does after a change.
        redis = create_redis(settings)
        try:
            cache = KeyCache(redis)
            for tenant_id in changed:
                await cache.invalidate(tenant_id)
        finally:
            await redis.aclose()
    return report


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    report = asyncio.run(seed(Settings(), args))
    print("\n".join(report.lines))
    if report.secrets:
        print("\nShown once, store them now:")
        print("\n".join(report.secrets))
    return 0


if __name__ == "__main__":
    sys.exit(main())
