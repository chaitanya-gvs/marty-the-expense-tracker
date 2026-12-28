"""add slug, parser_key and statement_match to accounts

Revision ID: p1q2r3s4t5u6
Revises: o0p1q2r3s4t5
Create Date: 2026-12-28

``slug`` is backfilled to the prefix already used in statement filenames, and
``parser_key`` to the parser the account's nickname was selecting.

Statement passwords are not encrypted here: the application does that at
startup, where the key lives. Before downgrading to run older code, run
scripts/decrypt_statement_passwords.py.
"""
from alembic import op
import sqlalchemy as sa

from src.services.accounts.keys import make_slug, parser_key_for_existing

revision = "p1q2r3s4t5u6"
down_revision = "o0p1q2r3s4t5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("accounts", sa.Column("slug", sa.String(), nullable=True))
    op.add_column("accounts", sa.Column("parser_key", sa.String(), nullable=True))
    op.add_column("accounts", sa.Column("statement_match", sa.String(), nullable=True))

    connection = op.get_bind()
    # Active accounts first, so a closed account never takes a live one's slug.
    accounts = connection.execute(sa.text("""
        SELECT id, nickname, bank_name FROM accounts
        ORDER BY is_active DESC NULLS LAST, created_at, id
    """)).fetchall()
    taken: set[str] = set()
    for account_id, nickname, bank_name in accounts:
        slug = make_slug(nickname or bank_name, taken)
        taken.add(slug)
        connection.execute(
            sa.text("UPDATE accounts SET slug = :slug, parser_key = :parser_key WHERE id = :id"),
            {"slug": slug, "parser_key": parser_key_for_existing(nickname or ""), "id": account_id},
        )

    op.alter_column("accounts", "slug", nullable=False)
    op.create_unique_constraint("uq_accounts_slug", "accounts", ["slug"])


def downgrade() -> None:
    op.drop_constraint("uq_accounts_slug", "accounts", type_="unique")
    op.drop_column("accounts", "statement_match")
    op.drop_column("accounts", "parser_key")
    op.drop_column("accounts", "slug")
