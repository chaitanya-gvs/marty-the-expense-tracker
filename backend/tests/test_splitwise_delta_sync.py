"""
Splitwise sync asks for what changed since the last complete sync, not for a date range
guessed from the latest Splitwise row.

The range used to start at the date of the newest Splitwise-account row, manual ones
included, so one late-dated manual entry hid every older expense added to Splitwise
afterwards. The cursor now lives in app_settings and only a complete, stored sync moves it.

The database tests need the scratch Postgres, see conftest.scratch_db.
"""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import text

from src.apis.routes import workflow_routes
from src.apis.schemas.workflow import WorkflowRunRequest
from src.services.database_manager.connection import get_session_factory
from src.services.database_manager.operations import TransactionOperations
from src.services.orchestrator.splitwise_processor_helper import (
    CURSOR_OVERLAP,
    FIRST_SYNC_DAYS,
    SplitwiseProcessorHelper,
)
from src.services.orchestrator.statement_workflow import StatementWorkflow

UTC = timezone.utc


# --- The cursor is stored on its own ---


async def test_there_is_no_cursor_before_the_first_sync(scratch_db):
    assert await TransactionOperations.get_splitwise_cursor() is None


async def test_cursor_is_saved_and_read_back_as_the_same_instant(scratch_db):
    started = datetime(2027, 1, 2, 9, 40, 27, tzinfo=UTC)
    await TransactionOperations.set_splitwise_cursor(started)

    assert await TransactionOperations.get_splitwise_cursor() == started


async def test_saving_the_cursor_again_replaces_it(scratch_db):
    await TransactionOperations.set_splitwise_cursor(datetime(2027, 1, 1, tzinfo=UTC))
    await TransactionOperations.set_splitwise_cursor(datetime(2027, 1, 3, tzinfo=UTC))

    assert await TransactionOperations.get_splitwise_cursor() == datetime(2027, 1, 3, tzinfo=UTC)


async def test_a_time_without_a_zone_is_taken_as_utc(scratch_db):
    await TransactionOperations.set_splitwise_cursor(datetime(2027, 1, 2, 9, 40))

    assert await TransactionOperations.get_splitwise_cursor() == datetime(2027, 1, 2, 9, 40, tzinfo=UTC)


async def test_manual_splitwise_rows_and_local_edits_do_not_move_the_cursor(scratch_db):
    """The old cursor was the newest updated_at of any Splitwise row: a local edit moved it."""
    await TransactionOperations.set_splitwise_cursor(datetime(2026, 12, 20, tzinfo=UTC))
    async with get_session_factory()() as session:
        await session.execute(text("""
            INSERT INTO transactions (transaction_date, description, amount, direction, transaction_type,
                                      account, transaction_source, updated_at)
            VALUES ('2026-12-26', 'Momos', 429, 'debit', 'purchase', 'Splitwise', 'manual_entry', now())
        """))
        await session.commit()

    assert await TransactionOperations.get_splitwise_cursor() == datetime(2026, 12, 20, tzinfo=UTC)


async def test_an_unreadable_cursor_is_ignored(scratch_db):
    async with get_session_factory()() as session:
        await session.execute(text(
            "INSERT INTO app_settings (key, value) VALUES ('splitwise_sync_cursor', 'yesterday-ish')"
        ))
        await session.commit()

    assert await TransactionOperations.get_splitwise_cursor() is None


# --- Which fetch the helper makes ---


def _transaction(splitwise_id=1):
    return SimpleNamespace(
        splitwise_id=splitwise_id, date=datetime(2026, 12, 13), description="Roll.Play", amount=4857.0,
        my_share=1883.5, category="General", group_name="Non-group", source="splitwise",
        created_by="me", total_participants=3, participants=["a", "b"], paid_by="Hemani",
        is_payment=False, raw_data={"split_breakdown": None},
    )


