"""
A group row follows its members, and only when a member changes.

The database tests need the scratch Postgres, see conftest.scratch_db.
Run from backend/ with: poetry run pytest tests/test_group_totals.py -v

All figures are made up.
"""
from datetime import date
from decimal import Decimal
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import insert, text

from src.apis.routes import transaction_read_routes
from src.apis.routes.settlement_routes import _calculate_settlements
from src.apis.routes.transaction_write_routes import update_transaction
from src.apis.schemas.transactions import TransactionUpdate
from src.services.database_manager.connection import get_session_factory
from src.services.database_manager.models.transaction import Transaction
from src.services.database_manager.operations import TransactionOperations
from src.services.grouping import totals
from src.services.grouping.totals import recalculate_group

EQUAL = {"mode": "equal", "include_me": True, "entries": [{"participant": "me"}, {"participant": "Asha"}]}
CUSTOM = {
    "mode": "custom",
    "include_me": True,
    "entries": [{"participant": "me", "amount": 70}, {"participant": "Asha", "amount": 30}],
}


def _row(amount="100", direction="debit", **overrides):
    return {
        "id": uuid4(), "group_id": None, "transaction_date": date.today(), "description": "made up",
        "amount": Decimal(amount), "direction": direction, "transaction_type": "purchase",
        "account": "Test Account", "is_split": False, "is_grouped_expense": False, "is_shared": False,
        "split_share_amount": None, "split_breakdown": None, "reference_number": None, "is_deleted": False,
    } | overrides


async def _insert(*rows):
    async with get_session_factory()() as session:
        await session.execute(insert(Transaction).values(list(rows)))
        await session.commit()


async def _group(*members, amount=None, **head):
    """A group of `members` with a group row of `amount` (the members' debits by default)."""
    group_id = uuid4()
    for member in members:
        member["group_id"] = group_id
    total = amount or str(sum(member["amount"] for member in members))
    head_row = _row(total, group_id=group_id, is_grouped_expense=True, **head)
    await _insert(head_row, *members)
    return str(group_id), str(head_row["id"])


async def _read(transaction_id):
    async with get_session_factory()() as session:
        result = await session.execute(
            text("SELECT *, xmin::text AS version FROM transactions WHERE id = :id"), {"id": transaction_id}
        )
        return result.one()


async def _total(transaction_id):
    row = await _read(transaction_id)
    return row.amount, row.direction


async def test_adding_member_updates_total(scratch_db):
    group_id, head = await _group(_row("100"))
    existing = _row("50")
    await _insert(existing)

    await TransactionOperations.update_transaction(str(existing["id"]), group_id=group_id)
    assert await _total(head) == (150, "debit")

    await TransactionOperations.create_transaction(
        date.today(), Decimal("200"), "credit", "purchase", "Test Account", "", "made up", group_id=group_id
    )
    assert await _total(head) == (50, "credit")


async def test_removing_member_updates_old_group(scratch_db):
    member = _row("40")
    _, head = await _group(_row("100"), member)

    await TransactionOperations.update_transaction(str(member["id"]), group_id=None)

    assert await _total(head) == (100, "debit")


async def test_moving_member_between_groups_updates_both(scratch_db):
    member = _row("40")
    _, old_head = await _group(_row("100"), member)
    new_group, new_head = await _group(_row("10"))

    await TransactionOperations.update_transaction(str(member["id"]), group_id=new_group)

    assert await _total(old_head) == (100, "debit")
    assert await _total(new_head) == (50, "debit")


async def test_deleting_member_updates_total(scratch_db):
    first, second = _row("40"), _row("25")
    _, head = await _group(_row("100"), first, second)

    await TransactionOperations.delete_transaction(str(first["id"]))
    assert await _total(head) == (125, "debit")

    # the bulk delete goes through update_transaction instead
    await TransactionOperations.update_transaction(str(second["id"]), is_deleted=True)
    assert await _total(head) == (100, "debit")


async def test_sharing_member_uses_share(scratch_db):
    member = _row("100")
    _, head = await _group(_row("20"), member)

    await TransactionOperations.update_transaction(
        str(member["id"]), is_shared=True, split_share_amount=Decimal("0"), split_breakdown=EQUAL
    )

    assert await _total(head) == (20, "debit")


