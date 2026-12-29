"""
Held statements: list them, accept one as it is, or extract one again.

One action at a time per statement, and none while a workflow job runs: the
caller checks for a job, then calls ``claim`` without an await in between. The
claims are in memory, like the workflow's own slot (the server is one process),
so a crash frees them. Accepting is also a conditional write to the log.

What a crash leaves behind:
- Accepting, before the write: the statement is still held. After it, the
  statement is an accepted one with a stored CSV, which the next run saves.
- Extracting again: the statement stays held until a new check is recorded.
"""
from __future__ import annotations

import asyncio
import math
import shutil
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

import pandas as pd

from src.services.cloud_storage.gcs_service import GoogleCloudStorageService
from src.services.database_manager.operations import AccountOperations, StatementLogOperations
from src.services.llm.settings_store import resolve
from src.services.orchestrator.data_standardizer_helper import _extract_search_pattern_from_csv_filename
from src.services.orchestrator.statement_workflow import RowsCannotBeSaved, StatementWorkflow
from src.services.orchestrator.transaction_standardizer import TransactionStandardizer
from src.services.statement_processor import pending_csv
from src.services.statement_processor.base_extractor import StatementExtractor
from src.services.statement_processor.document_extractor import get_document_extractor
from src.utils.logger import get_logger

logger = get_logger(__name__)

Action = Literal["accept", "reextract"]

# A statement whose rows could not be read has nothing to accept.
ACCEPTABLE_REASONS = ("mismatch", "no_totals")

NOTHING_SAVED = "Saving failed, so none of its rows were saved. The statement is still held."
SAVED_LATER = "Not all rows are saved yet. The next workflow run tries again."

_in_progress: dict[str, Action] = {}
_tasks: set[asyncio.Task] = set()  # the event loop itself keeps only weak references


