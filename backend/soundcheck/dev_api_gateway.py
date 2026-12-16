"""Standalone reverse-proxy gateway for external developer API access.

Runs as its own process -- same backend container image, different uvicorn
target (``uvicorn soundcheck.dev_api_gateway:app``), same pattern already
used for the SAQ workers ("same image, different command"). Its own
Deployment/Service fronts the dedicated ``showroom-soundcheck-api`` Route,
which bypasses the oauth-proxy entirely (external developers have no
OpenShift cluster account).

This keeps the two trust domains fully decoupled:

- Human UI traffic: Route -> oauth-proxy (validates OCP login) -> frontend
  -> backend. The backend is otherwise unreachable (see NetworkPolicy), so it
  implicitly trusts anything that arrives from the frontend. No credential
  needed on that hop.
- External machine traffic: Route -> this gateway (validates ``X-API-Key``
  against ``DEVELOPER_API_KEYS``) -> backend. The backend is equally
  unreachable from the public router directly -- only from this gateway or
  the frontend (see NetworkPolicy).

The backend's own ``api_key_guard`` (``main.py``) is unrelated to this
feature and knows nothing about developer keys. Only requests matching an
exact ``DEVELOPER_API_ENDPOINTS`` entry -- method *and* path -- are
forwarded at all; everything else (e.g. ``/api/workshops``, any ``DELETE``,
the whole ``/api/groups`` surface) gets a 404 here, without ever reaching
the backend.

The allowlist is exact rather than prefix-based so the external contract
is closed by default: adding a route to the backend does **not** expose it.
Widening the surface is a deliberate config change, which is the point.

Credential swap: the caller's developer key is stripped and never reaches
the backend. When the backend has its own ``API_KEY`` set, the gateway
substitutes it on the upstream hop -- otherwise ``api_key_guard`` would
reject every mutating developer request (most of the exposed paths are
POST/PATCH/DELETE), since the developer key is meaningless to the backend.

This gateway is server-to-server only: it sets no CORS headers, so a browser
calling this Route directly would fail preflight. Browser traffic belongs on
the human Route (oauth-proxy -> frontend -> backend), which is where the
backend's ``CORS_ORIGINS`` applies. ``OPTIONS`` is proxied only so that
non-browser clients probing allowed methods behave sensibly.
"""

import hmac
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from .config import API_KEY, BACKEND_URL, DEVELOPER_API_KEYS, DEVELOPER_API_RULES, MAX_SSE_CONNECTIONS

logger = logging.getLogger(__name__)

# Headers that shouldn't be forwarded as-is in either direction.
_STRIP_REQUEST_HEADERS = {"host", "x-api-key", "content-length"}
_STRIP_RESPONSE_HEADERS = {"content-encoding", "transfer-encoding", "content-length", "connection"}

# Spare pool slots above MAX_SSE_CONNECTIONS for ordinary non-streaming calls.
_POOL_HEADROOM = 50

_client: httpx.AsyncClient | None = None


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    global _client  # noqa: PLW0603
    # No read timeout: session/group SSE streams (/api/sessions/{id}/stream)
    # are long-lived and must not be killed by a client-side timeout here.
    #
    # Pool sizing: each in-flight SSE stream holds a pool slot for its whole
    # lifetime, so the pool must outrun the backend's own SSE cap -- httpx
    # defaults to max_connections=100, which would exhaust at half of
    # MAX_SSE_CONNECTIONS (200) and surface as a misleading 502. The headroom
    # covers ordinary non-streaming requests sharing the same pool.
    _client = httpx.AsyncClient(
        base_url=BACKEND_URL,
        timeout=httpx.Timeout(connect=10.0, read=None, write=30.0, pool=10.0),
        limits=httpx.Limits(
            max_connections=MAX_SSE_CONNECTIONS + _POOL_HEADROOM,
            max_keepalive_connections=20,
        ),
    )
    logger.info("Developer API gateway started (backend=%s)", BACKEND_URL)
    yield
    await _client.aclose()


