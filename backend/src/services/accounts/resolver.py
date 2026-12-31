"""Which account a statement email belongs to."""
from __future__ import annotations

from typing import Optional


class NoAccountError(Exception):
    """No active account lists the sender."""


class AmbiguousAccountError(Exception):
    """Several accounts share the sender and statement_match picks none or many."""


def accounts_for_sender(accounts: list[dict], sender: str) -> list[dict]:
    """
    Active accounts listing ``sender`` in their comma-separated statement_sender.

    Addresses are compared whole: "statements@x.in" is not "cc.statements@x.in".
    """
    wanted = sender.strip().lower()
    if not wanted:
        # Accounts without statements (cash) have an empty sender; it is no address to match.
        return []
    return [
        account for account in accounts
        if account.get("is_active", True)
        and wanted in [s.strip().lower() for s in (account.get("statement_sender") or "").split(",")]
    ]


def resolve_statement_account(accounts: list[dict], sender: str, subject: str, filename: str) -> dict:
    """
    The one account a statement email is for.

    A sender with a single account needs no further evidence. Otherwise exactly
    one account's statement_match must appear in the subject or attachment name.
    """
    candidates = accounts_for_sender(accounts, sender)
    if not candidates:
        raise NoAccountError(f"No account has statement sender {sender}")
    if len(candidates) == 1:
        return candidates[0]

    haystacks = (subject.lower(), filename.lower())

    def matches(match: Optional[str]) -> bool:
        needle = (match or "").strip().lower()
        return bool(needle) and any(needle in haystack for haystack in haystacks)

    matched = [a for a in candidates if matches(a.get("statement_match"))]
    if len(matched) == 1:
        return matched[0]

    names = ", ".join(str(a.get("nickname") or a.get("slug")) for a in matched or candidates)
    raise AmbiguousAccountError(
        f"Cannot tell which of {names} '{subject}' ({filename}) from {sender} belongs to; "
        "set statement_match on these accounts"
    )