class HeldStatementError(Exception):
    """Why an action was refused or failed, in words for the user."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def is_busy() -> bool:
    """Whether any held statement is being accepted or extracted again."""
    return bool(_in_progress)


def claim(key: str, action: Action) -> None:
    if key in _in_progress:
        raise HeldStatementError("This statement is already being accepted or extracted again")
    _in_progress[key] = action


def release(key: str) -> None:
    _in_progress.pop(key, None)


async def find_key(statement_id: UUID) -> str:
    """The log key of a held statement."""
    log = await StatementLogOperations.get_log_by_id(statement_id)
    if log is None:
        raise HeldStatementError("There is no such statement", 404)
    return log["normalized_filename"]


async def list_held(workflow_active: bool = False) -> list[dict[str, Any]]:
    """
    Every held statement with its check and rows. ``rows`` is None if they cannot be read.

    Also those that are no longer held but not saved: leaving the list means
    saved. A running workflow is about to save the ones without an error.
    """
    # Read before the log: a save that ends meanwhile then shows as in progress, and the
    # page asks again. The other way round it would show as one that is not saved.
    in_progress = dict(_in_progress)
    logs = [
        log for log in await StatementLogOperations.get_held()
        if log["status"] == "held" or log["last_error"] or not workflow_active
    ]
    if not logs:
        return []
    try:
        storage = GoogleCloudStorageService()
    except Exception:
        logger.error("Could not open cloud storage to read held statements", exc_info=True)
        storage = None
    return list(await asyncio.gather(*(_describe(log, storage, in_progress) for log in logs)))


async def _describe(log: dict[str, Any], storage: Any, in_progress: dict[str, Action]) -> dict[str, Any]:
    key = log["normalized_filename"]
    is_held = log["status"] == "held"
    check = log["reconciliation"] or {}
    try:
        rows = [_row_out(row) for row in await _read_rows(log, storage)]
    except Exception:
        logger.warning(f"Could not read the rows of held statement {key}", exc_info=True)
        rows = None
    unsaved = sum(row["skip_reason"] is not None for row in rows or [])
    saved = len(rows or []) - unsaved
    return {
        **check,
        "id": log["id"],
        "held": is_held,
        "account": log["account_nickname"] or key,
        "month": log["statement_month"],
        "provider": log["extraction_provider"],
        "model": log["extraction_model"],
        "cost_usd": log["extraction_cost"],
        "rows": rows,
        "saved_count": saved,
        "unsaved_count": unsaved,
        "can_accept": is_held and saved > 0 and check.get("reason") in ACCEPTABLE_REASONS,
        "can_reextract": is_held and _can_reextract(log),
        "in_progress": in_progress.get(key),
        "last_error": log["last_error"] or (None if is_held else SAVED_LATER),
        "updated_at": log["updated_at"],
    }


def _row_out(row: dict[str, Any]) -> dict[str, Any]:
    skip_reason = row.get("_skip_reason")
    if skip_reason:
        # Its fields are unusable, so show what the extraction had.
        cells = (row.get("raw_data") or {}).values()
        text = " · ".join(str(c) for c in cells if c and not (isinstance(c, float) and math.isnan(c)))
        return {"date": None, "description": text, "amount": None, "direction": None, "skip_reason": skip_reason}
    return {
        "date": row["transaction_date"],
        "description": row["description"],
        "amount": row["amount"],
        "direction": row["transaction_type"],
        "skip_reason": None,
    }


async def _download(storage: Any, cloud_path: str, target: Path) -> None:
    result = await asyncio.to_thread(storage.download_file, cloud_path, str(target))
    if not result.get("success"):
        raise RuntimeError(f"Could not download {cloud_path}: {result.get('error')}")


async def _standardize(csv_file: Path, key: str) -> list[dict[str, Any]]:
    """The rows as saving them would read them, with those it would skip."""
    filename = f"{key}.csv"
    standardized = await TransactionStandardizer().process_with_dynamic_method(
        pd.read_csv(csv_file), _extract_search_pattern_from_csv_filename(filename), filename
    )
    rows = standardized.to_dict("records")
    # A column of texts and None can hold NaN for None.
    return [{k: None if isinstance(v, float) and math.isnan(v) else v for k, v in row.items()} for row in rows]


async def _read_rows(log: dict[str, Any], storage: Any) -> list[dict[str, Any]]:
    key = log["normalized_filename"]
    cloud_path = log["held_csv_path"] or log["csv_cloud_path"]
    if not cloud_path:  # its upload failed
        kept = pending_csv.find_held(key) or pending_csv.find(key)
        if not kept and (log["reconciliation"] or {}).get("reason") == "parse_failed":
            return []  # the extraction gave no table
        if not kept:
            raise FileNotFoundError(f"No CSV of held statement {key}")
        return await _standardize(kept[-1], key)
    if storage is None:
        raise RuntimeError("Cloud storage is not available")
    with tempfile.TemporaryDirectory() as folder:
        csv_file = Path(folder) / f"{key}.csv"
        await _download(storage, cloud_path, csv_file)
        return await _standardize(csv_file, key)


def _can_reextract(log: dict[str, Any]) -> bool:
    return bool(log["unlocked_cloud_path"] and log["email_date"])


async def _held_log(key: str) -> dict[str, Any]:
    """The log row, after writing any check that is still waiting to be recorded."""
    if pending_csv.find_unrecorded(key):
        await pending_csv.record_unrecorded(key)
        if pending_csv.find_unrecorded(key):
            raise HeldStatementError("The last extraction could not be recorded yet. Try again later.", 503)
    log = await StatementLogOperations.get_log(key)
    if log is None or log["status"] != "held":
        raise HeldStatementError("This statement is no longer held")
    return log


def _new_workflow() -> StatementWorkflow:
    """The workflow's own steps, without Gmail."""
    return StatementWorkflow(account_ids=[], enable_secondary_account=False)


async def accept(key: str, seen: datetime | None = None) -> None:
    """
    Save a held statement's rows although they do not match its totals.

    ``seen`` is the ``updated_at`` the user was shown: rows from an extraction
    since then are not the ones they accepted. The statement must be claimed.
    """
    log = await _held_log(key)
    if seen is not None and seen != log["updated_at"]:
        raise HeldStatementError("This statement has changed since you opened it. Look at it again first.")
    if (log["reconciliation"] or {}).get("reason") not in ACCEPTABLE_REASONS:
        raise HeldStatementError("None of this statement's rows could be read, so there is nothing to accept")

    workflow = _new_workflow()
    try:
        stored_path = await _store_csv(log, workflow)
        # Copies of older extractions. Once accepted, one of them could be uploaded over this CSV.
        pending_csv.discard(key)
        if not await StatementLogOperations.accept_held(key, stored_path):
            raise HeldStatementError("This statement is no longer held")
        await _save_accepted(key, stored_path, workflow)
    finally:
        shutil.rmtree(workflow.temp_dir, ignore_errors=True)


