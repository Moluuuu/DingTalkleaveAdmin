"""Personnel notifications: ASGI + temporary SQLite, with all outbound network forbidden."""
import asyncio
import json
import socket
import sqlite3
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from leaveadmin import contact_event_receiver as receiver
from leaveadmin import contact_event_store as store
from leaveadmin import database


PATH = receiver.CONTACT_EVENT_PATH
EVENT = {
    "event_type": "user_leave_org", "event_id": "notice-1", "corp_id": "test-corp",
    "userid": "test-user", "occurred_at": "2026-11-13T15:00:00+08:00",
}
HEADERS = {"Authorization": "Bearer notification-test-token"}
TABLES = ("employees", "leave_balances", "balance_transactions", "quota_logs", "balance_snapshots")


def projection(**changes):
    return {
        "userid": "test-user", "name": "Test employee", "dept_id": "10", "dept_name": "Team",
        "dept_ids_json": "[10, 20]", "dept_names_json": '["Team", "Other"]',
        "job_title": "Operator", "hired_date": "2026-10-01", "is_hourly": 0,
        "is_six_day": 0, "is_me": 0, "category": "other", "default_quota": 4,
        "is_disabled": 0, "disabled_reason": "", **changes,
    }


@pytest.fixture
def runtime(monkeypatch, tmp_path):
    def forbidden(*args, **kwargs):
        raise AssertionError("outbound network is forbidden")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "notifications.db")
    monkeypatch.setenv("LEAVEADMIN_CONTACT_EVENTS_TOKEN", "notification-test-token")
    monkeypatch.setenv("LEAVEADMIN_CONTACT_EVENTS_CORP_ID", "test-corp")
    asyncio.run(database.init_db())
    app = FastAPI()
    app.include_router(receiver.router)
    return app


def post(app, payload=None, headers=None):
    async def call():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
            return await http.post(PATH, headers=HEADERS if headers is None else headers, json=EVENT if payload is None else payload)
    return asyncio.run(call())


def rows(table, userid="test-user"):
    with sqlite3.connect(database.DB_PATH) as db:
        return db.execute(f"SELECT * FROM {table} WHERE userid=?", (userid,)).fetchall()


def seed_departure():
    with sqlite3.connect(database.DB_PATH) as db:
        for userid in ("test-user", "other-user"):
            for table in TABLES:
                if table == "leave_balances":
                    has_kind = any(row[1] == "kind" for row in db.execute("PRAGMA table_info(leave_balances)"))
                    kind_column, kind_value = (",kind", ",'public'") if has_kind else ("", "")
                    db.execute(f"INSERT INTO {table} (userid,period{kind_column}) VALUES (?,?{kind_value})", (userid, "2026-11"))
                else:
                    db.execute(f"INSERT INTO {table} (userid) VALUES (?)", (userid,))
        db.execute(
            "INSERT INTO future_leave_reservations(userid,days,leave_start_date,target_period,ref_id) VALUES(?,?,?,?,?)",
            ("test-user", 1, "2026-12-01", "2026-12", "in-flight-request"),
        )


def test_departure_deletes_five_tables_and_preserves_in_flight(runtime, monkeypatch):
    seed_departure()
    pending = rows("future_leave_reservations")
    lookup = AsyncMock(side_effect=AssertionError("departure needs no contact lookup"))
    monkeypatch.setattr(store, "employee_projection", lookup)
    response = post(runtime)
    assert response.status_code == 200
    assert response.json() == {"accepted": True, "duplicate": False}
    for table in TABLES:
        assert rows(table) == []
        assert len(rows(table, "other-user")) == 1
    assert rows("future_leave_reservations") == pending
    lookup.assert_not_awaited()


@pytest.mark.parametrize("event_type", ["user_add_org", "user_modify_org"])
def test_personnel_projection_updates_without_issuing_quota(runtime, monkeypatch, event_type):
    lookup = AsyncMock(return_value=projection())
    monkeypatch.setattr(store, "employee_projection", lookup)
    if event_type == "user_modify_org":
        with sqlite3.connect(database.DB_PATH) as db:
            db.execute("INSERT INTO employees(userid,name,current_balance) VALUES(?,?,?)", ("test-user", "Old", 7))
            has_kind = any(row[1] == "kind" for row in db.execute("PRAGMA table_info(leave_balances)"))
            kind_column, kind_value = (",kind", ",'public'") if has_kind else ("", "")
            db.execute(f"INSERT INTO leave_balances(userid,period,balance{kind_column}) VALUES(?,?,?{kind_value})", ("test-user", "2026-11", 7))
    response = post(runtime, {**EVENT, "event_type": event_type})
    assert response.status_code == 200
    assert response.json() == {"accepted": True, "duplicate": False}
    with sqlite3.connect(database.DB_PATH) as db:
        employee = db.execute("SELECT name,dept_ids_json,job_title,current_balance FROM employees WHERE userid=?", ("test-user",)).fetchone()
    assert employee == ("Test employee", "[10, 20]", "Operator", 7 if event_type == "user_modify_org" else 0)
    assert rows("balance_transactions") == []
    assert rows("quota_logs") == []
    assert len(rows("leave_balances")) == (1 if event_type == "user_modify_org" else 0)
    lookup.assert_awaited_once_with("test-user")


