"""Accounts are dispatched by slug and parser key, never by nickname or sender alone."""
from contextlib import ExitStack
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from sqlalchemy import text

from src.services.accounts.resolver import (
    AmbiguousAccountError,
    NoAccountError,
    resolve_statement_account,
)
from src.services.database_manager.connection import get_session_factory
from src.services.database_manager.operations import AccountOperations, StatementLogOperations
from src.services.email_ingestion.alert_ingestion_service import AlertIngestionService
from src.services.orchestrator.transaction_standardizer import TransactionStandardizer
from src.services.statement_processor.pdf_unlocker import PDFUnlocker
from src.utils import secret_box
from src.utils.settings import get_settings


def _card(nickname, **fields):
    return {
        "id": nickname, "nickname": nickname, "statement_sender": "cc@bank.in",
        "statement_match": None, "is_active": True, **fields,
    }


card_a = _card("Card A", statement_match="1234")
card_b = _card("Card B", statement_match="Neo")


def test_single_account_for_sender_needs_no_match():
    assert resolve_statement_account([card_a], "cc@bank.in", "any", "s.pdf") is card_a


def test_an_account_without_a_sender_matches_no_sender_not_even_an_empty_one():
    cash = _card("Cash", statement_sender="")
    for sender in ("", "  ", "cc@bank.in"):
        with pytest.raises(NoAccountError):
            resolve_statement_account([cash], sender, "any", "s.pdf")


def test_sender_is_matched_exactly_within_a_comma_separated_list():
    card = _card("Listed", statement_sender="old@bank.in, CC@bank.in")
    assert resolve_statement_account([card], "cc@bank.in", "any", "s.pdf") is card
    with pytest.raises(NoAccountError):
        resolve_statement_account([card], "c@bank.in", "any", "s.pdf")


def test_shared_sender_uses_statement_match_case_insensitively():
    assert resolve_statement_account([card_a, card_b], "cc@bank.in", "Your NEO statement", "s.pdf") is card_b
    assert resolve_statement_account([card_a, card_b], "cc@bank.in", "Statement", "XX1234.pdf") is card_a


def test_shared_sender_without_unique_match_raises():
    for subject in ("Statement", "Neo 1234"):
        with pytest.raises(AmbiguousAccountError) as error:
            resolve_statement_account([card_a, card_b], "cc@bank.in", subject, "s.pdf")
        assert "Card A" in str(error.value) and "Card B" in str(error.value)


def test_inactive_account_is_not_a_candidate():
    closed = _card("Closed", is_active=False)
    assert resolve_statement_account([closed, card_a], "cc@bank.in", "any", "s.pdf") is card_a


async def _insert(slug, *, nickname=None, parser_key=None, sender=None, password="pw",
                  alert_sender=None, match=None, last_statement_date=None):
    async with get_session_factory()() as session:
        result = await session.execute(
            text("""
                INSERT INTO accounts (account_number, account_type, bank_name, nickname, slug,
                    parser_key, statement_sender, statement_password, alert_sender,
                    statement_match, last_statement_date, is_active)
                VALUES ('1', 'credit_card', 'Bank', :nickname, :slug, :parser_key, :sender,
                    :password, :alert_sender, :match, :last_statement_date, true)
                RETURNING id
            """),
            {
                "nickname": nickname or slug, "slug": slug, "parser_key": parser_key,
                "sender": sender or f"{slug}@bank.in", "password": password,
                "alert_sender": alert_sender, "match": match,
                "last_statement_date": last_statement_date,
            },
        )
        account_id = str(result.scalar_one())
        await session.commit()
        return account_id


async def test_account_without_parser_is_not_searched(scratch_db):
    await _insert("old", parser_key="axis_atlas", sender="old@bank.in",
                  last_statement_date=date(2026, 11, 30))
    await _insert("new", sender="new@bank.in")

    assert await AccountOperations.get_all_statement_senders() == ["old@bank.in"]
    assert (await AccountOperations.get_statement_account_date_stats())["null_count"] == 0


def _atlas_df():
    return pd.DataFrame([{
        "Date": "03/11/2026", "Transaction Details": "COFFEE",
        "Amount (Rs.)": "120.00 Dr", "Marchant Category": "Food",
    }])


