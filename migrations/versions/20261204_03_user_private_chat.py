"""Track whether a user has interacted with the bot in a private chat.

Revision ID: 20261204_03
Revises: 20261001_02
"""

import sqlalchemy as sa
from alembic import op

revision = "20261204_03"
down_revision = "20261001_02"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("has_private_chat", sa.Boolean(), server_default="false", nullable=False))
    op.execute("UPDATE users SET has_private_chat = true WHERE telegram_id IN (SELECT DISTINCT user_id FROM appeals)")


def downgrade() -> None:
    op.drop_column("users", "has_private_chat")
