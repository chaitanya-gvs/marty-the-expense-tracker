"""
Reading printed totals and checking extracted rows against them.

The PDFs are synthetic: they copy where each bank prints its labels and values,
and every amount in them is made up.
"""
from decimal import Decimal

import fitz
import pytest

from src.services.accounts.keys import PARSER_KEYS
from src.services.statement_processor.reconciliation import reconcile
from src.services.statement_processor.totals import Totals, read_totals

# Without sides, as when a statement prints no movements: only the net is checked.
CARD = Totals("card", Decimal("1000.00"), Decimal("1300.00"))
SAVINGS = Totals("savings", Decimal("5000.00"), Decimal("5600.00"))


def _flat(kind="card", moved="250.00"):
    """A statement that ends where it began, having moved this much each way."""
    return Totals(kind, Decimal("90.00"), Decimal("90.00"), Decimal(moved), Decimal(moved))


def _row(amount, transaction_type, skip=None):
    return {"amount": amount, "transaction_type": transaction_type, "_skip_reason": skip}


# --- The check ---


def test_card_match():
    result = reconcile([_row(700.10, "debit"), _row(599.90, "debit"), _row(1000.0, "credit")], CARD)
    assert result.ok and result.reason == "matched"
    assert result.printed_change == result.extracted_change == Decimal("300.00")
    assert result.difference == 0


def test_card_missing_row_is_mismatch():
    result = reconcile([_row(700.10, "debit"), _row(1000.0, "credit")], CARD)
    assert not result.ok and result.reason == "mismatch"
    assert result.difference == Decimal("599.90")


@pytest.mark.parametrize("amount,ok", [(299.0, True), (301.0, True), (298.99, False), (301.01, False)])
def test_one_rupee_tolerance(amount, ok):
    assert reconcile([_row(amount, "debit")], CARD).ok is ok


def test_savings_direction():
    right = [_row(1000.0, "credit"), _row(400.0, "debit")]
    wrong = [_row(1000.0, "credit"), _row(400.0, "credit")]
    assert reconcile(right, SAVINGS).ok
    result = reconcile(wrong, SAVINGS)
    assert not result.ok
    assert result.difference == Decimal("-800")


def test_skipped_rows_ignored():
    # NaN counts as a reason because the save path, which tests truthiness, does not save such a row.
    skipped = [_row(0.0, None, "null_date"), _row(50.0, "debit", "duplicate"), _row(60.0, "debit", float("nan"))]
    assert reconcile([_row(300.0, "debit"), *skipped], CARD).ok


@pytest.mark.parametrize("bad", [
    _row(1.0, "unknown"), _row(1.0, None), _row(float("nan"), "debit"), _row(None, "debit"), _row("n/a", "debit"),
    _row(0.0, "debit"), _row(-1.0, "debit"),
])
def test_unusable_row_is_mismatch(bad):
    result = reconcile([_row(300.0, "debit"), bad], CARD)
    assert not result.ok and result.reason == "mismatch"


@pytest.mark.parametrize("kind", ["card", "savings"])
@pytest.mark.parametrize("rows", [[], [_row(250.0, "debit", "null_date"), _row(250.0, "credit", "null_date")]])
def test_flat_balance_with_nothing_counted_is_mismatch(kind, rows):
    result = reconcile(rows, _flat(kind))
    assert not result.ok and result.reason == "mismatch"
    assert result.difference == 0


def test_dropped_equal_debit_and_credit_is_mismatch():
    rows = [_row(200.0, "debit"), _row(200.0, "credit"), _row(50.0, "debit"), _row(50.0, "credit")]
    assert reconcile(rows, _flat()).ok
    result = reconcile(rows[:2], _flat())
    assert not result.ok and result.difference == 0
    assert (result.printed_debits, result.printed_credits) == (Decimal(250), Decimal(250))
    assert (result.extracted_debits, result.extracted_credits) == (Decimal(200), Decimal(200))


def test_no_rows():
    assert reconcile([], _flat(moved="0.00")).ok
    assert not reconcile([], _flat(moved="0.50")).ok  # within the tolerance, but something moved
    unknown_movement = Totals("savings", Decimal("10.00"), Decimal("10.00"))
    assert not reconcile([], unknown_movement).ok


def test_no_totals():
    result = reconcile([_row(300.0, "debit")], None)
    assert not result.ok and result.reason == "no_totals"
    assert result.printed_change is result.extracted_change is result.difference is None
    assert result.printed_debits is result.printed_credits is None
    assert (result.extracted_debits, result.extracted_credits) == (Decimal(300), Decimal(0))


# --- The readers. Each builder takes the summary's values in the order printed. ---


