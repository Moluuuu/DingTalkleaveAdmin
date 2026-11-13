"""多假种迁移期兼容：leave_balances.kind 隔离回归。

本文件只操作 pytest 临时库（tmp_path），不连任何生产/开发数据库。

背景：迁移后 leave_balances 主键为 (userid, period, kind)，年假用 period='YYYY'。
读写隔离测试在临时库模拟复合主键，迁移后全量验收另外执行真实 up.sql。
"""
import asyncio
import datetime as dt
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _add_kind_column(db_path: Path):
    """在临时库上模拟真实复合主键；原表保留，避免删除测试数据。"""
    import sqlite3

    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("ALTER TABLE leave_balances RENAME TO leave_balances_legacy_fixture")
        conn.execute(
            "CREATE TABLE leave_balances ("
            "userid TEXT NOT NULL, name TEXT, balance REAL DEFAULT 0, "
            "period TEXT NOT NULL, month_type TEXT, updated_at TEXT, created_at TEXT, "
            "kind TEXT NOT NULL CHECK (kind IN ('public','annual')), "
            "PRIMARY KEY (userid, period, kind))"
        )
        conn.execute(
            "INSERT INTO leave_balances "
            "(userid,name,balance,period,month_type,updated_at,created_at,kind) "
            "SELECT userid,name,balance,period,month_type,updated_at,created_at,'public' "
            "FROM leave_balances_legacy_fixture"
        )


def test_carryover_does_not_use_annual_balance(monkeypatch, tmp_path):
    """A1: 只有年假行、没有公休行时，结转必须建 0 行，不能把年假余额抄成公休。"""
    from leaveadmin import database as db
    from leaveadmin import dingtalk_ops

    db_path = tmp_path / "a1.db"
    monkeypatch.setattr(db, "DB_PATH", db_path)
    monkeypatch.setattr(dingtalk_ops, "DB_PATH", db_path)

    async def scenario():
        await db.init_db()
        _add_kind_column(db_path)

        async with db.aiosqlite.connect(db_path) as conn:
            # 年假行：period 是年份，字符串序落在公休 12 个月区间内
            await conn.execute(
                "INSERT INTO leave_balances (userid, name, balance, period, month_type, updated_at, created_at, kind) "
                "VALUES (?,?,?,?,?,?,?,?)",
                ("u1", "甲", 9900.0, "2026", None, "2026-01-01T00:00:00", "2026-01-01T00:00:00", "annual"),
            )
            await conn.commit()

        created = await dingtalk_ops.carryover_balance_if_missing("u1", "甲", period="2026-07")
        assert created is True

        async with db.aiosqlite.connect(db_path) as conn:
            cursor = await conn.execute(
                "SELECT kind, balance FROM leave_balances WHERE userid='u1' AND period='2026-07'"
            )
            rows = await cursor.fetchall()
        # 结转只能建立公休 0 余额行，不能抄入年假余额。
        assert len(rows) == 1, rows
        kind, balance = rows[0]
        assert kind in (None, "public"), rows
        assert balance == 0.0, rows

    asyncio.run(scenario())


def test_rollback_keeps_annual_row(monkeypatch, tmp_path):
    """A2: 快照时无公休行，回滚只删公休行，年假行必须完好。"""
    from leaveadmin import database as db

    db_path = tmp_path / "a2.db"
    monkeypatch.setattr(db, "DB_PATH", db_path)


    period = dt.datetime.now().strftime("%Y-%m")
    year = period[:4]
    batch_id = "test-batch-a2"

    async def scenario():
        await db.init_db()
        _add_kind_column(db_path)

        now = dt.datetime.now()
        async with db.aiosqlite.connect(db_path) as conn:
            await conn.execute(
                "INSERT INTO employees (userid, name, current_balance, updated_at) VALUES (?,?,?,?)",
                ("u1", "甲", 0.0, now.isoformat()),
            )
            # 快照记录：当时没有公休行（has_record=0）
            await conn.execute(
                "INSERT INTO balance_snapshots "
                "(batch_id, userid, name, balance, balance_x100, has_record, period, version, "
                " snapshot_type, created_at, expires_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    batch_id, "u1", "甲", 0.0, 0.0, 0, period, db.SNAPSHOT_VERSION,
                    "pre_operate", now.isoformat(), (now + dt.timedelta(hours=12)).isoformat(),
                ),
            )
            # 快照之后新建的公休行（回滚应删除）
            await conn.execute(
                "INSERT INTO leave_balances (userid, name, balance, period, month_type, updated_at, created_at, kind) "
                "VALUES (?,?,?,?,?,?,?,?)",
                ("u1", "甲", 300.0, period, "normal", now.isoformat(), now.isoformat(), "public"),
            )
            # 年假行（回滚不得触碰）
            await conn.execute(
                "INSERT INTO leave_balances (userid, name, balance, period, month_type, updated_at, created_at, kind) "
                "VALUES (?,?,?,?,?,?,?,?)",
                ("u1", "甲", 9900.0, year, None, now.isoformat(), now.isoformat(), "annual"),
            )
            await conn.commit()

        result = await db.rollback_snapshot(batch_id, operator="test")
        assert result["ok"] is True, result

        async with db.aiosqlite.connect(db_path) as conn:
            cursor = await conn.execute(
                "SELECT kind, period, balance FROM leave_balances WHERE userid='u1' ORDER BY kind, period"
            )
            rows = await cursor.fetchall()
        assert rows == [("annual", year, 9900.0)], rows

    asyncio.run(scenario())


