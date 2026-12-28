"""
Held statements through the API: list, accept, extract again.

A real database and standardizer; cloud storage, Gmail and the extractor are
fakes, and every amount is made up.
Run from backend/ with: poetry run pytest tests/test_held_statements.py -v
(needs the scratch Postgres, see conftest.scratch_db)
"""
import asyncio
import threading
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest

from main import app
from src.apis.routes import workflow_routes
from src.services.database_manager.operations import StatementLogOperations, TransactionOperations
from src.services.llm.settings_store import NoModelConfigured
from src.services.orchestrator import statement_workflow as workflow_module
from src.services.statement_processor import held, pending_csv
from src.utils.auth_deps import get_current_user
from tests.test_statement_holding import (  # noqa: F401
    BAD, GOOD, HELD, KEY, OLD_ROWS, PAYMENT, STORED, UNLOCKED, _amounts, _kept, _row, _saved, _table, no_wait, setup,
)

SKIPPED = _table("10/11/2026 | SHOP | 25.00 Dr", "n/a | FEE | 9.00 Dr", PAYMENT)


def _http():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


@pytest.fixture
async def api(setup, monkeypatch):  # noqa: F811
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: "tester")
    monkeypatch.setattr(held, "GoogleCloudStorageService", lambda: setup.storage)
    monkeypatch.setattr(held, "_new_workflow", setup.workflow)
    setup.resolve = AsyncMock()
    monkeypatch.setattr(held, "resolve", setup.resolve)
    monkeypatch.setattr(held, "get_document_extractor", lambda _resolved: setup.extractor)
    async with _http() as http:
        yield http
        setup.extractor.proceed.set()
        await _finish()


@pytest.fixture
async def held_id(api, setup):  # noqa: F811
    setup.extractor.table = BAD
    await setup.run()
    return (await _row())["id"]


async def _finish():
    await asyncio.gather(*held._tasks)
    await asyncio.sleep(0)  # the callbacks that release the claims


async def _list(api):
    response = await api.get("/api/statements/held")
    assert response.status_code == 200, response.text
    return response.json()


async def _post(api, statement_id, action, status, body=None):
    response = await api.post(f"/api/statements/held/{statement_id}/{action}", json=body)
    assert response.status_code == status, response.text
    return response.json()["detail"] if status >= 400 else None


async def test_routes_require_auth(scratch_db, monkeypatch):
    monkeypatch.delitem(app.dependency_overrides, get_current_user, raising=False)
    async with _http() as http:
        assert (await http.get("/api/statements/held")).status_code == 401
        for action in ("accept", "reextract"):
            assert (await http.post(f"/api/statements/held/{uuid4()}/{action}")).status_code == 401


# --- List ---


async def test_list_shows_totals_difference_and_rows(api, held_id):
    (item,) = await _list(api)

    assert item.pop("updated_at")
    assert item == {
        "id": str(held_id), "held": True, "account": "atlas", "month": "2026-11", "reason": "mismatch",
        "printed_debits": "250.00", "extracted_debits": "25.00",
        "printed_credits": "500.00", "extracted_credits": "500.00",
        "printed_change": "-250.00", "extracted_change": "-475.00", "difference": "225.00",
        "provider": "openai", "model": "model-a", "cost_usd": 0.0125,
        "rows": [
            {"date": "2026-11-10", "description": "SHOP", "amount": 25.0, "direction": "debit", "skip_reason": None},
            {"date": "2026-11-20", "description": "PAYMENT", "amount": 500.0, "direction": "credit",
             "skip_reason": None},
        ],
        "saved_count": 2, "unsaved_count": 0,
        "can_accept": True, "can_reextract": True, "in_progress": None, "last_error": None,
    }


async def test_list_counts_rows_that_cannot_be_saved(api, setup):  # noqa: F811
    setup.extractor.table = SKIPPED
    await setup.run()

    (item,) = await _list(api)

    assert (item["saved_count"], item["unsaved_count"], item["can_accept"]) == (2, 1, True)
    assert item["rows"][1] == {
        "date": None, "description": "FEE · 9.00 Dr", "amount": None, "direction": None, "skip_reason": "null_date"
    }


