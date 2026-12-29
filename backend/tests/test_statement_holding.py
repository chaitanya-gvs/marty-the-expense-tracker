"""
A statement whose rows do not add up to its printed totals is held: nothing of
it reaches the database by any path.

Whole workflow runs with a real database and standardizer; Gmail, cloud storage
and the extractor are fakes, and every amount is made up.
Run from backend/ with: poetry run pytest tests/test_statement_holding.py -v
(needs the scratch Postgres, see conftest.scratch_db)
"""
import asyncio
import shutil
import threading
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import fitz
import pytest
from sqlalchemy import text

from src.services.database_manager.connection import get_session_factory
from src.apis.routes import workflow_routes
from src.apis.schemas.workflow import WorkflowRunRequest
from src.services.database_manager.operations import StatementLogOperations, TransactionOperations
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
        self.error_kind = None
        self.calls = 0
        self.thread = None
        self.started = threading.Event()
        self.proceed = threading.Event()  # clear it to keep the extraction waiting
        self.proceed.set()

    def _extract(self, pdf_path, parser_key):
        self.calls += 1
        self.thread = threading.current_thread()
        self.started.set()
        self.proceed.wait(10)
        if self.error:
            return {"success": False, "error": self.error, "error_kind": self.error_kind, "cost_usd": 0.02}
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
    # Told apart from rows that were read but do not add up.
    assert (row["status"], row["reconciliation"]["reason"]) == ("held", "parse_failed")
    assert await _saved() == 0


async def test_held_is_not_extracted_again(setup):
    setup.extractor.table = BAD
    await setup.run()
    setup.extractor.table = GOOD

    assert (await setup.run())["total_statements_held"] == 1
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
    monkeypatch.setattr(StatementLogOperations, "get_checked_statements", AsyncMock(side_effect=OSError("db down")))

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
    """One kept by a version without the check is checked first, without paying again."""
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
    assert setup.extractor.calls == 0 and await _saved() == 0
    row = await _row()
    assert (row["status"], row["reconciliation"]["reason"]) == ("held", "mismatch")
    if not held:
        assert row["held_csv_path"] == HELD and row["extraction_provider"] is None
        assert _kept(tmp_path) == [] and set(setup.storage.files) == {HELD, UNLOCKED}


async def test_kept_csv_of_an_older_version_that_matches_is_saved(setup, tmp_path):
    local = tmp_path / "old.csv"
    local.write_bytes(GOOD_ROWS)
    pending_csv.keep(str(local), STORED)
    await _old_statement("csv_extracted")

    await setup.run()

    assert setup.extractor.calls == 0 and await _amounts() == [250.0, 500.0]
    assert (await _row())["status"] == "db_inserted" and _kept(tmp_path) == []


OLD_ROWS = b"DATE,TRANSACTION DETAILS,AMOUNT (Rs.)\n10/11/2026,SHOP,25.00 Dr\n"
GOOD_ROWS = b"DATE,TRANSACTION DETAILS,AMOUNT (Rs.)\n10/11/2026,SHOP,250.00 Dr\n20/11/2026,PAYMENT,500.00 Cr\n"
OLD_NAME = STORED.replace(".csv", "_extracted.csv")


async def _amounts():
    async with get_session_factory()() as session:
        rows = await session.execute(text("SELECT amount FROM transactions ORDER BY amount"))
        return [float(row[0]) for row in rows]


async def test_match_that_does_not_upload_leaves_the_old_csv_blocked(setup):
    setup.extractor.table = BAD
    await setup.run()
    setup.storage.files[STORED] = OLD_ROWS
    setup.storage.refuse = {"extracted_data"}
    setup.extractor.table = GOOD

    await setup.run(override=True)
    row = await _row()
    assert (row["status"], row["csv_cloud_path"]) == ("csv_extracted", None)
    assert await _saved() == 0

    setup.storage.refuse = set()
    await setup.run()
    assert setup.extractor.calls == 2
    assert await _amounts() == [250.0, 500.0]
    assert (await _row())["status"] == "db_inserted"


