"""月底提交下月公休预占测试。"""
import asyncio
from datetime import datetime

import pytest


class FrozenDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        base = cls(2026, 6, 30, 12, 0, 0)
        if tz is not None:
            return base.replace(tzinfo=tz)
        return base


@pytest.fixture(autouse=True)
def freeze_database_calendar(monkeypatch):
    """未来月份预占用例固定在 2026-06-30，避免真实日期跨月后测试变味。"""
    from leaveadmin import database

    monkeypatch.setattr(database, "datetime", FrozenDateTime)


def _next_month_ts_july_1_2026():
    # 服务器本地时间语义下的 2026-07-01 00:00:00，例子同用户给的 1782835200000
    return 1782835200000


async def _seed_employee(db, userid="u001", name="张三", category="six_day", dept_name="财务信息部"):
    await db.execute(
        """
        INSERT INTO employees (userid, name, dept_id, dept_name, job_title, category, current_balance, is_disabled, updated_at)
        VALUES (?, ?, 'd1', ?, '员工', ?, 600, 0, '2026-06-30T00:00:00')
        """,
        (userid, name, dept_name, category),
    )
    from leaveadmin.database import _leave_balance_insert_parts
    kind_column, kind_value, _ = await _leave_balance_insert_parts(db)
    await db.execute(
        f"""
        INSERT INTO leave_balances (userid, name, balance, period, month_type, updated_at, created_at{kind_column})
        VALUES (?, ?, 600, '2026-07', 'normal', '2026-07-01T02:00:00', '2026-07-01T02:00:00'{kind_value})
        """,
        (userid, name),
    )
    await db.commit()


def test_parse_leave_start_date_local_timestamp():
    from leaveadmin import database

    parsed = database.parse_leave_start_date(_next_month_ts_july_1_2026(), now=datetime(2026, 6, 30, 12, 0, 0))
    assert parsed["mode"] == "next"
    assert parsed["date"] == "2026-07-01"
    assert parsed["target_period"] == "2026-07"


def test_parse_leave_start_date_rejects_far_future():
    from leaveadmin import database

    parsed = database.parse_leave_start_date("2026-08-01", now=datetime(2026, 6, 30, 12, 0, 0))
    assert parsed["mode"] == "unsupported"
    assert parsed["target_period"] == "2026-08"


def test_future_check_ok_and_reject(monkeypatch, tmp_path):
    from leaveadmin import database
    from leaveadmin import dingtalk_ops

    db_path = tmp_path / "future_check.db"
    monkeypatch.setattr(database, "DB_PATH", db_path)
    monkeypatch.setattr(dingtalk_ops, "DB_PATH", db_path)

    async def scenario():
        await database.init_db()
        async with database.aiosqlite.connect(db_path) as db:
            await _seed_employee(db, category="six_day")
            # 已预占2天
            await db.execute(
                """
                INSERT INTO future_leave_reservations (userid, name, days, leave_start_date, target_period, ref_id, status, reason, created_at)
                VALUES ('u001', '张三', 200, '2026-07-01', '2026-07', 'ref-old', 'pending', 'old', '2026-06-30')
                """
            )
            await db.commit()

        ok = await dingtalk_ops.check_leave_balance_with_future("u001", 300, leave_start_date=_next_month_ts_july_1_2026())
        assert ok["ok"] is True
        assert ok["mode"] == "future"
        assert ok["limit"] == 600
        assert ok["reserved"] == 200
        assert ok["available"] == 400

        reject = await dingtalk_ops.check_leave_balance_with_future("u001", 500, leave_start_date=_next_month_ts_july_1_2026())
        assert reject["ok"] is False
        assert reject["message"] == "下月公休额度不足"

    asyncio.run(scenario())


def test_future_check_rejects_far_future(monkeypatch, tmp_path):
    from leaveadmin import database
    from leaveadmin import dingtalk_ops

    db_path = tmp_path / "future_far.db"
    monkeypatch.setattr(database, "DB_PATH", db_path)
    monkeypatch.setattr(dingtalk_ops, "DB_PATH", db_path)

    async def scenario():
        await database.init_db()
        async with database.aiosqlite.connect(db_path) as db:
            await _seed_employee(db)
        result = await dingtalk_ops.check_leave_balance_with_future("u001", 100, leave_start_date="2026-08-01")
        assert result["ok"] is False
        assert result["mode"] == "unsupported"

    asyncio.run(scenario())