async def test_list_survives_unknown_totals_and_unreadable_rows(api, setup):  # noqa: F811
    setup.printed = ("x",) * 7
    await setup.run()
    setup.storage.files.clear()  # downloading now raises

    (item,) = await _list(api)

    assert (item["reason"], item["printed_debits"], item["difference"]) == ("no_totals", None, None)
    assert (item["rows"], item["can_accept"]) == (None, False)


async def test_list_leaves_out_other_statements(api, setup):  # noqa: F811
    await setup.run()
    assert await _list(api) == []


# --- Accept ---


async def test_accept_stores_rows_once(api, setup, held_id):  # noqa: F811
    await _post(api, held_id, "accept", 204)

    assert await _amounts() == [25.0, 500.0]
    row = await _row()
    assert (row["status"], row["csv_cloud_path"]) == ("db_inserted", STORED)
    assert (row["reconciliation"]["reason"], row["reconciliation"]["accepted"]) == ("mismatch", True)
    assert setup.storage.files[STORED] == setup.storage.files[HELD]
    assert await _list(api) == []

    await setup.run(override=True)
    assert await _amounts() == [25.0, 500.0]


async def test_second_accept_is_409(api, held_id):
    first, second = await asyncio.gather(
        *(api.post(f"/api/statements/held/{held_id}/accept") for _ in range(2))
    )
    assert sorted((first.status_code, second.status_code)) == [204, 409]
    await _post(api, held_id, "accept", 409)
    await _post(api, held_id, "reextract", 409)
    assert await _amounts() == [25.0, 500.0]


async def test_accept_is_one_conditional_write(held_id):
    """Holds even without the claims in memory."""
    results = await asyncio.gather(*(StatementLogOperations.accept_held(KEY, STORED) for _ in range(3)))
    assert sorted(results) == [False, False, True]


async def test_accept_uses_the_workflows_email_matching(api, setup, held_id):  # noqa: F811
    await TransactionOperations.bulk_insert_transactions([{
        "transaction_date": "2026-11-10", "amount": 25.0, "account": "atlas", "description": "alert",
        "transaction_type": "debit", "transaction_source": "email_ingestion",
    }])

    await _post(api, held_id, "accept", 204)

    assert await _amounts() == [25.0, 500.0]


async def test_accept_failure_stays_held(api, held_id, monkeypatch):
    insert = TransactionOperations.bulk_insert_transactions
    monkeypatch.setattr(
        TransactionOperations, "bulk_insert_transactions", AsyncMock(return_value={"success": False, "errors": ["x"]})
    )

    assert "still held" in await _post(api, held_id, "accept", 500)

    row = await _row()
    assert (row["status"], row["csv_cloud_path"], row["held_csv_path"]) == ("held", None, HELD)
    assert "accepted" not in row["reconciliation"]
    assert not held.is_busy()

    monkeypatch.setattr(TransactionOperations, "bulk_insert_transactions", insert)
    await _post(api, held_id, "accept", 204)
    assert await _amounts() == [25.0, 500.0]


def _fail_one_row(monkeypatch):
    prepare = TransactionOperations._prepare_transaction_for_insert

    def failing(transaction, **options):
        if transaction["description"] == "SHOP":
            raise ValueError("made up")
        return prepare(transaction, **options)

    monkeypatch.setattr(TransactionOperations, "_prepare_transaction_for_insert", staticmethod(failing))
    return lambda: monkeypatch.setattr(
        TransactionOperations, "_prepare_transaction_for_insert", staticmethod(prepare)
    )


async def test_accept_with_a_failed_row_saves_nothing(api, held_id, monkeypatch):
    repair = _fail_one_row(monkeypatch)

    assert "none of its rows were saved" in await _post(api, held_id, "accept", 500)

    assert (await _row())["status"] == "held" and await _saved() == 0

    repair()
    await _post(api, held_id, "accept", 204)
    assert await _amounts() == [25.0, 500.0]


