"""
A statement whose rows do not add up to its printed totals is held: nothing of
it reaches the database by any path.

Whole workflow runs with a real database and standardizer; Gmail, cloud storage
and the extractor are fakes, and every amount is made up.
Run from backend/ with: poetry run pytest tests/test_statement_holding.py -v
(needs the scratch Postgres, see conftest.scratch_db)
"""
import shutil
import threading
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import fitz
import pytest
from sqlalchemy import text

from src.services.database_manager.connection import get_session_factory
from src.services.database_manager.operations import StatementLogOperations
from src.services.llm.settings_store import NoModelConfigured
from src.services.orchestrator import statement_extractor_helper as helper_module
from src.services.orchestrator import statement_workflow as workflow_module
from src.services.statement_processor import pending_csv
from src.services.statement_processor.base_extractor import StatementExtractor
from tests.test_account_dispatch import _insert
from tests.test_reconciliation import _axis_atlas

SENDER = "cc@bank.in"
KEY = "atlas_20261201"
MONTH = "2026-11"
STORED = f"{MONTH}/extracted_data/{KEY}.csv"
HELD = f"{MONTH}/held/{KEY}.csv"
UNLOCKED = f"{MONTH}/unlocked_statements/{KEY}.pdf"

NOVEMBER = "Tue, 01 Dec 2026 10:00:00 +0530"  # the month before the email
DECEMBER = "Fri, 01 Jan 2027 10:00:00 +0530"

PRINTED = ("1,000.00 Dr", "500.00", "0.00", "250.00", "0.00", "0.00", "750.00 Dr")
NOTHING_MOVED = ("1,000.00 Dr", "0.00", "0.00", "0.00", "0.00", "0.00", "1,000.00 Dr")


def _table(*rows, columns="DATE | TRANSACTION DETAILS | AMOUNT (Rs.)"):
    return "\n".join([f"| {columns} |", "|---|---|---|", *(f"| {row} |" for row in rows)])


PAYMENT = "20/11/2026 | PAYMENT | 500.00 Cr"
GOOD = _table("10/11/2026 | SHOP | 250.00 Dr", PAYMENT)
BAD = _table("10/11/2026 | SHOP | 25.00 Dr", PAYMENT)


class Storage:
    """Cloud storage in memory. Uploads to a path containing a ``refuse`` entry fail."""

    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.refuse: set[str] = set()

    def upload_file(self, local_file_path, cloud_path, **_):
        if any(part in cloud_path for part in self.refuse):
            return {"success": False, "error": "storage unavailable"}
        self.files[cloud_path] = Path(local_file_path).read_bytes()
        return {"success": True}

    def download_file(self, cloud_path, local_file_path):
        Path(local_file_path).write_bytes(self.files[cloud_path])
        return {"success": True}

    def list_files(self, prefix=""):
        return [{"name": name} for name in self.files if name.startswith(prefix)]


class Extractor(StatementExtractor):
    provider = "openai"
    model = "model-a"

    def __init__(self):
        self.table = GOOD
        self.error = None
        self.calls = 0
        self.thread = None

    def _extract(self, pdf_path, parser_key):
        self.calls += 1
        self.thread = threading.current_thread()
        if self.error:
            return {"success": False, "error": self.error}
        return {"success": True, "table_data": self.table, "cost_usd": 0.0125}


