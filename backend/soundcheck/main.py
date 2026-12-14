"""FastAPI application entry point."""

import hmac
import logging
import re
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse

from .config import API_KEY, CORS_ORIGINS, ENABLE_DOCS, LOG_FORMAT, warn_default_credentials
from .database import async_session_factory
from .routes import check, groups, health, sessions, workshops
from .services import babylon_client, session_service
from .services.workshop_service import start_background_refresh, stop_background_refresh
from .worker import checks_queue, orchestration_queue, priority_checks_queue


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
    await babylon_client._default_manager.init_clients_async()
    await orchestration_queue.connect()
    await checks_queue.connect()
    await priority_checks_queue.connect()
    await session_service.cleanup_stale_sessions(async_session_factory)
    await start_background_refresh()
    logger.info("Soundcheck API started")
    yield
    await stop_background_refresh()
    for q in (orchestration_queue, checks_queue, priority_checks_queue):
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


# Compress JSON responses. The level is below the default of 9: a multi-MB
# session payload would otherwise cost a lot of CPU for little extra saving, and
# Starlette already compresses bodies over `thread_minimum_size` in a worker
# thread so the event loop isn't blocked. Server-sent events must never be
# compressed (it would buffer them); Starlette excludes `text/event-stream` by
# default, and tests/test_response_compression.py pins that, because Starlette
# isn't pinned in pyproject.toml.
GZIP_OPTIONS = {"minimum_size": 1024, "compresslevel": 5}
app.add_middleware(GZipMiddleware, **GZIP_OPTIONS)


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


@app.middleware("http")
async def api_key_guard(request: Request, call_next):
    """Require X-API-Key header on mutating requests when API_KEY is set.

    Unrelated to external developer API access -- that's handled entirely by
    the standalone ``dev_api_gateway`` process in front of its own Route,
    which never forwards into this backend without its own key check having
    already passed. This backend doesn't know or care about developer keys.
    """
    provided = request.headers.get("X-API-Key", "")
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