async def test_failed_accept_leaves_nothing_for_a_matching_extraction_to_repeat(
    api, setup, held_id, monkeypatch  # noqa: F811
):
    setup.extractor.table = _table("10/11/2026 | SHOP | 250.00 Dr", "20/11/2026 | PAYMENT RECEIVED | 500.00 Cr")
    repair = _fail_one_row(monkeypatch)
    await _post(api, held_id, "accept", 500)
    repair()

    await _post(api, held_id, "reextract", 202)
    await _finish()

    assert await _amounts() == [250.0, 500.0]
    assert (await _row())["status"] == "db_inserted"


async def test_failed_accept_touches_no_email_match_or_review(api, held_id, monkeypatch):
    alert = {
        "transaction_date": "2026-11-20", "amount": 500.0, "account": "atlas", "description": "alert",
        "transaction_type": "credit", "transaction_source": "email_ingestion",
    }
    await TransactionOperations.bulk_insert_transactions([alert, alert | {"description": "alert 2"}])
    _fail_one_row(monkeypatch)
    before = await _saved()  # counts the review queue too

    await _post(api, held_id, "accept", 500)

    assert await _saved() == before


async def test_workflow_does_not_finish_a_statement_with_a_failed_row(setup, monkeypatch):  # noqa: F811
    repair = _fail_one_row(monkeypatch)

    result = await setup.run()

    assert (await _row())["status"] == "csv_stored"
    assert result["database_error_count"] == 1 and result["errors"]
    (event,) = setup.event("db_insert_complete")
    assert event["level"] == "warning"

    repair()
    await setup.run()
    assert (await _row())["status"] == "db_inserted"
    assert await _amounts() == [250.0, 500.0]


async def test_accept_interrupted_after_the_write_is_saved_by_the_next_run(api, setup, held_id, monkeypatch):  # noqa: F811
    monkeypatch.setattr(
        workflow_module.StatementWorkflow, "save_stored_csv", AsyncMock(side_effect=asyncio.CancelledError)
    )
    held.claim(KEY, "accept")
    with pytest.raises(asyncio.CancelledError):
        await held.accept(KEY)
    held.release(KEY)
    assert (await _row())["status"] == "csv_stored" and await _saved() == 0

    await setup.run()

    assert await _amounts() == [25.0, 500.0]
    assert (await _row())["status"] == "db_inserted"


async def test_accept_whose_csv_cannot_be_stored_stays_held(api, setup, held_id):  # noqa: F811
    setup.storage.refuse = {"extracted_data"}
    await _post(api, held_id, "accept", 502)
    assert (await _row())["status"] == "held" and await _saved() == 0


async def test_accept_of_a_csv_that_never_uploaded(api, setup, tmp_path):  # noqa: F811
    setup.extractor.table = BAD
    setup.storage.refuse = {"/held/"}
    await setup.run()
    statement_id = (await _row())["id"]
    assert len((await _list(api))[0]["rows"]) == 2
    await _post(api, statement_id, "accept", 503)
    assert _kept(tmp_path) == [HELD]

    setup.storage.refuse = set()
    await _post(api, statement_id, "accept", 204)

    assert await _amounts() == [25.0, 500.0]
    assert _kept(tmp_path) == []


async def test_accept_drops_kept_copies_of_older_extractions(api, setup, held_id, tmp_path):  # noqa: F811
    old = tmp_path / "old.csv"
    old.write_text("DATE,TRANSACTION DETAILS,AMOUNT (Rs.)\n10/11/2026,OLD,1.00 Dr\n")
    pending_csv.keep(str(old), STORED)

    await _post(api, held_id, "accept", 204)

    assert _kept(tmp_path) == []


