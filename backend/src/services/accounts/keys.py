"""
Stable identifiers for accounts.

``slug`` names an account in filenames and processing-log rows and never
changes. ``parser_key`` says which built-in parser handles it, or None.

Imported by the Alembic backfill, so it must stay free of database imports.
"""
from __future__ import annotations

import re

from src.utils.filename_utils import nickname_to_schema_key

PARSER_KEYS = frozenset({
    "amazon_pay_icici",
    "axis_atlas",
    "axis_bank_savings",
    "cashback_sbi",
    "sbi_savings",
    "swiggy_hdfc",
    "yes_bank_savings",
})

# Banks whose alert emails can also be parsed.
ALERT_PARSER_KEYS = PARSER_KEYS - {"sbi_savings"}

# Nickname keys that name a parser under another key.
_PARSER_ALIASES = {"sbi": "sbi_savings"}


# The alert senders that selected exactly one parser before parser keys existed,
# with the account type that parser's statement schema is written for.
# alerts@axis.bank.in is left out: a card and a savings account share it.
_SENDER_PARSERS = {
    "onlinesbicard@sbicard.com": ("cashback_sbi", "credit_card"),
    "alerts@hdfcbank.bank.in": ("swiggy_hdfc", "credit_card"),
    "credit_cards@icicibank.com": ("amazon_pay_icici", "credit_card"),
    "credit_cards@icici.bank.in": ("amazon_pay_icici", "credit_card"),
    "alerts@yes.bank.in": ("yes_bank_savings", "savings"),
}


def _base_slug(nickname: str) -> str:
    """
    The filename prefix for a nickname, reduced to ``a-z 0-9 _ -``.

    Must agree with nickname_to_schema_key for ordinary names, or existing
    files and log rows are orphaned.
    """
    key = re.sub(r"[^a-z0-9-]+", "_", nickname_to_schema_key(nickname))
    return re.sub(r"_+", "_", key).strip("_")


def make_slug(nickname: str, taken: set[str]) -> str:
    """A slug for ``nickname`` that is not in ``taken``."""
    base = _base_slug(nickname) or "account"
    slug, number = base, 2
    while slug in taken:
        slug = f"{base}_{number}"
        number += 1
    return slug


def parser_key_for_existing(nickname: str) -> str | None:
    """The parser an account created before parser keys existed was using."""
    key = _base_slug(nickname.strip())
    key = _PARSER_ALIASES.get(key, key)
    return key if key in PARSER_KEYS else None


def parser_key_for_alert_sender(alert_sender: str | None, account_type: str) -> str | None:
    """
    The parser an account's alerts were getting from their sender.

    As before, only the first of a comma-separated list decides. None if the
    parser is for another type of account, since it would misread statements.
    """
    senders = [s.strip().lower() for s in (alert_sender or "").split(",") if s.strip()]
    key, parser_account_type = _SENDER_PARSERS.get(senders[0] if senders else "", (None, None))
    return key if parser_account_type == account_type else None
