"""Who may see a dashboard page: the same sessions, roles and CSRF check as
the JSON API (auth/users.py, auth/csrf.py), but a person not logged in is sent
to the login page and one with the wrong role sees a 403 page, not JSON."""

from typing import Annotated
from urllib.parse import quote

from fastapi import Depends, FastAPI, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tollgate.auth.csrf import verify_csrf
from tollgate.auth.users import session_user
from tollgate.db.models import User
from tollgate.deps import get_sessions
from tollgate.web.templating import render


class LoginRequired(Exception):
    pass


class WrongRole(Exception):
    def __init__(self, user: User) -> None:
        super().__init__(user.role)
        self.user = user


HOME = {"admin": "/dash/admin", "developer": "/dash/me"}


def home(user: User) -> str:
    return HOME.get(user.role, "/login")


def safe_next(target: str | None) -> str | None:
    """`target` if it's a path on this site; anything else (another host,
    `//host`, a scheme) is dropped, so ?next= can't redirect off-site."""
    if not target or not target.startswith("/") or target.startswith("//") or "\\" in target:
        return None
    return target


async def page_user(
    request: Request,
    sessions: Annotated[async_sessionmaker[AsyncSession], Depends(get_sessions)],
) -> User:
    user = await session_user(request, sessions)
    if user is None:
        raise LoginRequired
    await verify_csrf(request)
    return user


async def admin_page(user: Annotated[User, Depends(page_user)]) -> User:
    if user.role != "admin":
        raise WrongRole(user)
    return user


async def developer_page(user: Annotated[User, Depends(page_user)]) -> User:
    if user.role != "developer":
        raise WrongRole(user)
    return user


Admin = Annotated[User, Depends(admin_page)]
Developer = Annotated[User, Depends(developer_page)]


async def _login_required(request: Request, _: Exception) -> Response:
    if request.headers.get("hx-request"):  # a partial: send the whole page away
        return Response(status_code=204, headers={"HX-Redirect": "/login"})
    target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    return RedirectResponse(f"/login?next={quote(target, safe='/')}", status_code=303)


async def _wrong_role(request: Request, exc: Exception) -> Response:
    assert isinstance(exc, WrongRole)
    return render(request, "403.html", exc.user, status_code=403, home=home(exc.user))


def install_handlers(app: FastAPI) -> None:
    app.add_exception_handler(LoginRequired, _login_required)
    app.add_exception_handler(WrongRole, _wrong_role)
