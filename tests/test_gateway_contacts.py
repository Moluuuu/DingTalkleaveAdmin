"""Gateway-only reads, with all HTTP intercepted and SQLite confined to tmp_path."""
import asyncio
import hashlib
import hmac
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture
def gateway_http(monkeypatch):
    monkeypatch.setenv("GATEWAY_BASE_URL", "http://gateway.invalid")
    monkeypatch.setenv("GATEWAY_CLIENT_ID", "test-client")
    monkeypatch.setenv("GATEWAY_CLIENT_SECRET", "test-secret")
    real_client = httpx.AsyncClient

    def install(handler):
        def checked(request):
            assert request.url.host == "gateway.invalid"
            assert request.method == "GET"
            assert "access_token" not in str(request.url)
            return handler(request)
        transport = httpx.MockTransport(checked)
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: real_client(transport=transport, **kwargs))
    return install


@pytest.mark.parametrize(("failure", "message"), [
    ("transport", "gateway_transport_error"),
    ("http", "gateway_http_503"),
    ("json", "gateway_bad_envelope"),
])
def test_gateway_user_failure_logs_redact_userid(gateway_http, caplog, failure, message):
    from leaveadmin import gateway_client

    userid = "synthetic/user+42@example.test"
    encoded = quote(userid, safe="")
    requested_paths = []

    def handler(request):
        requested_paths.append(request.url.raw_path)
        if failure == "transport":
            raise httpx.ReadTimeout(str(request.url), request=request)
        if failure == "http":
            return httpx.Response(503)
        return httpx.Response(200, content=b"not-json")

    gateway_http(handler)
    caplog.set_level("WARNING", logger=gateway_client.LOG.name)

    async def scenario():
        async with httpx.AsyncClient() as client:
            await gateway_client.user(client, userid)

    with pytest.raises(ValueError, match=f"^{message}$"):
        asyncio.run(scenario())

    assert requested_paths == [("/contacts/users/" + encoded).encode("ascii")]
    assert "path=/contacts/users/{userid}" in caplog.text
    assert userid not in caplog.text
    assert encoded not in caplog.text


def contact(userid="u1", **overrides):
    result = {"userid": userid, "name": "测试员工", "title": "主管", "hired_date": "2026-06-03",
              "status": "active", "dept_ids": [11], "primary_dept_id": None, "deleted_at": None}
    result.update(overrides)
    return result


def departments():
    return [{"dept_id": dept_id, "parent_id": parent_id, "name": name, "path": name, "deleted_at": deleted}
            for dept_id, parent_id, name, deleted in [
                (1, None, "公司", None), (10, 1, "范围", None), (11, 10, "普通部门", None),
                (12, 10, "骑手部", None), (13, 10, "蔬果品类部", None), (14, 10, "编外", None),
                (20, 1, "范围外", None), (21, 20, "六日部门", None), (30, 10, "已删除", "2026-01-01"),
            ]]


def install_contacts(gateway_http, people, pages=None):
    pages = pages or {None: {"items": people, "next_cursor": None}}

    def handler(request):
        if request.url.path == "/contacts/departments":
            return httpx.Response(200, json=departments())
        if request.url.path == "/contacts/users":
            assert request.url.params["limit"] == "200"
            page = pages[request.url.params.get("cursor")]
            return page if isinstance(page, httpx.Response) else httpx.Response(200, json=page)
        for person in people:
            if request.url.path == "/contacts/users/" + person["userid"]:
                return httpx.Response(200, json=person)
        raise AssertionError("unexpected gateway route")
    gateway_http(handler)


def test_gateway_hmac_signs_path_not_query(gateway_http):
    from leaveadmin import gateway_client
    calls = []

    def handler(request):
        message = "\n".join(("GET", request.url.path, request.headers["X-Timestamp"],
                              request.headers["X-Nonce"], hashlib.sha256(b"").hexdigest()))
        signature = hmac.new(b"test-secret", message.encode(), hashlib.sha256).hexdigest()
        assert request.headers["X-Client-Id"] == "test-client"
        assert request.headers["X-Signature"] == signature
        assert request.url.params["cursor"] == "u0"
        calls.append(request)
        return httpx.Response(200, json={"items": [contact()], "next_cursor": None})
    gateway_http(handler)

    async def scenario():
        async with httpx.AsyncClient() as client:
            result = await gateway_client.users(client, "u0")
        assert result["items"][0]["userid"] == "u1"
    asyncio.run(scenario())
    assert len(calls) == 1


def test_departments_filter_root_subtree(gateway_http):
    from leaveadmin import dingtalk_ops
    install_contacts(gateway_http, [])
    result = asyncio.run(dingtalk_ops._get_all_depts(None, 10))
    assert {dept["dept_id"] for dept in result} == {10, 11, 12, 13, 14}


def test_contacts_filter_active_deleted_and_scope(gateway_http, monkeypatch):
    from leaveadmin import dingtalk_ops
    monkeypatch.setattr(dingtalk_ops, "ROOT_DEPT_ID", 10)
    people = [contact(), contact("resigned", status="resigned"),
              contact("deleted", deleted_at="2026-01-01"), contact("outside", dept_ids=[20]),
              contact("deleted-dept", dept_ids=[30]), contact("other-page", dept_ids=[20, 13])]
    install_contacts(gateway_http, people, {
        None: {"items": people[:3], "next_cursor": "resigned"},
        "resigned": {"items": people[3:], "next_cursor": None},
    })
    result = asyncio.run(dingtalk_ops._pull_active_contacts(upsert=False))
    assert result["complete"] is True
    assert result["seen_userids"] == {"u1", "other-page"}
    assert result["dept_user_counts"]["13"] == 1


