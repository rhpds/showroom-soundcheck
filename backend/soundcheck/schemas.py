"""Pydantic/SQLModel request and response schemas for the REST API."""

from datetime import datetime
from typing import Annotated, Any, Generic, Literal, TypeVar

from pydantic import BaseModel, Field

IdentifierStr = Annotated[str, Field(max_length=255, pattern=r"^[a-zA-Z0-9._-]+$")]

# The kinds babylon_service's extract_*_metadata functions can produce for a
# session's resolved resource; "" means metadata hasn't been resolved yet.
ResourceKind = Literal["", "Workshop", "SelfPacedLab", "ResourceClaim", "ResourcePool"]

# Why a session reached its terminal status. `status` is only completed/failed,
# which is too coarse for machine consumers (e.g. CI gates) -- these split the
# "failed" bucket into causes that warrant different responses:
#
#   ok          every checkable target was healthy (status == "completed")
#   unhealthy   a target was reachable but unhealthy/degraded -- a real failure
#   unresolved  a GUID/workshop/pool didn't resolve, or a URL was unreachable
#   not_ready   nothing was checkable; every target is still provisioning, so
#               this is "too early", not "broken". Only reachable via the
#               GUID/pool resolution path -- URL-only sessions never produce it
#   timed_out   abandoned mid-run and swept by cleanup_stale_sessions
#
# None means the session hasn't finalized yet, or finalized before the column
# existed.
SessionReason = Literal["ok", "unhealthy", "unresolved", "not_ready", "timed_out"]

T = TypeVar("T")


class PaginatedResponse(BaseModel, Generic[T]):
    """Envelope for paginated list responses."""

    items: list[T]
    total: int
    page: int
    per_page: int


# ---------------------------------------------------------------------------
# Session schemas
# ---------------------------------------------------------------------------


class SessionCreate(BaseModel):
    """POST /api/sessions request body."""

    urls: list[Annotated[str, Field(max_length=2048)]] = Field(default=[], max_length=500)
    guids: list[IdentifierStr] = Field(default=[], max_length=100)
    workshop_guids: list[IdentifierStr] = Field(default=[], max_length=100)
    resource_pools: list[IdentifierStr] = Field(default=[], max_length=100)
    name: str = Field(default="", max_length=255)
    babylon_cluster: str = Field(default="", max_length=255)


class SessionPublic(BaseModel):
    """Serialized CheckSession for API responses."""

    id: int
    session_id: str
    name: str
    group_id: str | None
    group_run_id: str | None
    source_urls: list[str]
    source_guids: list[str]
    source_workshop_guids: list[str]
    source_resource_pools: list[str]
    babylon_cluster: str
    display_label: str
    status: str
    reason: SessionReason | None = None
    pinned: bool
    created_at: datetime
    completed_at: datetime | None
    resource_name: str
    resource_namespace: str
    resource_kind: ResourceKind
    resource_display_name: str
    resource_metadata: dict[str, Any]
    catalog_base_url: str = ""


class TargetPublic(BaseModel):
    """Serialized SessionTarget for API responses."""

    id: int
    session_id: str
    url: str
    label: str
    guid: str | None
    workshop_guid: str | None
    resource_pool_name: str | None
    resource_name: str
    resource_namespace: str
    provision_status: str | None
    status: str
    tier_used: int | None
    response_time_ms: int | None
    error_message: str | None
    check_started_at: datetime | None
    check_completed_at: datetime | None


class CheckResultPublic(BaseModel):
    """Serialized CheckResult for API responses."""

    id: int
    target_id: int
    tier: int
    is_healthy: bool
    status_code: int | None
    response_time_ms: int
    error_message: str | None
    detail: dict[str, Any] | None
    checked_at: datetime


class SessionDetail(BaseModel):
    """Full session response with targets and results."""

    session: SessionPublic
    targets: list[TargetPublic]
    results: list[CheckResultPublic]


class SessionTargetCounts(BaseModel):
    """Tally of a session's targets by status."""

    healthy: int = 0
    unhealthy: int = 0
    degraded: int = 0
    error: int = 0
    provisioning: int = 0
    pending: int = 0
    queued: int = 0
    running: int = 0


