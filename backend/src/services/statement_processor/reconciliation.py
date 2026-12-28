"""Check a statement's extracted rows against the totals the bank printed on it."""
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from src.services.statement_processor.totals import Totals

# Some banks round a card's total to a whole rupee.
TOLERANCE = Decimal("1.00")


@dataclass(frozen=True)
class Reconciliation:
    ok: bool
    # "parse_failed": no usable rows were extracted, so there was nothing to compare.
    reason: Literal["matched", "mismatch", "no_totals", "parse_failed"]
    printed_change: Decimal | None  # closing - opening
    extracted_change: Decimal | None  # card: debits - credits; savings: credits - debits
    difference: Decimal | None  # printed - extracted
    printed_debits: Decimal | None  # None: the statement does not say
    printed_credits: Decimal | None
    extracted_debits: Decimal | None
    extracted_credits: Decimal | None

    def as_json(self) -> dict[str, str | None]:
        """For storage and events: amounts as strings, None where there is none."""
        amounts = {k: v for k, v in asdict(self).items() if k not in ("ok", "reason")}
        return {"reason": self.reason} | {k: None if v is None else f"{v:.2f}" for k, v in amounts.items()}


# The check of a reply that was paid for but holds no table.
NOTHING_EXTRACTED = Reconciliation(False, "parse_failed", None, None, None, None, None, None, None)


def why_held(check: Reconciliation) -> str:
    return {
        "no_totals": "its printed totals could not be read",
        "parse_failed": "none of its rows could be used",
    }.get(check.reason, "its rows do not add up to the printed totals")


def rows_may_be_saved(log: dict[str, Any] | None) -> bool:
    """
    Whether a statement's log row lets its rows into the database.

    Only after a check that matched, or one the user accepted anyway, which adds
    ``"accepted": true`` to the stored check. Every new check replaces the old one.
    """
    check = (log or {}).get("reconciliation") or {}
    return bool(log) and log["status"] != "held" and (check.get("reason") == "matched" or check.get("accepted") is True)


def _amount(row: dict[str, Any]) -> Decimal | None:
    try:
        amount = Decimal(str(row.get("amount")))
    except InvalidOperation:
        return None
    return amount if amount.is_finite() and amount > 0 else None


def _within_tolerance(printed: Decimal | None, extracted: Decimal) -> bool:
    return printed is None or abs(printed - extracted) <= TOLERANCE


def reconcile(rows: list[dict[str, Any]], totals: Totals | None) -> Reconciliation:
    """
    Compare standardized rows with the printed totals.

    Debits and credits must each agree, not only the net change, or a missing
    purchase and a missing refund of the same amount would cancel out.

    Rows with a ``_skip_reason`` are not saved, so they do not count (the same
    test as the save path). A row whose amount or direction is unusable cannot be
    checked, so it is a mismatch.
    """
    counted = [row for row in rows if not row.get("_skip_reason")]
    sides = {"debit": Decimal(0), "credit": Decimal(0)}
    usable = True
    for row in counted:
        amount, direction = _amount(row), row.get("transaction_type")
        if amount is None or direction not in sides:
            usable = False
            continue
        sides[direction] += amount
    debits, credits = sides["debit"], sides["credit"]

    if totals is None:
        return Reconciliation(False, "no_totals", None, None, None, None, None, debits, credits)

    extracted = debits - credits if totals.kind == "card" else credits - debits
    printed = totals.closing - totals.opening
    # With no rows, only a statement that shows nothing moved can match.
    explained = bool(counted) or (totals.debits == 0 and totals.credits == 0)
    ok = (
        usable
        and explained
        and _within_tolerance(printed, extracted)
        and _within_tolerance(totals.debits, debits)
        and _within_tolerance(totals.credits, credits)
    )
    return Reconciliation(
        ok, "matched" if ok else "mismatch", printed, extracted, printed - extracted,
        totals.debits, totals.credits, debits, credits,
    )
