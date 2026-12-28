"""add slug, parser_key and statement_match to accounts

Revision ID: p1q2r3s4t5u6
Revises: o0p1q2r3s4t5
Create Date: 2026-12-28

``slug`` is backfilled to the prefix already used in statement filenames, and
``parser_key`` to the parser the account's nickname was selecting, or else its
alert sender. The sender is not used for a parser another active account already
has by name: that account is a different product on the same sender.

Statement passwords are not encrypted here: the application does that at
startup, where the key lives. Before downgrading to run older code, run
scripts/decrypt_statement_passwords.py.
"""
import logging

from alembic import op
import sqlalchemy as sa

from src.services.accounts.keys import (
    make_slug,
    parser_key_for_alert_sender,
    parser_key_for_existing,
)

logger = logging.getLogger("alembic.runtime.migration")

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
        SELECT id, nickname, bank_name, account_type, alert_sender, is_active FROM accounts
        ORDER BY is_active DESC NULLS LAST, created_at, id
    """)).fetchall()
    named = {a.id: parser_key_for_existing(a.nickname or "") for a in accounts}
    claimed = {named[a.id] for a in accounts if a.is_active}
    taken: set[str] = set()
    for account in accounts:
        slug = make_slug(account.nickname or account.bank_name, taken)
        taken.add(slug)
        parser_key = named[account.id]
        if parser_key is None and account.alert_sender:
            parser_key = parser_key_for_alert_sender(account.alert_sender, account.account_type)
            if parser_key in claimed:
                parser_key = None
            if parser_key:
                logger.info("Account %s: parser %s, from its alert sender", slug, parser_key)
            elif account.is_active:
                logger.warning(
                    "Account %s has alerts but no parser; choose one under Settings", slug
                )
        connection.execute(
            sa.text("UPDATE accounts SET slug = :slug, parser_key = :parser_key WHERE id = :id"),
            {"slug": slug, "parser_key": parser_key, "id": account.id},
        )

    op.alter_column("accounts", "slug", nullable=False)
    op.create_unique_constraint("uq_accounts_slug", "accounts", ["slug"])


def downgrade() -> None:
    op.drop_constraint("uq_accounts_slug", "accounts", type_="unique")
    op.drop_column("accounts", "statement_match")
    op.drop_column("accounts", "parser_key")
    op.drop_column("accounts", "slug")
