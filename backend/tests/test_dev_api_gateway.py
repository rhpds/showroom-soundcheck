"""Unit tests for the external developer API gateway (dev_api_gateway.py).

This module is the entire security boundary for external developer traffic:
it decides what reaches the backend at all, and with which credential. The
tests therefore focus on the boundary rather than on proxying mechanics --
what's rejected, what's forwarded, and which headers cross the hop.

Follows test_check_service_qa.py: httpx.MockTransport for the upstream (no
real network), classes per behaviour under test, and docstrings that record
*why* a behaviour is expected.

The module reads its config into module-level constants at import time, so
tests monkeypatch those constants rather than env vars -- same reason
test_workshop_service_terminating.py patches the client instead of doing a
K8s round-trip.
"""

import gzip
import json

import httpx
import pytest

from soundcheck import dev_api_gateway as gw

DEV_KEY = "dev-key-abcdef"
BACKEND_KEY = "backend-internal-key"

# The shipped default allowlist, parsed. Mirrors config.DEVELOPER_API_ENDPOINTS
# so these tests exercise the contract we actually deploy.
DEFAULT_RULES = [
    ("GET", ("api", "health")),
    ("POST", ("api", "sessions")),
    ("GET", ("api", "sessions", "{session_id}")),
    ("GET", ("api", "sessions", "{session_id}", "summary")),
    ("PUT", ("api", "groups", "by-key", "{external_key}")),
    ("POST", ("api", "groups", "{group_id}", "runs")),
    ("GET", ("api", "groups", "{group_id}", "summary")),
    ("GET", ("api", "groups", "summaries")),
]


class Upstream:
    """Records what the gateway forwarded, and replies with a canned response."""

    def __init__(self, response: httpx.Response | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self._response = response or httpx.Response(200, json={"ok": True})

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self._response

    @property
    def last(self) -> httpx.Request:
        assert self.requests, "expected the gateway to forward a request upstream"
        return self.requests[-1]

    @property
    def called(self) -> bool:
        return bool(self.requests)


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> Upstream:
    """Wire a mock backend in behind the gateway, with a known key config."""
    up = Upstream()
    monkeypatch.setattr(gw, "DEVELOPER_API_KEYS", [DEV_KEY])
    monkeypatch.setattr(gw, "DEVELOPER_API_RULES", DEFAULT_RULES)
    monkeypatch.setattr(gw, "API_KEY", "")
    monkeypatch.setattr(
        gw,
        "_client",
        httpx.AsyncClient(transport=httpx.MockTransport(up.handler), base_url="http://backend:8000"),
    )
    return up


def client() -> httpx.AsyncClient:
    """An HTTP client speaking to the gateway app itself (routing + handler)."""
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=gw.app), base_url="http://gateway")


# ---------------------------------------------------------------------------
# Path scoping
# ---------------------------------------------------------------------------


