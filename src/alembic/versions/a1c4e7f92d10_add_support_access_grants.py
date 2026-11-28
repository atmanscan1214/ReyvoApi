"""add support access grants

Revision ID: a1c4e7f92d10
Revises: f7d2c9a61b04
Create Date: 2026-11-27

Platform staff can request time-boxed access to a tenant workspace. The grant
records the reason, the staff member, and an automatic expiry. Tenants read
their own active grants through ``GET /tenants/current/support-access``.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a1c4e7f92d10"
down_revision: str | None = "f7d2c9a61b04"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "tenants",
        sa.Column("suspended_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "tenants",
        sa.Column("suspension_reason", sa.String(length=500), nullable=True),
    )
    op.add_column(
        "tenants",
        sa.Column("suspension_by", sa.Uuid(as_uuid=True), nullable=True),
    )
    op.add_column(
        "tenants",
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_tenants_suspension_by_users",
        "tenants",
        "users",
        ["suspension_by"],
        ["id"],
        ondelete="SET NULL",
    )

    op.create_table(
        "support_access_grants",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "tenant_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column(
            "granted_by",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("granted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "revoked_by",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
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
    )
    op.create_index(
        "ix_support_access_tenant_expiry",
        "support_access_grants",
        ["tenant_id", "expires_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_support_access_tenant_expiry", table_name="support_access_grants")
    op.drop_table("support_access_grants")
    op.drop_constraint("fk_tenants_suspension_by_users", "tenants", type_="foreignkey")
    op.drop_column("tenants", "deleted_at")
    op.drop_column("tenants", "suspension_by")
    op.drop_column("tenants", "suspension_reason")
    op.drop_column("tenants", "suspended_at")
