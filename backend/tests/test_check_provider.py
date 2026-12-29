"""
Trying a provider on the latest statement of each account.

Storage and the model are faked, the PDFs are synthetic and every amount is made
up. Saving the CSV, standardizing and checking are the real code.
"""
import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from scripts import check_provider
from src.services.database_manager.operations import AccountOperations
from src.services.statement_processor.model_extractor import ModelExtractor
from tests.test_replay_reconciliation import SECRET, TODAY, FakeStorage, _pdf

PARSER = "yes_bank_savings"
ACCOUNTS = [{"slug": slug, "parser_key": PARSER} for slug in ("first", "second", "third", "fourth")]
# Adds up to the totals the synthetic PDF prints.
TABLE = "\n".join([
    "| Date | Description | Withdrawals | Deposits |",
    "|---|---|---|---|",
    f"| 05/01/2026 | {SECRET} | 100.00 | |",
    f"| 06/01/2026 | {SECRET} | | 300.00 |",
])


class FakeExtractor(ModelExtractor):
    """A model's reply, parsed and saved by the real extractor code."""

    provider = "fake"
    model = None

    def __init__(self, costs, table=TABLE):
        self.costs, self.table = list(costs), table
        self.seen: list[Path] = []
        self.saved: list[Path] = []

    def _extract(self, pdf_path, parser_key):
        self.seen.append(pdf_path)
        cost = self.costs[len(self.seen) - 1]
        if self.table is None:
            return {"success": False, "error": SECRET, "error_kind": "bad_response", "cost_usd": cost}
        return {"success": True, "table_data": self.table, "cost_usd": cost}

    def _save_csv(self, *args, **kwargs):
        path = super()._save_csv(*args, **kwargs)
        self.saved.append(Path(path))
        return path


class ReadOnlyStorage(FakeStorage):
    def upload_file(self, *args, **kwargs):
        raise AssertionError("nothing may be uploaded")


def _statements(*slugs, month="2026-01", day="20260203"):
    return {f"{month}/unlocked_statements/{slug}_{day}.pdf": _pdf() for slug in slugs}


@pytest.fixture(autouse=True)
def no_database(monkeypatch):
    """Accounts are looked up in memory, and any write to the database fails the test."""
    by_slug = {account["slug"]: account for account in ACCOUNTS}
    monkeypatch.setattr(AccountOperations, "get_account_by_slug", AsyncMock(side_effect=by_slug.get))
    for name in ("execute", "commit", "flush", "merge"):
        monkeypatch.setattr(AsyncSession, name, AsyncMock(side_effect=AssertionError("database used")))


def _run(capsys, files, extractor, accounts=ACCOUNTS, max_usd=2.0, **kwargs):
    storage = ReadOnlyStorage(files)
    code = asyncio.run(check_provider.run(
        storage, extractor, accounts, max_usd=max_usd, today=TODAY, **kwargs
    ))
    return code, capsys.readouterr().out, storage


def test_matching_statement(capsys):
    code, out, _ = _run(capsys, _statements("first"), FakeExtractor([0.25]))
    assert code == 0
    assert "first 20260203 matched rows=2 debit=0.00 credit=0.00 net=0.00 cost=$0.2500 total=$0.2500" in out
    assert "1/1 matched" in out


def test_only_the_latest_statement_of_each_account(capsys):
    files = _statements("first", month="2025-12", day="20260103") | _statements("first") | _statements(
        "first", day="20260209"
    ) | _statements("second", month="2025-11", day="20251203")
    extractor = FakeExtractor([0.1, 0.1])
    _, out, _ = _run(capsys, files, extractor)
    assert [p.name for p in extractor.seen] == ["first_20260209.pdf", "second_20251203.pdf"]


def test_banks_limits_the_accounts(capsys):
    extractor = FakeExtractor([0.1])
    _run(capsys, _statements("first", "second"), extractor, banks=["second"])
    assert [p.name for p in extractor.seen] == ["second_20260203.pdf"]