def _axis_atlas(values):
    labels = [
        (68, "Previous Balance"), (126, "-"), (130, "Payments"), (164, "-"), (168, "Credits"), (193, "+"),
        (199, "Purchase"), (230, "+"), (236, "Cash Advance"), (283, "+"), (289, "Other Debit&Charges"),
        (361, "=Total Payment Due"), (479, "only the minimum payment every"),
    ]
    xs = (44, 112, 160, 207, 273, 338, 402)
    return [
        (30, 222, "Total Payment Due"), (30, 234, "99.00 Dr"),
        *((x, 278, text) for x, text in labels),
        *((x, 292, text) for x, text in zip(xs, values)),
        (479, 292, "over years"),
        (30, 340, "01/01/2030"), (90, 340, "SHOP"), (544, 340, "12.00 Dr"),
    ]


def _cashback_sbi(values):
    return [
        (322, 101, "*Total Amount Due ( ` )"), (340, 119, "77.00"),
        (184, 274, "ACCOUNT SUMMARY"), (250, 298, "Additions"), (124, 303, "Payments,"),
        (30, 308, "Previous Balance"), (112, 308, "Reversals & other"), (357, 308, "Total Outstanding"),
        (191, 311, "Purchases & Other"), (279, 311, "Fee, Taxes &"),
        (51, 318, "( ` )"), (130, 318, "Credits ( ` )"), (212, 318, "Debits"), (274, 318, "Interest Charges"),
        *((x, 338, text) for x, text in zip((42, 124, 205, 287, 371), values)),
        (20, 480, "Total Outstanding is the balance on the"),
    ]


def _swiggy_hdfc(values):
    return [
        (156, 220, "PAYMENTS/CREDITS"), (258, 220, "PURCHASES/DEBIT"),
        (40, 224, "PREVIOUS STATEMENT DUES"), (354, 224, "FINANCE CHARGES"), (446, 224, "TOTAL AMOUNT DUE"),
        (171, 229, "RECEIVED"), (254, 229, "(Current Billing Cycle)"), (133, 243, "_"),
        *((x, 246, text) for x, text in zip((65, 167, 268, 372, 446), values)),
        (233, 246, "+"), (334, 246, "+"), (424, 246, "="),
    ]


def _amazon_pay_icici(values):
    due, *rest = values
    return [
        (205, 251, "STATEMENT SUMMARY"),
        (81, 272, "Total Amount due"), (221, 272, "Previous Balance"), (306, 272, "Purchases / Charges"),
        (404, 272, "Cash Advances"), (488, 272, "Payments / Credits"),
        (189, 280, "="), (285, 280, "+"), (378, 280, "+"), (471, 280, "-"),
        (94, 286, due), *((x, 290, text) for x, text in zip((234, 324, 418, 502), rest)),
        (73, 311, "Minimum Amount due"), (96, 325, "`55.00"),
    ]


def _yes_bank_savings(values):
    labels = ("Opening Balance:", "Total Deposits:", "Total Withdrawals:", "Closing Balance:")
    return [
        (46, 159, "31-Jan-2030"), (400, 159, "15.00"), (466, 159, "0.00"),
        *((x, 185, text) for x, text in zip((50, 184, 298, 420), labels)),
        *((x, 185, text) for x, text in zip((125, 245, 378, 500), values)),
    ]


def _axis_bank_savings(values):
    opening, closing, withdrawals, deposits = values
    return [
        (431, 240, "Total"), (511, 240, closing),
        (24, 337, "Date"), (94, 337, "Transaction Details"), (354, 337, "Withdrawal"), (453, 337, "Deposits"),
        (539, 337, "Balance"),
        (123, 353, "Opening Balance"), (540, 353, opening),
        (24, 361, "01-01-2030"), (94, 361, "SHOP"), (380, 361, "3.00"), (540, 361, "4.00"),
        (125, 369, "Closing Balance"), (540, 369, closing),
        (287, 384, "Total"), (370, 384, withdrawals), (460, 384, deposits),
    ]


def _sbi_row(y, credit, debit, balance):
    return [
        (19, y, "02-01-30"), (62, y, "UPI/1/A SHOP"), (367, y, "-"),
        (411, y, credit), (480, y, debit), (547, y, balance),
    ]


# The first balance is a paisa off, as the bank's can be. The second row's description wraps.
SBI_ROWS = [*_sbi_row(504, "100.50", "0", "4100.61"), (62, 517, "UPI/2/B"), *_sbi_row(524, "0", "600.01", "3500.60")]


