"""worker leases

Lease, retry and backoff columns on ``tasks`` for the DB-as-queue worker, plus the partial index
the claim query uses (ADR-0012). The lease columns are only ever written with Core UPDATEs, so a
lease renewal never bumps ``tasks.version``.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-02 21:54:15.834208

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0003"
down_revision: str | Sequence[str] | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Same predicate as uq_tasks_active_issue: only active tasks can be claimed.
_ACTIVE = "state NOT IN ('BLOCKED', 'CANCELLED', 'FAILED', 'PR_CREATED')"


def upgrade() -> None:
    op.add_column("tasks", sa.Column("lease_owner", sa.String(length=255), nullable=True))
    op.add_column("tasks", sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("tasks", sa.Column("attempts", sa.Integer(), server_default=sa.text("0"), nullable=False))
    op.add_column("tasks", sa.Column("not_before", sa.DateTime(timezone=True), nullable=True))
    op.add_column("tasks", sa.Column("last_error", sa.String(length=500), nullable=True))
    # Claim order is ``not_before NULLS FIRST, id``. Postgres btree defaults to NULLS LAST, so it
    # needs the explicit ordering; SQLite rejects NULLS FIRST in an index but sorts NULLs first.
    if op.get_bind().dialect.name == "postgresql":
        op.create_index(
            "ix_tasks_claim",
            "tasks",
            [sa.column("not_before").asc().nulls_first(), "id"],
            unique=False,
            postgresql_where=sa.text(_ACTIVE),
        )
    else:
        op.create_index("ix_tasks_claim", "tasks", ["not_before", "id"], unique=False, sqlite_where=sa.text(_ACTIVE))


def downgrade() -> None:
    op.drop_index("ix_tasks_claim", table_name="tasks")
    op.drop_column("tasks", "last_error")
    op.drop_column("tasks", "not_before")
    op.drop_column("tasks", "attempts")
    op.drop_column("tasks", "lease_expires_at")
    op.drop_column("tasks", "lease_owner")