@pytest.mark.parametrize("table", [
    _table("a | b | c", columns="ONE | TWO | THREE"),
    _table("n/a | SHOP | 250.00 Dr"),
])
async def test_statement_without_usable_rows_cannot_be_accepted(api, setup, table):  # noqa: F811
    setup.extractor.table = table
    await setup.run()
    (item,) = await _list(api)
    assert (item["reason"], item["can_accept"], item["can_reextract"]) == ("parse_failed", False, True)

    await _post(api, item["id"], "accept", 409)

    assert (await _row())["status"] == "held"


async def test_accept_refuses_rows_the_user_has_not_seen(api, setup, held_id):  # noqa: F811
    seen = (await _list(api))[0]["updated_at"]
    await _post(api, held_id, "reextract", 202)
    await _finish()

    assert "changed" in await _post(api, held_id, "accept", 409, {"updated_at": seen})

    seen = (await _list(api))[0]["updated_at"]
    await _post(api, held_id, "accept", 204, {"updated_at": seen})


async def test_unknown_statement_is_404(api):
    for action in ("accept", "reextract"):
        await _post(api, uuid4(), action, 404)


# --- Extract again ---


async def test_unusable_reply_can_only_be_extracted_again(api, setup):  # noqa: F811
    setup.extractor.error, setup.extractor.error_kind = "The model's reply was cut off", "bad_response"
    await setup.run()

    (item,) = await _list(api)
    assert (item["held"], item["reason"], item["rows"], item["saved_count"]) == (True, "parse_failed", [], 0)
    assert (item["can_accept"], item["can_reextract"]) == (False, True)
    assert (item["provider"], item["model"], item["cost_usd"]) == ("openai", "model-a", 0.02)
    await _post(api, item["id"], "accept", 409)

    setup.extractor.error = None
    await _post(api, item["id"], "reextract", 202)
    await _finish()
    assert await _amounts() == [250.0, 500.0] and await _list(api) == []


async def test_unusable_reextract_keeps_the_rows(api, setup, held_id):  # noqa: F811
    setup.extractor.error, setup.extractor.error_kind = "The model's reply was cut off", "bad_response"
    await _post(api, held_id, "reextract", 202)
    await _finish()

    (item,) = await _list(api)
    assert (item["reason"], item["can_accept"], len(item["rows"])) == ("mismatch", True, 2)
    assert "cut off" in item["last_error"]


async def test_held_statement_of_an_older_version_can_be_accepted(api, setup):  # noqa: F811
    setup.storage.files |= {STORED: OLD_ROWS, UNLOCKED: setup._pdf()}
    await StatementLogOperations.upsert_log({
        "normalized_filename": KEY, "statement_month": "2026-11", "status": "csv_stored", "csv_cloud_path": STORED,
    })
    await setup.run(resume_from_standardization=True)
    (item,) = await _list(api)
    assert (item["reason"], item["provider"], item["can_accept"]) == ("mismatch", None, True)

    await _post(api, item["id"], "accept", 204)

    assert await _amounts() == [25.0] and (await _row())["status"] == "db_inserted"


async def test_reextract_that_matches_is_stored(api, setup, held_id):  # noqa: F811
    setup.extractor.table = GOOD

    await _post(api, held_id, "reextract", 202, {"provider": "anthropic", "model": "model-b"})
    await _finish()

    setup.resolve.assert_awaited_once_with("statement_extraction", provider="anthropic", model="model-b")
    assert await _amounts() == [250.0, 500.0]
    row = await _row()
    assert (row["status"], row["csv_cloud_path"], row["held_csv_path"]) == ("db_inserted", STORED, None)
    assert row["reconciliation"]["reason"] == "matched" and "accepted" not in row["reconciliation"]
    assert setup.extractor.thread is not threading.main_thread()
    assert await _list(api) == []


async def test_matching_reextract_with_a_failed_row_stays_held(api, setup, held_id, monkeypatch):  # noqa: F811
    setup.extractor.table = GOOD
    repair = _fail_one_row(monkeypatch)
    await _post(api, held_id, "reextract", 202)
    await _finish()

    assert await _saved() == 0
    (item,) = await _list(api)
    assert (item["held"], item["reason"], item["can_accept"], item["can_reextract"]) == (True, "matched", False, True)
    assert "none of its rows were saved" in item["last_error"] and len(item["rows"]) == 2
    await setup.run()
    assert await _saved() == 0

    repair()
    await _post(api, held_id, "reextract", 202)
    await _finish()
    assert await _amounts() == [250.0, 500.0] and await _list(api) == []


