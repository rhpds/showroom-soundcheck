"""add external_key to session_groups, source_type/source_value to sessions

Two additions for the QA3 group API (PUT /api/groups/by-key, GET .../summary):

* ``session_groups.external_key`` -- a caller-chosen stable identity, unique and
  nullable. UI-created groups keep NULL (Postgres allows many NULLs under a
  unique index).
* ``sessions.source_type`` / ``source_value`` -- which group source a session
  was created for, so "newest session per source" is an indexed lookup rather
  than a parse of ``name``. Backfilled from the ``name`` prefix that
  ``_create_group_sessions`` has always written ("RC: ", "Workshop: ",
  "Pool: "), for group sessions only; ad-hoc sessions stay NULL.

The backfill is deliberately limited to rows with a group_id and a known
prefix. A name the user typed into the ad-hoc form is never reinterpreted.

Revision ID: c9d0e1f2a3b4
Revises: b8c9d0e1f2a3
Create Date: 2026-12-14 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel

from alembic import op

revision: str = "c9d0e1f2a3b4"
down_revision: str | Sequence[str] | None = "b8c9d0e1f2a3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# (name prefix, source_type). substr() is 1-based, so the value starts at len+1.
_PREFIXES = (("RC: ", "rc_guid"), ("Workshop: ", "workshop_guid"), ("Pool: ", "pool"))


def upgrade() -> None:
    with op.batch_alter_table("session_groups", schema=None) as batch_op:
        batch_op.add_column(sa.Column("external_key", sqlmodel.sql.sqltypes.AutoString(), nullable=True))
        batch_op.create_index("ix_session_groups_external_key", ["external_key"], unique=True)

    with op.batch_alter_table("sessions", schema=None) as batch_op:
        batch_op.add_column(sa.Column("source_type", sqlmodel.sql.sqltypes.AutoString(), nullable=True))
        batch_op.add_column(sa.Column("source_value", sqlmodel.sql.sqltypes.AutoString(), nullable=True))

    for prefix, source_type in _PREFIXES:
        op.execute(
            sa.text(
                "UPDATE sessions SET source_type = :st, source_value = substr(name, :start) "
                "WHERE group_id IS NOT NULL AND source_type IS NULL AND name LIKE :like"
            ).bindparams(st=source_type, start=len(prefix) + 1, like=prefix + "%")
        )

    op.create_index(
        "ix_sessions_group_source",
        "sessions",
        ["group_id", "source_type", "source_value", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_sessions_group_source", table_name="sessions")
    with op.batch_alter_table("sessions", schema=None) as batch_op:
        batch_op.drop_column("source_value")
        batch_op.drop_column("source_type")
    with op.batch_alter_table("session_groups", schema=None) as batch_op:
        batch_op.drop_index("ix_session_groups_external_key")
        batch_op.drop_column("external_key")
