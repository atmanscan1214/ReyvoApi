"""add billing grace period

Revision ID: f40b7a3c6d21
Revises: da865d4713e1
Create Date: 2026-11-17 18:02:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f40b7a3c6d21"
down_revision: str | None = "da865d4713e1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "subscriptions",
        sa.Column("grace_period_ends_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("subscriptions", "grace_period_ends_at")
