"""Group API routes."""

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Sequence
from contextlib import aclosing
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from fastapi.sse import EventSourceResponse, ServerSentEvent
from sqlmodel import col, select

from ..config import MAX_SSE_CONNECTIONS
from ..database import DbSession, async_session_factory
from ..models import CheckSession, GroupRun, SessionGroup, SessionTarget
from ..schemas import (
    GroupCreate,
    GroupDetail,
    GroupListItem,
    GroupPublic,
    GroupRename,
    GroupRunAccepted,
    GroupRunRequest,
    GroupSummariesResponse,
    GroupSummary,
    GroupUpsert,
    GroupUpsertResponse,
    IdentifierStr,
    NameResponse,
    PaginatedResponse,
    PinnedResponse,
    SessionListItem,
    SourceRequest,
    StatusResponse,
    TargetPublic,
)
from ..services import session_service
from ..tasks.events import is_metadata_syncing, mark_metadata_syncing, publish_group_event
from ..worker import queue
from ._serializers import (
    group_to_list_item,
    group_to_public,
    run_to_public,
    session_to_list_item,
    target_to_public,
)
from ._sse import sse_capacity_guard, stream_status_changes

router = APIRouter(prefix="/groups", tags=["groups"])
logger = logging.getLogger(__name__)

# Suggested poll interval for a run's summary (RFC 9110 Retry-After), matching
# routes/sessions.py for the same reason: a client should not hardcode it.
_POLL_RETRY_AFTER_SECONDS = 3

_sse_semaphore = asyncio.Semaphore(MAX_SSE_CONNECTIONS)
_sse_guard = sse_capacity_guard(_sse_semaphore)


@router.post(
    "",
    response_model=GroupPublic,
    status_code=201,
    responses={
        200: {"model": GroupPublic, "description": "Existing group returned: name/sources/cluster matched"},
    },
)
async def create_group(body: GroupCreate, response: Response, db: DbSession):
    """Create a new check group.

    By default this is idempotent on content: a request whose name, sources and
    babylon_cluster exactly match an existing group returns that group (200)
    instead of creating a duplicate (201). Set force_create=true to always
    create a new group regardless of existing matches.
    """
    if not body.name.strip():
        raise HTTPException(status_code=422, detail="Group name is required")
    if not body.guids and not body.workshop_guids and not body.resource_pools:
        raise HTTPException(status_code=422, detail="Add at least one GUID, workshop GUID, or resource pool")

    cluster = body.babylon_cluster.strip() if body.babylon_cluster.strip() != "(auto)" else ""

    if body.force_create:
        grp = await session_service.create_group(
            db,
            name=body.name.strip(),
            guids=body.guids,
            workshop_guids=body.workshop_guids,
            resource_pools=body.resource_pools,
            babylon_cluster=cluster,
        )
        created = True
    else:
        grp, created = await session_service.get_or_create_group(
            db,
            name=body.name.strip(),
            guids=body.guids,
            workshop_guids=body.workshop_guids,
            resource_pools=body.resource_pools,
            babylon_cluster=cluster,
        )

    if not created:
        response.status_code = 200
        return group_to_public(grp)

    # create_group redirects the caller straight to the group detail page,
    # which opens the SSE stream on load -- mark syncing first so that
    # stream's first fetch reflects the in-flight sync_metadata job instead
    # of a blank source_metadata with no indication it's still loading.
    await mark_metadata_syncing(queue.redis, grp.group_id)
    await queue.enqueue("sync_metadata", group_id=grp.group_id)

    return group_to_public(grp, metadata_syncing=True)


@router.get("", response_model=PaginatedResponse[GroupListItem])
async def list_groups(
    db: DbSession,
    page: int = Query(1, ge=1),
    per_page: int = Query(20, ge=1, le=100),
    search: str | None = Query(None),
):
    """List groups with pagination and search, newest first."""
    groups, total = await session_service.load_groups_paginated(
        db,
        page=page,
        per_page=per_page,
        search=search,
    )
    return PaginatedResponse(
        items=[group_to_list_item(g) for g in groups],
        total=total,
        page=page,
        per_page=per_page,
    )


async def _fetch_group_statuses(group_ids: Sequence[str]) -> dict[str, str]:
    async with async_session_factory() as db:
        return await session_service.fetch_group_statuses(db, group_ids)


# Pub/sub event type (tasks/orchestration.py, tasks/checks.py) published after
# a session finalizes and its run may have finalized the group: the only point
# at which a *running* group's own `status` changes under a watcher. Starting a
# run sets `running` synchronously in the POST handler, with no event.
_GROUP_STATUS_EVENTS = frozenset({"group_updated"})


