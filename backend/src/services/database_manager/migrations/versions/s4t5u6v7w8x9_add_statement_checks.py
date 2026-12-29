"""add statement checks

Revision ID: s4t5u6v7w8x9
Revises: r3s4t5u6v7w8
Create Date: 2026-12-28

What extracted a statement, how its rows compared with the printed totals, and
the "held" status for one that did not add up.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "s4t5u6v7w8x9"
down_revision = "r3s4t5u6v7w8"
branch_labels = None
depends_on = None

TABLE = "statement_processing_log"
CHECK = "chk_statement_status"
# A database that init_db.py created from the previous version's models never had it.
DROP_CHECK = f"ALTER TABLE {TABLE} DROP CONSTRAINT IF EXISTS {CHECK}"


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("extraction_provider", sa.Text(), nullable=True))
    op.add_column(TABLE, sa.Column("extraction_model", sa.Text(), nullable=True))
    op.add_column(TABLE, sa.Column("extraction_cost", sa.Numeric(), nullable=True))
    op.add_column(TABLE, sa.Column("reconciliation", JSONB(), nullable=True))
    op.add_column(TABLE, sa.Column("held_csv_path", sa.Text(), nullable=True))
    op.execute(DROP_CHECK)
    op.create_check_constraint(
        CHECK, TABLE,
        "status IN ('downloaded', 'pdf_unlocked', 'pdf_stored', 'held', 'csv_extracted', 'csv_stored', 'db_inserted')",
    )


def downgrade() -> None:
    # The older code has no held status: it extracts such a statement again.
    op.execute(f"UPDATE {TABLE} SET status = 'pdf_stored' WHERE status = 'held'")
    op.execute(DROP_CHECK)
    op.create_check_constraint(
        CHECK, TABLE,
        "status IN ('downloaded', 'pdf_unlocked', 'pdf_stored', 'csv_extracted', 'csv_stored', 'db_inserted')",
    )
    for column in ("held_csv_path", "reconciliation", "extraction_cost", "extraction_model", "extraction_provider"):
        op.drop_column(TABLE, column)
