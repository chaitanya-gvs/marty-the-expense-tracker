import pytest
from src.services.email_ingestion.parsers.base import BaseAlertParser
from src.services.email_ingestion.parsers import BankParserRegistry
from src.services.accounts.keys import ALERT_PARSER_KEYS


def test_base_parser_is_abstract():
    with pytest.raises(TypeError):
        BaseAlertParser()


def test_registry_has_a_parser_for_every_alert_parser_key():
    registry = BankParserRegistry()
    for key in ALERT_PARSER_KEYS:
        assert registry.get_parser(key) is not None, key


def test_registry_returns_none_without_a_parser():
    registry = BankParserRegistry()
    assert registry.get_parser(None) is None
    assert registry.get_parser("sbi_savings") is None
