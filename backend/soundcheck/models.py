"""Database models for Showroom Soundcheck.

Session-based health check tracking: sessions contain targets (showroom URLs),
each target has check results from the two-tier health check strategy.

JSON columns (source_urls, source_guids, etc.) use PostgreSQL JSON natively.
"""

from datetime import datetime

import sqlalchemy as sa
from sqlmodel import Field, SQLModel

from .utils import utc_now


class SessionGroup(SQLModel, table=True):
    """A named collection of GUIDs/pools with shared check settings.

    Running checks against a group creates a GroupRun containing one
    CheckSession per GUID/pool.
    """

    __tablename__ = "session_groups"

    id: int | None = Field(default=None, primary_key=True)
    group_id: str = Field(unique=True, index=True)
    name: str = ""
    # SHA-256 of the group's normalised (name, sources, cluster) tuple -- see
    # session_service.compute_content_hash. Lets POST /api/groups return an
    # existing group instead of a duplicate when the submitted definition is
    # identical. Not unique: pre-existing duplicate groups stay legal, and two
    # distinct groups can coincide after add_source/remove_source edits. Any
    # route that mutates name/sources/babylon_cluster must call
    # session_service.refresh_content_hash afterwards or this goes stale.
    content_hash: str | None = Field(default=None, index=True)
    # Caller-chosen stable identity, set only by PUT /api/groups/by-key/{key}
    # (e.g. Labagator's one-group-per-session-window). Unique, unlike
    # content_hash: the key names *which* group, the hash only says whether two
    # definitions match. NULL for every UI-created group, and Postgres allows
    # any number of NULLs under a unique index.
    external_key: str | None = Field(default=None, unique=True, index=True)
    babylon_cluster: str = ""
    source_guids: list = Field(default=[], sa_type=sa.JSON)
    source_workshop_guids: list = Field(default=[], sa_type=sa.JSON)
    source_resource_pools: list = Field(default=[], sa_type=sa.JSON)
    member_metadata: dict = Field(default={}, sa_type=sa.JSON)

    status: str = "pending"
    pinned: bool = False
    created_at: datetime = Field(default_factory=utc_now, sa_type=sa.DateTime(timezone=True))

    def get_guids(self) -> list[str]:
        return self.source_guids or []

    def get_workshop_guids(self) -> list[str]:
        return self.source_workshop_guids or []

    def get_resource_pools(self) -> list[str]:
        return self.source_resource_pools or []

    def get_source_metadata(self) -> dict:
        return self.member_metadata or {}


class GroupRun(SQLModel, table=True):
    """One batch of checks against a group (full or partial)."""

    __tablename__ = "group_runs"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["group_id"],
            ["session_groups.group_id"],
            ondelete="CASCADE",
        ),
    )

    id: int | None = Field(default=None, primary_key=True)
    run_id: str = Field(unique=True, index=True)
    group_id: str = Field(index=True)
    status: str = "pending"
    created_at: datetime = Field(default_factory=utc_now, sa_type=sa.DateTime(timezone=True))
    completed_at: datetime | None = Field(default=None, sa_type=sa.DateTime(timezone=True))