# Two segments (not `/status-stream`) to stay out of the `/{group_id}` shape --
# see the matching comment in routes/sessions.py.
@router.get(
    "/stream/status",
    response_class=EventSourceResponse,
    dependencies=[Depends(_sse_guard)],
)
async def stream_group_statuses(
    request: Request,
    ids: Annotated[list[IdentifierStr], Query(min_length=1, max_length=100)],
) -> AsyncIterator[ServerSentEvent]:
    """One SSE stream of status changes for the groups on a list page.

    Replaces opening `/{group_id}/stream` per row (each of which re-queries the
    full GroupDetail on every event): see stream_status_changes for the
    protocol. Pass the ids as repeated `ids=` query parameters (max 100).
    """
    async with aclosing(
        stream_status_changes(
            request,
            redis=queue.redis,
            channel_prefix="group",
            ids=ids,
            fetch_statuses=_fetch_group_statuses,
            active_statuses=session_service.GROUP_ACTIVE_STATUSES,
            refresh_on=_GROUP_STATUS_EVENTS,
        )
    ) as events:
        async for event in events:
            yield event


@router.put(
    "/by-key/{external_key}",
    response_model=GroupUpsertResponse,
    responses={
        201: {"model": GroupUpsertResponse, "description": "Group created"},
        200: {"model": GroupUpsertResponse, "description": "Existing group reconciled (or already identical)"},
    },
)
async def upsert_group_by_key(
    external_key: Annotated[IdentifierStr, Path()],
    body: GroupUpsert,
    response: Response,
    db: DbSession,
):
    """Create or reconcile the group named by a caller-chosen key.

    Idempotent: the body is the full desired definition, so sources not listed
    are removed. A repeat call with the same body changes nothing. Only groups
    that carry an external key are reachable here; a UI-created group cannot be
    edited through this route. Past sessions of a removed source stay as history.
    """
    if not body.name.strip():
        raise HTTPException(status_code=422, detail="Group name is required")
    if not body.guids and not body.workshop_guids and not body.resource_pools:
        raise HTTPException(status_code=422, detail="Add at least one GUID, workshop GUID, or resource pool")

    cluster = body.babylon_cluster.strip() if body.babylon_cluster.strip() != "(auto)" else ""
    grp, created, sources_changed = await session_service.upsert_group_by_key(
        db,
        external_key=external_key,
        name=body.name,
        guids=body.guids,
        workshop_guids=body.workshop_guids,
        resource_pools=body.resource_pools,
        babylon_cluster=cluster,
    )
    if sources_changed:
        # Same reasoning as add_source/create_group: flag it before enqueueing
        # so a stream opened right after sees the sync in flight.
        await mark_metadata_syncing(queue.redis, grp.group_id)
        await queue.enqueue("sync_metadata", group_id=grp.group_id)

    response.status_code = 201 if created else 200
    return GroupUpsertResponse(
        group_id=grp.group_id,
        external_key=external_key,
        name=grp.name,
        created=created,
        sources_changed=sources_changed,
        source_count=len(session_service.group_sources(grp)),
    )


# Registered before `/{group_id}` below: "summaries" must not be read as a group id.
@router.get("/summaries", response_model=GroupSummariesResponse)
async def get_group_summaries(
    db: DbSession,
    external_keys: Annotated[list[IdentifierStr], Query(min_length=1, max_length=100)],
):
    """Summaries for several keyed groups at once (repeat ``external_keys=``).

    Same payload as ``GET /{group_id}/summary`` per group, in four queries
    however many keys. Unknown keys are listed in ``not_found`` rather than
    failing the call, so one deleted group does not blank a whole poll.
    """
    keys = list(dict.fromkeys(external_keys))
    rows = await db.execute(select(SessionGroup).where(col(SessionGroup.external_key).in_(keys)))
    groups = {g.external_key: g for g in rows.scalars().all()}
    found = [groups[k] for k in keys if k in groups]
    return GroupSummariesResponse(
        summaries=await session_service.fetch_group_summaries(db, found),
        not_found=[k for k in keys if k not in groups],
    )


