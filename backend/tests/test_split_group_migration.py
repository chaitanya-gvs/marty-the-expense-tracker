"""
The split and group id migration: how each transaction_group_id value is copied.

The scratch tables come from today's models, so each test first puts them into the
shape it needs: the old column added, the new ones dropped.
Run from backend/ with: poetry run pytest tests/test_split_group_migration.py -v
(needs the scratch Postgres, see conftest.scratch_db)
"""
from importlib import import_module
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text

from src.services.database_manager.connection import get_engine

migration = import_module("src.services.database_manager.migrations.versions.t5u6v7w8x9y0_add_split_and_group_ids")

NEW_COLUMNS = (("transactions", "split_id"), ("transactions", "group_id"), ("categories", "is_refund"))


def _row(amount, *, piece=False, group_row=False, share=None, deleted=False):
    return {
        "amount": amount, "is_split": piece, "is_grouped_expense": group_row,
        "is_shared": share is not None, "share": share, "is_deleted": deleted,
    }


def _old_schema(connection):
    connection.execute(text("ALTER TABLE transactions ADD COLUMN IF NOT EXISTS transaction_group_id uuid"))
    for table, column in NEW_COLUMNS:
        connection.execute(text(f"ALTER TABLE {table} DROP COLUMN IF EXISTS {column}"))


def _insert(connection, gid, rows):
    for row in rows:
        connection.execute(text(
            "INSERT INTO transactions (transaction_group_id, transaction_date, description, amount, direction,"
            " transaction_type, account, is_split, is_grouped_expense, is_shared, split_share_amount, is_deleted)"
            " VALUES (:gid, DATE '2026-01-01', 'made up', :amount, 'debit', 'purchase', 'Test Account',"
            " :is_split, :is_grouped_expense, :is_shared, :share, :is_deleted)"
        ), {**row, "gid": gid})


async def _on_scratch(run):
    async with get_engine().connect() as connection:
        await connection.run_sync(run)  # never committed


async def _assert_copied_to(column, rows):
    """Every row of one group, soft-deleted ones included, ends up in `column` only."""
    gid = uuid4()

    def run(connection):
        _old_schema(connection)
        _insert(connection, gid, rows)
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
        copied = connection.execute(text("SELECT split_id, group_id FROM transactions")).all()
        expected = (gid, None) if column == "split_id" else (None, gid)
        assert [tuple(row) for row in copied] == [expected] * len(rows)

    await _on_scratch(run)


async def test_clean_split(scratch_db):
    await _assert_copied_to("split_id", [_row(100), _row(60, piece=True), _row(40, piece=True)])


async def test_clean_split_of_shared_original(scratch_db):
    await _assert_copied_to("split_id", [_row(100, share=50), _row(30, piece=True), _row(20, piece=True)])


async def test_pieces_without_original(scratch_db):
    await _assert_copied_to("split_id", [_row(60, piece=True), _row(40, piece=True)])


async def test_plain_group(scratch_db):
    await _assert_copied_to("group_id", [_row(100, group_row=True), _row(60), _row(40)])


async def test_group_row_with_pieces_is_unclear(scratch_db):
    await _assert_copied_to("group_id", [_row(100, group_row=True), _row(60, piece=True), _row(40, piece=True)])


async def test_piece_linked_to_unrelated_row_is_unclear(scratch_db):
    await _assert_copied_to("group_id", [_row(60, piece=True), _row(75)])


async def test_split_missing_a_piece_is_unclear(scratch_db):
    await _assert_copied_to("group_id", [_row(100), _row(60, piece=True)])


async def test_soft_deleted_rows_follow_live_rows(scratch_db):
    await _assert_copied_to(
        "split_id",
        [_row(100), _row(60, piece=True), _row(40, piece=True), _row(75, deleted=True)],
    )


async def test_upgrade_without_old_column(scratch_db):
    """init_db.py creates the tables from the models, which will not have the old column."""
    def run(connection):
        execute = lambda sql: connection.execute(text(sql))  # noqa: E731
        execute("ALTER TABLE transactions DROP COLUMN IF EXISTS transaction_group_id")
        execute("ALTER TABLE transactions ADD COLUMN IF NOT EXISTS split_id uuid")
        execute("ALTER TABLE transactions ADD COLUMN IF NOT EXISTS group_id uuid")
        execute(
            "INSERT INTO transactions (transaction_date, description, amount, direction, transaction_type, account)"
            " VALUES (DATE '2026-01-01', 'made up', 100, 'debit', 'purchase', 'Test Account')"
        )
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
        assert tuple(execute("SELECT split_id, group_id FROM transactions").one()) == (None, None)

    await _on_scratch(run)


async def test_refund_category_marked(scratch_db):
    categories = [("Refunds & Reversals", "credit"), ("Refund", "debit"), ("Settlements", "credit")]

    def run(connection):
        _old_schema(connection)
        for index, (name, transaction_type) in enumerate(categories):
            connection.execute(text(
                "INSERT INTO categories (name, slug, transaction_type, sort_order, is_active)"
                " VALUES (:name, :slug, :transaction_type, 0, true)"
            ), {"name": name, "slug": f"category-{index}", "transaction_type": transaction_type})
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
        marked = dict(connection.execute(text("SELECT name, is_refund FROM categories")).all())
        assert marked == {"Refunds & Reversals": True, "Refund": False, "Settlements": False}

    await _on_scratch(run)


async def test_downgrade_keeps_old_column_values(scratch_db):
    gid = uuid4()

    def run(connection):
        _old_schema(connection)
        _insert(connection, gid, [_row(100, group_row=True), _row(100)])
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            migration.downgrade()
        assert connection.execute(text("SELECT transaction_group_id FROM transactions")).scalars().all() == [gid, gid]
        columns = set(connection.execute(text(
            "SELECT table_name, column_name FROM information_schema.columns"
            " WHERE table_schema = current_schema()"
        )).all())
        assert not columns & set(NEW_COLUMNS)

    await _on_scratch(run)
