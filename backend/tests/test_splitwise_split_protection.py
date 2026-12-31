"""A Splitwise expense the user has split into several live rows must not be touched by a re-sync.

Split children keep the original Splitwise id, so the upsert cannot tell which child is "the"
row. Updating one overwrites its description/amount with the original expense's, and inserting
would add yet another copy. The user's split is the source of truth once it exists.
"""
import asyncio
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from src.services.database_manager.operations.transaction_operations import TransactionOperations as Ops


def _incoming(splitwise_id, amount=100.0):
    return {
        "transaction_date": "2026-11-12", "amount": amount, "direction": "debit",
        "account": "Splitwise", "description": f"orig-{splitwise_id}", "reference_number": str(splitwise_id),
        "transaction_source": "splitwise", "raw_data": {"id": splitwise_id},
    }


def _row(splitwise_id):
    return SimpleNamespace(id=uuid.uuid4(), reference_number=str(splitwise_id), raw_data=None, group_id=None)


def _run(incoming, existing_rows):
    session = MagicMock()
    select_result = MagicMock()
    select_result.fetchall.return_value = existing_rows
    updates = []

    async def execute(query, params=None):
        if "UPDATE" in str(query):
            updates.append(params)
            return MagicMock()
        return select_result

    session.execute = execute
    session.commit = AsyncMock()
    session.rollback = AsyncMock()
    updated, to_insert, _ = asyncio.run(Ops._upsert_splitwise_transactions(session, incoming))
    return updated, to_insert, updates


def test_single_live_row_is_still_updated():
    updated, to_insert, updates = _run([_incoming(1)], [_row(1)])
    assert updated == 1 and to_insert == [] and len(updates) == 1


def test_expense_split_into_several_live_rows_is_left_alone():
    updated, to_insert, updates = _run([_incoming(2)], [_row(2), _row(2), _row(2)])
    assert updated == 0
    assert updates == []      # no child overwritten with the original's data
    assert to_insert == []    # and no extra copy inserted


def test_split_protection_does_not_block_other_expenses_in_the_batch():
    updated, to_insert, updates = _run(
        [_incoming(2), _incoming(3), _incoming(4)],
        [_row(2), _row(2), _row(3)],
    )
    assert updated == 1 and len(updates) == 1
    assert [t["reference_number"] for t in to_insert] == ["4"]


def test_bulk_insert_statement_writes_paid_by():
    """Newly inserted Splitwise rows must carry paid_by immediately, not only after a later update."""
    import inspect
    source = inspect.getsource(Ops.bulk_insert_transactions)
    assert "split_breakdown, paid_by," in source and ":split_breakdown, :paid_by," in source