class Setup:
    def __init__(self, tmp_path, account_id):
        self.tmp_path = tmp_path
        self.account_id = account_id
        self.storage = Storage()
        self.extractor = Extractor()
        self.emails = [NOVEMBER]
        self.printed = PRINTED
        self.events = []
        self.runs = 0

    def workflow(self):
        self.runs += 1
        workflow = workflow_module.StatementWorkflow(
            account_ids=["primary"], enable_secondary_account=False, event_callback=self.events.append
        )
        shutil.rmtree(workflow.temp_dir)
        workflow.temp_dir = self.tmp_path / f"run{self.runs}"
        workflow.temp_dir.mkdir()
        # The helpers were given the directory and storage when they were built.
        for helper in (workflow._extractor_helper, workflow._data_standardizer_helper):
            helper.temp_dir = workflow.temp_dir
            helper.cloud_storage = self.storage
        workflow.cloud_storage = self.storage
        workflow.document_extractor = self.extractor
        workflow._refresh_all_tokens = AsyncMock()

        client = MagicMock()
        client.search_emails_by_date_range.return_value = [{"id": str(i)} for i in range(len(self.emails))]
        client.get_email_content.side_effect = lambda email_id: {
            "subject": "Statement", "date": self.emails[int(email_id)],
            "attachments": [{"filename": "statement.pdf", "attachment_id": email_id}],
        }
        client.download_attachment.return_value = self._pdf()
        workflow.email_clients = {"primary": client}

        def unlock(path, _password, account_slug):
            folder = workflow.temp_dir / "unlocked"
            folder.mkdir(exist_ok=True)
            unlocked = folder / path.name.replace("_locked", "")
            shutil.copyfile(path, unlocked)
            return {"success": True, "unlocked_path": str(unlocked)}

        workflow.pdf_unlocker.unlock_pdf_with_password.side_effect = unlock
        workflow.password_manager.get_password_for_account.return_value = "pw"
        return workflow

    def _pdf(self):
        with fitz.open() as document:
            page = document.new_page()
            for x, y, words in _axis_atlas(self.printed):
                page.insert_text((x, y), words, fontsize=6)
            return document.tobytes()

    async def run(self, **options):
        options = {"include_email_ingestion": False, "include_splitwise": False,
                   "custom_start_date": "2026/11/01", "custom_end_date": "2027/01/31"} | options
        return await self.workflow().run_complete_workflow(**options)

    def event(self, name):
        return [e for e in self.events if e["event"] == name]


@pytest.fixture
async def setup(scratch_db, tmp_path, monkeypatch):
    monkeypatch.setattr(pending_csv, "PENDING_DIR", tmp_path / "pending_csv")
    account_id = await _insert("atlas", parser_key="axis_atlas", sender=SENDER)
    with patch.multiple(
        workflow_module,
        EmailClient=MagicMock(), GoogleCloudStorageService=MagicMock(), PDFUnlocker=MagicMock(),
        BankPasswordManager=MagicMock(), SplitwiseService=MagicMock(),
    ):
        yield Setup(tmp_path, account_id)


async def _scalar(query):
    async with get_session_factory()() as session:
        return (await session.execute(text(query))).scalar()


async def _saved():
    """Everything a statement's rows can end up in."""
    return await _scalar("SELECT (SELECT count(*) FROM transactions) + (SELECT count(*) FROM review_queue)")


async def _row(key=KEY):
    return await StatementLogOperations.get_log(key)


def _kept(tmp_path):
    root = tmp_path / "pending_csv"
    return [p.relative_to(root).as_posix() for p in root.rglob("*.csv")]


async def test_match_uploads_and_stores(setup):
    await setup.run()

    assert {STORED, UNLOCKED} == set(setup.storage.files)
    assert await _saved() == 2
    row = await _row()
    assert (row["status"], row["csv_cloud_path"], row["held_csv_path"]) == ("db_inserted", STORED, None)
    assert (row["extraction_provider"], row["extraction_model"]) == ("openai", "model-a")
    assert float(row["extraction_cost"]) == 0.0125
    assert row["reconciliation"]["reason"] == "matched"
    assert setup.extractor.thread is not threading.main_thread()
    assert await _scalar("SELECT last_statement_date FROM accounts") == date(2026, 11, 30)


