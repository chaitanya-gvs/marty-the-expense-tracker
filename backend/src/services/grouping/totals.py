"""
Keeping a group row's amount and direction equal to what its members add up to.

Only a change to a member calls this: a total someone typed over by hand stays
until then, and existing groups are never swept.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Iterable, Mapping

from sqlalchemy import text

from src.services.grouping.rules import group_net, signed_amount, split_original_sql
from src.utils.logger import get_logger

logger = get_logger(__name__)

# The columns groups_changed_by needs, for a SELECT or RETURNING before and after a write
CHANGE_COLUMNS = "group_id, is_grouped_expense, is_deleted, amount, direction, is_shared, split_share_amount"


def _contribution(row: Mapping) -> tuple | None:
    """What a member puts into its group: the full amount (shared group row) and the user's (unshared)."""
    if row["is_deleted"] or not row["group_id"]:
        return None
    return str(row["group_id"]), signed_amount({**row, "is_shared": False}), signed_amount(row)


def groups_changed_by(before: Mapping, after: Mapping) -> set[str]:
    """
    The groups to recalculate after one row went from `before` to `after`.

    The group row's own amount and direction are hand edits, not changes to a
    member. Its sharing does count: that decides which member amounts are added.
    """
    if before["is_grouped_expense"]:
        changed = (
            bool(before["is_shared"]) != bool(after["is_shared"])
            or before["group_id"] != after["group_id"]
            or before["is_deleted"] != after["is_deleted"]
        )
    else:
        changed = _contribution(before) != _contribution(after)
    if not changed:
        return set()
    return {str(row["group_id"]) for row in (before, after) if row["group_id"]}


def only_sharing_flipped(before: Mapping, after: Mapping) -> bool:
    """A group row was shared or unshared, and nothing else about it that counts."""
    return bool(
        before["is_grouped_expense"]
        and bool(before["is_shared"]) != bool(after["is_shared"])
        and before["group_id"] == after["group_id"]
        and before["is_deleted"] == after["is_deleted"]
    )


async def recalculate_groups(group_ids: Iterable, only_if_member_shared: bool = False) -> None:
    """
    Recalculate after a change that is already saved. A failure is logged and not
    raised: reporting the change as failed would invite saving it a second time.
    """
    for group_id in {str(group_id) for group_id in group_ids if group_id}:
        try:
            await recalculate_group(group_id, only_if_member_shared)
        except Exception:
            logger.error("Failed to recalculate group_id=%s", group_id, exc_info=True)


async def recalculate_group(group_id: str, only_if_member_shared: bool = False) -> None:
    """
    Set the group's row from its live members; with none left it comes to 0, with
    a share of 0, so nothing is counted twice if they are grouped again. Older
    groups can hold two group rows: the lowest id carries the total and the others
    come to 0. Does nothing without a group row, and writes only what differs.

    only_if_member_shared: without a shared member both rules give the same total,
    so a difference from it was typed by hand and stays.

    Writes with its own SQL, not TransactionOperations, so it cannot recurse.
    """
    # Imported here: the database package imports this module
    from src.services.database_manager.connection import get_session_factory
    from src.utils.transaction_utils import _calculate_split_share_amount

    async with get_session_factory()() as session, session.begin():
        # Locked before the members are read, so of two changes made at once the
        # later recalculation sees both
        result = await session.execute(
            text(
                "SELECT id, amount, direction, is_shared, split_share_amount, split_breakdown FROM transactions"
                " WHERE group_id = :group_id AND is_grouped_expense AND NOT is_deleted ORDER BY id FOR UPDATE"
            ),
            {"group_id": group_id},
        )
        group_rows = result.mappings().all()
        if not group_rows:
            return

        result = await session.execute(
            text(
                "SELECT t.amount, t.direction, t.is_shared, t.split_share_amount FROM transactions t"
                " WHERE t.group_id = :group_id AND t.is_grouped_expense IS NOT TRUE AND NOT t.is_deleted"
                f" AND NOT {split_original_sql('t')}"
            ),
            {"group_id": group_id},
        )
        members = result.mappings().all()
        if only_if_member_shared and not any(member["is_shared"] for member in members):
            return

        full_net = group_net({**member, "is_shared": False} for member in members)
        own_net = group_net(members)

        for position, row in enumerate(group_rows):
            share = row["split_share_amount"]
            if position:
                amount, direction, share = Decimal("0"), row["direction"], Decimal("0")
            else:
                amount, direction = full_net if row["is_shared"] else own_net
                breakdown = row["split_breakdown"]
                if not members:
                    share = Decimal("0")
                elif row["is_shared"] and breakdown:
                    # A custom split is left as entered; the frontend asks for it to be reviewed.
                    # A share of 0 is worked out again: this row may have been emptied before
                    if breakdown.get("mode", "equal") == "equal" or share == 0:
                        new_share = Decimal(str(_calculate_split_share_amount(breakdown, float(amount))))
                        if share is None or abs(new_share - share) > Decimal("0.000001"):
                            share = new_share
                elif share == 0:
                    # Left by an earlier emptying; on an unshared row it would hide the amount
                    share = None

            if (amount, direction, share) == (row["amount"], row["direction"], row["split_share_amount"]):
                continue
            # updated_at is left alone: the Splitwise sync cursor is the newest updated_at
            # of its account's rows, and a group row can be on that account
            await session.execute(
                text(
                    "UPDATE transactions SET amount = :amount, direction = :direction,"
                    " split_share_amount = :share WHERE id = :id"
                ),
                {"amount": amount, "direction": direction, "share": share, "id": row["id"]},
            )
