"""Splitwise ingestion is decided by who PAID, never by who created the expense.

Creating an expense in Splitwise says nothing about who paid: aggregated trip
expenses are often entered by one person on behalf of the group. Expenses the
user paid already appear in their bank/card statements, so importing them would
double-count; expenses someone else paid exist in no statement and must be
ingested - whoever created them.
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
# created by me, I paid -> already in my statements, must NOT be ingested
CREATED_BY_ME_I_PAID = _expense(11, ME, 1000, 500, 0, 500)
# created by a friend, friend paid
CREATED_BY_FRIEND = _expense(12, FRIEND, 0, 300, 600, 300)
# created by a friend, but I paid -> in my statements, must NOT be ingested
CREATED_BY_FRIEND_I_PAID = _expense(15, FRIEND, 900, 300, 0, 600)
# created by me, split payers but the friend paid the larger part -> ingested
CREATED_BY_ME_FRIEND_PAID_MOST = _expense(16, ME, 200, 500, 800, 500)
# created by me but deleted in Splitwise -> must stay out and be reported as deleted
CREATED_BY_ME_DELETED = _expense(13, ME, 100, 50, 0, 50, deleted_at=datetime(2026, 11, 13))
# created by me, I'm not part of it -> not mine
CREATED_BY_ME_NOT_INVOLVED = SplitwiseExpense(
    id=14, description="exp-14", cost=100, currency_code="INR",
    date=datetime(2026, 11, 12), created_at=datetime(2026, 11, 12), created_by=ME,
    users=[SplitwiseExpenseUser(user=FRIEND, paid_share=100, owed_share=100)],
)

# settlement payments (Splitwise "Payment"): the matching money movement is already in the
# bank statement, so ingesting them only creates duplicates the user then has to delete
PAYMENT_RECEIVED = _expense(17, FRIEND, 0, 1000, 1000, 0, payment=True)  # friend paid me
PAYMENT_MADE = _expense(18, ME, 500, 0, 0, 500, payment=True)  # I paid friend

ALL = [
    CREATED_BY_ME_FRIEND_PAID,
    CREATED_BY_ME_I_PAID,
    CREATED_BY_FRIEND,
    CREATED_BY_FRIEND_I_PAID,
    CREATED_BY_ME_FRIEND_PAID_MOST,
    PAYMENT_RECEIVED,
    PAYMENT_MADE,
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


def test_full_sync_ingests_by_payer_not_creator():
    transactions, deleted = _service().get_transactions_for_past_month(
        start_date=datetime(2026, 11, 1), end_date=datetime(2026, 11, 30)
    )
    assert _ids(transactions) == [10, 12, 16]
    assert deleted == [13]


def test_incremental_sync_ingests_by_payer_not_creator():
    transactions, deleted, _ = _service().get_transactions_updated_since(
        updated_after=datetime(2026, 11, 1)
    )
    assert _ids(transactions) == [10, 12, 16]
    assert deleted == [13]


def test_filter_sync_ingests_by_payer_not_creator():
    transactions, _ = _service().get_transactions_with_filter(SplitwiseTransactionFilter())
    assert _ids(transactions) == [10, 12, 16]


def test_exclusion_is_still_available_when_explicitly_requested():
    transactions, _ = _service().get_transactions_for_past_month(
        exclude_created_by_me=True,
        start_date=datetime(2026, 11, 1),
        end_date=datetime(2026, 11, 30),
    )
    assert _ids(transactions) == [12]  # creator exclusion layered on top of the payer rule


def test_orchestrator_passes_no_creator_exclusion():
    """The workflow helper must not re-introduce the exclusion at its call sites."""
    import inspect
    from src.services.orchestrator import splitwise_processor_helper

    source = inspect.getsource(splitwise_processor_helper)
    assert "exclude_created_by_me=True" not in source


def test_paid_by_is_recorded_for_ingested_rows():
    transactions, _ = _service().get_transactions_for_past_month(
        start_date=datetime(2026, 11, 1), end_date=datetime(2026, 11, 30)
    )
    paid_by = {t.splitwise_id: t.paid_by for t in transactions}
    assert paid_by == {10: "Friend", 12: "Friend", 16: "Friend"}


def test_settlement_payments_are_never_ingested():
    for method, kwargs in [
        ("get_transactions_for_past_month", dict(start_date=datetime(2026, 11, 1), end_date=datetime(2026, 11, 30))),
        ("get_transactions_updated_since", dict(updated_after=datetime(2026, 11, 1))),
        ("get_transactions_with_filter", dict(filter_criteria=SplitwiseTransactionFilter())),
    ]:
        transactions = getattr(_service(), method)(**kwargs)[0]
        assert 17 not in _ids(transactions) and 18 not in _ids(transactions), method
        assert not any(t.is_payment for t in transactions), method
