"""Approvals and rate limit windows.

Creates only the tables that are missing, so a database made before migrations existed (by
``create_all``) is taken over as it is.

Revision ID: teamcore_0001
Revises:
Created: 2026-12-22
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "teamcore_0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    existing = set(sa.inspect(op.get_bind()).get_table_names())
    if "approvals" not in existing:
        op.create_table(
            "approvals",
            sa.Column("id", sa.String(32), primary_key=True),
            sa.Column("kind", sa.String(64), nullable=False),
            sa.Column("subject", sa.Text(), nullable=False),
            sa.Column("payload", sa.Text(), nullable=False),
            sa.Column("payload_hash", sa.String(64), nullable=False),
            sa.Column("status", sa.String(16), nullable=False),
            sa.Column("created_at", sa.String(40), nullable=False),
            sa.Column("decided_at", sa.String(40)),
            sa.Column("decided_by", sa.String(200)),
            sa.Column("note", sa.Text()),
            sa.Column("consumed_at", sa.String(40)),
        )
        op.create_index("approvals_kind_status", "approvals", ["kind", "status", "created_at"])
    if "rate_limit_windows" not in existing:
        op.create_table(
            "rate_limit_windows",
            sa.Column("key", sa.String(200), nullable=False),
            sa.Column("window", sa.Integer(), nullable=False),
            sa.Column("hits", sa.Integer(), nullable=False),
            sa.PrimaryKeyConstraint("key", "window"),
        )
        op.create_index("rate_limit_windows_window", "rate_limit_windows", ["window"])


def downgrade() -> None:
    op.drop_table("rate_limit_windows")
    op.drop_table("approvals")