@pytest.mark.parametrize("failure", ["insert", "insert-raises", "upload"])
async def test_matching_reextract_that_is_not_saved_stays_listed(
    api, setup, held_id, monkeypatch, failure  # noqa: F811
):
    setup.extractor.table = GOOD
    insert = TransactionOperations.bulk_insert_transactions
    if failure == "upload":
        setup.storage.refuse = {"extracted_data"}
    else:
        monkeypatch.setattr(TransactionOperations, "bulk_insert_transactions", AsyncMock(
            return_value={"success": False, "errors": ["x"]},
            side_effect=OSError if failure == "insert-raises" else None,
        ))
    await _post(api, held_id, "reextract", 202)
    await _finish()

    (item,) = await _list(api)
    assert item["id"] == str(held_id) and item["reason"] == "matched"
    assert (item["held"], item["can_accept"], item["can_reextract"], item["in_progress"]) == (False, False, False, None)
    assert "next workflow run" in item["last_error"] and len(item["rows"]) == 2
    for action in ("accept", "reextract"):
        await _post(api, held_id, action, 409)

    setup.storage.refuse = set()
    monkeypatch.setattr(TransactionOperations, "bulk_insert_transactions", insert)
    await setup.run()
    assert await _list(api) == []
    assert await _amounts() == [250.0, 500.0]


async def test_matching_reextract_is_listed_until_its_rows_are_saved(api, setup, held_id, monkeypatch):  # noqa: F811
    """If it left the list before that, the page would report success too early."""
    setup.extractor.table = GOOD
    saving, proceed = asyncio.Event(), asyncio.Event()
    insert = TransactionOperations.bulk_insert_transactions

    async def slow(*args, **options):
        saving.set()
        await proceed.wait()
        return await insert(*args, **options)

    monkeypatch.setattr(TransactionOperations, "bulk_insert_transactions", slow)
    await _post(api, held_id, "reextract", 202)
    try:
        await asyncio.wait_for(saving.wait(), 10)
        (item,) = await _list(api)
        assert item["in_progress"] == "reextract"
    finally:
        proceed.set()

    await _finish()
    assert await _list(api) == []


async def test_save_that_ends_while_the_list_is_read_still_shows_as_in_progress(
    api, setup, held_id, monkeypatch  # noqa: F811
):
    """Otherwise the page stops asking and keeps a card for a saved statement."""
    setup.extractor.table = GOOD
    saving, proceed = asyncio.Event(), asyncio.Event()
    insert, read_rows = TransactionOperations.bulk_insert_transactions, held._read_rows

    async def slow_insert(*args, **options):
        saving.set()
        await proceed.wait()
        return await insert(*args, **options)

    async def slow_read(*args):
        rows = await read_rows(*args)
        proceed.set()
        await _finish()
        return rows

    monkeypatch.setattr(TransactionOperations, "bulk_insert_transactions", slow_insert)
    monkeypatch.setattr(held, "_read_rows", slow_read)
    await _post(api, held_id, "reextract", 202)
    try:
        await asyncio.wait_for(saving.wait(), 10)
        (item,) = await _list(api)
    finally:
        proceed.set()

    assert (await _row())["status"] == "db_inserted"
    assert item["in_progress"] == "reextract"
    assert await _list(api) == []


async def test_statements_a_workflow_is_about_to_save_are_not_listed(api, setup, held_id, monkeypatch):  # noqa: F811
    await StatementLogOperations.accept_held(KEY, STORED)
    assert [item["held"] for item in await _list(api)] == [False]
    monkeypatch.setattr(workflow_routes, "_active_job_id", "job")
    assert await _list(api) == []


