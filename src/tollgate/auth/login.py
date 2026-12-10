"""Logging in with an email and password, for the JSON API (/auth/login) and
the dashboard's form (/login) alike: rate limited, then checked, then a fresh
session.

Failed logins are counted in Redis, per client address and email and per
client address alone, each in a fixed 5-minute window from its first failure.
The limit is checked before the password is (argon2 is slow on purpose, so an
attacker past the limit costs no CPU). Like the rest of the gateway, login
fails closed: with Redis down nobody logs in (503).
"""

import hashlib
import logging

import anyio
from fastapi import Request
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tollgate.auth import passwords
from tollgate.auth.csrf import new_csrf_token
from tollgate.auth.users import SESSION_USER_ID, sessions_enabled, users_unavailable
from tollgate.config import Settings
from tollgate.db import users
from tollgate.db.models import User
from tollgate.errors import TollgateError

log = logging.getLogger(__name__)

WINDOW_S = 300
MAX_FAILURES_PER_EMAIL = 5  # per client address and email
MAX_FAILURES_PER_CLIENT = 30  # per client address, whatever the emails


def client_ip(request: Request, settings: Settings) -> str:
    """The connection's address, or behind a trusted proxy the left-most
    address of X-Forwarded-For."""
    if settings.trust_proxy_headers:
        forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
        if forwarded:
            return forwarded
    return request.client.host if request.client else "unknown"


def invalid_credentials() -> TollgateError:
    # One answer for an unknown email, a wrong password and a deactivated user,
    # so nobody can find out which emails have accounts.
    return TollgateError(
        401, "Invalid email or password.", "invalid_request_error", "invalid_credentials"
    )


def login_disabled() -> TollgateError:
    return TollgateError(
        503, "Login is disabled; set SESSION_SECRET to enable it.", "api_error", "login_disabled"
    )


def _login_unavailable(exc: Exception) -> TollgateError:
    log.warning("login rate limit unavailable: %s", type(exc).__name__)
    return TollgateError(
        503,
        "Login is temporarily unavailable; retry shortly.",
        "api_error",
        "auth_unavailable",
    )


class LoginLimiter:
    def __init__(self, redis: Redis) -> None:
        self._redis = redis

    @staticmethod
    def _keys(ip: str, email: str) -> tuple[str, str]:
        # The email hashed: no addresses in Redis.
        digest = hashlib.sha256(users.normalize_email(email).encode()).hexdigest()[:32]
        return f"tg:login:fail:{ip}:{digest}", f"tg:login:fail:{ip}"

    async def check(self, ip: str, email: str) -> None:
        """Refuse (429) a client with too many recent failures."""
        per_email, per_client = self._keys(ip, email)
        async with self._redis.pipeline(transaction=False) as pipe:
            for key in (per_email, per_client):
                pipe.get(key)
                pipe.ttl(key)
            email_count, email_ttl, client_count, client_ttl = await pipe.execute()
        for count, ttl, limit in (
            (email_count, email_ttl, MAX_FAILURES_PER_EMAIL),
            (client_count, client_ttl, MAX_FAILURES_PER_CLIENT),
        ):
            if count is not None and int(count) >= limit:
                retry_after = int(ttl) if ttl is not None and int(ttl) > 0 else WINDOW_S
                raise TollgateError(
                    429,
                    f"Too many failed login attempts. Try again in {retry_after} seconds.",
                    "rate_limit_exceeded",
                    "too_many_login_attempts",
                    headers={"Retry-After": str(retry_after)},
                )

    async def failed(self, ip: str, email: str) -> None:
        per_email, per_client = self._keys(ip, email)
        async with self._redis.pipeline(transaction=True) as pipe:
            for key in (per_email, per_client):
                pipe.incr(key)
                pipe.expire(key, WINDOW_S, nx=True)  # the window starts once
            await pipe.execute()

    async def succeeded(self, ip: str, email: str) -> None:
        per_email, _ = self._keys(ip, email)
        await self._redis.delete(per_email)


async def log_in(
    request: Request,
    email: str,
    password: str,
    *,
    sessions: async_sessionmaker[AsyncSession],
    redis: Redis,
    settings: Settings,
) -> User:
    """The user, now logged in with a fresh session and CSRF token; or 401
    `invalid_credentials`, 429 `too_many_login_attempts`, or 503."""
    if not sessions_enabled(request):
        raise login_disabled()
    ip, limiter = client_ip(request, settings), LoginLimiter(redis)
    try:
        await limiter.check(ip, email)
    except (RedisError, OSError, TimeoutError) as exc:
        raise _login_unavailable(exc) from exc
    try:
        async with sessions() as session:
            user = await users.get_user_by_email(session, email)
    except (SQLAlchemyError, OSError, TimeoutError) as exc:
        raise users_unavailable(exc) from exc
    # Off the event loop: a hash takes tens of milliseconds of CPU.
    matches = await anyio.to_thread.run_sync(
        passwords.verify_or_waste_time, None if user is None else user.password_hash, password
    )
    if user is None or not matches or not user.is_active:
        try:
            await limiter.failed(ip, email)
        except (RedisError, OSError, TimeoutError) as exc:
            raise _login_unavailable(exc) from exc
        raise invalid_credentials()
    try:
        async with sessions() as session, session.begin():
            await users.touch_last_login(session, user.id)
    except (SQLAlchemyError, OSError, TimeoutError) as exc:
        raise users_unavailable(exc) from exc
    try:
        await limiter.succeeded(ip, email)
    except (RedisError, OSError, TimeoutError):
        log.warning("could not clear the login failure count; it expires on its own")
    request.session.clear()  # nothing of an earlier session carries over
    request.session[SESSION_USER_ID] = str(user.id)
    new_csrf_token(request)
    return user