def _sbi_savings(values, rows=None):
    opening, closing, overview = values
    return [
        (35, 124, "Transaction Accounts*"), (144, 124, "SAVING ACCOUNT"), (265, 124, "INR"),
        (339, 124, "1"), (419, 124, "0"), (502, 124, overview),
        (12, 489, "Your"), (29, 489, "null"), (45, 489, "Opening"), (82, 489, "null"),
        (100, 489, "Balance on 01-01-30:"), (200, 489, opening), (358, 489, "null"), (428, 489, "null"),
        (24, 474, "Date"), (126, 474, "Transaction Reference"), (397, 474, "Credit"), (468, 474, "Debit"),
        (532, 474, "Balance"),
        *(rows if rows is not None else SBI_ROWS),
        (12, 564, "Your"), (31, 564, "Closing"), (65, 564, "Balance on 31-01-30:"), (180, 564, closing),
    ]


# parser: (builder, printed values, opening, closing, debits, credits)
LAYOUTS = {
    "axis_atlas": (
        _axis_atlas,
        ("1,000.50 Dr", "900.00", "100.50", "123,456.70", "10.00", "5.30", "123,472.00 Dr"),
        "1000.50", "123472.00", "123472.00", "1000.50",
    ),
    "cashback_sbi": (_cashback_sbi, ("800.40", "810.00", "1,200.00", "20.00", "1,210.00"), "800.40", "1210.00", "1220.00", "810.00"),
    "swiggy_hdfc": (
        _swiggy_hdfc, ("C2,000.30", "C2,100.00", "C1,500.30", "C0.00", "C1,401.00"), "2000.30", "1401.00", "1500.30", "2100.00",
    ),
    "amazon_pay_icici": (
        _amazon_pay_icici, ("`1,10,250.00", "`500.00", "`1,10,000.00", "`250.00", "`500.00"), "500.00", "110250.00", "110250.00", "500.00",
    ),
    "yes_bank_savings": (
        _yes_bank_savings, ("1,00,000.10", "2,500.00", "1,000.05", "1,01,500.05"), "100000.10", "101500.05", "1000.05", "2500.00",
    ),
    "axis_bank_savings": (
        _axis_bank_savings, ("1,000.00", "1,02,400.00", "600.00", "1,02,000.00"), "1000.00", "102400.00", "600.00", "102000.00",
    ),
    "sbi_savings": (_sbi_savings, ("4000.10", "3500.60", "3500.60"), "4000.10", "3500.60", "600.01", "100.50"),
}
CARDS = ("axis_atlas", "cashback_sbi", "swiggy_hdfc", "amazon_pay_icici")


@pytest.fixture
def pdf(tmp_path):
    def build(*pages, **save_options):
        path = tmp_path / "statement.pdf"
        with fitz.open() as doc:
            for items in pages:
                page = doc.new_page()
                for x, y, text in items:
                    page.insert_text((x, y), text, fontsize=6)
            doc.save(path, **save_options)
        return path

    return build


def _changed(parser, position, value):
    build, values, *_ = LAYOUTS[parser]
    values = list(values)
    values[position] = value
    return build(values)


def test_every_parser_has_a_layout():
    assert set(LAYOUTS) == PARSER_KEYS


@pytest.mark.parametrize("parser", LAYOUTS)
def test_reads_totals(pdf, parser):
    build, values, *expected = LAYOUTS[parser]
    kind = "card" if parser in CARDS else "savings"
    cover = [(50, 100, "A cover page about your Previous Balance and Total Amount Due")]
    assert read_totals(pdf(cover, build(values)), parser) == Totals(kind, *map(Decimal, expected))


@pytest.mark.parametrize("parser", LAYOUTS)
def test_unrecognised_layout_returns_none(pdf, parser):
    page = [(50, 100, "Statement of account"), (50, 120, "Balance brought forward"), (300, 120, "1,234.00")]
    assert read_totals(pdf(page), parser) is None


@pytest.mark.parametrize("parser", LAYOUTS)
@pytest.mark.parametrize("value", ["", "7.77", "n/a"])
def test_missing_or_inconsistent_value_returns_none(pdf, parser, value):
    build, values, *_ = LAYOUTS[parser]
    for position in range(len(values)):
        if parser == "sbi_savings" and position == 0 and value == "7.77":
            continue  # see test_sbi_savings_movements
        assert read_totals(pdf(_changed(parser, position, value)), parser) is None, position


@pytest.mark.parametrize("parser", LAYOUTS)
def test_two_different_summaries_return_none(pdf, parser):
    build, values, *_ = LAYOUTS[parser]
    other = ["0.00"] * len(values)
    assert read_totals(pdf(build(other)), parser) is not None
    assert read_totals(pdf(build(values), build(other)), parser) is None


