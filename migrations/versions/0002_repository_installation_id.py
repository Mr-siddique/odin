"""repository installation id

Store the GitHub App installation that covers each repository (ADR-0010). Nullable: it is
learned from the first webhook payload that carries ``installation.id``.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-02 20:20:15.868162

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0002"
down_revision: str | Sequence[str] | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("repositories", sa.Column("installation_id", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    op.drop_column("repositories", "installation_id")
