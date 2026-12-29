"""
A CSV that never reached cloud storage is uploaded again, not treated as done.
Run from backend/ with: poetry run pytest tests/test_csv_upload_retry.py -v
(needs the scratch Postgres, see conftest.scratch_db)
"""
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.database_manager.operations import StatementLogOperations
from src.services.orchestrator import statement_extractor_helper as helper_module
from src.services.orchestrator import statement_workflow as workflow_module
from src.services.statement_processor import pending_csv
from src.services.statement_processor.totals import Totals
from tests.test_empty_statement import _block, _helper, _log_row, _pdf, _statement, _status

CLOUD_PATH = "2026-11/extracted_data/axis_bank_savings_20261114.csv"
UPLOADED = {"success": True}
NOT_UPLOADED = {"success": False, "error": "storage unavailable"}


@pytest.fixture(autouse=True)
def pending_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(pending_csv, "PENDING_DIR", tmp_path / "pending_csv")
    return tmp_path / "pending_csv"


@pytest.fixture(autouse=True)
def matching_totals(monkeypatch):
    totals = Totals("savings", Decimal("1000.00"), Decimal("900.00"), Decimal("100.00"), Decimal("0.00"))
    monkeypatch.setattr(helper_module, "read_totals", lambda *_: totals)


def _workflow():
    with patch.multiple(
        workflow_module,
        EmailClient=MagicMock(), GoogleCloudStorageService=MagicMock(),
        TransactionStandardizer=MagicMock(), PDFUnlocker=MagicMock(), BankPasswordManager=MagicMock(),
        SplitwiseService=MagicMock(),
    ):
        return workflow_module.StatementWorkflow(account_ids=["primary"], enable_secondary_account=False)


def _extractor(tmp_path):
    """Extraction that writes its CSV locally."""
    csv_file = tmp_path / "axis_bank_savings_20261114.csv"
    csv_file.write_text("Date,Amount\n01/11/2026,100.00\n")
    extractor = MagicMock()
    extractor.extract_from_pdf.return_value = {
        "success": True,
        "saved_path": str(csv_file),
        "csv_intended_cloud_path": CLOUD_PATH,
    }
    return extractor


async def _fail_upload(tmp_path):
    """Run one statement whose CSV upload fails; return what is needed to run it again."""
    statement = _statement()
    await _log_row(statement["log_key"])
    extractor = _extractor(tmp_path)
    pdf = _pdf(tmp_path / "s.pdf", _block(closing="900.00", withdrawals="100.00", rows=["01/11/2026"]))
    helper = _helper(tmp_path, extractor, pdf)
    helper.cloud_storage.upload_file.return_value = NOT_UPLOADED

    result = await helper.process(statement)
    # The workflow standardizes the local CSV next, which also writes to the log.
    workflow = _workflow()
    workflow.transaction_standardizer.process_with_dynamic_method = AsyncMock(
        return_value=MagicMock(empty=True)
    )
    await workflow._standardize_and_store_data(result, statement)
    return statement, extractor, helper


async def test_failed_upload_is_not_done_and_keeps_the_csv(scratch_db, tmp_path, pending_dir):
    statement, _, _ = await _fail_upload(tmp_path)

    row = await _status(statement["log_key"])
    assert (row["status"], row["csv_cloud_path"]) == ("csv_extracted", None)
    assert not await StatementLogOperations.check_already_extracted(statement["log_key"])
    assert (pending_dir / CLOUD_PATH).exists()


async def test_next_run_uploads_the_kept_csv_without_extracting_again(scratch_db, tmp_path, pending_dir):
    statement, extractor, helper = await _fail_upload(tmp_path)
    helper.cloud_storage.upload_file.return_value = UPLOADED

    result = await helper.process(statement)

    extractor.extract_from_pdf.assert_called_once()
    assert result["csv_cloud_path"] == CLOUD_PATH
    assert helper.cloud_storage.upload_file.call_args.kwargs["cloud_path"] == CLOUD_PATH
    row = await _status(statement["log_key"])
    assert (row["status"], row["csv_cloud_path"]) == ("csv_stored", CLOUD_PATH)
    assert await StatementLogOperations.check_already_extracted(statement["log_key"])
    assert not (pending_dir / CLOUD_PATH).exists()


async def test_upload_failing_again_still_does_not_extract_again(scratch_db, tmp_path, pending_dir):
    statement, extractor, helper = await _fail_upload(tmp_path)
    helper.cloud_storage.upload_file.return_value = NOT_UPLOADED

    assert await helper.process(statement) is None

    extractor.extract_from_pdf.assert_called_once()
    assert not await StatementLogOperations.check_already_extracted(statement["log_key"])
    assert (pending_dir / CLOUD_PATH).exists()


async def test_lost_copy_is_extracted_again(scratch_db, tmp_path, pending_dir):
    statement, extractor, helper = await _fail_upload(tmp_path)
    (pending_dir / CLOUD_PATH).unlink()

    await helper.process(statement)

    assert extractor.extract_from_pdf.call_count == 2


@pytest.mark.parametrize("status", ["csv_extracted", "csv_stored"])
async def test_row_already_stuck_without_a_cloud_csv_is_not_done(scratch_db, status):
    log_key = _statement()["log_key"]
    await _log_row(log_key)
    await StatementLogOperations.update_status(log_key, status)

    assert not await StatementLogOperations.check_already_extracted(log_key)


async def test_workflow_uploads_kept_csvs_before_inserting(scratch_db, tmp_path):
    """Covers resume mode, where no statement is downloaded or extracted."""
    statement, _, _ = await _fail_upload(tmp_path)
    workflow = _workflow()
    workflow.cloud_storage.upload_file.return_value = UPLOADED
    workflow._calculate_date_range = AsyncMock(return_value=("2026/11/01", "2027/01/31"))
    rows_at_insert = []

    async def standardize():
        rows_at_insert.append(await _status(statement["log_key"]))
        return [], set()

    workflow._standardize_and_combine_all_data = standardize
    ops = workflow_module.AccountOperations
    with patch.object(ops, "get_all_statement_senders", AsyncMock(return_value=[])):
        await workflow.run_complete_workflow(
            resume_from_standardization=True, include_splitwise=False, include_email_ingestion=False
        )

    assert [r["csv_cloud_path"] for r in rows_at_insert] == [CLOUD_PATH]
