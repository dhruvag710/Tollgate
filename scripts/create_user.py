"""Create a dashboard user: an admin, or a developer of one tenant.

    python scripts/create_user.py --email a@b.com --role admin|developer
        [--tenant-id UUID] [--password ...]

Without --password it is asked for (twice, not echoed); prefer that, since a
password on the command line is kept in the shell's history. Only its hash is
stored. Reads DATABASE_URL like the gateway does.
"""

import argparse
import asyncio
import getpass
import sys
import uuid

from sqlalchemy.exc import IntegrityError

from tollgate.auth.passwords import MIN_PASSWORD_LENGTH, hash_password
from tollgate.config import Settings
from tollgate.db import users
from tollgate.db.models import USER_ROLES, Tenant, User
from tollgate.db.session import create_engine, create_sessionmaker


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Create a dashboard user.")
    parser.add_argument("--email", required=True)
    parser.add_argument("--role", required=True, choices=USER_ROLES)
    parser.add_argument(
        "--tenant-id", type=uuid.UUID, help="the developer's tenant (developers only)"
    )
    parser.add_argument("--password", help="asked for if not given")
    args = parser.parse_args(argv)
    if args.role == "admin" and args.tenant_id is not None:
        parser.error("an admin belongs to no tenant: drop --tenant-id")
    if args.role == "developer" and args.tenant_id is None:
        parser.error("a developer needs --tenant-id")
    if "@" not in args.email.strip():
        parser.error("--email doesn't look like an email address")
    return args


def read_password() -> str:
    password = getpass.getpass("Password: ")
    if getpass.getpass("Again: ") != password:
        raise SystemExit("error: the passwords don't match")
    return password


async def create(settings: Settings, args: argparse.Namespace, password_hash: str) -> User:
    engine = create_engine(settings)
    try:
        async with create_sessionmaker(engine)() as session, session.begin():
            if args.tenant_id is not None and await session.get(Tenant, args.tenant_id) is None:
                raise SystemExit(f"error: no tenant with id {args.tenant_id}")
            return await users.create_user(
                session,
                email=args.email,
                password_hash=password_hash,
                role=args.role,
                tenant_id=args.tenant_id,
            )
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    password = args.password if args.password is not None else read_password()
    if len(password) < MIN_PASSWORD_LENGTH:
        print(
            f"error: the password needs at least {MIN_PASSWORD_LENGTH} characters", file=sys.stderr
        )
        return 1
    try:
        user = asyncio.run(create(Settings(), args, hash_password(password)))
    except IntegrityError:
        print(
            f"error: a user with email {users.normalize_email(args.email)!r} already exists",
            file=sys.stderr,
        )
        return 1
    print(f"user_id:   {user.id}")
    print(f"email:     {user.email}")
    print(f"role:      {user.role}")
    print(f"tenant_id: {user.tenant_id}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
