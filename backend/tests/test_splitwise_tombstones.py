"""Soft-deleted Splitwise rows are tombstones: a re-sync must not resurrect them.

The duplicate check and the upsert both only look at is_deleted = false rows, so an
expense the user deleted (e.g. a settlement payment duplicated by a bank credit, or an
original replaced by split children) used to be re-inserted as a fresh row on every
sync whose date range covered it.
"""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from src.services.database_manager.operations.transaction_operations import TransactionOperations as Ops


def _tx(splitwise_id, **extra):
    return {"account": "Splitwise", "reference_number": str(splitwise_id), "description": f"tx-{splitwise_id}", **extra}


def _row(reference_number=None, raw_data=None, is_deleted=False):
    return SimpleNamespace(reference_number=reference_number, raw_data=raw_data, is_deleted=is_deleted)


def _kept_ids(kept):
    return sorted(int(t["reference_number"]) for t in kept)


def test_expense_with_only_a_deleted_row_is_dropped():
    kept, dropped = Ops._partition_tombstoned([_tx(1)], [_row("1", is_deleted=True)])
    assert kept == [] and _kept_ids(dropped) == [1]


def test_expense_with_a_live_row_is_kept_so_it_can_still_be_updated():
    kept, dropped = Ops._partition_tombstoned([_tx(2)], [_row("2", is_deleted=False)])
    assert _kept_ids(kept) == [2] and dropped == []


def test_live_row_beats_tombstone_when_both_exist():
    rows = [_row("3", is_deleted=True), _row("3", is_deleted=False)]
    kept, dropped = Ops._partition_tombstoned([_tx(3)], rows)
    assert _kept_ids(kept) == [3] and dropped == []


def test_brand_new_expense_is_kept():
    kept, dropped = Ops._partition_tombstoned([_tx(4)], [])
    assert _kept_ids(kept) == [4] and dropped == []


def test_mixed_batch():
    rows = [_row("1", is_deleted=True), _row("2"), _row("3", is_deleted=True), _row("3")]
    kept, dropped = Ops._partition_tombstoned([_tx(1), _tx(2), _tx(3), _tx(4)], rows)
    assert _kept_ids(kept) == [2, 3, 4]
    assert _kept_ids(dropped) == [1]


def test_tombstone_matched_through_raw_data_when_reference_number_missing():
    as_dict = _row(None, {"id": 5}, is_deleted=True)
    as_json = _row(None, json.dumps({"external_id": 6}), is_deleted=True)
    kept, dropped = Ops._partition_tombstoned([_tx(5), _tx(6)], [as_dict, as_json])
    assert kept == [] and _kept_ids(dropped) == [5, 6]


def test_transaction_without_a_splitwise_id_is_left_to_the_existing_fallback_checks():
    no_id = {"account": "Splitwise", "description": "no id"}
    kept, dropped = Ops._partition_tombstoned([no_id], [_row("1", is_deleted=True)])
    assert kept == [no_id] and dropped == []


def test_async_wrapper_queries_once_and_drops_tombstoned():
    session = MagicMock()
    result = MagicMock()
    result.fetchall.return_value = [_row("1", is_deleted=True), _row("2")]
    session.execute = AsyncMock(return_value=result)

    kept, dropped = asyncio.run(Ops._drop_tombstoned_splitwise(session, [_tx(1), _tx(2), _tx(3)]))

    assert _kept_ids(kept) == [2, 3] and _kept_ids(dropped) == [1]
    assert session.execute.await_count == 1


def test_async_wrapper_skips_the_query_when_there_are_no_splitwise_ids():
    session = MagicMock()
    session.execute = AsyncMock()
    txs = [{"account": "Splitwise", "description": "no id"}]

    kept, dropped = asyncio.run(Ops._drop_tombstoned_splitwise(session, txs))

    assert kept == txs and dropped == []
    session.execute.assert_not_awaited()
