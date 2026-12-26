"""Splitwise ingestion must not drop expenses just because the current user created them.

Creating an expense in Splitwise says nothing about who paid: aggregated trip
expenses are often entered by one person on behalf of the group. What matters is
whether the user is involved (has a share), regardless of creator.
"""
from datetime import datetime
from unittest.mock import patch

from src.services.splitwise_processor.schemas import (
    SplitwiseExpense,
    SplitwiseExpenseUser,
    SplitwiseTransactionFilter,
    SplitwiseUser,
)
from src.services.splitwise_processor.service import SplitwiseService

ME = SplitwiseUser(id=1, first_name="Me")
FRIEND = SplitwiseUser(id=2, first_name="Friend")


def _expense(expense_id, created_by, my_paid, my_owed, friend_paid, friend_owed, **kw):
    return SplitwiseExpense(
        id=expense_id,
        description=f"exp-{expense_id}",
        cost=my_paid + friend_paid,
        currency_code="INR",
        date=datetime(2026, 11, 12),
        created_at=datetime(2026, 11, 12),
        users=[
            SplitwiseExpenseUser(user=ME, paid_share=my_paid, owed_share=my_owed),
            SplitwiseExpenseUser(user=FRIEND, paid_share=friend_paid, owed_share=friend_owed),
        ],
        created_by=created_by,
        **kw,
    )


# created by me, a friend actually paid -> real spend with no bank record
CREATED_BY_ME_FRIEND_PAID = _expense(10, ME, 0, 500, 1000, 500)
# created by me, I paid -> still ingested; user resolves overlap with statements later
CREATED_BY_ME_I_PAID = _expense(11, ME, 1000, 500, 0, 500)
# created by a friend
CREATED_BY_FRIEND = _expense(12, FRIEND, 0, 300, 600, 300)
# created by me but deleted in Splitwise -> must stay out and be reported as deleted
CREATED_BY_ME_DELETED = _expense(13, ME, 100, 50, 0, 50, deleted_at=datetime(2026, 11, 13))
# created by me, I'm not part of it -> not mine
CREATED_BY_ME_NOT_INVOLVED = SplitwiseExpense(
    id=14, description="exp-14", cost=100, currency_code="INR",
    date=datetime(2026, 11, 12), created_at=datetime(2026, 11, 12), created_by=ME,
    users=[SplitwiseExpenseUser(user=FRIEND, paid_share=100, owed_share=100)],
)

ALL = [
    CREATED_BY_ME_FRIEND_PAID,
    CREATED_BY_ME_I_PAID,
    CREATED_BY_FRIEND,
    CREATED_BY_ME_DELETED,
    CREATED_BY_ME_NOT_INVOLVED,
]


def _service():
    with patch("src.services.splitwise_processor.service.SplitwiseAPIClient") as client_cls:
        client = client_cls.return_value
        client.get_current_user.return_value = ME
        client.get_expenses.return_value = ALL
        svc = SplitwiseService()
    return svc


def _ids(transactions):
    return sorted(t.splitwise_id for t in transactions)


def test_full_sync_default_includes_expenses_created_by_me():
    transactions, deleted = _service().get_transactions_for_past_month(
        start_date=datetime(2026, 11, 1), end_date=datetime(2026, 11, 30)
    )
    assert _ids(transactions) == [10, 11, 12]
    assert deleted == [13]


def test_incremental_sync_default_includes_expenses_created_by_me():
    transactions, deleted, _ = _service().get_transactions_updated_since(
        updated_after=datetime(2026, 11, 1)
    )
    assert _ids(transactions) == [10, 11, 12]
    assert deleted == [13]


def test_filter_default_includes_expenses_created_by_me():
    transactions, _ = _service().get_transactions_with_filter(SplitwiseTransactionFilter())
    assert _ids(transactions) == [10, 11, 12]


def test_exclusion_is_still_available_when_explicitly_requested():
    transactions, _ = _service().get_transactions_for_past_month(
        exclude_created_by_me=True,
        start_date=datetime(2026, 11, 1),
        end_date=datetime(2026, 11, 30),
    )
    assert _ids(transactions) == [12]


def test_orchestrator_passes_no_creator_exclusion():
    """The workflow helper must not re-introduce the exclusion at its call sites."""
    import inspect
    from src.services.orchestrator import splitwise_processor_helper

    source = inspect.getsource(splitwise_processor_helper)
    assert "exclude_created_by_me=True" not in source
