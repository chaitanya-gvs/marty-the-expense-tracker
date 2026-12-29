"""Helper class for statement PDF extraction logic extracted from StatementWorkflow."""

from __future__ import annotations

import asyncio
import shutil
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Optional

import pandas as pd

from src.services.database_manager.operations import StatementLogOperations
from src.services.llm.settings_store import NoModelConfigured
from src.services.statement_processor import pending_csv
from src.services.statement_processor.base_extractor import StatementExtractor
from src.services.statement_processor.empty_statement import is_empty_statement
from src.services.statement_processor.reconciliation import (
    NOTHING_EXTRACTED, Reconciliation, reconcile, rows_may_be_saved, why_held,
)
from src.services.statement_processor.totals import read_totals
from src.utils.logger import get_logger

logger = get_logger(__name__)

# Waits before trying again to write a check to the log.
RECORD_RETRY_SECONDS = (1, 5)


async def check_extraction(
    standardizer: Any, csv_file: str, unlocked_pdf: str, account_slug: str, parser_key: str,
    log_extra: Optional[Dict[str, Any]] = None,
) -> Reconciliation:
    """
    Compare the rows that would be saved with the statement's printed totals.

    Whatever cannot be read or standardized counts as nothing, so it fails
    the check. Raising instead would pay for the extraction again on every run.
    """
    try:
        # The same steps as when the CSV is read back from cloud storage to be saved.
        standardized = await standardizer.process_with_dynamic_method(
            pd.read_csv(csv_file), account_slug, Path(csv_file).name
        )
        rows = standardized.to_dict("records")
    except Exception:
        logger.error(f"Could not standardize {Path(csv_file).name}", exc_info=True, extra=log_extra)
        rows = []
    try:
        totals = await asyncio.to_thread(read_totals, unlocked_pdf, parser_key)
    except Exception:
        logger.error(f"Could not read the totals of {Path(csv_file).name}", exc_info=True, extra=log_extra)
        totals = None

    check = reconcile(rows, totals)
    # A CSV always has rows. None left is a failure, even if the statement says nothing moved.
    if all(row.get("_skip_reason") for row in rows):
        check = replace(check, ok=False, reason="parse_failed")
    return check


