"""Session and group check orchestration.

Pure service functions for session/group DB persistence, GUID resolution,
and status management. No framework dependencies.
"""

import hashlib
import json
import logging
import uuid
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime, timedelta

from sqlalchemy import delete, func, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import defer
from sqlmodel import col, select

from ..config import CHECK_JOB_TIMEOUT_SECONDS, STALE_SESSION_IDLE_MINUTES, STALE_SESSION_MAX_MINUTES
from ..models import CheckResult, CheckSession, GroupRun, SessionGroup, SessionTarget
from ..schemas import GroupRunBrief, GroupSummary, SessionTargetCounts, SourceSummary
from ..utils import escape_like, make_display_label, utc_now
from . import babylon_client
from .babylon_service import (
    ResolutionContext,
    ResolvedEntry,
    extract_resource_claim_metadata,
    extract_resource_pool_metadata,
    extract_workshop_or_selfpacedlab_metadata,
    lookup_rc_by_guid,
    lookup_resource_pool,
    lookup_workshop_by_guid,
    resolve_guids,
    resolve_resource_pool,
    resolve_workshop_guids,
)

logger = logging.getLogger(__name__)

# Statuses that mean "more status changes are still coming" for the list-page
# status streams. A session is `pending` only briefly (created, not yet
# claimed), `queued` while its check jobs wait for workers, and `running` while
# checks execute, so all three count. A *group* sits in `pending` indefinitely
# if it was created but never run, so only `running` counts -- the same rule the
# group detail stream uses (routes/groups.py `_group_has_active`) -- or every
# never-run group on screen would hold a stream open for nothing.
SESSION_ACTIVE_STATUSES = frozenset({"pending", "queued", "running"})
SESSION_TERMINAL_STATUSES = frozenset({"completed", "failed"})
# Every status the stale sweep looks at. Sorted so the SQL is deterministic.
_SWEEPABLE_STATUSES = tuple(sorted(SESSION_ACTIVE_STATUSES))
GROUP_ACTIVE_STATUSES = frozenset({"running"})

# Mirrors routes/workshops.py _CHECK_STATUS_QUERY — latest session containing a workshop GUID.
_LATEST_SESSION_FOR_WORKSHOP_QUERY = text("""
    SELECT s.session_id
    FROM sessions s,
        json_array_elements_text(s.source_workshop_guids) AS elem
    WHERE elem.value = :workshop_guid
    ORDER BY s.created_at DESC
    LIMIT 1
""")


# ---------------------------------------------------------------------------
# Session persistence
# ---------------------------------------------------------------------------


async def find_latest_session_for_workshop_guid(
    db: AsyncSession,
    workshop_guid: str,
) -> str | None:
    """Return the session_id of the newest session that includes this workshop GUID, if any."""
    guid = (workshop_guid or "").strip()
    if not guid:
        return None
    row = (await db.execute(_LATEST_SESSION_FOR_WORKSHOP_QUERY, {"workshop_guid": guid})).first()
    return row.session_id if row else None


async def create_session(
    db: AsyncSession,
    *,
    name: str,
    urls: list[str],
    guids: list[str],
    babylon_cluster: str = "",
    display_label: str = "",
    workshop_guids: list[str] | None = None,
    resource_pools: list[str] | None = None,
    group_id: str | None = None,
    group_run_id: str | None = None,
    source_type: str | None = None,
    source_value: str | None = None,
    commit: bool = True,
) -> str:
    """Create a new pending session with targets in the database. Returns session_id.

    ``commit=False`` only flushes, so a caller creating a whole run can make it
    one transaction: either every session of the run exists or none does.
    """
    workshop_guids = workshop_guids or []
    resource_pools = resource_pools or []
    sid = str(uuid.uuid4())
    now = utc_now()

    cs = CheckSession(
        session_id=sid,
        name=name,
        group_id=group_id or None,
        group_run_id=group_run_id or None,
        source_urls=urls,
        source_guids=guids,
        source_workshop_guids=workshop_guids,
        source_resource_pools=resource_pools,
        babylon_cluster=babylon_cluster,
        display_label=display_label or make_display_label(urls, guids, workshop_guids, resource_pools),
        source_type=source_type,
        source_value=source_value,
        status="pending",
        created_at=now,
    )
    db.add(cs)

    for url in urls:
        target = SessionTarget(
            session_id=sid,
            url=url,
            label=url,
            status="pending",
        )
        db.add(target)

    if commit:
        await db.commit()
    else:
        await db.flush()
    return sid


async def get_or_create_session_for_workshop_guid(
    db: AsyncSession,
    workshop_guid: str,
) -> tuple[str, bool]:
    """Idempotently resolve a session_id for a workshop GUID deep-link.

    Takes a Postgres advisory transaction lock first so concurrent callers for
    the same GUID serialize instead of racing to create duplicate sessions —
    the lock auto-releases when this request's transaction commits/rolls back.
    Returns (session_id, created); created is True only when a new session was
    made here, so the caller knows whether to enqueue checks for it.
    """
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:guid))"), {"guid": workshop_guid})

    existing = await find_latest_session_for_workshop_guid(db, workshop_guid)
    if existing:
        return existing, False

    sid = await create_session(
        db,
        name="",
        urls=[],
        guids=[],
        babylon_cluster="",
        workshop_guids=[workshop_guid],
    )
    return sid, True


async def fetch_session_summary(db: AsyncSession, sid: str) -> tuple[CheckSession | None, dict[str, int]]:
    """Load a session plus a GROUP BY tally of its targets by status.

    The polling counterpart to fetch_session_data: aggregates in the database
    rather than loading every target and result row, so repeated polls cost
    the same whether the session has 2 showrooms or 500.
    """
    cs = (await db.execute(select(CheckSession).where(CheckSession.session_id == sid))).scalars().first()
    if not cs:
        return None, {}

    rows = await db.execute(
        select(SessionTarget.status, func.count())  # type: ignore[arg-type]
        .where(SessionTarget.session_id == sid)
        .group_by(SessionTarget.status)  # type: ignore[arg-type]
    )
    return cs, {status: count for status, count in rows.all()}


async def fetch_session_statuses(db: AsyncSession, session_ids: Sequence[str]) -> dict[str, str]:
    """Map session_id -> status for the given ids. Unknown (e.g. deleted) ids are omitted.

    One narrow query -- no targets/results -- for the list-page status stream,
    which only ever needs the session's own status.
    """
    if not session_ids:
        return {}
    rows = await db.execute(
        select(CheckSession.session_id, CheckSession.status).where(
            CheckSession.session_id.in_(session_ids)  # type: ignore[attr-defined]
        )
    )
    return {sid: status for sid, status in rows.all()}


async def fetch_group_statuses(db: AsyncSession, group_ids: Sequence[str]) -> dict[str, str]:
    """Map group_id -> status for the given ids. Unknown (e.g. deleted) ids are omitted."""
    if not group_ids:
        return {}
    rows = await db.execute(
        select(SessionGroup.group_id, SessionGroup.status).where(
            SessionGroup.group_id.in_(group_ids)  # type: ignore[attr-defined]
        )
    )
    return {gid: status for gid, status in rows.all()}