@pytest.mark.parametrize("second_page, message", [
    (httpx.Response(503), "gateway_http_503"),
    ({"items": [], "next_cursor": "u1"}, "gateway_repeated_cursor"),
    ({"items": []}, "gateway_bad_contacts_page"),
])
def test_incomplete_pagination_never_upserts(gateway_http, monkeypatch, second_page, message):
    from leaveadmin import dingtalk_ops
    monkeypatch.setattr(dingtalk_ops, "ROOT_DEPT_ID", 10)

    async def forbidden(*args, **kwargs):
        raise AssertionError("partial snapshot must not write employees")
    monkeypatch.setattr(dingtalk_ops, "_upsert_contact_projection", forbidden)
    install_contacts(gateway_http, [contact()], {
        None: {"items": [contact()], "next_cursor": "u1"}, "u1": second_page,
    })
    with pytest.raises(ValueError, match=message):
        asyncio.run(dingtalk_ops._pull_active_contacts())


def test_gateway_timeout_is_failure_without_fallback(gateway_http):
    from leaveadmin import dingtalk_ops

    def handler(request):
        raise httpx.ReadTimeout("not a real network call", request=request)
    gateway_http(handler)
    with pytest.raises(ValueError, match="gateway_transport_error"):
        asyncio.run(dingtalk_ops.fetch_user_detail(None, "u1"))


def test_multidepartment_sync_persists_rules_and_display(gateway_http, monkeypatch, tmp_path):
    from leaveadmin import database as db, dingtalk_ops
    path = tmp_path / "contacts.db"
    monkeypatch.setattr(db, "DB_PATH", path)
    monkeypatch.setattr(dingtalk_ops, "DB_PATH", path)
    monkeypatch.setattr(dingtalk_ops, "ROOT_DEPT_ID", 10)
    monkeypatch.setattr(dingtalk_ops, "SIX_DAY_DEPT_IDS", {"21"})
    people = [contact(dept_ids=[11, 21, 12], primary_dept_id=11),
              contact("annual", dept_ids=[11, 13]), contact("external", dept_ids=[11, 14])]
    install_contacts(gateway_http, people)

    async def scenario():
        await db.init_db()
        for person in people + [contact("absent")]:
            await db.upsert_employee({"userid": person["userid"], "name": person["name"]})
        result = await dingtalk_ops._pull_active_contacts()
        assert result["total"] == 3
        emp = await db.get_employee_by_userid("u1")
        assert emp["dept_ids"] == [11, 21, 12]
        assert emp["dept_names"] == ["普通部门", "六日部门", "骑手部"]
        assert emp["dept_name"] == "普通部门"
        assert emp["category"] == "six_day" and emp["is_six_day"] == 1
        assert emp["job_title"] == "主管" and emp["hired_date"] == "2026-06-03"
        assert dingtalk_ops.is_unlimited_balance_employee(emp)
        assert dingtalk_ops.annual_reset_days_for_employee(emp) == 99
        assert dingtalk_ops.is_cron_adjust_excluded(emp)
        annual = await db.get_employee_by_userid("annual")
        assert dingtalk_ops.is_annual_lump_sum_employee(annual)
        assert dingtalk_ops.annual_reset_days_for_employee(annual) == 52
        assert (await db.get_employee_by_userid("external"))["is_disabled"] == 1
        assert (await db.get_employee_by_userid("absent"))["is_disabled"] == 0
        return await db.get_all_employees()
    employees = asyncio.run(scenario())
    assert next(emp for emp in employees if emp["userid"] == "u1")["dept_ids"] == [11, 21, 12]


def test_missing_hired_date_reports_and_does_not_initialize(gateway_http, monkeypatch, tmp_path):
    from leaveadmin import database as db, dingtalk_ops
    path = tmp_path / "missing-date.db"
    monkeypatch.setattr(db, "DB_PATH", path)
    monkeypatch.setattr(dingtalk_ops, "DB_PATH", path)
    monkeypatch.setattr(dingtalk_ops, "ROOT_DEPT_ID", 10)
    person = contact(title="小时工", hired_date=None, create_time="2026-06-03")
    install_contacts(gateway_http, [person])

    async def forbidden(*args, **kwargs):
        raise AssertionError("missing hired_date must not initialize")
    monkeypatch.setattr(dingtalk_ops, "init_employee_balance", forbidden)

    async def scenario():
        await db.init_db()
        result = await dingtalk_ops._pull_active_contacts()
        assert result["init_count"] == 0 and result["init_failed"] == 1
        assert "入职日期缺失" in result["init_failure_details"][0]
        async with db.aiosqlite.connect(path) as connection:
            row = await (await connection.execute("SELECT count(*) FROM leave_balances")).fetchone()
            assert row[0] == 0
    asyncio.run(scenario())


def test_hired_date_uses_shanghai_for_milliseconds():
    from leaveadmin.dingtalk_ops import _normalize_hired_date
    value = int(datetime(2026, 6, 3, tzinfo=timezone(timedelta(hours=8))).timestamp() * 1000)
    assert _normalize_hired_date(value) == "2026-06-03"
    assert _normalize_hired_date(str(value)) == "2026-06-03"
    assert _normalize_hired_date("2026-06-03") == "2026-06-03"
    assert _normalize_hired_date("invalid-date") == ""


def test_approval_keeps_success_result_envelope(gateway_http):
    from leaveadmin.attendance_registration import fetch_approval
    envelope = {"success": True, "result": {"formComponentValues": [{"id": "component", "value": "value"}]}}

    def handler(request):
        assert request.url.path == "/approvals/instance-1"
        return httpx.Response(200, json=envelope)
    gateway_http(handler)
    assert asyncio.run(fetch_approval("instance-1")) == envelope