class TestPathScoping:
    @pytest.mark.parametrize(
        "path",
        [
            "/api/workshops",
            "/api/config/clusters",
            "/api/config",
            "/api/ping",
            "/api/check",
            "/api/groups",
            "/api/groups/g1",
            "/api/groups/g1/stream",
            "/api/sessions",  # list-all: enumerates every session in the system
            "/api/sessions/workshop/jr2pja",
            "/api/sessions/s1/stream",
            # Lazy per-target detail (UI only). Five segments, so the
            # `{session_id}` rule above can't match it.
            "/api/sessions/s1/targets/10/results",
            # List-page status streams. Deliberately two segments: a one-segment
            # path like /api/sessions/status-stream would match the
            # `GET /api/sessions/{session_id}` rule and be exposed to dev keys.
            "/api/sessions/stream/status",
            "/api/groups/stream/status",
            "/",
        ],
    )
    async def test_out_of_scope_paths_404(self, upstream: Upstream, path: str) -> None:
        """Only endpoints in the allowlist reach the backend. /api/workshops
        and /api/config/clusters expose live multi-cluster Babylon state, and
        GET /api/sessions enumerates every session regardless of who created
        it -- a leaked developer key must reach none of them."""
        async with client() as c:
            resp = await c.get(path, headers={"X-API-Key": DEV_KEY})
        assert resp.status_code == 404
        assert not upstream.called

    async def test_path_check_precedes_key_check(self, upstream: Upstream) -> None:
        """An out-of-scope path 404s even with no key at all, so the response
        can't be used to probe which paths exist behind the gateway."""
        async with client() as c:
            with_key = await c.get("/api/workshops", headers={"X-API-Key": DEV_KEY})
            without_key = await c.get("/api/workshops")
        assert with_key.status_code == without_key.status_code == 404
        assert not upstream.called

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("GET", "/api/health"),
            ("POST", "/api/sessions"),
            ("GET", "/api/sessions/abc123"),
            ("GET", "/api/sessions/abc123/summary"),
            ("PUT", "/api/groups/by-key/labagator-e12-2027-02-09-0900-1100"),
            ("POST", "/api/groups/g1/runs"),
            ("GET", "/api/groups/g1/summary"),
            ("GET", "/api/groups/summaries"),
        ],
    )
    async def test_allowlisted_endpoints_forwarded(self, upstream: Upstream, method: str, path: str) -> None:
        """The endpoints a CI gate and a group scheduler need, and only those."""
        async with client() as c:
            resp = await c.request(method, path, headers={"X-API-Key": DEV_KEY})
        assert resp.status_code == 200
        assert upstream.last.url.path == path

    async def test_health_is_forwarded_but_still_needs_a_key(self, upstream: Upstream) -> None:
        """/api/health is the backend readiness probe for machine clients --
        reachable, but not anonymous. The gateway's own /healthz is the
        unauthenticated one."""
        async with client() as c:
            assert (await c.get("/api/health")).status_code == 401
            assert (await c.get("/api/health", headers={"X-API-Key": DEV_KEY})).status_code == 200

    @pytest.mark.parametrize("path", ["/api/sessions-private", "/api/sessionsX", "/api/healthz"])
    async def test_similar_paths_do_not_match(self, upstream: Upstream, path: str) -> None:
        """Segments compare exactly, so a route whose name merely starts with
        an allowlisted one is not swept in."""
        async with client() as c:
            resp = await c.get(path, headers={"X-API-Key": DEV_KEY})
        assert resp.status_code == 404
        assert not upstream.called


# ---------------------------------------------------------------------------
# Method scoping
# ---------------------------------------------------------------------------


class TestMethodScoping:
    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("DELETE", "/api/sessions/abc123"),  # hard-deletes the session
            ("PATCH", "/api/sessions/abc123/pin"),
            ("POST", "/api/sessions/abc123/clone"),
            ("PUT", "/api/sessions"),
            ("DELETE", "/api/health"),
            ("POST", "/api/groups"),
            ("DELETE", "/api/groups/g1"),
            # The rest of the /api/groups surface stays closed even though four
            # of its routes are open: each of these is one segment or one verb
            # away from an allowlisted rule.
            ("DELETE", "/api/groups/g1/summary"),
            ("DELETE", "/api/groups/by-key/k1"),
            ("GET", "/api/groups/by-key/k1"),  # only PUT is open
            ("PATCH", "/api/groups/g1/name"),
            ("PATCH", "/api/groups/g1/pin"),
            ("POST", "/api/groups/g1/run"),  # singular: the unkeyed UI route
            ("POST", "/api/groups/g1/run-source"),
            ("POST", "/api/groups/g1/sources"),
            ("DELETE", "/api/groups/g1/sources/pool/p1"),
            ("POST", "/api/groups/g1/sync-metadata"),
            ("PUT", "/api/groups/g1/runs"),
            ("GET", "/api/groups/g1/runs"),
            ("POST", "/api/groups/summaries"),
            ("DELETE", "/api/groups/summaries"),
        ],
    )
    async def test_disallowed_methods_404(self, upstream: Upstream, method: str, path: str) -> None:
        """A method outside the allowlist must not reach the backend even when
        the path itself is allowlisted -- DELETE /api/sessions/{id} previously
        hard-deleted any session by ID, with no ownership check."""
        async with client() as c:
            resp = await c.request(method, path, headers={"X-API-Key": DEV_KEY})
        assert resp.status_code == 404
        assert not upstream.called

    async def test_method_rejection_is_404_not_405(self, upstream: Upstream) -> None:
        """Deliberate deviation from OWASP's "405 for disallowed method": the
        allowlist runs *before* the key check, so a 405 (and the Allow header
        the backend sends with it) would tell an unauthenticated caller which
        endpoints and methods exist."""
        async with client() as c:
            resp = await c.delete("/api/sessions/abc123", headers={"X-API-Key": DEV_KEY})
        assert resp.status_code == 404
        assert "allow" not in resp.headers

    async def test_head_follows_the_get_rule(self, upstream: Upstream) -> None:
        """RFC 9110: HEAD is GET without a response body, so it matches a GET
        rule -- and is rejected where no GET rule exists."""
        async with client() as c:
            assert (await c.head("/api/sessions/abc123", headers={"X-API-Key": DEV_KEY})).status_code == 200
            assert (await c.head("/api/sessions", headers={"X-API-Key": DEV_KEY})).status_code == 404