async def test_lost_good_csv_is_not_replaced_by_the_old_one(setup, tmp_path):
    """The scan of cloud storage must not take an old file for the checked one."""
    setup.storage.files[STORED] = OLD_ROWS
    await StatementLogOperations.upsert_log(
        {"normalized_filename": KEY, "statement_month": MONTH, "status": "csv_extracted"}
    )
    await StatementLogOperations.record_check(
        KEY, provider=None, model=None, cost=None, reconciliation={"reason": "matched"}, held=False
    )

    await setup.run()

    assert setup.extractor.calls == 1 and await _amounts() == [250.0, 500.0]


async def test_only_the_checked_file_is_ingested(setup):
    setup.storage.files[OLD_NAME] = OLD_ROWS

    await setup.run()

    assert await _amounts() == [250.0, 500.0]


async def test_new_check_clears_the_path_of_the_csv_before_it(setup):
    await StatementLogOperations.upsert_log(
        {"normalized_filename": KEY, "status": "csv_stored", "csv_cloud_path": STORED}
    )
    await StatementLogOperations.record_check(
        KEY, provider=None, model=None, cost=None, reconciliation={"reason": "matched"}, held=False
    )

    assert (await _row())["csv_cloud_path"] is None


# --- Statements an older version stored without a check ---


async def _old_statement(status="csv_stored", **fields):
    await StatementLogOperations.upsert_log(
        {"normalized_filename": KEY, "statement_month": MONTH, "status": status} | fields
    )


@pytest.mark.parametrize("name", [STORED, OLD_NAME])
@pytest.mark.parametrize("options", [{}, {"resume_from_standardization": True}, {"override": True}],
                         ids=["full", "resume", "override"])
@pytest.mark.parametrize("rows,saved", [(GOOD_ROWS, 2), (OLD_ROWS, 0)], ids=["matched", "mismatch"])
async def test_unchecked_statement_is_checked_before_it_is_saved(setup, name, options, rows, saved):
    setup.storage.files |= {name: rows, UNLOCKED: setup._pdf()}
    await _old_statement(csv_cloud_path=name, unlocked_cloud_path=UNLOCKED)

    result = await setup.run(**options)

    assert setup.extractor.calls == 0 and await _saved() == saved
    row = await _row()
    if saved:
        assert (row["status"], row["csv_cloud_path"]) == ("db_inserted", name)
        assert row["reconciliation"]["reason"] == "matched" and result["total_statements_held"] == 0
    else:
        assert (row["status"], row["csv_cloud_path"], row["held_csv_path"]) == ("held", None, name)
        assert row["reconciliation"]["reason"] == "mismatch" and result["total_statements_held"] == 1
        assert len(setup.event("statement_held")) == 1
        await setup.run()
        assert setup.extractor.calls == 0 and await _saved() == 0


async def test_unchecked_csv_found_by_the_storage_scan_is_checked(setup, monkeypatch):
    """The log does not say it was extracted, so its rows were found by name only."""
    setup.storage.files |= {STORED: OLD_ROWS, UNLOCKED: setup._pdf()}
    await _old_statement("pdf_stored", unlocked_cloud_path=UNLOCKED)
    monkeypatch.setattr(
        workflow_module.StatementWorkflow, "check_statement_already_extracted", AsyncMock(return_value=True)
    )

    await setup.run()

    assert setup.extractor.calls == 0 and await _saved() == 0
    assert (await _row())["status"] == "held"


