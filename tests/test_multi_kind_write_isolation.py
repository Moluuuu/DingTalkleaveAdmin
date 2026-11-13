"""公休写点在旧表及多假种表的兼容和隔离；仅使用独立临时 SQLite。

不调用 init_db：迁移测试插件会包装它，不能因此把迁移后的库误当成旧库。
多假种库包含年度年假行及同员工、同 period 的年假碰撞行。
"""
import asyncio
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest


PERIOD = "2026-11"
USERID = "write-test-user"


def _create_schema(path, migrated):
    # 与多假种迁移的关键约束一致：kind 无默认值，主键包含 kind。
    kind_column = ", kind TEXT NOT NULL CHECK (kind IN ('public','annual'))" if migrated else ""
    balance_key = "userid, period, kind" if migrated else "userid, period"
    audit_kind = ", kind TEXT NOT NULL DEFAULT 'public' CHECK (kind IN ('public','annual'))" if migrated else ""
    audit_period = ", period TEXT" if migrated else ""
    rules_key = "month_type, category, kind" if migrated else "month_type, category"
    with sqlite3.connect(path) as conn:
        conn.executescript(f"""
            CREATE TABLE quota_rules (
                month_type TEXT NOT NULL, category TEXT NOT NULL, days INTEGER NOT NULL,
                updated_at TEXT {audit_kind}, PRIMARY KEY ({rules_key})
            );
            CREATE TABLE employees (
                userid TEXT PRIMARY KEY, name TEXT, dept_name TEXT,
                current_balance REAL DEFAULT 0, updated_at TEXT
            );
            CREATE TABLE leave_balances (
                userid TEXT NOT NULL, name TEXT, balance REAL DEFAULT 0,
                period TEXT NOT NULL, month_type TEXT, updated_at TEXT, created_at TEXT
                {kind_column}, PRIMARY KEY ({balance_key})
            );
            CREATE TABLE balance_transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT, userid TEXT, name TEXT,
                action TEXT, days REAL, balance_before REAL, balance_after REAL,
                reason TEXT, ref_id TEXT, created_at TEXT {audit_kind} {audit_period}
            );
            CREATE TABLE quota_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id TEXT, userid TEXT,
                name TEXT, old_value REAL, new_value REAL, delta REAL, reason TEXT,
                operator TEXT, status TEXT DEFAULT 'pending', error_msg TEXT, created_at TEXT
                {audit_kind}
            );
            CREATE TABLE balance_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id TEXT, userid TEXT,
                name TEXT, balance REAL, balance_x100 REAL, has_record INTEGER DEFAULT 0,
                period TEXT, version TEXT, snapshot_type TEXT, created_at TEXT, expires_at TEXT
                {audit_kind}
            );
            CREATE TABLE future_leave_reservations (
                id INTEGER PRIMARY KEY AUTOINCREMENT, userid TEXT NOT NULL, name TEXT,
                days REAL NOT NULL, leave_start_date TEXT NOT NULL, target_period TEXT NOT NULL,
                ref_id TEXT NOT NULL UNIQUE, status TEXT NOT NULL DEFAULT 'pending',
                reason TEXT DEFAULT '', error_msg TEXT DEFAULT '', created_at TEXT,
                applied_at TEXT, cancelled_at TEXT, applied_transaction_id INTEGER
            );
            CREATE TABLE hourly_monthly_resets (
                period TEXT NOT NULL, userid TEXT NOT NULL, name TEXT, batch_id TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending', old_balance REAL, new_balance REAL,
                error_msg TEXT DEFAULT '', created_at TEXT, updated_at TEXT,
                PRIMARY KEY (period, userid)
            );
        """)
        conn.execute("INSERT INTO employees(userid,name,current_balance) VALUES (?,?,?)", (USERID, "Public", 6))
        if migrated:
            conn.executemany(
                "INSERT INTO leave_balances(userid,name,balance,period,month_type,updated_at,created_at,kind) "
                "VALUES (?,?,?,?,?,?,?,?)",
                [
                    (USERID, "Annual-year", 9900, "2026", "annual-year", "year-updated", "year-created", "annual"),
                    (USERID, "Annual-collision", 9100, PERIOD, "annual-collision", "collision-updated", "collision-created", "annual"),
                ],
            )
        columns = {row[1] for row in conn.execute("PRAGMA table_info(leave_balances)")}
        assert ("kind" in columns) is migrated