class SessionSummary(BaseModel):
    """Fixed-size session verdict, for polling by machine clients.

    Deliberately excludes the target and result arrays: a CI pipeline polling
    every few seconds only needs the verdict, and SessionDetail grows with
    the number of showrooms (a 50-seat workshop returns 50 targets plus every
    result on each poll). `terminal` saves clients re-deriving the set of
    finished states.
    """

    session_id: str
    name: str
    display_label: str
    status: str
    reason: SessionReason | None = None
    terminal: bool
    counts: SessionTargetCounts
    total: int
    created_at: datetime
    completed_at: datetime | None


class SessionListItem(BaseModel):
    """Compact session for list responses."""

    id: int
    session_id: str
    name: str
    group_id: str | None
    display_label: str
    status: str
    pinned: bool
    created_at: datetime
    completed_at: datetime | None
    resource_display_name: str = ""
    resource_kind: ResourceKind = ""
    source_id: str = ""


# ---------------------------------------------------------------------------
# Group schemas
# ---------------------------------------------------------------------------


class GroupCreate(BaseModel):
    """POST /api/groups request body."""

    name: str = Field(max_length=255)
    guids: list[IdentifierStr] = Field(default=[], max_length=100)
    workshop_guids: list[IdentifierStr] = Field(default=[], max_length=100)
    resource_pools: list[IdentifierStr] = Field(default=[], max_length=100)
    babylon_cluster: str = Field(default="", max_length=255)
    force_create: bool = Field(
        default=False,
        description=(
            "By default, a request whose name, guids, workshop_guids, resource_pools and "
            "babylon_cluster exactly match an existing group returns that group (200) instead "
            "of creating a duplicate. Set force_create to true to always create a new group."
        ),
    )


class GroupPublic(BaseModel):
    """Serialized SessionGroup for API responses."""

    id: int
    group_id: str
    name: str
    babylon_cluster: str
    source_guids: list[str]
    source_workshop_guids: list[str]
    source_resource_pools: list[str]
    source_metadata: dict[str, Any]
    status: str
    pinned: bool
    created_at: datetime
    # True while a sync-metadata job is in flight for this group (Redis-backed,
    # not persisted -- see tasks/events.py mark/clear_metadata_syncing). Lets
    # the SSE stream stay open and the frontend show a live syncing state
    # instead of needing a page refresh to see the synced result.
    metadata_syncing: bool = False


class GroupRunPublic(BaseModel):
    """Serialized GroupRun for API responses."""

    id: int
    run_id: str
    group_id: str
    status: str
    created_at: datetime
    completed_at: datetime | None


class GroupDetail(BaseModel):
    """Full group response with runs and their sessions."""

    group: GroupPublic
    runs: list[GroupRunPublic]
    run_sessions: dict[str, list[SessionListItem]]
    targets_by_session: dict[str, list[TargetPublic]]


class GroupListItem(BaseModel):
    """Compact group for list responses."""

    id: int
    group_id: str
    name: str
    status: str
    pinned: bool
    created_at: datetime
    source_count: int


class SourceRequest(BaseModel):
    """Request body for group source operations (add, remove, run-source)."""

    source_type: Literal["rc_guid", "workshop_guid", "pool"]
    source_value: IdentifierStr


class GroupRename(BaseModel):
    """PATCH /api/groups/{id}/name request body."""

    name: str = Field(max_length=255)


# ---------------------------------------------------------------------------
# Keyed groups, runs and summaries (QA3 / machine clients)
# ---------------------------------------------------------------------------

SourceType = Literal["rc_guid", "workshop_guid", "pool"]
RunPriority = Literal["normal", "high"]


class GroupUpsert(BaseModel):
    """PUT /api/groups/by-key/{external_key} request body.

    The full desired definition: sources not listed are removed from the group.
    Same limits as GroupCreate (100 per list).
    """

    name: str = Field(max_length=255)
    guids: list[IdentifierStr] = Field(default=[], max_length=100)
    workshop_guids: list[IdentifierStr] = Field(default=[], max_length=100)
    resource_pools: list[IdentifierStr] = Field(default=[], max_length=100)
    babylon_cluster: str = Field(default="", max_length=255)


