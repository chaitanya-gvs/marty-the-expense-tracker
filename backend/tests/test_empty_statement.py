"""
A statement with no transactions is marked done; a failed extraction is not.
Run from backend/ with: poetry run pytest tests/test_empty_statement.py -v
(the database tests need the scratch Postgres, see conftest.scratch_db)
"""
from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

import fitz
import pandas as pd
import pytest

from src.services.database_manager.operations import StatementLogOperations
from src.services.orchestrator import statement_workflow as workflow_module
from src.services.orchestrator.statement_extractor_helper import StatementExtractorHelper
from src.services.statement_processor.document_extractor import DocumentExtractor
from src.services.statement_processor.empty_statement import is_empty_statement

HEADER = ["Date", "Transaction Details", "Chq No.", "Withdrawal", "Deposits", "Balance"]


def _block(opening="0.00", closing="0.00", withdrawals="0.00", deposits="0.00", rows=()):
    return [
        *HEADER,
        "Opening Balance", opening,
        *rows,
        "Closing Balance", closing,
        "Total", withdrawals, deposits,
    ]


def _pdf(path, lines, **save_options):
    doc = fitz.open()
    page = doc.new_page()
    for number, line in enumerate(lines):
        page.insert_text((50, 40 + 14 * number), line)
    doc.save(str(path), **save_options)
    doc.close()
    return path


@pytest.mark.parametrize("balance", ["0.00", "12,345.67"])
def test_zero_totals_and_unchanged_balance_is_empty(tmp_path, balance):
    pdf = _pdf(tmp_path / "s.pdf", ["Total", "0.00", *_block(opening=balance, closing=balance)])

    assert is_empty_statement(pdf, "axis_bank_savings") is True


@pytest.mark.parametrize(
    "lines",
    [
        _block(closing="900.00", withdrawals="100.00",
               rows=["01/11/2026", "UPI/shop", "100.00", "900.00"]),
        # Money in and out that nets to nothing.
        _block(opening="500.00", closing="500.00", withdrawals="100.00", deposits="100.00"),
        _block(opening="500.00", closing="900.00"),
        # A row sits inside the block although the totals read zero.
        _block(rows=["01/11/2026", "UPI/shop", "100.00"]),
        # A second account in the same PDF has activity.
        [*_block(), *_block(closing="900.00", withdrawals="100.00", rows=["01/11/2026"])],
        ["Opening Balance", "0.00", "Closing Balance", "0.00"],
        ["garbled text"],
        [],
    ],
    ids=["rows", "nets-to-zero", "balance-moved", "stray-row", "second-account",
         "no-totals", "garbled", "no-text"],
)
def test_anything_short_of_proof_is_not_empty(tmp_path, lines):
    assert is_empty_statement(_pdf(tmp_path / "s.pdf", lines), "axis_bank_savings") is False


def test_unknown_layout_or_unreadable_file_is_not_empty(tmp_path):
    pdf = _pdf(tmp_path / "s.pdf", _block())
    locked = _pdf(tmp_path / "locked.pdf", _block(),
                  encryption=fitz.PDF_ENCRYPT_AES_256, user_pw="secret", owner_pw="owner")

    assert is_empty_statement(pdf, "amazon_pay_icici") is False
    assert is_empty_statement(locked, "axis_bank_savings") is False
    assert is_empty_statement(tmp_path / "missing.pdf", "axis_bank_savings") is False


def test_header_only_table_parses_to_nothing_without_a_traceback(caplog):
    table = "| Date | Transaction Details | Chq No | Withdrawal | Deposits |\n|---|---|---|---|---|"

    df = DocumentExtractor.__new__(DocumentExtractor)._parse_table_to_dataframe(table)

    assert df.empty
    assert not [r for r in caplog.records if r.exc_info]


def _helper(tmp_path, extractor, unlocked_path):
    """A helper whose standardizer always returns one debit of 100."""
    rows = pd.DataFrame([{"amount": 100.0, "transaction_type": "debit", "_skip_reason": None}])
    return StatementExtractorHelper(
        get_document_extractor=AsyncMock(return_value=extractor),
        cloud_storage=MagicMock(),
        transaction_standardizer=MagicMock(process_with_dynamic_method=AsyncMock(return_value=rows)),
        unlock_pdf_async=AsyncMock(return_value={"success": True, "unlocked_path": str(unlocked_path)}),
        check_unlocked_pdf_in_gcs=AsyncMock(return_value=None),
        check_statement_already_extracted=AsyncMock(return_value=False),
        temp_dir=tmp_path,
        emit=MagicMock(),
        log_extra=lambda: {},
    )


def _statement(month="11", account_id="acc-1"):
    return {
        "temp_file_path": "unused.pdf",
        "normalized_filename": f"axis_bank_savings_2026{month}14",
        "log_key": f"axis_bank_savings_2026{month}14",
        "account_id": account_id,
        "account_slug": "axis_bank_savings",
        "parser_key": "axis_bank_savings",
        "account_nickname": "Axis",
        "sender_email": "statements@bank.example",
        "email_date": f"2026-{int(month) + 1:02d}-14" if month != "12" else "2027-01-14",
    }