async def _store_csv(log: dict[str, Any], workflow: StatementWorkflow) -> str:
    """Copy the held CSV to where statements are saved from. It is not used while the log says held."""
    key, storage = log["normalized_filename"], workflow.cloud_storage
    held_path = log["held_csv_path"]
    if not held_path:
        for path in pending_csv.find_held(key):
            held_path = await pending_csv.upload(storage, path, job_id=log["job_id"])
        if not held_path:
            raise HeldStatementError("This statement's rows are not in cloud storage. Try again later.", 503)
    stored_path = f"{Path(held_path).parts[0]}/extracted_data/{key}.csv"
    csv_file = workflow.temp_dir / f"held_{key}.csv"
    try:
        await _download(storage, held_path, csv_file)
        rows = await _standardize(csv_file, key)
    except Exception:
        logger.error(f"Could not read held statement {key}", exc_info=True)
        raise HeldStatementError("The statement's rows could not be read. It is still held.", 502) from None
    if all(row.get("_skip_reason") for row in rows):
        raise HeldStatementError("None of this statement's rows can be saved, so there is nothing to accept")
    result = await asyncio.to_thread(
        storage.upload_file, local_file_path=str(csv_file), cloud_path=stored_path, content_type="text/csv"
    )
    if not result.get("success"):
        raise HeldStatementError("The statement could not be stored. It is still held.", 502)
    return stored_path


async def _save(key: str, stored_path: str, workflow: StatementWorkflow) -> bool:
    try:
        return await workflow.save_stored_csv(stored_path)
    except RowsCannotBeSaved:
        raise
    except Exception:
        logger.error(f"Could not save statement {key}", exc_info=True)
        return False


async def _save_accepted(key: str, stored_path: str, workflow: StatementWorkflow) -> None:
    try:
        if await _save(key, stored_path, workflow):
            return
    except RowsCannotBeSaved:
        pass
    try:
        await StatementLogOperations.hold_again(key, NOTHING_SAVED)
    except Exception:
        logger.error(f"Could not hold statement {key} again", exc_info=True)
        raise HeldStatementError(SAVED_LATER, 500) from None
    raise HeldStatementError(NOTHING_SAVED, 500)


async def start_reextract(key: str, provider: str | None = None, model: str | None = None) -> None:
    """
    Extract a held statement again, which costs money, in the background.

    Raises if it cannot start, NoModelConfigured included. Later failures go to
    the log's ``last_error``. The statement must be claimed; the claim is
    released when the extraction ends, or here if it does not start.
    """
    try:
        log = await _held_log(key)
        if not _can_reextract(log):
            raise HeldStatementError("Its PDF is not stored yet. The next workflow run stores it.")
        account = await AccountOperations.get_account_by_slug(_extract_search_pattern_from_csv_filename(f"{key}.csv"))
        if not account or not account["parser_key"]:
            raise HeldStatementError("The statement's account no longer exists or has no statement parser")
        extractor = get_document_extractor(await resolve("statement_extraction", provider=provider, model=model))
        task = asyncio.create_task(_reextract(log, account, extractor))
    except BaseException:
        release(key)
        raise
    _tasks.add(task)

    def finished(done: asyncio.Task) -> None:
        _tasks.discard(done)
        release(key)

    task.add_done_callback(finished)


async def _reextract(log: dict[str, Any], account: dict[str, Any], extractor: StatementExtractor) -> None:
    key = log["normalized_filename"]
    workflow = None
    error = None
    try:
        workflow = _new_workflow()
        pdf = workflow.temp_dir / f"{key}.pdf"  # the CSV is named after it
        await _download(workflow.cloud_storage, log["unlocked_cloud_path"], pdf)
        statement = {
            "normalized_filename": pdf.name,
            "account_slug": account["slug"],
            "account_nickname": account["nickname"],
            "parser_key": account["parser_key"],
            "email_date": log["email_date"],
        }
        result = await workflow._extractor_helper.extract(str(pdf), statement, extractor, key, log["job_id"])
        if result is None:
            if pending_csv.find_unrecorded(key):
                error = "The new extraction could not be recorded. The next action or run records it."
        elif result.get("csv_cloud_path"):
            try:
                if not await _save(key, result["csv_cloud_path"], workflow):
                    error = SAVED_LATER
            except RowsCannotBeSaved:
                # Another run would fail too, so it needs the user again.
                await StatementLogOperations.hold_again(key, NOTHING_SAVED)
        elif not result.get("held"):
            error = SAVED_LATER  # its CSV did not upload
    except Exception:
        logger.error(f"Could not extract held statement {key} again", exc_info=True)
        error = "Extracting it again failed. The server log says why."
    finally:
        if workflow is not None:
            shutil.rmtree(workflow.temp_dir, ignore_errors=True)
    if error:
        await StatementLogOperations.set_error(key, error)
