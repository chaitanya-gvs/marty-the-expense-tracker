"""
Tests for settlement calculation logic.

Key invariant: for payment transactions (direction == "credit"), the money always
flowed FROM the participant TO me — regardless of what paid_by says.
"""
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import insert

from src.apis.routes import settlement_routes
from src.apis.routes.settlement_routes import _calculate_settlements
from src.apis.schemas.settlements import SettlementFilters
from src.services.database_manager.connection import get_session_factory
from src.services.database_manager.models.category import Category
from src.services.database_manager.models.transaction import Transaction


def _tx(
    id: str,
    amount: float,
    direction: str,
    paid_by: str | None,
    participants: list[str],
    account: str = "HDFC Savings",
    is_refund: bool = False,
):
    """Build a minimal transaction dict matching what _get_settlement_transactions returns."""
    n = len(participants) + 1  # participants + me
    entries = [{"participant": p, "amount": amount / n} for p in participants]
    entries.append({"participant": "me", "amount": amount / n})
    return {
        "id": id,
        "date": "2024-01-01",
        "description": f"tx {id}",
        "amount": amount,
        "split_share_amount": amount / n,
        "split_breakdown": {"mode": "equal", "entries": entries, "paid_by": paid_by},
        "paid_by": paid_by,
        "account": account,
        "direction": direction,
        "transaction_type": "purchase",
        "group_name": None,
        "is_refund": is_refund,
    }


class TestCreditPaymentReducesOwed:
    """A credit transaction from participant A should REDUCE what A owes me."""

    def test_credit_with_paid_by_participant_removes_from_settlements(self):
        """Happy path: A pays me 1000 (paid_by=A) → settles the 1000 debt → not in settlements."""
        initial_expense = _tx("e1", 2000, "debit", "me", ["Alice"])
        payment = _tx("p1", 1000, "credit", "Alice", ["Alice"])

        summary = _calculate_settlements([initial_expense, payment])

        # Alice owed me 1000 (half of 2000).  After 1000 credit, balance = 0 → filtered.
        alice = next((s for s in summary.settlements if s.participant == "Alice"), None)
        assert alice is None or abs(alice.net_balance) < 0.01, (
            f"Expected Alice to be settled, got net_balance={alice.net_balance if alice else 'n/a'}"
        )

    def test_credit_with_paid_by_me_reduces_owed_not_increases(self):
        """
        Bug scenario: A pays me 1000, but paid_by = "me" (UI default for all transactions).
        Before fix: amount_i_owe goes to -1000, net_balance increases from 1000 → 2000.
        After fix:  credit direction takes precedence → amount_owed_to_me decreases to 0.
        """
        initial_expense = _tx("e1", 2000, "debit", "me", ["Alice"])
        # paid_by = "me" — this is what the split editor sends when user doesn't change the default
        payment = _tx("p1", 1000, "credit", "me", ["Alice"])

        summary = _calculate_settlements([initial_expense, payment])

        alice = next((s for s in summary.settlements if s.participant == "Alice"), None)

        # Net balance must not have INCREASED — it should be 0 (settled) or below
        if alice is not None:
            assert alice.net_balance <= 0.01, (
                f"Bug: credit payment increased balance instead of reducing it. "
                f"net_balance={alice.net_balance} (expected ≤ 0)"
            )
            # amount_i_owe must never be negative
            assert alice.amount_i_owe >= -0.01, (
                f"amount_i_owe went negative: {alice.amount_i_owe}"
            )

    def test_credit_payment_never_produces_negative_amount_i_owe(self):
        """amount_i_owe should never go negative after a credit payment."""
        expense = _tx("e1", 1000, "debit", "me", ["Bob"])
        credit_payment = _tx("p1", 500, "credit", "me", ["Bob"])

        summary = _calculate_settlements([expense, credit_payment])

        bob = next((s for s in summary.settlements if s.participant == "Bob"), None)
        if bob is not None:
            assert bob.amount_i_owe >= -0.01, (
                f"amount_i_owe went negative: {bob.amount_i_owe}"
            )
            # Bob owed 500 from expense, paid 500 back → should owe 0 now
            assert bob.net_balance <= 0.01, (
                f"Expected net_balance ≤ 0 after full payment, got {bob.net_balance}"
            )


class _NoSplitwiseBalance:
    """Stands in for the session: the participant has no cached Splitwise balance."""

    async def execute(self, *args, **kwargs):
        return self

    def fetchone(self):
        return None