@pytest.mark.parametrize("parser", CARDS)
def test_repeated_card_summary_is_read_once(pdf, parser):
    build, values, *_ = LAYOUTS[parser]
    assert read_totals(pdf(build(values), build(values)), parser) is not None


@pytest.mark.parametrize("parser,values,opening,closing", [
    ("axis_atlas", ("200.00 Cr", "0.00", "0.00", "50.00", "0.00", "0.00", "150.00 Cr"), "-200.00", "-150.00"),
    ("cashback_sbi", ("200.00 CR", "0.00", "50.00", "0.00", "150.00CR"), "-200.00", "-150.00"),
    ("swiggy_hdfc", ("C-200.00", "C0.00", "C50.00", "C0.00", "-C150.00"), "-200.00", "-150.00"),
    ("amazon_pay_icici", ("`150.00 CR", "`200.00 CR", "`50.00", "`0.00", "`0.00"), "-200.00", "-150.00"),
    ("yes_bank_savings", ("-200.00", "50.00", "0.00", "-150.00"), "-200.00", "-150.00"),
    ("axis_bank_savings", ("200.00 Dr", "150.00 Dr", "0.00", "50.00"), "-200.00", "-150.00"),
])
def test_negative_balance(pdf, parser, values, opening, closing):
    totals = read_totals(pdf(LAYOUTS[parser][0](values)), parser)
    assert (totals.opening, totals.closing) == (Decimal(opening), Decimal(closing))


@pytest.mark.parametrize("parser,values,readable", [
    # Rounded to a whole rupee by the bank
    ("cashback_sbi", ("100.37", "0.00", "50.00", "0.00", "150.00"), True),
    ("cashback_sbi", ("100.37", "0.00", "50.00", "0.00", "151.00"), False),
    ("cashback_sbi", ("100.37", "0.00", "50.00", "0.00", "150.40"), False),
    # This bank does not round
    ("axis_atlas", ("100.37 Dr", "0.00", "0.00", "50.00", "0.00", "0.00", "150.00 Dr"), False),
])
def test_only_the_banks_own_rounding_is_allowed(pdf, parser, values, readable):
    assert (read_totals(pdf(LAYOUTS[parser][0](values)), parser) is not None) is readable


@pytest.mark.parametrize("values,rows,debits,credits", [
    (("70.00", "70.00", "70.00"), [], "0", "0"),
    # A row is missing, so the balances do not follow on
    (("4000.10", "3500.60", "3500.60"), _sbi_row(504, "100.50", "0", "4100.60"), None, None),
    # Nothing readable, although the balance is flat
    (("70.00", "70.00", "70.00"), _sbi_row(504, "5.00", "?", "75.00"), None, None),
    (("70.00", "70.00", "70.00"), [(480, 504, "5.00"), (547, 504, "65.00")], None, None),
    # The opening balance is not the one the rows start from
    (("7.77", "3500.60", "3500.60"), None, None, None),
])
def test_sbi_savings_movements(pdf, values, rows, debits, credits):
    totals = read_totals(pdf(_sbi_savings(values, rows)), "sbi_savings")
    assert (totals.debits, totals.credits) == (debits and Decimal(debits), credits and Decimal(credits))


def test_axis_savings_table_over_two_pages(pdf):
    build, values, *expected = LAYOUTS["axis_bank_savings"]
    items = build(values)
    first, second = [i for i in items if i[1] < 365], [i for i in items if i[1] >= 365]
    totals = read_totals(pdf(first, second), "axis_bank_savings")
    assert totals == Totals("savings", *map(Decimal, expected))


def test_locked_or_damaged_pdf_returns_none(pdf, tmp_path):
    build, values, *_ = LAYOUTS["axis_atlas"]
    locked = pdf(build(values), encryption=fitz.PDF_ENCRYPT_AES_256, user_pw="u", owner_pw="o")
    assert read_totals(locked, "axis_atlas") is None
    damaged = tmp_path / "damaged.pdf"
    damaged.write_bytes(b"not a pdf")
    assert read_totals(damaged, "axis_atlas") is None


def test_pymupdf_error_returns_none(pdf, monkeypatch):
    def fail(*args, **kwargs):
        raise fitz.mupdf.FzErrorFormat("broken page")

    path = pdf(_axis_atlas(LAYOUTS["axis_atlas"][1]))
    monkeypatch.setattr(fitz.Page, "get_text", fail)
    assert read_totals(path, "axis_atlas") is None


def test_unknown_parser_returns_none(pdf):
    assert read_totals(pdf(_axis_atlas(LAYOUTS["axis_atlas"][1])), "some_other_bank") is None