async def _fetch_group_detail(group_id: str) -> GroupDetail | None:
    """Fetch full group detail from DB, merged with the live metadata-sync flag.

    Returns None if group not found.
    """
    metadata_syncing = await is_metadata_syncing(queue.redis, group_id)
    async with async_session_factory() as db:
        grp_result = await db.execute(select(SessionGroup).where(SessionGroup.group_id == group_id))
        grp = grp_result.scalars().first()
        if not grp:
            return None

        runs_result = await db.execute(
            select(GroupRun).where(GroupRun.group_id == group_id).order_by(col(GroupRun.created_at).desc())
        )
        runs = list(runs_result.scalars().all())

        run_ids = [r.run_id for r in runs]
        run_sessions: dict[str, list[SessionListItem]] = {}
        targets_by_session: dict[str, list[TargetPublic]] = {}

        if run_ids:
            all_cs_result = await db.execute(
                select(CheckSession)
                .where(CheckSession.group_run_id.in_(run_ids))  # type: ignore[union-attr]
                .order_by(col(CheckSession.created_at).asc())
            )
            all_cs = list(all_cs_result.scalars().all())

            for cs in all_cs:
                run_sessions.setdefault(cs.group_run_id or "", []).append(session_to_list_item(cs))

            session_ids = [cs.session_id for cs in all_cs]
            if session_ids:
                all_targets_result = await db.execute(
                    select(SessionTarget).where(
                        SessionTarget.session_id.in_(session_ids)  # type: ignore[union-attr]
                    )
                )
                for t in all_targets_result.scalars().all():
                    targets_by_session.setdefault(t.session_id, []).append(target_to_public(t))

        return GroupDetail(
            group=group_to_public(grp, metadata_syncing=metadata_syncing),
            runs=[run_to_public(r) for r in runs],
            run_sessions=run_sessions,
            targets_by_session=targets_by_session,
        )


@router.get("/{group_id}", response_model=GroupDetail)
async def get_group(group_id: str):
    """Get full group detail with runs, sessions, and targets."""
    detail = await _fetch_group_detail(group_id)
    if not detail:
        raise HTTPException(status_code=404, detail="Group not found")
    return detail


def _group_has_active(detail: GroupDetail) -> bool:
    return (
        detail.group.status == "running"
        or detail.group.metadata_syncing
        or any(r.status == "running" for r in detail.runs)
    )


@router.get(
    "/{group_id}/stream",
    response_class=EventSourceResponse,
    dependencies=[Depends(_sse_guard)],
)
async def stream_group(group_id: str, request: Request) -> AsyncIterator[ServerSentEvent]:
    """SSE stream for live group progress updates.

    Subscribes to the group's Redis Pub/Sub channel and re-fetches
    the full GroupDetail on each event.  Throttled to at most one
    DB refresh per second to handle bursts of target completions.
    """
    MAX_WAIT_SECONDS = 600
    THROTTLE_SECONDS = 1.0

    redis = queue.redis
    pubsub = redis.pubsub()
    await pubsub.subscribe(f"group:{group_id}")
    try:
        detail = await _fetch_group_detail(group_id)
        if not detail:
            return

        has_active = _group_has_active(detail)
        yield ServerSentEvent(data=detail, event="group_update" if has_active else "group_complete")
        if not has_active:
            return

        elapsed = 0
        last_yield = time.monotonic()
        pending_refresh = False

        while elapsed < MAX_WAIT_SECONDS:
            if await request.is_disconnected():
                return

            msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
            if msg and msg.get("data"):
                now = time.monotonic()
                if now - last_yield < THROTTLE_SECONDS:
                    pending_refresh = True
                    continue
            elif pending_refresh:
                pass
            else:
                elapsed += 1
                continue

            pending_refresh = False
            detail = await _fetch_group_detail(group_id)
            if not detail:
                return

            has_active = _group_has_active(detail)
            yield ServerSentEvent(data=detail, event="group_update" if has_active else "group_complete")
            last_yield = time.monotonic()

            if not has_active:
                return
    finally:
        await pubsub.unsubscribe(f"group:{group_id}")
        await pubsub.close()


@router.get("/{group_id}/summary", response_model=GroupSummary)
async def get_group_summary(group_id: str, db: DbSession):
    """Fixed-size verdict for polling: one entry per current source.

    Per source, the newest session decides, with target counts, ``started_at``,
    ``last_progress_at`` and the session id to link to. A source that has never
    run is listed with a null ``session_id``. Cost does not grow with the number
    of showrooms or the number of past runs.
    """
    grp = (await db.execute(select(SessionGroup).where(SessionGroup.group_id == group_id))).scalars().first()
    if not grp:
        raise HTTPException(status_code=404, detail="Group not found")
    return (await session_service.fetch_group_summaries(db, [grp]))[0]


