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
from leaveadmin import database, dingtalk_ops as sync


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
        "job_title": "Operator", "hired_date": "2026-06-01", "is_hourly": 0,
        "is_six_day": 0, "is_me": 0, "category": "other", "default_quota": 4,
        "is_disabled": 0, "disabled_reason": "", **changes,
    }


def gateway_user(userid="test-user", **changes):
    return {
        "userid": userid, "name": "Synthetic", "status": "resigned", "deleted_at": None,
        "hired_date": "2026-06-01", "dept_ids": [11], "title": "Operator", **changes,
    }


@pytest.fixture(params=["legacy", "migrated"])
def runtime(monkeypatch, tmp_path, request):
    def forbidden(*args, **kwargs):
        raise AssertionError("outbound network is forbidden")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "notifications.db")
    monkeypatch.setattr(sync, "DB_PATH", database.DB_PATH)
    monkeypatch.setattr(sync, "_current_period_sync", lambda: "2026-06")
    monkeypatch.setattr(sync, "SPECIAL_MONTHS", {11, 12, 1, 2})
    monkeypatch.setattr(sync.gateway_client, "user", AsyncMock(side_effect=lambda http, userid: gateway_user(userid)))
    monkeypatch.setenv("LEAVEADMIN_CONTACT_EVENTS_TOKEN", "notification-test-token")
    monkeypatch.setenv("LEAVEADMIN_CONTACT_EVENTS_CORP_ID", "test-corp")
    asyncio.run(database.init_db())
    if request.param == "migrated":
        from scripts.multi_kind_migration_runner import UP_SQL, sql_statements
        with sqlite3.connect(database.DB_PATH) as db:
            for statement in sql_statements(UP_SQL.read_text(encoding="utf-8")):
                db.execute(statement)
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


def receipt_counts(event=EVENT):
    with sqlite3.connect(database.DB_PATH) as db:
        return [
            None if value is None else json.loads(value)
            for (value,) in db.execute(
                "SELECT removed_counts FROM contact_event_receipts WHERE corp_id=? AND event_id=? AND userid=?",
                (event["corp_id"], event["event_id"], event["userid"]),
            )
        ]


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


def test_departure_deletes_five_tables_and_preserves_in_flight(runtime, monkeypatch, caplog):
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
    assert receipt_counts() == [dict.fromkeys(TABLES, 1)]
    lookup.assert_not_awaited()
    assert len(caplog.records) == 1
    assert "committed=true" in caplog.text
    assert "leave_balances:1,balance_transactions:1,quota_logs:1,balance_snapshots:1,employees:1" in caplog.text
    assert "test-user" not in caplog.text and "notification-test-token" not in caplog.text


@pytest.mark.parametrize("event_type", ["user_add_org", "user_modify_org"])
def test_personnel_projection_initializes_only_new_employee(runtime, monkeypatch, event_type):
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
    assert employee == ("Test employee", "[10, 20]", "Operator", 7 if event_type == "user_modify_org" else 2)
    assert rows("balance_transactions") == []
    assert rows("quota_logs") == []
    assert len(rows("leave_balances")) == 1
    lookup.assert_awaited_once_with("test-user")


def test_duplicate_is_durable_and_does_not_delete_recreated_employee(runtime):
    seed_departure()
    assert post(runtime).json()["duplicate"] is False
    with sqlite3.connect(database.DB_PATH) as db:
        db.execute("INSERT INTO employees(userid,name) VALUES(?,?)", ("test-user", "Recreated"))
    response = post(runtime)
    assert response.status_code == 200
    assert response.json() == {"accepted": True, "duplicate": True}
    assert len(rows("employees")) == 1
    assert len(rows("contact_event_receipts")) == 1
    assert receipt_counts() == [dict.fromkeys(TABLES, 1)]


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