def test_future_deduct_creates_pending_and_is_idempotent(monkeypatch, tmp_path):
    from leaveadmin import database
    from leaveadmin import dingtalk_ops

    db_path = tmp_path / "future_deduct.db"
    monkeypatch.setattr(database, "DB_PATH", db_path)
    monkeypatch.setattr(dingtalk_ops, "DB_PATH", db_path)

    async def scenario():
        await database.init_db()
        async with database.aiosqlite.connect(db_path) as db:
            await _seed_employee(db, category="six_day")

        first = await dingtalk_ops.deduct_leave_balance_with_future("u001", 300, "下月请假", "ref-001", _next_month_ts_july_1_2026())
        assert first["ok"] is True
        assert first["mode"] == "future"
        assert first["idempotent"] is False

        second = await dingtalk_ops.deduct_leave_balance_with_future("u001", 300, "下月请假", "ref-001", _next_month_ts_july_1_2026())
        assert second["ok"] is True
        assert second["idempotent"] is True

        async with database.aiosqlite.connect(db_path) as db:
            row = await (await db.execute("SELECT COUNT(*), SUM(days) FROM future_leave_reservations WHERE ref_id='ref-001'")).fetchone()
            assert row[0] == 1
            assert row[1] == 300
            bal = await (await db.execute("SELECT balance FROM leave_balances WHERE userid='u001' AND period='2026-06'")).fetchone()
            assert bal is None  # 没扣当前月

    asyncio.run(scenario())


def test_future_refund_pending_cancels(monkeypatch, tmp_path):
    from leaveadmin import database
    from leaveadmin import dingtalk_ops

    db_path = tmp_path / "future_refund.db"
    monkeypatch.setattr(database, "DB_PATH", db_path)
    monkeypatch.setattr(dingtalk_ops, "DB_PATH", db_path)

    async def scenario():
        await database.init_db()
        async with database.aiosqlite.connect(db_path) as db:
            await _seed_employee(db)
        await dingtalk_ops.deduct_leave_balance_with_future("u001", 200, "下月请假", "ref-cancel", _next_month_ts_july_1_2026())

        result = await dingtalk_ops.refund_leave_balance_with_future("u001", 200, "撤销", "ref-cancel")
        assert result["ok"] is True
        assert result["status"] == "cancelled"

        again = await dingtalk_ops.refund_leave_balance_with_future("u001", 200, "撤销", "ref-cancel")
        assert again["ok"] is True
        assert again["idempotent"] is True

    asyncio.run(scenario())


def test_apply_future_reservations_deducts_next_month_once(monkeypatch, tmp_path):
    from leaveadmin import database
    from leaveadmin import dingtalk_ops

    db_path = tmp_path / "future_apply.db"
    monkeypatch.setattr(database, "DB_PATH", db_path)
    monkeypatch.setattr(dingtalk_ops, "DB_PATH", db_path)

    async def scenario():
        await database.init_db()
        async with database.aiosqlite.connect(db_path) as db:
            await _seed_employee(db, category="six_day")
        await dingtalk_ops.deduct_leave_balance_with_future("u001", 200, "下月请假", "ref-apply", _next_month_ts_july_1_2026())

        result = await dingtalk_ops.apply_future_reservations("2026-07")
        assert result["total"] == 1
        assert result["success"] == 1
        assert result["failed"] == 0

        async with database.aiosqlite.connect(db_path) as db:
            bal = await (await db.execute("SELECT balance FROM leave_balances WHERE userid='u001' AND period='2026-07'")).fetchone()
            assert bal[0] == 400
            status = await (await db.execute("SELECT status FROM future_leave_reservations WHERE ref_id='ref-apply'")).fetchone()
            assert status[0] == "applied"

        second = await dingtalk_ops.apply_future_reservations("2026-07")
        assert second["total"] == 0
        async with database.aiosqlite.connect(db_path) as db:
            bal2 = await (await db.execute("SELECT balance FROM leave_balances WHERE userid='u001' AND period='2026-07'")).fetchone()
            assert bal2[0] == 400

        # Whole cancellation must wait for target month and a proven applied debit.
        with pytest.raises(ValueError):
            await database.cancel_future_reservation('ref-apply', userid='u001',
                cancellation_period='2026-07', cancellation_days=200)
        monkeypatch.setattr(database, '_current_period', lambda: '2026-07')
        with pytest.raises(ValueError):
            await database.cancel_future_reservation('ref-apply', userid='u001',
                cancellation_period='2026-07', cancellation_days=100)
        for _ in range(2):
            refunded = await database.cancel_future_reservation('ref-apply', userid='u001',
                cancellation_period='2026-07', cancellation_days=200)
            assert refunded['ok']
        async with database.aiosqlite.connect(db_path) as db:
            balance = await (await db.execute("SELECT balance FROM leave_balances WHERE userid='u001' AND period='2026-07'")).fetchone()
            refunds = await (await db.execute("SELECT COUNT(*) FROM balance_transactions WHERE action='refund' AND ref_id='future_apply:ref-apply'")).fetchone()
            assert balance[0] == 600 and refunds[0] == 1
        runs = await database.get_cron_runs()
        assert any(r['task_type']=='apply_future_reservations' and r['status']=='success' for r in runs)

    asyncio.run(scenario())