@pytest.fixture(params=["legacy", "migrated"])
def ledger(request, monkeypatch, tmp_path):
    # 常量仅为离线合成规则，不能依赖本机或生产配置。
    root = Path(__file__).resolve().parent.parent
    monkeypatch.setenv("LEAVEADMIN_CONSTANTS", str(root / "constants.example.yaml"))
    from leaveadmin import database, dingtalk_ops

    path = tmp_path / f"{request.param}.db"
    migrated = request.param == "migrated"
    _create_schema(path, migrated)
    monkeypatch.setattr(database, "DB_PATH", path)
    monkeypatch.setattr(dingtalk_ops, "DB_PATH", path)
    monkeypatch.setattr(database, "_current_period", lambda: PERIOD)
    monkeypatch.setattr(dingtalk_ops, "_current_period", lambda: PERIOD)
    monkeypatch.setattr(dingtalk_ops, "_current_period_sync", lambda: PERIOD)
    monkeypatch.setattr(dingtalk_ops, "SPECIAL_MONTHS", {11, 12, 1, 2})
    return path, migrated, database, dingtalk_ops


def _public_row(path, migrated, period=PERIOD):
    with sqlite3.connect(path) as conn:
        sql = "SELECT * FROM leave_balances WHERE userid=? AND period=?"
        if migrated:
            sql += " AND kind='public'"
        rows = conn.execute(sql, (USERID, period)).fetchall()
    assert len(rows) == 1, rows
    return rows[0]


def _seed_public(path, migrated, balance=600, period=PERIOD, month_type="before"):
    with sqlite3.connect(path) as conn:
        columns = "userid,name,balance,period,month_type,updated_at,created_at"
        values = (USERID, "Public", balance, period, month_type, "public-updated", "public-created")
        if migrated:
            columns += ",kind"
            values += ("public",)
        conn.execute(f"INSERT INTO leave_balances({columns}) VALUES ({','.join('?' for _ in values)})", values)


def _annual_rows(path, migrated):
    if not migrated:
        return ()
    with sqlite3.connect(path) as conn:
        rows = tuple(conn.execute(
            "SELECT * FROM leave_balances WHERE userid=? AND kind='annual' ORDER BY period", (USERID,)
        ).fetchall())
    assert len(rows) == 2
    assert {row[3] for row in rows} == {"2026", PERIOD}
    return rows


def _seed_reservation(path, ref, status, transaction_id=None):
    with sqlite3.connect(path) as conn:
        conn.execute(
            "INSERT INTO future_leave_reservations "
            "(userid,name,days,leave_start_date,target_period,ref_id,status,created_at,applied_transaction_id) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (USERID, "Public", 100, "2026-11-05", PERIOD, ref, status, "2026-11-01", transaction_id),
        )


def _reservation(path, ref):
    with sqlite3.connect(path) as conn:
        return conn.execute(
            "SELECT status,applied_transaction_id FROM future_leave_reservations WHERE ref_id=?", (ref,)
        ).fetchone()


