"""add gmail app password connections

Revision ID: t5u6v7w8x9y0
Revises: s4t5u6v7w8x9
Create Date: 2026-12-29

A Gmail slot is connected either by Google sign-in (a refresh token) or by an
app password. Downgrading forgets the app password connections.
"""
from alembic import op
import sqlalchemy as sa

revision = "t5u6v7w8x9y0"
down_revision = "s4t5u6v7w8x9"
branch_labels = None
depends_on = None

TABLE = "gmail_connections"
CHECK = "chk_gmail_connection_secret"


def upgrade() -> None:
    op.execute(f"ALTER TABLE {TABLE} ADD COLUMN IF NOT EXISTS method VARCHAR NOT NULL DEFAULT 'oauth'")
    op.execute(f"ALTER TABLE {TABLE} ADD COLUMN IF NOT EXISTS app_password TEXT")
    op.alter_column(TABLE, "refresh_token", existing_type=sa.Text(), nullable=True)
    op.execute(f"ALTER TABLE {TABLE} DROP CONSTRAINT IF EXISTS {CHECK}")
    op.create_check_constraint(
        CHECK, TABLE,
        "(method = 'oauth' AND refresh_token IS NOT NULL AND app_password IS NULL) OR "
        "(method = 'app_password' AND app_password IS NOT NULL AND refresh_token IS NULL)",
    )


def downgrade() -> None:
    op.execute(f"ALTER TABLE {TABLE} DROP CONSTRAINT IF EXISTS {CHECK}")
    op.execute(f"DELETE FROM {TABLE} WHERE method = 'app_password'")
    op.alter_column(TABLE, "refresh_token", existing_type=sa.Text(), nullable=False)
    op.drop_column(TABLE, "app_password")
    op.drop_column(TABLE, "method")