def test_receipt_failure_rolls_back_all_five_deletes(runtime, caplog):
    seed_departure()
    snapshots = {table: rows(table) for table in (*TABLES, "future_leave_reservations")}
    with sqlite3.connect(database.DB_PATH) as db:
        db.execute("CREATE TABLE contact_event_receipts(corp_id TEXT,event_id TEXT,userid TEXT,payload_sha256 TEXT,event_type TEXT,applied_at TEXT,removed_counts TEXT,PRIMARY KEY(corp_id,event_id,userid))")
        db.execute("CREATE TRIGGER reject_receipt BEFORE INSERT ON contact_event_receipts BEGIN SELECT RAISE(ABORT,'simulated receipt failure'); END")
    response = post(runtime)
    assert response.status_code == 503
    assert response.json() == {"detail": "contact_event_storage_error"}
    assert {table: rows(table) for table in snapshots} == snapshots
    assert rows("contact_event_receipts") == []
    assert receipt_counts() == []
    assert "contact_user_leave_org_deleted" not in caplog.text
    with sqlite3.connect(database.DB_PATH) as db:
        db.execute("DROP TRIGGER reject_receipt")
    assert post(runtime).status_code == 200
    assert receipt_counts() == [dict.fromkeys(TABLES, 1)]
    assert len([record for record in caplog.records if "contact_user_leave_org_deleted" in record.message]) == 1
    assert "leave_balances:1,balance_transactions:1,quota_logs:1,balance_snapshots:1,employees:1" in caplog.text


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
        {"dept_id": 10, "parent_id": 1, "name": "Root", "deleted_at": None},
        {"dept_id": 11, "parent_id": 10, "name": "Team", "deleted_at": None},
        {"dept_id": 99, "parent_id": 1, "name": "Outside", "deleted_at": None},
    ]))
    result = asyncio.run(store.employee_projection("test-user"))
    assert result["dept_id"] == "11"
    assert json.loads(result["dept_ids_json"]) == [99, 11]
    lookup.assert_awaited_once()
    assert lookup.await_args.args[1] == "test-user"
    lookup.return_value = {**user, "dept_ids": [99]}
    assert asyncio.run(store.employee_projection("test-user")) is None


def has_kind():
    with sqlite3.connect(database.DB_PATH) as db:
        return any(row[1] == "kind" for row in db.execute("PRAGMA table_info(leave_balances)"))


def insert_balance(balance, kind="public", period="2026-06"):
    with sqlite3.connect(database.DB_PATH) as db:
        columns, values = (",kind", ",?") if has_kind() else ("", "")
        params = ("test-user", period, balance, kind) if columns else ("test-user", period, balance)
        db.execute(f"INSERT INTO leave_balances(userid,period,balance{columns}) VALUES(?,?,?{values})", params)


def public_rows():
    with sqlite3.connect(database.DB_PATH) as db:
        clause = " AND kind='public'" if has_kind() else ""
        return db.execute("SELECT period,balance FROM leave_balances WHERE userid='test-user'" + clause).fetchall()


@pytest.mark.parametrize("event_type", ["user_add_org", "user_modify_org"])
@pytest.mark.parametrize("period,hired,category,expected", [
    ("2026-06", "2026-06-09", "other", 2),
    ("2026-06", "2026-06-10", "other", 0),
    ("2026-06", "2026-06-20", "hourly", 5),
    ("2026-06", "invalid", "other", None),
    ("2026-11", "2026-11-20", "other", "special"),
])
def test_new_event_strict_initialization_rules(runtime, monkeypatch, event_type, period, hired, category, expected):
    monkeypatch.setattr(sync, "_current_period_sync", lambda: period)
    monkeypatch.setattr(store, "employee_projection", AsyncMock(return_value=projection(hired_date=hired, category=category)))
    if expected == "special":
        expected = asyncio.run(database.get_rule_days("normal", category)) * 3 + 4
    with sqlite3.connect(database.DB_PATH) as db:
        rules = db.execute("SELECT * FROM quota_rules").fetchall()
    if has_kind():
        insert_balance(9200, "annual", period)
    annual_before = [row for row in rows("leave_balances")]
    payload = {**EVENT, "event_type": event_type}
    assert post(runtime, payload).status_code == 200
    assert public_rows() == ([] if expected is None else [(period, expected * 100)])
    if has_kind():
        assert all(row in rows("leave_balances") for row in annual_before)
    assert len(rows("employees")) == 1
    assert post(runtime, payload).json()["duplicate"] is True
    assert post(runtime, {**payload, "event_id": "independent-notice"}).status_code == 200
    assert public_rows() == ([] if expected is None else [(period, expected * 100)])
    with sqlite3.connect(database.DB_PATH) as db:
        assert db.execute("SELECT * FROM quota_rules").fetchall() == rules
        mirror = db.execute("SELECT current_balance FROM employees WHERE userid='test-user'").fetchone()[0]
    assert mirror == (expected or 0)