async def test_mismatch_holds_and_writes_nothing(setup):
    setup.extractor.table = BAD

    result = await setup.run()

    assert {HELD, UNLOCKED} == set(setup.storage.files)
    assert await setup.workflow()._standardize_and_combine_all_data() == ([], set())
    assert await _saved() == 0
    row = await _row()
    assert (row["status"], row["held_csv_path"], row["unlocked_cloud_path"]) == ("held", HELD, UNLOCKED)
    assert row["csv_cloud_path"] is None
    assert (row["extraction_provider"], float(row["extraction_cost"])) == ("openai", 0.0125)
    assert row["reconciliation"] == {
        "reason": "mismatch",
        "printed_debits": "250.00", "extracted_debits": "25.00",
        "printed_credits": "500.00", "extracted_credits": "500.00",
        "printed_change": "-250.00", "extracted_change": "-475.00", "difference": "225.00",
    }
    (event,) = setup.event("statement_held")
    assert event["level"] == "warning"
    assert event["data"].items() >= row["reconciliation"].items()
    assert result["total_statements_held"] == 1 and result["errors"] == []


async def test_no_totals_holds(setup):
    setup.printed = ("x",) * 7

    await setup.run()

    row = await _row()
    assert (row["status"], row["reconciliation"]["reason"]) == ("held", "no_totals")
    assert row["reconciliation"]["printed_debits"] is None
    assert await _saved() == 0


async def test_unreadable_totals_hold_instead_of_failing(setup, monkeypatch):
    """A failed statement would be extracted, and paid for, on every run."""
    monkeypatch.setattr(helper_module, "read_totals", MagicMock(side_effect=IndexError))

    await setup.run()

    assert (await _row())["reconciliation"]["reason"] == "no_totals"


@pytest.mark.parametrize("case", ["other-columns", "all-skipped", "standardizer-fails"])
async def test_rows_that_standardize_to_nothing_hold(setup, monkeypatch, case):
    """Even when the statement says nothing moved, which zero rows would match."""
    setup.printed = NOTHING_MOVED
    if case == "standardizer-fails":
        monkeypatch.setattr(
            workflow_module.TransactionStandardizer, "process_axis_atlas", MagicMock(side_effect=KeyError("DATE"))
        )
    else:
        setup.extractor.table = {
            "other-columns": _table("a | b | c", columns="ONE | TWO | THREE"),
            "all-skipped": _table("n/a | SHOP | 250.00 Dr"),
        }[case]

    await setup.run()

    row = await _row()
    assert (row["status"], row["reconciliation"]["reason"]) == ("held", "mismatch")
    assert await _saved() == 0


async def test_held_is_not_extracted_again(setup):
    setup.extractor.table = BAD
    await setup.run()
    setup.extractor.table = GOOD

    await setup.run()
    await setup.run(resume_from_standardization=True)

    assert setup.extractor.calls == 1
    assert (await _row())["status"] == "held"
    assert await _saved() == 0
    assert len(setup.event("pdf_downloaded")) == 1


async def test_held_without_a_stored_pdf_stores_it_on_the_next_run(setup):
    """Extracting it again later starts from the stored PDF."""
    setup.extractor.table = BAD
    setup.storage.refuse = {"unlocked_statements"}
    await setup.run()
    assert (await _row())["unlocked_cloud_path"] is None
    setup.storage.refuse = set()

    await setup.run()

    row = await _row()
    assert (row["status"], row["unlocked_cloud_path"]) == ("held", UNLOCKED)
    assert setup.extractor.calls == 1


async def test_override_does_extract_held_again(setup):
    setup.extractor.table = BAD
    await setup.run()

    await setup.run(override=True)
    assert setup.extractor.calls == 2
    assert (await _row())["status"] == "held"
    assert await _saved() == 0

    setup.extractor.table = GOOD
    await setup.run(override=True)
    row = await _row()
    assert (row["status"], row["csv_cloud_path"], row["held_csv_path"]) == ("db_inserted", STORED, None)
    assert row["reconciliation"]["reason"] == "matched"
    assert await _saved() == 2


