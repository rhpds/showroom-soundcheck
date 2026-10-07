"""FastAPI application entry point."""

import hmac
import logging
import re
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from .config import (
    API_KEY,
    CORS_ORIGINS,
    DEVELOPER_API_KEYS,
    DEVELOPER_API_PATHS,
    ENABLE_DOCS,
    LOG_FORMAT,
    warn_default_credentials,
    warn_developer_keys_without_internal_key,
)
from .database import async_session_factory
from .routes import check, groups, health, sessions, workshops
from .services import babylon_client, session_service
from .services.workshop_service import start_background_refresh, stop_background_refresh
from .worker import checks_queue, orchestration_queue


def _configure_logging() -> None:
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    handler = logging.StreamHandler()
    if LOG_FORMAT == "json":
        from pythonjsonlogger.json import JsonFormatter

        handler.setFormatter(
            JsonFormatter(
                "%(asctime)s %(levelname)s %(name)s %(message)s",
                rename_fields={"asctime": "timestamp", "levelname": "level", "name": "logger"},
                defaults={"request_id": "-"},
            )
        )
    else:
        handler.setFormatter(
            logging.Formatter(
                "%(asctime)s %(levelname)s %(name)s [%(request_id)s]: %(message)s",
                defaults={"request_id": "-"},
            )
        )
    root.addHandler(handler)


_configure_logging()
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    warn_default_credentials()
    warn_developer_keys_without_internal_key()
    await babylon_client._default_manager.init_clients_async()
    await orchestration_queue.connect()
    await checks_queue.connect()
    await session_service.cleanup_stale_sessions(async_session_factory)
    await start_background_refresh()
    logger.info("Soundcheck API started")
    yield
    await stop_background_refresh()
    for q in (orchestration_queue, checks_queue):
        try:
            await q.disconnect()
        except Exception:
            logger.debug("Queue disconnect failed (Redis may already be down)")
    await babylon_client._default_manager.close_clients()
    logger.info("Soundcheck API shut down")


app = FastAPI(
    title="Showroom Soundcheck",
    description="Session-based health check tool for showroom environments",
    version="0.2.0",
    lifespan=lifespan,
    docs_url="/docs" if ENABLE_DOCS else None,
    redoc_url="/redoc" if ENABLE_DOCS else None,
    openapi_url="/openapi.json" if ENABLE_DOCS else None,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


_REQUEST_ID_RE = re.compile(r"^[a-zA-Z0-9._:/-]{1,128}$")


@app.middleware("http")
async def request_id_middleware(request: Request, call_next):
    """Attach a unique request ID (accept from client or generate) and return it in the response."""
    raw = request.headers.get("X-Request-ID", "")
    request_id = raw if _REQUEST_ID_RE.match(raw) else str(uuid.uuid4())
    request.state.request_id = request_id
    response = await call_next(request)
    response.headers["X-Request-ID"] = request_id
    return response


_PROBE_PATHS = frozenset({"/api/ping", "/api/health"})


def _matches_developer_path(path: str) -> bool:
    """Check whether ``path`` falls under one of the developer-exposed API path prefixes."""
    return any(path == prefix or path.startswith(f"{prefix}/") for prefix in DEVELOPER_API_PATHS)


def _is_valid_api_key(provided: str) -> bool:
    """Constant-time check of ``provided`` against the internal key and any developer key."""
    if not provided:
        return False
    if API_KEY and hmac.compare_digest(provided, API_KEY):
        return True
    return any(hmac.compare_digest(provided, key) for key in DEVELOPER_API_KEYS)


@app.middleware("http")
async def api_key_guard(request: Request, call_next):
    """Gate API access behind ``X-API-Key``.

    - ``/api/ping`` and ``/api/health`` are always exempt (hit directly by the
      backend's own Kubernetes probes, which can't easily carry a header).
    - On the developer-exposed path prefixes (``DEVELOPER_API_PATHS`` --
      sessions/groups/check), *every* method requires a valid key (either the
      internal ``API_KEY`` or one of ``DEVELOPER_API_KEYS``) once either is
      configured. This is the subset intentionally reachable from the
      standalone developer Route that bypasses the oauth-proxy.
    - Everywhere else, behavior is unchanged from before: only mutating
      methods require the internal ``API_KEY`` when it's set; GET/HEAD/OPTIONS
      remain open at the app layer (protected by the oauth-proxy in front of
      the browser UI).
    """
    path = request.url.path
    if path in _PROBE_PATHS:
        return await call_next(request)

    provided = request.headers.get("X-API-Key", "")

    if _matches_developer_path(path) and (API_KEY or DEVELOPER_API_KEYS):
        if not _is_valid_api_key(provided):
            return JSONResponse(
                status_code=401,
                content={"detail": "Invalid or missing API key"},
            )
        return await call_next(request)

    if API_KEY and request.method not in ("GET", "HEAD", "OPTIONS") and not hmac.compare_digest(provided, API_KEY):
        return JSONResponse(
            status_code=401,
            content={"detail": "Invalid or missing API key"},
        )
    return await call_next(request)


app.include_router(sessions.router, prefix="/api")
app.include_router(groups.router, prefix="/api")
app.include_router(workshops.router, prefix="/api")
app.include_router(health.router, prefix="/api")
app.include_router(check.router, prefix="/api")


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    request_id = getattr(request.state, "request_id", "-")
    logger.exception(
        "Unhandled exception on %s %s",
        request.method,
        request.url.path,
        extra={"request_id": request_id},
    )
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error", "request_id": request_id},
    )


# SAQ web monitor is served by the orchestration worker (with auth)
# rather than the API server. See docker-compose.yml orchestration-worker.