@pytest.mark.parametrize("existing, balance, hired, dept, expected", [
    (False, None, "", "Team", 0),
    (True, None, "", "Team", 0),
    (True, None, "2026-06-09", "Team", 200),
    (True, 0, "2026-06-09", "Team", 0),
    (True, 700, "", "Team", 700),
    (False, None, "2026-06-09", "骑手部", 9900),
    (True, None, "", "骑手部", 9900),
    (True, 0, "2026-06-09", "骑手部", 0),
    (True, 700, "", "骑手部", 700),
    (False, None, "2026-06-09", "国网超市部", 200),
    (False, None, "", "编外", None),
])
def test_entry_received_date_initializes_only_missing_public(runtime, monkeypatch, existing, balance, hired, dept, expected):
    if existing:
        with sqlite3.connect(database.DB_PATH) as db:
            db.execute("INSERT INTO employees(userid,hired_date,current_balance) VALUES(?,?,?)",
                       ("test-user", "2025-10-01", (balance or 0) / 100))
    if balance is not None:
        insert_balance(balance)
    if has_kind():
        insert_balance(9200, "annual")
    mirror_hired = hired or ("2025-10-01" if existing else "")
    mock_employee = projection(hired_date=mirror_hired, dept_names_json=json.dumps(["Team", dept]))
    monkeypatch.setattr(store, "employee_projection", AsyncMock(return_value=mock_employee))
    payload = {**EVENT, "event_type": "user_add_org", "occurred_at": "2026-06-09T15:00:00Z",
               "foundation_received_at": "2026-06-09T16:00:00Z", "entry_hired_date": hired or None}
    assert post(runtime, payload).json() == {"accepted": True, "duplicate": False}
    assert post(runtime, payload).json() == {"accepted": True, "duplicate": True}
    assert post(runtime, {**payload, "foundation_received_at": "2026-06-09T15:59:59Z"}).status_code == 409
    assert public_rows() == ([] if expected is None else [("2026-06", expected)])
    with sqlite3.connect(database.DB_PATH) as db:
        assert db.execute("SELECT current_balance,hired_date FROM employees").fetchone() == (
            (expected or 0) / 100, hired or ("2025-10-01" if existing else ""),
        )
        if has_kind():
            assert db.execute("SELECT balance FROM leave_balances WHERE kind='annual'").fetchone() == (9200,)


def test_entry_received_date_rejects_naive_and_modify(runtime):
    for kind, stamp in (("user_add_org", "2026-06-09T16:00:00"),
                        ("user_modify_org", "2026-06-09T16:00:00Z")):
        assert post(runtime, {**EVENT, "event_type": kind, "foundation_received_at": stamp}).status_code == 422
    assert rows("employees") == []


@pytest.mark.parametrize("existing", [False, True])
def test_legacy_entry_missing_date_keeps_digest_and_reports_no_initialization(runtime, monkeypatch, caplog, existing):
    import hashlib

    monkeypatch.setattr(store, "employee_projection", AsyncMock(return_value=projection(hired_date="", dept_name="骑手部", dept_names_json='["骑手部"]')))
    if existing:
        with sqlite3.connect(database.DB_PATH) as db:
            db.execute("INSERT INTO employees(userid) VALUES(?)", ("test-user",))
    payload = {**EVENT, "event_type": "user_add_org"}
    expected_digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"),
                                                ensure_ascii=False).encode()).hexdigest()
    assert post(runtime, payload).json() == {"accepted": True, "duplicate": False}
    assert post(runtime, payload).json() == {"accepted": True, "duplicate": True}
    with sqlite3.connect(database.DB_PATH) as db:
        assert db.execute("SELECT payload_sha256 FROM contact_event_receipts").fetchone() == (expected_digest,)
    assert public_rows() == []
    assert "reason=missing_entry_date" in caplog.text
    assert "test-user" not in caplog.text


