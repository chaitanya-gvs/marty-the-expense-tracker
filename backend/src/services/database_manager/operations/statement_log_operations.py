from __future__ import annotations

import json
from typing import Any, List, Optional
from uuid import UUID

from sqlalchemy import text

from ..connection import get_session_factory
from ..models.statement_processing_log import STATEMENT_STATUSES
from src.utils.logger import get_logger

logger = get_logger(__name__)

_STATUS_ORDER = f"ARRAY{list(STATEMENT_STATUSES)}"


class StatementLogOperations:
    """DB operations for the statement_processing_log table.

    All callers (workflow, backfill script) must use these methods exclusively —
    no inline SQL or ORM calls against this table elsewhere.
    """

    @staticmethod
    async def upsert_log(data: dict) -> dict:
        """Insert a new row or update an existing one on normalized_filename conflict.

        The status is never downgraded: if the row already exists at a later step,
        the status column is left unchanged.  All other supplied fields are written.
        """
        session_factory = get_session_factory()
        async with session_factory() as session:
            try:
                normalized_filename = data.get("normalized_filename")
                if not normalized_filename:
                    return {"success": False, "error": "normalized_filename is required"}

                new_status = data.get("status", "downloaded")

                await session.execute(
                    text(f"""
                        INSERT INTO statement_processing_log (
                            normalized_filename, account_id, account_nickname,
                            sender_email, email_date, statement_month,
                            status, unlocked_cloud_path, csv_cloud_path,
                            transaction_count, db_inserted_count, last_error,
                            job_id, created_at, updated_at
                        ) VALUES (
                            :normalized_filename, :account_id, :account_nickname,
                            :sender_email, :email_date, :statement_month,
                            :status, :unlocked_cloud_path, :csv_cloud_path,
                            :transaction_count, :db_inserted_count, :last_error,
                            :job_id, now(), now()
                        )
                        ON CONFLICT (normalized_filename) DO UPDATE SET
                            account_id          = COALESCE(:account_id, statement_processing_log.account_id),
                            account_nickname    = COALESCE(:account_nickname, statement_processing_log.account_nickname),
                            sender_email        = COALESCE(:sender_email, statement_processing_log.sender_email),
                            email_date          = COALESCE(:email_date, statement_processing_log.email_date),
                            statement_month     = COALESCE(:statement_month, statement_processing_log.statement_month),
                            status              = CASE
                                WHEN array_position(
                                    {_STATUS_ORDER},
                                    :status
                                ) > array_position(
                                    {_STATUS_ORDER},
                                    statement_processing_log.status
                                ) THEN :status
                                ELSE statement_processing_log.status
                            END,
                            unlocked_cloud_path = COALESCE(:unlocked_cloud_path, statement_processing_log.unlocked_cloud_path),
                            csv_cloud_path      = COALESCE(:csv_cloud_path, statement_processing_log.csv_cloud_path),
                            transaction_count   = COALESCE(:transaction_count, statement_processing_log.transaction_count),
                            db_inserted_count   = COALESCE(:db_inserted_count, statement_processing_log.db_inserted_count),
                            last_error          = COALESCE(:last_error, statement_processing_log.last_error),
                            job_id              = COALESCE(:job_id, statement_processing_log.job_id),
                            updated_at          = now()
                    """),
                    {
                        "normalized_filename": normalized_filename,
                        "account_id": data.get("account_id"),
                        "account_nickname": data.get("account_nickname"),
                        "sender_email": data.get("sender_email"),
                        "email_date": data.get("email_date"),
                        "statement_month": data.get("statement_month"),
                        "status": new_status,
                        "unlocked_cloud_path": data.get("unlocked_cloud_path"),
                        "csv_cloud_path": data.get("csv_cloud_path"),
                        "transaction_count": data.get("transaction_count"),
                        "db_inserted_count": data.get("db_inserted_count"),
                        "last_error": data.get("last_error"),
                        "job_id": data.get("job_id"),
                    },
                )
                await session.commit()
                return {"success": True, "normalized_filename": normalized_filename}

            except Exception as e:
                await session.rollback()
                logger.error("Failed to upsert statement log for %s", data.get('normalized_filename'), exc_info=True)
                return {"success": False, "error": str(e)}

    @staticmethod
    async def register_csv_upload(
        normalized_filename: str,
        statement_month: str,
        account_nickname: str,
        csv_cloud_path: Optional[str] = None,
        transaction_count: Optional[int] = None,
    ) -> dict:
        """
        Register a CSV upload in statement_processing_log. Call this after any script
        uploads a CSV to GCS so the workflow skip logic will exclude it on future runs.

        Example (from scripts that upload CSVs):
            await StatementLogOperations.register_csv_upload(
                normalized_filename="sbi_20260312",
                statement_month="2026-02",
                account_nickname="SBI Savings",
                csv_cloud_path="2026-02/extracted_data/sbi_20260312.csv",
                transaction_count=45,
            )
        """
        return await StatementLogOperations.upsert_log({
            "normalized_filename": normalized_filename,
            "statement_month": statement_month,
            "account_nickname": account_nickname,
            "status": "db_inserted",
            "csv_cloud_path": csv_cloud_path,
            "transaction_count": transaction_count,
        })

    @staticmethod
    async def update_status(normalized_filename: str, status: str, **extra_fields) -> bool:
        """Advance the status and optionally set extra columns (e.g. unlocked_cloud_path).

        Only advances the status — never downgrades it.
        """
        session_factory = get_session_factory()
        async with session_factory() as session:
            try:
                allowed_extra = {
                    "unlocked_cloud_path", "csv_cloud_path",
                    "transaction_count", "db_inserted_count", "job_id",
                    "held_csv_path",
                }
                set_clauses = [
                    f"""
                    status = CASE
                        WHEN array_position(
                            {_STATUS_ORDER},
                            :status
                        ) > array_position(
                            {_STATUS_ORDER},
                            status
                        ) THEN :status
                        ELSE status
                    END
                    """,
                    "last_error = NULL",
                    "updated_at = now()",
                ]
                params: dict = {"normalized_filename": normalized_filename, "status": status}

                for key, value in extra_fields.items():
                    if key in allowed_extra:
                        set_clauses.append(f"{key} = :{key}")
                        params[key] = value

                sql = f"""
                    UPDATE statement_processing_log
                    SET {", ".join(set_clauses)}
                    WHERE normalized_filename = :normalized_filename
                """
                await session.execute(text(sql), params)
                await session.commit()
                return True

            except Exception:
                await session.rollback()
                logger.error("Failed to update status for %s", normalized_filename, exc_info=True)
                return False

    @staticmethod
    async def record_check(
        normalized_filename: str,
        *,
        provider: Optional[str],
        model: Optional[str],
        cost: Optional[float],
        reconciliation: dict[str, Any],
        held: bool,
        csv_cloud_path: Optional[str] = None,
        held_csv_path: Optional[str] = None,
    ) -> None:
        """Record an extraction and its check against the printed totals.

        Replaces both CSV paths: only the file that passed the last check may be
        saved, and after an extraction it is not stored yet. A check of a file that
        already is stored names it here. ``held`` also sets the status, whatever it
        was before. Otherwise ``csv_cloud_path`` sets "csv_stored"; without it a held
        or already inserted statement goes back to "csv_extracted", so that its new
        rows are inserted, and any other status is left for update_status to
        advance. Raises if nothing was recorded: a hold that is
        not written down would not hold.
        """
        async with get_session_factory()() as session:
            result = await session.execute(
                text("""
                    UPDATE statement_processing_log
                    SET extraction_provider = :provider,
                        extraction_model = :model,
                        extraction_cost = CAST(:cost AS numeric),
                        reconciliation = CAST(:reconciliation AS jsonb),
                        held_csv_path = CAST(:held_csv_path AS text),
                        status = CASE
                            WHEN :held THEN 'held'
                            WHEN CAST(:csv_cloud_path AS text) IS NOT NULL THEN 'csv_stored'
                            WHEN status IN ('held', 'db_inserted') THEN 'csv_extracted'
                            ELSE status
                        END,
                        csv_cloud_path = CAST(:csv_cloud_path AS text),
                        last_error = NULL,
                        updated_at = now()
                    WHERE normalized_filename = :normalized_filename
                """),
                {
                    "csv_cloud_path": csv_cloud_path,
                    "held_csv_path": held_csv_path,
                    "normalized_filename": normalized_filename,
                    "provider": provider,
                    "model": model,
                    "cost": None if cost is None else str(cost),
                    "reconciliation": json.dumps(reconciliation),
                    "held": held,
                },
            )
            if result.rowcount != 1:
                raise LookupError(f"No statement log for {normalized_filename}")
            await session.commit()

    @staticmethod
    async def get_log(normalized_filename: str) -> Optional[dict]:
        """One statement's whole row, or None. Raises if it cannot be read, so
        that a held statement is never taken for one that is not."""
        async with get_session_factory()() as session:
            result = await session.execute(
                text("SELECT * FROM statement_processing_log WHERE normalized_filename = :normalized_filename"),
                {"normalized_filename": normalized_filename},
            )
            row = result.fetchone()
            return dict(row._mapping) if row else None

    @staticmethod
    async def get_checked_statements() -> dict[str, dict]:
        """Every statement, in any month, that has been checked against its printed
        totals: its status, check and CSV path by name. Raises if they cannot be read."""
        async with get_session_factory()() as session:
            result = await session.execute(
                text("""
                    SELECT normalized_filename, status, reconciliation, csv_cloud_path
                    FROM statement_processing_log
                    WHERE reconciliation IS NOT NULL OR status = 'held'
                """)
            )
            return {row.normalized_filename: dict(row._mapping) for row in result.fetchall()}

    @staticmethod
    async def get_held() -> List[dict]:
        """
        The whole row of every held statement, and of every one that matched or
        was accepted but is not saved yet, latest month first. Raises if they
        cannot be read.
        """
        async with get_session_factory()() as session:
            result = await session.execute(
                text("""
                    SELECT * FROM statement_processing_log
                    WHERE status = 'held'
                       OR status IN ('csv_extracted', 'csv_stored')
                          AND (reconciliation->>'reason' = 'matched' OR reconciliation->>'accepted' = 'true')
                    ORDER BY statement_month DESC NULLS LAST, normalized_filename
                """)
            )
            return [dict(row._mapping) for row in result.fetchall()]

    @staticmethod
    async def get_log_by_id(statement_id: UUID) -> Optional[dict]:
        """One statement's whole row by its id, or None. Raises if it cannot be read."""
        async with get_session_factory()() as session:
            result = await session.execute(
                text("SELECT * FROM statement_processing_log WHERE id = :id"), {"id": statement_id}
            )
            row = result.fetchone()
            return dict(row._mapping) if row else None

    @staticmethod
    async def accept_held(normalized_filename: str, csv_cloud_path: str) -> bool:
        """
        Let a held statement's rows be saved from ``csv_cloud_path``. The original reason stays.

        One conditional write, so of two callers only one gets True. Everything
        saving needs is in it: if the server stops right after, the next run
        saves the statement.
        """
        async with get_session_factory()() as session:
            result = await session.execute(
                text("""
                    UPDATE statement_processing_log
                    SET status = 'csv_stored',
                        csv_cloud_path = :csv_cloud_path,
                        reconciliation = reconciliation || '{"accepted": true}'::jsonb,
                        last_error = NULL,
                        updated_at = now()
                    WHERE normalized_filename = :normalized_filename AND status = 'held'
                    RETURNING id
                """),
                {"normalized_filename": normalized_filename, "csv_cloud_path": csv_cloud_path},
            )
            accepted = result.fetchone() is not None
            await session.commit()
            return accepted

    @staticmethod
    async def hold_again(normalized_filename: str, error: str) -> None:
        """Hold a statement that was accepted, or matched, because its rows could not be saved."""
        async with get_session_factory()() as session:
            await session.execute(
                text("""
                    UPDATE statement_processing_log
                    SET status = 'held',
                        held_csv_path = COALESCE(held_csv_path, csv_cloud_path),
                        csv_cloud_path = NULL,
                        reconciliation = reconciliation - 'accepted',
                        last_error = :error,
                        updated_at = now()
                    WHERE normalized_filename = :normalized_filename AND status = 'csv_stored'
                """),
                {"normalized_filename": normalized_filename, "error": error},
            )
            await session.commit()

    @staticmethod
    async def get_held_months(account_id: str) -> List[str]:
        """The months ("YYYY-MM") of an account's held statements. Raises if they cannot be read."""
        async with get_session_factory()() as session:
            result = await session.execute(
                text("""
                    SELECT DISTINCT statement_month
                    FROM statement_processing_log
                    WHERE status = 'held'
                      AND CAST(account_id AS text) = :account_id
                      AND statement_month IS NOT NULL
                """),
                {"account_id": account_id},
            )
            return [row[0] for row in result.fetchall()]

    @staticmethod
    async def set_error(normalized_filename: str, error: str) -> bool:
        """Record a failure message without changing the status."""
        session_factory = get_session_factory()
        async with session_factory() as session:
            try:
                await session.execute(
                    text("""
                        UPDATE statement_processing_log
                        SET last_error = :error, updated_at = now()
                        WHERE normalized_filename = :normalized_filename
                    """),
                    {"normalized_filename": normalized_filename, "error": error},
                )
                await session.commit()
                return True

            except Exception:
                await session.rollback()
                logger.error("Failed to set error for %s", normalized_filename, exc_info=True)
                return False

    @staticmethod
    async def check_sender_fully_complete(sender_email: str, statement_month: str) -> bool:
        """Return True if every known statement for a sender in a month has status db_inserted."""
        session_factory = get_session_factory()
        async with session_factory() as session:
            try:
                result = await session.execute(
                    text("""
                        SELECT
                            COUNT(*) AS total,
                            COUNT(*) FILTER (WHERE status = 'db_inserted') AS done
                        FROM statement_processing_log
                        WHERE sender_email = :sender_email
                          AND statement_month = :statement_month
                    """),
                    {"sender_email": sender_email, "statement_month": statement_month},
                )
                row = result.fetchone()
                if row is None or row.total == 0:
                    return False
                return row.total == row.done

            except Exception:
                logger.error(
                    "Failed to check sender completion for %s / %s",
                    sender_email,
                    statement_month,
                    exc_info=True,
                )
                return False

    @staticmethod
    async def check_accounts_complete(account_ids: list[str], statement_month: str) -> bool:
        """Return True if every account has rows for the month, all db_inserted."""
        if not account_ids:
            return False
        session_factory = get_session_factory()
        async with session_factory() as session:
            try:
                result = await session.execute(
                    text("""
                        SELECT
                            COUNT(DISTINCT account_id) AS accounts,
                            COUNT(*) FILTER (WHERE status != 'db_inserted') AS unfinished
                        FROM statement_processing_log
                        WHERE account_id = ANY(CAST(:account_ids AS uuid[]))
                          AND statement_month = :statement_month
                    """),
                    {"account_ids": list(account_ids), "statement_month": statement_month},
                )
                row = result.fetchone()
                return row.accounts == len(set(account_ids)) and row.unfinished == 0

            except Exception:
                logger.error(
                    "Failed to check completion of accounts for %s", statement_month, exc_info=True
                )
                return False

    @staticmethod
    async def check_already_extracted(normalized_filename: str) -> bool:
        """Return True if the statement needs no further extraction: its CSV is in cloud
        storage, or its transactions are already in the database."""
        session_factory = get_session_factory()
        async with session_factory() as session:
            try:
                result = await session.execute(
                    text("""
                        SELECT status, csv_cloud_path FROM statement_processing_log
                        WHERE normalized_filename = :normalized_filename
                    """),
                    {"normalized_filename": normalized_filename},
                )
                row = result.fetchone()
                if row is None:
                    return False
                if row.status == "db_inserted":
                    return True
                return row.status in ("csv_extracted", "csv_stored") and bool(row.csv_cloud_path)

            except Exception:
                logger.error("Failed to check extraction status for %s", normalized_filename, exc_info=True)
                return False

    @staticmethod
    async def get_incomplete_statements(statement_month: str) -> List[dict]:
        """Return all rows for a month that have not yet reached db_inserted."""
        session_factory = get_session_factory()
        async with session_factory() as session:
            try:
                result = await session.execute(
                    text("""
                        SELECT
                            id, normalized_filename, account_id, account_nickname,
                            sender_email, email_date, statement_month,
                            status, unlocked_cloud_path, csv_cloud_path,
                            transaction_count, db_inserted_count, last_error,
                            job_id, created_at, updated_at
                        FROM statement_processing_log
                        WHERE statement_month = :statement_month
                          AND status != 'db_inserted'
                        ORDER BY created_at
                    """),
                    {"statement_month": statement_month},
                )
                rows = result.fetchall()
                return [dict(row._mapping) for row in rows]

            except Exception:
                logger.error("Failed to fetch incomplete statements for %s", statement_month, exc_info=True)
                return []

    @staticmethod
    async def get_by_month(statement_month: str) -> List[dict]:
        """Return all rows for a given billing month, ordered by created_at."""
        session_factory = get_session_factory()
        async with session_factory() as session:
            try:
                result = await session.execute(
                    text("""
                        SELECT
                            id, normalized_filename, account_id, account_nickname,
                            sender_email, email_date, statement_month,
                            status, unlocked_cloud_path, csv_cloud_path,
                            transaction_count, db_inserted_count, last_error,
                            job_id, created_at, updated_at
                        FROM statement_processing_log
                        WHERE statement_month = :statement_month
                        ORDER BY created_at
                    """),
                    {"statement_month": statement_month},
                )
                rows = result.fetchall()
                return [dict(row._mapping) for row in rows]

            except Exception:
                logger.error("Failed to fetch statements for month %s", statement_month, exc_info=True)
                return []

    @staticmethod
    async def get_db_inserted_filenames(statement_month: str) -> set:
        """Return the set of normalized_filenames that are already at db_inserted for a given month.

        Used by the standardization step to skip CSVs whose transactions have already been
        inserted into the database, preventing duplicate insertions on workflow reruns.
        """
        session_factory = get_session_factory()
        async with session_factory() as session:
            try:
                result = await session.execute(
                    text("""
                        SELECT normalized_filename
                        FROM statement_processing_log
                        WHERE statement_month = :statement_month
                          AND status = 'db_inserted'
                    """),
                    {"statement_month": statement_month},
                )
                rows = result.fetchall()
                return {row[0] for row in rows}
            except Exception:
                logger.error(
                    "Failed to fetch db_inserted filenames for %s", statement_month, exc_info=True
                )
                return set()

    @staticmethod
    async def get_pending_statement_months() -> List[str]:
        """Return every distinct statement_month with at least one row not yet
        db_inserted, ordered chronologically (oldest first).

        Used by the standardization step to discover every month with pending
        work, instead of assuming only 'the previous calendar month' matters.
        """
        session_factory = get_session_factory()
        async with session_factory() as session:
            try:
                result = await session.execute(
                    text("""
                        SELECT DISTINCT statement_month
                        FROM statement_processing_log
                        WHERE status != 'db_inserted'
                          AND statement_month IS NOT NULL
                        ORDER BY statement_month
                    """)
                )
                return [row[0] for row in result.fetchall()]
            except Exception:
                logger.error("Failed to retrieve pending statement months", exc_info=True)
                return []

    @staticmethod
    async def get_all_statement_months() -> List[str]:
        """Return every distinct statement_month that has ever had a row logged,
        ordered chronologically (oldest first).

        Used when override=True bypasses the pending-only filter, so
        already-db_inserted months are still rediscovered for full
        reprocessing (get_pending_statement_months() alone would exclude them).
        """
        session_factory = get_session_factory()
        async with session_factory() as session:
            try:
                result = await session.execute(
                    text("""
                        SELECT DISTINCT statement_month
                        FROM statement_processing_log
                        WHERE statement_month IS NOT NULL
                        ORDER BY statement_month
                    """)
                )
                return [row[0] for row in result.fetchall()]
            except Exception:
                logger.error("Failed to retrieve all statement months", exc_info=True)
                return []

    @staticmethod
    async def clear_all() -> int:
        """Delete all rows from statement_processing_log. Returns row count deleted."""
        session_factory = get_session_factory()
        async with session_factory() as session:
            try:
                result = await session.execute(text("DELETE FROM statement_processing_log"))
                await session.commit()
                return result.rowcount
            except Exception:
                await session.rollback()
                logger.error("Error clearing statement_processing_log", exc_info=True)
                return 0
