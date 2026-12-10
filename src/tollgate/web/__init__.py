"""The web dashboard: server-rendered pages (Jinja2 + HTMX + Chart.js) over the
same sessions, roles and Python functions as the JSON API. Its static files
are vendored into the package (static/vendor), so it needs no CDN."""

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from tollgate.web import routes
from tollgate.web.pages import install_handlers
from tollgate.web.templating import HERE


def install(app: FastAPI) -> None:
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    app.include_router(routes.router)
    install_handlers(app)