@pytest.mark.parametrize("balance", [None, 0, 700])
def test_existing_employee_event_never_repairs_or_replaces_quota(runtime, monkeypatch, balance):
    with sqlite3.connect(database.DB_PATH) as db:
        db.execute("INSERT INTO employees(userid,current_balance) VALUES('test-user',7)")
    if balance is not None:
        insert_balance(balance)
    before = rows("leave_balances")
    monkeypatch.setattr(store, "employee_projection", AsyncMock(return_value=projection(dept_name="骑手部", dept_names_json='["骑手部"]')))
    assert post(runtime, {**EVENT, "event_type": "user_modify_org"}).status_code == 200
    assert rows("leave_balances") == before
    with sqlite3.connect(database.DB_PATH) as db:
        assert db.execute("SELECT current_balance FROM employees WHERE userid='test-user'").fetchone()[0] == 7


@pytest.mark.parametrize("failure", ["receipt", "mirror"])
def test_new_projection_quota_and_receipt_roll_back_together(runtime, monkeypatch, failure):
    monkeypatch.setattr(store, "employee_projection", AsyncMock(return_value=projection(dept_name="骑手部", dept_names_json='["骑手部"]')))
    with sqlite3.connect(database.DB_PATH) as db:
        if failure == "receipt":
            db.execute("CREATE TABLE contact_event_receipts(corp_id TEXT,event_id TEXT,userid TEXT,payload_sha256 TEXT,event_type TEXT,applied_at TEXT,PRIMARY KEY(corp_id,event_id,userid))")
            db.execute("CREATE TRIGGER reject_write BEFORE INSERT ON contact_event_receipts BEGIN SELECT RAISE(ABORT,'isolated failure'); END")
        else:
            db.execute("CREATE TRIGGER reject_write BEFORE UPDATE OF current_balance ON employees BEGIN SELECT RAISE(ABORT,'isolated failure'); END")
    payload = {**EVENT, "event_type": "user_add_org",
               "foundation_received_at": "2026-06-09T16:00:00Z", "entry_hired_date": None}
    assert post(runtime, payload).status_code == 503
    assert rows("employees") == rows("leave_balances") == rows("contact_event_receipts") == []


def test_active_departure_is_terminal_and_fresh_event_rechecks_status(runtime, monkeypatch, caplog):
    seed_departure()
    before = {table: rows(table) for table in TABLES}
    authority = {"status": "active"}

    async def lookup_gateway(http, userid):
        sample = gateway_user(status=authority["status"])
        authority["status"] = "resigned"  # Real departure after reading the active sample.
        return sample

    lookup = AsyncMock(side_effect=lookup_gateway)
    monkeypatch.setattr(store.gateway_client, "user", lookup)
    assert post(runtime).status_code == 200
    assert receipt_counts() == [None]
    assert {table: rows(table) for table in TABLES} == before
    assert "stale_not_deleted" in caplog.text and "contact_user_leave_org_deleted " not in caplog.text
    assert post(runtime).json()["duplicate"] is True
    lookup.assert_awaited_once()
    assert post(runtime, {**EVENT, "event_id": "fresh-departure"}).status_code == 200
    assert all(rows(table) == [] for table in TABLES)
    assert len(rows("contact_event_receipts")) == 2


@pytest.mark.parametrize("value", [
    None, {}, gateway_user(userid="another-user"), gateway_user(corp_id="wrong-corp"),
    gateway_user(status="active", deleted_at="2026-06-01T00:00:00Z"),
    gateway_user(deleted_at=True), gateway_user(deleted_at="invalid"),
    gateway_user(status="unknown"), ValueError("gateway_http_404"),
    httpx.ReadTimeout("private-body notification-test-token"), ValueError("private-body notification-test-token"),
])
def test_unknown_departure_is_retryable_without_deletion_or_receipt(runtime, monkeypatch, caplog, value):
    seed_departure()
    before = {table: rows(table) for table in TABLES}
    lookup = AsyncMock(side_effect=value) if isinstance(value, Exception) else AsyncMock(return_value=value)
    monkeypatch.setattr(store.gateway_client, "user", lookup)
    response = post(runtime)
    assert response.status_code == 503 and response.json()["detail"] == "contact_projection_unavailable"
    assert {table: rows(table) for table in TABLES} == before
    assert rows("contact_event_receipts") == []
    assert "contact_departure_retry" in caplog.text
    assert "private-body" not in caplog.text + response.text
    assert "notification-test-token" not in caplog.text + response.text
    monkeypatch.setattr(store.gateway_client, "user", AsyncMock(return_value=gateway_user()))
    assert post(runtime).status_code == 200
    assert all(rows(table) == [] for table in TABLES)