@pytest.mark.parametrize("raises", [False, True])
async def test_unchecked_statement_without_its_pdf_is_not_saved(setup, monkeypatch, raises):
    setup.storage.files[STORED] = GOOD_ROWS
    await _old_statement(csv_cloud_path=STORED)
    download = setup.storage.download_file

    def no_pdf(cloud_path, local_file_path):
        if cloud_path.endswith(".pdf"):
            if raises:
                raise OSError("storage down")
            return {"success": False, "error": "storage down"}
        return download(cloud_path, local_file_path)

    with monkeypatch.context() as patched:
        patched.setattr(setup.storage, "download_file", no_pdf)
        await setup.run()

    row = await _row()
    assert await _saved() == 0 and setup.extractor.calls == 0
    assert (row["status"], row["reconciliation"]) == ("csv_stored", None)
    assert "PDF" in row["last_error"]
    (event,) = setup.event("standardization_file_failed")
    assert event["level"] == "error" and "PDF" in event["message"]

    setup.storage.files[UNLOCKED] = setup._pdf()
    await setup.run()
    assert (await _row())["status"] == "db_inserted" and await _saved() == 2


async def test_check_of_an_older_statement_that_is_not_recorded_saves_nothing(setup, monkeypatch):
    setup.storage.files |= {STORED: GOOD_ROWS, UNLOCKED: setup._pdf()}
    await _old_statement(csv_cloud_path=STORED)
    with monkeypatch.context() as patched:
        patched.setattr(StatementLogOperations, "record_check", AsyncMock(side_effect=OSError("db down")))
        await setup.run()
    assert await _saved() == 0

    await setup.run()
    assert setup.extractor.calls == 0 and await _saved() == 2


async def test_checked_older_statement_is_not_extracted_when_saving_fails(setup, monkeypatch):
    setup.storage.files |= {STORED: GOOD_ROWS, UNLOCKED: setup._pdf()}
    await _old_statement("pdf_stored", unlocked_cloud_path=UNLOCKED)
    with monkeypatch.context() as patched:
        patched.setattr(TransactionOperations, "bulk_insert_transactions", AsyncMock(return_value={"success": False}))
        await setup.run(resume_from_standardization=True)

    await setup.run()

    assert setup.extractor.calls == 0 and await _saved() == 2


async def test_the_csv_the_log_names_is_the_one_checked(setup):
    setup.storage.files |= {STORED: OLD_ROWS, OLD_NAME: GOOD_ROWS, UNLOCKED: setup._pdf()}
    await _old_statement(csv_cloud_path=OLD_NAME)

    await setup.run(resume_from_standardization=True)

    assert await _amounts() == [250.0, 500.0] and (await _row())["csv_cloud_path"] == OLD_NAME


@pytest.mark.parametrize("name", [STORED, OLD_NAME])
async def test_unchecked_saved_statement_behaves_as_before(setup, name):
    """Skipped, and read again without a check under override."""
    setup.storage.files[name] = OLD_ROWS
    await _old_statement("db_inserted")

    await setup.run(resume_from_standardization=True)
    assert await _saved() == 0

    await setup.run(resume_from_standardization=True, override=True)
    row = await _row()
    assert await _saved() == 1 and (row["status"], row["reconciliation"]) == ("db_inserted", None)


# --- A reply that was paid for but cannot be used ---


async def test_unusable_reply_is_held_and_not_paid_for_again(setup, tmp_path):
    setup.extractor.error, setup.extractor.error_kind = "The model's reply was cut off", "bad_response"

    result = await setup.run()
    await setup.run()

    assert setup.extractor.calls == 1 and await _saved() == 0
    row = await _row()
    assert (row["status"], row["reconciliation"]["reason"]) == ("held", "parse_failed")
    assert (row["extraction_provider"], row["extraction_model"], float(row["extraction_cost"])) == (
        "openai", "model-a", 0.02
    )
    assert (row["held_csv_path"], row["csv_cloud_path"], row["unlocked_cloud_path"]) == (None, None, UNLOCKED)
    assert result["total_statements_held"] == 1 and result["errors"] == []
    (event,) = setup.event("statement_held")
    assert "cut off" in event["message"]
    assert _kept(tmp_path) == [] and not setup.event("extraction_complete")


