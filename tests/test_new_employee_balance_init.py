"""新员工入职额度初始化测试"""
import asyncio
import sys
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


# ── init_employee_balance 单元测试 ──

def test_init_hourly_employee_always_full_quota(monkeypatch, tmp_path):
    """小时工无论哪天入职都给满 default_quota 天。"""
    from leaveadmin import dingtalk_ops
    from leaveadmin import database as db

    db_path = tmp_path / "test_hourly.db"
    monkeypatch.setattr(db, "DB_PATH", db_path)
    monkeypatch.setattr(dingtalk_ops, "DB_PATH", db_path)
    monkeypatch.setattr(dingtalk_ops, "_current_period_sync", lambda: "2026-06")

    async def scenario():
        await db.init_db()
        days = await dingtalk_ops.init_employee_balance("u001", "hourly", 5, "2026-06-05T00:00:00Z")
        assert days == 5

        async with db.aiosqlite.connect(db_path) as conn:
            cursor = await conn.execute("SELECT balance FROM leave_balances WHERE userid='u001' AND period='2026-06'")
            row = await cursor.fetchone()
            assert row is not None
            assert row[0] == 500  # 5 × 100

    asyncio.run(scenario())


def test_init_employee_before_10th_gets_half_quota(monkeypatch, tmp_path):
    """10 号前入职的非小时工，给 default_quota / 2。"""
    from leaveadmin import dingtalk_ops
    from leaveadmin import database as db

    db_path = tmp_path / "test_half.db"
    monkeypatch.setattr(db, "DB_PATH", db_path)
    monkeypatch.setattr(dingtalk_ops, "DB_PATH", db_path)
    monkeypatch.setattr(dingtalk_ops, "_current_period_sync", lambda: "2026-06")

    async def scenario():
        await db.init_db()
        days = await dingtalk_ops.init_employee_balance("u002", "other", 4, "2026-06-08T00:00:00Z")
        assert days == 2.0

        async with db.aiosqlite.connect(db_path) as conn:
            cursor = await conn.execute("SELECT balance FROM leave_balances WHERE userid='u002' AND period='2026-06'")
            row = await cursor.fetchone()
            assert row is not None
            assert row[0] == 200  # 2 × 100

    asyncio.run(scenario())


def test_init_employee_on_or_after_10th_gets_zero(monkeypatch, tmp_path):
    """10 号及之后入职的非小时工，不给额度。"""
    from leaveadmin import dingtalk_ops
    from leaveadmin import database as db

    db_path = tmp_path / "test_zero.db"
    monkeypatch.setattr(db, "DB_PATH", db_path)
    monkeypatch.setattr(dingtalk_ops, "DB_PATH", db_path)
    monkeypatch.setattr(dingtalk_ops, "_current_period_sync", lambda: "2026-06")

    async def scenario():
        await db.init_db()
        days = await dingtalk_ops.init_employee_balance("u003", "six_day", 6, "2026-06-10T00:00:00Z")
        assert days == 0.0

        async with db.aiosqlite.connect(db_path) as conn:
            # init_db() builds the legacy schema; its public-only balance table has no kind column.
            kind_sql, kind_params = await db._leave_balance_kind_clause(conn, "public")
            cursor = await conn.execute(
                "SELECT balance FROM leave_balances WHERE userid=? AND period=?" + kind_sql,
                ("u003", "2026-06", *kind_params),
            )
            # 生产只读复核（188 人）：2026-08 起样本有零额度行，2026-07 及以前无行。
            assert await cursor.fetchall() == [(0.0,)]

    asyncio.run(scenario())


def test_init_employee_without_hired_date_gets_zero(monkeypatch, tmp_path):
    """入职日期缺失时安全兜底，不给额度。"""
    from leaveadmin import dingtalk_ops
    from leaveadmin import database as db

    db_path = tmp_path / "test_nodate.db"
    monkeypatch.setattr(db, "DB_PATH", db_path)
    monkeypatch.setattr(dingtalk_ops, "DB_PATH", db_path)
    monkeypatch.setattr(dingtalk_ops, "_current_period_sync", lambda: "2026-06")

    async def scenario():
        await db.init_db()
        days = await dingtalk_ops.init_employee_balance("u004", "other", 4, None)
        assert days == 0.0

        days2 = await dingtalk_ops.init_employee_balance("u005", "other", 4, "")
        assert days2 == 0.0

    asyncio.run(scenario())


# ── fetch_user_detail 单元测试 ──

def test_fetch_user_detail_prioritizes_hired_date(monkeypatch):
    """网关已提供入职日期时使用该日期，而非创建日期。"""
    from leaveadmin import dingtalk_ops

    async def fake_user(client, userid):
        assert userid == "u001"
        return {"userid": userid, "status": "active", "deleted_at": None,
                "hired_date": "2026-06-03", "create_time": "2025-09-22T01:16:03.000Z"}
    monkeypatch.setattr(dingtalk_ops.gateway_client, "user", fake_user)
    assert asyncio.run(dingtalk_ops.fetch_user_detail(None, "u001")) == "2026-06-03"


def test_fetch_user_detail_does_not_use_create_time(monkeypatch):
    """入职日期缺失不能拿账号创建日期替代。"""
    from leaveadmin import dingtalk_ops

    async def fake_user(client, userid):
        return {"userid": userid, "status": "active", "deleted_at": None,
                "hired_date": "", "create_time": "2025-09-22T01:16:03.000Z"}
    monkeypatch.setattr(dingtalk_ops.gateway_client, "user", fake_user)
    assert asyncio.run(dingtalk_ops.fetch_user_detail(None, "u002")) is None


# ── upsert_employee 返回 is_new ──

def test_upsert_employee_returns_is_new(monkeypatch, tmp_path):
    """首次插入返回 (True, userid)，重复返回 (False, userid)。"""
    from leaveadmin import database as db

    db_path = tmp_path / "test_upsert.db"
    monkeypatch.setattr(db, "DB_PATH", db_path)

    async def scenario():
        await db.init_db()
        emp = {"userid": "u001", "name": "新员工", "category": "hourly", "default_quota": 5}

        is_new, uid = await db.upsert_employee(emp)
        assert is_new is True
        assert uid == "u001"

        is_new2, uid2 = await db.upsert_employee(emp)
        assert is_new2 is False
        assert uid2 == "u001"

    asyncio.run(scenario())


def test_upsert_employee_stores_hired_date(monkeypatch, tmp_path):
    """hired_date 写入并持久化。"""
    from leaveadmin import database as db

    db_path = tmp_path / "test_hired.db"
    monkeypatch.setattr(db, "DB_PATH", db_path)

    async def scenario():
        await db.init_db()
        emp = {"userid": "u001", "name": "新员工", "category": "other", "default_quota": 4, "hired_date": "2026-06-03"}

        await db.upsert_employee(emp)
        async with db.aiosqlite.connect(db_path) as conn:
            monkeypatch.setattr(db.aiosqlite, "Row", lambda cursor, row: dict(zip([d[0] for d in cursor.description], row)))
            cursor = await conn.execute("SELECT hired_date FROM employees WHERE userid='u001'")
            row = await cursor.fetchone()
            assert row[0] == "2026-06-03"

    asyncio.run(scenario())
