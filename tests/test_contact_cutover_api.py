"""Contact cutover: temporary SQLite for startup only; ASGI/mocks, no network."""
import asyncio
import importlib
import socket
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest


EVENT_PATH = "/api/internal/contacts/user-left"
RETIRED = ("push_dingtalk", "departed_scan")
EVENT = {
    "event_type": "user_leave_org",
    "event_id": "event-test-1",
    "corp_id": "corp-test",
    "userid": "user-test",
    "occurred_at": "2026-11-13T13:00:00+08:00",
}


@pytest.fixture(autouse=True)
def isolated_runtime(monkeypatch, tmp_path):
    def forbidden(*args, **kwargs):
        raise AssertionError("network/subprocess is forbidden in cutover tests")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setenv("LEAVEADMIN_ENV_FILE", str(tmp_path / "missing.env"))
    monkeypatch.setenv("LEAVEADMIN_HOME", str(tmp_path))
    monkeypatch.setenv("LEAVEADMIN_AUTH_PASSWORD", "test-admin-password")
    monkeypatch.setenv("LEAVEADMIN_CONSTANTS", str(Path(__file__).parents[1] / "constants.example.yaml"))
    monkeypatch.delenv("LEAVEADMIN_CONTACT_EVENTS_TOKEN", raising=False)
    monkeypatch.delenv("LEAVEADMIN_CONTACT_EVENTS_CORP_ID", raising=False)


@pytest.fixture
def api_main(monkeypatch):
    from leaveadmin import main

    monkeypatch.setattr(main, "AUTH_PASSWORD", "test-admin-password")
    return main


@pytest.fixture
def scheduler_module(monkeypatch):
    # The standalone scheduler configures line buffering; pytest's capture may not.
    monkeypatch.setattr(sys.stdout, "reconfigure", lambda **kwargs: None, raising=False)
    monkeypatch.setattr(sys.stderr, "reconfigure", lambda **kwargs: None, raising=False)
    return importlib.import_module("leaveadmin.scheduler")


def request(main, method, path, **kwargs):
    async def invoke():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test") as client:
            return await client.request(method, path, **kwargs)

    return asyncio.run(invoke())


def configure_events(monkeypatch):
    monkeypatch.setenv("LEAVEADMIN_CONTACT_EVENTS_TOKEN", "test-event-token")
    monkeypatch.setenv("LEAVEADMIN_CONTACT_EVENTS_CORP_ID", "corp-test")
    return {"Authorization": "Bearer test-event-token"}


def test_startup_disables_retired_tasks_without_deleting_data(monkeypatch, tmp_path):
    from leaveadmin import database

    db_path = tmp_path / "startup.db"
    monkeypatch.setattr(database, "DB_PATH", db_path)
    asyncio.run(database.init_db())
    with sqlite3.connect(db_path) as db:
        assert not db.execute("SELECT 1 FROM scheduled_tasks WHERE task_type IN (?, ?)", RETIRED).fetchall()
        db.executemany(
            "INSERT INTO scheduled_tasks(name, task_type, cron_expr, config, enabled, last_status) VALUES (?, ?, ?, ?, ?, ?)",
            [(kind, kind, "* * * * *", '{"legacy":true}', 1, "success") for kind in RETIRED],
        )
        db.execute("INSERT INTO employees(userid, name) VALUES (?, ?)", ("user-test", "Test"))
        has_kind = any(row[1] == "kind" for row in db.execute("PRAGMA table_info(leave_balances)"))
        kind_column, kind_value = (",kind", ",'public'") if has_kind else ("", "")
        db.execute(f"INSERT INTO leave_balances(userid, balance, period{kind_column}) VALUES (?, ?, ?{kind_value})", ("user-test", 450, "2026-11"))
        tables_before = db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        count_before = db.execute("SELECT count(*) FROM scheduled_tasks").fetchone()[0]
    asyncio.run(database.init_db())
    asyncio.run(database.init_db())
    with sqlite3.connect(db_path) as db:
        retired = db.execute(
            "SELECT task_type, enabled, config, last_status FROM scheduled_tasks WHERE task_type IN (?, ?) ORDER BY task_type", RETIRED
        ).fetchall()
        assert retired == [(kind, 0, '{"legacy":true}', "success") for kind in sorted(RETIRED)]
        assert db.execute("SELECT count(*) FROM scheduled_tasks").fetchone()[0] == count_before
        assert db.execute("SELECT count(*) FROM scheduled_tasks WHERE enabled=1").fetchone()[0] == count_before - 2
        assert db.execute("SELECT userid, balance FROM leave_balances").fetchall() == [("user-test", 450)]
        assert db.execute("SELECT userid FROM employees").fetchall() == [("user-test",)]
        assert db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall() == tables_before


