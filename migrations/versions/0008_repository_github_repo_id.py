"""repository github_repo_id

Decision 32 fix round (ADR-0022 "Renames"): GitHub's numeric repository id, stable across renames
and transfers, so a renamed repository keeps its row (and its tasks, settings and enabled flag)
instead of being auto-registered as a new one. Nullable: existing rows are backfilled from the next
signed webhook that names them. Unique, NULLs allowed.

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-06 18:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0008"
down_revision: str | Sequence[str] | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("repositories", sa.Column("github_repo_id", sa.BigInteger(), nullable=True))
    op.create_index("uq_repositories_github_repo_id", "repositories", ["github_repo_id"], unique=True)


def downgrade() -> None:
    op.drop_index("uq_repositories_github_repo_id", table_name="repositories")
    op.drop_column("repositories", "github_repo_id")