async def _log_row(log_key):
    await StatementLogOperations.upsert_log({"normalized_filename": log_key, "statement_month": "2026-11"})


async def _status(log_key):
    rows = await StatementLogOperations.get_by_month("2026-11")
    return next(r for r in rows if r["normalized_filename"] == log_key)


async def test_empty_statement_is_recorded_and_never_sent_for_extraction(scratch_db, tmp_path):
    statement = _statement()
    await _log_row(statement["log_key"])
    extractor = MagicMock()
    helper = _helper(tmp_path, extractor, _pdf(tmp_path / "s.pdf", _block()))

    result = await helper.process(statement)

    extractor.extract_from_pdf.assert_not_called()
    assert result["success"] and result["empty"] and not result.get("skipped")
    row = await _status(statement["log_key"])
    assert (row["status"], row["transaction_count"], row["last_error"]) == ("db_inserted", 0, None)
    assert await StatementLogOperations.check_already_extracted(statement["log_key"])
    assert (await helper.process(statement))["skipped"]


@pytest.mark.parametrize(
    "extraction",
    [{"success": False, "error": "boom"}, {"success": True}],
    ids=["failed", "no-csv"],
)
async def test_failed_extraction_of_non_empty_statement_is_not_done(scratch_db, tmp_path, extraction):
    statement = _statement()
    await _log_row(statement["log_key"])
    extractor = MagicMock()
    extractor.extract_from_pdf.return_value = dict(extraction)
    pdf = _pdf(tmp_path / "s.pdf", _block(closing="900.00", withdrawals="100.00", rows=["01/11/2026"]))

    await _helper(tmp_path, extractor, pdf).process(statement)

    extractor.extract_from_pdf.assert_called_once()
    assert not await StatementLogOperations.check_already_extracted(statement["log_key"])


async def _advanced_dates(outcomes):
    """Run the statement loop with each statement's extraction result; return the date writes."""
    statements = [statement for statement, _ in outcomes]
    with patch.multiple(
        workflow_module,
        EmailClient=MagicMock(), GoogleCloudStorageService=MagicMock(),
        TransactionStandardizer=MagicMock(), PDFUnlocker=MagicMock(), BankPasswordManager=MagicMock(),
        SplitwiseService=MagicMock(),
    ):
        workflow = workflow_module.StatementWorkflow(account_ids=["primary"], enable_secondary_account=False)

    workflow._refresh_all_tokens = AsyncMock()
    workflow._calculate_date_range = AsyncMock(return_value=("2026/11/01", "2027/01/31"))
    workflow._download_statements_from_sender = AsyncMock(return_value=statements)
    workflow._process_statement_extraction = AsyncMock(side_effect=[result for _, result in outcomes])
    workflow._upload_unlocked_statement_to_cloud = AsyncMock(return_value=None)
    workflow._standardize_and_store_data = AsyncMock(return_value=[])
    workflow._standardize_and_combine_all_data = AsyncMock(return_value=([], set()))

    ops = workflow_module.AccountOperations
    with patch.object(StatementLogOperations, "get_held_months", AsyncMock(return_value=[])), \
         patch.object(ops, "get_all_statement_senders", AsyncMock(return_value=["statements@bank.example"])), \
         patch.object(ops, "update_last_statement_date", AsyncMock()) as update_date, \
         patch.object(ops, "update_last_processed_at", AsyncMock()):
        await workflow.run_complete_workflow(
            override=True, include_splitwise=False, include_email_ingestion=False
        )

    return [call.args for call in update_date.await_args_list]


DONE = {"success": True, "csv_cloud_path": "2026-11/extracted_data/a.csv"}
NO_CSV = {"success": True}


@pytest.mark.parametrize(
    "result",
    [DONE, {"success": True, "empty": True}, {"success": True, "skipped": True}],
    ids=["extracted", "empty", "already-done"],
)
async def test_date_advances_for_a_finished_statement(result):
    assert await _advanced_dates([(_statement(), result)]) == [("acc-1", date(2026, 11, 30))]


@pytest.mark.parametrize(
    "result",
    [None, NO_CSV, {"success": True, "saved_path": "/tmp/a.csv"}, RuntimeError("boom")],
    ids=["failed", "no-csv", "csv-not-uploaded", "raised"],
)
async def test_date_stays_for_an_unfinished_statement(result):
    assert await _advanced_dates([(_statement(), result)]) == []


@pytest.mark.parametrize("failed_first", [True, False])
async def test_date_never_passes_an_unfinished_month(failed_first):
    outcomes = [(_statement("10"), DONE), (_statement("11"), None), (_statement("12"), DONE)]
    if failed_first:
        outcomes = [outcomes[1], outcomes[2], outcomes[0]]

    assert await _advanced_dates(outcomes) == [("acc-1", date(2026, 10, 31))]


async def test_one_accounts_failure_does_not_hold_back_another():
    outcomes = [(_statement(account_id="acc-1"), None), (_statement(account_id="acc-2"), DONE)]

    assert await _advanced_dates(outcomes) == [("acc-2", date(2026, 11, 30))]