def test_special_period_cross_month_refund_uses_current_row_and_is_idempotent(monkeypatch, tmp_path):
    from leaveadmin import database

    db_path = tmp_path / "special_refund.db"
    monkeypatch.setattr(database, "DB_PATH", db_path)

    async def scenario():
        await database.init_db()
        cases = (("u-nov", "2025-11", "2025-12"), ("u-jan", "2026-01", "2026-02"))
        async with database.aiosqlite.connect(db_path) as db:
            for userid, debit_period, current_period in cases:
                await _seed_employee(db, userid=userid, name=userid)
                kind_column, kind_value, _ = await database._leave_balance_insert_parts(db)
                await db.execute(
                    f"INSERT INTO leave_balances (userid,name,balance,period,month_type,updated_at,created_at{kind_column}) "
                    f"VALUES (?,?,400,?,'normal','2025-12-01','2025-12-01'{kind_value})",
                    (userid, userid, current_period),
                )
                await db.execute(
                    "INSERT INTO balance_transactions (userid,name,action,days,balance_before,balance_after,reason,ref_id,created_at) "
                    "VALUES (?,?, 'deduct',-200,600,400,'原公休扣减',?,'" + debit_period + "-15T10:00:00')",
                    (userid, userid, "employee:" + userid),
                )
            await db.commit()

        for userid, debit_period, current_period in cases:
            monkeypatch.setattr(database, "_current_period", lambda period=current_period: period)
            ref_id = "employee:" + userid
            first = await database.refund_leave_balance(
                userid, 200, "特殊期跨月撤销", ref_id, period=debit_period, expected_period=debit_period)
            second = await database.refund_leave_balance(
                userid, 200, "特殊期跨月撤销", ref_id, period=debit_period, expected_period=debit_period)
            assert first["ok"] and first.get("idempotent") is not True
            assert second["ok"] and second["idempotent"] is True
            async with database.aiosqlite.connect(db_path) as db:
                balance = await (await db.execute(
                    "SELECT balance FROM leave_balances WHERE userid=? AND period=?", (userid, current_period)
                )).fetchone()
                refund = await (await db.execute(
                    "SELECT COUNT(*),MIN(balance_before),MAX(balance_after) FROM balance_transactions "
                    "WHERE userid=? AND ref_id=? AND action='refund'", (userid, ref_id)
                )).fetchone()
                assert balance[0] == 600 and refund == (1, 400.0, 600.0)

    asyncio.run(scenario())


async def _seed_applied_reservation(db, database, userid, target_period, current_period, leave_date):
    ref_id = "employee:" + userid
    await _seed_employee(db, userid=userid, name=userid)
    kind_column, kind_value, conflict_target = await database._leave_balance_insert_parts(db)
    for period in {target_period, current_period}:
        await db.execute(
            f"INSERT INTO leave_balances (userid,name,balance,period,month_type,updated_at,created_at{kind_column}) "
            f"VALUES (?,?,400,?,'normal','2026-01-01','2026-01-01'{kind_value}) "
            f"ON CONFLICT({conflict_target}) DO UPDATE SET balance=400",
            (userid, userid, period),
        )
    cursor = await db.execute(
        "INSERT INTO balance_transactions "
        "(userid,name,action,days,balance_before,balance_after,reason,ref_id,created_at) "
        "VALUES (?,?, 'deduct',-200,600,400,'已应用的公休预占',?,?)",
        (userid, userid, "future_apply:" + ref_id, target_period + "-01T00:00:00"),
    )
    await db.execute(
        "INSERT INTO future_leave_reservations "
        "(userid,name,days,leave_start_date,target_period,ref_id,status,created_at,applied_at,applied_transaction_id) "
        "VALUES (?,?,200,?,?,?,'applied',?,?,?)",
        (userid, userid, leave_date, target_period, ref_id, target_period + "-01", target_period + "-01", cursor.lastrowid),
    )
    await db.commit()
    return ref_id


