"""The Cashback SBI prompt must not drop undated fee/tax lines (forex markup, IGST).

SBI prints these lines without a date, under a dated row. A prompt that says "only rows with a valid
date" makes the model skip them, silently losing real charges (Nov 2026 statement: markup + IGST).
"""
from src.services.statement_processor.schemas import CashbackSBICreditCard


def _prompt():
    return CashbackSBICreditCard.model_fields["table"].description


def test_prompt_no_longer_requires_a_date_on_every_row():
    assert "valid date and a non-zero amount" not in _prompt()


def test_prompt_asks_for_undated_fee_and_tax_lines():
    p = _prompt()
    assert "FORGN CURR MARKUP" in p and "IGST" in p
    assert "nearest dated row above" in p