@pytest.mark.parametrize("change", ["update", "rehire", "new"])
def test_departure_lookup_is_unlocked_and_local_race_requires_fresh_lookup(runtime, monkeypatch, caplog, change):
    if change != "new":
        seed_departure()

    async def lookup(http, userid):
        # This independent writer would fail if the network lookup held a write lock.
        with sqlite3.connect(database.DB_PATH, timeout=0) as db:
            db.execute("BEGIN IMMEDIATE")
            if change == "rehire":
                db.execute("DELETE FROM employees WHERE userid=?", (userid,))
            if change in {"rehire", "new"}:
                db.execute("INSERT INTO employees(userid,name,updated_at) VALUES(?,?,'new-marker')", (userid, "Rehired"))
            else:
                db.execute("UPDATE employees SET name='Changed',updated_at='new-marker' WHERE userid=?", (userid,))
        return gateway_user()

    monkeypatch.setattr(store.gateway_client, "user", lookup)
    response = post(runtime)
    assert response.status_code == 503
    assert len(rows("employees")) == 1 and rows("contact_event_receipts") == []
    assert "local_employee_changed" in caplog.text and "committed=true" not in caplog.text
    monkeypatch.setattr(store.gateway_client, "user", AsyncMock(return_value=gateway_user(status="active")))
    assert post(runtime).status_code == 200
    assert len(rows("employees")) == 1
    assert "stale_not_deleted" in caplog.text


def test_old_departure_sample_is_retried_without_success_log(runtime, monkeypatch, caplog):
    from types import SimpleNamespace
    from unittest.mock import Mock
    seed_departure()
    monkeypatch.setattr(store, "time", SimpleNamespace(monotonic=Mock(side_effect=[100, 106])))
    assert post(runtime).status_code == 503
    assert len(rows("employees")) == 1 and rows("contact_event_receipts") == []
    assert "stale_sample" in caplog.text and "committed=true" not in caplog.text



def test_departure_counts_remain_available_without_a_log(runtime, monkeypatch, caplog):
    seed_departure()
    with sqlite3.connect(database.DB_PATH) as db:
        db.execute("DELETE FROM quota_logs WHERE userid=?", (EVENT["userid"],))
    monkeypatch.setattr(store.LOG, "warning", lambda *_args: None)

    assert post(runtime).status_code == 200
    assert not caplog.records
    assert receipt_counts() == [dict.fromkeys(TABLES, 1) | {"quota_logs": 0}]
    assert all(not rows(table) for table in TABLES)


def test_old_receipt_table_blocks_deletion_without_breaking_other_events(runtime, monkeypatch, caplog):
    seed_departure()
    with sqlite3.connect(database.DB_PATH) as db:
        db.execute(
            "CREATE TABLE contact_event_receipts "
            "(corp_id TEXT,event_id TEXT,userid TEXT,payload_sha256 TEXT,event_type TEXT,"
            "applied_at TEXT,PRIMARY KEY(corp_id,event_id,userid))"
        )
    gateway = AsyncMock(return_value=gateway_user(status="active"))
    monkeypatch.setattr(store.gateway_client, "user", gateway)
    monkeypatch.setattr(store, "employee_projection", AsyncMock(return_value=projection()))
    assert post(runtime).status_code == 200
    assert post(runtime, {**EVENT, "event_id": "modify", "event_type": "user_modify_org"}).status_code == 200

    gateway.return_value = gateway_user()
    assert post(runtime).json() == {"accepted": True, "duplicate": True}
    before = {table: rows(table) for table in (*TABLES, "contact_event_receipts")}
    response = post(runtime, {**EVENT, "event_id": "cannot-audit"})
    assert response.status_code == 503
    assert response.json() == {"detail": "contact_projection_unavailable"}
    assert "reason=receipt_audit_unavailable" in caplog.text
    assert {table: rows(table) for table in before} == before
    with sqlite3.connect(database.DB_PATH) as db:
        assert "removed_counts" not in {row[1] for row in db.execute("PRAGMA table_info(contact_event_receipts)")}

