"""Session API routes."""

import asyncio
import json
import time
from collections.abc import AsyncIterator, Collection, Sequence
from contextlib import aclosing
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from fastapi.sse import EventSourceResponse, ServerSentEvent
from sqlmodel import select

from ..config import MAX_SSE_CONNECTIONS
from ..database import DbSession, async_session_factory
from ..models import CheckResult, CheckSession, SessionTarget
from ..schemas import (
    CheckRedirectResponse,
    CheckResultPublic,
    IdentifierStr,
    PaginatedResponse,
    PinnedResponse,
    SessionCreate,
    SessionDetail,
    SessionListItem,
    SessionSummary,
    SessionTargetCounts,
    SessionUpdate,
    StatusResponse,
)
from ..services import session_service
from ..utils import InputValidationError, parse_check_params
from ..worker import queue
from ._serializers import result_to_public, session_to_list_item, session_to_public, target_to_public
from ._sse import sse_capacity_guard, stream_status_changes

_sse_semaphore = asyncio.Semaphore(MAX_SSE_CONNECTIONS)
_sse_guard = sse_capacity_guard(_sse_semaphore)

router = APIRouter(prefix="/sessions", tags=["sessions"])

# Same charset/length as IdentifierStr in schemas.py — this value flows into a K8s
# label selector and the source_workshop_guids JSON column, so it's validated here
# too even though it arrives as a raw path segment rather than a request body field.
_WORKSHOP_GUID_PATTERN = r"^[a-zA-Z0-9._-]+$"


# Hint to polling clients for how long to wait before the first status read.
# Observed URL-only sessions finish in ~5s and GUID-resolved ones in ~20s, so
# this is deliberately shorter than the typical run: a client that polls once
# at 5s learns the session is still running, which is the answer it needs to
# start backing off.
_POLL_RETRY_AFTER_SECONDS = 5


def _set_async_job_headers(response: Response, request: Request, session_id: str) -> None:
    """Advertise where and how often to poll for an async session's result.

    RFC 9110 async-job convention: Location points at the created resource,
    Retry-After suggests a poll interval. Without these a machine client has
    to hardcode both, so a future change to either is invisible to it.

    Location is the summary endpoint rather than the session itself -- it is
    the one built for repeated polling, and it carries the same verdict.

    Deliberately a relative reference, which RFC 9110 permits. Building an
    absolute URL from the request would embed whatever Host the backend was
    reached on -- for anything arriving via the frontend or dev-api-gateway
    that is the in-cluster address (http://backend:8000), which an external
    caller cannot resolve. A relative Location resolves correctly against
    whichever public host the client actually used.
    """
    response.headers["Location"] = f"{request.scope.get('root_path', '')}/api/sessions/{session_id}/summary"
    response.headers["Retry-After"] = str(_POLL_RETRY_AFTER_SECONDS)


@router.post("", response_model=CheckRedirectResponse, status_code=201)
async def create_session(body: SessionCreate, request: Request, response: Response, db: DbSession):
    """Create a new health-check session and return its ID."""
    try:
        parsed = parse_check_params(
            raw_urls=",".join(body.urls),
            raw_guids=",".join(body.guids),
            raw_ws_guids=",".join(body.workshop_guids),
            raw_resource_pools=",".join(body.resource_pools),
            session_name=body.name,
            cluster=body.babylon_cluster,
            url_separator=",",
        )
    except InputValidationError as e:
        raise HTTPException(status_code=422, detail=str(e)) from None

    sid = await session_service.create_session(
        db,
        name=parsed.session_name,
        urls=parsed.urls,
        guids=parsed.guids,
        babylon_cluster=parsed.babylon_cluster,
        workshop_guids=parsed.workshop_guids,
        resource_pools=parsed.resource_pools,
    )

    await queue.enqueue("run_session_checks", session_id=sid, request_id=request.state.request_id, timeout=900)

    _set_async_job_headers(response, request, sid)
    return CheckRedirectResponse(session_id=sid)