@router.post("/{group_id}/runs", response_model=GroupRunAccepted, status_code=202)
async def create_group_run(group_id: str, body: GroupRunRequest, request: Request, response: Response, db: DbSession):
    """Start one run over all, or a chosen subset, of the group's sources.

    Unlike ``/run`` and ``/run-source`` the run and its sessions exist when this
    returns, so the caller gets ``run_id`` and can poll ``GET /{group_id}/summary``
    straight away. Checks are enqueued afterwards; if the queue is down the
    sessions are left ``pending`` and the stale sweep closes them.

    There is deliberately **no active-run guard**: a second call while a run is
    active creates a second run and both finish. A caller that wants to refuse or
    confirm a re-run checks the summary first. ``priority="high"`` runs the
    checks on the priority queue.
    """
    grp = (await db.execute(select(SessionGroup).where(SessionGroup.group_id == group_id))).scalars().first()
    if not grp:
        raise HTTPException(status_code=404, detail="Group not found")

    if body.sources is None:
        chosen = session_service.group_sources(grp)
    else:
        if not body.sources:
            raise HTTPException(status_code=422, detail="sources must not be empty; omit it to run every source")
        chosen = list(dict.fromkeys((s.source_type, s.source_value) for s in body.sources))
        current = set(session_service.group_sources(grp))
        unknown = [f"{t}:{v}" for t, v in chosen if (t, v) not in current]
        if unknown:
            raise HTTPException(status_code=422, detail=f"Not sources of this group: {', '.join(unknown)}")
    if not chosen:
        raise HTTPException(status_code=422, detail="The group has no sources to run")

    run_id, session_ids = await session_service.create_run_sessions(async_session_factory, group_id, chosen)
    if not run_id:
        raise HTTPException(status_code=404, detail="Group not found")

    await publish_group_event(queue.redis, group_id, "run_started")
    try:
        for sid in session_ids:
            await queue.enqueue(
                "run_session_checks",
                session_id=sid,
                request_id=request.state.request_id,
                # Not "priority": that is a field on SAQ's Job, so enqueue() would set
                # the job's own attribute and never pass it to the task.
                run_priority=body.priority,
                timeout=900,
            )
    except Exception as exc:
        logger.exception("Could not enqueue run %s for group %s", run_id, group_id)
        raise HTTPException(
            status_code=503, detail="Job queue unavailable; the run will be closed by the sweep"
        ) from exc

    response.headers["Location"] = f"{request.scope.get('root_path', '')}/api/groups/{group_id}/summary"
    response.headers["Retry-After"] = str(_POLL_RETRY_AFTER_SECONDS)
    return GroupRunAccepted(run_id=run_id, group_id=group_id, session_count=len(session_ids), priority=body.priority)


@router.post("/{group_id}/run", response_model=StatusResponse)
async def run_group(group_id: str, request: Request, db: DbSession):
    """Run checks for all sources in the group."""
    grp_result = await db.execute(select(SessionGroup).where(SessionGroup.group_id == group_id))
    grp = grp_result.scalars().first()
    if not grp:
        raise HTTPException(status_code=404, detail="Group not found")

    # Flip status to "running" here, synchronously, rather than waiting for
    # the run_group task to do it (inside _create_group_sessions). The
    # frontend opens the SSE stream immediately after this POST resolves;
    # without this, the stream's first fetch can still see the old/terminal
    # status, decide nothing is active, and close before the worker ever
    # publishes a group_update -- the exact bug that stale UI came from.
    grp.status = "running"
    db.add(grp)
    await db.commit()

    await queue.enqueue("run_group", group_id=group_id, request_id=request.state.request_id, timeout=1800)

    return StatusResponse(status="started")


@router.post("/{group_id}/run-source", response_model=StatusResponse)
async def run_source(group_id: str, body: SourceRequest, request: Request, db: DbSession):
    """Run checks for a single source of the group."""
    grp_result = await db.execute(select(SessionGroup).where(SessionGroup.group_id == group_id))
    grp = grp_result.scalars().first()
    if not grp:
        raise HTTPException(status_code=404, detail="Group not found")

    # See run_group above for why this is set synchronously before enqueueing.
    grp.status = "running"
    db.add(grp)
    await db.commit()

    await queue.enqueue(
        "run_single_source",
        group_id=group_id,
        source_type=body.source_type,
        source_value=body.source_value,
        request_id=request.state.request_id,
        timeout=1800,
    )

    return StatusResponse(status="started")


@router.patch("/{group_id}/name", response_model=NameResponse)
async def rename_group(group_id: str, body: GroupRename, db: DbSession):
    """Rename a group."""
    grp_result = await db.execute(select(SessionGroup).where(SessionGroup.group_id == group_id))
    grp = grp_result.scalars().first()
    if not grp:
        raise HTTPException(status_code=404, detail="Group not found")

    grp.name = body.name.strip()
    session_service.refresh_content_hash(grp)
    db.add(grp)
    await db.commit()
    return NameResponse(name=grp.name)