class StatementExtractorHelper:
    """Handles PDF unlocking and data extraction for a single bank statement."""

    def __init__(
        self,
        get_document_extractor: Callable[[], Awaitable[StatementExtractor]],
        cloud_storage: Any,
        transaction_standardizer: Any,
        unlock_pdf_async: Callable,
        check_unlocked_pdf_in_gcs: Callable,
        check_statement_already_extracted: Callable,
        temp_dir: Path,
        emit: Callable,
        log_extra: Callable,
    ) -> None:
        self.get_document_extractor = get_document_extractor
        self.cloud_storage = cloud_storage
        self.transaction_standardizer = transaction_standardizer
        self.unlock_pdf_async = unlock_pdf_async
        self.check_unlocked_pdf_in_gcs = check_unlocked_pdf_in_gcs
        self.check_statement_already_extracted = check_statement_already_extracted
        self.temp_dir = temp_dir
        self.emit = emit
        self.log_extra = log_extra

    async def process(
        self,
        statement_data: Dict[str, Any],
        job_id: Optional[str] = None,
        override: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """
        Process statement for data extraction and unlock PDF.

        The extracted rows are checked against the totals printed on the
        statement. If they do not add up, the statement is held: its CSV goes to
        ``held/``, never to ``extracted_data/``, and the result is ``{"held": True}``.
        A held statement is not extracted again unless override=True.

        A CSV kept from a failed upload is uploaded instead of extracting again. If
        an older version kept it without checking it, it is checked first.

        3-tier skip logic (applied when override=False):
          Tier 1 — CSV already in GCS?       → skip everything
          Tier 2 — Unlocked PDF already in GCS? → download it, skip local unlock, run extraction
          Tier 3 — Neither                    → full path: unlock locally, extract, upload both
        When override=True all tiers are bypassed and the full path is always taken.

        Raises NoModelConfigured if there is nothing to extract with.
        """
        try:
            temp_file_path = statement_data["temp_file_path"]
            normalized_filename = statement_data["normalized_filename"]
            log_key = statement_data.get("log_key") or normalized_filename.replace("_locked.pdf", "")

            account_id = statement_data["account_id"]
            account_slug = statement_data["account_slug"]
            parser_key = statement_data["parser_key"]
            account_nickname = statement_data["account_nickname"]

            unlocked_path = None
            unchecked_csv = None
            log = await self._ensure_log(log_key, statement_data, job_id)

            if not override:
                if pending_csv.find_unrecorded(log_key):
                    await pending_csv.record_unrecorded(log_key)
                    if pending_csv.find_unrecorded(log_key):
                        self._emit_unrecorded(normalized_filename)
                        return None
                    # Its CSV now waits like any other that did not upload.
                    for path in pending_csv.find_held(log_key):
                        await pending_csv.upload(self.cloud_storage, path, job_id=job_id)
                    log = await StatementLogOperations.get_log(log_key)

                if log["status"] == "held":
                    logger.info(f"{normalized_filename} is held for review", extra=self.log_extra())
                    return {"held": True}

                kept = pending_csv.find(log_key)
                if kept and rows_may_be_saved(log):
                    return await self._upload_kept_csv(kept[-1], normalized_filename, account_nickname, job_id)
                if kept and not log["reconciliation"]:
                    unchecked_csv = kept[-1]

                # Tier 1: CSV already extracted? Check DB first, fall back to GCS scan.
                already_extracted = await StatementLogOperations.check_already_extracted(log_key)
                # Once checked, only the file the log names counts, not whatever the scan finds.
                if not already_extracted and not log["reconciliation"]:
                    already_extracted = await self.check_statement_already_extracted(statement_data)
                if already_extracted:
                    logger.info(
                        f"Skipping extraction for {normalized_filename} - data already exists",
                        extra=self.log_extra(),
                    )
                    self.emit(
                        "extraction_skipped", "extraction",
                        f"Skipping {normalized_filename} — already extracted",
                        level="info",
                        data={"filename": normalized_filename, "account": account_nickname},
                    )
                    return {
                        "success": True,
                        "skipped": True,
                        "reason": "Data already extracted",
                        "extraction_schema": "skipped",
                        "csv_cloud_path": "already_exists",
                    }

                # Tier 2: Unlocked PDF already in GCS?
                unlocked_gcs_path = await self.check_unlocked_pdf_in_gcs(statement_data)
                if unlocked_gcs_path:
                    unlocked_filename = normalized_filename.replace("_locked.pdf", ".pdf")
                    temp_unlocked = self.temp_dir / unlocked_filename
                    download_result = self.cloud_storage.download_file(unlocked_gcs_path, str(temp_unlocked))
                    if download_result.get("success"):
                        unlocked_path = str(temp_unlocked)
                        logger.info(
                            f"Resuming extraction from the stored unlocked PDF: {unlocked_gcs_path}",
                            extra=self.log_extra(),
                        )
                        self.emit(
                            "pdf_resume_from_gcs", "pdf_unlock",
                            f"Using existing unlocked PDF from storage for {normalized_filename}",
                            level="info",
                            data={
                                "filename": normalized_filename,
                                "account": account_nickname,
                                "gcs_path": unlocked_gcs_path,
                            },
                        )
                    else:
                        logger.warning(
                            f"Failed to download unlocked PDF from storage ({unlocked_gcs_path}), falling back to local unlock",
                            extra=self.log_extra(),
                        )

            # Tier 3 (or override, or Tier 2 download failed): unlock locally
            if unlocked_path is None:
                self.emit(
                    "pdf_unlock_started", "pdf_unlock",
                    f"Unlocking {normalized_filename}",
                    data={"filename": normalized_filename, "account": account_nickname},
                )
                unlock_result = await self.unlock_pdf_async(temp_file_path, account_id, account_slug)
                if not unlock_result.get("success"):
                    logger.warning(f"Could not unlock PDF: {normalized_filename}", extra=self.log_extra())
                    self.emit(
                        "pdf_unlock_failed", "pdf_unlock",
                        f"Could not unlock {normalized_filename}: {unlock_result.get('error', 'unknown error')}",
                        level="warning",
                        data={"filename": normalized_filename, "error": unlock_result.get("error")},
                    )
                    unlocked_path = temp_file_path
                else:
                    unlocked_path = unlock_result.get("unlocked_path")
                    logger.info(f"Successfully unlocked PDF: {normalized_filename}", extra=self.log_extra())
                    self.emit(
                        "pdf_unlocked", "pdf_unlock",
                        f"Unlocked {normalized_filename}",
                        level="success",
                        data={"filename": normalized_filename, "account": account_nickname},
                    )
                    try:
                        await StatementLogOperations.update_status(
                            log_key, "pdf_unlocked", job_id=job_id
                        )
                    except Exception:
                        logger.warning(
                            f"Failed to update log status to pdf_unlocked for {log_key}",
                            exc_info=True,
                            extra=self.log_extra(),
                        )

            # Nothing to extract: record it as done without paying for extraction.
            if is_empty_statement(unlocked_path, parser_key):
                return await self._record_empty_statement(log_key, normalized_filename, account_nickname, job_id)

            if unchecked_csv:
                csv_file = self.temp_dir / unchecked_csv.name
                shutil.copyfile(unchecked_csv, csv_file)  # the kept copy is discarded once checked
                stored = {
                    "success": True,
                    "saved_path": str(csv_file),
                    "csv_intended_cloud_path": unchecked_csv.relative_to(pending_csv.PENDING_DIR).as_posix(),
                }
                return await self._check_and_store(stored, unlocked_path, statement_data, log_key, job_id)

            return await self.extract(
                unlocked_path, statement_data, await self.get_document_extractor(), log_key, job_id
            )

        except NoModelConfigured:
            raise  # the same for every statement, so the caller stops
        except Exception as e:
            logger.error("Error processing statement extraction", exc_info=True, extra=self.log_extra())
            self.emit(
                "extraction_failed", "extraction",
                f"Unexpected error extracting {statement_data.get('normalized_filename', 'unknown')}: {e}",
                level="error",
                data={"filename": statement_data.get("normalized_filename"), "error": str(e)},
            )
            _log_key = statement_data.get("log_key") or statement_data.get("normalized_filename", "").replace(
                "_locked.pdf", ""
            )
            if _log_key:
                try:
                    await StatementLogOperations.set_error(_log_key, str(e))
                except Exception:
                    logger.warning(
                        f"Failed to set error in log for {_log_key}",
                        exc_info=True,
                        extra=self.log_extra(),
                    )
            return None

    async def extract(
        self,
        unlocked_path: str,
        statement_data: Dict[str, Any],
        document_extractor: StatementExtractor,
        log_key: str,
        job_id: Optional[str],
    ) -> Optional[Dict[str, Any]]:
        """
        Extract an unlocked statement, check its rows, and store or hold its CSV.

        Returns the extraction with ``csv_cloud_path`` if it was stored,
        ``{"held": True}``, or None if it failed, which the log then says.

        A reply that was paid for but cannot be used is held too, or every run
        would pay for another. An earlier extraction's rows are kept instead.
        """
        log = await StatementLogOperations.get_log(log_key)
        normalized_filename = statement_data["normalized_filename"]
        account_slug = statement_data["account_slug"]
        parser_key = statement_data["parser_key"]
        account_nickname = statement_data["account_nickname"]
        self.emit(
            "extraction_started", "extraction",
            f"Extracting transactions from {normalized_filename} ({account_nickname})",
            data={"filename": normalized_filename, "account": account_nickname},
        )
        # In a thread: it can take minutes, and the server has one event loop.
        extraction_result = await asyncio.to_thread(
            document_extractor.extract_from_pdf,
            pdf_path=unlocked_path,
            parser_key=parser_key,
            account_slug=account_slug,
            save_results=True,
            email_date=statement_data.get("email_date"),
        )

        # Emit page-filter diagnostics so the UI can show which pages were sent for extraction
        kept_pages = extraction_result.get("kept_pages")
        if kept_pages is not None:
            fallback = extraction_result.get("page_filter_fallback", False)
            self.emit(
                "pdf_pages_filtered", "pdf_page_filter",
                f"Page filter: kept {len(kept_pages)} page(s) from {normalized_filename}"
                + (" (fallback: all pages)" if fallback else f" — pages {[p + 1 for p in kept_pages]}"),
                data={
                    "filename": normalized_filename,
                    "kept_pages": [p + 1 for p in kept_pages],
                    "kept_count": len(kept_pages),
                    "fallback": fallback,
                },
            )

        if extraction_result.get("success"):
            return await self._check_and_store(extraction_result, unlocked_path, statement_data, log_key, job_id)

        error = extraction_result.get("error", "unknown error")
        if extraction_result.get("error_kind") == "bad_response" and not self._has_checked_rows(log, log_key):
            pending_csv.discard(log_key)
            if not await self._record_check(NOTHING_EXTRACTED, extraction_result, log_key):
                self._emit_unrecorded(normalized_filename)
                return None
            return await self._hold(
                NOTHING_EXTRACTED, extraction_result, log_key, statement_data, unlocked_path, job_id
            )

        logger.error(f"Failed to extract data from: {normalized_filename}", extra=self.log_extra())
        self.emit(
            "extraction_failed", "extraction",
            f"Failed to extract data from {normalized_filename}",
            level="error",
            data={"filename": normalized_filename, "account": account_nickname},
        )
        try:
            await StatementLogOperations.set_error(log_key, f"Extraction failed: {error}")
        except Exception:
            logger.warning(f"Failed to set error in log for {log_key}", exc_info=True, extra=self.log_extra())
        return None

    @staticmethod
    def _has_checked_rows(log: Optional[Dict[str, Any]], log_key: str) -> bool:
        """Whether an earlier extraction left rows that were checked and are still there."""
        if any(note.with_suffix(".csv").exists() for note in pending_csv.find_unrecorded(log_key)):
            return True
        check = (log or {}).get("reconciliation")
        if not check or check.get("reason") == "parse_failed":
            return False
        return bool(
            log["held_csv_path"] or log["csv_cloud_path"]
            or pending_csv.find(log_key) or pending_csv.find_held(log_key)
        )

    async def _check_and_store(
        self, extraction_result: Dict[str, Any], unlocked_path: str, statement_data: Dict[str, Any],
        log_key: str, job_id: Optional[str],
    ) -> Optional[Dict[str, Any]]:
        """Check the rows of a local CSV, then store or hold it. Returns what ``extract`` does."""
        normalized_filename = statement_data["normalized_filename"]
        account_slug = statement_data["account_slug"]
        saved_path = extraction_result["saved_path"]
        check = await self._check(saved_path, unlocked_path, account_slug, statement_data["parser_key"])
        # Copies of an earlier extraction, which this one replaces.
        pending_csv.discard(log_key)
        if not await self._record_check(check, extraction_result, log_key):
            self._emit_unrecorded(normalized_filename)
            return None
        if not check.ok:
            return await self._hold(check, extraction_result, log_key, statement_data, unlocked_path, job_id)

        csv_cloud_path = await asyncio.to_thread(
            self._upload_csv, saved_path, extraction_result["csv_intended_cloud_path"], account_slug, unlocked_path
        )
        # Only the file the log names may be saved, so an unnamed one is not stored.
        if csv_cloud_path and await StatementLogOperations.update_status(
            log_key, "csv_stored", csv_cloud_path=csv_cloud_path, job_id=job_id
        ):
            extraction_result["csv_cloud_path"] = csv_cloud_path

        logger.info(f"Extracted data from: {normalized_filename}", extra=self.log_extra())
        self.emit(
            "extraction_complete", "extraction",
            f"Extracted data from {normalized_filename}",
            level="success",
            data={
                "filename": normalized_filename,
                "account": statement_data["account_nickname"],
                "csv_cloud_path": extraction_result.get("csv_cloud_path"),
                "row_count": extraction_result.get("row_count"),
            },
        )
        if not extraction_result.get("csv_cloud_path"):
            self._keep_csv(saved_path, extraction_result["csv_intended_cloud_path"], normalized_filename)
            await StatementLogOperations.update_status(log_key, "csv_extracted", job_id=job_id)
        return extraction_result

    async def _check(
        self, csv_file: str, unlocked_pdf: str, account_slug: str, parser_key: str
    ) -> Reconciliation:
        return await check_extraction(
            self.transaction_standardizer, csv_file, unlocked_pdf, account_slug, parser_key, self.log_extra()
        )

    async def _ensure_log(
        self, log_key: str, statement_data: Dict[str, Any], job_id: Optional[str]
    ) -> Dict[str, Any]:
        """The statement's log row, added if the download step could not. Raises if there is none:
        an extraction whose result cannot be recorded would be paid for again."""
        log = await StatementLogOperations.get_log(log_key)
        if log is None:
            await StatementLogOperations.upsert_log({
                "normalized_filename": log_key,
                "job_id": job_id,
                **{
                    field: statement_data.get(field)
                    for field in ("sender_email", "email_date", "statement_month", "account_id", "account_nickname")
                },
            })
            log = await StatementLogOperations.get_log(log_key)
        if log is None:
            raise RuntimeError("The statement could not be added to the processing log")
        return log

    async def _record_check(
        self, check: Reconciliation, extraction_result: Dict[str, Any], log_key: str
    ) -> bool:
        """Write the check to the log. If that keeps failing, keep it with the CSV for a later run."""
        arguments = {
            "provider": extraction_result.get("provider"),
            "model": extraction_result.get("model"),
            "cost": extraction_result.get("cost_usd"),
            "reconciliation": check.as_json(),
            "held": not check.ok,
        }
        for delay in (*RECORD_RETRY_SECONDS, None):
            try:
                await StatementLogOperations.record_check(log_key, **arguments)
                return True
            except Exception:
                logger.warning(f"Failed to record the check of {log_key}", exc_info=True, extra=self.log_extra())
                if delay is not None:
                    await asyncio.sleep(delay)
        saved_path = extraction_result.get("saved_path")
        cloud_path = extraction_result["csv_intended_cloud_path"] if saved_path else None
        if saved_path and not check.ok:
            cloud_path = self._held_path(cloud_path, log_key)
        pending_csv.keep_unrecorded(saved_path, log_key, cloud_path, arguments)
        return False

    def _emit_unrecorded(self, normalized_filename: str) -> None:
        self.emit(
            "check_not_recorded", "extraction",
            f"Could not record the check of {normalized_filename}; the next run will try again without extracting it",
            level="error", data={"filename": normalized_filename},
        )

    @staticmethod
    def _held_path(csv_cloud_path: str, log_key: str) -> str:
        return f"{Path(csv_cloud_path).parts[0]}/held/{log_key}.csv"

    async def _hold(
        self, check: Reconciliation, extraction_result: Dict[str, Any], log_key: str,
        statement_data: Dict[str, Any], source_pdf: str, job_id: Optional[str],
    ) -> Dict[str, Any]:
        """Put a held statement's CSV, if it has one, aside for review. The log already says it is held."""
        filename = statement_data["normalized_filename"]
        saved_path = extraction_result.get("saved_path")
        if saved_path:
            held_path = self._held_path(extraction_result["csv_intended_cloud_path"], log_key)
            if not (
                await asyncio.to_thread(
                    self._upload_csv, saved_path, held_path, statement_data["account_slug"], source_pdf
                )
                and await StatementLogOperations.update_status(log_key, "held", held_csv_path=held_path, job_id=job_id)
            ):
                self._keep_csv(saved_path, held_path, filename)

        reason = why_held(check) if saved_path else extraction_result["error"]
        logger.warning(f"Holding {filename}: {reason}", extra=self.log_extra())
        self.emit(
            "statement_held", "extraction",
            f"Held {filename} for review: {reason}",
            level="warning",
            data={
                "filename": filename,
                "log_key": log_key,
                "account": statement_data["account_nickname"],
                **check.as_json(),
            },
        )
        return {"held": True, "extraction_schema": extraction_result.get("extraction_schema")}

    def _upload_csv(
        self, csv_file: str, cloud_path: str, account_slug: str, source_pdf: str
    ) -> Optional[str]:
        """Upload an extracted CSV; return its cloud path, or None if it did not upload."""
        try:
            upload_result = self.cloud_storage.upload_file(
                local_file_path=csv_file,
                cloud_path=cloud_path,
                content_type="text/csv",
                metadata={
                    "account_slug": account_slug,
                    "source_pdf": str(source_pdf),
                    "upload_timestamp": datetime.now().isoformat(),
                    "file_type": "extracted_csv",
                },
            )
            if upload_result.get("success"):
                logger.info(f"Uploaded CSV to GCS: {cloud_path}", extra=self.log_extra())
                return cloud_path
            logger.error(f"Failed to upload CSV to GCS: {upload_result.get('error')}", extra=self.log_extra())
        except Exception:
            logger.error("Error uploading CSV to GCS", exc_info=True, extra=self.log_extra())
        return None

    def _keep_csv(self, saved_path: str, cloud_path: Optional[str], normalized_filename: str) -> None:
        """Keep a CSV that did not upload. Without a copy, the next run extracts again."""
        try:
            pending_csv.keep(saved_path, cloud_path)
            message = f"Could not upload the CSV for {normalized_filename}; the next run will retry the upload"
        except Exception:
            logger.warning(f"Failed to keep CSV for {normalized_filename}", exc_info=True, extra=self.log_extra())
            message = f"Could not upload or keep the CSV for {normalized_filename}; it must be extracted again"
        self.emit(
            "gcs_upload_failed", "gcs_upload", message,
            level="warning", data={"filename": normalized_filename},
        )

    async def _upload_kept_csv(
        self, path: Path, normalized_filename: str, account_nickname: str, job_id: Optional[str]
    ) -> Optional[Dict[str, Any]]:
        cloud_path = await pending_csv.upload(self.cloud_storage, path, job_id=job_id)
        if not cloud_path:
            self.emit(
                "gcs_upload_failed", "gcs_upload",
                f"Still could not upload the CSV for {normalized_filename}",
                level="error", data={"filename": normalized_filename},
            )
            return None
        self.emit(
            "extraction_skipped", "extraction",
            f"Uploaded the CSV already extracted from {normalized_filename}",
            level="success", data={"filename": normalized_filename, "account": account_nickname},
        )
        return {
            "success": True,
            "skipped": True,
            "reason": "Uploaded previously extracted CSV",
            "extraction_schema": "skipped",
            "csv_cloud_path": cloud_path,
        }

    async def _record_empty_statement(
        self, log_key: str, normalized_filename: str, account_nickname: str, job_id: Optional[str]
    ) -> Dict[str, Any]:
        """Mark a statement with no transactions as fully processed."""
        logger.info(f"No transactions in {normalized_filename} — marking it processed", extra=self.log_extra())
        self.emit(
            "extraction_complete", "extraction",
            f"No transactions in {normalized_filename}",
            level="success",
            data={"filename": normalized_filename, "account": account_nickname, "row_count": 0},
        )
        # db_inserted with a zero count: there is nothing left to do for this statement.
        if not await StatementLogOperations.update_status(
            log_key, "db_inserted", transaction_count=0, db_inserted_count=0, job_id=job_id
        ):
            logger.warning(f"Failed to mark empty statement {log_key} as processed", extra=self.log_extra())
        return {"success": True, "empty": True, "extraction_schema": "empty"}
