"""add split_id and group_id

Revision ID: t5u6v7w8x9y0
Revises: s4t5u6v7w8x9
Create Date: 2026-12-31

transaction_group_id held both the pieces of a split and groups of separate rows.
Each value is copied to split_id or group_id, so a row can have both. The old
column keeps its values, to check the copy against; a later release drops it.
"""
import logging

from alembic import op
import sqlalchemy as sa

revision = "t5u6v7w8x9y0"
down_revision = "s4t5u6v7w8x9"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")

# (gid, kind) for each transaction_group_id, decided from its live rows, or from
# all rows if none are live. Also used by scripts/group_migration_report.py.
CLASSIFY_SQL = """
WITH base AS (SELECT * FROM transactions WHERE transaction_group_id IS NOT NULL),
live AS (SELECT transaction_group_id AS gid, bool_or(NOT is_deleted) AS has_live FROM base GROUP BY 1),
r AS (SELECT b.* FROM base b JOIN live l ON l.gid = b.transaction_group_id
      WHERE NOT b.is_deleted OR NOT l.has_live),
s AS (SELECT transaction_group_id AS gid,
             count(*) FILTER (WHERE is_split) AS pieces,
             count(*) FILTER (WHERE NOT COALESCE(is_split, false)) AS others,
             bool_or(COALESCE(is_grouped_expense, false)) AS has_group_row,
             count(DISTINCT (account, direction)) FILTER (WHERE is_split) AS piece_kinds,
             sum(amount) FILTER (WHERE is_split) AS piece_total,
             max(account) FILTER (WHERE is_split) AS piece_account,
             max(direction) FILTER (WHERE is_split) AS piece_direction
      FROM r GROUP BY 1)
SELECT s.gid, CASE
  WHEN s.pieces = 0 THEN 'group'
  WHEN NOT s.has_group_row AND s.piece_kinds = 1 AND (s.others = 0 OR (s.others = 1 AND EXISTS (
         SELECT 1 FROM r o WHERE o.transaction_group_id = s.gid AND NOT COALESCE(o.is_split, false)
           AND o.account = s.piece_account AND o.direction = s.piece_direction
           AND (abs(o.amount - s.piece_total) <= 0.01
                OR abs(o.split_share_amount - s.piece_total) <= 0.01)))) THEN 'split'
  ELSE 'unclear' END AS kind
FROM s
"""


def upgrade() -> None:
    # IF NOT EXISTS: a database created from the models already has these.
    op.execute("ALTER TABLE transactions ADD COLUMN IF NOT EXISTS split_id uuid")
    op.execute("ALTER TABLE transactions ADD COLUMN IF NOT EXISTS group_id uuid")
    op.execute("ALTER TABLE categories ADD COLUMN IF NOT EXISTS is_refund boolean NOT NULL DEFAULT false")
    op.execute("CREATE INDEX IF NOT EXISTS idx_transactions_split_id ON transactions (split_id)")
    op.execute("CREATE INDEX IF NOT EXISTS idx_transactions_group_id ON transactions (group_id)")

    bind = op.get_bind()
    if any(column["name"] == "transaction_group_id" for column in sa.inspect(bind).get_columns("transactions")):
        counts = dict(bind.execute(sa.text(f"SELECT kind, count(*) FROM ({CLASSIFY_SQL}) k GROUP BY kind")).all())
        logger.info(
            "transaction_group_id values: %s split, %s group, %s unclear (copied to group_id)",
            counts.get("split", 0), counts.get("group", 0), counts.get("unclear", 0),
        )
        op.execute(f"""
            UPDATE transactions t
            SET split_id = CASE WHEN k.kind = 'split' THEN t.transaction_group_id END,
                group_id = CASE WHEN k.kind <> 'split' THEN t.transaction_group_id END
            FROM ({CLASSIFY_SQL}) k
            WHERE t.transaction_group_id = k.gid
        """)

    op.execute(
        "UPDATE categories SET is_refund = true"
        " WHERE name ILIKE 'refund%' AND transaction_type IS DISTINCT FROM 'debit'"
    )


def downgrade() -> None:
    # Grouping and splitting done since the upgrade is lost: the old column is no longer written.
    op.execute("DROP INDEX IF EXISTS idx_transactions_group_id")
    op.execute("DROP INDEX IF EXISTS idx_transactions_split_id")
    op.execute("ALTER TABLE categories DROP COLUMN IF EXISTS is_refund")
    op.execute("ALTER TABLE transactions DROP COLUMN IF EXISTS group_id")
    op.execute("ALTER TABLE transactions DROP COLUMN IF EXISTS split_id")
