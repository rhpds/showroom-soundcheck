"""add reason to sessions

Records *why* a session reached its terminal status, so machine consumers
(e.g. CI pipelines) can distinguish an unhealthy showroom from an
unresolvable GUID, a not-yet-provisioned environment, or a run abandoned by
the stale-session sweep -- all of which previously collapsed into "failed".

Nullable with no server_default: NULL means "pre-finalization, or finalized
before this column existed". Backfilling historical rows would be guesswork,
since the target states that justified those verdicts may since have changed.

Revision ID: b8c9d0e1f2a3
Revises: a7b8c9d0e1f2
Create Date: 2026-12-01 04:10:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel

from alembic import op

revision: str = "b8c9d0e1f2a3"
down_revision: str | Sequence[str] | None = "a7b8c9d0e1f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("sessions", schema=None) as batch_op:
        batch_op.add_column(sa.Column("reason", sqlmodel.sql.sqltypes.AutoString(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("sessions", schema=None) as batch_op:
        batch_op.drop_column("reason")