async def test_table_that_cannot_be_parsed_is_held(setup):
    setup.extractor.table = "no table here"

    await setup.run()
    await setup.run()

    assert setup.extractor.calls == 1 and not setup.event("extraction_complete")
    row = await _row()
    assert (row["status"], row["reconciliation"]["reason"]) == ("held", "parse_failed")
    assert float(row["extraction_cost"]) == 0.0125


async def test_unusable_reply_keeps_the_rows_held_before(setup):
    """They can still be accepted, and a held statement is not sent again by itself."""
    setup.extractor.table = BAD
    await setup.run()
    setup.extractor.error, setup.extractor.error_kind = "The model's reply was cut off", "bad_response"

    await setup.run(override=True)

    row = await _row()
    assert (row["status"], row["held_csv_path"], row["reconciliation"]["reason"]) == ("held", HELD, "mismatch")
    assert "cut off" in row["last_error"]


async def test_unusable_reply_keeps_a_matching_csv_that_waits(setup, tmp_path):
    setup.storage.refuse = {"extracted_data"}
    await setup.run()
    setup.extractor.error, setup.extractor.error_kind = "The model's reply was cut off", "bad_response"
    await setup.run(override=True)
    setup.storage.refuse = set()

    await setup.run()

    assert setup.extractor.calls == 2 and await _amounts() == [250.0, 500.0]


@pytest.mark.parametrize("resume", [False, True], ids=["full", "resume"])
async def test_unusable_reply_that_is_not_recorded_is_recorded_by_the_next_run(setup, monkeypatch, no_wait, resume):
    setup.extractor.error, setup.extractor.error_kind = "The model's reply was cut off", "bad_response"
    with monkeypatch.context() as patched:
        patched.setattr(StatementLogOperations, "record_check", AsyncMock(side_effect=OSError("db down")))
        await setup.run()
        await setup.run()  # still down

    await setup.run(resume_from_standardization=resume)

    row = await _row()
    assert setup.extractor.calls == 1 and pending_csv.find_unrecorded() == []
    assert (row["status"], row["reconciliation"]["reason"]) == ("held", "parse_failed")
    assert float(row["extraction_cost"]) == 0.02


async def test_what_accept_must_write(setup):
    """``accepted`` in the check, the file's path, and a status past "held"."""
    setup.extractor.table = BAD
    await setup.run()
    setup.storage.files[STORED] = setup.storage.files[HELD]
    await StatementLogOperations.update_status(KEY, "csv_stored", csv_cloud_path=STORED)
    await setup.run(resume_from_standardization=True)
    assert await _saved() == 0

    async with get_session_factory()() as session:
        await session.execute(text(
            "UPDATE statement_processing_log SET reconciliation = reconciliation || '{\"accepted\": true}'"
        ))
        await session.commit()
    await setup.run(resume_from_standardization=True)

    assert await _amounts() == [25.0, 500.0]


# --- Two emails for one month ---


@pytest.mark.parametrize("table,held", [(GOOD, 0), (BAD, 1)], ids=["finished", "held"])
async def test_older_email_of_a_settled_month_is_not_extracted(setup, monkeypatch, table, held):
    # Otherwise the finished sender is not searched. Another card of the sender can be unfinished.
    monkeypatch.setattr(StatementLogOperations, "check_sender_fully_complete", AsyncMock(return_value=False))
    setup.emails = ["Sat, 05 Dec 2026 10:00:00 +0530"]
    setup.extractor.table = table
    await setup.run()
    saved = await _saved()
    setup.emails.append(NOVEMBER)

    result = await setup.run()

    assert setup.extractor.calls == 1 and await _saved() == saved
    assert result["total_statements_held"] == held and result["errors"] == []


# --- The check cannot be written down ---


