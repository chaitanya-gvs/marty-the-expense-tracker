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
    key = _base_slug(nickname)
    key = _PARSER_ALIASES.get(key, key)
    return key if key in PARSER_KEYS else None