def test_empty_departure_records_all_five_zero_counts_only_once(runtime, caplog):
    assert post(runtime).status_code == 200
    assert post(runtime).json()["duplicate"] is True
    assert len(caplog.records) == 1
    assert "leave_balances:0,balance_transactions:0,quota_logs:0,balance_snapshots:0,employees:0" in caplog.text
    assert receipt_counts() == [dict.fromkeys(TABLES, 0)]


def test_real_rehire_initializes_once_but_old_departure_cannot_delete_it(runtime, monkeypatch):
    seed_departure()
    assert post(runtime).status_code == 200
    monkeypatch.setattr(store, "employee_projection", AsyncMock(return_value=projection()))
    rehire = {**EVENT, "event_id": "rehire", "event_type": "user_add_org"}
    assert post(runtime, rehire).status_code == 200
    assert public_rows() == [("2026-06", 200)]
    assert post(runtime, rehire).json()["duplicate"] is True
    assert post(runtime).json()["duplicate"] is True
    assert len(rows("employees")) == 1 and public_rows() == [("2026-06", 200)]


def install_sync(monkeypatch, people):
    monkeypatch.setattr(sync, "ROOT_DEPT_ID", 10)
    monkeypatch.setattr(sync, "SIX_DAY_DEPT_IDS", set())
    monkeypatch.setattr(sync, "MY_USERID", "another-user")
    monkeypatch.setattr(sync, "USER_CATEGORY_OVERRIDES", {})
    monkeypatch.setattr(sync, "HOURLY_KEYWORDS", ["hourly"])
    monkeypatch.setattr(sync.gateway_client, "departments", AsyncMock(return_value=[
        {"dept_id": 10, "parent_id": 1, "name": "Root", "deleted_at": None},
        {"dept_id": 11, "parent_id": 10, "name": "Team", "deleted_at": None},
        {"dept_id": 12, "parent_id": 10, "name": "骑手部", "deleted_at": None},
        {"dept_id": 14, "parent_id": 10, "name": "编外", "deleted_at": None},
        {"dept_id": 20, "parent_id": 1, "name": "Outside", "deleted_at": None},
    ]))
    monkeypatch.setattr(sync.gateway_client, "users", AsyncMock(return_value={"items": people, "next_cursor": None}))


@pytest.mark.parametrize("balance", [None, 0, 900])
def test_sync_repairs_missing_public_only_and_never_changes_existing_rows(runtime, monkeypatch, balance):
    with sqlite3.connect(database.DB_PATH) as db:
        db.execute("INSERT INTO employees(userid,current_balance) VALUES('test-user',7)")
    if balance is not None:
        insert_balance(balance)
    if has_kind():
        insert_balance(9100, "annual")
        insert_balance(9900, "annual", "2026")
    annual_before = rows("leave_balances") if balance is None else []
    existing = rows("leave_balances")
    install_sync(monkeypatch, [gateway_user(status="active")])
    normal = asyncio.run(database.get_rule_days("normal", "other"))
    result = asyncio.run(sync._pull_active_contacts())
    if balance is None:
        assert public_rows() == [("2026-06", normal * 50)]
        assert all(row in rows("leave_balances") for row in annual_before)
        assert result["init_targets"] == 1
    else:
        assert rows("leave_balances") == existing and result["init_targets"] == 0
    before_repeat = rows("leave_balances")
    assert asyncio.run(sync._pull_active_contacts())["init_targets"] == 0
    assert rows("leave_balances") == before_repeat
    with sqlite3.connect(database.DB_PATH) as db:
        assert db.execute("SELECT current_balance FROM employees WHERE userid='test-user'").fetchone()[0] == (normal / 2 if balance is None else 7)


@pytest.mark.parametrize("disabled,reason,dept_ids,should_init", [
    (1, "manual", [11], False), (1, "", [11], False),
    (1, "sync_absent", [11], True), (0, "", [11, 14], False), (0, "", [20], False),
])
def test_sync_checks_merged_disable_and_complete_department_scope(runtime, monkeypatch, disabled, reason, dept_ids, should_init):
    with sqlite3.connect(database.DB_PATH) as db:
        db.execute("INSERT INTO employees(userid,is_disabled,disabled_reason) VALUES(?,?,?)", ("test-user", disabled, reason))
    install_sync(monkeypatch, [gateway_user(status="active", dept_ids=dept_ids)])
    result = asyncio.run(sync._pull_active_contacts())
    assert len(public_rows()) == int(should_init)
    assert result["init_targets"] == int(should_init)


