"""
The split and group rules: what is listed, what is counted, who the members are.

The database tests need the scratch Postgres, see conftest.scratch_db.
Run from backend/ with: poetry run pytest tests/test_grouping_rules.py -v

The example is the design's, with made-up figures: a 1,000 purchase split into
pieces of 600 and 400, the 600 piece grouped with a 600 refund under a group row.
"""
from datetime import date
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import insert, text

from src.apis.routes.settlement_routes import _get_settlement_transactions
from src.apis.routes.transaction_read_routes import get_group_transactions, get_related_transactions
from src.apis.routes.transaction_split_routes import (
    group_expense,
    split_transaction,
    ungroup_expense,
    ungroup_split_transactions,
)
from src.apis.schemas.settlements import SettlementFilters
from src.apis.schemas.transactions import (
    GroupExpenseRequest,
    SplitTransactionPart,
    SplitTransactionRequest,
    UngroupExpenseRequest,
    UngroupSplitRequest,
)
from src.services.budget_service import compute_budget_summary
from src.services.database_manager.connection import get_session_factory
from src.services.database_manager.models.budget import Budget
from src.services.database_manager.models.category import Category
from src.services.database_manager.models.transaction import Transaction
from src.services.database_manager.operations import BudgetOperations, TransactionOperations
from src.services.grouping.rules import group_net, signed_amount

TODAY = date.today()


def _member(direction, amount, *, shared=False, share=None):
    return {"direction": direction, "amount": Decimal(amount), "is_shared": shared, "split_share_amount": share}


def test_zero_share_counts_as_zero():
    assert signed_amount(_member("debit", "100", shared=True, share=Decimal("0"))) == Decimal("0")


def test_share_is_used_only_for_shared_rows():
    assert signed_amount(_member("debit", "100", shared=True, share=Decimal("25"))) == Decimal("-25")
    assert signed_amount(_member("credit", "100", share=Decimal("25"))) == Decimal("100")
    assert signed_amount(_member("debit", "100", shared=True)) == Decimal("-100")


def test_net_of_purchase_and_full_refund_is_zero_credit():
    assert group_net([_member("debit", "600"), _member("credit", "600")]) == (Decimal("0"), "credit")


def test_net_of_mostly_spent_group_is_a_debit():
    assert group_net([_member("debit", "600"), _member("credit", "100")]) == (Decimal("500"), "debit")


async def _build_example(category_id=None):
    """Insert the example in one statement; returns the ids by name."""
    names = ("original", "piece_600", "piece_400", "refund", "group_row")
    ids = {name: uuid4() for name in names}
    split_id, group_id = uuid4(), uuid4()

    def row(name, amount, direction="debit", *, split=None, group=None, piece=False, group_row=False):
        return {
            "id": ids[name], "split_id": split, "group_id": group, "transaction_date": TODAY,
            "description": name, "amount": Decimal(amount), "direction": direction,
            "transaction_type": "purchase", "account": "Test Account", "category_id": category_id,
            "is_split": piece, "is_grouped_expense": group_row,
        }

    async with get_session_factory()() as session:
        await session.execute(insert(Transaction).values([
            row("original", "1000", split=split_id),
            row("piece_600", "600", split=split_id, group=group_id, piece=True),
            row("piece_400", "400", split=split_id, piece=True),
            row("refund", "600", "credit", group=group_id),
            row("group_row", "0", "credit", group=group_id, group_row=True),
        ]))
        await session.commit()
    return {name: str(value) for name, value in ids.items()} | {"split": str(split_id), "group": str(group_id)}


async def _add_category() -> str:
    category_id = uuid4()
    async with get_session_factory()() as session:
        await session.execute(insert(Category).values(id=category_id, name="Made Up", slug="made-up"))
        await session.commit()
    return category_id


async def test_example_listing_totals_and_members(scratch_db):
    ids = await _build_example()

    listed = await TransactionOperations.get_all_transactions()
    searched = await TransactionOperations.search_transactions("piece")
    assert {str(t["id"]) for t in listed} == {ids["piece_400"], ids["group_row"]}
    assert [str(t["id"]) for t in searched] == [ids["piece_400"]]

    members = (await get_group_transactions(ids["group_row"])).data
    assert {t.id for t in members} == {ids["piece_600"], ids["refund"]}

    split_members = await TransactionOperations.get_split_members(ids["split"])
    assert {str(t["id"]) for t in split_members} == {ids["original"], ids["piece_600"], ids["piece_400"]}

    related = (await get_related_transactions(ids["piece_600"])).data
    assert related["transaction"].split_id == ids["split"]
    assert related["transaction"].group_id == ids["group"]
    assert related["transaction"].is_transfer is True
    assert {t.id for t in related["group"]} == {ids["piece_600"], ids["refund"], ids["group_row"]}
    assert {t.id for t in related["split"]} == {ids["original"], ids["piece_600"], ids["piece_400"]}

