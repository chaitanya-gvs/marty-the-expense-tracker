"""Check a statement's extracted rows against the totals the bank printed on it."""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from src.services.statement_processor.totals import Totals

# Some banks round a card's total to a whole rupee.
TOLERANCE = Decimal("1.00")


@dataclass(frozen=True)
class Reconciliation:
    ok: bool
    reason: Literal["matched", "mismatch", "no_totals"]
    printed_change: Decimal | None  # closing - opening
    extracted_change: Decimal | None  # card: debits - credits; savings: credits - debits
    difference: Decimal | None  # printed - extracted


def _amount(row: dict[str, Any]) -> Decimal | None:
    try:
        amount = Decimal(str(row.get("amount")))
    except InvalidOperation:
        return None
    return amount if amount.is_finite() else None


def reconcile(rows: list[dict[str, Any]], totals: Totals | None) -> Reconciliation:
    """
    Compare standardized rows with the printed totals.

    Rows with a ``_skip_reason`` are not saved, so they do not count. A row whose
    amount or direction is unusable cannot be checked, so it is a mismatch.
    """
    if totals is None:
        return Reconciliation(False, "no_totals", None, None, None)

    increases = "debit" if totals.kind == "card" else "credit"
    extracted = Decimal(0)
    usable = True
    for row in rows:
        # pandas may hand back a missing reason as NaN rather than None.
        if isinstance(row.get("_skip_reason"), str):
            continue
        amount, direction = _amount(row), row.get("transaction_type")
        if amount is None or direction not in ("debit", "credit"):
            usable = False
            continue
        extracted += amount if direction == increases else -amount

    printed = totals.closing - totals.opening
    difference = printed - extracted
    ok = usable and abs(difference) <= TOLERANCE
    return Reconciliation(ok, "matched" if ok else "mismatch", printed, extracted, difference)
