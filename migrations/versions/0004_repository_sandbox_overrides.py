"""repository sandbox overrides

Optional per-repository sandbox overrides (ADR-0014): the container image and the default
install / test commands. NULL = auto-detect from the repository's marker files.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-03 21:05:31.928928

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0004"
down_revision: str | Sequence[str] | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("repositories", sa.Column("sandbox_image", sa.String(length=255), nullable=True))
    op.add_column("repositories", sa.Column("install_command", sa.Text(), nullable=True))
    op.add_column("repositories", sa.Column("test_command", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("repositories", "test_command")
    op.drop_column("repositories", "install_command")
    op.drop_column("repositories", "sandbox_image")
