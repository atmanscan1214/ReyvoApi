"""add user email verification columns

Revision ID: e9c1b4a27f83
Revises: b8f3c7d12a46
Create Date: 2026-11-22

Login selects the full users row. verification_token and verified_at are mapped
on User but were never added to the table.

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e9c1b4a27f83"
down_revision: str | None = "b8f3c7d12a46"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("verification_token", sa.String(length=255), nullable=True),
    )
    op.add_column(
        "users",
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("users", "verified_at")
    op.drop_column("users", "verification_token")
