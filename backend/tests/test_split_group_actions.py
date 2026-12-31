"""
Splitting, grouping and undoing either: what each action allows and leaves behind.

The database tests need the scratch Postgres, see conftest.scratch_db.
Run from backend/ with: poetry run pytest tests/test_split_group_actions.py -v

All figures are made up.
"""
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import insert, text

from src.apis.routes.transaction_split_routes import (
    group_expense,
    group_transfer,
    split_transaction,
    ungroup_expense,
    ungroup_split_transactions,
)
from src.apis.routes.transaction_write_routes import delete_transaction
from src.apis.schemas.transactions import (
    GroupExpenseRequest,
    GroupTransferRequest,
    SplitTransactionPart,
    SplitTransactionRequest,
    UngroupExpenseRequest,
    UngroupSplitRequest,
)
from src.services.database_manager.connection import get_session_factory
from src.services.database_manager.models.transaction import Transaction
from src.services.grouping.rules import spending_sql, split_refusal, visibility_sql


def _row(name, amount="100", direction="debit", **overrides):
    return {
        "id": uuid4(), "split_id": None, "group_id": None, "transaction_date": date.today(),
        "description": name, "user_description": None, "amount": Decimal(amount), "direction": direction,
        "transaction_type": "purchase", "account": "Test Account", "is_split": False,
        "is_grouped_expense": False, "is_shared": False, "split_share_amount": None, "is_deleted": False,
    } | overrides


async def _insert(*rows):
    async with get_session_factory()() as session:
        await session.execute(insert(Transaction).values(list(rows)))
        await session.commit()


async def _split_example(**piece_600):
    """A 1,000 purchase split into pieces of 600 and 400."""
    split_id = uuid4()
    original = _row("original", "1000", split_id=split_id)
    first = _row("first piece", "600", split_id=split_id, is_split=True, **piece_600)
    second = _row("second piece", "400", split_id=split_id, is_split=True)
    await _insert(original, first, second)
    return str(split_id), str(original["id"]), str(first["id"]), str(second["id"])


async def _stored():
    """Every row by id, soft-deleted ones included."""
    async with get_session_factory()() as session:
        result = await session.execute(text("SELECT * FROM transactions"))
        return {str(row.id): row for row in result}


async def _ids_where(condition: str) -> set:
    async with get_session_factory()() as session:
        result = await session.execute(text(f"SELECT t.id FROM transactions t WHERE NOT t.is_deleted AND {condition}"))
        return {str(row.id) for row in result}


def _split_request(transaction_id, *amounts, **options):
    return SplitTransactionRequest(
        transaction_id=transaction_id,
        parts=[SplitTransactionPart(description=f"part {amount}", amount=Decimal(amount)) for amount in amounts],
        **options,
    )


def test_split_refusal_order():
    everything = {"is_grouped_expense": True, "group_id": uuid4(), "is_shared": True}
    assert split_refusal(everything) == "A group row cannot be split"
    assert split_refusal(everything | {"is_grouped_expense": False}) == "Ungroup this first"
    assert split_refusal({"is_grouped_expense": None, "group_id": None, "is_shared": True}) == "Unshare this first"
    assert split_refusal({"is_grouped_expense": None, "group_id": None, "is_shared": False}) is None


async def _assert_split_refused(row, detail):
    await _insert(row)

    with pytest.raises(HTTPException) as refused:
        await split_transaction(_split_request(str(row["id"]), "60", "40"))

    assert (refused.value.status_code, refused.value.detail) == (400, detail)
    assert list(await _stored()) == [str(row["id"])]


async def test_split_refuses_grouped_row(scratch_db):
    await _assert_split_refused(_row("grouped", group_id=uuid4()), "Ungroup this first")


async def test_split_refuses_shared_row(scratch_db):
    await _assert_split_refused(_row("shared", is_shared=True, split_share_amount=Decimal("100")), "Unshare this first")


async def test_split_refuses_group_row(scratch_db):
    await _assert_split_refused(
        _row("group row", group_id=uuid4(), is_grouped_expense=True), "A group row cannot be split"
    )


