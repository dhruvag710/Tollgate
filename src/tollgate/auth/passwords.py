"""Dashboard users' passwords: argon2id hashes (argon2-cffi's defaults).

Both functions take tens of milliseconds of CPU on purpose: call them in a
worker thread (anyio.to_thread), never on the event loop, where they would
stall every request the process is serving. argon2 releases the GIL.
"""

from functools import cache

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

MIN_PASSWORD_LENGTH = 8

_hasher = PasswordHasher()


def hash_password(password: str) -> str:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"a password needs at least {MIN_PASSWORD_LENGTH} characters")
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    """Whether `password` is the one hashed; argon2 compares in constant time.
    A malformed hash verifies nothing."""
    try:
        return _hasher.verify(password_hash, password)
    except (VerificationError, InvalidHashError):  # VerifyMismatchError included
        return False


@cache
def _dummy_hash() -> str:
    return _hasher.hash("no user has this password")


def verify_or_waste_time(password_hash: str | None, password: str) -> bool:
    """`verify_password`, or, with no hash (no such user), the same work for
    nothing: a login takes as long whether or not the email exists."""
    if password_hash is None:
        verify_password(_dummy_hash(), password)
        return False
    return verify_password(password_hash, password)