async def test_failed_override_leaves_it_held(setup):
    setup.extractor.table = BAD
    await setup.run()
    setup.extractor.error = "the model is down"

    await setup.run(override=True)

    row = await _row()
    assert (row["status"], row["held_csv_path"]) == ("held", HELD)
    assert "the model is down" in row["last_error"]


async def test_held_does_not_advance_last_statement_date(setup):
    setup.extractor.table = BAD
    await setup.run()
    assert await _scalar("SELECT last_statement_date FROM accounts") is None

    # A later month that matches, in a run that does not even download the held one.
    setup.emails.append(DECEMBER)
    setup.extractor.table = GOOD
    await setup.run()

    assert (await _row("atlas_20270101"))["status"] == "db_inserted"
    assert await _scalar("SELECT last_statement_date FROM accounts") is None


async def test_failed_extraction_is_not_held_or_done(setup):
    setup.extractor.error = "the model is down"

    result = await setup.run()

    row = await _row()
    assert row["status"] == "pdf_unlocked" and "the model is down" in row["last_error"]
    assert row["reconciliation"] is None
    assert setup.storage.files == {} and result["total_statements_held"] == 0
    assert await _scalar("SELECT last_statement_date FROM accounts") is None

    setup.extractor.error = None
    await setup.run()
    assert (await _row())["status"] == "db_inserted"


async def test_held_upload_failure_keeps_csv_and_never_ingests(setup, tmp_path):
    setup.extractor.table = BAD
    setup.storage.refuse = {"held"}
    await setup.run()
    row = await _row()
    assert (row["status"], row["held_csv_path"]) == ("held", None)
    assert _kept(tmp_path) == [HELD] and pending_csv.find() == []
    assert [p.name for p in pending_csv.find_held(KEY)] == [f"{KEY}.csv"]

    setup.storage.refuse = set()
    await setup.run(resume_from_standardization=True)

    row = await _row()
    assert (row["status"], row["held_csv_path"]) == ("held", HELD)
    assert _kept(tmp_path) == [] and STORED not in setup.storage.files
    assert setup.extractor.calls == 1 and await _saved() == 0


# --- CSVs of a held statement that an earlier run left behind ---


@pytest.mark.parametrize("name", [STORED, STORED.replace(".csv", "_extracted.csv")])
@pytest.mark.parametrize("options", [{}, {"resume_from_standardization": True}, {"override": True}],
                         ids=["full", "resume", "override"])
async def test_older_csv_in_extracted_data_is_not_ingested(setup, options, name):
    setup.storage.files[name] = b"DATE,TRANSACTION DETAILS,AMOUNT (Rs.)\n10/11/2026,SHOP,25.00 Dr\n"
    setup.extractor.table = BAD
    await StatementLogOperations.upsert_log({"normalized_filename": KEY, "statement_month": MONTH})
    await StatementLogOperations.record_check(
        KEY, provider=None, model=None, cost=None, reconciliation={"reason": "mismatch"}, held=True
    )

    await setup.run(**options)

    assert await _saved() == 0
    assert (await _row())["status"] == "held"
    reasons = [e["data"]["reason"] for e in setup.event("standardization_file_skipped")]
    assert reasons == ["held"]


async def test_unreadable_holds_ingest_nothing(setup, monkeypatch):
    setup.storage.refuse = {"unlocked_statements"}
    monkeypatch.setattr(StatementLogOperations, "get_held_filenames", AsyncMock(side_effect=OSError("db down")))

    await setup.run()

    assert STORED in setup.storage.files and await _saved() == 0