def test_duplicate_is_durable_and_does_not_delete_recreated_employee(runtime):
    assert post(runtime).json()["duplicate"] is False
    with sqlite3.connect(database.DB_PATH) as db:
        db.execute("INSERT INTO employees(userid,name) VALUES(?,?)", ("test-user", "Recreated"))
    response = post(runtime)
    assert response.status_code == 200
    assert response.json() == {"accepted": True, "duplicate": True}
    assert len(rows("employees")) == 1
    assert len(rows("contact_event_receipts")) == 1


def test_duplicate_add_does_not_fetch_details_again(runtime, monkeypatch):
    lookup = AsyncMock(return_value=projection())
    monkeypatch.setattr(store, "employee_projection", lookup)
    payload = {**EVENT, "event_type": "user_add_org"}
    assert post(runtime, payload).json()["duplicate"] is False
    lookup.side_effect = ValueError("contact service unavailable")
    assert post(runtime, payload).json() == {"accepted": True, "duplicate": True}
    lookup.assert_awaited_once()


def test_same_key_different_content_conflicts_before_effects(runtime, monkeypatch):
    assert post(runtime).status_code == 200
    lookup = AsyncMock(side_effect=AssertionError("conflict must be rejected before fetching"))
    monkeypatch.setattr(store, "employee_projection", lookup)
    response = post(runtime, {**EVENT, "event_type": "user_add_org"})
    assert response.status_code == 409
    assert response.json() == {"detail": "contact_event_conflict"}
    assert rows("employees") == []
    assert len(rows("contact_event_receipts")) == 1
    lookup.assert_not_awaited()


def test_concurrent_duplicate_notifications_apply_only_once(runtime):
    seed_departure()

    async def concurrent():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=runtime), base_url="http://test") as http:
            return await asyncio.gather(*(http.post(PATH, headers=HEADERS, json=EVENT) for _ in range(2)))
    responses = asyncio.run(concurrent())
    assert [response.status_code for response in responses] == [200, 200]
    assert sorted(response.json()["duplicate"] for response in responses) == [False, True]
    assert len(rows("contact_event_receipts")) == 1


def test_receipt_failure_rolls_back_all_five_deletes(runtime):
    seed_departure()
    snapshots = {table: rows(table) for table in (*TABLES, "future_leave_reservations")}
    with sqlite3.connect(database.DB_PATH) as db:
        db.execute("CREATE TABLE contact_event_receipts(corp_id TEXT,event_id TEXT,userid TEXT,payload_sha256 TEXT,event_type TEXT,applied_at TEXT,PRIMARY KEY(corp_id,event_id,userid))")
        db.execute("CREATE TRIGGER reject_receipt BEFORE INSERT ON contact_event_receipts BEGIN SELECT RAISE(ABORT,'simulated receipt failure'); END")
    response = post(runtime)
    assert response.status_code == 503
    assert response.json() == {"detail": "contact_event_storage_error"}
    assert {table: rows(table) for table in snapshots} == snapshots
    assert rows("contact_event_receipts") == []


def test_detail_failure_does_not_acknowledge_or_modify(runtime, monkeypatch):
    monkeypatch.setattr(store, "employee_projection", AsyncMock(side_effect=ValueError("upstream personal body must not leak")))
    response = post(runtime, {**EVENT, "event_type": "user_modify_org"})
    assert response.status_code == 503
    assert response.json() == {"detail": "contact_projection_unavailable"}
    assert rows("contact_event_receipts") == []
    assert rows("employees") == []


@pytest.mark.parametrize("event_type,detail", [("unknown", "unsupported_event_type"), ("org_dept_modify", "department_events_not_subscribed")])
def test_unsupported_events_are_explicitly_rejected(runtime, event_type, detail):
    response = post(runtime, {**EVENT, "event_type": event_type})
    assert response.status_code == 400
    assert response.json() == {"detail": detail}