@router.get("", response_model=PaginatedResponse[SessionListItem])
async def list_sessions(
    db: DbSession,
    page: int = Query(1, ge=1),
    per_page: int = Query(20, ge=1, le=100),
    search: str | None = Query(None),
):
    """List sessions with pagination and search, newest first."""
    sessions, total = await session_service.load_sessions_paginated(
        db,
        page=page,
        per_page=per_page,
        search=search,
    )
    return PaginatedResponse(
        items=[session_to_list_item(s) for s in sessions],
        total=total,
        page=page,
        per_page=per_page,
    )


async def _fetch_session_statuses(session_ids: Sequence[str]) -> dict[str, str]:
    async with async_session_factory() as db:
        return await session_service.fetch_session_statuses(db, session_ids)


# Pub/sub event types (tasks/orchestration.py, tasks/checks.py) after which a
# session's own `status` has just changed: pending -> queued -> running, and
# -> completed/failed. Per-target events (target_started, targets_queued,
# target_update) never change it.
_SESSION_STATUS_EVENTS = frozenset({"session_queued", "session_running", "session_complete"})


# Not `/status-stream`: that is a single segment under /sessions, so it would be
# matched by the dev gateway's `GET /api/sessions/{session_id}` allowlist rule
# and exposed to external API keys. Two segments here keeps it internal, and the
# route is declared before `/{session_id}` regardless.
@router.get(
    "/stream/status",
    response_class=EventSourceResponse,
    dependencies=[Depends(_sse_guard)],
)
async def stream_session_statuses(
    request: Request,
    ids: Annotated[list[IdentifierStr], Query(min_length=1, max_length=100)],
) -> AsyncIterator[ServerSentEvent]:
    """One SSE stream of status changes for the sessions on a list page.

    Replaces opening `/{session_id}/stream` per row: see stream_status_changes
    for the protocol. Pass the ids as repeated `ids=` query parameters (max 100,
    matching the list endpoint's `per_page` cap).
    """
    # aclosing so a client disconnect closes the inner generator immediately,
    # running its pub/sub cleanup, rather than whenever it is garbage-collected.
    async with aclosing(
        stream_status_changes(
            request,
            redis=queue.redis,
            channel_prefix="session",
            ids=ids,
            fetch_statuses=_fetch_session_statuses,
            active_statuses=session_service.SESSION_ACTIVE_STATUSES,
            refresh_on=_SESSION_STATUS_EVENTS,
        )
    ) as events:
        async for event in events:
            yield event


@router.get("/workshop/{workshop_guid}", response_model=CheckRedirectResponse)
async def get_or_create_workshop_session(
    workshop_guid: Annotated[str, Path(pattern=_WORKSHOP_GUID_PATTERN, max_length=255)],
    request: Request,
    response: Response,
    db: DbSession,
):
    """Idempotent deep-link: reuse latest session for this workshop GUID, or create one.

    Does not require cluster in the URL — workshop resolution searches all
    configured clusters when empty. See session_service for the advisory-lock
    based concurrency guarantee (two simultaneous clicks do not spawn duplicates).
    """
    sid, created = await session_service.get_or_create_session_for_workshop_guid(db, workshop_guid)
    if created:
        await queue.enqueue("run_session_checks", session_id=sid, request_id=request.state.request_id, timeout=900)
    _set_async_job_headers(response, request, sid)
    return CheckRedirectResponse(session_id=sid)


@router.get("/{session_id}/summary", response_model=SessionSummary)
async def get_session_summary(session_id: str, db: DbSession):
    """Fixed-size session verdict, for polling by machine clients.

    Registered before GET /{session_id} so "summary" isn't swallowed as a
    session_id by the broader route.

    Unlike that endpoint, the response size doesn't grow with the number of
    showrooms -- targets are tallied in SQL rather than returned -- so a CI
    pipeline can poll this every few seconds at constant cost.
    """
    cs, counts = await session_service.fetch_session_summary(db, session_id)
    if not cs:
        raise HTTPException(status_code=404, detail="Session not found")
    return SessionSummary(
        session_id=cs.session_id,
        name=cs.name,
        display_label=cs.display_label,
        status=cs.status,
        reason=cs.reason,
        terminal=cs.status in ("completed", "failed"),
        counts=SessionTargetCounts(**counts),
        total=sum(counts.values()),
        created_at=cs.created_at,
        completed_at=cs.completed_at,
    )