@pytest.mark.parametrize("operation", ["deduct", "apply_reservation", "cancel_applied", "carryover_month_type"])
def test_four_update_paths_keep_full_annual_rows(ledger, operation):
    path, migrated, database, dingtalk_ops = ledger
    _seed_public(path, migrated)
    public_before = _public_row(path, migrated)
    annual_before = _annual_rows(path, migrated)

    if operation == "apply_reservation":
        _seed_reservation(path, "apply", "pending")
    elif operation == "cancel_applied":
        with sqlite3.connect(path) as conn:
            transaction_id = conn.execute(
                "INSERT INTO balance_transactions(userid,name,action,days,balance_before,balance_after,ref_id,created_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (USERID, "Public", "deduct", -100, 700, 600, "future_apply:cancel", "2026-11-01"),
            ).lastrowid
        _seed_reservation(path, "cancel", "applied", transaction_id)

    async def run():
        if operation == "deduct":
            result = await database.deduct_leave_balance(USERID, 100, "test", "debit", period=PERIOD)
            assert result["ok"] and result["balance"] == 500
        elif operation == "apply_reservation":
            result = await database.apply_future_reservation("apply", PERIOD)
            assert result["ok"] and result["status"] == "applied" and result["balance"] == 500
        elif operation == "cancel_applied":
            result = await database.cancel_future_reservation(
                "cancel", userid=USERID, cancellation_period=PERIOD, cancellation_days=100
            )
            assert result["ok"] and result["status"] == "cancelled" and result["balance"] == 700
        else:
            assert await dingtalk_ops.carryover_balance_if_missing(USERID, "Public", period=PERIOD) is False

    asyncio.run(run())
    assert _annual_rows(path, migrated) == annual_before
    public_after = _public_row(path, migrated)
    if operation == "carryover_month_type":
        expected = list(public_before)
        expected[4] = dingtalk_ops._target_month_type(PERIOD)
        assert expected[4] != public_before[4]
        assert public_after == tuple(expected)
    else:
        assert public_after[2] == (700 if operation == "cancel_applied" else 500)
        with sqlite3.connect(path) as conn:
            action = "refund" if operation == "cancel_applied" else "deduct"
            ref = {"deduct": "debit", "apply_reservation": "future_apply:apply", "cancel_applied": "future_apply:cancel"}[operation]
            transactions = conn.execute(
                "SELECT action,days,balance_before,balance_after FROM balance_transactions WHERE ref_id=? AND action=?",
                (ref, action),
            ).fetchall()
        assert transactions == [(action, 100 if action == "refund" else -100, 600, public_after[2])]
        if operation == "apply_reservation":
            status, transaction_id = _reservation(path, "apply")
            assert status == "applied" and transaction_id is not None
        elif operation == "cancel_applied":
            assert _reservation(path, "cancel")[0] == "cancelled"


# 每个 UPSERT 均检查插入与冲突更新；两个结转 INSERT 只走缺行分支。
UPSERT_CASES = [
    (operation, existing)
    for operation in ("rollback", "set_abs", "hourly_reset", "refund", "reset", "employee_init", "monthly_quota")
    for existing in (False, True)
] + [("lazy_carryover", False), ("ops_carryover", False)]