@pytest.fixture
def no_wait(monkeypatch):
    monkeypatch.setattr(helper_module, "RECORD_RETRY_SECONDS", (0, 0))


@pytest.mark.parametrize("resume", [False, True], ids=["full", "resume"])
@pytest.mark.parametrize("table", [GOOD, BAD], ids=["matched", "mismatch"])
async def test_unrecorded_check_is_recorded_by_the_next_run(setup, tmp_path, monkeypatch, no_wait, table, resume):
    setup.extractor.table = table
    setup.storage.files[STORED] = OLD_ROWS  # from before the check
    await StatementLogOperations.upsert_log({"normalized_filename": KEY, "statement_month": MONTH})
    with monkeypatch.context() as patched:
        patched.setattr(StatementLogOperations, "record_check", AsyncMock(side_effect=OSError("db down")))
        await setup.run(override=True)
        await setup.run()  # still down

    assert setup.extractor.calls == 1 and await _saved() == 0
    assert setup.storage.files[STORED] == OLD_ROWS and HELD not in setup.storage.files
    assert pending_csv.find() == pending_csv.find_held() == []

    await setup.run(resume_from_standardization=resume)

    row = await _row()
    assert setup.extractor.calls == 1 and _kept(tmp_path) == []
    assert (row["extraction_provider"], float(row["extraction_cost"])) == ("openai", 0.0125)
    if table is GOOD:
        assert (row["status"], row["csv_cloud_path"]) == ("db_inserted", STORED)
        assert await _amounts() == [250.0, 500.0]
    else:
        assert (row["status"], row["held_csv_path"]) == ("held", HELD)
        assert row["reconciliation"]["reason"] == "mismatch" and await _saved() == 0


async def test_leftover_note_of_a_recorded_check_is_removed(setup, tmp_path):
    """A stop between moving the CSV and removing its note must not block the statement."""
    local = tmp_path / "a.csv"
    local.write_text("x")
    pending_csv.keep_unrecorded(str(local), KEY, STORED, {})
    pending_csv.keep(str(local), STORED)
    (note,) = pending_csv.find_unrecorded(KEY)
    note.with_suffix(".csv").unlink()
    record = AsyncMock()

    with patch.object(StatementLogOperations, "record_check", record):
        await pending_csv.record_unrecorded()

    record.assert_not_awaited()
    assert not note.exists() and _kept(tmp_path) == [STORED]


async def test_unrecorded_match_lifts_the_hold_once_recorded(setup, monkeypatch, no_wait):
    setup.extractor.table = BAD
    await setup.run()
    setup.extractor.table = GOOD
    with monkeypatch.context() as patched:
        patched.setattr(StatementLogOperations, "record_check", AsyncMock(side_effect=OSError("db down")))
        await setup.run(override=True)
    assert (await _row())["status"] == "held" and await _saved() == 0

    await setup.run(resume_from_standardization=True)

    assert (await _row())["status"] == "db_inserted" and await _saved() == 2