async def test_splitwise_soft_delete_updates_total(scratch_db):
    _, head = await _group(_row("100"), _row("40", account="splitwise", reference_number="123"))

    assert await TransactionOperations.soft_delete_splitwise_by_expense_ids([123]) == 1

    assert await _total(head) == (100, "debit")


async def test_splitwise_update_updates_total(scratch_db):
    _, head = await _group(_row("100"), _row("40", account="splitwise", reference_number="123"))
    incoming = {
        "transaction_date": date.today().isoformat(), "amount": 55, "transaction_type": "debit",
        "account": "splitwise", "description": "made up", "reference_number": "123",
    }

    await TransactionOperations.bulk_insert_transactions([incoming], upsert_splitwise=True)

    assert await _total(head) == (155, "debit")


async def test_equal_shared_group_row_share_follows_total(scratch_db):
    member = _row("40")
    _, head = await _group(
        _row("100"), member, is_shared=True, split_breakdown=EQUAL, split_share_amount=Decimal("70")
    )

    await TransactionOperations.delete_transaction(str(member["id"]))

    row = await _read(head)
    assert (row.amount, row.split_share_amount) == (100, 50)


async def test_custom_shared_group_row_keeps_shares_when_total_changes(scratch_db):
    member = _row("40")
    _, head = await _group(
        _row("60"), member, is_shared=True, split_breakdown=CUSTOM, split_share_amount=Decimal("70")
    )

    await TransactionOperations.update_transaction(str(member["id"]), amount=Decimal("90"))

    row = await _read(head)
    assert (row.amount, row.split_share_amount, row.split_breakdown) == (150, 70, CUSTOM)


async def test_shared_group_row_uses_full_member_amounts(scratch_db):
    # Only old data has both shared; the group row's own split then gives the user's share
    shared = _row("100", is_shared=True, split_share_amount=Decimal("50"))
    group_id, head = await _group(shared, amount="1", is_shared=True)

    await recalculate_group(group_id)
    assert await _total(head) == (100, "debit")

    # which is how such a group is repaired
    await TransactionOperations.update_transaction(head, is_shared=False)
    assert await _total(head) == (50, "debit")


async def test_every_group_row_of_a_group_is_updated(scratch_db):
    member = _row("40")
    group_id, first = await _group(_row("100"), member)
    second = _row("1", group_id=member["group_id"], is_grouped_expense=True)
    await _insert(second)

    await TransactionOperations.delete_transaction(str(member["id"]))

    rows = [await _read(row_id) for row_id in sorted([first, str(second["id"])])]
    assert [(row.amount, row.split_share_amount) for row in rows] == [(100, None), (0, 0)]


async def _two_group_rows(*members, **head):
    """An older kind of group: two live group rows, both still at 0. Returns them lowest id first."""
    group_id = uuid4()
    for member in members:
        member["group_id"] = group_id
    heads = [_row("0", direction, group_id=group_id, is_grouped_expense=True, **head) for direction in ("debit", "credit")]
    await _insert(*heads, *members)
    return str(group_id), sorted(str(row["id"]) for row in heads)


async def _spending(group_id):
    async with get_session_factory()() as session:
        result = await session.execute(
            text(
                "SELECT SUM(COALESCE(split_share_amount, amount)) FROM transactions"
                " WHERE group_id = :id AND is_grouped_expense AND NOT is_deleted"
            ),
            {"id": group_id},
        )
        return result.scalar_one()


async def test_group_with_two_group_rows_is_counted_once(scratch_db):
    group_id, _ = await _two_group_rows(_row("100"), _row("30", "credit"))

    await recalculate_group(group_id)

    assert await _spending(group_id) == 70


async def test_deleting_one_group_row_moves_the_total_to_the_other(scratch_db):
    group_id, (first, second) = await _two_group_rows(_row("100"))
    await recalculate_group(group_id)

    assert await TransactionOperations.delete_transaction(first)

    assert await _total(second) == (100, "debit")
    assert await _spending(group_id) == 100