@pytest.mark.parametrize("task_type", RETIRED)
def test_retired_task_create_edit_toggle_and_run_rejected(api_main, monkeypatch, task_type):
    task = {"id": 7, "task_type": task_type, "name": "Legacy", "config": "{}"}
    monkeypatch.setattr(api_main, "get_scheduled_tasks", AsyncMock(return_value=[task]))
    add = AsyncMock()
    update = AsyncMock()
    monkeypatch.setattr(api_main, "add_scheduled_task", add)
    monkeypatch.setattr(api_main, "update_scheduled_task", update)
    headers = {"X-Auth": "test-admin-password"}
    payload = {"name": "Legacy", "task_type": task_type, "cron_expr": "* * * * *", "config": "{}"}
    assert request(api_main, "POST", "/api/tasks", headers=headers, json=payload).status_code == 422
    assert request(api_main, "PUT", "/api/tasks/7", headers=headers, json=payload).status_code == 422
    # Editing cannot disguise the stored retired type as a supported type.
    payload["task_type"] = "sync_contacts"
    assert request(api_main, "PUT", "/api/tasks/7", headers=headers, json=payload).status_code == 422
    assert request(api_main, "POST", "/api/tasks/7/toggle", headers=headers, json={"enabled": True}).status_code == 422
    assert request(api_main, "POST", "/api/tasks/run", headers=headers, json={"task_id": 7}).status_code == 422
    add.assert_not_awaited()
    update.assert_not_awaited()
    assert request(api_main, "POST", "/api/tasks/7/toggle", headers=headers, json={"enabled": False}).status_code == 200
    update.assert_awaited_once_with(7, enabled=False)


@pytest.mark.parametrize("path", ["/api/push-dingtalk", "/api/departed-candidates/scan", "/api/departed-candidates/auto-confirm-toggle"])
def test_obsolete_routes_removed(api_main, path):
    response = request(api_main, "POST", path, headers={"X-Auth": "test-admin-password"}, json={})
    assert response.status_code == 404


def test_historical_candidate_review_kept(api_main, monkeypatch):
    monkeypatch.setattr(api_main, "get_departed_candidates", AsyncMock(return_value=[]))
    confirm = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(api_main, "confirm_departed_candidate", confirm)
    headers = {"X-Auth": "test-admin-password"}
    assert request(api_main, "GET", "/api/departed-candidates", headers=headers).status_code == 200
    assert request(api_main, "POST", "/api/departed-candidates/7/confirm", headers=headers, json={}).status_code == 200
    confirm.assert_awaited_once()


def test_scheduler_ignores_enabled_legacy_rows(scheduler_module, monkeypatch):
    rows = [{"id": i, "task_type": kind} for i, kind in enumerate((*RETIRED, "sync_contacts"), 1)]
    connection = Mock()
    connection.execute.return_value.fetchall.return_value = rows
    monkeypatch.setattr(scheduler_module.sqlite3, "connect", Mock(return_value=connection))
    assert scheduler_module.get_tasks() == [rows[-1]]
    connection.close.assert_called_once()


@pytest.mark.parametrize("task_type", RETIRED)
def test_scheduler_cached_retired_callback_is_noop(scheduler_module, monkeypatch, task_type):
    connect = Mock(side_effect=AssertionError("retired callback must not write database"))
    call = Mock(side_effect=AssertionError("retired callback must not call API"))
    monkeypatch.setattr(scheduler_module.sqlite3, "connect", connect)
    monkeypatch.setattr(scheduler_module, "call_api", call)
    scheduler_module.run_task(7, task_type, "Legacy", "{}")
    connect.assert_not_called()
    call.assert_not_called()


@pytest.mark.parametrize("missing", ["both", "token", "corp"])
def test_event_receiver_disabled_without_complete_config(api_main, monkeypatch, missing):
    headers = configure_events(monkeypatch)
    if missing in ("both", "token"):
        monkeypatch.delenv("LEAVEADMIN_CONTACT_EVENTS_TOKEN")
    if missing in ("both", "corp"):
        monkeypatch.delenv("LEAVEADMIN_CONTACT_EVENTS_CORP_ID")
    response = request(api_main, "POST", EVENT_PATH, headers=headers, json=EVENT)
    assert response.status_code == 503


@pytest.mark.parametrize("headers", [{}, {"X-Auth": "test-admin-password"}, {"Authorization": "Bearer wrong"}, {"Authorization": "Basic test-event-token"}])
def test_event_receiver_requires_independent_bearer_auth(api_main, monkeypatch, headers):
    configure_events(monkeypatch)
    response = request(api_main, "POST", EVENT_PATH, headers=headers, json=EVENT)
    assert response.status_code == 401
    assert "test-event-token" not in response.text
    assert "user-test" not in response.text


@pytest.mark.parametrize("change", [
    {"event_type": 1}, {"event_id": ""}, {"event_id": 1}, {"userid": " user-test"},
    {"userid": None}, {"corp_id": ""}, {"occurred_at": "2026-11-13"},
    {"occurred_at": "2026-11-13T13:00:00"}, {"occurred_at": "2026-02-30T13:00:00Z"},
    {"occurred_at": 1794546000}, {"unexpected": "personal-data"},
    {"occurred_at": "2026-11-13T13:00:00+00:60"},
])
def test_event_dto_is_strict_and_errors_are_redacted(api_main, monkeypatch, change):
    headers = configure_events(monkeypatch)
    response = request(api_main, "POST", EVENT_PATH, headers=headers, json={**EVENT, **change})
    assert response.status_code == 422
    assert "personal-data" not in response.text
    assert "user-test" not in response.text
    assert "test-event-token" not in response.text