@router.post("/{group_id}/sources", response_model=StatusResponse)
async def add_source(group_id: str, body: SourceRequest, db: DbSession):
    """Add a source to the group."""
    if not body.source_value.strip():
        raise HTTPException(status_code=422, detail="Value is required")

    grp_result = await db.execute(select(SessionGroup).where(SessionGroup.group_id == group_id))
    grp = grp_result.scalars().first()
    if not grp:
        raise HTTPException(status_code=404, detail="Group not found")

    if body.source_type == "rc_guid":
        items = list(grp.get_guids())
        if body.source_value not in items:
            items.append(body.source_value)
            grp.source_guids = items
    elif body.source_type == "workshop_guid":
        items = list(grp.get_workshop_guids())
        if body.source_value not in items:
            items.append(body.source_value)
            grp.source_workshop_guids = items
    elif body.source_type == "pool":
        items = list(grp.get_resource_pools())
        if body.source_value not in items:
            items.append(body.source_value)
            grp.source_resource_pools = items
    else:
        raise HTTPException(status_code=422, detail=f"Invalid source_type: {body.source_type}")

    session_service.refresh_content_hash(grp)
    db.add(grp)
    await db.commit()

    # The frontend reloads the group detail (and opens the SSE stream if
    # active) right after this returns -- mark syncing first so that fetch
    # reflects the in-flight sync_metadata job instead of racing it.
    await mark_metadata_syncing(queue.redis, group_id)
    await queue.enqueue("sync_metadata", group_id=group_id)

    return StatusResponse(status="added")


@router.delete("/{group_id}/sources/{source_type}/{source_value}", response_model=StatusResponse)
async def remove_source(
    group_id: str,
    source_type: Literal["rc_guid", "workshop_guid", "pool"],
    source_value: str,
    db: DbSession,
):
    """Remove a source from the group."""
    grp_result = await db.execute(select(SessionGroup).where(SessionGroup.group_id == group_id))
    grp = grp_result.scalars().first()
    if not grp:
        raise HTTPException(status_code=404, detail="Group not found")

    if source_type == "rc_guid":
        grp.source_guids = [g for g in grp.get_guids() if g != source_value]
    elif source_type == "workshop_guid":
        grp.source_workshop_guids = [g for g in grp.get_workshop_guids() if g != source_value]
    elif source_type == "pool":
        grp.source_resource_pools = [p for p in grp.get_resource_pools() if p != source_value]

    meta_key = f"{source_type}:{source_value}"
    meta_map = dict(grp.get_source_metadata())
    meta_map.pop(meta_key, None)
    grp.member_metadata = meta_map

    session_service.refresh_content_hash(grp)
    db.add(grp)
    await db.commit()
    return StatusResponse(status="removed")


@router.delete("/{group_id}", response_model=StatusResponse)
async def delete_group(group_id: str, db: DbSession):
    """Delete a group and all its runs, sessions, targets, and results."""
    grp_result = await db.execute(select(SessionGroup).where(SessionGroup.group_id == group_id))
    if not grp_result.scalars().first():
        raise HTTPException(status_code=404, detail="Group not found")
    await session_service.delete_group(db, group_id)
    return StatusResponse(status="deleted")


@router.patch("/{group_id}/pin", response_model=PinnedResponse)
async def toggle_pin(group_id: str, db: DbSession):
    """Toggle the pinned state of a group."""
    grp_result = await db.execute(select(SessionGroup).where(SessionGroup.group_id == group_id))
    grp = grp_result.scalars().first()
    if not grp:
        raise HTTPException(status_code=404, detail="Group not found")
    grp.pinned = not grp.pinned
    db.add(grp)
    await db.commit()
    return PinnedResponse(pinned=grp.pinned)


@router.post("/{group_id}/sync-metadata", response_model=StatusResponse)
async def sync_metadata(group_id: str, db: DbSession):
    """Refresh K8s metadata for all group sources."""
    grp_result = await db.execute(select(SessionGroup).where(SessionGroup.group_id == group_id))
    if not grp_result.scalars().first():
        raise HTTPException(status_code=404, detail="Group not found")

    # Set before enqueueing (not inside the task) so a stream opened right
    # after this POST sees active state on its very first fetch -- same
    # reasoning as run_group/run_source above.
    await mark_metadata_syncing(queue.redis, group_id)
    await queue.enqueue("sync_metadata", group_id=group_id)

    return StatusResponse(status="syncing")