def test_applied_special_reservation_refund_uses_current_month_and_is_idempotent(monkeypatch, tmp_path):
    from leaveadmin import database

    db_path = tmp_path / "applied_special_cancel.db"
    monkeypatch.setattr(database, "DB_PATH", db_path)
    cases = (
        ("u-dec", "2025-11", "2025-12", "2025-11-10"),
        ("u-feb", "2026-01", "2026-02", "2026-01-10"),
    )

    async def scenario():
        await database.init_db()
        async with database.aiosqlite.connect(db_path) as db:
            refs = {case[0]: await _seed_applied_reservation(db, database, *case) for case in cases}

        for userid, target_period, current_period, _ in cases:
            monkeypatch.setattr(database, "_current_period", lambda period=current_period: period)
            args = (refs[userid], "特殊期撤销 applied 公休")
            kwargs = {"userid": userid, "cancellation_period": target_period, "cancellation_days": 200}
            first = await database.cancel_future_reservation(*args, **kwargs)
            second = await database.cancel_future_reservation(*args, **kwargs)
            assert first["ok"] and first.get("idempotent") is not True
            assert second["ok"] and second["idempotent"] is True
            async with database.aiosqlite.connect(db_path) as db:
                current = await (await db.execute(
                    "SELECT balance FROM leave_balances WHERE userid=? AND period=?", (userid, current_period)
                )).fetchone()
                target = await (await db.execute(
                    "SELECT balance FROM leave_balances WHERE userid=? AND period=?", (userid, target_period)
                )).fetchone()
                refunds = await (await db.execute(
                    "SELECT COUNT(*) FROM balance_transactions WHERE userid=? AND action='refund' AND ref_id=?",
                    (userid, "future_apply:" + refs[userid]),
                )).fetchone()
                assert current[0] == 600 and target[0] == 400 and refunds[0] == 1

    asyncio.run(scenario())


def test_applied_reservation_rejects_after_special_period_and_outside_special_window(monkeypatch, tmp_path):
    from leaveadmin import database

    db_path = tmp_path / "applied_closed_cancel.db"
    monkeypatch.setattr(database, "DB_PATH", db_path)
    cases = (
        ("u-mar", "2026-02", "2026-03", "2026-02-10"),
        ("u-jul", "2026-06", "2026-07", "2026-06-10"),
    )

    async def scenario():
        await database.init_db()
        async with database.aiosqlite.connect(db_path) as db:
            refs = {case[0]: await _seed_applied_reservation(db, database, *case) for case in cases}

        for userid, target_period, current_period, _ in cases:
            monkeypatch.setattr(database, "_current_period", lambda period=current_period: period)
            with pytest.raises(ValueError, match="销假月份或原预占金额不符"):
                await database.cancel_future_reservation(
                    refs[userid], userid=userid, cancellation_period=target_period, cancellation_days=200
                )
            async with database.aiosqlite.connect(db_path) as db:
                status = await (await db.execute(
                    "SELECT status FROM future_leave_reservations WHERE ref_id=?", (refs[userid],)
                )).fetchone()
                refunds = await (await db.execute(
                    "SELECT COUNT(*) FROM balance_transactions WHERE userid=? AND action='refund'",
                    (userid,),
                )).fetchone()
                assert status[0] == "applied" and refunds[0] == 0

    asyncio.run(scenario())


def test_special_period_refund_rejects_after_window_closes(monkeypatch, tmp_path):
    from leaveadmin import database

    db_path = tmp_path / "closed_special_refund.db"
    monkeypatch.setattr(database, "DB_PATH", db_path)
    monkeypatch.setattr(database, "_current_period", lambda: "2026-03")

    async def scenario():
        await database.init_db()
        with pytest.raises(ValueError, match="仅允许当月整单公休返还"):
            await database.refund_leave_balance(
                "u001", 200, "跨期撤销", "employee:closed", period="2026-02", expected_period="2026-02")

    asyncio.run(scenario())