async def test_kept_csv_is_dropped_when_a_new_extraction_is_held(setup, tmp_path):
    setup.storage.refuse = {"extracted_data"}
    await setup.run()
    assert _kept(tmp_path) == [STORED]
    assert (await _row())["status"] == "csv_extracted"
    setup.extractor.table = BAD

    await setup.run(override=True)
    setup.storage.refuse = set()
    await setup.run()

    row = await _row()
    assert (row["status"], row["csv_cloud_path"]) == ("held", None)
    assert _kept(tmp_path) == [] and STORED not in setup.storage.files
    assert await _saved() == 0


@pytest.mark.parametrize("held", [True, False], ids=["held", "never-checked"])
async def test_kept_csv_uploads_only_after_a_match(setup, tmp_path, held):
    """One kept by a version without the check is extracted again instead."""
    local = tmp_path / "old.csv"
    local.write_text("DATE,TRANSACTION DETAILS,AMOUNT (Rs.)\n10/11/2026,SHOP,25.00 Dr\n")
    pending_csv.keep(str(local), STORED)
    await StatementLogOperations.upsert_log(
        {"normalized_filename": KEY, "statement_month": MONTH, "status": "csv_extracted"}
    )
    if held:
        await StatementLogOperations.record_check(
            KEY, provider=None, model=None, cost=None, reconciliation={"reason": "mismatch"}, held=True
        )

    await setup.run(resume_from_standardization=True)
    assert setup.storage.files == {} and await _saved() == 0

    await setup.run()
    assert setup.extractor.calls == (0 if held else 1)
    assert await _saved() == (0 if held else 2)


# --- The log ---


async def test_held_status_is_never_lowered_or_complete(setup):
    await StatementLogOperations.upsert_log(
        {"normalized_filename": KEY, "statement_month": MONTH, "account_id": setup.account_id,
         "sender_email": SENDER, "status": "csv_stored", "csv_cloud_path": STORED}
    )
    check = {"provider": "openai", "model": "m", "cost": None, "reconciliation": {"reason": "mismatch"}}
    await StatementLogOperations.record_check(KEY, **check, held=True)

    for status in ("downloaded", "pdf_unlocked", "pdf_stored"):
        await StatementLogOperations.upsert_log({"normalized_filename": KEY, "status": status})
        await StatementLogOperations.update_status(KEY, status)

    assert (await _row())["status"] == "held"
    assert not await StatementLogOperations.check_already_extracted(KEY)
    assert not await StatementLogOperations.check_sender_fully_complete(SENDER, MONTH)
    assert not await StatementLogOperations.check_accounts_complete([setup.account_id], MONTH)
    assert await StatementLogOperations.get_held_months(setup.account_id) == [MONTH]
    with pytest.raises(LookupError):
        await StatementLogOperations.record_check("missing", **check, held=True)


# --- No model set up ---


async def test_no_model_fails_only_the_statement_step(setup, monkeypatch):
    resolve = AsyncMock(side_effect=NoModelConfigured("No model is set up for statement extraction"))
    monkeypatch.setattr(workflow_module, "resolve", resolve)
    alerts = AsyncMock(return_value={"processed": 0, "inserted": 0, "skipped": 0, "errors": 0})
    monkeypatch.setattr(workflow_module, "AlertIngestionService", MagicMock(return_value=MagicMock(run=alerts)))
    await _insert("other", parser_key="axis_atlas", sender="other@bank.in")
    setup.emails.append(DECEMBER)
    workflow = setup.workflow()
    workflow.document_extractor = None
    workflow._process_splitwise_data = AsyncMock(return_value=None)

    result = await workflow.run_complete_workflow(custom_start_date="2026/11/01", custom_end_date="2027/01/31")

    resolve.assert_awaited_once()
    alerts.assert_awaited_once()
    workflow._process_splitwise_data.assert_awaited_once()
    (error,) = result["errors"]
    assert "Settings" in error
    (event,) = setup.event("model_not_configured")
    assert event["level"] == "error" and event["message"] == error
    assert setup.event("workflow_complete")
    assert (await _row())["last_error"] == error
    assert await _scalar("SELECT max(last_statement_date) FROM accounts") is None
