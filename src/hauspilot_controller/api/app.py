"""FastAPI application factory (the Local API, IF-1)."""
from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .. import __version__
from ..config import Settings, get_settings
from ..domain import errors
from ..runtime import Runtime
from .deps import Authenticator
from .routers import automations, devices, events, health, live, security, simulator

_STATUS_FOR_ERROR: list[tuple[type[Exception], int]] = [
    (errors.DeviceNotFound, 404),
    (errors.DeviceKindConflict, 409),
    (errors.ExternalIdConflict, 409),
    (errors.SecurityStateError, 409),
    (errors.PermissionDenied, 403),
    (errors.UnknownKind, 422),
    (errors.InvalidDevice, 422),
    (errors.RuleValidationError, 422),
]


def create_app(settings: Settings | None = None, *, runtime: Runtime | None = None) -> FastAPI:
    """Build the app. Pass ``runtime`` to inject a pre-wired Runtime (tests); otherwise one is
    built from ``settings`` (SQLite store, optional Home Assistant adapter and cloud sync)."""
    settings = settings or get_settings()
    owns_runtime = runtime is None
    if runtime is None:
        from ..bootstrap import build_runtime

        runtime = build_runtime(settings)
    wired: Runtime = runtime

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        await wired.start()
        try:
            yield
        finally:
            await wired.stop()
            if owns_runtime:
                await wired.store.close()

    app = FastAPI(title="HausPilot Local Controller", version=__version__, lifespan=lifespan)
    app.state.runtime = wired
    app.state.authenticator = Authenticator.from_settings(settings)

    for error_type, status_code in _STATUS_FOR_ERROR:
        def handler(_request: Request, exc: Exception, code: int = status_code) -> JSONResponse:
            return JSONResponse(status_code=code, content={"detail": str(exc)})

        app.add_exception_handler(error_type, handler)

    app.include_router(health.router)
    app.include_router(devices.router)
    app.include_router(events.router)
    app.include_router(security.router)
    app.include_router(automations.router)
    app.include_router(live.router)
    if wired.simulator is not None:  # development and tests only
        app.include_router(simulator.router)
    return app
