"""add inbox pause flag and platform kill switch

Revision ID: f3a91c5d8e72
Revises: d7a41c9e2b60
Create Date: 2026-11-19 15:10:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f3a91c5d8e72"
down_revision: str | None = "d7a41c9e2b60"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "tenants",
        sa.Column("sending_paused_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "email_accounts",
        sa.Column("is_paused", sa.Boolean(), nullable=False, server_default=sa.false()),
    )

    op.create_table(
        "platform_settings",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("kill_switch_enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("kill_switch_reason", sa.Text(), nullable=True),
        sa.Column("kill_switch_updated_by", sa.Uuid(), nullable=True),
        sa.Column("kill_switch_updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
    )


def downgrade() -> None:
    op.drop_table("platform_settings")
    op.drop_column("email_accounts", "is_paused")
    op.drop_column("tenants", "sending_paused_at")
