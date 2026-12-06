"""finding protocol

The developer <-> QA loop's finding fields (chunk 7, product decision 24, ADR-0018): the agent's
stable finding id (``key``), category, evidence, requirement, new evidence for a re-raised disputed
finding, the row's status across rounds and the developer's answer.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-05 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0006"
down_revision: str | Sequence[str] | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("findings") as batch:
        batch.add_column(sa.Column("key", sa.String(length=64), server_default="", nullable=False))
        batch.add_column(sa.Column("category", sa.String(length=64), server_default="", nullable=False))
        batch.add_column(sa.Column("evidence", sa.Text(), server_default="", nullable=False))
        batch.add_column(sa.Column("requirement_ref", sa.Text(), server_default="", nullable=False))
        batch.add_column(sa.Column("new_evidence", sa.Text(), server_default="", nullable=False))
        batch.add_column(sa.Column("status", sa.String(length=16), server_default="open", nullable=False))
        batch.add_column(sa.Column("response_status", sa.String(length=16), nullable=True))
        batch.add_column(sa.Column("response", sa.Text(), server_default="", nullable=False))


def downgrade() -> None:
    with op.batch_alter_table("findings") as batch:
        for column in (
            "response", "response_status", "status", "new_evidence", "requirement_ref", "evidence", "category", "key"
        ):  # fmt: skip
            batch.drop_column(column)
