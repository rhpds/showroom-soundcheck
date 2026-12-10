"""Tests for response compression (GZipMiddleware in main.py).

JSON bodies are large and highly repetitive (a session's targets and results),
so gzip cuts transfer time a lot. The risk is the other direction: compressing
a server-sent-events stream makes the compressor buffer, so live updates
arrive in batches or not at all. Starlette's GZipMiddleware excludes
`text/event-stream` by default, but pyproject.toml doesn't pin Starlette, so
that default is pinned here rather than assumed.

The middleware configuration is exercised on the real `main.app` (via
/openapi.json, which needs no database) and, for the streaming behaviour, on a
tiny app built with the same `GZIP_OPTIONS`, driven at the raw ASGI level since
httpx's ASGITransport buffers whole responses and can't show incremental
delivery.
"""

import asyncio

import httpx
from fastapi import FastAPI
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.sse import EventSourceResponse, ServerSentEvent

from soundcheck import main


def real_app_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test")


class TestRealApp:
    def test_middleware_is_registered_with_the_intended_options(self) -> None:
        gzip_layers = [m for m in main.app.user_middleware if m.cls is GZipMiddleware]
        assert len(gzip_layers) == 1
        assert gzip_layers[0].kwargs == main.GZIP_OPTIONS == {"minimum_size": 1024, "compresslevel": 5}

    async def test_large_json_is_gzipped_when_accepted(self) -> None:
        async with real_app_client() as c:
            plain = await c.get("/openapi.json", headers={"Accept-Encoding": "identity"})
            zipped = await c.get("/openapi.json", headers={"Accept-Encoding": "gzip"})
        assert "content-encoding" not in plain.headers
        assert zipped.headers["content-encoding"] == "gzip"
        assert "Accept-Encoding" in zipped.headers["vary"]
        assert zipped.json() == plain.json(), "decoded body must be identical"
        assert int(zipped.headers["content-length"]) < int(plain.headers["content-length"]) / 3

    async def test_small_response_is_left_alone(self) -> None:
        async with real_app_client() as c:
            resp = await c.get("/api/ping", headers={"Accept-Encoding": "gzip"})
        assert resp.status_code == 200
        assert "content-encoding" not in resp.headers

    async def test_request_id_header_survives_compression(self) -> None:
        """request_id_middleware sits outside GZip and must still see and
        stamp the (compressed) response."""
        async with real_app_client() as c:
            resp = await c.get("/openapi.json", headers={"Accept-Encoding": "gzip", "X-Request-ID": "abc-123"})
        assert resp.headers["content-encoding"] == "gzip"
        assert resp.headers["x-request-id"] == "abc-123"


def sse_app(gate: asyncio.Event, **gzip_overrides) -> FastAPI:
    app = FastAPI()
    app.add_middleware(GZipMiddleware, **{**main.GZIP_OPTIONS, **gzip_overrides})

    @app.get("/stream", response_class=EventSourceResponse)
    async def stream():
        yield ServerSentEvent(data={"n": 1}, event="first")
        await gate.wait()
        yield ServerSentEvent(data={"n": 2}, event="second")

    @app.get("/big")
    async def big():
        return {"rows": [{"id": i, "status": "healthy"} for i in range(500)]}

    return app


async def drive(app, path: str, headers: dict[str, str]):
    """Run one GET through the raw ASGI interface; returns (messages queue, task)."""
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "scheme": "http",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        "server": ("test", 80),
        "client": ("test", 1234),
    }
    out: asyncio.Queue = asyncio.Queue()

    async def receive():
        # Never disconnects until the test is done with the stream.
        await asyncio.sleep(3600)

    async def send(message):
        await out.put(message)

    task = asyncio.create_task(app(scope, receive, send))
    return out, task


class TestServerSentEventsAreNotBuffered:
    async def test_events_arrive_one_at_a_time_and_uncompressed(self) -> None:
        gate = asyncio.Event()
        out, task = await drive(sse_app(gate), "/stream", {"Accept-Encoding": "gzip"})
        try:
            start = await asyncio.wait_for(out.get(), 2)
            assert start["type"] == "http.response.start"
            headers = {k.decode().lower(): v.decode() for k, v in start["headers"]}
            assert headers["content-type"].startswith("text/event-stream")
            assert "content-encoding" not in headers, "an SSE stream must never be gzipped"

            # The first event must be delivered while the generator is still
            # blocked on `gate`: i.e. nothing is holding it back for batching.
            body = b""
            while b"event: first" not in body:
                msg = await asyncio.wait_for(out.get(), 2)
                assert msg["type"] == "http.response.body"
                body += msg.get("body", b"")
            assert not gate.is_set()
            assert b"event: second" not in body
        finally:
            gate.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_same_app_does_compress_ordinary_json(self) -> None:
        """Guards the test above against passing only because compression is
        off altogether."""
        app = sse_app(asyncio.Event())
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            resp = await c.get("/big", headers={"Accept-Encoding": "gzip"})
        assert resp.headers["content-encoding"] == "gzip"
        assert len(resp.json()["rows"]) == 500

    async def test_the_check_would_catch_a_compressing_configuration(self) -> None:
        """Mutation check: with the SSE exclusion removed, the stream is gzipped,
        so the assertion in the first test is meaningful."""
        gate = asyncio.Event()
        out, task = await drive(sse_app(gate, exclude_content_types=()), "/stream", {"Accept-Encoding": "gzip"})
        try:
            start = await asyncio.wait_for(out.get(), 2)
            headers = {k.decode().lower(): v.decode() for k, v in start["headers"]}
            assert headers.get("content-encoding") == "gzip"
        finally:
            gate.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
