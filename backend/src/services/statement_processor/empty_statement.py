"""
Recognise a statement with no transactions from the PDF's own text.

"Extraction returned no rows" is also what a failed or garbled extraction looks
like, so it proves nothing. A statement counts as empty only when the bank's
printed summary says so: zero withdrawal and deposit totals, an unchanged
balance, and no rows between them. Anything unrecognised is treated as not empty.
"""

import re
from pathlib import Path
from typing import Union

import fitz  # PyMuPDF

from src.utils.logger import get_logger
from src.utils.pdf_lock import uses_pdf

logger = get_logger(__name__)

_AMOUNT = r"(-?[\d,]+\.\d{2})"

# One pattern per parser whose empty-statement layout has been seen. The groups
# are opening balance, closing balance, total withdrawals and total deposits.
_EMPTY_SUMMARY_PATTERNS = {
    "axis_bank_savings": re.compile(
        rf"Opening Balance {_AMOUNT} Closing Balance {_AMOUNT} Total {_AMOUNT} {_AMOUNT}",
        re.IGNORECASE,
    ),
}


@uses_pdf
def is_empty_statement(pdf_path: Union[str, Path], parser_key: str) -> bool:
    """True only if the unlocked PDF's own summary shows there were no transactions."""
    pattern = _EMPTY_SUMMARY_PATTERNS.get(parser_key)
    if pattern is None:
        return False

    try:
        with fitz.open(str(pdf_path)) as doc:
            if doc.needs_pass:
                return False
            text = " ".join(" ".join(page.get_text() for page in doc).split())
    except Exception:
        logger.warning(f"Could not read {Path(pdf_path).name} to check whether it is empty", exc_info=True)
        return False

    summaries = pattern.findall(text)
    # A PDF can cover several accounts; each opening balance needs its own empty summary.
    if not summaries or len(summaries) != text.lower().count("opening balance"):
        return False

    for summary in summaries:
        opening, closing, withdrawals, deposits = (float(v.replace(",", "")) for v in summary)
        if opening != closing or withdrawals or deposits:
            return False
    return True
