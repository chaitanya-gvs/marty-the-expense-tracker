"""
Which edits PATCH and bulk update refuse, so that an amount is never shared or grouped twice.

The database tests need the scratch Postgres, see conftest.scratch_db.
Run from backend/ with: poetry run pytest tests/test_sharing_rules.py -v

All figures are made up.
"""
from uuid import uuid4

import pytest
from fastapi import HTTPException

from src.apis.routes.transaction_write_routes import bulk_update_transactions, update_transaction
from src.apis.schemas.transactions import BulkTransactionUpdate, TransactionUpdate
from test_split_group_actions import _insert, _row, _split_example, _stored

SHARE = {"is_shared": True}


async def _patch(row_id, body):
    return await update_transaction(str(row_id), TransactionUpdate.model_validate(body))


async def _assert_refused(row_id, body, detail):
    """PATCH answers 400, bulk update lists the id as failed, and the row is left as it was."""
    before = (await _stored())[str(row_id)]

    with pytest.raises(HTTPException) as refused:
        await _patch(row_id, body)
    assert (refused.value.status_code, refused.value.detail) == (400, detail)

    bulk = await bulk_update_transactions(BulkTransactionUpdate(transaction_ids=[str(row_id)], updates=body))
    assert bulk.data["failed_transaction_ids"] == [str(row_id)]

    assert (await _stored())[str(row_id)] == before


def _group(head=None, member=None):
    group_id = uuid4()
    return (
        _row("group row", group_id=group_id, is_grouped_expense=True, **(head or {})),
        _row("member", group_id=group_id, **(member or {})),
    )


async def test_group_row_with_shared_member_cannot_be_shared(scratch_db):
    head, member = _group(member=SHARE)
    await _insert(head, member)

    await _assert_refused(head["id"], SHARE, "A group row can be shared only if none of its rows are shared")


async def test_member_of_shared_group_cannot_be_shared(scratch_db):
    head, member = _group()
    # Old data can hold two group rows; either one being shared counts
    second_head = _row("second group row", group_id=head["group_id"], is_grouped_expense=True, **SHARE)
    outsider = _row("shared outsider", **SHARE)
    unshared = _row("unshared outsider")
    await _insert(head, member, second_head, outsider, unshared)
    join = {"group_id": str(head["group_id"])}

    await _assert_refused(member["id"], SHARE, "This row's group is already shared")
    await _assert_refused(outsider["id"], join, "This row's group is already shared")
    await _assert_refused(unshared["id"], join | SHARE, "This row's group is already shared")

    # Judged by the result: unsharing while joining leaves nothing shared twice
    await _patch(outsider["id"], join | {"is_shared": False})
    assert (await _stored())[str(outsider["id"])].group_id == head["group_id"]


async def test_money_in_group_row_cannot_be_shared(scratch_db):
    head, member = _group(head={"direction": "credit"})
    await _insert(head, member)

    await _assert_refused(head["id"], SHARE, "A group row whose total is money in cannot be shared")


async def test_split_original_cannot_be_grouped(scratch_db):
    _, original, _, _ = await _split_example()

    await _assert_refused(original, {"group_id": str(uuid4())}, "This is split; group one of its parts instead")


async def test_unsharing_a_double_shared_group_is_allowed(scratch_db):
    head, member = _group(head=SHARE | {"direction": "credit"}, member=SHARE)
    await _insert(head, member)

    # Already shared, so editing the share is not what makes it shared
    await _patch(member["id"], SHARE)
    await _patch(head["id"], {"is_shared": False})
    await _patch(member["id"], {"is_shared": False})

    stored = await _stored()
    assert not stored[str(head["id"])].is_shared and not stored[str(member["id"])].is_shared


async def test_patch_group_id_null_removes_member(scratch_db):
    head, member = _group(head=SHARE, member=SHARE)
    await _insert(head, member)

    await _patch(member["id"], {})
    assert (await _stored())[str(member["id"])].group_id == head["group_id"]

    await _patch(member["id"], {"group_id": None})
    assert (await _stored())[str(member["id"])].group_id is None


async def test_request_cannot_say_which_row_is_the_group_row(scratch_db):
    """is_grouped_expense is never written by an edit, so only the stored value counts."""
    credit_head, other_member = _group(head={"direction": "credit"})
    head, member = _group(head=SHARE)
    await _insert(credit_head, other_member, head, member)

    await _assert_refused(
        credit_head["id"],
        SHARE | {"is_grouped_expense": False},
        "A group row whose total is money in cannot be shared",
    )
    await _assert_refused(member["id"], SHARE | {"is_grouped_expense": True}, "This row's group is already shared")
