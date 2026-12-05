"""drop repository sandbox overrides

Decision 31 (ADR-0021): each repository declares its own sandbox on its default branch
(``.odin/Dockerfile`` and ``.odin/checks.toml``), so the per-repository image and install / test
command overrides of migration 0004 (and the stack detection they overrode) are gone. The
operator's per-repository ``checks`` stay. Downgrade restores the columns empty.

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-06 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0007"
down_revision: str | Sequence[str] | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("repositories") as batch:
        batch.drop_column("test_command")
        batch.drop_column("install_command")
        batch.drop_column("sandbox_image")


def downgrade() -> None:
    with op.batch_alter_table("repositories") as batch:
        batch.add_column(sa.Column("sandbox_image", sa.String(length=255), nullable=True))
        batch.add_column(sa.Column("install_command", sa.Text(), nullable=True))
        batch.add_column(sa.Column("test_command", sa.Text(), nullable=True))
