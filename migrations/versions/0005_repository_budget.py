"""repository budget

Optional per-repository task budget in US dollars (ADR-0016, product decision 15).
NULL = ODIN_TASK_BUDGET_USD.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-04 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0005"
down_revision: str | Sequence[str] | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("repositories", sa.Column("budget_usd", sa.Float(), nullable=True))


def downgrade() -> None:
    op.drop_column("repositories", "budget_usd")
