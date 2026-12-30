"""Pincer API Server — RESTful API for dashboard and external consumers."""

from __future__ import annotations

import asyncio
import contextlib
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

from pincer.api.audit import router as audit_router
from pincer.api.auth import auth_error_response, authenticate_connection, bearer_value
from pincer.api.auth import router as auth_router
from pincer.api.auth_guard import (
    PUBLIC_PATHS,
    SELF_AUTHENTICATED_PREFIXES,
    AuthGuard,
    audit_auth_failure,
    client_ip,
    cors_origins,
)
from pincer.api.channels import router as channels_router
from pincer.api.chat import router as chat_router
from pincer.api.conversations import router as conversations_router
from pincer.api.costs import router as costs_router
from pincer.api.identity import router as identity_router
from pincer.api.integrations import router as integrations_router
from pincer.api.ops import router as ops_router
from pincer.api.public_demo import router as public_demo_router
from pincer.api.rate_limits import APIRateLimits, enforce_rate_limits
from pincer.api.schedules import router as schedules_router
from pincer.api.settings import router as settings_router
from pincer.api.skills import router as skills_router
from pincer.api.storage import router as storage_router
from pincer.api.telephony import router as telephony_router
from pincer.api.voice import router as voice_api_router
from pincer.config import get_settings_relaxed
from pincer.config.runtime import get_registry
from pincer.core.ratelimit import RateLimitMiddleware
from pincer.services.auth import AuthError, auth_service_for

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


def _dashboard_dist() -> Path:
    """Dashboard static files path: settings override (Docker) or project-relative."""
    override = get_settings_relaxed().dashboard_dist
    if override:
        return Path(override)
    project_root = Path(__file__).resolve().parent.parent.parent.parent
    return project_root / "dashboard" / "dist"


async def _start_storage_encryption() -> None:
    """Check storage encryption and start the background job; never blocks start-up."""
    import logging

    try:
        from pincer.storage import encrypt_job

        await asyncio.to_thread(encrypt_job.start, get_settings_relaxed())
    except Exception as e:
        logging.getLogger(__name__).warning("Storage encryption start-up check skipped: %s", e)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    import logging

    from pincer.api._deps import build_agent_from_settings
    from pincer.config import get_settings_relaxed
    from pincer.security.audit import get_audit_logger
    from pincer.voice.pii_guard import install_log_pii_filter

    # T8.5: uvicorn configures its own handlers, and `pincer serve` does not go
    # through cli._setup_logging — install the phone-number filter here too so
    # no log sink of a running API server can carry a raw E.164 number.
    install_log_pii_filter()

    try:
        settings = get_settings_relaxed()
        audit_db = settings.db_path
    except Exception:
        audit_db = Path("data/pincer.db")

    # One migration for the whole process. Each store still checks (the check
    # is process-cached), but a server that answers before the schema exists
    # would report an empty database rather than an unready one.
    from pincer.db.engine import init_database

    await init_database(audit_db)

    # Storage encryption: refuse encrypted storage the key does not open, and
    # encrypt what was stored before the key was set, in the background.
    # Idempotent: `pincer run` has usually done it already.
    await _start_storage_encryption()

    audit = await get_audit_logger(audit_db)

    if not getattr(app.state, "agent", None):
        # When started via `pincer run` the CLI pre-injects the fully-built
        # agent (with MCP, memory backend, etc.) before uvicorn starts, after
        # its own price check. Only build a standalone agent when running the
        # API server directly, and refuse to start, like `pincer run`, when a
        # model it will call has no price (issue #357).
        from pincer.llm.pricing_check import pricing_problems

        # This agent connects to no MCP server, so it never samples
        problems = pricing_problems(get_settings_relaxed(), connects_mcp=False)
        if problems is not None:
            raise RuntimeError(problems)
        try:
            app.state.agent = await build_agent_from_settings()
        except Exception as e:
            logging.getLogger(__name__).warning("Agent not built at startup: %s", e)
            app.state.agent = None

    # `pincer serve` runs the API without the CLI's agent wiring, so telemetry
    # is started here too. Idempotent: `pincer run` has usually done it already.
    try:
        from pincer.config import get_settings_relaxed as _settings_for_telemetry
        from pincer.voice.telemetry import runtime as telephony_telemetry

        if not telephony_telemetry.enabled():
            await telephony_telemetry.configure(_settings_for_telemetry())
    except Exception:
        logging.getLogger(__name__).debug("Telephony telemetry not started", exc_info=True)

    teams_channel = getattr(app.state, "teams_channel", None)
    if teams_channel is not None:
        sub_app = teams_channel.get_sub_app()
        if sub_app is not None:
            app.mount("/api/apps/teams", sub_app)
            logging.getLogger(__name__).info("Teams sub-app mounted at /api/apps/teams")

    yield
    from pincer.core.agent import Agent

    agent = getattr(app.state, "agent", None)
    if isinstance(agent, Agent):
        # A summary still running is cancelled and leaves its session as it was
        await agent.cancel_compactions()
    try:
        from pincer.voice.telemetry import runtime as telephony_telemetry

        await telephony_telemetry.shutdown()
    except Exception:
        logging.getLogger(__name__).debug("Telephony telemetry shutdown failed", exc_info=True)
    await audit.shutdown()

    # The rate limiter and a redis:// HTTP cache share these clients; sync
    # callers in this process (cached outbound clients) use the sync registry.
    from pincer.core.cache.backend import aclose_all, close_all

    await aclose_all()
    close_all()

    from pincer.db.engine import dispose_engines

    await dispose_engines()


