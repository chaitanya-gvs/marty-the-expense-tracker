"""
Print the read-only report to check before the split and group id migration.

It connects to nothing: it prints SQL for psql, which reads only the old
transaction_group_id column, so it runs before the migration.
Run from backend/ with: poetry run python -m scripts.group_migration_report | psql ...
"""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "src/services/database_manager/migrations/versions/t5u6v7w8x9y0_add_split_and_group_ids.py"
)


def _classify_sql() -> str:
    # Loaded by path: importing the src package could log to stdout, which psql reads.
    spec = spec_from_file_location("split_group_migration", MIGRATION)
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)
    return migration.CLASSIFY_SQL.strip()


def _signed(alias: str) -> str:
    """Debit negative, credit positive, using the user's share of a shared row."""
    amount = (
        f"CASE WHEN {alias}.is_shared AND {alias}.split_share_amount IS NOT NULL"
        f" THEN {alias}.split_share_amount ELSE {alias}.amount END"
    )
    return f"CASE WHEN {alias}.direction = 'debit' THEN -({amount}) ELSE {amount} END"


def sections() -> list[tuple[str, str]]:
    kinds = f"kinds AS ({_classify_sql()})"
    columns = (
        "t.id, t.transaction_date, t.description, t.amount, t.split_share_amount, t.direction, t.account,"
        " t.is_split, t.is_grouped_expense, t.is_shared, t.is_deleted"
    )
    return [
        ("Values per kind",
         f"WITH {kinds} SELECT kind, count(*) FROM kinds GROUP BY kind ORDER BY kind"),
        ("Unclear groups, row by row",
         f"WITH {kinds} SELECT t.transaction_group_id, {columns}"
         " FROM transactions t JOIN kinds k ON k.gid = t.transaction_group_id"
         " WHERE k.kind = 'unclear'"
         " ORDER BY t.transaction_group_id, t.is_deleted, t.is_split, t.transaction_date"),
        ("Shared live split originals",
         f"WITH {kinds} SELECT k.kind, t.transaction_group_id, {columns}"
         " FROM transactions t JOIN kinds k ON k.gid = t.transaction_group_id"
         " WHERE NOT t.is_deleted AND t.is_shared"
         " AND NOT COALESCE(t.is_split, false) AND NOT COALESCE(t.is_grouped_expense, false)"
         " AND EXISTS (SELECT 1 FROM transactions p WHERE p.transaction_group_id = t.transaction_group_id"
         " AND p.is_split AND NOT p.is_deleted)"
         " ORDER BY t.transaction_date"),
        ("Refund categories",
         "SELECT id, name, transaction_type, is_active FROM categories"
         " WHERE name ILIKE 'refund%' ORDER BY name"),
        ("Shared credits in refund categories",
         f"SELECT c.name AS category, t.transaction_group_id, {columns}"
         " FROM transactions t JOIN categories c ON c.id = t.category_id"
         " WHERE c.name ILIKE 'refund%' AND c.transaction_type IS DISTINCT FROM 'debit'"
         " AND t.direction = 'credit' AND t.is_shared AND NOT t.is_deleted"
         " ORDER BY t.transaction_date"),
        ("Group rows that differ from the net of their members",
         "WITH nets AS ("
         f"SELECT m.transaction_group_id AS gid, sum({_signed('m')}) AS net, count(*) AS members"
         " FROM transactions m"
         " WHERE m.transaction_group_id IS NOT NULL AND NOT m.is_deleted"
         " AND NOT COALESCE(m.is_grouped_expense, false)"
         " GROUP BY 1)"
         " SELECT g.transaction_group_id, g.id, g.transaction_date, g.description,"
         " g.amount, g.direction,"
         " abs(COALESCE(n.net, 0)) AS net_amount,"
         " CASE WHEN COALESCE(n.net, 0) < 0 THEN 'debit' ELSE 'credit' END AS net_direction,"
         " COALESCE(n.members, 0) AS members"
         " FROM transactions g LEFT JOIN nets n ON n.gid = g.transaction_group_id"
         " WHERE g.is_grouped_expense AND NOT g.is_deleted AND g.transaction_group_id IS NOT NULL"
         " AND (abs(g.amount - abs(COALESCE(n.net, 0))) > 0.01"
         " OR g.direction <> CASE WHEN COALESCE(n.net, 0) < 0 THEN 'debit' ELSE 'credit' END)"
         " ORDER BY g.transaction_date"),
        ("Groups shared twice (group row and a member)",
         f"SELECT t.transaction_group_id, {columns} FROM transactions t"
         " WHERE NOT t.is_deleted AND t.is_shared AND t.transaction_group_id IN ("
         "SELECT g.transaction_group_id FROM transactions g"
         " JOIN transactions m ON m.transaction_group_id = g.transaction_group_id"
         " WHERE g.is_grouped_expense AND g.is_shared AND NOT g.is_deleted"
         " AND NOT COALESCE(m.is_grouped_expense, false) AND m.is_shared AND NOT m.is_deleted)"
         " ORDER BY t.transaction_group_id, t.is_grouped_expense DESC, t.transaction_date"),
    ]


def main() -> None:
    for title, query in sections():
        print(f"\\echo '== {title} =='")
        print(f"{query};")


if __name__ == "__main__":
    main()
