"""
What is listed, what is counted, and what a group adds up to.

A split (split_id) holds the pieces of one row; a group (group_id) holds separate
rows. A row can be in both. The group row (is_grouped_expense) stands for a group.

The *_sql functions return a bare boolean expression about the row `alias`, for a
WHERE clause. They say nothing about that row being deleted; callers filter that.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Iterable, Mapping

from sqlalchemy import text

GROUP_A_PART_INSTEAD = "This is split; group one of its parts instead"


def split_original_sql(alias: str) -> str:
    """The row has been split: its live pieces stand in for it."""
    return (
        f"({alias}.split_id IS NOT NULL AND {alias}.is_split IS NOT TRUE"
        f" AND EXISTS (SELECT 1 FROM transactions piece WHERE piece.split_id = {alias}.split_id"
        " AND piece.is_split AND NOT piece.is_deleted))"
    )


def visibility_sql(alias: str) -> str:
    """Listed: split originals are hidden, and so are rows that have a group row standing for them."""
    return (
        f"(NOT {split_original_sql(alias)}"
        f" AND ({alias}.group_id IS NULL OR {alias}.is_grouped_expense IS TRUE"
        f" OR NOT EXISTS (SELECT 1 FROM transactions head WHERE head.group_id = {alias}.group_id"
        " AND head.is_grouped_expense AND NOT head.is_deleted)))"
    )


def spending_sql(alias: str) -> str:
    """Counted in totals: a group counts through its group row only, so one without it is not counted."""
    return (
        f"(NOT {split_original_sql(alias)}"
        f" AND ({alias}.group_id IS NULL OR {alias}.is_grouped_expense IS TRUE))"
    )


def signed_amount(row: Mapping) -> Decimal:
    """What the row adds to a group: debits are negative, shared rows count the user's share."""
    share = row.get("split_share_amount")
    amount = share if row.get("is_shared") and share is not None else row["amount"]
    amount = Decimal(str(amount))
    return -amount if row["direction"] == "debit" else amount


def group_net(members: Iterable[Mapping]) -> tuple[Decimal, str]:
    """(amount, direction) of a group row; a net of zero is a credit."""
    net = sum((signed_amount(member) for member in members), Decimal("0"))
    return abs(net), "debit" if net < 0 else "credit"


def split_refusal(row: Mapping) -> str | None:
    """Why the row cannot be split, or None if it can."""
    if row.get("is_grouped_expense"):
        return "A group row cannot be split"
    if row.get("group_id"):
        return "Ungroup this first"
    if row.get("is_shared"):
        return "Unshare this first"
    return None


async def is_split_original(transaction: Mapping) -> bool:
    """Its live pieces stand in for it, so acting on it as well would count the amount twice."""
    if not transaction.get('split_id') or transaction.get('is_split'):
        return False
    # Imported here: the database package imports this module for its queries
    from src.services.database_manager.connection import get_session_factory

    async with get_session_factory()() as session:
        result = await session.execute(
            text(f"SELECT 1 FROM transactions t WHERE t.id = :id AND {split_original_sql('t')}"),
            {"id": str(transaction['id'])},
        )
        return result.first() is not None


async def sharing_refusal(transaction_id: str, updates: Mapping) -> str | None:
    """
    Why an edit of one row is refused, or None if it can go ahead.

    Judged by the row as it would be afterwards. Only becoming shared, or joining a
    group, can be refused: unsharing and ungrouping always go through, so a group
    that is already shared twice can be repaired.
    """
    if not updates.get("is_shared") and not updates.get("group_id"):
        return None
    from src.services.database_manager.connection import get_session_factory

    async with get_session_factory()() as session:
        result = await session.execute(
            text(
                "SELECT id, split_id, is_split, group_id, is_grouped_expense, is_shared, direction"
                " FROM transactions WHERE id = :id"
            ),
            {"id": transaction_id},
        )
        row = result.mappings().first()
        if not row:
            return None
        if updates.get("group_id") and await is_split_original(row):
            return GROUP_A_PART_INSTEAD

        after = {**row, **updates}
        if not after["is_shared"]:
            return None
        becomes_shared = not row["is_shared"]
        joins = bool(after["group_id"]) and str(after["group_id"]).lower() != str(row["group_id"]).lower()
        if not (becomes_shared or joins):
            return None

        is_group_row = bool(row["is_grouped_expense"])  # edits never write this column
        if is_group_row and after["direction"] == "credit":
            return "A group row whose total is money in cannot be shared"
        if not after["group_id"]:
            return None

        # A group row clashes with any shared member, a member with any shared group row
        result = await session.execute(
            text(
                "SELECT 1 FROM transactions WHERE group_id = :group_id AND id != :id"
                " AND is_shared AND NOT is_deleted AND COALESCE(is_grouped_expense, false) != :is_group_row"
            ),
            {"group_id": str(after["group_id"]), "id": transaction_id, "is_group_row": is_group_row},
        )
        if not result.first():
            return None
        if is_group_row:
            return "A group row can be shared only if none of its rows are shared"
        return "This row's group is already shared"