async def _detail(monkeypatch, transactions, participant="Asha"):
    async def fake_transactions(*args, **kwargs):
        return transactions

    monkeypatch.setattr(settlement_routes, "_get_settlement_transactions", fake_transactions)
    response = await settlement_routes.get_participant_settlement(
        participant, date_range_start=None, date_range_end=None, min_amount=None,
        db_session=_NoSplitwiseBalance(),
    )
    return response.data


def _net(transactions, participant="Asha"):
    summary = _calculate_settlements(transactions)
    return next((s.net_balance for s in summary.settlements if s.participant == participant), 0.0)


def _purchase_and_refund(paid_by, account, refunded=900):
    return [
        _tx("e1", 900, "debit", paid_by, ["Asha"], account=account),
        _tx("r1", refunded, "credit", paid_by, ["Asha"], account=account, is_refund=True),
    ]


class TestRefunds:
    """A shared credit in a refund category takes each share back off the purchase."""

    @pytest.mark.parametrize("paid_by,account", [("me", "Test Account"), ("Asha", "Splitwise")])
    async def test_full_refund_cancels_the_debt(self, monkeypatch, paid_by, account):
        transactions = _purchase_and_refund(paid_by, account)

        assert _net(transactions) == 0.0
        detail = await _detail(monkeypatch, transactions)
        assert detail["net_balance"] == 0.0
        assert detail["total_shared_amount"] == 0.0
        assert detail["payment_history"] == []
        assert [(t["id"], t["my_share"], t["participant_share"]) for t in detail["transactions"]] == [
            ("e1", 450, 450), ("r1", -450, -450),
        ]

    @pytest.mark.parametrize("paid_by,account,net", [("me", "Test Account", 300), ("Asha", "Splitwise", -300)])
    async def test_partial_refund_agrees_in_both_views(self, monkeypatch, paid_by, account, net):
        transactions = _purchase_and_refund(paid_by, account, refunded=300)

        assert _net(transactions) == net
        assert (await _detail(monkeypatch, transactions))["net_balance"] == net

    async def test_refund_of_a_bank_row_without_paid_by_is_mine(self, monkeypatch):
        transactions = _purchase_and_refund(None, "Test Account")

        assert _net(transactions) == 0.0
        assert (await _detail(monkeypatch, transactions))["net_balance"] == 0.0

    async def test_refund_paid_to_someone_else_is_not_tracked(self, monkeypatch):
        transactions = [_tx("r1", 900, "credit", "Ravi", ["Asha", "Ravi"], is_refund=True)]

        assert _net(transactions) == 0.0
        detail = await _detail(monkeypatch, transactions)
        assert (detail["net_balance"], detail["transactions"], detail["payment_history"]) == (0.0, [], [])

    async def test_other_shared_credit_is_still_a_repayment(self, monkeypatch):
        transactions = [
            _tx("e1", 900, "debit", "me", ["Asha"]),
            _tx("p1", 900, "credit", "me", ["Asha"], is_refund=False),
        ]

        assert _net(transactions) == -450
        detail = await _detail(monkeypatch, transactions)
        assert detail["net_balance"] == -450
        assert [p["id"] for p in detail["payment_history"]] == ["p1"]


async def test_query_reads_is_refund_from_the_category(scratch_db):
    refunds, repayments = uuid4(), uuid4()
    rows = {"refund": refunds, "repayment": repayments, "uncategorised": None}
    async with get_session_factory()() as session:
        await session.execute(insert(Category).values([
            {"id": refunds, "name": "Refunds", "slug": "refunds", "is_refund": True},
            {"id": repayments, "name": "Repayments", "slug": "repayments", "is_refund": False},
        ]))
        await session.execute(insert(Transaction).values([
            {
                "id": uuid4(), "description": name, "category_id": category, "transaction_date": date(2024, 1, 1),
                "amount": Decimal("90"), "direction": "credit", "transaction_type": "purchase",
                "account": "Test Account", "is_shared": True, "is_deleted": False,
                "split_breakdown": {"mode": "equal", "entries": [{"participant": "Asha"}, {"participant": "me"}]},
            }
            for name, category in rows.items()
        ]))
        await session.commit()

        found = await settlement_routes._get_settlement_transactions(session, SettlementFilters())

    assert {t["description"]: t["is_refund"] for t in found} == {
        "refund": True, "repayment": False, "uncategorised": False,
    }