# ---------------------------------------------------------------------------
# Path-matching edge cases
# ---------------------------------------------------------------------------


class TestPathMatchingEdgeCases:
    @pytest.mark.parametrize(
        "path",
        [
            "/api/sessions//summary",  # empty segment must not fill {session_id}
            "/api/sessions/abc123/summary/extra",  # too many segments
        ],
    )
    async def test_malformed_paths_404(self, upstream: Upstream, path: str) -> None:
        async with client() as c:
            resp = await c.get(path, headers={"X-API-Key": DEV_KEY})
        assert resp.status_code == 404
        assert not upstream.called

    @pytest.mark.parametrize(
        "path",
        [
            "/api/sessions/../summary",
            "/api/sessions/./summary",
            "/api/health/..",
        ],
    )
    def test_dot_segments_rejected_by_the_matcher(self, path: str) -> None:
        """Tested against the matcher directly, not over HTTP: httpx resolves
        dot-segments client-side ("." collapses to /api/sessions/summary), so
        a request-level test would never exercise this branch.

        It still matters -- Starlette percent-decodes scope["path"] without
        normalising it, so a raw %2e%2e arrives at the gateway as "..".
        """
        assert gw._matches_developer_route("GET", path) is False

    @pytest.mark.parametrize("path", ["/api/health/", "/api/sessions/abc123/"])
    async def test_trailing_slash_404(self, upstream: Upstream, path: str) -> None:
        """Starlette's router runs with redirect_slashes=True, so the backend
        answers these with a 307 rather than the resource. Forwarding them
        would relay a redirect whose Location carries the backend's
        in-cluster host -- reject at the gateway instead."""
        async with client() as c:
            resp = await c.get(path, headers={"X-API-Key": DEV_KEY})
        assert resp.status_code == 404
        assert not upstream.called


# ---------------------------------------------------------------------------
# Key validation
# ---------------------------------------------------------------------------