def test_unknown_bank_is_refused_before_any_call(capsys):
    extractor = FakeExtractor([])
    code, out, _ = _run(capsys, _statements("first"), extractor, banks=["nope"])
    assert code == 2 and not extractor.seen
    assert "nope" in out


def test_stops_at_cap(capsys):
    # 0.6 spent, largest 0.6: a second call could pass 1.0.
    extractor = FakeExtractor([0.6, 0.6])
    code, out, _ = _run(capsys, _statements("first", "second"), extractor, max_usd=1.0)
    assert len(extractor.seen) == 1 and code == 1
    assert "Stopped" in out and "1 not tried" in out


def test_cap_allows_reaching_it_exactly(capsys):
    extractor = FakeExtractor([0.5, 0.5, 0.5])
    _run(capsys, _statements("first", "second", "third"), extractor, max_usd=1.0)
    assert len(extractor.seen) == 2


def test_cap_counts_failed_calls_and_uses_the_largest_cost(capsys):
    extractor = FakeExtractor([0.5, 0.1, 0.1], table=None)
    _, out, _ = _run(capsys, _statements("first", "second", "third", "fourth"), extractor, max_usd=1.0)
    assert len(extractor.seen) == 2  # 0.6 + 0.5 would pass 1.0
    assert "failed (bad_response)" in out and "total=$0.6000" in out
    assert SECRET not in out


def test_no_cost_reported_stops_after_max_calls(capsys):
    extractor = FakeExtractor([None, None, None])
    _, out, _ = _run(capsys, _statements("first", "second", "third"), extractor, max_calls=2)
    assert len(extractor.seen) == 2
    assert "No cost was reported" in out and "cost=unknown" in out


def test_mismatch_prints_no_description(capsys):
    table = "\n".join(TABLE.splitlines()[:3])
    code, out, _ = _run(capsys, _statements("first"), FakeExtractor([0.1], table=table))
    assert code == 1
    assert "mismatch rows=1 debit=0.00 credit=300.00 net=300.00" in out
    assert SECRET not in out


def test_old_filename_uses_the_one_account_with_that_parser(capsys):
    accounts = [{"slug": "first", "parser_key": PARSER}]
    code, out, _ = _run(capsys, _statements(PARSER), FakeExtractor([0.1]), accounts=accounts)
    assert code == 0 and "first 20260203 matched" in out


def test_writes_nothing(capsys, caplog):
    extractor = FakeExtractor([0.1])
    code, out, storage = _run(capsys, _statements("first"), extractor)
    assert code == 0  # the database and uploads would have raised
    temporary = [*storage.downloaded_to, *extractor.seen, *extractor.saved]
    assert extractor.saved and not any(p.exists() or p.parent.exists() for p in temporary)
    assert SECRET not in out + caplog.text


def test_accounts_without_a_statement_are_printed(capsys):
    code, out, _ = _run(capsys, _statements("first"), FakeExtractor([0.1]))
    assert code == 0
    for slug in ("second", "third", "fourth"):
        assert f"{slug} no statement" in out
    assert "3 without a statement" in out


@pytest.mark.parametrize("found", [("first",), ()], ids=["other-found", "none-found"])
def test_named_bank_without_a_statement_is_not_success(capsys, found):
    code, out, _ = _run(capsys, _statements(*found), FakeExtractor([0.1]), banks=["first", "second"])
    assert code == 1
    assert "second no statement" in out and "third" not in out


def test_nothing_to_check(capsys):
    code, out, _ = _run(capsys, {}, FakeExtractor([]))
    assert code == 1 and "No statements found" in out


@pytest.mark.parametrize("argv", [
    ["--provider", "openai", "--max-usd", "0"],
    ["--provider", "openai", "--max-calls", "0"],
    ["--provider", "openai", "--months", "0"],
    ["--provider", "openai", "--max-usd", "nan"],
])
def test_bad_limits_are_refused(argv):
    with pytest.raises(SystemExit):
        check_provider.main(argv)