def test_extra_fields_are_rejected_without_echoing_personal_data(runtime):
    response = post(runtime, {**EVENT, "name": "personal-body"})
    assert response.status_code == 422
    assert "personal-body" not in response.text


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong-token"}])
def test_authentication_failure(runtime, headers):
    assert post(runtime, headers=headers).status_code == 401


def test_wrong_corp_is_rejected(runtime):
    assert post(runtime, {**EVENT, "corp_id": "other-corp"}).status_code == 403


def test_outside_scope_newcomer_is_acknowledged_without_creation(runtime, monkeypatch):
    monkeypatch.setattr(store, "employee_projection", AsyncMock(return_value=None))
    response = post(runtime, {**EVENT, "event_type": "user_add_org"})
    assert response.status_code == 200
    assert rows("employees") == []
    assert len(rows("contact_event_receipts")) == 1


def test_leaving_scope_never_deletes_or_disables_and_return_clears_absence(runtime, monkeypatch):
    seed_departure()
    before = {table: rows(table) for table in (*TABLES[1:], "future_leave_reservations")}
    monkeypatch.setattr(store, "employee_projection", AsyncMock(return_value=None))
    assert post(runtime, {**EVENT, "event_type": "user_modify_org"}).status_code == 200
    with sqlite3.connect(database.DB_PATH) as db:
        assert db.execute("SELECT is_disabled,disabled_reason FROM employees WHERE userid=?", ("test-user",)).fetchone() == (0, "sync_absent")
    assert {table: rows(table) for table in before} == before
    monkeypatch.setattr(store, "employee_projection", AsyncMock(return_value=projection()))
    assert post(runtime, {**EVENT, "event_id": "return-to-scope", "event_type": "user_modify_org"}).status_code == 200
    with sqlite3.connect(database.DB_PATH) as db:
        assert db.execute("SELECT is_disabled,disabled_reason FROM employees WHERE userid=?", ("test-user",)).fetchone() == (0, "")


def test_scope_change_preserves_manual_disable(runtime, monkeypatch):
    with sqlite3.connect(database.DB_PATH) as db:
        db.execute("INSERT INTO employees(userid,is_disabled,disabled_reason) VALUES(?,?,?)", ("test-user", 1, "manual"))
    for event_id, detail in (("outside", None), ("inside", projection())):
        monkeypatch.setattr(store, "employee_projection", AsyncMock(return_value=detail))
        assert post(runtime, {**EVENT, "event_id": event_id, "event_type": "user_modify_org"}).status_code == 200
    with sqlite3.connect(database.DB_PATH) as db:
        assert db.execute("SELECT is_disabled,disabled_reason FROM employees WHERE userid=?", ("test-user",)).fetchone() == (1, "manual")


def test_scope_uses_full_gateway_detail_and_retains_all_departments(runtime, monkeypatch):
    from leaveadmin import dingtalk_ops as sync

    monkeypatch.setattr(sync, "ROOT_DEPT_ID", 10)
    monkeypatch.setattr(sync, "SIX_DAY_DEPT_IDS", set())
    monkeypatch.setattr(sync, "MY_USERID", "another-user")
    monkeypatch.setattr(sync, "USER_CATEGORY_OVERRIDES", {})
    monkeypatch.setattr(sync, "HOURLY_KEYWORDS", ["hourly"])
    user = {"userid": "test-user", "name": "Test", "status": "active", "deleted_at": None, "hired_date": None, "dept_ids": [99, 11], "title": "Operator"}
    lookup = AsyncMock(return_value=user)
    monkeypatch.setattr(store.gateway_client, "user", lookup)
    monkeypatch.setattr(store.gateway_client, "departments", AsyncMock(return_value=[
        {"dept_id": 10, "parent_id": 1, "name": "Root"},
        {"dept_id": 11, "parent_id": 10, "name": "Team"},
        {"dept_id": 99, "parent_id": 1, "name": "Outside"},
    ]))
    result = asyncio.run(store.employee_projection("test-user"))
    assert result["dept_id"] == "11"
    assert json.loads(result["dept_ids_json"]) == [99, 11]
    lookup.assert_awaited_once()
    assert lookup.await_args.args[1] == "test-user"
    lookup.return_value = {**user, "dept_ids": [99]}
    assert asyncio.run(store.employee_projection("test-user")) is None