def create_app() -> FastAPI:
    settings = get_settings_relaxed()
    # A broken runtime settings schema stops the app here, not on the first request.
    get_registry()
    app = FastAPI(
        title="Pincer API",
        version="0.8.0",
        docs_url="/api/docs",  # if settings.debug else None,
        redoc_url=None,
        lifespan=lifespan,
        # After routing and auth: the route's @rate_limit settings, else the default user/anon limit.
        dependencies=[Depends(enforce_rate_limits)],
    )

    # Add Bearer token security scheme so the Swagger UI shows an Authorize button.
    from fastapi.openapi.utils import get_openapi

    def _custom_openapi() -> dict[str, Any]:
        if app.openapi_schema:
            return app.openapi_schema
        schema = get_openapi(
            title=app.title,
            version=app.version,
            routes=app.routes,
        )
        schema.setdefault("components", {}).setdefault("securitySchemes", {})["BearerAuth"] = {
            "type": "http",
            "scheme": "bearer",
        }
        schema["security"] = [{"BearerAuth": []}]
        app.openapi_schema = schema
        return schema

    app.openapi = _custom_openapi  # type: ignore[method-assign]

    auth_guard = AuthGuard(
        max_failures=int(getattr(settings, "auth_max_failures", 10)),
        lockout_seconds=int(getattr(settings, "auth_lockout_seconds", 300)),
    )
    app.state.auth_guard = auth_guard
    # Login is also throttled per account: the IP above comes from an
    # unverified X-Forwarded-For, so it cannot be the only key.
    app.state.login_guard = AuthGuard(
        max_failures=auth_guard.max_failures,
        lockout_seconds=auth_guard.lockout_seconds,
        # Flat windows: this key can be aimed at someone else's account.
        escalate=False,
    )

    # Registered inside-out (the last-added middleware is outermost):
    # CORS → IP ceiling → auth → HTTP cache → routing → enforce_rate_limits → endpoint.
    from pincer.core.cache.decorators import ResponseCache
    from pincer.core.cache.middleware import HTTPCacheMiddleware
    from pincer.core.cache.storage import create_async_http_cache_storage

    app.state.http_cache_storage = create_async_http_cache_storage(settings)
    app.add_middleware(HTTPCacheMiddleware, storage=app.state.http_cache_storage)
    app.state.response_cache = ResponseCache.from_settings(settings)
    rate_limits = None if settings.rate_api_disabled else APIRateLimits.from_settings(settings)
    app.state.rate_limits = rate_limits

    @app.middleware("http")
    async def auth_middleware(request: Request, call_next):  # type: ignore[no-untyped-def]
        """Default deny: every `/api/*` route needs an identity unless it is
        listed as public or authenticates itself.

        The Bearer value is an identity's API key or an access JWT. Whoever it
        resolves to is left on `request.state.identity` for the routes
        (`pincer.api.auth.CurrentIdentity`).
        """
        request.state.identity = None
        path = request.url.path
        if path in PUBLIC_PATHS:
            return await call_next(request)
        if path.startswith(SELF_AUTHENTICATED_PREFIXES):
            # Teams webhooks carry their own HMAC; Twilio webhooks are verified
            # by X-Twilio-Signature in voice/webhook_auth.py (T8.1). They cannot
            # send our Bearer token — blocking them 401s every status callback.
            return await call_next(request)
        if not path.startswith("/api/"):
            return await call_next(request)  # dashboard static files

        if settings.auth_disabled:
            # PINCER_AUTH_DISABLED (dev/tests): nothing is refused. A caller
            # who does sign in is still recognised, so the account pages work.
            # `pincer doctor --production` reports this state CRITICAL.
            if bearer_value(request):
                with contextlib.suppress(AuthError):
                    request.state.identity = await authenticate_connection(request, auth_service_for(request))
            return await call_next(request)

        # T8.2 brute-force guard: an IP that keeps guessing is locked out with
        # exponential backoff before anything is compared.
        ip = client_ip(request)
        wait = auth_guard.retry_after(ip)
        if wait:
            await audit_auth_failure(ip, path, "locked_out", locked_for=wait)
            return auth_error_response("locked_out", status_code=429, retry_after=wait)

        try:
            request.state.identity = await authenticate_connection(request, auth_service_for(request))
        except AuthError as exc:
            # An expired or superseded token is not a guess: when a session
            # token runs out, every request the dashboard has in flight fails
            # at once, and counting those would lock its own user out.
            if exc.counts_as_failure:
                locked_for = auth_guard.record_failure(ip)
                await audit_auth_failure(ip, path, exc.code, locked_for=locked_for)
            return auth_error_response(exc.code)

        auth_guard.record_success(ip)
        return await call_next(request)

    if rate_limits is not None:
        # Before auth: a host flooding the API is refused before any token
        # lookup. No X-RateLimit-* headers here; the identity limit reports its own.
        app.add_middleware(RateLimitMiddleware, identify=rate_limits.by_ip, expose_headers=False)

    # Registered last on purpose. Starlette's add_middleware() inserts at index 0
    # and the stack is built in reverse, so the last-added middleware is the
    # outermost one. CORS must sit outside auth: a browser preflight carries no
    # Authorization header, so an inner CORS would let auth 401 the preflight --
    # and a 401 without Access-Control-Allow-Origin reads as an opaque CORS
    # failure in the browser rather than as the auth error it is.
    #
    # T8.2: `cors_origins` drops every localhost entry when
    # PINCER_ENVIRONMENT=production, so a page served from a developer machine
    # can never make credentialed calls against the production API.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins(settings),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.include_router(auth_router)
    app.include_router(costs_router)
    app.include_router(audit_router)
    app.include_router(conversations_router)
    app.include_router(identity_router)
    app.include_router(schedules_router)
    app.include_router(settings_router)
    app.include_router(channels_router)
    app.include_router(skills_router)
    app.include_router(storage_router)
    app.include_router(integrations_router)
    app.include_router(chat_router)
    app.include_router(voice_api_router)
    app.include_router(ops_router)
    app.include_router(telephony_router)
    # The website's demo call: unauthenticated on purpose, rate-limited hard.
    app.include_router(public_demo_router)

    if settings.voice_enabled:
        from pincer.voice.twiml_server import twilio_router, voice_router

        app.include_router(twilio_router)
        app.include_router(voice_router)  # deprecated /voice/* aliases

    @app.get("/api/health")
    async def health() -> dict[str, object]:
        # `auth_required` lets the dashboard skip its login form when the
        # server runs with PINCER_AUTH_DISABLED.
        return {"status": "ok", "version": "0.8.0", "auth_required": not settings.auth_disabled}

    @app.get("/api/status")
    async def status() -> dict[str, object]:
        settings = get_settings_relaxed()
        return {
            "agent_running": True,
            "version": "0.8.0",
            "channels": {
                "telegram": bool(settings.telegram_bot_token.get_secret_value()),
                "whatsapp": settings.whatsapp_enabled,
                "discord": bool(settings.discord_bot_token.get_secret_value()),
                "voice": settings.voice_enabled,
                "signal": settings.signal_enabled,
            },
        }

    @app.get("/api/doctor")
    async def run_doctor() -> dict[str, object]:
        from pincer.security.doctor import SecurityDoctor

        doc = SecurityDoctor(skills_dir=get_settings_relaxed().skills_dir)
        # Some checks block (git, file scans, a remote skills root's network call):
        # keep them off the event loop that serves every other request.
        report = await asyncio.to_thread(doc.run_all)
        return report.to_dict()

    dist = _dashboard_dist()
    if dist.is_dir():
        root = dist.resolve()

        @app.get("/{full_path:path}")
        async def _spa(full_path: str) -> FileResponse:
            # An unknown API path is a client calling a wrong or removed endpoint:
            # answer 404 like any other API miss. The app shell's 200 would read
            # as success (an empty event stream, a non-JSON list) and hide the bug.
            if full_path == "api" or full_path.startswith("api/"):
                raise HTTPException(status_code=404)
            # Only files inside the build are served; anything else is a
            # client-side route and gets the app shell.
            try:
                candidate = (root / full_path).resolve()
                found = candidate.is_relative_to(root) and candidate.is_file()
            except (OSError, ValueError):
                found = False
            if found:
                # Vite content-hashes filenames under assets/, so they can be cached
                # forever; everything else (index.html, favicons) must revalidate or
                # a stale index.html keeps pointing at asset files a rebuild deleted.
                if full_path.startswith("assets/"):
                    headers = {"Cache-Control": "public, max-age=31536000, immutable"}
                else:
                    headers = {"Cache-Control": "no-cache"}
                return FileResponse(str(candidate), headers=headers)
            return FileResponse(str(root / "index.html"), headers={"Cache-Control": "no-cache"})

    return app
