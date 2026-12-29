"""Helper class for combining and standardizing all CSV data from GCS, extracted from StatementWorkflow."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import pandas as pd

from src.services.accounts.keys import PARSER_KEYS
from src.services.database_manager.operations import AccountOperations, StatementLogOperations
from src.services.orchestrator.statement_extractor_helper import check_extraction
from src.services.statement_processor import pending_csv
from src.services.statement_processor.reconciliation import rows_may_be_saved, why_held
from src.utils.logger import get_logger

logger = get_logger(__name__)


def _extract_search_pattern_from_csv_filename(csv_filename: str) -> str:
    """
    Extract search pattern from CSV filename for database lookup.

    Examples:
    - amazon_pay_icici_20250903_extracted.csv -> amazon_pay_icici
    - axis_atlas_20250902_extracted.csv -> axis_atlas
    - axis_bank_savings_20250906_extracted.csv -> axis_bank_savings
    """
    try:
        base_name = csv_filename.replace(".csv", "").replace("_extracted", "")
        parts = base_name.split("_")

        if len(parts) > 1 and parts[-1].isdigit() and len(parts[-1]) == 8:
            search_parts = parts[:-1]
        else:
            search_parts = parts

        return "_".join(search_parts)

    except Exception:
        logger.error(f"Error extracting search pattern from {csv_filename}", exc_info=True)
        return csv_filename.replace(".csv", "").replace("_extracted", "")


class DataStandardizerHelper:
    """Downloads CSVs from GCS, standardizes each one, deduplicates, and sorts by date."""

    def __init__(
        self,
        transaction_standardizer: Any,
        cloud_storage: Any,
        temp_dir: Path,
        calculate_splitwise_date_range: Callable[[], Tuple[Any, Any]],
        remove_duplicate_transactions: Callable,
        sort_transactions_by_date: Callable,
        emit: Callable,
        log_extra: Callable,
    ) -> None:
        self.transaction_standardizer = transaction_standardizer
        self.cloud_storage = cloud_storage
        self.temp_dir = temp_dir
        self.calculate_splitwise_date_range = calculate_splitwise_date_range
        self.remove_duplicate_transactions = remove_duplicate_transactions
        self.sort_transactions_by_date = sort_transactions_by_date
        self.emit = emit
        self.log_extra = log_extra
        # Statements of an older version that this run checked and held.
        self.held: Set[str] = set()

    async def process(
        self, override: bool = False, job_id: str | None = None, only: str | None = None
    ) -> Tuple[List[Dict[str, Any]], Set[str]]:
        """
        Standardize and combine all transaction data from cloud storage.

        ``only`` is the cloud path of one CSV to read instead. It is saved under
        the same conditions as in a full run.
        """
        try:
            logger.info("Standardizing and combining all transaction data", extra=self.log_extra())

            # Discover every month with pending (not yet db_inserted) work —
            # NOT just "the previous calendar month". A statement extracted in
            # any month must eventually be found here regardless of when this
            # step happens to run relative to it. Under override=True, every
            # month ever logged is rediscovered (not just pending ones), so
            # already-db_inserted months are re-extracted from scratch too.
            if only:
                months = [only.split("/")[0]]
            elif override:
                months = await StatementLogOperations.get_all_statement_months()
            else:
                months = await StatementLogOperations.get_pending_statement_months()

            if not months:
                logger.info(
                    "No months with pending statements in the database; scanning Splitwise month only",
                    extra=self.log_extra(),
                )

            # Splitwise always uploads its CSV to the GCS folder for its own
            # date-range month, independent of statement_processing_log (it
            # never writes a row there). Union that month in unconditionally
            # so its CSV is never silently skipped.
            splitwise_month = self.calculate_splitwise_date_range()[0].strftime("%Y-%m")
            if not only and splitwise_month not in months:
                months.append(splitwise_month)
            months.sort()  # keep chronological order (oldest first)

            # Once a statement has been checked, only the file that passed may be
            # saved, not even another one under override. If the checks cannot be
            # read this raises, and nothing is standardized.
            checked = await StatementLogOperations.get_checked_statements()
            unrecorded = {path.stem for path in pending_csv.find_unrecorded()}

            cloud_csv_files: List[Dict[str, Any]] = []
            db_inserted_keys: set = set()
            for month in months:
                cloud_csv_files.extend(
                    [{"name": only}] if only else self.cloud_storage.list_files(f"{month}/extracted_data/")
                )
                if not override:
                    db_inserted_keys |= await StatementLogOperations.get_db_inserted_filenames(month)

            csv_files_only = [f for f in cloud_csv_files if f.get("name", "").endswith(".csv")]
            logger.info(f"Found {len(csv_files_only)} CSV files in cloud storage", extra=self.log_extra())
            self.emit(
                "standardization_started", "standardization",
                f"Standardizing {len(csv_files_only)} CSV file(s) from storage ({', '.join(months)})",
                data={"csv_count": len(csv_files_only), "months": months},
            )

            if db_inserted_keys:
                    logger.info(
                        f"Will skip {len(db_inserted_keys)} already db_inserted CSV(s) for {', '.join(months)}",
                        extra=self.log_extra(),
                    )

            all_valid_data: List[Dict[str, Any]] = []
            all_flagged_data: List[Dict[str, Any]] = []
            valid_csv_keys: Set[str] = set()
            names = {f["name"] for f in csv_files_only}

            # Process each CSV file
            for cloud_file_info in csv_files_only:
                try:
                    cloud_file = cloud_file_info.get("name", "")
                    if not cloud_file.endswith(".csv"):
                        continue

                    csv_stem = Path(cloud_file).stem
                    csv_key = csv_stem.removesuffix("_extracted")  # an older naming
                    log = checked.get(csv_key)
                    # A new check takes a statement back out of db_inserted. Until then its rows
                    # are saved, and even override must not undo what the user did to them.
                    if csv_key in db_inserted_keys or (log and log["status"] == "db_inserted"):
                        logger.info(f"Skipping {csv_key} — already db_inserted", extra=self.log_extra())
                        self.emit(
                            "standardization_file_skipped", "standardization",
                            f"Skipping {Path(cloud_file).name} — already inserted",
                            data={"cloud_file": cloud_file, "reason": "already_db_inserted"},
                        )
                        continue

                    if log is None and csv_key not in unrecorded and "splitwise" not in cloud_file.lower():
                        # An older version stored it without a check. What it already saved stays as it is.
                        unchecked = await StatementLogOperations.get_log(csv_key)
                        if unchecked and unchecked["status"] != "db_inserted":
                            named = unchecked["csv_cloud_path"]
                            if named in names and named != cloud_file:
                                continue  # that file is checked instead
                            log = await self._check_stored(unchecked, cloud_file)
                            if log is None:
                                continue
                            checked[csv_key] = log

                    if csv_key in unrecorded or log and not (
                        rows_may_be_saved(log) and log["csv_cloud_path"] == cloud_file
                    ):
                        held = bool(log) and log["status"] == "held"
                        why = "held for review" if held else "not the file that passed the statement's check"
                        logger.info(f"Skipping {cloud_file} — {why}", extra=self.log_extra())
                        self.emit(
                            "standardization_file_skipped", "standardization",
                            f"Skipping {Path(cloud_file).name} — {why}",
                            data={"cloud_file": cloud_file, "reason": "held" if held else "not_checked"},
                        )
                        continue

                    if "splitwise" in cloud_file.lower():
                        if Path(cloud_file).name != "splitwise.csv":
                            logger.info(f"Skipping legacy Splitwise file {Path(cloud_file).name}", extra=self.log_extra())
                            self.emit(
                                "standardization_file_skipped", "standardization",
                                f"Skipping {Path(cloud_file).name} — legacy Splitwise file",
                                data={"cloud_file": cloud_file, "reason": "legacy_splitwise"},
                            )
                            continue

                    logger.info(f"Processing cloud CSV: {cloud_file}", extra=self.log_extra())
                    self.emit(
                        "standardization_file_started", "standardization",
                        f"Standardizing {Path(cloud_file).name}",
                        data={"cloud_file": cloud_file},
                    )

                    temp_csv_path = self.temp_dir / Path(cloud_file).name
                    download_result = await asyncio.to_thread(
                        self.cloud_storage.download_file, cloud_file, str(temp_csv_path)
                    )

                    if not download_result.get("success"):
                        logger.error(f"Failed to download {cloud_file}: {download_result.get('error')}", exc_info=True, extra=self.log_extra())
                        self.emit(
                            "standardization_file_failed", "standardization",
                            f"Failed to download {Path(cloud_file).name} from storage",
                            level="error",
                            data={"cloud_file": cloud_file, "error": download_result.get("error")},
                        )
                        continue

                    df = pd.read_csv(temp_csv_path)

                    if "splitwise" in cloud_file.lower():
                        standardized_df = self.transaction_standardizer.standardize_splitwise_data(df)
                    else:
                        search_pattern = _extract_search_pattern_from_csv_filename(Path(cloud_file).name)
                        standardized_df = await self.transaction_standardizer.process_with_dynamic_method(
                            df, search_pattern, Path(cloud_file).name
                        )

                    if not standardized_df.empty:
                        rows = standardized_df.to_dict("records")
                        valid_rows = [r for r in rows if not r.get("_skip_reason")]
                        flagged_rows = [r for r in rows if r.get("_skip_reason")]
                        if log:
                            # The statement was checked with all its rows, so identical ones are
                            # separate transactions. Read by both duplicate filters.
                            for row in valid_rows:
                                row["_count_copies"] = True

                        all_valid_data.extend(valid_rows)
                        all_flagged_data.extend(flagged_rows)

                        if valid_rows and "splitwise" not in cloud_file.lower():
                            valid_csv_keys.add(csv_key)

                        logger.info(
                            f"Standardized {len(valid_rows)} valid + {len(flagged_rows)} flagged rows from {cloud_file}",
                            extra=self.log_extra(),
                        )
                        self.emit(
                            "standardization_file_complete", "standardization",
                            f"Standardized {len(valid_rows)} transaction(s) from {Path(cloud_file).name}"
                            + (f" ({len(flagged_rows)} flagged)" if flagged_rows else ""),
                            level="success",
                            data={"cloud_file": cloud_file, "row_count": len(valid_rows), "flagged_count": len(flagged_rows)},
                        )
                    else:
                        self.emit(
                            "standardization_file_complete", "standardization",
                            f"No transactions extracted from {Path(cloud_file).name}",
                            level="warning",
                            data={"cloud_file": cloud_file, "row_count": 0},
                        )

                except Exception as e:
                    logger.error(f"Error processing cloud CSV {cloud_file}", exc_info=True, extra=self.log_extra())
                    self.emit(
                        "standardization_file_failed", "standardization",
                        f"Error standardizing {Path(cloud_file).name}: {e}",
                        level="error",
                        data={"cloud_file": cloud_file, "error": str(e)},
                    )
                    continue

            if all_valid_data or all_flagged_data:
                deduplicated = await self.remove_duplicate_transactions(all_valid_data)
                logger.info(
                    f"Removed {len(all_valid_data) - len(deduplicated)} duplicate transactions",
                    extra=self.log_extra(),
                )
                sorted_valid = await self.sort_transactions_by_date(deduplicated)
                combined = sorted_valid + all_flagged_data  # flagged rows appended unsorted

                self.emit(
                    "standardization_complete", "standardization",
                    f"Standardization complete: {len(sorted_valid)} unique valid + {len(all_flagged_data)} flagged",
                    level="success",
                    data={
                        "total_before_dedup": len(all_valid_data),
                        "total_after_dedup": len(sorted_valid),
                        "duplicates_removed": len(all_valid_data) - len(deduplicated),
                        "flagged_count": len(all_flagged_data),
                    },
                )
                return combined, valid_csv_keys
            else:
                logger.warning("No standardized transaction data generated", extra=self.log_extra())
                self.emit(
                    "standardization_complete", "standardization",
                    "No transaction data generated from any CSV source",
                    level="warning",
                    data={"total_after_dedup": 0},
                )
                return [], set()

        except Exception as e:
            logger.error("Error standardizing and combining all data", exc_info=True, extra=self.log_extra())
            self.emit(
                "standardization_complete", "standardization",
                f"Standardization failed: {e}",
                level="error",
                data={"error": str(e)},
            )
            return [], set()

    async def _check_stored(self, log: Dict[str, Any], cloud_file: str) -> Optional[Dict[str, Any]]:
        """
        Check a stored CSV against its statement's printed totals, without extracting it again.

        Returns the log row with the check, or None if there was nothing to
        check with, which the log then says. Raises if the check is not recorded.
        """
        key, name = log["normalized_filename"], Path(cloud_file).name
        account_slug = _extract_search_pattern_from_csv_filename(name)
        account = await AccountOperations.get_account_by_slug(account_slug)
        csv_file, pdf = self.temp_dir / name, self.temp_dir / f"{key}.pdf"
        pdf_path = log["unlocked_cloud_path"] or f"{Path(cloud_file).parts[0]}/unlocked_statements/{key}.pdf"

        problem = None
        if not account or account["parser_key"] not in PARSER_KEYS:
            problem = "its account no longer exists or has no statement parser"
        else:
            for what, cloud_path, target in (("CSV", cloud_file, csv_file), ("PDF", pdf_path, pdf)):
                try:
                    result = await asyncio.to_thread(self.cloud_storage.download_file, cloud_path, str(target))
                    error = None if result.get("success") else result.get("error")
                except Exception as e:
                    result, error = {}, e
                if not result.get("success"):
                    problem = f"its {what} could not be downloaded from {cloud_path} ({error})"
                    break
        if problem:
            message = f"{name} was not saved: it was never checked against the printed totals, and {problem}"
            logger.error(message, extra=self.log_extra())
            self.emit(
                "standardization_file_failed", "standardization", message,
                level="error", data={"cloud_file": cloud_file, "error": problem},
            )
            await StatementLogOperations.set_error(key, message)
            return None

        check = await check_extraction(
            self.transaction_standardizer, str(csv_file), str(pdf), account_slug, account["parser_key"],
            self.log_extra(),
        )
        # The file stays where it is: the log decides whether it may be saved.
        await StatementLogOperations.record_check(
            key, provider=None, model=None, cost=None, reconciliation=check.as_json(), held=not check.ok,
            **{"csv_cloud_path" if check.ok else "held_csv_path": cloud_file},
        )
        if not check.ok:
            self.held.add(key)
            logger.warning(f"Holding {name}: {why_held(check)}", extra=self.log_extra())
            self.emit(
                "statement_held", "standardization",
                f"Held {name} for review: {why_held(check)}",
                level="warning",
                data={"filename": name, "log_key": key, "account": log["account_nickname"], **check.as_json()},
            )
        return await StatementLogOperations.get_log(key)
