"""add pending email and account token columns

Revision ID: f7d2c9a61b04
Revises: e9c1b4a27f83
Create Date: 2026-11-26

Email verification, email changes, and password resets need a single-use token
plus an expiry. The pending email address is stored until the new address is
confirmed so the current sign-in address keeps working in the meantime.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f7d2c9a61b04"
down_revision: str | None = "e9c1b4a27f83"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("verification_expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column("users", sa.Column("pending_email", sa.String(length=320), nullable=True))
    op.add_column(
        "users",
        sa.Column("email_change_token", sa.String(length=255), nullable=True),
    )
    op.add_column(
        "users",
        sa.Column("email_change_expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "users",
        sa.Column("password_reset_token", sa.String(length=255), nullable=True),
    )
    op.add_column(
        "users",
        sa.Column("password_reset_expires_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("users", "password_reset_expires_at")
    op.drop_column("users", "password_reset_token")
    op.drop_column("users", "email_change_expires_at")
    op.drop_column("users", "email_change_token")
    op.drop_column("users", "pending_email")
    op.drop_column("users", "verification_expires_at")
