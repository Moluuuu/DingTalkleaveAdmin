import asyncio
import sqlite3
from pathlib import Path


def test_departed_candidate_requires_confirmation_before_disabling(tmp_path, monkeypatch):
    from leaveadmin import database

    db_path = tmp_path / "admin.db"
    monkeypatch.setattr(database, "DB_PATH", db_path)

    async def scenario():
        await database.init_db()
        async with database.aiosqlite.connect(database.DB_PATH) as db:
            await db.execute(
                """
                INSERT INTO employees (userid, name, dept_id, dept_name, job_title, category, is_disabled, disabled_reason, updated_at)
                VALUES
                ('u_seen', '仍在职', 'd1', '门店', '员工', 'other', 0, '', '2026-06-29T00:00:00'),
                ('u_missing', '待确认离职', 'd2', '财务信息部', '会计', 'six_day', 0, '', '2026-06-29T00:00:00'),
                ('u_disabled', '已屏蔽', 'd3', '编外', '', 'other', 1, 'manual', '2026-06-29T00:00:00')
                """
            )
            await db.commit()

        result = await database.create_departed_candidates(
            active_userids={"u_seen"},
            source_run_id="run-001",
            reason="通讯录缺席候选",
        )
        assert result["created"] == 1
        assert result["updated"] == 0

        async with database.aiosqlite.connect(database.DB_PATH) as db:
            db.row_factory = database.aiosqlite.Row
            emp = await (await db.execute("SELECT is_disabled, disabled_reason FROM employees WHERE userid='u_missing'")).fetchone()
            assert dict(emp) == {"is_disabled": 0, "disabled_reason": ""}

        candidates = await database.get_departed_candidates(status="pending")
        assert len(candidates) == 1
        assert candidates[0]["userid"] == "u_missing"
        assert candidates[0]["dept_name"] == "财务信息部"

        confirm = await database.confirm_departed_candidate(
            candidates[0]["id"],
            operator="moluu",
            note="人工确认离职",
        )
        assert confirm["ok"] is True

        async with database.aiosqlite.connect(database.DB_PATH) as db:
            db.row_factory = database.aiosqlite.Row
            emp = await (await db.execute("SELECT is_disabled, disabled_reason FROM employees WHERE userid='u_missing'")).fetchone()
            assert dict(emp) == {"is_disabled": 1, "disabled_reason": "sync_absent"}
            audit = await (await db.execute("SELECT action, operator, note, before_status, after_status FROM departed_candidate_audit WHERE userid='u_missing'")).fetchone()
            assert dict(audit) == {
                "action": "confirm",
                "operator": "moluu",
                "note": "人工确认离职",
                "before_status": "pending",
                "after_status": "confirmed",
            }

    asyncio.run(scenario())


def test_sync_contacts_only_upserts_and_never_auto_disables(monkeypatch, tmp_path):
    import httpx
    from leaveadmin import database, dingtalk_ops

    monkeypatch.setattr(database, "DB_PATH", tmp_path / "sync.db")
    monkeypatch.setattr(dingtalk_ops, "DB_PATH", database.DB_PATH)
    asyncio.run(database.init_db())
    real_upsert = dingtalk_ops._upsert_contact_projection

    assert not hasattr(dingtalk_ops, "scan_departed_candidates")

    calls = {"upsert": [], "set_department_disabled": [], "get": []}
    departments = [
        {"dept_id": 1, "parent_id": 0, "name": "根部门", "deleted_at": None},
        {"dept_id": 2, "parent_id": 1, "name": "门店", "deleted_at": None},
        {"dept_id": 3, "parent_id": 1, "name": "财务信息部", "deleted_at": None},
    ]

    def handler(request):
        assert request.method == "GET"
        assert request.url.host == "gateway.invalid"
        calls["get"].append(request.url.path)
        if request.url.path == "/contacts/departments":
            return httpx.Response(200, json=departments)
        assert request.url.path == "/contacts/users"
        return httpx.Response(200, json={"items": [{
            "userid": "u_seen", "name": "仍在职", "title": "员工",
            "status": "active", "deleted_at": None, "hired_date": "2026-06-03", "dept_ids": [2, 3],
        }], "next_cursor": None})

    real_client = httpx.AsyncClient

    def mock_client(**kwargs):
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    async def fake_upsert(db, emp):
        calls["upsert"].append(emp)
        return await real_upsert(db, emp)

    async def fake_get_rule_days(month_type, category):
        return 4

    async def fake_set_department_disabled(depts, disabled=True, reason="dept_rule"):
        calls["set_department_disabled"].append((depts, disabled, reason))
        return 0

    monkeypatch.setenv("GATEWAY_BASE_URL", "http://gateway.invalid")
    monkeypatch.setenv("GATEWAY_CLIENT_ID", "test-client")
    monkeypatch.setenv("GATEWAY_CLIENT_SECRET", "test-secret")
    monkeypatch.setattr(dingtalk_ops, "ROOT_DEPT_ID", 1)
    monkeypatch.setattr(dingtalk_ops.httpx, "AsyncClient", mock_client)
    monkeypatch.setattr(dingtalk_ops, "_upsert_contact_projection", fake_upsert)
    monkeypatch.setattr(dingtalk_ops, "get_rule_days", fake_get_rule_days)
    monkeypatch.setattr(dingtalk_ops, "set_department_disabled", fake_set_department_disabled)

    total = asyncio.run(dingtalk_ops.sync_contacts())
    assert total == 1
    assert calls["get"] == ["/contacts/departments", "/contacts/users"]
    assert [emp["userid"] for emp in calls["upsert"]] == ["u_seen"]
    assert calls["upsert"][0]["dept_ids"] == [2, 3]
    assert calls["upsert"][0]["dept_names"] == ["门店", "财务信息部"]
