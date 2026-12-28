"""Helper class for statement PDF extraction logic extracted from StatementWorkflow."""

from __future__ import annotations

import asyncio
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
from src.services.statement_processor.reconciliation import Reconciliation, reconcile
from src.services.statement_processor.totals import read_totals
from src.utils.logger import get_logger

logger = get_logger(__name__)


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

        A CSV kept from a failed upload is uploaded instead of extracting again.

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

            if not override:
                log = await StatementLogOperations.get_log(log_key)
                if log and log["status"] == "held":
                    logger.info(f"{normalized_filename} is held for review", extra=self.log_extra())
                    return {"held": True}

                kept = pending_csv.find(log_key)
                if kept and pending_csv.may_upload(log):
                    return await self._upload_kept_csv(kept[-1], normalized_filename, account_nickname, job_id)

                # Tier 1: CSV already extracted? Check DB first, fall back to GCS scan.
                already_extracted = await StatementLogOperations.check_already_extracted(log_key)
                if not already_extracted:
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
                            f"Resuming extraction from existing GCS unlocked PDF: {unlocked_gcs_path}",
                            extra=self.log_extra(),
                        )
                        self.emit(
                            "pdf_resume_from_gcs", "pdf_unlock",
                            f"Using existing unlocked PDF from GCS for {normalized_filename}",
                            level="info",
                            data={
                                "filename": normalized_filename,
                                "account": account_nickname,
                                "gcs_path": unlocked_gcs_path,
                            },
                        )
                    else:
                        logger.warning(
                            f"Failed to download unlocked PDF from GCS ({unlocked_gcs_path}), falling back to local unlock",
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

            # Extract data from unlocked PDF
            document_extractor = await self.get_document_extractor()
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
                if extraction_result.get("saved_path"):
                    check = await self._check(extraction_result["saved_path"], unlocked_path, account_slug, parser_key)
                    await StatementLogOperations.record_check(
                        log_key,
                        provider=extraction_result.get("provider"),
                        model=extraction_result.get("model"),
                        cost=extraction_result.get("cost_usd"),
                        reconciliation=check.as_json(),
                        held=not check.ok,
                    )
                    # Copies of an earlier extraction, which this one replaces.
                    pending_csv.discard(log_key)
                    if not check.ok:
                        return await self._hold(
                            check, extraction_result, log_key, statement_data, unlocked_path, job_id
                        )

                    csv_cloud_path = self._upload_csv(
                        extraction_result["saved_path"], extraction_result["csv_intended_cloud_path"],
                        account_slug, unlocked_path,
                    )
                    if csv_cloud_path:
                        extraction_result["csv_cloud_path"] = csv_cloud_path

                logger.info(f"Extracted data from: {normalized_filename}", extra=self.log_extra())
                self.emit(
                    "extraction_complete", "extraction",
                    f"Extracted data from {normalized_filename}",
                    level="success",
                    data={
                        "filename": normalized_filename,
                        "account": account_nickname,
                        "csv_cloud_path": extraction_result.get("csv_cloud_path"),
                        "row_count": extraction_result.get("row_count"),
                    },
                )
                # Only advance the log status when an actual CSV was produced.
                # If no CSV was saved (e.g. parse failure), leave the status at
                # pdf_unlocked so the next run knows to retry extraction.
                csv_cloud_path = extraction_result.get("csv_cloud_path")
                saved_path = extraction_result.get("saved_path")
                if saved_path and not csv_cloud_path:
                    self._keep_csv(saved_path, extraction_result.get("csv_intended_cloud_path"), normalized_filename)

                if csv_cloud_path or saved_path:
                    try:
                        csv_status = "csv_stored" if csv_cloud_path else "csv_extracted"
                        await StatementLogOperations.update_status(
                            log_key,
                            csv_status,
                            csv_cloud_path=csv_cloud_path,
                            job_id=job_id,
                        )
                    except Exception:
                        logger.warning(
                            f"Failed to update log status to {csv_status} for {log_key}",
                            exc_info=True,
                            extra=self.log_extra(),
                        )
                else:
                    logger.warning(
                        f"Extraction succeeded but no CSV was produced for {normalized_filename} — log status NOT advanced",
                        extra=self.log_extra(),
                    )
                return extraction_result
            else:
                logger.error(
                    f"Failed to extract data from: {normalized_filename}",
                    exc_info=True,
                    extra=self.log_extra(),
                )
                self.emit(
                    "extraction_failed", "extraction",
                    f"Failed to extract data from {normalized_filename}",
                    level="error",
                    data={"filename": normalized_filename, "account": account_nickname},
                )
                try:
                    await StatementLogOperations.set_error(
                        log_key, f"Extraction failed: {extraction_result.get('error', 'unknown error')}"
                    )
                except Exception:
                    logger.warning(
                        f"Failed to set error in log for {log_key}",
                        exc_info=True,
                        extra=self.log_extra(),
                    )
                return None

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

    async def _check(
        self, csv_file: str, unlocked_pdf: str, account_slug: str, parser_key: str
    ) -> Reconciliation:
        """
        Compare the rows that would be saved with the statement's printed totals.

        Whatever cannot be read or standardized counts as nothing, so it fails
        the check. Raising instead would pay for the extraction again on every run.
        """
        try:
            # The same steps as when the CSV is read back from cloud storage to be saved.
            standardized = await self.transaction_standardizer.process_with_dynamic_method(
                pd.read_csv(csv_file), account_slug, Path(csv_file).name
            )
            rows = standardized.to_dict("records")
        except Exception:
            logger.error(f"Could not standardize {Path(csv_file).name}", exc_info=True, extra=self.log_extra())
            rows = []
        try:
            totals = read_totals(unlocked_pdf, parser_key)
        except Exception:
            logger.error(f"Could not read the totals of {Path(csv_file).name}", exc_info=True, extra=self.log_extra())
            totals = None

        check = reconcile(rows, totals)
        # A CSV always has rows. None left is a failure, even if the statement says nothing moved.
        if check.ok and all(row.get("_skip_reason") for row in rows):
            check = replace(check, ok=False, reason="mismatch")
        return check

    async def _hold(
        self, check: Reconciliation, extraction_result: Dict[str, Any], log_key: str,
        statement_data: Dict[str, Any], source_pdf: str, job_id: Optional[str],
    ) -> Dict[str, Any]:
        """Put a held statement's CSV aside for review. The log already says it is held."""
        filename = statement_data["normalized_filename"]
        saved_path = extraction_result["saved_path"]
        month = Path(extraction_result["csv_intended_cloud_path"]).parts[0]
        held_path = f"{month}/held/{log_key}.csv"

        if self._upload_csv(saved_path, held_path, statement_data["account_slug"], source_pdf):
            await StatementLogOperations.update_status(log_key, "held", held_csv_path=held_path, job_id=job_id)
        else:
            self._keep_csv(saved_path, held_path, filename)

        reason = (
            "its printed totals could not be read" if check.reason == "no_totals"
            else "its rows do not add up to the printed totals"
        )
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