app = FastAPI(
    title="Showroom Soundcheck - Developer API Gateway",
    description="Reverse proxy exposing a scoped subset of the Soundcheck API to external developers.",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


@app.get("/healthz")
async def healthz() -> dict:
    """Liveness/readiness for this gateway process itself -- never proxied."""
    return {"status": "ok"}


def _request_segments(path: str) -> tuple[str, ...]:
    """Split a request path into segments for exact template matching.

    Deliberately does **not** filter empty segments: dropping them would let
    ``/api/sessions//summary`` match ``/api/sessions/{id}/summary`` with an
    empty id. Nor does it tolerate a trailing slash -- Starlette's router runs
    with redirect_slashes=True, so ``/api/health/`` 307s rather than matching,
    and forwarding it would only produce a redirect carrying the backend's
    in-cluster host.
    """
    return tuple(path.split("/")[1:]) if path.startswith("/") else tuple(path.split("/"))


def _matches_developer_route(method: str, path: str) -> bool:
    """Check ``method`` + ``path`` against the exact endpoint allowlist.

    A ``{name}`` rule segment matches exactly one non-empty request segment.
    HEAD is matched against GET rules, per RFC 9110 (HEAD is GET without a
    response body).
    """
    segments = _request_segments(path)
    if any(seg in (".", "..") for seg in segments):
        # scope["path"] is percent-decoded, so %2e%2e arrives as ".." and is
        # never normalised away. Reject outright rather than reasoning about
        # what the backend would do with it.
        return False

    effective = "GET" if method == "HEAD" else method
    for rule_method, rule_segments in DEVELOPER_API_RULES:
        if rule_method != effective or len(rule_segments) != len(segments):
            continue
        if all(
            (rs.startswith("{") and rs.endswith("}") and seg != "") or rs == seg
            for rs, seg in zip(rule_segments, segments, strict=True)
        ):
            return True
    return False


def _is_valid_developer_key(provided: str) -> bool:
    """Constant-time check of ``provided`` against the configured developer keys."""
    if not provided:
        return False
    return any(hmac.compare_digest(provided, key) for key in DEVELOPER_API_KEYS)


@app.api_route(
    "/{full_path:path}",
    # No OPTIONS: this gateway is server-to-server and sets no CORS headers,
    # so forwarding preflight would only produce a response a browser then
    # rejects. See the module docstring.
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"],
)
async def proxy(full_path: str, request: Request) -> Response:
    """Validate the request, then stream it through to the real backend."""
    path = f"/{full_path}"

    if not _matches_developer_route(request.method, path):
        # 404, not 405, even when only the method is wrong. OWASP's REST
        # guidance suggests 405 for a disallowed method, but that assumes the
        # allowlist sits behind authentication -- here it runs *before* the
        # key check, so a 405 (and the backend's accompanying Allow header)
        # would tell an unauthenticated caller exactly which endpoints and
        # methods exist. Deliberate deviation; don't "fix" it to 405.
        return JSONResponse(status_code=404, content={"detail": "Not found"})

    if not _is_valid_developer_key(request.headers.get("X-API-Key", "")):
        return JSONResponse(status_code=401, content={"detail": "Invalid or missing API key"})

    if _client is None:  # pragma: no cover -- lifespan sets this before serving
        logger.error("Gateway received a request before lifespan startup completed")
        return JSONResponse(status_code=503, content={"detail": "Gateway not ready"})

    # The developer's key is stripped above; swap in the backend's own key so
    # mutating requests pass its api_key_guard. No-op when API_KEY is unset.
    upstream_headers = [(k, v) for k, v in request.headers.items() if k.lower() not in _STRIP_REQUEST_HEADERS]
    if API_KEY:
        upstream_headers.append(("x-api-key", API_KEY))

    upstream_request = _client.build_request(
        request.method,
        path,
        # multi_items(), not the QueryParams mapping itself: httpx collapses a
        # mapping to one value per key, so `?external_keys=a&external_keys=b`
        # reached the backend as just `b`.
        params=request.query_params.multi_items(),
        headers=upstream_headers,
        content=request.stream(),
    )
    try:
        upstream_response = await _client.send(upstream_request, stream=True)
    except httpx.PoolTimeout:
        # Gateway saturation, not a backend fault -- PoolTimeout is a
        # TransportError subclass, so without this branch it would be
        # reported as "Backend unreachable" and send triage the wrong way.
        logger.warning("Connection pool exhausted; no slot for %s within the pool timeout", path)
        return JSONResponse(status_code=503, content={"detail": "Gateway at capacity"})
    except httpx.TransportError:
        logger.exception("Failed to reach backend at %s%s", BACKEND_URL, path)
        return JSONResponse(status_code=502, content={"detail": "Backend unreachable"})

    response_headers = {k: v for k, v in upstream_response.headers.items() if k.lower() not in _STRIP_RESPONSE_HEADERS}

    # This Route adds a second HAProxy ingress hop that the human path never
    # had. Tell it (and any intermediary) not to buffer event streams, or
    # live check progress arrives in batches instead of per-event.
    if upstream_response.headers.get("content-type", "").startswith("text/event-stream"):
        response_headers["cache-control"] = "no-cache"
        response_headers["x-accel-buffering"] = "no"

    async def forward_body() -> AsyncIterator[bytes]:
        try:
            async for chunk in upstream_response.aiter_bytes():
                yield chunk
        finally:
            await upstream_response.aclose()

    return StreamingResponse(
        forward_body(),
        status_code=upstream_response.status_code,
        headers=response_headers,
    )
