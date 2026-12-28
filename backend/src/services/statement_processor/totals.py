"""
Read the opening and closing totals a bank prints on its own statement.

The totals decide whether a statement's rows are saved, so they are read from
the PDF's text by code, never by a model, and a reader returns None rather than
guess: when a label or value is missing, when there is more than one candidate,
or when the statement's own arithmetic does not hold.
"""
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Literal, NamedTuple

import fitz  # PyMuPDF

from src.utils.logger import get_logger
from src.utils.pdf_lock import uses_pdf

logger = get_logger(__name__)


@dataclass(frozen=True)
class Totals:
    """Signed balances: what is owed on a card, what is held in savings."""

    kind: Literal["card", "savings"]
    opening: Decimal  # card: previous balance
    closing: Decimal  # card: total amount due
    # Everything that moved in the period; None if the statement does not say.
    debits: Decimal | None = None
    credits: Decimal | None = None


class _Word(NamedTuple):
    x0: float
    x1: float
    y: float  # vertical centre
    text: str

    @property
    def x(self) -> float:
        return (self.x0 + self.x1) / 2


_Line = list[_Word]  # left to right

_SAME_LINE = 3.0  # points
_WORD_GAP = 12.0

_NUMBER = r"(?:\d{1,3}(?:,\d{2,3})+|\d+)\.\d{2}"
# "`" and "C" are how the rupee sign of the ICICI and HDFC fonts comes out as text.
_AMOUNT = re.compile(rf"(-?)(?:₹|`|C|Rs\.?)?(-?)({_NUMBER})(Cr|Dr)?", re.IGNORECASE)


def _page_lines(page: fitz.Page) -> list[_Line]:
    words = [_Word(w[0], w[2], (w[1] + w[3]) / 2, w[4]) for w in page.get_text("words")]
    lines: list[_Line] = []
    for word in sorted(words, key=lambda w: w.y):
        if lines and word.y - lines[-1][0].y < _SAME_LINE:
            lines[-1].append(word)
        else:
            lines.append([word])
    return [sorted(line) for line in lines]


def _amounts(line: _Line, negative: str) -> list[tuple[_Word, Decimal]]:
    """The amounts on a line. ``negative`` is the suffix ("cr" or "dr") that makes one negative."""
    found = []
    for i, word in enumerate(line):
        match = _AMOUNT.fullmatch(word.text)
        if not match:
            continue
        suffix = (match[4] or "").lower()
        following = line[i + 1] if i + 1 < len(line) else None
        if not suffix and following and following.x0 - word.x1 < _WORD_GAP:
            if following.text.lower() in ("cr", "cr.", "dr", "dr."):
                suffix = following.text.lower().rstrip(".")
        value = Decimal(match[3].replace(",", ""))
        if match[1] or match[2] or suffix == negative:
            value = -value
        found.append((word, value))
    return found


def _phrases(line: _Line, phrase: str) -> list[_Word]:
    """Each place ``phrase`` is printed on the line, as one wide word."""
    wanted = phrase.lower().split()
    found = []
    for start in range(len(line) - len(wanted) + 1):
        run = line[start:start + len(wanted)]
        close = all(b.x0 - a.x1 < _WORD_GAP for a, b in zip(run, run[1:]))
        if close and [w.text.lower().lstrip("=*") for w in run] == wanted:
            found.append(_Word(run[0].x0, run[-1].x1, run[0].y, phrase))
    return found


def _by_column(amounts: Iterable[tuple[_Word, Decimal]], columns: list[_Word]) -> list[Decimal] | None:
    """One amount under each column label, in column order, or None."""
    placed: dict[int, Decimal] = {}
    for word, value in amounts:
        nearest = min(range(len(columns)), key=lambda i: abs(columns[i].x - word.x))
        if nearest in placed:
            return None
        placed[nearest] = value
    if len(placed) != len(columns):
        return None
    return [placed[i] for i in range(len(columns))]


# --- Credit cards: a row of labels with a row of values under it ---

_LABEL_BAND = 12.0  # labels of one summary wrap over lines this close to the first
_VALUE_BAND = 36.0  # values are printed at most this far under the labels


@dataclass(frozen=True)
class _CardLayout:
    """The summary's labels. ``opening`` + ``added`` - ``subtracted`` = ``closing``."""

    opening: str
    subtracted: tuple[str, ...]
    added: tuple[str, ...]
    closing: str
    rounded: bool = False  # the bank rounds the total to a whole rupee

    def balances(self, opening: Decimal, change: Decimal, closing: Decimal) -> bool:
        off = abs(opening + change - closing)
        return off == 0 or (self.rounded and closing % 1 == 0 and off <= Decimal("0.50"))


