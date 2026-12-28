from __future__ import annotations

from typing import Dict, Optional
from src.services.email_ingestion.parsers.base import BaseAlertParser


class BankParserRegistry:
    """Maps an account's parser_key to its alert email parser.
    Populated lazily on first use so import order doesn't matter.
    """

    def __init__(self):
        self._registry: Dict[str, BaseAlertParser] = {}

    def _build(self):
        if self._registry:
            return
        from src.services.email_ingestion.parsers.cashback_sbi import CashbackSBIParser
        from src.services.email_ingestion.parsers.swiggy_hdfc import SwiggyHDFCParser
        from src.services.email_ingestion.parsers.amazon_icici import AmazonICICIParser
        from src.services.email_ingestion.parsers.axis_atlas import AxisAtlasParser
        from src.services.email_ingestion.parsers.axis_savings import AxisSavingsParser
        from src.services.email_ingestion.parsers.yes_bank_savings import YesBankSavingsParser

        # Keys are ALERT_PARSER_KEYS from src/services/accounts/keys.py.
        self._registry = {
            "amazon_pay_icici": AmazonICICIParser(),
            "axis_atlas": AxisAtlasParser(),
            "axis_bank_savings": AxisSavingsParser(),
            "cashback_sbi": CashbackSBIParser(),
            "swiggy_hdfc": SwiggyHDFCParser(),
            "yes_bank_savings": YesBankSavingsParser(),
        }

    def get_parser(self, parser_key: Optional[str]) -> Optional[BaseAlertParser]:
        """Return the parser for this key, or None if there is none."""
        self._build()
        return self._registry.get(parser_key)


# Singleton used by the ingestion service
parser_registry = BankParserRegistry()