async def test_resplitting_a_piece_stays_in_same_split(scratch_db):
    split_id, original, first, second = await _split_example()

    result = (await split_transaction(_split_request(first, "350", "250"))).data

    new_ids = {piece.id for piece in result["transactions"]}
    assert result["split_group_id"] == split_id
    assert [piece.split_id for piece in result["transactions"]] == [split_id, split_id]
    assert (await _stored())[first].is_deleted
    assert await _ids_where(visibility_sql("t")) == new_ids | {second}
    assert await _ids_where(spending_sql("t")) == new_ids | {second}


async def test_split_records_split_id_on_a_deleted_original(scratch_db):
    row = _row("original")
    await _insert(row)

    result = (await split_transaction(_split_request(str(row["id"]), "60", "40", delete_original=True))).data

    stored = (await _stored())[str(row["id"])]
    assert stored.is_deleted
    assert str(stored.split_id) == result["split_group_id"]



async def test_remove_split_restores_a_deleted_original(scratch_db):
    row = _row("original")
    await _insert(row)
    result = (await split_transaction(_split_request(str(row["id"]), "60", "40", delete_original=True))).data

    removed = await ungroup_split_transactions(UngroupSplitRequest(split_id=result["split_group_id"]))

    assert (removed.data.id, removed.message) == (str(row["id"]), "Split removed. Deleted original restored.")
    stored = (await _stored())[str(row["id"])]
    assert (stored.is_deleted, stored.deleted_at, stored.split_id) == (False, None, None)
    assert await _ids_where(visibility_sql("t")) == {str(row["id"])}
    assert await _ids_where(spending_sql("t")) == {str(row["id"])}


async def test_remove_split_refused_without_an_original(scratch_db):
    split_id = uuid4()
    await _insert(*(_row(name, split_id=split_id, is_split=True) for name in ("first piece", "second piece")))
    before = await _stored()

    with pytest.raises(HTTPException) as refused:
        await ungroup_split_transactions(UngroupSplitRequest(split_id=str(split_id)))

    assert (refused.value.status_code, refused.value.detail) == (
        400, "The original was not kept, so this split cannot be removed"
    )
    assert await _stored() == before


@pytest.mark.parametrize("original_deleted", [False, True])
async def test_failed_remove_split_changes_nothing(scratch_db, original_deleted):
    split_id, original, _, _ = await _split_example()
    if original_deleted:
        await delete_transaction(original)
    # Fails the write to the original, after the pieces have been written
    async with get_session_factory()() as session:
        await session.execute(text(
            "CREATE FUNCTION fail_write() RETURNS trigger LANGUAGE plpgsql AS"
            " $$ BEGIN RAISE EXCEPTION 'made up failure'; END $$"
        ))
        await session.execute(text(
            "CREATE TRIGGER fail_original BEFORE UPDATE ON transactions FOR EACH ROW"
            " WHEN (NOT OLD.is_split) EXECUTE FUNCTION fail_write()"
        ))
        await session.commit()
    before = await _stored()

    with pytest.raises(HTTPException) as failed:
        await ungroup_split_transactions(UngroupSplitRequest(split_id=split_id))

    assert failed.value.status_code == 500
    assert await _stored() == before


async def test_grouping_a_piece_keeps_split_id(scratch_db):
    split_id, _, first, second = await _split_example()

    grouped = (await group_expense(GroupExpenseRequest(transaction_ids=[first], description="made up group"))).data
    transferred = (await group_transfer(GroupTransferRequest(transaction_ids=[second]))).data

    member = grouped["grouped_transactions"][0]
    assert (member.split_id, member.group_id) == (split_id, grouped["group_id"])
    assert transferred[0].split_id == split_id
    assert transferred[0].group_id is not None


async def test_group_expense_counts_a_zero_share_as_zero(scratch_db):
    shared = _row("shared", "100", is_shared=True, split_share_amount=Decimal("0"))
    refund = _row("refund", "30", "credit")
    await _insert(shared, refund)

    grouped = (await group_expense(GroupExpenseRequest(
        transaction_ids=[str(shared["id"]), str(refund["id"])], description="made up group"
    ))).data

    collapsed = grouped["collapsed_transaction"]
    assert (collapsed.amount, collapsed.direction, grouped["net_amount"]) == (30, "credit", 30)