_CARDS = {
    "axis_atlas": _CardLayout(
        opening="Previous Balance",
        subtracted=("Payments", "Credits"),
        added=("Purchase", "Cash Advance", "Other Debit&Charges"),
        closing="Total Payment Due",
    ),
    # Total Outstanding, not Total Amount Due: the latter leaves out instalment balances.
    "cashback_sbi": _CardLayout(
        opening="Previous Balance",
        subtracted=("Payments,",),
        added=("Purchases &", "Fee, Taxes &"),
        closing="Total Outstanding",
        rounded=True,
    ),
    "swiggy_hdfc": _CardLayout(
        opening="Previous Statement Dues",
        subtracted=("Payments/Credits",),
        added=("Purchases/Debit", "Finance Charges"),
        closing="Total Amount Due",
        rounded=True,
    ),
    "amazon_pay_icici": _CardLayout(
        opening="Previous Balance",
        subtracted=("Payments / Credits",),
        added=("Purchases / Charges", "Cash Advances"),
        closing="Total Amount due",
    ),
}


def _read_card(pages: list[list[_Line]], layout: _CardLayout) -> Totals | None:
    labels = (layout.opening, *layout.subtracted, *layout.added, layout.closing)
    summaries: set[Totals] = set()

    for lines in pages:
        for anchor in (a for line in lines for a in _phrases(line, layout.opening)):
            nearby = [line for line in lines if abs(line[0].y - anchor.y) <= _LABEL_BAND]
            columns = [anchor]
            for label in labels[1:]:
                columns += [found for line in nearby for found in _phrases(line, label)]
            if {c.text for c in columns} != set(labels):
                continue  # the words in running text, not the summary
            if len(columns) != len(labels):
                return None

            bottom = max(c.y for c in columns)
            values = _by_column(
                (
                    amount
                    for line in lines
                    if bottom + _SAME_LINE < line[0].y <= bottom + _VALUE_BAND
                    for amount in _amounts(line, negative="cr")
                ),
                columns,
            )
            if values is None:
                return None
            opening, *parts, closing = values
            split = len(layout.subtracted)
            credits, debits = sum(parts[:split], Decimal(0)), sum(parts[split:], Decimal(0))
            if not layout.balances(opening, debits - credits, closing):
                return None
            summaries.add(Totals("card", opening, closing, debits, credits))

    return summaries.pop() if len(summaries) == 1 else None


# --- Savings accounts ---
#
# A statement covering several accounts prints several opening balances. Which of
# them the extracted rows belong to is not known, so that is not readable.


def _text(line: _Line) -> str:
    return " ".join(w.text for w in line)


def _one_amount(line: _Line) -> Decimal | None:
    amounts = _amounts(line, negative="dr")
    return amounts[0][1] if len(amounts) == 1 else None


def _savings(opening: Decimal, closing: Decimal, withdrawals: Decimal, deposits: Decimal) -> Totals | None:
    if opening + deposits - withdrawals != closing:
        return None
    return Totals("savings", opening, closing, withdrawals, deposits)


def _read_yes_bank_savings(pages: list[list[_Line]]) -> Totals | None:
    """One line: Opening Balance, Total Deposits, Total Withdrawals, Closing Balance."""
    label = re.compile(r"Opening Balance: \S.* Total Deposits: \S.* Total Withdrawals: \S.* Closing Balance: \S.*")
    found = [line for lines in pages for line in lines if label.fullmatch(_text(line))]
    if len(found) != 1:
        return None
    amounts = [value for _, value in _amounts(found[0], negative="dr")]
    if len(amounts) != 4:
        return None
    opening, deposits, withdrawals, closing = amounts
    return _savings(opening, closing, withdrawals, deposits)


def _read_axis_bank_savings(pages: list[list[_Line]]) -> Totals | None:
    """Opening Balance, Closing Balance and Total are rows of the transaction table."""
    lines = [line for page in pages for line in page]
    openings = [i for i, line in enumerate(lines) if _text(line).startswith("Opening Balance ")]
    closings = [i for i, line in enumerate(lines) if _text(line).startswith("Closing Balance ")]
    if len(openings) != 1 or len(closings) != 1 or openings[0] > closings[0]:
        return None

    headers = [
        columns
        for line in lines[:closings[0]]
        if len(columns := [c for name in ("Withdrawal", "Deposits", "Balance") for c in _phrases(line, name)]) == 3
    ]
    total = next((line for line in lines[closings[0] + 1:] if _text(line).startswith("Total ")), None)
    if not headers or total is None:
        return None
    moved = _by_column(_amounts(total, negative="dr"), headers[-1][:2])
    opening, closing = _one_amount(lines[openings[0]]), _one_amount(lines[closings[0]])
    if moved is None or opening is None or closing is None:
        return None
    withdrawals, deposits = moved
    return _savings(opening, closing, withdrawals, deposits)


