from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.api import chat, health
from app.config import Settings, get_settings
from app.errors import GatewayError
from app.middleware import RequestContextMiddleware
from app.observability import configure_logging, request_id_var
from app.store import db
from app.usage.ledger import get_ledger, stop_ledger


def build_http_client(settings: Settings) -> httpx.AsyncClient:
    limits = httpx.Limits(max_connections=200, max_keepalive_connections=50)
    if settings.enable_http2:
        try:
            return httpx.AsyncClient(http2=True, limits=limits)
        except ImportError:
            pass
    return httpx.AsyncClient(http2=False, limits=limits)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    configure_logging(settings.log_level)
    app.state.http = build_http_client(settings)
    get_ledger(settings).start()
    try:
        yield
    finally:
        await stop_ledger()
        await app.state.http.aclose()
        await db.dispose()


def create_app() -> FastAPI:
    app = FastAPI(title="mini-llm-gateway", version="0.1.0", lifespan=lifespan)
    app.add_middleware(RequestContextMiddleware)
    app.add_exception_handler(GatewayError, gateway_error_handler)
    app.include_router(health.router)
    app.include_router(chat.router)
    return app


async def gateway_error_handler(_: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, GatewayError)
    return JSONResponse(exc.to_body(request_id_var.get()), status_code=exc.http_status)


app = create_app()
