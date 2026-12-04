"""Persist broadcast metadata and per-recipient delivery progress.

Revision ID: 20261204_04
Revises: 20261204_03
"""

import sqlalchemy as sa
from alembic import op

revision = "20261204_04"
down_revision = "20261204_03"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "broadcasts",
        sa.Column("id", sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column("admin_id", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.String(length=10), nullable=False),
        sa.Column("audience", sa.String(length=20), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("button_text", sa.Text()),
        sa.Column("button_url", sa.Text()),
        sa.Column("status", sa.String(length=20), server_default="running", nullable=False),
        sa.Column("total_recipients", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("sent_count", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("unavailable_count", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("failed_count", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("kind IN ('news', 'ad')", name="broadcasts_kind_check"),
        sa.CheckConstraint("audience IN ('all', 'admins', 'selected')", name="broadcasts_audience_check"),
        sa.CheckConstraint("status IN ('running', 'completed', 'interrupted', 'failed')", name="broadcasts_status_check"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("broadcasts_status_updated", "broadcasts", ["status", sa.text("updated_at DESC")])

    op.create_table(
        "broadcast_deliveries",
        sa.Column("broadcast_id", sa.BigInteger(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(length=20), server_default="pending", nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("status IN ('pending', 'sent', 'unavailable', 'failed')", name="broadcast_deliveries_status_check"),
        sa.ForeignKeyConstraint(["broadcast_id"], ["broadcasts.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("broadcast_id", "user_id"),
    )
    op.create_index("broadcast_deliveries_pending", "broadcast_deliveries", ["broadcast_id", "status", "user_id"])


def downgrade() -> None:
    op.drop_table("broadcast_deliveries")
    op.drop_table("broadcasts")
