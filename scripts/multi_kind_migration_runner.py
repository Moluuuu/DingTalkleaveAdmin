#!/usr/bin/env python3
"""Run the reviewed multi-kind SQLite schema migration with local safeguards."""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path
from typing import Sequence

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_DIR = SCRIPT_DIR.parent
UP_SQL = PROJECT_DIR / "docs" / "multi-kind-schema-up.sql"
DOWN_SQL = PROJECT_DIR / "docs" / "multi-kind-schema-down.sql"

UP_PHASES = (
    "balance keys", "rule keys", "balance copy before rename", "rules copy before rename",
    "leave_balances preserved", "leave_balances public only",
    "quota_rules preserved", "quota_rules public only",
    "balance_transactions preserved", "balance_transactions public only",
    "quota_logs preserved", "quota_logs public only",
    "balance_snapshots preserved", "balance_snapshots public only",
    "historical transaction period stays NULL", "no annual batches",
    "sequence unchanged", "foreign keys",
)
DOWN_PHASES = (
    "leave_balances public only", "quota_rules public only",
    "balance_transactions public only", "quota_logs public only", "balance_snapshots public only",
    "no import batches", "no new transaction period", "balance reverse copy", "rules reverse copy",
    "leave_balances restored", "quota_rules restored", "balance_transactions restored",
    "quota_logs restored", "balance_snapshots restored", "sequence unchanged", "foreign keys",
)

# Exact old-column baselines are defined by the reviewed migration SQL.
OLD_COLUMNS = {
    "leave_balances": ("userid", "name", "balance", "period", "month_type", "updated_at", "created_at"),
    "quota_rules": ("month_type", "category", "days", "updated_at"),
    "balance_transactions": ("id", "userid", "name", "action", "days", "balance_before", "balance_after", "reason", "ref_id", "created_at"),
    "quota_logs": ("id", "batch_id", "userid", "name", "old_value", "new_value", "delta", "reason", "operator", "status", "error_msg", "created_at"),
    "balance_snapshots": ("id", "batch_id", "userid", "name", "balance", "balance_x100", "has_record", "period", "version", "snapshot_type", "created_at", "expires_at"),
}
TOUCHED = frozenset(OLD_COLUMNS)
NEW_TABLES = frozenset({"annual_import_batches"})
MIGRATION_INDEXES = {
    "idx_leave_balances_kind_period": "leave_balances",
    "idx_balance_transactions_kind_user_period_id": "balance_transactions",
    "idx_quota_logs_kind_id": "quota_logs",
    "idx_balance_snapshots_kind_batch_id": "balance_snapshots",
}


def fail(message: str) -> None:
    raise RuntimeError(message)


def sql_statements(sql: str) -> list[str]:
    statements: list[str] = []
    pending = ""
    for line in sql.splitlines(keepends=True):
        pending += line
        if sqlite3.complete_statement(pending):
            if pending.strip():
                statements.append(pending)
            pending = ""
    if pending.strip() and pending.lstrip().splitlines()[0].strip()[:2] != "--":
        fail("SQL source ends with an incomplete statement")
    return statements


def uncomment(statement: str) -> str:
    return "\n".join(line for line in statement.splitlines() if not line.lstrip().startswith("--")).strip().upper()


def canonical_db_path(raw: str, label: str) -> Path:
    if raw == ":memory:" or raw.startswith("file:"):
        fail(f"{label} must be a local filesystem path, not a SQLite URI or in-memory database")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        fail(f"{label} must be an absolute path")
    resolved = path.resolve(strict=False)
    if str(resolved).startswith("\\\\") or resolved.drive.startswith("\\\\"):
        fail(f"{label} must not be a UNC/network path")
    return resolved


