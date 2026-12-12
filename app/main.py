from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app import redis_client as redis
from app import web_gate
from app.api import admin, chat, health, models, requests, usage
from app.config import DEFAULT_MASTER_KEY, Settings, get_settings
from app.errors import ErrorCode, GatewayError
from app.middleware import RequestContextMiddleware
from app.observability import configure_logging, log_event, request_id_var
from app.quota import reconcile
from app.quota.budget import sweep_expired_tickets, utc_now
from app.redis_client import get_redis
from app.services import provider_audit
from app.store import db, repos
from app.store.db import get_sessionmaker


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
    refuse_default_secrets(settings)
    app.state.http = build_http_client(settings)
    # Reconcile before serving: `strict` refuses while the counters have never been verified, so a
    # first cycle that only runs later would reject every request on a fresh start.
    await _reconcile_once(settings)
    sweeper = asyncio.create_task(_sweep_reservations(settings))
    auditor = asyncio.create_task(_audit_providers(settings))
    reconciler = asyncio.create_task(_reconcile_forever(settings))
    try:
        yield
    finally:
        sweeper.cancel()
        auditor.cancel()
        reconciler.cancel()
        await app.state.http.aclose()
        await redis.close()
        await db.dispose()


async def _reconcile_once(settings: Settings) -> None:
    try:
        count = await reconcile.reconcile_all(settings, get_redis(settings))
        log_event("budget.reconciled", scopes=count)
    except Exception as exc:  # noqa: BLE001  # startup must survive a broken reconciliaton
        log_event("budget.reconcile_failed", error=str(exc)[:200])
        try:
            await reconcile.mark_failed(get_redis(settings), str(exc))
        except Exception as inner:  # noqa: BLE001
            log_event("budget.reconcile_state_failed", error=str(inner)[:150])


async def _reconcile_forever(settings: Settings) -> None:
    while True:
        await asyncio.sleep(settings.budget_rebuild_interval_s)
        try:
            count = await reconcile.reconcile_all(settings, get_redis(settings))
            log_event("budget.reconciled", scopes=count)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log_event("budget.reconcile_failed", error=str(exc)[:200])
            try:
                await reconcile.mark_failed(get_redis(settings), str(exc))
            except Exception as inner:  # noqa: BLE001
                log_event("budget.reconcile_state_failed", error=str(inner)[:150])


def refuse_default_secrets(settings: Settings) -> None:
    """A shipped default must not become a deployed one.

    The default master key is public knowledge; anyone who finds an exposed instance could read
    deployment topology. Fail at startup instead of failing quietly in production.
    """
    if settings.master_key == DEFAULT_MASTER_KEY and not settings.allow_insecure_defaults:
        raise RuntimeError(
            "refusing to start with the default master key: set MINI_GW_MASTER_KEY "
            "(or MINI_GW_ALLOW_INSECURE_DEFAULTS=1 for a throwaway local instance)"
        )
    if settings.encryption_key and len(settings.encryption_key) < 16:
        # Credential ciphertext carries no key id: a short key here is a silent data-loss risk.
        raise RuntimeError("MINI_GW_ENCRYPTION_KEY must be at least 16 characters")
    if settings.ui_password and len(settings.ui_password) < 8:
        raise RuntimeError("MINI_GW_UI_PASSWORD must be at least 8 characters")


async def _audit_providers(settings: Settings) -> None:
    """Runs once at startup: a mislabelled vendor must not stay silent."""
    try:
        async with get_sessionmaker(settings)() as session:
            rows = await repos.provider_labels(session)
    except Exception as exc:  # noqa: BLE001  # an audit must never block startup
        log_event("provider.audit_skipped", error=str(exc)[:200])
        return

    labels = [provider_audit.CredentialLabel(provider=provider, base_url=base_url) for provider, base_url in rows]
    for warning in provider_audit.audit(labels):
        log_event("provider.audit_warning", kind=warning.kind, detail=warning.detail)


async def _sweep_reservations(settings: Settings) -> None:
    while True:
        await asyncio.sleep(settings.budget_window_sweep_interval_s)
        try:
            released = await sweep_expired_tickets(get_redis(settings), utc_now())
            if released:
                log_event("quota.tickets_released", count=released)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001  # a failed sweep is retried on the next tick
            log_event("quota.sweep_failed", error=str(exc)[:200])


def create_app() -> FastAPI:
    app = FastAPI(title="mini-llm-gateway", version="0.1.0", lifespan=lifespan)
    app.state.settings = get_settings()
    app.add_middleware(RequestContextMiddleware)
    app.add_exception_handler(GatewayError, gateway_error_handler)
    app.add_exception_handler(StarletteHTTPException, http_error_handler)
    app.add_exception_handler(Exception, unhandled_error_handler)
    app.include_router(health.router)
    app.include_router(chat.router)
    app.include_router(models.router)
    app.include_router(admin.router)
    app.include_router(requests.router)
    app.include_router(usage.router)
    web = Path(__file__).resolve().parent / "web"
    if web.is_dir():
        # The login routes must be registered before the mount, or the mount swallows them.
        app.include_router(web_gate.router)
        app.mount("/ui", web_gate.GuardedStatic(directory=web, html=True), name="ui")
    return app


async def http_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """Unknown paths and methods must still look like OpenAI errors to SDK clients."""
    assert isinstance(exc, StarletteHTTPException)
    code = {
        404: ErrorCode.not_found,
        405: ErrorCode.invalid_request,
        413: ErrorCode.payload_too_large,
    }.get(exc.status_code, ErrorCode.invalid_request)
    detail = exc.detail if isinstance(exc.detail, str) else "request failed"
    error = GatewayError(code, detail)
    return JSONResponse(error.to_body(_request_id_of(request)), status_code=exc.status_code)


async def gateway_error_handler(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, GatewayError)
    return JSONResponse(exc.to_body(_request_id_of(request)), status_code=exc.http_status)


async def unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """Anything not modelled as a GatewayError still has to look like an OpenAI error to the caller."""
    request_id = _request_id_of(request)
    log_event("unhandled_exception", error=f"{type(exc).__name__}: {exc}"[:300])
    error = GatewayError(ErrorCode.internal_error, "internal server error")
    return JSONResponse(error.to_body(request_id), status_code=error.http_status)


def _request_id_of(request: Request) -> str:
    # The outermost error middleware runs after our context variable is reset, so scope state wins.
    value = getattr(request.state, "request_id", None)
    if isinstance(value, UUID):
        return value.hex
    return request_id_var.get()


app = create_app()