async def test_ungroup_clears_only_group_id(scratch_db):
    group_id = uuid4()
    split_id, _, first, _ = await _split_example(group_id=group_id)
    # Old data can hold two live group rows in one group
    heads = [_row(name, group_id=group_id, is_grouped_expense=True) for name in ("group row", "second group row")]
    await _insert(*heads)

    await ungroup_expense(UngroupExpenseRequest(group_id=str(group_id)))

    stored = await _stored()
    assert (str(stored[first].split_id), stored[first].group_id) == (split_id, None)
    assert [stored[str(head["id"])].is_deleted for head in heads] == [True, True]


async def test_remove_split_refused_while_piece_grouped(scratch_db):
    split_id, original, first, second = await _split_example(group_id=uuid4(), user_description="Renamed piece")

    with pytest.raises(HTTPException) as refused:
        await ungroup_split_transactions(UngroupSplitRequest(split_id=split_id))

    assert refused.value.status_code == 400
    assert refused.value.detail == 'Ungroup "Renamed piece" before removing the split'
    stored = await _stored()
    assert [stored[i].is_deleted for i in (original, first, second)] == [False, False, False]


async def test_group_transfer_refuses_group_row(scratch_db):
    plain = _row("plain")
    head = _row("group row", group_id=uuid4(), is_grouped_expense=True)
    await _insert(plain, head)

    with pytest.raises(HTTPException) as refused:
        await group_transfer(GroupTransferRequest(transaction_ids=[str(plain["id"]), str(head["id"])]))

    assert refused.value.status_code == 400
    stored = await _stored()
    assert stored[str(plain["id"])].group_id is None
    assert stored[str(head["id"])].group_id == head["group_id"]


async def test_deleting_one_piece_keeps_original_hidden(scratch_db):
    _, _, first, second = await _split_example()

    await delete_transaction(first)

    assert await _ids_where(visibility_sql("t")) == {second}
    assert await _ids_where(spending_sql("t")) == {second}


async def _assert_failed_split_changes_nothing(transaction_id):
    before = await _stored()
    request = _split_request(transaction_id, "350", "250", delete_original=True)
    # Postgres rejects a NUL byte in text, so the second insert fails after the first succeeded
    request.parts[1].description = "bad\x00part"

    with pytest.raises(HTTPException) as failed:
        await split_transaction(request)

    assert failed.value.status_code == 500
    assert await _stored() == before


async def test_failed_split_of_an_original_changes_nothing(scratch_db):
    row = _row("original", "600")
    await _insert(row)

    await _assert_failed_split_changes_nothing(str(row["id"]))


async def test_failed_resplit_of_a_piece_changes_nothing(scratch_db):
    _, _, first, _ = await _split_example()

    await _assert_failed_split_changes_nothing(first)


async def test_split_refuses_a_split_original(scratch_db):
    _, original, _, _ = await _split_example()
    before = await _stored()

    with pytest.raises(HTTPException) as refused:
        await split_transaction(_split_request(original, "500", "500"))

    assert (refused.value.status_code, refused.value.detail) == (400, "This is already split")
    assert await _stored() == before


async def test_split_allows_an_original_whose_pieces_are_all_deleted(scratch_db):
    split_id = uuid4()
    original = _row("original", split_id=split_id)
    await _insert(original, _row("deleted piece", split_id=split_id, is_split=True, is_deleted=True))

    result = (await split_transaction(_split_request(str(original["id"]), "60", "40"))).data

    assert len(result["transactions"]) == 3


@pytest.mark.parametrize("group", [
    lambda ids: group_expense(GroupExpenseRequest(transaction_ids=ids, description="made up group")),
    lambda ids: group_transfer(GroupTransferRequest(transaction_ids=ids)),
], ids=["expense", "transfer"])
async def test_grouping_refuses_a_split_original(scratch_db, group):
    _, original, _, _ = await _split_example()
    other = _row("other")
    await _insert(other)
    before = await _stored()

    with pytest.raises(HTTPException) as refused:
        await group([str(other["id"]), original])

    assert (refused.value.status_code, refused.value.detail) == (400, "This is split; group one of its parts instead")
    assert await _stored() == before