def _results_select(*, with_detail: bool):
    """SELECT for CheckResult rows, optionally leaving out the `detail` column.

    `detail` is the per-target tabs / content pages / qa-automation log and is
    by far the largest column (7 MB of a 8 MB payload for a 1,099-target
    session). Deferring it keeps it out of the SELECT entirely, so Postgres
    doesn't read or ship it, rather than just dropping it at serialisation.
    `raiseload=True` turns an accidental access into an immediate error: under
    an AsyncSession a lazy load would fail anyway, just more obscurely.
    """
    stmt = select(CheckResult)
    if not with_detail:
        stmt = stmt.options(defer(CheckResult.detail, raiseload=True))  # type: ignore[arg-type]
    return stmt


async def fetch_session_data(db: AsyncSession, sid: str, *, with_detail: bool = True) -> dict:
    """Load session, targets, and results from DB.

    With `with_detail=False` the results' `detail` column is not loaded; callers
    must then serialise with `result_to_public(..., with_detail=False)`.
    """
    session_q = select(CheckSession).where(CheckSession.session_id == sid)
    targets_q = select(SessionTarget).where(SessionTarget.session_id == sid)
    cs = (await db.execute(session_q)).scalars().first()
    targets = list((await db.execute(targets_q)).scalars().all())
    target_ids = [t.id for t in targets]
    results: list[CheckResult] = []
    if target_ids:
        results_q = (
            _results_select(with_detail=with_detail)
            .where(CheckResult.target_id.in_(target_ids))  # type: ignore[union-attr]
            .order_by(col(CheckResult.checked_at).desc())
        )
        results = list((await db.execute(results_q)).scalars().all())
    return {"session": cs, "targets": targets, "results": results}


async def fetch_target_with_results(
    db: AsyncSession,
    target_id: int,
    *,
    with_detail: bool = True,
) -> tuple[SessionTarget | None, list[CheckResult]]:
    """Load a single target and its check results (for SSE incremental updates)."""
    target = (await db.execute(select(SessionTarget).where(SessionTarget.id == target_id))).scalars().first()
    results: list[CheckResult] = []
    if target:
        results = list(
            (
                await db.execute(
                    _results_select(with_detail=with_detail)
                    .where(CheckResult.target_id == target_id)
                    .order_by(col(CheckResult.checked_at).desc())
                )
            )
            .scalars()
            .all()
        )
    return target, results


async def fetch_targets_with_results(
    db: AsyncSession,
    session_id: str,
    target_ids: Sequence[int],
    *,
    with_detail: bool = False,
) -> tuple[list[SessionTarget], list[CheckResult]]:
    """Load several targets of one session and all their results in two queries.

    The batched form of `fetch_target_with_results`, for the SSE delta stream,
    which coalesces a burst of `target_update` events into one read. Scoped to
    `session_id` so a stray id can't pull in another session's rows.
    """
    if not target_ids:
        return [], []
    targets = list(
        (
            await db.execute(
                select(SessionTarget).where(
                    SessionTarget.session_id == session_id,
                    col(SessionTarget.id).in_(list(target_ids)),
                )
            )
        )
        .scalars()
        .all()
    )
    found = [t.id for t in targets]
    results: list[CheckResult] = []
    if found:
        results = list(
            (
                await db.execute(
                    _results_select(with_detail=with_detail)
                    .where(col(CheckResult.target_id).in_(found))
                    .order_by(col(CheckResult.checked_at).desc())
                )
            )
            .scalars()
            .all()
        )
    return targets, results


async def fetch_target_results(db: AsyncSession, session_id: str, target_id: int) -> list[CheckResult] | None:
    """Full results (including `detail`) for one target of one session, newest first.

    The lazy counterpart to the slim session payload: the UI asks for this only
    when the user opens a target. Returns None if the target doesn't exist *or*
    belongs to a different session, so a target id can't be used to read another
    session's results through this session's URL.
    """
    target = (
        (
            await db.execute(
                select(SessionTarget).where(SessionTarget.id == target_id, SessionTarget.session_id == session_id)
            )
        )
        .scalars()
        .first()
    )
    if not target:
        return None
    rows = await db.execute(
        _results_select(with_detail=True)
        .where(CheckResult.target_id == target_id)
        .order_by(col(CheckResult.checked_at).desc())
    )
    return list(rows.scalars().all())


async def load_sessions_paginated(
    db: AsyncSession,
    *,
    page: int = 1,
    per_page: int = 20,
    search: str | None = None,
) -> tuple[list[CheckSession], int]:
    """Load sessions with pagination and search, newest first."""
    query = select(CheckSession)

    if search:
        pattern = f"%{escape_like(search)}%"
        query = query.where(
            CheckSession.name.ilike(pattern) | CheckSession.display_label.ilike(pattern)  # type: ignore[union-attr]
        )

    query = query.order_by(col(CheckSession.pinned).desc(), col(CheckSession.created_at).desc())

    count_query = select(func.count()).select_from(query.subquery())
    total = (await db.execute(count_query)).scalar_one()

    offset = (page - 1) * per_page
    query = query.offset(offset).limit(per_page)

    result = await db.execute(query)
    return list(result.scalars().all()), total


async def load_groups_paginated(
    db: AsyncSession,
    *,
    page: int = 1,
    per_page: int = 20,
    search: str | None = None,
) -> tuple[list[SessionGroup], int]:
    """Load groups with pagination and search, newest first."""
    query = select(SessionGroup)

    if search:
        pattern = f"%{escape_like(search)}%"
        query = query.where(SessionGroup.name.ilike(pattern))  # type: ignore[union-attr]

    query = query.order_by(col(SessionGroup.pinned).desc(), col(SessionGroup.created_at).desc())

    count_query = select(func.count()).select_from(query.subquery())
    total = (await db.execute(count_query)).scalar_one()

    offset = (page - 1) * per_page
    query = query.offset(offset).limit(per_page)

    result = await db.execute(query)
    return list(result.scalars().all()), total