async def test_unchanged_total_is_not_written(scratch_db):
    group_id, head = await _group(_row("100"))
    before = (await _read(head)).version

    await recalculate_group(group_id)

    assert (await _read(head)).version == before


async def test_hand_edited_group_row_kept_when_member_description_changes(scratch_db):
    member = _row("100")
    _, head = await _group(member, amount="80")

    await TransactionOperations.update_transaction(str(member["id"]), description="renamed")
    # saving the same value again is not a change either
    await TransactionOperations.update_transaction(str(member["id"]), amount=Decimal("100"), direction="debit")
    assert await _total(head) == (80, "debit")

    # nor is editing the group row itself
    await TransactionOperations.update_transaction(head, amount=Decimal("75"), direction="credit")
    assert await _total(head) == (75, "credit")


def test_credit_group_row_is_not_a_repayment():
    transaction = {
        "direction": "credit", "amount": 100.0, "account": "Test Account", "paid_by": "me",
        "split_breakdown": EQUAL, "is_refund": False, "is_grouped_expense": True,
    }

    assert _calculate_settlements([transaction]).settlements == []
    assert _calculate_settlements([transaction | {"is_grouped_expense": False}]).settlements != []


async def test_failed_recalculation_does_not_fail_the_saved_change(scratch_db, monkeypatch):
    member = _row("100")
    group_id, head = await _group(member)

    async def fail(*args, **kwargs):
        raise RuntimeError("made up failure")

    monkeypatch.setattr(totals, "recalculate_group", fail)

    await update_transaction(str(member["id"]), TransactionUpdate(amount=Decimal("90")))
    assert (await _read(str(member["id"]))).amount == 90

    created = await TransactionOperations.create_transaction(
        date.today(), Decimal("5"), "debit", "purchase", "Test Account", "", "made up", group_id=group_id
    )
    assert (await _read(created)).amount == 5

    assert await TransactionOperations.delete_transaction(created)
    assert await _total(head) == (100, "debit")


async def test_sharing_the_group_row_keeps_a_hand_typed_total(scratch_db):
    _, head = await _group(_row("100"), amount="80")

    await TransactionOperations.update_transaction(head, is_shared=True, split_breakdown=EQUAL)
    assert await _total(head) == (80, "debit")

    await TransactionOperations.update_transaction(head, is_shared=False)
    assert await _total(head) == (80, "debit")


async def test_last_member_leaving_empties_the_group_row(scratch_db):
    member = _row("100")
    _, head = await _group(member, is_shared=True, split_breakdown=EQUAL, split_share_amount=Decimal("50"))

    await TransactionOperations.update_transaction(str(member["id"]), group_id=None)

    row = await _read(head)
    assert (row.amount, row.direction, row.split_share_amount) == (0, "credit", 0)


async def test_deleting_the_last_member_empties_the_group_row(scratch_db):
    member = _row("100")
    _, head = await _group(member, is_shared=True, split_breakdown=CUSTOM, split_share_amount=Decimal("70"))

    await TransactionOperations.delete_transaction(str(member["id"]))

    row = await _read(head)
    assert (row.amount, row.direction, row.split_share_amount, row.split_breakdown) == (0, "credit", 0, CUSTOM)

    # the share comes back from the entries once the group has a member again
    await TransactionOperations.create_transaction(
        date.today(), Decimal("100"), "debit", "purchase", "Test Account", "", "made up", group_id=str(row.group_id)
    )
    assert (await _read(head)).split_share_amount == 70


async def test_list_totals_count_a_zero_share_as_zero(monkeypatch):
    rows = [
        _row("100", split_share_amount=Decimal("0")),
        _row("40", "credit", split_share_amount=Decimal("0")),
        _row("7"),
    ]

    async def all_rows(**kwargs):
        return [row | {"id": str(row["id"])} for row in rows]

    monkeypatch.setattr(TransactionOperations, "get_all_transactions", all_rows)
    app = FastAPI()
    app.include_router(transaction_read_routes.router)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        pagination = (await client.get("/transactions")).json()["pagination"]

    assert (pagination["total_debits"], pagination["total_credits"]) == (7, 0)