async def test_reextract_that_fails_stays_held(api, setup, held_id):  # noqa: F811
    setup.extractor.table = _table("10/11/2026 | SHOP | 30.00 Dr", PAYMENT)
    await _post(api, held_id, "reextract", 202)
    await _finish()

    (item,) = await _list(api)
    assert (item["extracted_debits"], item["last_error"], item["in_progress"]) == ("30.00", None, None)
    assert item["rows"][0]["amount"] == 30.0
    assert await _saved() == 0

    setup.extractor.error = "the model is down"
    await _post(api, held_id, "reextract", 202)
    await _finish()

    (item,) = await _list(api)
    assert item["extracted_debits"] == "30.00" and "the model is down" in item["last_error"]
    assert item["can_accept"]


async def test_reextract_runs_once_and_does_not_block(api, setup, held_id):  # noqa: F811
    setup.extractor.started.clear()
    setup.extractor.proceed.clear()
    await _post(api, held_id, "reextract", 202)
    assert await asyncio.to_thread(setup.extractor.started.wait, 10)

    # The server answers meanwhile.
    assert (await _list(api))[0]["in_progress"] == "reextract"
    await _post(api, held_id, "reextract", 409)
    await _post(api, held_id, "accept", 409)
    run = await api.post("/api/workflow/run", json={"mode": "resume"})
    assert run.status_code == 409 and "held statement" in run.json()["detail"]

    setup.extractor.proceed.set()
    await _finish()
    assert setup.extractor.calls == 2  # the run that held it, and one more
    assert not held.is_busy()


async def test_nothing_starts_while_a_workflow_runs(api, setup, held_id, monkeypatch):  # noqa: F811
    monkeypatch.setattr(workflow_routes, "_active_job_id", "job")
    for action in ("accept", "reextract"):
        assert "workflow is running" in await _post(api, held_id, action, 409)
    assert setup.extractor.calls == 1 and (await _row())["status"] == "held"


async def test_reextract_that_cannot_start_releases_the_statement(api, setup, held_id):  # noqa: F811
    setup.resolve.side_effect = NoModelConfigured("No model is set up for statement extraction")
    assert "No model" in await _post(api, held_id, "reextract", 400)
    assert not held.is_busy() and setup.extractor.calls == 1


async def test_reextract_needs_the_stored_pdf(api, setup):  # noqa: F811
    setup.extractor.table = BAD
    setup.storage.refuse = {"unlocked_statements"}
    await setup.run()
    (item,) = await _list(api)
    assert item["can_reextract"] is False
    assert "PDF" in await _post(api, item["id"], "reextract", 409)


async def test_reextract_with_a_lost_pdf_says_so(api, setup, held_id):  # noqa: F811
    setup.storage.download_file = MagicMock(return_value={"success": False, "error": "gone"})
    await _post(api, held_id, "reextract", 202)
    await _finish()
    assert "failed" in (await _row())["last_error"] and (await _row())["status"] == "held"
    assert setup.extractor.calls == 1


async def test_reextract_that_is_not_recorded_is_recorded_first_next_time(
    api, setup, held_id, monkeypatch, no_wait  # noqa: F811
):
    record = StatementLogOperations.record_check
    monkeypatch.setattr(StatementLogOperations, "record_check", AsyncMock(side_effect=OSError))
    setup.extractor.table = GOOD
    await _post(api, held_id, "reextract", 202)
    await _finish()
    assert (await _row())["status"] == "held"
    await _post(api, held_id, "accept", 503)
    monkeypatch.setattr(StatementLogOperations, "record_check", record)

    await _post(api, held_id, "accept", 409)  # it matched, so it is not held now
    assert await _saved() == 0
    await setup.run()

    assert await _amounts() == [250.0, 500.0]
    assert setup.extractor.calls == 2


async def test_seen_is_compared_as_a_time(api, held_id):
    old = datetime(2026, 1, 1, tzinfo=timezone.utc).isoformat()
    await _post(api, held_id, "accept", 409, {"updated_at": old})