class TestKeyValidation:
    @pytest.mark.parametrize("headers", [{}, {"X-API-Key": ""}, {"X-API-Key": "wrong-key"}])
    async def test_missing_or_invalid_key_401s(self, upstream: Upstream, headers: dict) -> None:
        async with client() as c:
            resp = await c.get("/api/health", headers=headers)
        assert resp.status_code == 401
        assert not upstream.called

    async def test_no_configured_keys_rejects_everything(
        self, upstream: Upstream, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The gateway Deployment marks the developer-keys Secret optional, so
        it can be applied before the Secret exists. In that window
        DEVELOPER_API_KEYS is empty and the gateway must fail closed rather
        than treat 'no keys configured' as 'no auth required'."""
        monkeypatch.setattr(gw, "DEVELOPER_API_KEYS", [])
        async with client() as c:
            resp = await c.get("/api/health", headers={"X-API-Key": DEV_KEY})
        assert resp.status_code == 401
        assert not upstream.called

    async def test_any_configured_key_is_accepted(self, upstream: Upstream, monkeypatch: pytest.MonkeyPatch) -> None:
        """Multiple keys are what make no-downtime rotation possible: old and
        new must both work while consumers migrate."""
        monkeypatch.setattr(gw, "DEVELOPER_API_KEYS", ["old-key", "new-key"])
        async with client() as c:
            for key in ("old-key", "new-key"):
                assert (await c.get("/api/health", headers={"X-API-Key": key})).status_code == 200


# ---------------------------------------------------------------------------
# Credential swap
# ---------------------------------------------------------------------------


class TestCredentialSwap:
    async def test_developer_key_never_reaches_backend(self, upstream: Upstream) -> None:
        """The developer key is meaningless to the backend and must not leak
        past the gateway, even when no API_KEY is configured to replace it."""
        async with client() as c:
            await c.get("/api/health", headers={"X-API-Key": DEV_KEY})
        assert DEV_KEY not in upstream.last.headers.values()
        assert "x-api-key" not in upstream.last.headers

    async def test_backend_api_key_substituted_when_set(
        self, upstream: Upstream, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Without the swap the backend's api_key_guard would 401 every
        mutating developer request, since most exposed paths are
        POST/PATCH/DELETE."""
        monkeypatch.setattr(gw, "API_KEY", BACKEND_KEY)
        async with client() as c:
            resp = await c.post("/api/sessions", headers={"X-API-Key": DEV_KEY}, json={"guids": ["abc"]})
        assert resp.status_code == 200
        assert upstream.last.headers["x-api-key"] == BACKEND_KEY

    async def test_host_header_not_forwarded_verbatim(self, upstream: Upstream) -> None:
        """The upstream Host must address the backend, not the public api-
        Route hostname, or the backend would see a mismatched vhost."""
        async with client() as c:
            await c.get("/api/health", headers={"X-API-Key": DEV_KEY})
        assert upstream.last.headers["host"] == "backend:8000"


# ---------------------------------------------------------------------------
# Request/response forwarding
# ---------------------------------------------------------------------------


class TestForwarding:
    async def test_query_params_and_body_preserved(self, upstream: Upstream) -> None:
        async with client() as c:
            await c.post(
                "/api/sessions?limit=5&pinned=true",
                headers={"X-API-Key": DEV_KEY},
                json={"guids": ["abc12"]},
            )
        assert dict(upstream.last.url.params) == {"limit": "5", "pinned": "true"}
        assert json.loads(upstream.last.read()) == {"guids": ["abc12"]}

    async def test_repeated_query_params_are_all_forwarded(self, upstream: Upstream) -> None:
        """`GET /api/groups/summaries?external_keys=a&external_keys=b` is the one
        allowlisted route that takes a list. Forwarding the QueryParams mapping
        collapses it to the last value, so the backend saw only `b` and the
        caller silently got a partial result."""
        async with client() as c:
            await c.get(
                "/api/groups/summaries?external_keys=a&external_keys=b&external_keys=c",
                headers={"X-API-Key": DEV_KEY},
            )
        assert upstream.last.url.params.get_list("external_keys") == ["a", "b", "c"]

    async def test_upstream_status_and_body_returned(self, monkeypatch: pytest.MonkeyPatch) -> None:
        up = Upstream(httpx.Response(201, json={"session_id": "s1"}))
        monkeypatch.setattr(gw, "DEVELOPER_API_KEYS", [DEV_KEY])
        monkeypatch.setattr(gw, "API_KEY", "")
        monkeypatch.setattr(
            gw,
            "_client",
            httpx.AsyncClient(transport=httpx.MockTransport(up.handler), base_url="http://backend:8000"),
        )
        async with client() as c:
            resp = await c.post("/api/sessions", headers={"X-API-Key": DEV_KEY}, json={})
        assert resp.status_code == 201
        assert resp.json() == {"session_id": "s1"}

    async def test_sse_responses_get_anti_buffering_headers(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The developer Route adds an HAProxy hop the human path never had;
        without these, live check progress can arrive batched.

        The SSE stream endpoints are not in the shipped allowlist, so this
        adds a rule explicitly -- the response handling must stay correct for
        any operator who does expose a streaming endpoint.
        """
        up = Upstream(httpx.Response(200, headers={"content-type": "text/event-stream"}, content=b"data: hello\n\n"))
        monkeypatch.setattr(gw, "DEVELOPER_API_KEYS", [DEV_KEY])
        monkeypatch.setattr(gw, "API_KEY", "")
        monkeypatch.setattr(gw, "DEVELOPER_API_RULES", [("GET", ("api", "sessions", "{session_id}", "stream"))])
        monkeypatch.setattr(
            gw,
            "_client",
            httpx.AsyncClient(transport=httpx.MockTransport(up.handler), base_url="http://backend:8000"),
        )
        async with client() as c:
            resp = await c.get("/api/sessions/s1/stream", headers={"X-API-Key": DEV_KEY})
        assert resp.headers["cache-control"] == "no-cache"
        assert resp.headers["x-accel-buffering"] == "no"

    async def test_non_sse_responses_do_not_get_anti_buffering_headers(self, upstream: Upstream) -> None:
        async with client() as c:
            resp = await c.get("/api/health", headers={"X-API-Key": DEV_KEY})
        assert "x-accel-buffering" not in resp.headers

    async def test_async_job_headers_survive_the_proxy_hop(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """POST /api/sessions advertises its poll URL and interval via Location
        and Retry-After. The gateway strips several hop-by-hop headers, so
        pin that these two are not among them -- a CI client that loses them
        silently falls back to hardcoded values.

        Location stays relative: rewriting it to an absolute URL here would
        bake in the gateway's own hostname.
        """
        up = Upstream(
            httpx.Response(
                201,
                headers={
                    "content-type": "application/json",
                    "location": "/api/sessions/s1/summary",
                    "retry-after": "5",
                },
                json={"session_id": "s1"},
            )
        )
        monkeypatch.setattr(gw, "DEVELOPER_API_KEYS", [DEV_KEY])
        monkeypatch.setattr(gw, "API_KEY", "")
        monkeypatch.setattr(
            gw,
            "_client",
            httpx.AsyncClient(transport=httpx.MockTransport(up.handler), base_url="http://backend:8000"),
        )
        async with client() as c:
            resp = await c.post("/api/sessions", headers={"X-API-Key": DEV_KEY}, json={"urls": ["https://x/"]})
        assert resp.status_code == 201
        assert resp.headers["location"] == "/api/sessions/s1/summary"
        assert resp.headers["retry-after"] == "5"

    async def test_content_encoding_stripped_since_httpx_decodes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """aiter_bytes() returns decoded bytes, so forwarding the upstream
        content-encoding would claim a compression that's no longer applied
        and the client would fail to decode it."""
        body = gzip.compress(b'{"ok": true}')
        up = Upstream(
            httpx.Response(
                200,
                headers={"content-type": "application/json", "content-encoding": "gzip"},
                content=body,
            )
        )
        monkeypatch.setattr(gw, "DEVELOPER_API_KEYS", [DEV_KEY])
        monkeypatch.setattr(gw, "API_KEY", "")
        monkeypatch.setattr(
            gw,
            "_client",
            httpx.AsyncClient(transport=httpx.MockTransport(up.handler), base_url="http://backend:8000"),
        )
        async with client() as c:
            resp = await c.get("/api/health", headers={"X-API-Key": DEV_KEY})
        assert "content-encoding" not in resp.headers
        assert resp.json() == {"ok": True}


# ---------------------------------------------------------------------------
# Upstream failure handling
# ---------------------------------------------------------------------------


class TestUpstreamFailures:
    async def _send_with_transport_error(self, monkeypatch: pytest.MonkeyPatch, exc: Exception) -> httpx.Response:
        def handler(request: httpx.Request) -> httpx.Response:
            raise exc

        monkeypatch.setattr(gw, "DEVELOPER_API_KEYS", [DEV_KEY])
        monkeypatch.setattr(gw, "API_KEY", "")
        monkeypatch.setattr(
            gw,
            "_client",
            httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://backend:8000"),
        )
        async with client() as c:
            return await c.get("/api/health", headers={"X-API-Key": DEV_KEY})

    async def test_backend_unreachable_returns_502(self, monkeypatch: pytest.MonkeyPatch) -> None:
        resp = await self._send_with_transport_error(monkeypatch, httpx.ConnectError("refused"))
        assert resp.status_code == 502
        assert resp.json()["detail"] == "Backend unreachable"

    async def test_pool_exhaustion_returns_503_not_502(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """PoolTimeout is a TransportError subclass, so without its own branch
        gateway saturation would be reported as a backend outage and point
        triage at a healthy backend."""
        resp = await self._send_with_transport_error(monkeypatch, httpx.PoolTimeout("no slot"))
        assert resp.status_code == 503
        assert resp.json()["detail"] == "Gateway at capacity"

    async def test_missing_client_returns_503(self, upstream: Upstream, monkeypatch: pytest.MonkeyPatch) -> None:
        """Guarded with an explicit check rather than an assert, which `python
        -O` would strip into an AttributeError on None."""
        monkeypatch.setattr(gw, "_client", None)
        async with client() as c:
            resp = await c.get("/api/health", headers={"X-API-Key": DEV_KEY})
        assert resp.status_code == 503
        assert resp.json()["detail"] == "Gateway not ready"


# ---------------------------------------------------------------------------
# Gateway's own endpoints
# ---------------------------------------------------------------------------


class TestGatewayEndpoints:
    async def test_healthz_served_locally(self, upstream: Upstream) -> None:
        """Probed by the Deployment's startup/readiness/liveness probes, so it
        must answer without a key and without depending on the backend."""
        async with client() as c:
            resp = await c.get("/healthz")
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}
        assert not upstream.called

    async def test_openapi_docs_disabled(self, upstream: Upstream) -> None:
        """The gateway is internet-facing; it must not publish a schema."""
        async with client() as c:
            for path in ("/docs", "/redoc", "/openapi.json"):
                assert (await c.get(path)).status_code == 404


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class TestMatchesDeveloperRoute:
    @pytest.mark.parametrize(
        ("method", "path", "expected"),
        [
            ("GET", "/api/sessions/abc", True),
            ("HEAD", "/api/sessions/abc", True),  # HEAD follows GET
            ("GET", "/api/sessions", False),  # rule has 3 segments, not 2
            ("GET", "/api/sessions/abc/summary", False),  # 4 segments
            ("POST", "/api/sessions/abc", False),  # wrong method
            ("DELETE", "/api/sessions/abc", False),
            ("GET", "/api/sessions/", False),  # empty param segment
            ("GET", "/api/sessionsabc", False),
            ("GET", "/api/workshops", False),
            ("GET", "", False),
        ],
    )
    def test_matching(self, monkeypatch: pytest.MonkeyPatch, method: str, path: str, expected: bool) -> None:
        monkeypatch.setattr(gw, "DEVELOPER_API_RULES", [("GET", ("api", "sessions", "{session_id}"))])
        assert gw._matches_developer_route(method, path) is expected


class TestIsValidDeveloperKey:
    def test_empty_provided_key_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(gw, "DEVELOPER_API_KEYS", ["k"])
        assert gw._is_valid_developer_key("") is False

    def test_no_configured_keys_rejects(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(gw, "DEVELOPER_API_KEYS", [])
        assert gw._is_valid_developer_key("anything") is False

    def test_exact_match_required(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(gw, "DEVELOPER_API_KEYS", ["secret-key"])
        assert gw._is_valid_developer_key("secret-key") is True
        assert gw._is_valid_developer_key("secret-ke") is False
        assert gw._is_valid_developer_key("secret-keyy") is False