async def test_members_name_each_others_split_and_group(scratch_db):
    ids = await _build_example()

    group = {t.id: t for t in (await get_group_transactions(ids["group_row"])).data}
    parent = group[ids["piece_600"]].split_parent
    assert (parent.id, parent.description, parent.amount) == (ids["original"], "original", 1000)
    assert group[ids["refund"]].split_parent is None

    split = {t.id: t for t in (await get_related_transactions(ids["piece_400"])).data["split"]}
    assert split[ids["piece_600"]].group_label == "group_row"
    assert split[ids["piece_400"]].group_label is None

    # A group without a group row has no name of its own
    async with get_session_factory()() as session:
        await session.execute(text("UPDATE transactions SET is_deleted = true WHERE is_grouped_expense"))
        await session.commit()
    split = {str(t["id"]): t for t in await TransactionOperations.get_split_members(ids["split"])}
    assert split[ids["piece_600"]]["group_label"] == "Transfer group"


async def test_example_debit_total_is_the_ungrouped_piece(scratch_db):
    category_id = await _add_category()
    await _build_example(category_id)

    analytics = await TransactionOperations.get_expense_analytics(direction="debit")
    assert [item["amount"] for item in analytics["data"]] == [400]

    period = TODAY.strftime("%Y-%m")
    gaps = await BudgetOperations.get_budget_coverage_gaps(period)
    assert [gap["variable_spend"] for gap in gaps["variable_gaps"]] == [400]

    budget_id = uuid4()
    async with get_session_factory()() as session:
        await session.execute(insert(Budget).values(id=budget_id, category_id=category_id, monthly_limit=5000))
        await session.commit()
    summary = await compute_budget_summary(str(budget_id), period)
    assert summary["variable_spend"] == 400


async def test_settlements_skip_the_split_original(scratch_db):
    ids = await _build_example()

    async with get_session_factory()() as session:
        await session.execute(text(
            "UPDATE transactions SET is_shared = true, split_breakdown = '{\"entries\": []}' WHERE split_id IS NOT NULL"
        ))
        rows = await _get_settlement_transactions(session, SettlementFilters())

    assert {row["id"] for row in rows} == {ids["piece_600"], ids["piece_400"]}


async def test_new_rows_and_updates_write_both_ids(scratch_db):
    split_id, group_id = str(uuid4()), str(uuid4())
    transaction_id = await TransactionOperations.create_transaction(
        transaction_date=TODAY, amount=Decimal("10"), direction="debit", transaction_type="purchase",
        account="Test Account", category=None, description="made up", split_id=split_id, group_id=group_id,
    )
    assert await TransactionOperations.update_transaction(transaction_id, group_id=None)

    stored = await TransactionOperations.get_transaction_by_id(transaction_id)
    assert (str(stored["split_id"]), stored["group_id"]) == (split_id, None)

    result = await TransactionOperations.bulk_insert_transactions(
        [{"transaction_date": TODAY.isoformat(), "amount": "20", "description": "made up bulk",
          "account": "Test Account", "transaction_type": "debit"}],
        check_duplicates=False,
    )
    assert result["inserted_count"] == 1, result["errors"]


async def test_group_and_split_routes_write_their_own_column(scratch_db):
    transaction_id = await TransactionOperations.create_transaction(
        transaction_date=TODAY, amount=Decimal("100"), direction="debit", transaction_type="purchase",
        account="Test Account", category=None, description="made up",
    )
    split = (await split_transaction(SplitTransactionRequest(
        transaction_id=transaction_id,
        parts=[SplitTransactionPart(description=name, amount=Decimal(amount))
               for name, amount in (("first", "60"), ("second", "40"))],
    ))).data
    split_id = split["split_group_id"]
    piece = split["transactions"][1]
    assert (piece.split_id, piece.group_id) == (split_id, None)

    grouped = (await group_expense(GroupExpenseRequest(transaction_ids=[piece.id], description="made up group"))).data
    member = grouped["grouped_transactions"][0]
    assert (member.split_id, member.group_id) == (split_id, grouped["group_id"])

    restored = (await ungroup_expense(UngroupExpenseRequest(group_id=grouped["group_id"]))).data
    member = restored["restored_transactions"][0]
    assert (member.split_id, member.group_id) == (split_id, None)

    original = (await ungroup_split_transactions(UngroupSplitRequest(split_id=split_id))).data
    assert (original.id, original.split_id) == (transaction_id, None)
