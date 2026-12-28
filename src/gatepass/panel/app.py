"""Puts the panel together."""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse, Response
from starlette.staticfiles import StaticFiles

from gatepass.app import make_voice
from gatepass.clock import Clock
from gatepass.config import Settings
from gatepass.db import Pool, connect, migrate
from gatepass.panel import auth, offer, office, people
from gatepass.panel.web import (
    HERE,
    AlreadyDoneError,
    BadRequestError,
    NotAllowedError,
    NotFoundError,
    SignedOutError,
    Site,
    guard,
)

type Answer = Callable[[Request, Exception], Awaitable[Response]]


def build_panel(settings: Settings, pool: Pool, clock: Clock | None = None) -> FastAPI:
    site = Site(settings, pool, clock or Clock(), make_voice(settings))

    @asynccontextmanager
    async def life(_: FastAPI) -> AsyncIterator[None]:
        await auth.verify(None, "")  # so the first wrong login takes no longer than the others
        yield

    app = FastAPI(lifespan=life, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.site = site
    app.middleware("http")(guard)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    for part in (office, people, offer):
        app.include_router(part.routes(site))

    @app.get("/healthz")
    async def health() -> JSONResponse:
        await pool.fetchval("select 1")
        return JSONResponse({"ok": True})

    def problem(name: str, status: int) -> Answer:
        async def answer(request: Request, _: Exception) -> Response:
            who = await auth.find_account(pool, site.clock.now(), site.token(request))
            return await site.page(request, "problem.html", who, status=status, problem=name)

        return answer

    async def signed_out(_: Request, __: Exception) -> Response:
        return site.go("/login")

    async def already_done(_: Request, error: Exception) -> Response:
        assert isinstance(error, AlreadyDoneError)  # noqa: S101 - registered for it
        return site.go(error.back, "again")

    async def http_error(request: Request, error: Exception) -> Response:
        assert isinstance(error, HTTPException)  # noqa: S101 - registered for it
        if error.status_code in (404, 405):
            return await problem("missing", error.status_code)(request, error)
        return Response(status_code=error.status_code)

    app.add_exception_handler(SignedOutError, signed_out)
    app.add_exception_handler(AlreadyDoneError, already_done)
    app.add_exception_handler(NotAllowedError, problem("not_allowed", 403))
    app.add_exception_handler(NotFoundError, problem("missing", 404))
    app.add_exception_handler(RequestValidationError, problem("missing", 404))
    app.add_exception_handler(BadRequestError, problem("bad_form", 400))
    app.add_exception_handler(HTTPException, http_error)
    return app


async def run_panel(settings: Settings) -> None:
    import uvicorn

    pool = await connect(settings.database_url.get_secret_value())
    try:
        await migrate(pool)
        config = uvicorn.Config(
            build_panel(settings, pool), host=settings.panel_host, port=settings.panel_port,
            server_header=False, proxy_headers=False, log_level="info",
        )  # fmt: skip
        await uvicorn.Server(config).serve()
    finally:
        await pool.close()