@pytest.mark.parametrize("payload", [{}, [], None])
def test_event_missing_fields_or_wrong_body_rejected(api_main, monkeypatch, payload):
    headers = configure_events(monkeypatch)
    assert request(api_main, "POST", EVENT_PATH, headers=headers, json=payload).status_code == 422


def test_event_corp_binding_precedes_database_and_valid_event_is_connected(api_main, monkeypatch):
    from leaveadmin import contact_event_receiver, database

    headers = configure_events(monkeypatch)
    no_database = Mock(side_effect=AssertionError("receiver must authenticate before storage access"))
    monkeypatch.setattr(database.aiosqlite, "connect", no_database)
    apply = AsyncMock(return_value={"accepted": True, "duplicate": False})
    monkeypatch.setattr(contact_event_receiver, "apply_contact_event", apply)
    wrong_corp = request(api_main, "POST", EVENT_PATH, headers=headers, json={**EVENT, "corp_id": "other-corp"})
    assert wrong_corp.status_code == 403
    apply.assert_not_awaited()
    for timestamp in (EVENT["occurred_at"], "2026-11-13T05:00:00Z"):
        response = request(api_main, "POST", EVENT_PATH, headers=headers, json={**EVENT, "occurred_at": timestamp})
        assert response.status_code == 200
        assert response.json() == {"accepted": True, "duplicate": False}
    assert apply.await_count == 2
    no_database.assert_not_called()


def test_only_exact_event_path_bypasses_global_auth(api_main, monkeypatch):
    headers = configure_events(monkeypatch)
    for path in ("/api/tasks", EVENT_PATH + "/", "/api/internal/contacts/other"):
        assert request(api_main, "POST", path, headers=headers, json=EVENT).status_code == 401


def test_ui_exposes_no_retired_tasks_or_scan_controls():
    html = (Path(__file__).parents[1] / "leaveadmin/templates/admin.html").read_text(encoding="utf-8")
    assert 'value="departed_scan"' not in html
    assert 'value="push_dingtalk"' not in html
    assert "scanDepartedCandidates" not in html
    assert "toggleDepartedAuto" not in html
    assert "loadDepartedAutoState" not in html
    assert "'departed_scan':'离职候选扫描'" not in html
    assert "'push_dingtalk':'推送钉钉同步'" not in html
    assert "t.task_type !== 'push_dingtalk' && t.task_type !== 'departed_scan'" in html
    assert "confirmDepartedCandidate" in html


def test_department_metadata_roundtrip_legacy_and_any_match(monkeypatch, tmp_path):
    from leaveadmin import database

    db_path = tmp_path / "departments.db"
    monkeypatch.setattr(database, "DB_PATH", db_path)

    async def scenario():
        await database.init_db()
        with sqlite3.connect(db_path) as db:
            db.execute("INSERT INTO employees(userid, name, dept_id, dept_name) VALUES (?, ?, ?, ?)",
                       ("legacy", "Legacy", "9", "旧部门"))
        await database.upsert_employee({"userid": "multi", "name": "Multi", "dept_id": "2", "dept_name": "门店",
                                       "dept_ids": [2, 3], "dept_names": ["门店", "财务信息部"], "job_title": "员工"})
        emp = await database.get_employee_by_userid("multi")
        assert emp["dept_ids"] == [2, 3]
        assert emp["dept_names"] == ["门店", "财务信息部"]
        assert emp["dept_name"] == "门店"
        legacy = await database.get_employee_by_userid("legacy")
        assert legacy["dept_ids"] == [9] and legacy["dept_names"] == ["旧部门"]
        assert {emp["userid"] for emp in await database.get_all_employees()} == {"multi", "legacy"}
        assert await database.get_depts() == sorted(["门店", "财务信息部", "旧部门"])
        assert [emp["userid"] for emp in await database.get_employees_by_filter(dept="财务信息部", job="员工")] == ["multi"]
        assert await database.get_employees_by_filter(dept="财务", job="员工") == []
        assert await database.set_department_disabled(["财务信息部"]) == 1
        assert (await database.get_employee_by_userid("multi"))["is_disabled"] == 1
        assert (await database.get_employee_by_userid("legacy"))["is_disabled"] == 0
        assert await database.set_department_disabled(["财务信息部"], disabled=False) == 1
        assert (await database.get_employee_by_userid("multi"))["is_disabled"] == 0
        await database.upsert_employee({"userid": "multi", "name": "Multi", "dept_id": "4", "dept_name": "新部门",
                                       "dept_ids": [4], "dept_names": ["新部门"]})
        assert (await database.get_employee_by_userid("multi"))["dept_ids"] == [4]
        assert await database.get_employees_by_filter(dept="财务信息部") == []

    asyncio.run(scenario())