async def test_new_axis_card_is_not_processed_as_atlas(scratch_db):
    await _insert("axis_neo", nickname="Axis Neo Credit Card")
    standardizer = TransactionStandardizer()

    for slug in ("axis_neo", "axis_unknown"):
        df = await standardizer.process_with_dynamic_method(_atlas_df(), slug, f"{slug}_20261201.csv")
        assert df.empty


async def test_standardizer_follows_parser_key_not_nickname_or_slug(scratch_db):
    await _insert("sbi", nickname="SBI", parser_key="sbi_savings")
    standardizer = TransactionStandardizer()
    called = []

    def record(df, filename, account_name=None):
        called.append(account_name)
        return pd.DataFrame()

    standardizer.process_sbi_savings = record
    await standardizer.process_with_dynamic_method(_atlas_df(), "sbi", "sbi_20261201.csv")

    assert called == ["SBI"]


def test_process_csv_file_uses_parser_key_not_filename(tmp_path):
    csv = tmp_path / "axis_neo_20261201.csv"
    _atlas_df().to_csv(csv, index=False)
    standardizer = TransactionStandardizer()

    assert len(standardizer.process_csv_file(csv, "axis_atlas")) == 1
    assert standardizer.process_csv_file(csv, None).empty
    assert standardizer.process_csv_file(csv, "nope").empty


def test_unlocked_filename_uses_slug():
    unlocker = PDFUnlocker()
    name = unlocker._generate_normalized_unlocked_filename("sbi_20261201_locked.pdf", account_slug="sbi")
    assert name == "sbi_20261201.pdf"
    assert unlocker._generate_normalized_unlocked_filename("axis_20261201_locked.pdf") == "axis_20261201_locked.pdf"


def test_extractor_picks_schema_by_parser_key_and_names_csv_by_slug(tmp_path):
    from src.services.statement_processor.document_extractor import DocumentExtractor

    pdf = tmp_path / "sbi_20261201.pdf"
    pdf.write_bytes(b"%PDF")
    extractor = DocumentExtractor.__new__(DocumentExtractor)
    extractor.client = MagicMock()
    extractor.client.parse.return_value = MagicMock(markdown="m", chunks=[])
    extractor.client.extract.return_value = MagicMock(extraction={"table": "| Date |\n|---|\n| 01-11-26 |"})

    with patch("src.services.statement_processor.document_extractor.PDFPageFilter") as page_filter:
        page_filter.return_value.filter_transaction_pages.return_value = (pdf, [])
        result = extractor.extract_from_pdf(str(pdf), "sbi_savings", "sbi")

    assert result["extraction_schema"] == "SBISavingsAccount"
    assert page_filter.return_value.filter_transaction_pages.call_args.args[1] == "sbi_savings"
    assert Path(result["saved_path"]).name == "sbi_20261201.csv"
    assert extractor.extract_from_pdf(str(pdf), None, "sbi")["success"] is False


async def _log_row(key, account_id, status, sender="cc@bank.in"):
    await StatementLogOperations.upsert_log({
        "normalized_filename": key, "account_id": account_id, "sender_email": sender,
        "statement_month": "2026-11", "status": status,
    })


async def test_one_finished_card_does_not_finish_the_sender(scratch_db):
    id_a = await _insert("a", sender="cc@bank.in")
    id_b = await _insert("b", sender="cc@bank.in")
    await _log_row("a_20261201", id_a, "db_inserted")

    assert await StatementLogOperations.check_accounts_complete([id_a, id_b], "2026-11") is False

    await _log_row("b_20261201", id_b, "downloaded")
    assert await StatementLogOperations.check_accounts_complete([id_a, id_b], "2026-11") is False

    await StatementLogOperations.update_status("b_20261201", "db_inserted")
    assert await StatementLogOperations.check_accounts_complete([id_a, id_b], "2026-11") is True
    assert await StatementLogOperations.check_accounts_complete([id_a, id_b], "2026-10") is False
    assert await StatementLogOperations.check_accounts_complete([], "2026-11") is False


async def test_alert_account_without_parser_is_not_an_error(scratch_db):
    await _insert("new", alert_sender="alerts@bank.in")
    events = []

    result = await AlertIngestionService(event_callback=events.append).run()

    assert result["errors"] == 0 and result["processed"] == 0
    assert [(e["event"], e["level"]) for e in events] == [("email_ingestion_account_skipped", "info")]