def test_snapshot_ignores_annual_row(monkeypatch, tmp_path):
    """A3: 只有年假行时，公休快照必须记录为"无当期行"，不能把年假余额当公休存下。"""
    from leaveadmin import database as db

    db_path = tmp_path / "a3.db"
    monkeypatch.setattr(db, "DB_PATH", db_path)

    period = dt.datetime.now().strftime("%Y-%m")
    year = period[:4]

    async def scenario():
        await db.init_db()
        _add_kind_column(db_path)

        now = dt.datetime.now().isoformat()
        async with db.aiosqlite.connect(db_path) as conn:
            await conn.execute(
                "INSERT INTO employees (userid, name, current_balance, updated_at) VALUES (?,?,?,?)",
                ("u1", "甲", 0.0, now),
            )
            await conn.execute(
                "INSERT INTO leave_balances (userid, name, balance, period, month_type, updated_at, created_at, kind) "
                "VALUES (?,?,?,?,?,?,?,?)",
                ("u1", "甲", 9900.0, year, None, now, now, "annual"),
            )
            await conn.commit()

        total = await db.create_balance_snapshot("snap-a3", userids=["u1"], period=period)
        assert total == 1

        async with db.aiosqlite.connect(db_path) as conn:
            cursor = await conn.execute(
                "SELECT has_record, balance_x100 FROM balance_snapshots WHERE batch_id='snap-a3'"
            )
            rows = await cursor.fetchall()
        assert rows == [(0, 0.0)], rows

    asyncio.run(scenario())


def test_manifest_counts_only_public_rows(tmp_path):
    """A6: 备份清单只统计公休行，年假行不能改变 period 与行数口径。"""
    import sqlite3

    from leaveadmin import dingpan_backup

    db_path = tmp_path / "a6.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE employees (userid TEXT PRIMARY KEY, is_disabled INTEGER DEFAULT 0);
            CREATE TABLE leave_balances (
                userid TEXT, name TEXT, balance REAL, period TEXT, month_type TEXT,
                updated_at TEXT, created_at TEXT, kind TEXT,
                PRIMARY KEY (userid, period, kind)
            );
            CREATE TABLE balance_transactions (id INTEGER PRIMARY KEY AUTOINCREMENT, userid TEXT);
            """
        )
        conn.execute("INSERT INTO employees (userid, is_disabled) VALUES ('u1', 0)")
        conn.executemany(
            "INSERT INTO leave_balances (userid, name, balance, period, kind) VALUES (?,?,?,?,?)",
            [
                ("u1", "甲", 300.0, "2026-11", "public"),
                ("u1", "甲", 9900.0, "2026", "annual"),
                ("u2", "乙", 400.0, "2027", "annual"),
            ],
        )
        conn.commit()
    finally:
        conn.close()

    manifest = dingpan_backup.build_manifest(db_path)
    assert manifest["period"] == "2026-11", manifest
    assert manifest["leave_balance_rows"] == 1, manifest
    assert manifest["employees_active"] == 1, manifest


def test_get_all_leave_balances_filters_kind(monkeypatch, tmp_path):
    """A5: 全员余额查询只返回公休，传年份 period 也不能把年假行当公休返回。"""
    from leaveadmin import database as db

    db_path = tmp_path / "a5.db"
    monkeypatch.setattr(db, "DB_PATH", db_path)

    period = dt.datetime.now().strftime("%Y-%m")
    year = period[:4]

    async def scenario():
        await db.init_db()
        _add_kind_column(db_path)

        now = dt.datetime.now().isoformat()
        async with db.aiosqlite.connect(db_path) as conn:
            await conn.executemany(
                "INSERT INTO leave_balances (userid, name, balance, period, month_type, updated_at, created_at, kind) "
                "VALUES (?,?,?,?,?,?,?,?)",
                [
                    ("u1", "甲", 300.0, period, "normal", now, now, "public"),
                    ("u1", "甲", 9900.0, year, None, now, now, "annual"),
                ],
            )
            await conn.commit()

        public_rows = await db.get_all_leave_balances(period)
        assert [(r["userid"], r["kind"]) for r in public_rows] == [("u1", "public")], public_rows

        annual_as_public = await db.get_all_leave_balances(year)
        assert annual_as_public == [], annual_as_public

    asyncio.run(scenario())