@pytest.fixture
def helper(tmp_path):
    service = MagicMock()
    service.get_transactions_for_past_month.return_value = ([], [])
    service.get_transactions_updated_since.return_value = ([], [], None)
    service.get_friends_with_balances.return_value = []
    storage = MagicMock()
    storage.upload_file.return_value = {"success": True}
    previous_month = (datetime(2026, 12, 1), datetime(2026, 12, 31))
    built = SplitwiseProcessorHelper(
        splitwise_service=service, cloud_storage=storage, temp_dir=tmp_path,
        calculate_splitwise_date_range=lambda: previous_month, emit=MagicMock(), log_extra=lambda: {},
    )
    built.service, built.storage = service, storage
    return built


def _with_cursor(monkeypatch, value):
    monkeypatch.setattr(TransactionOperations, "get_splitwise_cursor", AsyncMock(return_value=value))


async def test_with_a_cursor_only_what_changed_since_is_fetched(helper, monkeypatch):
    cursor = datetime(2027, 1, 2, 9, 40, tzinfo=UTC)
    _with_cursor(monkeypatch, cursor)

    await helper.process()

    helper.service.get_transactions_for_past_month.assert_not_called()
    kwargs = helper.service.get_transactions_updated_since.call_args.kwargs
    assert kwargs["updated_after"] == cursor - CURSOR_OVERLAP
    assert CURSOR_OVERLAP >= timedelta(days=1)


async def test_the_first_automatic_sync_looks_back_three_months(helper, monkeypatch):
    _with_cursor(monkeypatch, None)

    await helper.process()

    helper.service.get_transactions_updated_since.assert_not_called()
    kwargs = helper.service.get_transactions_for_past_month.call_args.kwargs
    assert kwargs["end_date"] - kwargs["start_date"] >= timedelta(days=FIRST_SYNC_DAYS)
    assert kwargs["start_date"].hour == 0


async def test_explicit_dates_fetch_exactly_that_range_and_ignore_the_cursor(helper, monkeypatch):
    get_cursor = AsyncMock(return_value=datetime(2027, 1, 2, tzinfo=UTC))
    monkeypatch.setattr(TransactionOperations, "get_splitwise_cursor", get_cursor)
    start, end = datetime(2026, 12, 1), datetime(2027, 1, 2)

    result = await helper.process(custom_start_date=start, custom_end_date=end)

    kwargs = helper.service.get_transactions_for_past_month.call_args.kwargs
    assert (kwargs["start_date"], kwargs["end_date"]) == (start, end)
    helper.service.get_transactions_updated_since.assert_not_called()
    assert result["sync_cursor_after"] is None  # a partial range says nothing about the rest


async def test_an_override_is_a_full_sync_that_leaves_the_cursor_alone(helper, monkeypatch):
    _with_cursor(monkeypatch, datetime(2027, 1, 2, tzinfo=UTC))

    result = await helper.process(override=True)

    helper.service.get_transactions_for_past_month.assert_called_once()
    helper.service.get_transactions_updated_since.assert_not_called()
    assert result["sync_cursor_after"] is None


async def test_an_automatic_sync_reports_when_it_started_even_with_nothing_found(helper, monkeypatch):
    _with_cursor(monkeypatch, datetime(2027, 1, 2, tzinfo=UTC))
    before = datetime.now(UTC)

    result = await helper.process()

    assert result["transaction_count"] == 0
    assert before <= datetime.fromisoformat(result["sync_cursor_after"]) <= datetime.now(UTC)


async def test_an_automatic_sync_with_rows_reports_when_it_started(helper, monkeypatch):
    _with_cursor(monkeypatch, datetime(2027, 1, 2, tzinfo=UTC))
    helper.service.get_transactions_updated_since.return_value = ([_transaction()], [], None)

    result = await helper.process()

    assert result["transaction_count"] == 1
    assert datetime.fromisoformat(result["sync_cursor_after"]).tzinfo is not None