# ---------------------------------------------------------------------------
# Statement download: one account per email
# ---------------------------------------------------------------------------

_WORKFLOW = "src.services.orchestrator.statement_workflow"


@pytest.fixture
def make_workflow(tmp_path, monkeypatch, scratch_db):
    """A StatementWorkflow with no Gmail, GCS, LandingAI or Splitwise behind it."""
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.delenv("MARTY_SECRET_KEY", raising=False)
    get_settings.cache_clear()

    with ExitStack() as patches:
        for name in ("open_mail_client", "get_storage", "PDFUnlocker", "SplitwiseService"):
            patches.enter_context(patch(f"{_WORKFLOW}.{name}"))

        def build(emails, events):
            from src.services.orchestrator.statement_workflow import StatementWorkflow

            workflow = StatementWorkflow(account_ids=["primary"], event_callback=events.append)
            workflow.temp_dir = tmp_path
            workflow.document_extractor = MagicMock()
            client = MagicMock()
            client.search_emails_by_date_range.return_value = [{"id": str(i)} for i in range(len(emails))]
            client.get_email_content.side_effect = lambda email_id: {
                "subject": emails[int(email_id)], "date": "Tue, 01 Dec 2026 10:00:00 +0530",
                "attachments": [{"filename": "statement.pdf", "attachment_id": email_id}],
            }
            client.download_attachment.return_value = b"%PDF"
            workflow.email_clients = {"primary": client}
            workflow.pdf_unlocker.unlock_pdf_with_password.return_value = {"success": True}
            return workflow

        yield build


async def test_each_email_gets_its_own_account(make_workflow):
    ids = {}
    for slug, parser_key, match, password in (
        ("atlas", "axis_atlas", "Atlas", "atlas-secret"),
        ("swiggy", "swiggy_hdfc", "Swiggy", "swiggy-secret"),
        ("neo", None, "Neo", "neo-secret"),
    ):
        ids[slug] = await _insert(slug, parser_key=parser_key, match=match, sender="cc@bank.in",
                                  password=secret_box.encrypt(password))
    events = []
    workflow = make_workflow(["Atlas statement", "Swiggy statement", "Neo statement", "A statement"], events)

    statements = await workflow._download_statements_from_sender("cc@bank.in", "2026/11/01", "2026/12/05")

    # Both cards survive same-month dedup, under their own slugs.
    by_slug = {s["account_slug"]: s for s in statements}
    assert sorted(by_slug) == ["atlas", "swiggy"]
    for slug, parser_key in (("atlas", "axis_atlas"), ("swiggy", "swiggy_hdfc")):
        statement = by_slug[slug]
        assert statement["normalized_filename"] == f"{slug}_20261201_locked.pdf"
        assert (statement["account_id"], statement["parser_key"]) == (ids[slug], parser_key)

        await workflow._unlock_pdf_async(Path("x.pdf"), statement["account_id"], slug)
        call = workflow.pdf_unlocker.unlock_pdf_with_password.call_args
        assert call.args[1] == f"{slug}-secret" and call.kwargs == {"account_slug": slug}

        extract = workflow.document_extractor.extract_from_pdf
        extract.return_value = {"success": False, "error": "offline"}
        await workflow._process_statement_extraction(statement, override=True)
        assert (extract.call_args.kwargs["parser_key"], extract.call_args.kwargs["account_slug"]) == (parser_key, slug)

        workflow.cloud_storage.upload_file.return_value = {"success": True}
        cloud_path = await workflow._upload_unlocked_statement_to_cloud(statement, {})
        assert cloud_path == f"2026-11/unlocked_statements/{slug}_20261201.pdf"

    warnings = [e["message"] for e in events if e["level"] == "warning"]
    assert len(warnings) == 2
    assert "neo" in warnings[0]
    assert "atlas" in warnings[1] and "swiggy" in warnings[1]
    assert "secret" not in str(events) + str(statements)
    logged = await StatementLogOperations.get_by_month("2026-11")
    assert {(row["normalized_filename"], str(row["account_id"])) for row in logged} == {
        ("atlas_20261201", ids["atlas"]), ("swiggy_20261201", ids["swiggy"]),
    }