@router.get("/{session_id}", response_model=SessionDetail)
async def get_session(
    session_id: str,
    db: DbSession,
    include_detail: Annotated[
        bool,
        Query(
            description=(
                "Include each result's `detail` (tabs, content pages, qa-automation log). Defaults to true "
                "so existing API consumers are unaffected. It is the bulk of the payload (7 MB of 8 MB for a "
                "1,099-target session), so clients that don't need it should pass false and fetch it per "
                "target from `/{session_id}/targets/{target_id}/results`."
            )
        ),
    ] = True,
):
    """Get full session detail with targets and results."""
    data = await session_service.fetch_session_data(db, session_id, with_detail=include_detail)
    cs = data["session"]
    if not cs:
        raise HTTPException(status_code=404, detail="Session not found")
    return SessionDetail(
        session=session_to_public(cs),
        targets=[target_to_public(t) for t in data["targets"]],
        results=[result_to_public(r, with_detail=include_detail) for r in data["results"]],
    )


@router.get("/{session_id}/targets/{target_id}/results", response_model=list[CheckResultPublic])
async def get_target_results(session_id: str, target_id: int, db: DbSession):
    """Full results, including `detail`, for one target. Newest first.

    The lazy counterpart to `GET /{session_id}?include_detail=false`: the UI
    calls it when a target is opened. 404 if the target isn't part of this
    session.
    """
    results = await session_service.fetch_target_results(db, session_id, target_id)
    if results is None:
        raise HTTPException(status_code=404, detail="Target not found")
    return [result_to_public(r) for r in results]


@router.post("/{session_id}/clone", response_model=CheckRedirectResponse)
async def clone_session(session_id: str, request: Request, response: Response, db: DbSession):
    """Clone an existing session and start new checks."""
    # Only the session's own fields are used; skip loading every result's detail.
    data = await session_service.fetch_session_data(db, session_id, with_detail=False)
    cs = data["session"]
    if not cs:
        raise HTTPException(status_code=404, detail="Session not found")

    sid = await session_service.create_session(
        db,
        name=cs.name,
        urls=cs.get_urls(),
        guids=cs.get_guids(),
        babylon_cluster=cs.babylon_cluster,
        display_label=cs.display_label,
        workshop_guids=cs.get_workshop_guids(),
        resource_pools=cs.get_resource_pools(),
    )

    await queue.enqueue("run_session_checks", session_id=sid, request_id=request.state.request_id, timeout=900)

    _set_async_job_headers(response, request, sid)
    return CheckRedirectResponse(session_id=sid)


@router.delete("/{session_id}", response_model=StatusResponse)
async def delete_session(session_id: str, db: DbSession):
    """Delete a session and all its targets and results."""
    result = await db.execute(select(CheckSession).where(CheckSession.session_id == session_id))
    if not result.scalars().first():
        raise HTTPException(status_code=404, detail="Session not found")
    await session_service.delete_session(db, session_id)
    return StatusResponse(status="deleted")


@router.patch("/{session_id}/pin", response_model=PinnedResponse)
async def toggle_pin(session_id: str, db: DbSession):
    """Toggle the pinned state of a session."""
    result = await db.execute(select(CheckSession).where(CheckSession.session_id == session_id))
    cs = result.scalars().first()
    if not cs:
        raise HTTPException(status_code=404, detail="Session not found")
    cs.pinned = not cs.pinned
    db.add(cs)
    await db.commit()
    return PinnedResponse(pinned=cs.pinned)