class CheckSession(SQLModel, table=True):
    """A health-check session initiated by a user.

    Created when a user visits /check?urls=...&guid=... or submits the form.
    The session_id (UUID) is used in shareable URLs (/session/<session_id>).
    """

    __tablename__ = "sessions"
    __table_args__ = (
        sa.Index("ix_sessions_status", "status"),
        sa.Index("ix_sessions_created_at", "created_at"),
        # Serves "newest session per source of a group" (routes/groups.py
        # summary): DISTINCT ON (source_type, source_value) ... created_at DESC.
        sa.Index("ix_sessions_group_source", "group_id", "source_type", "source_value", "created_at"),
        sa.ForeignKeyConstraint(
            ["group_id"],
            ["session_groups.group_id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["group_run_id"],
            ["group_runs.run_id"],
            ondelete="CASCADE",
        ),
    )

    id: int | None = Field(default=None, primary_key=True)
    session_id: str = Field(unique=True, index=True)
    name: str = ""
    group_id: str | None = Field(default=None, index=True)
    group_run_id: str | None = Field(default=None, index=True)
    source_urls: list = Field(default=[], sa_type=sa.JSON)
    source_guids: list = Field(default=[], sa_type=sa.JSON)
    source_workshop_guids: list = Field(default=[], sa_type=sa.JSON)
    source_resource_pools: list = Field(default=[], sa_type=sa.JSON)
    babylon_cluster: str = ""
    display_label: str = ""
    status: str = "pending"
    # Why the session reached its terminal `status`. `status` alone is
    # ambiguous for machine consumers: "failed" covers genuinely unhealthy
    # targets, unresolvable GUIDs, nothing-checked-yet, and runs abandoned by
    # the stale sweep. See SessionReason in schemas.py for the values.
    # Nullable: NULL means pre-finalization, or a session that finalized
    # before this column existed.
    reason: str | None = Field(default=None)
    # Which group source this session was created for ("rc_guid" /
    # "workshop_guid" / "pool" plus its value). Only set for sessions a group run
    # creates, one source each; NULL for ad-hoc sessions. Lets the group summary
    # find a source's newest session without parsing `name`. Backfilled from the
    # `name` prefix for sessions that predate it.
    source_type: str | None = Field(default=None)
    source_value: str | None = Field(default=None)
    pinned: bool = False
    created_at: datetime = Field(default_factory=utc_now, sa_type=sa.DateTime(timezone=True))
    completed_at: datetime | None = Field(default=None, sa_type=sa.DateTime(timezone=True))

    resource_name: str = ""
    resource_namespace: str = ""
    resource_kind: str = ""
    resource_display_name: str = ""
    resource_metadata: dict = Field(default={}, sa_type=sa.JSON)

    def get_urls(self) -> list[str]:
        return self.source_urls or []

    def get_guids(self) -> list[str]:
        return self.source_guids or []

    def get_workshop_guids(self) -> list[str]:
        return self.source_workshop_guids or []

    def get_resource_pools(self) -> list[str]:
        return self.source_resource_pools or []

    def get_resource_metadata(self) -> dict:
        return self.resource_metadata or {}


class SessionTarget(SQLModel, table=True):
    """A single showroom URL being checked within a session.

    When a ResourceClaim exists but has no showroom URL yet (still provisioning),
    ``url`` will be empty and ``provision_status`` will indicate the RC lifecycle
    stage (provisioning, ready, destroying).
    """

    __tablename__ = "session_targets"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["sessions.session_id"],
            ondelete="CASCADE",
        ),
    )

    id: int | None = Field(default=None, primary_key=True)
    session_id: str = Field(index=True)
    url: str = ""
    label: str = ""
    guid: str | None = None
    workshop_guid: str | None = None
    resource_pool_name: str | None = None
    resource_name: str = ""
    resource_namespace: str = ""
    provision_status: str | None = None
    status: str = "pending"
    tier_used: int | None = None
    response_time_ms: int | None = None
    error_message: str | None = None
    check_started_at: datetime | None = Field(default=None, sa_type=sa.DateTime(timezone=True))
    check_completed_at: datetime | None = Field(default=None, sa_type=sa.DateTime(timezone=True))


class CheckResult(SQLModel, table=True):
    """A single check attempt for a session target."""

    __tablename__ = "check_results"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["target_id"],
            ["session_targets.id"],
            ondelete="CASCADE",
        ),
    )

    id: int | None = Field(default=None, primary_key=True)
    target_id: int = Field(index=True)
    tier: int = 1
    is_healthy: bool = False
    status_code: int | None = None
    response_time_ms: int = 0
    error_message: str | None = None
    detail: dict | None = Field(default=None, sa_type=sa.JSON)
    checked_at: datetime = Field(default_factory=utc_now, sa_type=sa.DateTime(timezone=True))