@pytest.mark.parametrize("operation,existing", UPSERT_CASES)
def test_nine_insert_upsert_paths_keep_full_annual_rows(ledger, operation, existing):
    path, migrated, database, dingtalk_ops = ledger
    initial = 0 if operation == "employee_init" else 600
    if existing:
        _seed_public(path, migrated, initial)
    if operation in ("lazy_carryover", "ops_carryover"):
        _seed_public(path, migrated, 400, period="2026-10")
    if operation == "hourly_reset":
        with sqlite3.connect(path) as conn:
            conn.execute(
                "INSERT INTO hourly_monthly_resets(period,userid,name,batch_id,status) VALUES (?,?,?,?,?)",
                (PERIOD, USERID, "Public", "reset-batch", "pending"),
            )
    if operation == "rollback":
        now = datetime.now()
        with sqlite3.connect(path) as conn:
            conn.execute(
                "INSERT INTO balance_snapshots "
                "(batch_id,userid,name,balance,balance_x100,has_record,period,version,snapshot_type,created_at,expires_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                ("snapshot", USERID, "Public", 2.5, 250, 1, PERIOD, database.SNAPSHOT_VERSION,
                 "pre_operate", now.isoformat(), (now + timedelta(hours=2)).isoformat()),
            )
    annual_before = _annual_rows(path, migrated)
    expected_initial = initial if existing else 0

    async def run():
        if operation == "rollback":
            result = await database.rollback_snapshot("snapshot", operator="test")
            assert result["ok"] and result["details"][0]["restored_x100"] == 250, result
            return 250
        if operation == "set_abs":
            result = await database.set_leave_balance_abs(USERID, 300, "Public", period=PERIOD)
            assert result["old_x100"] == expected_initial and result["new_x100"] == 300
            return 300
        if operation == "hourly_reset":
            result = await database.apply_hourly_monthly_reset(PERIOD, USERID, 5, "normal")
            assert not result["idempotent"] and result["old_x100"] == expected_initial and result["new_x100"] == 500
            return 500
        if operation == "refund":
            result = await database.refund_leave_balance(USERID, 75, "test", period=PERIOD)
            assert result["ok"] and result["balance"] == expected_initial + 75
            return expected_initial + 75
        if operation == "reset":
            result = await database.reset_leave_balance(USERID, 200, "normal", period=PERIOD)
            assert result["ok"] and result["balance"] == 200
            return 200
        if operation == "employee_init":
            result = await dingtalk_ops.init_employee_balance(USERID, "hourly", 5, "2026-06-05", name="Public")
            assert result == 5
            return 500
        if operation == "monthly_quota":
            result = await dingtalk_ops._apply_monthly_quota(
                {"userid": USERID, "name": "Public"}, 2, PERIOD, "normal", "monthly-batch"
            )
            assert result is True
            with sqlite3.connect(path) as conn:
                logged = conn.execute(
                    "SELECT old_value,new_value FROM quota_logs WHERE batch_id='monthly-batch'"
                ).fetchone()
            assert logged == (expected_initial / 100, (expected_initial + 200) / 100)
            return expected_initial + 200
        if operation == "lazy_carryover":
            result = await database._lazy_carryover(USERID, PERIOD)
            assert result["balance"] == 400
            return 400
        assert operation == "ops_carryover"
        assert await dingtalk_ops.carryover_balance_if_missing(USERID, "Public", period=PERIOD) is True
        return 400

    expected_balance = asyncio.run(run())
    assert _annual_rows(path, migrated) == annual_before
    assert _public_row(path, migrated)[2] == expected_balance


def test_quota_rules_only_read_and_update_public(ledger):
    path, migrated, database, _ = ledger
    with sqlite3.connect(path) as conn:
        columns = "month_type,category,days,updated_at"
        values = "?,?,?,?"
        if migrated:
            columns += ",kind"
            values += ",'public'"
        conn.execute(f"INSERT INTO quota_rules ({columns}) VALUES ({values})",
                     ("normal", "other", 6, "public-before"))
        if migrated:
            conn.execute("INSERT INTO quota_rules (month_type,category,days,updated_at,kind) "
                         "VALUES (?,?,?,?,?)", ("normal", "other", 99, "annual-before", "annual"))
            annual_before = conn.execute("SELECT * FROM quota_rules WHERE kind='annual'").fetchall()

    async def run():
        assert await database.get_rule_days("normal", "other") == 6
        assert (await database.get_quota_rules())["normal"]["other"] == 6
        await database.update_quota_rule("normal", "other", 8)
        assert await database.get_rule_days("normal", "other") == 8
        assert (await database.get_quota_rules())["normal"]["other"] == 8

    asyncio.run(run())
    with sqlite3.connect(path) as conn:
        if migrated:
            assert conn.execute("SELECT * FROM quota_rules WHERE kind='annual'").fetchall() == annual_before
        rows = conn.execute("SELECT days FROM quota_rules WHERE month_type='normal' AND category='other'"
                            + (" AND kind='public'" if migrated else "")).fetchall()
        assert rows == [(8,)]
