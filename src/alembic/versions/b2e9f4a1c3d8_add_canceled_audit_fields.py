"""add canceled audit fields to tenants

Revision ID: b2e9f4a1c3d8
Revises: a1c4e7f92d10
Create Date: 2026-11-28

Add canceled_at, cancellation_reason, and canceled_by fields to the tenants table
to provide a complete audit trail for the CANCELED status, matching the pattern
used for SUSPENDED and DELETED statuses.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b2e9f4a1c3d8"
down_revision: str | None = "a1c4e7f92d10"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "tenants",
        sa.Column("canceled_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "tenants",
        sa.Column("cancellation_reason", sa.String(length=500), nullable=True),
    )
    op.add_column(
        "tenants",
        sa.Column("canceled_by", sa.Uuid(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_tenants_canceled_by_users",
        "tenants",
        "users",
        ["canceled_by"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint("fk_tenants_canceled_by_users", "tenants", type_="foreignkey")
    op.drop_column("tenants", "canceled_by")
    op.drop_column("tenants", "cancellation_reason")
    op.drop_column("tenants", "canceled_at")