def _sse_update(
    session_id: str,
    status: str,
    targets_cache: dict[int, SessionTarget],
    results_cache: dict[int, CheckResult],
    session: "CheckSession | None" = None,
    *,
    only_targets: Collection[int] | None = None,
) -> ServerSentEvent:
    """Build a stream event from the in-memory caches.

    With `only_targets`, emit a `partial` update carrying just those targets and
    all of their results (the delta stream); otherwise the whole cache.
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
    event = "session_complete" if status in ("completed", "failed") else "session_update"
    return ServerSentEvent(data=update, event=event)


# Delta stream: at most one event per this many seconds, however many pub/sub
# messages arrived. A 1,099-target run emits ~2,200 target events within a few
# minutes; without this each one would cost a DB read and an SSE event.
DELTA_COALESCE_SECONDS = 0.25
SESSION_STREAM_MAX_IDLE_SECONDS = 600
_TERMINAL_SESSION_STATUSES = frozenset({"completed", "failed"})


async def _load_session_slim(session_id: str) -> dict:
    async with async_session_factory() as db:
        return await session_service.fetch_session_data(db, session_id, with_detail=False)


async def _load_targets_slim(session_id: str, target_ids: Sequence[int]):
    async with async_session_factory() as db:
        return await session_service.fetch_targets_with_results(db, session_id, target_ids)


async def stream_session_deltas(
    request: Request,
    *,
    redis,
    session_id: str,
    load_session,
    load_targets,
    max_idle_seconds: float = SESSION_STREAM_MAX_IDLE_SECONDS,
    coalesce_seconds: float = DELTA_COALESCE_SECONDS,
) -> AsyncIterator[ServerSentEvent]:
    """Incremental, coalesced variant of the session stream (`?mode=delta`).

    The legacy stream answers *every* pub/sub message with the whole session,
    so total bytes grow with targets squared. This one:
      * sends a full snapshot first, and again after `session_queued`,
        `session_running` or an unknown target (`partial=false`);
      * otherwise sends `partial=true` events holding only the targets that
        changed, with all of their results;
      * folds a burst of messages into one event and one `IN (...)` query: an
        event goes out immediately if `coalesce_seconds` have passed since the
        last one, else when the window closes (leading edge, so a lone event
        isn't delayed);
      * flushes immediately on `session_complete`, which ends the stream.
    Like the legacy stream it ends silently after `max_idle_seconds` without a
    message, and subscribes before reading so nothing is lost in between.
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
        yield _sse_update(session_id, status, targets_cache, results_cache, session=cs)
        if status in _TERMINAL_SESSION_STATUSES:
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
                raw = msg["data"]
                event_data = json.loads(raw.decode() if isinstance(raw, bytes) else raw)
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
                yield _sse_update(session_id, status, targets_cache, results_cache, session=cs)
                if complete:
                    return
            else:
                if reload_ids:
                    targets, results = await load_targets(session_id, sorted(reload_ids))
                    for t in targets:
                        targets_cache[t.id] = t
                    for r in results:
                        results_cache[r.id] = r
                yield _sse_update(session_id, status, targets_cache, results_cache, only_targets=touched)

            reload_ids.clear()
            touched.clear()
            resync = False
            last_flush = time.monotonic()
    finally:
        await pubsub.unsubscribe(f"session:{session_id}")
        await pubsub.close()


@router.get(
    "/{session_id}/stream",
    response_class=EventSourceResponse,
    dependencies=[Depends(_sse_guard)],
)
async def stream_session(
    session_id: str,
    request: Request,
    mode: Annotated[
        Literal["full", "delta"],
        Query(
            description=(
                "`full` (default, the legacy protocol): every event carries every target and result. "
                "`delta`: a full snapshot first, then `partial` events holding only the changed targets, "
                "coalesced. Opt-in so a browser tab running an older frontend keeps working across a deploy."
            )
        ),
    ] = "full",
) -> AsyncIterator[ServerSentEvent]:
    """SSE stream for live session progress updates via Redis Pub/Sub.

    Uses an in-memory cache so that frequent target_update events only
    fetch the single changed target from the DB instead of the entire
    session.  Full refreshes are limited to initial load and session
    completion.
    """
    if mode == "delta":
        async with aclosing(
            stream_session_deltas(
                request,
                redis=queue.redis,
                session_id=session_id,
                load_session=_load_session_slim,
                load_targets=_load_targets_slim,
            )
        ) as events:
            async for event in events:
                yield event
        return

    MAX_WAIT_SECONDS = 600

    async def _full_refresh(session_id):
        """Re-fetch all session data from DB and rebuild caches."""
        async with async_session_factory() as db:
            return await session_service.fetch_session_data(db, session_id, with_detail=False)

    redis = queue.redis
    pubsub = redis.pubsub()
    await pubsub.subscribe(f"session:{session_id}")
    try:
        data = await _full_refresh(session_id)

        cs = data["session"]
        if not cs:
            return

        session_status = cs.status
        targets_cache: dict[int, SessionTarget] = {t.id: t for t in data["targets"]}
        results_cache: dict[int, CheckResult] = {r.id: r for r in data["results"]}

        yield _sse_update(
            session_id,
            session_status,
            targets_cache,
            results_cache,
            session=cs,
        )

        if session_status in ("completed", "failed"):
            return

        elapsed = 0
        while elapsed < MAX_WAIT_SECONDS:
            if await request.is_disconnected():
                return

            msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
            if msg and msg.get("data"):
                raw = msg["data"]
                if isinstance(raw, bytes):
                    raw = raw.decode()
                event_data = json.loads(raw)
                event_type = event_data.get("type")

                if event_type == "session_complete":
                    data = await _full_refresh(session_id)
                    if data["session"]:
                        targets_cache = {t.id: t for t in data["targets"]}
                        results_cache = {r.id: r for r in data["results"]}
                        yield _sse_update(
                            session_id,
                            data["session"].status,
                            targets_cache,
                            results_cache,
                            session=data["session"],
                        )
                    return

                if event_type == "target_update":
                    target_id = event_data.get("target_id")
                    if target_id:
                        async with async_session_factory() as db:
                            target, results = await session_service.fetch_target_with_results(
                                db,
                                target_id,
                                with_detail=False,
                            )
                        if target:
                            targets_cache[target.id] = target
                        for r in results:
                            results_cache[r.id] = r
                    yield _sse_update(
                        session_id,
                        session_status,
                        targets_cache,
                        results_cache,
                    )

                elif event_type in ("session_queued", "session_running"):
                    data = await _full_refresh(session_id)
                    if data["session"]:
                        cs = data["session"]
                        session_status = cs.status
                        targets_cache = {t.id: t for t in data["targets"]}
                        results_cache = {r.id: r for r in data["results"]}
                    yield _sse_update(
                        session_id,
                        session_status,
                        targets_cache,
                        results_cache,
                        session=cs,
                    )

                elif event_type == "targets_queued":
                    target_ids = event_data.get("target_ids", [])
                    has_unknown = any(tid not in targets_cache for tid in target_ids)
                    if has_unknown:
                        data = await _full_refresh(session_id)
                        if data["session"]:
                            targets_cache = {t.id: t for t in data["targets"]}
                            results_cache = {r.id: r for r in data["results"]}
                    else:
                        for tid in target_ids:
                            targets_cache[tid].status = "queued"
                    yield _sse_update(
                        session_id,
                        session_status,
                        targets_cache,
                        results_cache,
                    )

                elif event_type == "target_started":
                    target_id = event_data.get("target_id")
                    if target_id in targets_cache:
                        # Known target: flip it in memory, no DB read.
                        targets_cache[target_id].status = "running"
                    else:
                        data = await _full_refresh(session_id)
                        if data["session"]:
                            targets_cache = {t.id: t for t in data["targets"]}
                            results_cache = {r.id: r for r in data["results"]}
                    yield _sse_update(
                        session_id,
                        session_status,
                        targets_cache,
                        results_cache,
                    )
            else:
                elapsed += 1
    finally:
        await pubsub.unsubscribe(f"session:{session_id}")
        await pubsub.close()