class GroupUpsertResponse(BaseModel):
    """Result of PUT /api/groups/by-key/{external_key}."""

    group_id: str
    external_key: str
    name: str
    created: bool
    sources_changed: bool
    source_count: int


class RunSource(BaseModel):
    source_type: SourceType
    source_value: IdentifierStr


class GroupRunRequest(BaseModel):
    """POST /api/groups/{group_id}/runs request body.

    ``sources`` omitted runs every source of the group; an explicit list runs
    just those, each of which must currently belong to the group. An empty
    list is rejected rather than read as "all", so a caller whose selection
    came out empty cannot accidentally run everything.

    ``priority="high"`` sends the checks to the priority queue, so a small
    re-run does not wait behind a window-sized run on the normal queue.
    """

    sources: list[RunSource] | None = Field(default=None, max_length=100)
    priority: RunPriority = "normal"


class GroupRunAccepted(BaseModel):
    """202 body for POST /api/groups/{group_id}/runs."""

    run_id: str
    group_id: str
    session_count: int
    priority: RunPriority


class SourceSummary(BaseModel):
    """One group source and the verdict of its newest session.

    ``session_id`` and the fields below it are null for a source that has never
    been run: that is the "not run" state, distinct from any verdict.

    ``last_progress_at`` is the newest target start or finish in the session.
    It is the same expression the stale-session sweep uses to decide a run is
    alive, so a client's "may be stuck" hint and the sweep agree.
    """

    source_type: SourceType
    source_value: str
    session_id: str | None = None
    run_id: str | None = None
    status: str | None = None
    reason: SessionReason | None = None
    terminal: bool = False
    counts: SessionTargetCounts = Field(default_factory=SessionTargetCounts)
    total: int = 0
    created_at: datetime | None = None
    started_at: datetime | None = None
    last_progress_at: datetime | None = None
    completed_at: datetime | None = None


class GroupRunBrief(BaseModel):
    run_id: str
    status: str
    created_at: datetime
    completed_at: datetime | None


class GroupSummary(BaseModel):
    """Fixed-size verdict for a group: one entry per current source.

    ``terminal`` is true when no source's newest session is still pending,
    queued or running. Sources that never ran do not hold it open.
    """

    group_id: str
    external_key: str | None
    name: str
    terminal: bool
    latest_run: GroupRunBrief | None
    sources: list[SourceSummary]


class GroupSummariesResponse(BaseModel):
    summaries: list[GroupSummary]
    not_found: list[str]


# ---------------------------------------------------------------------------
# Deep-link / check redirect
# ---------------------------------------------------------------------------


class CheckRedirectResponse(BaseModel):
    """Response for GET /api/check — returns the created session_id."""

    session_id: str


# ---------------------------------------------------------------------------
# SSE event models
# ---------------------------------------------------------------------------


class SessionUpdate(BaseModel):
    """SSE event payload for session progress streaming.

    `partial=False` (the default, and all the legacy stream ever sends) means
    `targets` and `results` are the complete set: the client replaces its copy.
    `partial=True` (only on `?mode=delta` streams) means they are just the
    targets that changed, with all of those targets' results: the client
    upserts them by id and keeps everything else.
    """

    session_id: str
    status: str
    partial: bool = False
    session: SessionPublic | None = None
    targets: list[TargetPublic]
    results: list[CheckResultPublic]


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


class ClustersResponse(BaseModel):
    clusters: list[str]
    default_clusters: list[str] = []


# ---------------------------------------------------------------------------
# Mutating endpoint responses
# ---------------------------------------------------------------------------


class StatusResponse(BaseModel):
    """Generic status response for mutating endpoints."""

    status: str


class PinnedResponse(BaseModel):
    """Response for pin toggle endpoints."""

    pinned: bool


class NameResponse(BaseModel):
    """Response for rename endpoints."""

    name: str