async def test_the_helper_never_writes_the_cursor_itself(helper, monkeypatch):
    """Only the workflow does, once the rows are stored: a failed insert must not skip them."""
    _with_cursor(monkeypatch, None)
    saved = AsyncMock()
    monkeypatch.setattr(TransactionOperations, "set_splitwise_cursor", saved)
    helper.service.get_transactions_for_past_month.return_value = ([_transaction()], [])

    await helper.process()

    saved.assert_not_called()


# --- The workflow saves it only after the rows are stored ---


def _workflow():
    workflow = object.__new__(StatementWorkflow)
    workflow._pending_splitwise_cursor = None
    workflow.job_id = None
    return workflow


async def test_the_cursor_is_saved_when_committed(monkeypatch):
    saved = AsyncMock()
    monkeypatch.setattr(TransactionOperations, "set_splitwise_cursor", saved)
    workflow = _workflow()
    workflow._hold_splitwise_cursor({"sync_cursor_after": "2027-01-02T09:40:27+00:00"})

    await workflow._commit_splitwise_cursor()

    saved.assert_awaited_once_with(datetime(2027, 1, 2, 9, 40, 27, tzinfo=UTC))


async def test_holding_without_committing_saves_nothing(monkeypatch):
    saved = AsyncMock()
    monkeypatch.setattr(TransactionOperations, "set_splitwise_cursor", saved)
    workflow = _workflow()

    workflow._hold_splitwise_cursor({"sync_cursor_after": "2027-01-02T09:40:27+00:00"})

    saved.assert_not_called()


async def test_a_fetch_that_should_not_move_the_cursor_commits_nothing(monkeypatch):
    saved = AsyncMock()
    monkeypatch.setattr(TransactionOperations, "set_splitwise_cursor", saved)
    workflow = _workflow()
    workflow._hold_splitwise_cursor({"sync_cursor_after": None})  # explicit dates or an override

    await workflow._commit_splitwise_cursor()

    saved.assert_not_called()


async def test_a_commit_is_used_once(monkeypatch):
    saved = AsyncMock()
    monkeypatch.setattr(TransactionOperations, "set_splitwise_cursor", saved)
    workflow = _workflow()
    workflow._hold_splitwise_cursor({"sync_cursor_after": "2027-01-02T09:40:27+00:00"})

    await workflow._commit_splitwise_cursor()
    await workflow._commit_splitwise_cursor()

    assert saved.await_count == 1


async def test_failing_to_save_the_cursor_does_not_fail_the_run(monkeypatch):
    monkeypatch.setattr(TransactionOperations, "set_splitwise_cursor", AsyncMock(side_effect=RuntimeError("db down")))
    workflow = _workflow()
    workflow._log_extra = lambda: {}
    workflow._hold_splitwise_cursor({"sync_cursor_after": "2027-01-02T09:40:27+00:00"})

    await workflow._commit_splitwise_cursor()  # the next run just fetches the same again


# --- The route no longer guesses a range ---


async def test_without_dates_the_route_leaves_the_range_to_the_sync(scratch_db):
    """A manual Splitwise row used to set the start date."""
    async with get_session_factory()() as session:
        await session.execute(text("""
            INSERT INTO transactions (transaction_date, description, amount, direction, transaction_type,
                                      account, transaction_source)
            VALUES ('2026-12-26', 'Momos', 429, 'debit', 'purchase', 'Splitwise', 'manual_entry')
        """))
        await session.commit()

    assert await workflow_routes._resolve_splitwise_dates(WorkflowRunRequest()) == (None, None)


async def test_explicit_dates_are_used_as_given(scratch_db):
    request = WorkflowRunRequest(splitwise_start_date="2026-12-01", splitwise_end_date="2027-01-02")

    assert await workflow_routes._resolve_splitwise_dates(request) == (datetime(2026, 12, 1), datetime(2027, 1, 2))


def test_the_date_guessing_helper_is_gone():
    assert not hasattr(workflow_routes, "_get_last_splitwise_date")
    assert asyncio.iscoroutinefunction(workflow_routes._resolve_splitwise_dates)