def compute_content_hash(
    *,
    name: str,
    guids: list[str],
    workshop_guids: list[str],
    resource_pools: list[str],
    babylon_cluster: str,
) -> str:
    """Hash a group's defining fields so identical POST /api/groups requests
    can be recognised as the same group.

    Each source list is sorted and stripped of blanks so submission order
    never matters; `name` and `babylon_cluster` are stripped but kept
    case-sensitive. Any route that changes one of these fields on an existing
    group (rename, add/remove source) must call refresh_content_hash
    afterwards, or this group stops matching future identical requests.
    """
    payload = {
        "name": name.strip(),
        "guids": sorted({g.strip() for g in guids if g.strip()}),
        "workshop_guids": sorted({g.strip() for g in workshop_guids if g.strip()}),
        "resource_pools": sorted({p.strip() for p in resource_pools if p.strip()}),
        "babylon_cluster": babylon_cluster.strip(),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


async def create_group(
    db: AsyncSession,
    *,
    name: str,
    guids: list[str],
    workshop_guids: list[str],
    resource_pools: list[str],
    babylon_cluster: str = "",
    external_key: str | None = None,
) -> SessionGroup:
    """Create a pending group. Returns the persisted SessionGroup."""
    grp = SessionGroup(
        group_id=str(uuid.uuid4()),
        external_key=external_key,
        name=name,
        content_hash=compute_content_hash(
            name=name,
            guids=guids,
            workshop_guids=workshop_guids,
            resource_pools=resource_pools,
            babylon_cluster=babylon_cluster,
        ),
        babylon_cluster=babylon_cluster,
        source_guids=guids,
        source_workshop_guids=workshop_guids,
        source_resource_pools=resource_pools,
        status="pending",
        created_at=utc_now(),
    )
    db.add(grp)
    await db.commit()
    await db.refresh(grp)
    return grp


def refresh_content_hash(grp: SessionGroup) -> None:
    """Recompute and set grp.content_hash from its current fields.

    Call this on grp before committing any change to name, the three source
    lists, or babylon_cluster -- rename_group, add_source and remove_source
    all do. Skipping it leaves a stale hash that silently stops matching
    future identical POST /api/groups requests.
    """
    grp.content_hash = compute_content_hash(
        name=grp.name,
        guids=grp.get_guids(),
        workshop_guids=grp.get_workshop_guids(),
        resource_pools=grp.get_resource_pools(),
        babylon_cluster=grp.babylon_cluster,
    )


async def find_group_by_content_hash(db: AsyncSession, content_hash: str) -> SessionGroup | None:
    """Return the oldest group with this content_hash, if any.

    content_hash is not unique -- pre-existing duplicates stay legal, and
    add_source/remove_source can coincidentally drive two groups to the same
    hash. Oldest-first so repeated identical POSTs always converge on the same
    group instead of drifting to whichever duplicate was made most recently.
    """
    result = await db.execute(
        select(SessionGroup)
        .where(SessionGroup.content_hash == content_hash)
        .order_by(col(SessionGroup.created_at).asc())
        .limit(1)
    )
    return result.scalars().first()


async def get_or_create_group(
    db: AsyncSession,
    *,
    name: str,
    guids: list[str],
    workshop_guids: list[str],
    resource_pools: list[str],
    babylon_cluster: str = "",
) -> tuple[SessionGroup, bool]:
    """Idempotently resolve a group for this (name, sources, cluster) tuple.

    Mirrors get_or_create_session_for_workshop_guid: takes a Postgres advisory
    transaction lock first so concurrent callers submitting the same content
    serialize instead of racing to create duplicates. The lock auto-releases
    when this request's transaction commits or rolls back.

    Returns (group, created); created is True only when a new group was made
    here, so the caller knows whether to enqueue sync_metadata and which
    status code to return. There is no uniqueness constraint backing this --
    unlike the stable_name key it replaced, a content match is advisory, so
    callers that must force a new group regardless of duplicates should
    bypass this function and call create_group directly.
    """
    content_hash = compute_content_hash(
        name=name,
        guids=guids,
        workshop_guids=workshop_guids,
        resource_pools=resource_pools,
        babylon_cluster=babylon_cluster,
    )
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": content_hash})

    existing = await find_group_by_content_hash(db, content_hash)
    if existing:
        return existing, False

    grp = await create_group(
        db,
        name=name,
        guids=guids,
        workshop_guids=workshop_guids,
        resource_pools=resource_pools,
        babylon_cluster=babylon_cluster,
    )
    return grp, True


# ---------------------------------------------------------------------------
# Keyed groups, runs and summaries
# ---------------------------------------------------------------------------

SOURCE_TYPES = ("rc_guid", "workshop_guid", "pool")
_SOURCE_NAME_PREFIX = {"rc_guid": "RC: ", "workshop_guid": "Workshop: ", "pool": "Pool: "}


def group_sources(grp: SessionGroup) -> list[tuple[str, str]]:
    """A group's sources as ``(source_type, source_value)``, in a stable order."""
    return (
        [("rc_guid", v) for v in grp.get_guids()]
        + [("workshop_guid", v) for v in grp.get_workshop_guids()]
        + [("pool", v) for v in grp.get_resource_pools()]
    )


def _dedupe(values: Sequence[str]) -> list[str]:
    """Strip blanks and duplicates, keeping first-seen order."""
    seen: dict[str, None] = {}
    for v in values:
        v = v.strip()
        if v:
            seen.setdefault(v, None)
    return list(seen)


async def upsert_group_by_key(
    db: AsyncSession,
    *,
    external_key: str,
    name: str,
    guids: list[str],
    workshop_guids: list[str],
    resource_pools: list[str],
    babylon_cluster: str = "",
) -> tuple[SessionGroup, bool, bool]:
    """Create or reconcile the group identified by ``external_key``.

    Returns ``(group, created, sources_changed)``. ``sources_changed`` is true
    for a new group and for an existing one whose source set or cluster moved,
    which is when the caller should re-sync metadata. An identical repeat call
    changes nothing and writes nothing.

    Takes an advisory transaction lock on the key first, like
    get_or_create_group: two concurrent callers for the same key serialize
    instead of both missing the SELECT and one hitting the unique index.

    Only ever touches a group that carries this key, so it cannot edit a
    UI-created group. Sources dropped from the definition are removed from the
    group; their past sessions stay as history. ``refresh_content_hash`` runs
    whenever the definition changes (see AGENTS.md).
    """
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": f"external_key:{external_key}"})

    name = name.strip()
    guids, workshop_guids, resource_pools = _dedupe(guids), _dedupe(workshop_guids), _dedupe(resource_pools)
    cluster = babylon_cluster.strip()

    grp = (await db.execute(select(SessionGroup).where(SessionGroup.external_key == external_key))).scalars().first()
    if grp is None:
        grp = await create_group(
            db,
            name=name,
            guids=guids,
            workshop_guids=workshop_guids,
            resource_pools=resource_pools,
            babylon_cluster=cluster,
            external_key=external_key,
        )
        return grp, True, True

    before = (set(group_sources(grp)), grp.babylon_cluster or "")
    renamed = grp.name != name
    grp.name = name
    grp.babylon_cluster = cluster
    grp.source_guids = guids
    grp.source_workshop_guids = workshop_guids
    grp.source_resource_pools = resource_pools
    after = (set(group_sources(grp)), cluster)
    sources_changed = before != after

    if not (sources_changed or renamed):
        return grp, False, False

    kept = {f"{t}:{v}" for t, v in after[0]}
    grp.member_metadata = {k: v for k, v in grp.get_source_metadata().items() if k in kept}
    refresh_content_hash(grp)
    db.add(grp)
    await db.commit()
    await db.refresh(grp)
    return grp, False, sources_changed


async def create_run_sessions(
    session_factory: async_sessionmaker,
    group_id: str,
    sources: Sequence[tuple[str, str]] | None = None,
) -> tuple[str | None, list[str]]:
    """Create one GroupRun and a pending session per source, in one transaction.

    ``sources=None`` runs every source of the group. Returns ``(run_id,
    session_ids)``, or ``(None, [])`` for an unknown group. The caller enqueues
    ``run_session_checks`` for each session afterwards.

    One transaction, so a run is never left with only some of its sessions. The
    group is marked ``running`` in the same commit: a stream opened right after
    the caller returns must not see the old terminal status and close.
    """
    run_id = str(uuid.uuid4())
    async with session_factory() as db:
        grp = (await db.execute(select(SessionGroup).where(SessionGroup.group_id == group_id))).scalars().first()
        if not grp:
            return None, []
        chosen = group_sources(grp) if sources is None else list(sources)
        for source_type, _value in chosen:
            if source_type not in SOURCE_TYPES:
                raise ValueError(f"Invalid source_type: {source_type}")

        grp.status = "running"
        db.add(grp)
        db.add(GroupRun(run_id=run_id, group_id=group_id, status="running", created_at=utc_now()))
        await db.flush()  # sessions reference the run by FK

        cluster = grp.babylon_cluster or ""
        session_ids: list[str] = []
        for source_type, value in chosen:
            session_ids.append(
                await create_session(
                    db,
                    name=f"{_SOURCE_NAME_PREFIX[source_type]}{value}",
                    urls=[],
                    guids=[value] if source_type == "rc_guid" else [],
                    workshop_guids=[value] if source_type == "workshop_guid" else [],
                    resource_pools=[value] if source_type == "pool" else [],
                    babylon_cluster=cluster,
                    group_id=group_id,
                    group_run_id=run_id,
                    source_type=source_type,
                    source_value=value,
                    commit=False,
                )
            )
        await db.commit()
    return run_id, session_ids


async def fetch_group_summaries(db: AsyncSession, groups: Sequence[SessionGroup]) -> list[GroupSummary]:
    """Fixed-size verdicts for several groups, in four queries however many.

    Per source, the newest session decides (so a re-run flips that source back
    to pending). ``started_at`` is the first target start and
    ``last_progress_at`` the newest target start or finish: the same
    expression ``_latest_target_activity`` feeds the stale sweep, so a client's
    "looks stuck" and the sweep's "is dead" never disagree. Targets are tallied
    in SQL; response size does not grow with the number of showrooms.
    """
    if not groups:
        return []
    group_ids = [g.group_id for g in groups]

    # Newest session per (group, source), via row_number() rather than DISTINCT ON:
    # SQLAlchemy deprecates distinct(*columns) in favour of a dialect extension,
    # and the window form reads the same on any backend. ix_sessions_group_source
    # serves the partition and its ordering.
    ranked = (
        select(
            CheckSession.group_id,
            CheckSession.source_type,
            CheckSession.source_value,
            CheckSession.session_id,
            CheckSession.group_run_id,
            CheckSession.status,
            CheckSession.reason,
            CheckSession.created_at,
            CheckSession.completed_at,
            func.row_number()
            .over(
                partition_by=[CheckSession.group_id, CheckSession.source_type, CheckSession.source_value],
                order_by=[col(CheckSession.created_at).desc(), col(CheckSession.id).desc()],
            )
            .label("rn"),
        )
        .where(col(CheckSession.group_id).in_(group_ids), col(CheckSession.source_type).is_not(None))
        .subquery()
    )
    newest = (await db.execute(select(ranked).where(ranked.c.rn == 1))).all()
    by_source = {(r.group_id, r.source_type, r.source_value): r for r in newest}

    tallies: dict[str, dict] = {}
    session_ids = [r.session_id for r in newest]
    if session_ids:
        rows = await db.execute(
            select(
                SessionTarget.session_id,
                SessionTarget.status,
                func.count(),
                func.min(SessionTarget.check_started_at),
                func.max(func.greatest(SessionTarget.check_started_at, SessionTarget.check_completed_at)),
            )
            .where(col(SessionTarget.session_id).in_(session_ids))
            .group_by(SessionTarget.session_id, SessionTarget.status)
        )
        for sid, status, count, first_start, last_activity in rows.all():
            t = tallies.setdefault(sid, {"counts": {}, "started": None, "progress": None})
            t["counts"][status] = count
            if first_start is not None and (t["started"] is None or first_start < t["started"]):
                t["started"] = first_start
            if last_activity is not None and (t["progress"] is None or last_activity > t["progress"]):
                t["progress"] = last_activity

    ranked_runs = (
        select(
            GroupRun.group_id,
            GroupRun.run_id,
            GroupRun.status,
            GroupRun.created_at,
            GroupRun.completed_at,
            func.row_number()
            .over(partition_by=GroupRun.group_id, order_by=[col(GroupRun.created_at).desc(), col(GroupRun.id).desc()])
            .label("rn"),
        )
        .where(col(GroupRun.group_id).in_(group_ids))
        .subquery()
    )
    latest_runs = {r.group_id: r for r in (await db.execute(select(ranked_runs).where(ranked_runs.c.rn == 1))).all()}

    summaries: list[GroupSummary] = []
    for grp in groups:
        sources: list[SourceSummary] = []
        for source_type, value in group_sources(grp):
            row = by_source.get((grp.group_id, source_type, value))
            if row is None:
                sources.append(SourceSummary(source_type=source_type, source_value=value))  # type: ignore[arg-type]
                continue
            t = tallies.get(row.session_id, {"counts": {}, "started": None, "progress": None})
            counts = SessionTargetCounts(**t["counts"])
            sources.append(
                SourceSummary(
                    source_type=source_type,  # type: ignore[arg-type]
                    source_value=value,
                    session_id=row.session_id,
                    run_id=row.group_run_id,
                    status=row.status,
                    reason=row.reason,
                    terminal=row.status in SESSION_TERMINAL_STATUSES,
                    counts=counts,
                    total=sum(t["counts"].values()),
                    created_at=row.created_at,
                    started_at=t["started"],
                    last_progress_at=t["progress"],
                    completed_at=row.completed_at,
                )
            )
        run = latest_runs.get(grp.group_id)
        summaries.append(
            GroupSummary(
                group_id=grp.group_id,
                external_key=grp.external_key,
                name=grp.name,
                terminal=not any(s.status in SESSION_ACTIVE_STATUSES for s in sources),
                latest_run=(
                    GroupRunBrief(
                        run_id=run.run_id, status=run.status, created_at=run.created_at, completed_at=run.completed_at
                    )
                    if run
                    else None
                ),
                sources=sources,
            )
        )
    return summaries


# ---------------------------------------------------------------------------
# GUID / target resolution
# ---------------------------------------------------------------------------


def _not_found_target(
    sid: str,
    *,
    guid: str | None = None,
    workshop_guid: str | None = None,
) -> SessionTarget:
    if workshop_guid:
        return SessionTarget(
            session_id=sid,
            url="",
            label=f"Workshop not found: {workshop_guid}",
            workshop_guid=workshop_guid,
            status="error",
            error_message=f"No Workshop found for GUID '{workshop_guid}' on any configured cluster",
        )
    return SessionTarget(
        session_id=sid,
        url="",
        label=f"GUID not found: {guid}",
        guid=guid,
        status="error",
        error_message=f"No ResourceClaim or Workshop found for GUID '{guid}' on any configured cluster",
    )


def _status_for_resolution_entry(
    entry: ResolvedEntry,
    *,
    fallback_label: str,
    resolution_error_prefix: str,
) -> tuple[str, str | None, str | None]:
    is_placeholder = not entry.get("url")
    prov_status = entry.get("provision_status") or None
    resolution_error = entry.get("resolution_error") or None
    resolution_note = entry.get("resolution_note") or None

    if resolution_note and not resolution_error:
        # The parent object exists but has nothing to check yet (e.g. a
        # scheduled Workshop). That is "too early", so it is `provisioning`
        # (verdict `not_ready`, retryable), with the explanation carried in
        # error_message, which the UI already renders under the target.
        return "provisioning", resolution_note, prov_status
    if resolution_error:
        return "error", f"{resolution_error_prefix}{resolution_error}", prov_status
    if is_placeholder and prov_status and "failed" in prov_status:
        return "error", f"Provision failed for ResourceClaim '{entry.get('label', fallback_label)}'", prov_status
    if is_placeholder and prov_status == "ready":
        return (
            "error",
            (
                f"No showroom endpoint found for ResourceClaim '{entry.get('label', fallback_label)}' "
                "(resource is running)"
            ),
            prov_status,
        )
    if is_placeholder:
        return "provisioning", None, prov_status
    return "pending", None, prov_status


def _resolved_target(
    sid: str,
    entry: ResolvedEntry,
    *,
    fallback_label: str,
    guid: str | None = None,
    workshop_guid: str | None = None,
    resolution_error_prefix: str,
) -> SessionTarget:
    status, err_msg, prov_status = _status_for_resolution_entry(
        entry,
        fallback_label=fallback_label,
        resolution_error_prefix=resolution_error_prefix,
    )
    return SessionTarget(
        session_id=sid,
        url=entry.get("url", ""),
        label=entry.get("label", entry.get("url", "")),
        guid=guid,
        workshop_guid=workshop_guid,
        resource_name=entry.get("rc_name", ""),
        resource_namespace=entry.get("rc_namespace", ""),
        provision_status=prov_status,
        status=status,
        error_message=err_msg,
    )


async def _populate_workshop_metadata(
    db: AsyncSession,
    sid: str,
    ws_guid: str,
    cluster: str,
    ctx: ResolutionContext,
) -> None:
    try:
        ws_def, resolved_cluster = await lookup_workshop_by_guid(ws_guid, cluster=cluster, ctx=ctx)
        if not ws_def:
            return
        meta = extract_workshop_or_selfpacedlab_metadata(ws_def)
        cs_result = await db.execute(select(CheckSession).where(CheckSession.session_id == sid))
        cs = cs_result.scalars().first()
        if cs:
            cs.resource_kind = meta.get("kind", "Workshop")
            cs.resource_name = meta.get("name", "")
            cs.resource_namespace = meta.get("namespace", "")
            cs.resource_display_name = meta.get("display_name", "")
            cs.resource_metadata = meta
            if resolved_cluster and not cs.babylon_cluster:
                cs.babylon_cluster = resolved_cluster
            if meta.get("display_name") and not cs.name:
                cs.name = meta["display_name"]
            db.add(cs)
            await db.commit()
    except Exception as e:
        logger.warning("Failed to populate workshop metadata for '%s': %s", ws_guid, e)


async def _populate_rc_metadata(
    db: AsyncSession,
    sid: str,
    guid: str,
    cluster: str,
    ctx: ResolutionContext,
) -> None:
    try:
        rc_def, resolved_cluster = await lookup_rc_by_guid(guid, cluster=cluster, ctx=ctx)
        if not rc_def:
            return
        meta = extract_resource_claim_metadata(rc_def)
        cs_result = await db.execute(select(CheckSession).where(CheckSession.session_id == sid))
        cs = cs_result.scalars().first()
        if cs:
            cs.resource_kind = "ResourceClaim"
            cs.resource_name = meta.get("name", "")
            cs.resource_namespace = meta.get("namespace", "")
            cs.resource_display_name = meta.get("display_name", "")
            cs.resource_metadata = meta
            if resolved_cluster and not cs.babylon_cluster:
                cs.babylon_cluster = resolved_cluster
            if meta.get("display_name") and not cs.name:
                cs.name = meta["display_name"]
            db.add(cs)
            await db.commit()
    except Exception as e:
        logger.warning("Failed to populate RC metadata for '%s': %s", guid, e)


async def _populate_pool_metadata(
    db: AsyncSession,
    sid: str,
    pool_name: str,
    cluster: str,
) -> None:
    try:
        pool_def, resolved_cluster = await lookup_resource_pool(pool_name, cluster=cluster)
        if not pool_def:
            return
        meta = extract_resource_pool_metadata(pool_def)
        cs_result = await db.execute(select(CheckSession).where(CheckSession.session_id == sid))
        cs = cs_result.scalars().first()
        if cs:
            cs.resource_kind = "ResourcePool"
            cs.resource_name = meta.get("name", "")
            cs.resource_namespace = meta.get("namespace", "")
            cs.resource_display_name = meta.get("catalog_item", "")
            cs.resource_metadata = meta
            if resolved_cluster and not cs.babylon_cluster:
                cs.babylon_cluster = resolved_cluster
            if meta.get("catalog_item") and not cs.name:
                cs.name = meta["catalog_item"]
            db.add(cs)
            await db.commit()
    except Exception as e:
        logger.warning("Failed to populate pool metadata for '%s': %s", pool_name, e)


async def resolve_session_targets(db: AsyncSession, sid: str) -> None:
    """Resolve GUIDs/workshop GUIDs/resource pools and create SessionTarget rows."""
    cs_result = await db.execute(select(CheckSession).where(CheckSession.session_id == sid))
    cs = cs_result.scalars().first()
    guids = cs.get_guids() if cs else []
    ws_guids = cs.get_workshop_guids() if cs else []
    pools = cs.get_resource_pools() if cs else []
    cluster = cs.babylon_cluster if cs else ""

    ctx = ResolutionContext()

    if guids:
        guid_results = await resolve_guids(guids, cluster=cluster, ctx=ctx)
        for guid, url_entries in guid_results.items():
            if not url_entries:
                db.add(_not_found_target(sid, guid=guid))
                continue
            for entry in url_entries:
                db.add(
                    _resolved_target(
                        sid,
                        entry,
                        fallback_label=guid,
                        guid=guid,
                        resolution_error_prefix="GUID resolution failed: ",
                    )
                )
        await db.commit()
        if len(guids) == 1:
            await _populate_rc_metadata(db, sid, guids[0], cluster, ctx)

    if ws_guids:
        ws_results = await resolve_workshop_guids(ws_guids, cluster=cluster, ctx=ctx)
        for ws_guid, url_entries in ws_results.items():
            if not url_entries:
                db.add(_not_found_target(sid, workshop_guid=ws_guid))
                continue
            for entry in url_entries:
                db.add(
                    _resolved_target(
                        sid,
                        entry,
                        fallback_label=ws_guid,
                        guid=entry.get("rc_guid") or None,
                        workshop_guid=ws_guid,
                        resolution_error_prefix="Workshop GUID resolution failed: ",
                    )
                )
        await db.commit()
        if len(ws_guids) == 1:
            await _populate_workshop_metadata(db, sid, ws_guids[0], cluster, ctx)

    if pools:
        for pool_name in pools:
            url_entries, errors, _resolved_cluster = await resolve_resource_pool(
                pool_name,
                cluster=cluster,
            )
            if not url_entries and not errors:
                db.add(
                    SessionTarget(
                        session_id=sid,
                        url="",
                        label=f"ResourcePool empty: {pool_name}",
                        resource_pool_name=pool_name,
                        status="error",
                        error_message=f"ResourcePool '{pool_name}' has no instances",
                    )
                )
            elif not url_entries and errors:
                db.add(
                    SessionTarget(
                        session_id=sid,
                        url="",
                        label=f"ResourcePool not found: {pool_name}",
                        resource_pool_name=pool_name,
                        status="error",
                        error_message="; ".join(errors)[:500],
                    )
                )
            else:
                for entry in url_entries:
                    status, err_msg, prov_status = _status_for_resolution_entry(
                        entry,
                        fallback_label=pool_name,
                        resolution_error_prefix="ResourcePool resolution failed: ",
                    )
                    db.add(
                        SessionTarget(
                            session_id=sid,
                            url=entry.get("url", ""),
                            label=entry.get("label", ""),
                            resource_pool_name=pool_name,
                            provision_status=prov_status,
                            status=status,
                            error_message=err_msg,
                        )
                    )
            await db.commit()
        if len(pools) == 1:
            await _populate_pool_metadata(db, sid, pools[0], cluster)


TERMINAL_TARGET_STATUSES = frozenset({"healthy", "unhealthy", "degraded", "error"})


def derive_session_verdict(target_statuses: list[str], *, timed_out: bool = False) -> tuple[str, str]:
    """Map a session's target statuses to its (status, reason) verdict.

    Pure and side-effect free so the verdict rules can be tested directly
    without a DB round-trip. Callers must only invoke this once every
    checkable target is terminal.

    `reason` exists because `status` is too coarse for machine consumers:
    "failed" otherwise means any of "a showroom is down", "a GUID didn't
    resolve" and "nothing has been checked yet", which warrant different
    responses from a CI gate. See SessionReason in schemas.py.

    Precedence when several apply: unhealthy > timed_out > unresolved. A
    reachable but broken showroom is the more actionable signal, so it wins
    over a target that never resolved.

    `timed_out` is passed by the sweep when a target's check job was lost: its
    `error` status then means "no verdict was produced" rather than "did not
    resolve", so the session is reported as retryable. It never hides a real
    `unhealthy` result from a sibling target.
    """
    checkable = [s for s in target_statuses if s != "provisioning"]
    has_provisioning = any(s == "provisioning" for s in target_statuses)

    if not checkable:
        # Nothing to judge. Provisioning targets mean "too early"; a session
        # with no targets at all is a resolution that produced nothing.
        return "failed", ("not_ready" if has_provisioning else "unresolved")

    if has_provisioning:
        # Some targets were checked but others aren't built yet, so the run
        # can't certify the environment as a whole.
        return "failed", "not_ready"

    if any(s in ("unhealthy", "degraded") for s in checkable):
        return "failed", "unhealthy"
    if timed_out:
        return "failed", "timed_out"
    if any(s == "error" for s in checkable):
        return "failed", "unresolved"

    return "completed", "ok"


async def _try_finalize_session(
    session_factory: async_sessionmaker,
    session_id: str,
    *,
    timed_out: bool = False,
) -> tuple[bool, str | None, str | None, str | None]:
    """Finalize a session if all its checkable targets have reached a terminal state.

    Called by each check_target after it finishes.  The last target to
    complete triggers the actual finalization.  Safe to call concurrently
    — uses SELECT FOR UPDATE to prevent double-finalization.

    ``timed_out`` is set only by the stale sweep after it failed targets whose
    check job was lost (see ``derive_session_verdict``).

    Returns (finalized, final_status, group_run_id, group_id).
    """
    terminal = TERMINAL_TARGET_STATUSES

    async with session_factory() as db:
        cs_result = await db.execute(
            select(CheckSession).where(CheckSession.session_id == session_id).with_for_update()
        )
        cs = cs_result.scalars().first()
        if not cs or cs.status not in ("queued", "running"):
            return (
                False,
                None,
                cs.group_run_id if cs else None,
                cs.group_id if cs else None,
            )

        targets_result = await db.execute(select(SessionTarget).where(SessionTarget.session_id == session_id))
        targets = list(targets_result.scalars().all())

        checkable = [t for t in targets if t.status != "provisioning"]
        if not all(t.status in terminal for t in checkable):
            return False, None, cs.group_run_id, cs.group_id

        final_status, reason = derive_session_verdict([t.status for t in targets], timed_out=timed_out)
        cs.status = final_status
        cs.reason = reason
        cs.completed_at = utc_now()
        db.add(cs)
        await db.commit()

        return True, final_status, cs.group_run_id, cs.group_id


async def mark_session_queued(
    session_factory: async_sessionmaker,
    sid: str,
) -> bool:
    """Mark session as queued if it's still pending. Returns True on success."""
    async with session_factory() as db:
        result = await db.execute(select(CheckSession).where(CheckSession.session_id == sid).with_for_update())
        cs = result.scalars().first()
        if not cs or cs.status != "pending":
            return False
        cs.status = "queued"
        db.add(cs)
        await db.commit()
    return True


async def mark_session_started(session_factory: async_sessionmaker, sid: str) -> bool:
    """queued -> running, once. True only for the caller that made the flip.

    Up to CHECK_CONCURRENCY check_target jobs start at once; only the first
    should publish session_running. Postgres re-evaluates the WHERE clause
    after waiting on a concurrent writer, so the loser matches 0 rows.
    """
    async with session_factory() as db:
        result = await db.execute(
            update(CheckSession)
            .where(col(CheckSession.session_id) == sid, col(CheckSession.status) == "queued")
            .values(status="running")
            .execution_options(synchronize_session=False)
        )
        await db.commit()
        return result.rowcount == 1  # type: ignore[attr-defined]


async def mark_target_started(session_factory: async_sessionmaker, target_id: int) -> bool:
    """queued -> running on a single target, once. True only for the flip.

    Guarding on `queued` means a late or duplicate job cannot resurrect a
    target the sweeper already marked `error`, and a re-run is harmless.
    """
    async with session_factory() as db:
        result = await db.execute(
            update(SessionTarget)
            .where(col(SessionTarget.id) == target_id, col(SessionTarget.status) == "queued")
            .values(status="running", check_started_at=utc_now())
            .execution_options(synchronize_session=False)
        )
        await db.commit()
        return result.rowcount == 1  # type: ignore[attr-defined]


async def _mark_session_failed(
    session_factory: async_sessionmaker,
    sid: str,
    reason: str = "unresolved",
) -> None:
    """Fail a session outright, without consulting target state.

    Defaults to "unresolved": both callers reach here before any check ran --
    either resolution produced no targets, or orchestration raised. Neither
    is evidence that a showroom is unhealthy.
    """
    async with session_factory() as db:
        cs_result = await db.execute(select(CheckSession).where(CheckSession.session_id == sid).with_for_update())
        cs = cs_result.scalars().first()
        if cs and cs.status not in ("completed", "failed"):
            cs.status = "failed"
            cs.reason = reason
            cs.completed_at = utc_now()
            db.add(cs)
            await db.commit()


async def _try_finalize_group_run(
    session_factory: async_sessionmaker,
    run_id: str,
    group_id: str,
) -> None:
    """Finalize a group run if all its sessions have reached a terminal state.

    Called by each check_target after its session finalizes. The last
    session to complete triggers the actual finalization. Uses SELECT
    FOR UPDATE on the GroupRun row to prevent concurrent
    double-finalization.
    """
    terminal = {"completed", "failed"}

    async with session_factory() as db:
        run_result = await db.execute(select(GroupRun).where(GroupRun.run_id == run_id).with_for_update())
        run = run_result.scalars().first()
        if not run or run.status != "running":
            return

        sessions_result = await db.execute(select(CheckSession).where(CheckSession.group_run_id == run_id))
        sessions = list(sessions_result.scalars().all())
        if not sessions or not all(s.status in terminal for s in sessions):
            return

        statuses = [s.status for s in sessions]
        run_status = "completed" if all(st == "completed" for st in statuses) else "failed"

        run.status = run_status
        run.completed_at = utc_now()
        db.add(run)

        grp_result = await db.execute(select(SessionGroup).where(SessionGroup.group_id == group_id))
        grp = grp_result.scalars().first()
        if grp:
            grp.status = run_status
            db.add(grp)

        await db.commit()


# ---------------------------------------------------------------------------
# Source metadata sync
# ---------------------------------------------------------------------------


async def sync_source_metadata(
    session_factory: async_sessionmaker,
    gid: str,
) -> None:
    """Look up metadata for all group sources from Kubernetes."""
    async with session_factory() as db:
        grp_result = await db.execute(select(SessionGroup).where(SessionGroup.group_id == gid))
        grp = grp_result.scalars().first()

    if not grp:
        return

    cluster = grp.babylon_cluster or ""
    meta_map: dict[str, dict] = {}
    ctx = ResolutionContext()

    for guid in grp.get_guids():
        meta = await _lookup_source_metadata("rc_guid", guid, cluster, ctx)
        meta_map[f"rc_guid:{guid}"] = meta if meta else {"not_found": True}

    for ws_guid in grp.get_workshop_guids():
        meta = await _lookup_source_metadata("workshop_guid", ws_guid, cluster, ctx)
        meta_map[f"workshop_guid:{ws_guid}"] = meta if meta else {"not_found": True}

    for pool in grp.get_resource_pools():
        meta = await _lookup_source_metadata("pool", pool, cluster)
        meta_map[f"pool:{pool}"] = meta if meta else {"not_found": True}

    async with session_factory() as db:
        grp_result = await db.execute(select(SessionGroup).where(SessionGroup.group_id == gid))
        grp_db = grp_result.scalars().first()
        if grp_db:
            grp_db.member_metadata = meta_map
            db.add(grp_db)
            await db.commit()


def _build_catalog_url(cluster: str, meta: dict) -> str:
    if not cluster:
        return ""
    name = meta.get("name", "")
    namespace = meta.get("namespace", "")
    if not name:
        return ""
    base = babylon_client.get_catalog_url(cluster)
    if not base:
        return ""
    kind = meta.get("kind", "")
    if kind == "Workshop":
        return f"{base}/workshops/{namespace}/{name}"
    if kind == "ResourcePool":
        return f"{base}/admin/resourcepools/{name}/details"
    if kind == "SelfPacedLab":
        return f"{base}/selfpacedlabs/{namespace}/{name}"
    return f"{base}/services/{namespace}/{name}"


async def _lookup_source_metadata(
    source_type: str,
    source_value: str,
    cluster: str,
    ctx: ResolutionContext | None = None,
) -> dict:
    if ctx is None:
        ctx = ResolutionContext()
    try:
        if source_type == "rc_guid":
            rc_def, resolved = await lookup_rc_by_guid(source_value, cluster=cluster, ctx=ctx)
            if rc_def:
                meta = extract_resource_claim_metadata(rc_def)
                meta["cluster"] = resolved or cluster
                meta["catalog_url"] = _build_catalog_url(resolved or cluster, meta)
                return meta
        elif source_type == "workshop_guid":
            ws_def, resolved = await lookup_workshop_by_guid(source_value, cluster=cluster, ctx=ctx)
            if ws_def:
                meta = extract_workshop_or_selfpacedlab_metadata(ws_def)
                meta["cluster"] = resolved or cluster
                meta["catalog_url"] = _build_catalog_url(resolved or cluster, meta)
                return meta
        elif source_type == "pool":
            pool_def, resolved = await lookup_resource_pool(source_value, cluster=cluster)
            if pool_def:
                meta = extract_resource_pool_metadata(pool_def)
                meta["cluster"] = resolved or cluster
                meta["catalog_url"] = _build_catalog_url(resolved or cluster, meta)
                return meta
    except Exception as e:
        logger.warning("Failed to lookup %s '%s': %s", source_type, source_value, e)
        return {"lookup_error": str(e)[:200]}
    return {}


# ---------------------------------------------------------------------------
# Session / group deletion
# ---------------------------------------------------------------------------


async def delete_session(db: AsyncSession, session_id: str) -> None:
    """Delete a session — targets and results cascade via FK constraints."""
    await db.execute(delete(CheckSession).where(CheckSession.session_id == session_id))
    await db.commit()


async def delete_group(db: AsyncSession, group_id: str) -> None:
    """Delete a group — runs, sessions, targets, and results cascade via FK constraints."""
    await db.execute(delete(SessionGroup).where(SessionGroup.group_id == group_id))
    await db.commit()


# ---------------------------------------------------------------------------
# Stale session cleanup
# ---------------------------------------------------------------------------


def is_session_stale(
    *,
    created_at: datetime,
    latest_activity: datetime | None,
    now: datetime,
    idle: timedelta,
    max_age: timedelta,
) -> bool:
    """Decide whether an active (queued/running) session has been abandoned.

    A session is stale when **either**:

    * it is older than ``max_age``, whatever else is happening. This is the
      ceiling for a job that was lost while an unrelated run keeps the workers
      busy, which the idle rule below cannot see; or
    * nothing has started or finished across *all* active sessions for ``idle``
      (``latest_activity`` is that newest event; it is the same value for every
      session in one sweep). Session age alone is deliberately not enough: all
      sessions in a group run are created together, so a session that is
      healthy but still waiting behind a long queue is older than any age limit
      while workers are visibly making progress on its siblings.

    ``created_at`` also bounds the idle check from below, so a session created
    a moment ago is not swept because *older* work went quiet.

    Pure so the rule is testable without a DB (see ``test_stale_session_sweep.py``).
    """
    if now - created_at > max_age:
        return True
    last_sign_of_life = created_at if latest_activity is None else max(created_at, latest_activity)
    return now - last_sign_of_life > idle


async def _latest_target_activity(db: AsyncSession) -> datetime | None:
    """Newest target start or finish across sessions that are still active.

    Bounded to active sessions through the subquery, so the scan does not grow
    with the history table. ``GREATEST`` ignores NULLs, so a target that has
    started but not finished still counts.
    """
    active_session_ids = select(CheckSession.session_id).where(col(CheckSession.status).in_(_SWEEPABLE_STATUSES))
    result = await db.execute(
        select(func.max(func.greatest(SessionTarget.check_started_at, SessionTarget.check_completed_at))).where(
            col(SessionTarget.session_id).in_(active_session_ids)
        )
    )
    return result.scalar()


# A job is cancelled at CHECK_JOB_TIMEOUT_SECONDS, measured from when SAQ
# dequeued it, which is slightly before `check_started_at` is written. The
# grace covers that gap and a busy DB, so a target is only called dead when its
# job cannot still be running.
DEAD_TARGET_GRACE_SECONDS = 60

SweepCallback = Callable[[str, str | None], Awaitable[None]]


async def fail_dead_targets(session_factory: async_sessionmaker, now: datetime | None = None) -> list[str]:
    """Fail targets still 'running' long after their check job could have lived.

    SAQ cancels a ``check_target`` job at ``CHECK_JOB_TIMEOUT_SECONDS``, and
    when a worker dies mid-check its own sweep aborts the job after the same
    limit. In neither case does our code run again, so the target would stay
    ``running`` and hold its session open. Unlike the session-level rule this
    is not a guess: past timeout plus grace the job is certainly gone.

    One guarded UPDATE: a check that finishes in the meantime is no longer
    ``running`` and is not matched. ``check_completed_at`` is set to when the
    job's timeout expired, not to now, so failing a dead target does not look
    like fresh progress to the idle rule in ``is_session_stale``.

    Returns the ids of the sessions that had a target failed, for the caller to
    finalize.
    """
    now = now or utc_now()
    cutoff = now - timedelta(seconds=CHECK_JOB_TIMEOUT_SECONDS + DEAD_TARGET_GRACE_SECONDS)
    active_session_ids = select(CheckSession.session_id).where(col(CheckSession.status).in_(_SWEEPABLE_STATUSES))
    async with session_factory() as db:
        result = await db.execute(
            update(SessionTarget)
            .where(
                col(SessionTarget.status) == "running",
                col(SessionTarget.check_started_at) < cutoff,
                col(SessionTarget.session_id).in_(active_session_ids),
            )
            .values(
                status="error",
                error_message="Check timed out (worker did not finish within the job timeout)",
                check_completed_at=col(SessionTarget.check_started_at) + timedelta(seconds=CHECK_JOB_TIMEOUT_SECONDS),
            )
            .returning(col(SessionTarget.session_id))
            .execution_options(synchronize_session=False)
        )
        session_ids = sorted({row[0] for row in result.all()})
        await db.commit()
    if session_ids:
        logger.warning("Failed dead running target(s) in %d session(s): %s", len(session_ids), session_ids)
    return session_ids


async def _settle_swept(
    session_factory: async_sessionmaker,
    swept: list[tuple[str, str | None, str | None]],
    on_session_failed: SweepCallback | None,
) -> None:
    """Finalize the group runs of swept sessions, then tell listeners.

    ``swept`` is ``(session_id, group_run_id, group_id)``. The callback is how
    the worker publishes ``session_complete``/``group_updated`` so an open
    stream sees the session end; the startup sweep passes none. A failing
    callback must not undo or abort the sweep.
    """
    for run_id, group_id in {(run, grp) for _sid, run, grp in swept if run and grp}:
        await _try_finalize_group_run(session_factory, run_id, group_id)
    if on_session_failed is None:
        return
    for sid, _run, group_id in swept:
        try:
            await on_session_failed(sid, group_id)
        except Exception:
            logger.exception("Failed to announce swept session %s", sid)


async def cleanup_stale_sessions(
    session_factory: async_sessionmaker,
    idle_minutes: int = STALE_SESSION_IDLE_MINUTES,
    max_minutes: int = STALE_SESSION_MAX_MINUTES,
    on_session_failed: SweepCallback | None = None,
) -> int:
    """Mark abandoned 'pending', 'queued' or 'running' sessions as failed / timed_out.

    Called at startup and periodically via SAQ cron to recover from unclean
    shutdowns where workers were killed before finalizing session status. The
    same rule applies on both paths (see ``is_session_stale``): a restart of
    the API while workers are making progress must not kill a healthy run.
    Also finalizes any group runs whose sessions are all now terminal.

    Two steps. First, targets that are certainly dead are failed on their own
    (``fail_dead_targets``) and their sessions finalized, so one lost check
    ends its session within minutes with whatever its siblings found, instead
    of waiting for the idle limit or the ceiling. Second, whatever is still
    active is judged by ``is_session_stale``. ``pending`` is included because a
    lost ``run_session_checks`` job leaves a session there forever.

    Returns the number of sessions failed or finalized by the sweep.
    """
    now = utc_now()
    swept_count = 0

    dead: list[tuple[str, str | None, str | None]] = []
    for sid in await fail_dead_targets(session_factory, now):
        finalized, _status, run_id, group_id = await _try_finalize_session(session_factory, sid, timed_out=True)
        if finalized:
            dead.append((sid, run_id, group_id))
    if dead:
        swept_count += len(dead)
        await _settle_swept(session_factory, dead, on_session_failed)

    async with session_factory() as db:
        active = (
            await db.execute(
                select(CheckSession.session_id, CheckSession.created_at).where(
                    col(CheckSession.status).in_(_SWEEPABLE_STATUSES)
                )
            )
        ).all()
        if not active:
            return swept_count

        latest_activity = await _latest_target_activity(db)
        idle = timedelta(minutes=idle_minutes)
        max_age = timedelta(minutes=max_minutes)
        stale_ids = [
            sid
            for sid, created_at in active
            if is_session_stale(
                created_at=created_at, latest_activity=latest_activity, now=now, idle=idle, max_age=max_age
            )
        ]
        if not stale_ids:
            return swept_count

        # Re-check the status under the row lock: a session can finish between
        # the read above and here, and a finished session must not be rewritten.
        result = await db.execute(
            select(CheckSession)
            .where(col(CheckSession.session_id).in_(stale_ids))
            .where(col(CheckSession.status).in_(_SWEEPABLE_STATUSES))
            .with_for_update(skip_locked=True)
        )
        stale = list(result.scalars().all())
        now = utc_now()
        for cs in stale:
            cs.status = "failed"
            # Abandoned mid-run, not judged on target state -- distinct from a
            # showroom actually being unhealthy, so CI can treat it as retryable.
            cs.reason = "timed_out"
            cs.completed_at = now
            db.add(cs)
        if stale:
            await db.commit()
            logger.warning(
                "Cleaned up %d stale session(s) (idle>%dm across active sessions, or older than %dm)",
                len(stale),
                idle_minutes,
                max_minutes,
            )

        stale_sids = [cs.session_id for cs in stale]
        if stale_sids:
            target_result = await db.execute(
                select(SessionTarget)
                .where(SessionTarget.session_id.in_(stale_sids))  # type: ignore[union-attr]
                .where(col(SessionTarget.status).in_(("pending", "queued", "running")))
            )
            stuck_targets = list(target_result.scalars().all())
            for t in stuck_targets:
                t.status = "error"
                t.error_message = "Check timed out (worker did not complete)"
                t.check_completed_at = now
                db.add(t)
            if stuck_targets:
                await db.commit()
                logger.warning("Marked %d orphaned target(s) as timed out", len(stuck_targets))

    if stale:
        await _settle_swept(
            session_factory, [(cs.session_id, cs.group_run_id, cs.group_id) for cs in stale], on_session_failed
        )

    return swept_count + len(stale)
