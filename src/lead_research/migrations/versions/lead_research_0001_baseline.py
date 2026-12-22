"""Leads, sent messages and suppressions.

Creates only the tables that are missing, so a database made before migrations existed (by
``create_all``) is taken over as it is.

Revision ID: lead_research_0001
Revises:
Created: 2026-12-22
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "lead_research_0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    existing = set(sa.inspect(op.get_bind()).get_table_names())
    if "leads" not in existing:
        op.create_table(
            "leads",
            sa.Column("domain", sa.String(253), primary_key=True),
            sa.Column("name", sa.Text(), nullable=False),
            sa.Column("status", sa.String(16), nullable=False),
            sa.Column("score", sa.Integer()),
            sa.Column("contact_email", sa.String(320)),
            sa.Column("profile", sa.Text(), nullable=False),
            sa.Column("updated_at", sa.String(40), nullable=False),
            sa.Column("hubspot_company_id", sa.String(32)),
            sa.Column("hubspot_contact_id", sa.String(32)),
            sa.Column("hubspot_status", sa.String(16)),
        )
    if "messages" not in existing:
        op.create_table(
            "messages",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("domain", sa.String(253), nullable=False),
            sa.Column("approval_id", sa.String(32), nullable=False, unique=True),
            sa.Column("message_id", sa.String(255), nullable=False, unique=True),
            sa.Column("recipient", sa.String(320), nullable=False),
            sa.Column("subject", sa.Text(), nullable=False),
            sa.Column("body", sa.Text(), nullable=False),
            sa.Column("step", sa.Integer(), nullable=False),
            sa.Column("sent_at", sa.String(40), nullable=False),
            sa.Column("hubspot_note_id", sa.String(32)),
        )
        op.create_index("ix_messages_domain", "messages", ["domain"])
    if "suppressions" not in existing:
        op.create_table(
            "suppressions",
            sa.Column("email", sa.String(320), primary_key=True),
            sa.Column("reason", sa.Text(), nullable=False),
            sa.Column("created_at", sa.String(40), nullable=False),
        )


def downgrade() -> None:
    op.drop_table("suppressions")
    op.drop_table("messages")
    op.drop_table("leads")