_PAISA = Decimal("0.01")


def _sbi_movements(table: list[_Line], opening: Decimal, closing: Decimal) -> tuple[Decimal, Decimal] | None:
    """
    Debits and credits added up from the transaction table, or None if unsure.

    ``table`` runs from the column headers to the closing balance. Every row
    prints the balance after it, so a row that is missed or misread breaks the
    chain from opening to closing. The bank's own opening balance can be a paisa off.
    """
    credit_column = _phrases(table[0], "Credit")
    if len(credit_column) != 1 or not _text(table[0]).endswith("Credit Debit Balance"):
        return None
    debits = credits = Decimal(0)
    balance = opening
    for line in table[1:]:
        cells = [w.text for w in line if w.x0 >= credit_column[0].x0 - _WORD_GAP]
        numbers = [Decimal(c.replace(",", "")) for c in cells if re.fullmatch(rf"{_NUMBER}|0", c)]
        if not re.fullmatch(r"\d{2}-\d{2}-\d{2}", line[0].text):
            if numbers:
                return None  # amounts that belong to no row
            continue  # a wrapped description
        if len(cells) != 3 or len(numbers) != 3:
            return None
        credit, debit, after = numbers
        if abs(balance + credit - debit - after) > _PAISA:
            return None
        credits, debits, balance = credits + credit, debits + debit, after
    return (debits, credits) if abs(balance - closing) <= _PAISA else None


def _read_sbi_savings(pages: list[list[_Line]]) -> Totals | None:
    """
    "Your Opening Balance on <date>: <amount>", and the same for closing.

    The closing balance is checked against the accounts overview, which is as on
    the closing date. No totals of deposits and withdrawals are printed, so they
    come from the transaction table.
    """
    balance = re.compile(r"Your (Opening|Closing) Balance on \d{2}-\d{2}-\d{2}: \S+(?: (?:Cr|Dr)\.?)?", re.IGNORECASE)
    # Empty cells of this table are printed as the word "null".
    lines = [[w for w in line if w.text != "null"] for page in pages for line in page]
    lines = [line for line in lines if line]
    found: dict[str, list[int]] = {"opening": [], "closing": [], "overview": []}
    for i, line in enumerate(lines):
        if match := balance.fullmatch(_text(line)):
            found[match[1].lower()].append(i)
        elif _text(line).startswith("Transaction Accounts"):
            found["overview"].append(i)
    if any(len(places) != 1 for places in found.values()):
        return None
    start, end = found["opening"][0], found["closing"][0]
    opening, closing, overview = (_one_amount(lines[places[0]]) for places in found.values())
    if opening is None or closing is None or closing != overview or start > end:
        return None

    # The column headers are the line above the opening balance.
    table = lines[max(start - 1, 0):start] + lines[start + 1:end]
    movements = _sbi_movements(table, opening, closing) if start else None
    return Totals("savings", opening, closing, *(movements or (None, None)))


_SAVINGS: dict[str, Callable[[list[list[_Line]]], Totals | None]] = {
    "axis_bank_savings": _read_axis_bank_savings,
    "sbi_savings": _read_sbi_savings,
    "yes_bank_savings": _read_yes_bank_savings,
}


@uses_pdf
def read_totals(pdf_path: str | Path, parser_key: str) -> Totals | None:
    """The totals printed on an unlocked statement, or None if they cannot be read for certain."""
    if parser_key not in _CARDS and parser_key not in _SAVINGS:
        logger.warning(f"No totals reader for parser key {parser_key}")
        return None
    try:
        with fitz.open(pdf_path) as doc:
            pages = [_page_lines(page) for page in doc]
    except (fitz.mupdf.FzErrorBase, RuntimeError, ValueError) as e:  # damaged, or still locked
        logger.warning(f"Could not open a {parser_key} statement to read its totals: {type(e).__name__}")
        return None

    if parser_key in _CARDS:
        totals = _read_card(pages, _CARDS[parser_key])
    else:
        totals = _SAVINGS[parser_key](pages)
    if totals is None:
        logger.warning(f"Could not read the printed totals of a {parser_key} statement")
    return totals