def test_event_bianwai_newcomer_receives_no_quota(runtime, monkeypatch):
    monkeypatch.setattr(store, "employee_projection", AsyncMock(return_value=projection(
        is_disabled=1, disabled_reason="dept:编外", dept_names_json='["Team","编外"]',
    )))
    assert post(runtime, {**EVENT, "event_type": "user_add_org"}).status_code == 200
    assert len(rows("employees")) == 1 and public_rows() == []


def test_concurrent_new_events_and_sync_issue_only_one_balance(runtime, monkeypatch):
    monkeypatch.setattr(store, "employee_projection", AsyncMock(return_value=projection()))
    install_sync(monkeypatch, [gateway_user(status="active")])

    async def concurrent():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=runtime), base_url="http://test") as http:
            return await asyncio.gather(
                *(http.post(PATH, headers=HEADERS, json={**EVENT, "event_id": event_id, "event_type": "user_add_org"}) for event_id in ("first", "second")),
                sync._pull_active_contacts(),
            )
    results = asyncio.run(concurrent())
    assert [response.status_code for response in results[:2]] == [200, 200]
    assert len(public_rows()) == 1 and len(rows("contact_event_receipts")) == 2


def test_sync_mirror_failure_rolls_back_projection_and_quota(runtime, monkeypatch):
    install_sync(monkeypatch, [gateway_user(status="active")])
    with sqlite3.connect(database.DB_PATH) as db:
        db.execute("INSERT INTO employees(userid,name) VALUES('test-user','Original')")
        db.execute("CREATE TRIGGER reject_mirror BEFORE UPDATE OF current_balance ON employees BEGIN SELECT RAISE(ABORT,'isolated failure'); END")
    original = rows("employees")
    result = asyncio.run(sync._pull_active_contacts())
    assert result["init_failed"] == 1
    assert rows("employees") == original and public_rows() == []
    assert result["write_failed"] == 1
    with pytest.raises(RuntimeError, match="contact_sync_write_failed"):
        asyncio.run(sync.sync_contacts())
    assert rows("employees") == original and public_rows() == []


@pytest.mark.parametrize("period,hired,title,depts,expected", [
    ("2026-06", "2026-06-09", "Operator", [11], "half"),
    ("2026-06", "2026-06-10", "Operator", [11], 0),
    ("2026-06", "2026-06-20", "hourly", [11], 5),
    ("2026-11", "2026-11-20", "Operator", [11], "special3"),
    ("2026-12", "2026-11-20", "Operator", [11], "special2"),
    ("2026-11", "2026-11-03", "Operator", [11, 12], "half"),
])
def test_sync_new_employee_reuses_quota_rules(runtime, monkeypatch, period, hired, title, depts, expected):
    monkeypatch.setattr(sync, "_current_period_sync", lambda: period)
    install_sync(monkeypatch, [gateway_user(status="active", hired_date=hired, title=title, dept_ids=depts)])
    if expected == "half":
        expected = asyncio.run(database.get_rule_days(sync._target_month_type(period), "other")) / 2
    elif expected in {"special3", "special2"}:
        normal = asyncio.run(database.get_rule_days("normal", "other"))
        expected = normal * (3 if expected == "special3" else 2) + 4
    result = asyncio.run(sync._pull_active_contacts())
    assert public_rows() == [(period, expected * 100)]
    assert result["new_employees"] == result["init_targets"] == 1
    assert asyncio.run(sync._pull_active_contacts())["init_targets"] == 0


def test_event_deleted_department_is_not_eligible(runtime, monkeypatch):
    install_sync(monkeypatch, [])
    departments = sync.gateway_client.departments.return_value
    departments[1]["deleted_at"] = "2026-06-01T00:00:00Z"
    monkeypatch.setattr(sync.gateway_client, "user", AsyncMock(return_value=gateway_user(status="active")))
    assert post(runtime, {**EVENT, "event_type": "user_add_org"}).status_code == 200
    assert rows("employees") == public_rows() == []