async def test_recording_is_tried_again(setup, monkeypatch, no_wait):
    record = StatementLogOperations.record_check
    calls = []

    async def fail_once(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise OSError("db down")
        await record(*args, **kwargs)

    monkeypatch.setattr(StatementLogOperations, "record_check", fail_once)

    await setup.run()

    assert len(calls) == 2 and (await _row())["status"] == "db_inserted"


async def test_nothing_is_extracted_without_a_log_row(setup, monkeypatch):
    upsert = StatementLogOperations.upsert_log
    monkeypatch.setattr(StatementLogOperations, "upsert_log", AsyncMock(return_value={"success": False}))
    await setup.run()
    assert setup.extractor.calls == 0

    # The download step's attempt fails, the one before the extraction does not.
    attempts = []

    async def second_time(data):
        attempts.append(data)
        return {"success": False} if len(attempts) == 1 else await upsert(data)

    monkeypatch.setattr(StatementLogOperations, "upsert_log", second_time)
    await setup.run()
    row = await _row()
    assert (row["status"], row["statement_month"], str(row["account_id"])) == ("db_inserted", MONTH, setup.account_id)


async def test_held_path_that_is_not_recorded_keeps_the_csv(setup, tmp_path, monkeypatch):
    setup.extractor.table = BAD
    update = StatementLogOperations.update_status

    async def fail_held(key, status, **fields):
        return False if status == "held" else await update(key, status, **fields)

    with monkeypatch.context() as patched:
        patched.setattr(StatementLogOperations, "update_status", fail_held)
        await setup.run()
    assert (await _row())["held_csv_path"] is None and _kept(tmp_path) == [HELD]

    await setup.run()
    assert (await _row())["held_csv_path"] == HELD and _kept(tmp_path) == []


async def test_stored_path_that_is_not_recorded_is_not_finished(setup, tmp_path, monkeypatch):
    update = StatementLogOperations.update_status

    async def fail_stored(key, status, **fields):
        return False if "csv_cloud_path" in fields else await update(key, status, **fields)

    with monkeypatch.context() as patched:
        patched.setattr(StatementLogOperations, "update_status", fail_stored)
        await setup.run()
    assert await _saved() == 0 and _kept(tmp_path) == [STORED]
    assert await _scalar("SELECT last_statement_date FROM accounts") is None

    await setup.run()
    assert setup.extractor.calls == 1 and await _saved() == 2


# --- Identical rows ---


async def test_identical_purchases_are_all_saved_once(setup):
    setup.extractor.table = _table("10/11/2026 | SHOP | 125.00 Dr", "10/11/2026 | SHOP | 125.00 Dr", PAYMENT)

    await setup.run()
    assert await _amounts() == [125.0, 125.0, 500.0]

    await setup.run(override=True)  # reads every stored CSV again
    assert await _amounts() == [125.0, 125.0, 500.0]


def _transaction(**fields):
    return {"transaction_date": "2026-11-10", "amount": 125.0, "account": "atlas", "description": "SHOP",
            "transaction_type": "debit", "source_file": "a.csv"} | fields


async def test_only_the_missing_copy_is_inserted(setup):
    insert = TransactionOperations.bulk_insert_transactions
    row = _transaction(_count_copies=True)
    await insert([row])

    assert (await insert([row, row]))["inserted_count"] == 1
    assert (await insert([row, row]))["inserted_count"] == 0
    # A deleted copy was stored too.
    await _change("UPDATE transactions SET is_deleted = true")
    assert (await insert([row, row]))["inserted_count"] == 0


TWICE = _table("10/11/2026 | SHOP | 125.00 Dr", "10/11/2026 | SHOP | 125.00 Dr", PAYMENT)
LIVE = "SELECT string_agg(description || ' ' || amount, ', ' ORDER BY description, amount) FROM transactions WHERE NOT is_deleted"


async def _change(statement):
    async with get_session_factory()() as session:
        await session.execute(text(statement))
        await session.commit()


@pytest.mark.parametrize("change", ["is_deleted = true", "description = 'Groceries'"], ids=["deleted", "edited"])
@pytest.mark.parametrize("which", ["LIMIT 1", ""], ids=["one", "both"])
async def test_override_leaves_a_saved_statement_alone(setup, change, which):
    setup.extractor.table = TWICE
    await setup.run()
    await _change(
        f"UPDATE transactions SET {change} WHERE id IN (SELECT id FROM transactions WHERE amount = 125 {which})"
    )
    before = await _scalar(LIVE)

    await setup.run(override=True)

    assert await _scalar(LIVE) == before
    assert await _saved() == 3


async def test_override_does_not_count_rows_of_an_unchecked_csv(setup):
    """Nothing says a row listed twice in it is not the extraction's mistake."""
    setup.storage.files[STORED] = OLD_ROWS + OLD_ROWS.splitlines(keepends=True)[1]
    await _old_statement("db_inserted")
    await setup.run(resume_from_standardization=True, override=True)
    assert await _amounts() == [25.0]

    await setup.run(resume_from_standardization=True, override=True)

    assert await _amounts() == [25.0]


async def test_new_check_of_a_saved_statement_adds_the_missing_row(setup):
    setup.storage.files[STORED] = b"DATE,TRANSACTION DETAILS,AMOUNT (Rs.)\n10/11/2026,SHOP,125.00 Dr\n"
    await _old_statement("db_inserted")
    await setup.run(resume_from_standardization=True, override=True)
    assert await _amounts() == [125.0]
    setup.extractor.table = TWICE
    workflow = setup.workflow()
    (statement,) = await _downloaded(workflow)

    await workflow._process_statement_extraction(statement, override=True)
    await setup.run(resume_from_standardization=True)

    assert (await _row())["status"] == "db_inserted"
    assert await _amounts() == [125.0, 125.0, 500.0]


async def _downloaded(workflow):
    """The statement, although it is finished and would be skipped."""
    with patch.object(StatementLogOperations, "check_already_extracted", AsyncMock(return_value=False)):
        return await workflow._download_statements_from_sender(SENDER, "2026/11/01", "2027/01/31")


async def test_identical_rows_of_other_sources_are_still_duplicates(setup):
    email = _transaction(transaction_source="email_ingestion")
    splitwise = _transaction(account="Splitwise", source_file="splitwise.csv")

    result = await TransactionOperations.bulk_insert_transactions([email, email, splitwise, splitwise])
    assert result["inserted_count"] == 2
    unique = await setup.workflow()._remove_duplicate_transactions([dict(splitwise), dict(splitwise)])
    assert unique == [splitwise]


async def test_same_file_in_two_folders_is_saved_once(setup):
    """A statement from before the check could be stored under two months."""
    for month in ("2026-10", MONTH):
        setup.storage.files[f"{month}/extracted_data/{KEY}.csv"] = GOOD_ROWS
    setup.storage.files[UNLOCKED] = setup._pdf()
    await _old_statement(unlocked_cloud_path=UNLOCKED)
    await StatementLogOperations.upsert_log({"normalized_filename": "atlas_20261101", "statement_month": "2026-10"})

    await setup.run(resume_from_standardization=True)

    assert await _amounts() == [250.0, 500.0]


# --- Cancelling ---


async def test_cancelling_waits_for_the_extraction_and_records_it(setup, monkeypatch):
    setup.extractor.table = BAD
    setup.extractor.proceed.clear()
    monkeypatch.setattr(workflow_routes, "StatementWorkflow", lambda **_: setup.workflow())
    monkeypatch.setattr(workflow_routes, "_resolve_splitwise_dates", AsyncMock(return_value=(None, None)))
    request = WorkflowRunRequest(
        include_email_ingestion=False, include_splitwise=False, start_date="2026/11/01", end_date="2027/01/31"
    )
    job = workflow_routes._JobState("job", request.mode)
    monkeypatch.setitem(workflow_routes._jobs, "job", job)
    monkeypatch.setattr(workflow_routes, "_active_job_id", "job")
    job.task = asyncio.create_task(workflow_routes._run_workflow_task("job", request))
    try:
        assert await asyncio.to_thread(setup.extractor.started.wait, 10)
        for _ in range(2):  # the button can be pressed again
            await workflow_routes.cancel_workflow("job")
            await asyncio.sleep(0.05)
        assert workflow_routes._get_active_job() is job  # so no other job can start
    finally:
        setup.extractor.proceed.set()

    with pytest.raises(asyncio.CancelledError):
        await job.task
    assert workflow_routes._get_active_job() is None and job.status == "cancelled"
    row = await _row()
    assert (row["status"], row["held_csv_path"]) == ("held", HELD)

    await setup.run()
    assert setup.extractor.calls == 1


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
