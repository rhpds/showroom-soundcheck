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
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Sequence

from fastapi import HTTPException, Request
from fastapi.sse import ServerSentEvent

from ..models import CheckResult, CheckSession, SessionTarget
from ..schemas import SessionUpdate
from ..services.session_service import SESSION_TERMINAL_STATUSES
from ._serializers import result_to_public, session_to_public, target_to_public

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


# Per-session stream: both protocols end silently after this long without a
# pub/sub message. A client that still cares reconnects and gets a fresh snapshot.
SESSION_STREAM_MAX_IDLE_SECONDS = 600

# Delta stream: at most one event per this many seconds, however many pub/sub
# messages arrived. A 1,099-target run emits ~2,200 target events within a few
# minutes; without this each one would cost a DB read and an SSE event.
DELTA_COALESCE_SECONDS = 0.25


def session_update_event(
    session_id: str,
    status: str,
    targets_cache: dict[int, SessionTarget],
    results_cache: dict[int, CheckResult],
    session: CheckSession | None = None,
    *,
    only_targets: Collection[int] | None = None,
) -> ServerSentEvent:
    """Build a per-session stream event from the in-memory caches.

    With `only_targets`, emit a `partial` update carrying just those targets and
    all of their results (the delta stream); otherwise the whole cache.

    `session` is the contract the frontend relies on to tell a resync from a
    delta: it is set on every full snapshot and `None` on every partial update.
    The workshops page (`checkStatuses.svelte.ts`) reads only `session.status`,
    so it silently ignores partial events and still sees every status change.
    """
    if only_targets is None:
        targets = list(targets_cache.values())
        results = list(results_cache.values())
    else:
        wanted = set(only_targets)
        targets = [t for tid, t in targets_cache.items() if tid in wanted]
        results = [r for r in results_cache.values() if r.target_id in wanted]
    update = SessionUpdate(
        session_id=session_id,
        status=status,
        partial=only_targets is not None,
        session=session_to_public(session) if session else None,
        targets=[target_to_public(t) for t in targets],
        # Stream events never carry `detail`; the UI fetches it per target from
        # /{session_id}/targets/{id}/results.
        results=[result_to_public(r, with_detail=False) for r in results],
    )
    event = "session_complete" if status in SESSION_TERMINAL_STATUSES else "session_update"
    return ServerSentEvent(data=update, event=event)


async def stream_session_deltas(
    request: Request,
    *,
    redis,
    session_id: str,
    load_session: Callable[[str], Awaitable[dict]],
    load_targets: Callable[[str, Sequence[int]], Awaitable[tuple[list[SessionTarget], list[CheckResult]]]],
    max_idle_seconds: float = SESSION_STREAM_MAX_IDLE_SECONDS,
    coalesce_seconds: float = DELTA_COALESCE_SECONDS,
) -> AsyncIterator[ServerSentEvent]:
    """Incremental, coalesced variant of the session stream (`?mode=delta`).

    The legacy stream answers *every* pub/sub message with the whole session,
    so total bytes grow with targets squared. This one:
      * sends a full snapshot first, and again after `session_queued`,
        `session_running` or a `target_started`/`targets_queued` for a target
        it hasn't seen (`partial=false`);
      * otherwise sends `partial=true` events holding only the targets that
        changed, with all of their results. A `target_update` for an unseen
        target is *not* a resync: its row is read from the DB and the client
        appends it;
      * folds a burst of messages into one event and one `IN (...)` query: an
        event goes out immediately if `coalesce_seconds` have passed since the
        last one, else when the window closes (leading edge, so a lone event
        isn't delayed);
      * flushes immediately on `session_complete`, which ends the stream.
    Like the legacy stream it ends silently after `max_idle_seconds` without a
    message, and subscribes before reading so nothing is lost in between.

    `load_session` and `load_targets` read the DB, so the caller owns the
    session factory (and tests can pass fakes).
    """
    pubsub = redis.pubsub()
    await pubsub.subscribe(f"session:{session_id}")
    try:
        data = await load_session(session_id)
        cs = data["session"]
        if not cs:
            return
        status = cs.status
        targets_cache: dict[int, SessionTarget] = {t.id: t for t in data["targets"]}
        results_cache: dict[int, CheckResult] = {r.id: r for r in data["results"]}
        yield session_update_event(session_id, status, targets_cache, results_cache, session=cs)
        if status in SESSION_TERMINAL_STATUSES:
            return

        reload_ids: set[int] = set()  # re-read from the DB at the next flush
        touched: set[int] = set()  # included in the next event (reload_ids plus in-memory flips)
        resync = False  # next event must be a full snapshot
        complete = False
        last_flush = last_message = time.monotonic()

        while True:
            if await request.is_disconnected():
                return
            now = time.monotonic()
            if now - last_message >= max_idle_seconds:
                return

            pending = resync or complete or bool(touched)
            poll = 1.0
            if pending:
                poll = max(0.01, min(poll, coalesce_seconds - (now - last_flush)))

            msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=poll)
            if msg and msg.get("data"):
                last_message = time.monotonic()
                event_data = json.loads(_as_text(msg["data"]))
                event_type = event_data.get("type")

                if event_type == "session_complete":
                    complete = True
                elif event_type in ("session_queued", "session_running"):
                    resync = True
                elif event_type == "target_update":
                    target_id = event_data.get("target_id")
                    if target_id:
                        reload_ids.add(target_id)
                        touched.add(target_id)
                elif event_type == "targets_queued":
                    for target_id in event_data.get("target_ids", []):
                        if target_id in targets_cache:
                            targets_cache[target_id].status = "queued"
                            touched.add(target_id)
                        else:
                            resync = True
                elif event_type == "target_started":
                    target_id = event_data.get("target_id")
                    if target_id in targets_cache:
                        # Known target: flip it in memory, no DB read.
                        targets_cache[target_id].status = "running"
                        touched.add(target_id)
                    else:
                        resync = True

            pending = resync or complete or bool(touched)
            if not pending or (not complete and time.monotonic() - last_flush < coalesce_seconds):
                continue

            if resync or complete:
                data = await load_session(session_id)
                cs = data["session"]
                if not cs:
                    return
                status = cs.status
                targets_cache = {t.id: t for t in data["targets"]}
                results_cache = {r.id: r for r in data["results"]}
                yield session_update_event(session_id, status, targets_cache, results_cache, session=cs)
                if complete:
                    return
            else:
                if reload_ids:
                    targets, results = await load_targets(session_id, sorted(reload_ids))
                    for t in targets:
                        targets_cache[t.id] = t
                    for r in results:
                        results_cache[r.id] = r
                yield session_update_event(session_id, status, targets_cache, results_cache, only_targets=touched)

            reload_ids.clear()
            touched.clear()
            resync = False
            last_flush = time.monotonic()
    finally:
        await pubsub.unsubscribe(f"session:{session_id}")
        await pubsub.close()