def ensure_new_file(path: Path, label: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Exclusive creation prevents replacing an existing backup, including a symlink.
    with path.open("xb"):
        pass
    if not path.is_file():
        fail(f"could not create {label}")


def table_names(conn: sqlite3.Connection, schema: str = "main") -> set[str]:
    return {row[0] for row in conn.execute(f"SELECT name FROM {schema}.sqlite_master WHERE type='table'")
            if not row[0].startswith("sqlite_")}


def table_info(conn: sqlite3.Connection, table: str, schema: str = "main") -> list[tuple]:
    return conn.execute(f"PRAGMA {schema}.table_info({sql_ident(table)})").fetchall()


def assert_columns(conn: sqlite3.Connection, table: str, expected: Sequence[str], schema: str = "main") -> None:
    actual = tuple(row[1] for row in table_info(conn, table, schema))
    # Earlier schema upgrades append columns, so their physical order may differ.
    if len(actual) != len(expected) or set(actual) != set(expected):
        fail(f"unexpected columns for {table}")


def assert_exact_columns(conn: sqlite3.Connection, direction: str, schema: str = "main") -> None:
    expected_tables = set(OLD_COLUMNS) if direction == "up" else set(OLD_COLUMNS) | set(NEW_TABLES)
    actual = table_names(conn, schema)
    if not expected_tables.issubset(actual):
        fail("database is missing tables for the selected migration phase")
    forbidden = {"leave_balances_kind_new", "quota_rules_kind_new", "leave_balances_old_new", "quota_rules_old_new"}
    if actual & forbidden:
        fail("migration staging table already exists")
    if direction == "up" and "annual_import_batches" in actual:
        fail("annual_import_batches already exists; database is not in the old schema phase")
    if direction == "down" and "annual_import_batches" not in actual:
        fail("annual_import_batches is missing; database is not in the migrated schema phase")
    if direction == "up":
        for name, cols in OLD_COLUMNS.items():
            assert_columns(conn, name, cols, schema)
    else:
        current = {
            "leave_balances": OLD_COLUMNS["leave_balances"] + ("kind",),
            "quota_rules": OLD_COLUMNS["quota_rules"] + ("kind",),
            "balance_transactions": OLD_COLUMNS["balance_transactions"] + ("kind", "period"),
            "quota_logs": OLD_COLUMNS["quota_logs"] + ("kind",),
            "balance_snapshots": OLD_COLUMNS["balance_snapshots"] + ("kind",),
            "annual_import_batches": ("batch_id", "period", "operator", "imported_at", "affected_count"),
        }
        for name, cols in current.items():
            assert_columns(conn, name, cols, schema)


def schema_objects(conn: sqlite3.Connection, schema: str = "main") -> dict[tuple[str, str], tuple[str | None, str | None]]:
    return {(typ, name): (tbl, sql) for typ, name, tbl, sql in conn.execute(
        f"SELECT type,name,tbl_name,sql FROM {schema}.sqlite_master "
        "WHERE name NOT LIKE 'sqlite_%' AND type IN ('table','index','view','trigger')")}


def assert_no_unsupported_dependencies(conn: sqlite3.Connection, direction: str) -> dict[str, str]:
    objects = schema_objects(conn)
    if any(kind in {"view", "trigger"} for kind, _ in objects):
        fail("views or triggers exist; migration dependency set is not approved")
    explicit = {name: tbl for (kind, name), (tbl, _sql) in objects.items() if kind == "index"}
    rebuild_tables = {"leave_balances", "quota_rules"}
    unknown = {name for name, table in explicit.items()
               if table in rebuild_tables and (direction == "up" or name not in MIGRATION_INDEXES)}
    if direction == "down":
        for name, table in explicit.items():
            if table in {"balance_transactions", "quota_logs", "balance_snapshots"} and name not in MIGRATION_INDEXES:
                columns = {row[2] for row in conn.execute(f"PRAGMA index_xinfo({sql_ident(name)})") if row[5]}
                new_columns = {"kind"} | ({"period"} if table == "balance_transactions" else set())
                if columns & new_columns:
                    unknown.add(name)
    if unknown:
        fail("unreviewed explicit index exists on a table rebuilt or column-dropped by migration")
    # Existing explicit indexes on history tables are retained and checked against the backup.
    retained = {name: tbl for name, tbl in explicit.items() if tbl in TOUCHED and name not in MIGRATION_INDEXES}
    for table in table_names(conn):
        for row in conn.execute(f"PRAGMA foreign_key_list({sql_ident(table)})"):
            if table in TOUCHED or row[2] in TOUCHED or table in NEW_TABLES or row[2] in NEW_TABLES:
                fail("foreign-key dependency touches a table changed by migration")
    return retained


def backup_database(conn: sqlite3.Connection, destination: Path) -> None:
    ensure_new_file(destination, "backup output")
    target = sqlite3.connect(str(destination), isolation_level=None)
    try:
        conn.backup(target)
        result = target.execute("PRAGMA integrity_check").fetchall()
        if result != [("ok",)]:
            fail("backup integrity_check failed")
    finally:
        target.close()


def assert_integrity(conn: sqlite3.Connection) -> None:
    if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        fail("integrity_check failed")
    if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
        fail("foreign_key_check failed")


def pk_columns(conn: sqlite3.Connection, table: str) -> tuple[str, ...]:
    return tuple(row[1] for row in sorted((r for r in table_info(conn, table) if r[5]), key=lambda r: r[5]))


def assert_pk_and_columns(conn: sqlite3.Connection, direction: str) -> None:
    expected_pk = ("userid", "period", "kind") if direction == "up" else ("userid", "period")
    if pk_columns(conn, "leave_balances") != expected_pk:
        fail("leave_balances primary key does not match the migration contract")
    rule_pk = ("month_type", "category", "kind") if direction == "up" else ("month_type", "category")
    if pk_columns(conn, "quota_rules") != rule_pk:
        fail("quota_rules primary key does not match the migration contract")
    if direction == "up":
        for table in ("balance_transactions", "quota_logs", "balance_snapshots"):
            if "kind" not in tuple(row[1] for row in table_info(conn, table)):
                fail(f"{table} kind column is missing")
        for table in TOUCHED:
            if "kind" not in tuple(row[1] for row in table_info(conn, table)):
                fail(f"{table} kind column is missing")
    expected_columns = {
        "idx_leave_balances_kind_period": ("kind", "period"),
        "idx_balance_transactions_kind_user_period_id": ("kind", "userid", "period", "id"),
        "idx_quota_logs_kind_id": ("kind", "id"),
        "idx_balance_snapshots_kind_batch_id": ("kind", "batch_id", "id"),
    }
    if direction == "up":
        for index, columns in expected_columns.items():
            row = conn.execute("SELECT tbl_name FROM sqlite_master WHERE type='index' AND name=?", (index,)).fetchone()
            if not row:
                fail("a migration index is missing")
            actual = tuple(r[2] for r in conn.execute(f"PRAGMA index_xinfo({sql_ident(index)})") if r[5])
            if actual != columns:
                fail("a migration index has unexpected columns")
    else:
        if any("kind" in tuple(row[1] for row in table_info(conn, t)) for t in TOUCHED):
            fail("kind column remains after down migration")
        if "period" in tuple(row[1] for row in table_info(conn, "balance_transactions")):
            fail("period column remains after down migration")
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='annual_import_batches'").fetchone():
            fail("annual_import_batches remains after down migration")


def sql_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def compare_table_rows(conn: sqlite3.Connection, baseline_schema: str, table: str, columns: Sequence[str]) -> None:
    t = sql_ident(table)
    cols = ",".join(sql_ident(c) for c in columns)
    left = f"SELECT {cols} FROM {baseline_schema}.{t}"
    right = f"SELECT {cols} FROM main.{t}"
    if conn.execute(f"SELECT COUNT(*) FROM {baseline_schema}.{t}").fetchone()[0] != conn.execute(
            f"SELECT COUNT(*) FROM main.{t}").fetchone()[0]:
        fail(f"row count changed for {table}")
    if conn.execute(f"{left} EXCEPT {right}").fetchone() or conn.execute(f"{right} EXCEPT {left}").fetchone():
        fail(f"row values changed for {table}")
    # EXCEPT is set-based; grouped multiplicity checks make duplicate rows exact too.
    grouped_left = f"SELECT {cols},COUNT(*) AS _n FROM {baseline_schema}.{t} GROUP BY {cols}"
    grouped_right = f"SELECT {cols},COUNT(*) AS _n FROM main.{t} GROUP BY {cols}"
    if conn.execute(f"{grouped_left} EXCEPT {grouped_right}").fetchone() or conn.execute(
            f"{grouped_right} EXCEPT {grouped_left}").fetchone():
        fail(f"row multiplicity changed for {table}")


def compare_baselines(conn: sqlite3.Connection, baseline_schema: str, direction: str) -> None:
    baseline_tables = table_names(conn, baseline_schema)
    main_tables = table_names(conn)
    if not TOUCHED.issubset(baseline_tables):
        fail("baseline lacks required original tables")
    if direction == "up":
        expected_after = baseline_tables | NEW_TABLES
        if main_tables != expected_after:
            fail("table set changed unexpectedly during up migration")
    elif main_tables != baseline_tables:
        fail("table set changed unexpectedly during down migration")
    untouched = baseline_tables - TOUCHED
    for table in sorted(TOUCHED):
        compare_table_rows(conn, baseline_schema, table, OLD_COLUMNS[table])
    for table in sorted(untouched):
        bcols = tuple(row[1] for row in table_info(conn, table, baseline_schema))
        mcols = tuple(row[1] for row in table_info(conn, table))
        if bcols != mcols:
            fail("untouched table schema changed")
        compare_table_rows(conn, baseline_schema, table, bcols)


def compare_schema_baseline(conn: sqlite3.Connection, baseline_schema: str, direction: str) -> None:
    before = schema_objects(conn, baseline_schema)
    after = schema_objects(conn)
    changed = TOUCHED | NEW_TABLES
    def outside(objects: dict) -> dict:
        return {key: val for key, val in objects.items() if val[0] not in changed}
    if outside(before) != outside(after):
        fail("unrelated schema objects changed")
    retained_before = {key: val for key, val in before.items()
                       if key[0] == "index" and val[0] in TOUCHED and key[1] not in MIGRATION_INDEXES}
    retained_after = {key: val for key, val in after.items()
                      if key[0] == "index" and val[0] in TOUCHED and key[1] not in MIGRATION_INDEXES}
    if retained_before != retained_after:
        fail("an existing index on a migrated table changed")
    expected_new_indexes = set(MIGRATION_INDEXES)
    if direction == "up":
        current = {name for (kind, name), (_tbl, _sql) in after.items() if kind == "index" and name in expected_new_indexes}
        if current != expected_new_indexes:
            fail("migration indexes do not match the reviewed set")


def validate_schema_shape(conn: sqlite3.Connection, direction: str) -> None:
    assert_pk_and_columns(conn, direction)
    expected_indexes = set(MIGRATION_INDEXES) if direction == "up" else set()
    found = {name for (typ, name) in schema_objects(conn) if typ == "index" and name in MIGRATION_INDEXES}
    if found != expected_indexes:
        fail("migration index presence does not match selected phase")


def attach_baseline(conn: sqlite3.Connection, path: Path, schema: str = "baseline") -> None:
    conn.execute(f"ATTACH DATABASE ? AS {schema}", (str(path),))
    if conn.execute(f"PRAGMA {schema}.integrity_check").fetchall() != [("ok",)]:
        fail("external baseline integrity_check failed")


def expected_schema_for_baseline(conn: sqlite3.Connection) -> None:
    # Both the new up backup and down's supplied baseline represent the pre-up schema.
    assert_exact_columns(conn, "up", "baseline")


def execute_migration(conn: sqlite3.Connection, sql_path: Path, direction: str) -> None:
    source = sql_path.read_text(encoding="utf-8")
    statements = sql_statements(source)
    codes = [uncomment(s) for s in statements]
    guard_table, phases = ("_mk_guard", UP_PHASES) if direction == "up" else ("_mk_down_guard", DOWN_PHASES)
    if (not codes or codes[-1] != "COMMIT;" or codes.count("COMMIT;") != 1
            or codes.count("BEGIN IMMEDIATE;") != 1):
        fail("migration SQL transaction layout differs from the reviewed contract")
    fk_before = conn.execute("PRAGMA foreign_keys").fetchone()[0]
    committed = False
    restore_problem: Exception | None = None
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        if conn.execute("PRAGMA foreign_keys").fetchone()[0] != 0:
            fail("could not disable foreign_keys before transaction")
        for statement, code in zip(statements, codes):
            if code == "COMMIT;":
                rows = conn.execute(f"SELECT phase,ok FROM {guard_table}").fetchall()
                names = [phase for phase, _ in rows]
                if len(rows) != len(phases) or len(phases) != (18 if direction == "up" else 16):
                    fail("guard count does not match the fixed migration contract")
                if len(set(names)) != len(names) or set(names) != set(phases) or any(ok != 1 for _, ok in rows):
                    fail("migration guards are missing, duplicated, unexpected, or failed")
                assert_integrity(conn)
                assert_exact_columns(conn, "down" if direction == "up" else "up")
                validate_schema_shape(conn, direction)
                compare_baselines(conn, "baseline", direction)
                compare_schema_baseline(conn, "baseline", direction)
            conn.execute(statement)
            if code == "COMMIT;":
                committed = True
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        try:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            conn.execute(f"PRAGMA foreign_keys={int(fk_before)}")
            actual = conn.execute("PRAGMA foreign_keys").fetchone()[0]
            if actual != fk_before:
                fail("foreign_keys restoration verification failed")
        except Exception as exc:
            restore_problem = exc
    if restore_problem is not None:
        if committed:
            fail(f"COMMIT succeeded; foreign_keys restoration failed: {type(restore_problem).__name__}")
        fail(f"migration did not commit; foreign_keys restoration failed: {type(restore_problem).__name__}")


def parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the reviewed local multi-kind SQLite migration.")
    parser.add_argument("--database", required=True, help="absolute path to the local SQLite database")
    parser.add_argument("--direction", choices=("up", "down"), required=True)
    parser.add_argument("--backup", required=True, help="new, non-existing path for the pre-migration backup")
    parser.add_argument("--up-before-backup", help="required for down: the backup made immediately before up")
    parser.add_argument("--confirm-local", action="store_true", help="confirm this is a local, non-production database")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv or sys.argv[1:])
    if not args.confirm_local:
        fail("refusing to run without --confirm-local; production databases are prohibited")
    db_path = canonical_db_path(args.database, "--database")
    backup_path = canonical_db_path(args.backup, "--backup")
    if db_path == backup_path or db_path.exists() is False:
        fail("database must exist and backup path must be distinct")
    if args.direction == "down":
        if not args.up_before_backup:
            fail("--up-before-backup is required for down to prove no business writes")
        baseline_path = canonical_db_path(args.up_before_backup, "--up-before-backup")
    else:
        if args.up_before_backup:
            fail("--up-before-backup is only valid for down")
        baseline_path = backup_path
    if baseline_path == db_path or not baseline_path.is_file() and args.direction == "down":
        fail("baseline must be an existing file distinct from the migration database")
    if backup_path.exists():
        fail("backup output already exists; refusing to overwrite")
    if db_path.is_symlink() or backup_path.is_symlink():
        fail("symbolic-link database or backup paths are refused")

    conn = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        if conn.isolation_level is not None or conn.in_transaction:
            fail("migration connection must use isolation_level=None and be outside a transaction")
        if conn.execute("PRAGMA database_list").fetchone()[2] != str(db_path):
            fail("opened database path differs from the explicitly selected local path")
        if direction := args.direction:
            assert_exact_columns(conn, direction)
            retained = assert_no_unsupported_dependencies(conn, direction)
            if direction == "down" and sqlite3.sqlite_version_info < (3, 35, 0):
                fail("down requires SQLite 3.35.0 or newer")
            assert_integrity(conn)
            validate_schema_shape(conn, "down" if direction == "up" else "up")
            if direction == "up":
                backup_database(conn, backup_path)
                attach_baseline(conn, backup_path)
                expected_schema_for_baseline(conn)
            else:
                attach_baseline(conn, baseline_path)
                expected_schema_for_baseline(conn)
                compare_schema_baseline(conn, "baseline", "down")
                backup_database(conn, backup_path)
            execute_migration(conn, UP_SQL if direction == "up" else DOWN_SQL, direction)
            print(f"migration complete: direction={direction}; counts=" + ",".join(
                f"{table}:{conn.execute(f'SELECT COUNT(*) FROM {sql_ident(table)}').fetchone()[0]}"
                for table in sorted(table_names(conn))))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        # Only stable category/count-style errors are printed; no row content is emitted.
        print(f"migration failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1)
