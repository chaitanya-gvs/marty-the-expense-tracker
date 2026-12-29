"""
The statement checks migration, on tables with and without the status constraint.

A database first created by scripts/init_db.py has the tables of that version's
models, which did not declare the constraint.
Run from backend/ with: poetry run pytest tests/test_statement_checks_migration.py -v
(needs the scratch Postgres, see conftest.scratch_db)
"""
from importlib import import_module

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from src.services.database_manager.connection import get_engine

migration = import_module("src.services.database_manager.migrations.versions.s4t5u6v7w8x9_add_statement_checks")

OLD_CHECK = "ADD CONSTRAINT chk_statement_status CHECK (status IN ('downloaded', 'pdf_stored', 'db_inserted'))"
NEW_COLUMNS = ("extraction_provider", "extraction_model", "extraction_cost", "reconciliation", "held_csv_path")


def _status_is_allowed(connection, status):
    try:
        with connection.begin_nested():
            connection.execute(text("UPDATE statement_processing_log SET status = :status"), {"status": status})
        return True
    except IntegrityError:
        return False


@pytest.mark.parametrize("constraint", [True, False], ids=["migrated", "created-from-models"])
async def test_upgrade_and_downgrade(scratch_db, constraint):
    def run(connection):
        execute = lambda sql: connection.execute(text(sql))  # noqa: E731
        execute("ALTER TABLE statement_processing_log DROP CONSTRAINT chk_statement_status")
        for column in NEW_COLUMNS:
            execute(f"ALTER TABLE statement_processing_log DROP COLUMN {column}")
        if constraint:
            execute(f"ALTER TABLE statement_processing_log {OLD_CHECK}")
        execute("INSERT INTO statement_processing_log (normalized_filename) VALUES ('atlas_20261201')")

        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            assert _status_is_allowed(connection, "held") and not _status_is_allowed(connection, "nonsense")
            migration.downgrade()
            assert execute("SELECT status FROM statement_processing_log").scalar() == "pdf_stored"
            assert not _status_is_allowed(connection, "held")

            # A table that lost the constraint can still be rolled back.
            migration.upgrade()
            execute("ALTER TABLE statement_processing_log DROP CONSTRAINT chk_statement_status")
            migration.downgrade()
            assert not _status_is_allowed(connection, "held")

    async with get_engine().connect() as connection:
        await connection.run_sync(run)  # never committed


async def test_a_new_database_has_the_constraint(scratch_db):
    """init_db.py creates it from the models and skips the migrations."""
    async with get_engine().connect() as connection:
        await connection.execute(text("INSERT INTO statement_processing_log (normalized_filename) VALUES ('a')"))
        assert await connection.run_sync(_status_is_allowed, "held")
        assert not await connection.run_sync(_status_is_allowed, "nonsense")
