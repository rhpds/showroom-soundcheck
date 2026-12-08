"""Shared SSE helpers.

Keepalives are handled by FastAPI itself: any route declaring
`response_class=EventSourceResponse` is wrapped by the routing layer's
keepalive inserter, which emits a `: ping` comment whenever the generator
has been idle for `fastapi.sse._PING_INTERVAL` (15s). Don't hand-roll a
per-route heartbeat timer on top of it -- that just adds a second, slower
ping alongside the framework's. If 15s ever proves too slow for a proxy or
load balancer in front of us, override that single interval centrally and
record the timeout being targeted.
"""

import asyncio
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence

from fastapi import HTTPException, Request
from fastapi.sse import ServerSentEvent

# Event names for stream_status_changes. The frontend list-page managers
# (sessionListStatuses / groupListStatuses) listen for these literals.
STATUS_UPDATE_EVENT = "status_update"
STATUS_COMPLETE_EVENT = "status_complete"


def sse_capacity_guard(semaphore: asyncio.Semaphore):
    """Build a dependency that 503s when `semaphore` is exhausted.

    Must run as a Depends(), not as inline code in the SSE generator body --
    FastAPI sends the text/event-stream response headers (status 200) before
    the endpoint generator is first iterated, so an HTTPException raised
    inside the generator can no longer change the response status. Running
    this as a dependency-with-yield means it resolves (and can reject) before
    any part of the streaming response is sent, and holds the semaphore for
    the full duration of the connection since FastAPI doesn't tear down
    dependencies until after the streaming response completes.
    """

    async def _guard() -> AsyncIterator[None]:
        if semaphore.locked():
            raise HTTPException(status_code=503, detail="Too many concurrent SSE connections")
        async with semaphore:
            yield

    return _guard


def _as_text(value: bytes | str | None) -> str:
    return value.decode() if isinstance(value, bytes) else (value or "")


def _event_type(raw: bytes | str) -> str | None:
    """The `type` field of a pub/sub payload, or None if it isn't our JSON shape."""
    try:
        payload = json.loads(raw)
    except ValueError:
        return None
    return payload.get("type") if isinstance(payload, dict) else None


def _status_event(statuses: dict[str, str], *, done: bool) -> ServerSentEvent:
    return ServerSentEvent(
        data={"statuses": statuses},
        event=STATUS_COMPLETE_EVENT if done else STATUS_UPDATE_EVENT,
    )


async def stream_status_changes(
    request: Request,
    *,
    redis,
    channel_prefix: str,
    ids: Sequence[str],
    fetch_statuses: Callable[[Sequence[str]], Awaitable[dict[str, str]]],
    active_statuses: frozenset[str],
    refresh_on: frozenset[str],
    max_wait_seconds: float = 600,
    throttle_seconds: float = 1.0,
) -> AsyncIterator[ServerSentEvent]:
    """One SSE stream carrying status changes for *many* ids (a list page's rows).

    The per-item streams (`/sessions/{id}/stream`, `/groups/{id}/stream`) push
    full detail payloads and cost one connection, one semaphore slot and one
    Redis subscription each. A list page only needs each row's own status, and
    opening one stream per in-flight row exhausts the browser's per-origin
    connection limit on HTTP/1.1 (6) and the server's `MAX_SSE_CONNECTIONS`.
    This multiplexes them: one connection, one slot, narrow payloads.

    Protocol -- every event's data is `{"statuses": {id: status, ...}}`:
      * first event: a snapshot of every requested id that exists (deleted or
        unknown ids are simply absent);
      * later events: only ids whose status changed;
      * the last event is named `status_complete` (all watched ids have left
        `active_statuses`, or none was active to begin with) and the stream
        then ends, so the client should close rather than let EventSource
        auto-reconnect.
    The stream also ends silently after `max_wait_seconds`; a client that still
    has active rows reconnects and gets a fresh snapshot, which also covers
    status changes nothing published (e.g. the stale-session sweeper).

    Subscribes *before* taking the snapshot, so a change landing in between is
    caught by the subscription instead of lost.

    `refresh_on` is an allowlist of pub/sub event types that can change the
    status (see tasks/orchestration.py and tasks/checks.py). Everything else on
    these channels is per-target noise that would otherwise trigger a DB read
    per message. Refreshes are batched and throttled to one query per
    `throttle_seconds` however many rows changed.
    """
    watched = list(dict.fromkeys(ids))
    channels = {f"{channel_prefix}:{i}": i for i in watched}

    pubsub = redis.pubsub()
    await pubsub.subscribe(*channels)
    try:
        known = await fetch_statuses(watched)
        active = {i for i, s in known.items() if s in active_statuses}
        yield _status_event(dict(known), done=not active)
        if not active:
            return

        dirty: set[str] = set()
        last_refresh = time.monotonic()
        deadline = last_refresh + max_wait_seconds

        while time.monotonic() < deadline:
            if await request.is_disconnected():
                return

            # While a refresh is pending, only wait out the rest of the throttle
            # window (not a full poll) so a throttled change isn't delayed an
            # extra second.
            poll = 1.0
            if dirty:
                poll = max(0.05, min(poll, throttle_seconds - (time.monotonic() - last_refresh)))

            msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=poll)
            if msg and msg.get("data"):
                item_id = channels.get(_as_text(msg.get("channel")))
                if item_id in active and _event_type(msg["data"]) in refresh_on:
                    dirty.add(item_id)

            if not dirty or time.monotonic() - last_refresh < throttle_seconds:
                continue

            requested = sorted(dirty)
            dirty.clear()
            fresh = await fetch_statuses(requested)
            last_refresh = time.monotonic()

            changed = {i: s for i, s in fresh.items() if known.get(i) != s}
            known.update(fresh)
            for i in requested:
                if i not in fresh:  # deleted while we were watching it
                    known.pop(i, None)
            active = {i for i in active if known.get(i) in active_statuses}

            if changed or not active:
                yield _status_event(changed, done=not active)
            if not active:
                return
    finally:
        await pubsub.unsubscribe(*channels)
        await pubsub.close()
