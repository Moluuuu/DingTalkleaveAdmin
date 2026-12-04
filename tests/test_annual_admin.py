"""Annual admin ASGI integration: synthetic workbooks and temporary SQLite only."""
from datetime import datetime, timezone
import io
import socket
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook

from test_multi_kind_write_isolation import USERID, _create_schema


PREFIX = "/api/admin/annual"
AUTH = {"X-Auth": "synthetic-admin"}
YEAR = {"year": "2026"}


def workbook(*rows):
    book = Workbook()
    book.active.append(["userid", "余额(天)"])
    for row in rows:
        book.active.append(row)
    output = io.BytesIO()
    book.save(output)
    return output.getvalue()


@pytest.fixture
def admin(monkeypatch, tmp_path):
    def no_network(*args, **kwargs):
        raise AssertionError("network is not allowed in annual tests")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setenv("LEAVEADMIN_HOME", str(tmp_path))
    monkeypatch.setenv("LEAVEADMIN_ENV_FILE", str(tmp_path / "missing.env"))
    monkeypatch.setenv("LEAVEADMIN_AUTH_PASSWORD", AUTH["X-Auth"])
    monkeypatch.setenv("LEAVEADMIN_ANNUAL_PREVIEW_SECRET", "synthetic-isolated-signing-material-not-admin-password")
    monkeypatch.setenv("LEAVEADMIN_CONSTANTS", str(Path(__file__).parents[1] / "constants.example.yaml"))
    from leaveadmin import annual_round2, database, main

    current_period = annual_round2.current_period
    fixed_now = datetime(2026, 11, 30, tzinfo=timezone.utc)
    monkeypatch.setattr(annual_round2, "current_period", lambda now=None: current_period(now or fixed_now))

    monkeypatch.setattr(main, "AUTH_PASSWORD", AUTH["X-Auth"])
    path = tmp_path / "annual.db"
    _create_schema(path, True)
    monkeypatch.setattr(database, "DB_PATH", path)
    with sqlite3.connect(path) as db:
        db.execute("DELETE FROM leave_balances WHERE userid=?", (USERID,))
        db.execute("DELETE FROM employees WHERE userid=?", (USERID,))
        db.executemany("INSERT INTO employees(userid,name,current_balance) VALUES(?,?,?)", [
            ("001", "New", 7), ("002", "Existing", 8), ("003", "Omitted", 9), ("004", "Untouched", 10),
        ])
        db.executemany("INSERT INTO leave_balances(userid,name,balance,period,kind) VALUES(?,?,?,?,?)", [
            ("001", "New", 700, "2026", "public"), ("002", "Existing", 600, "2026", "annual"),
            ("003", "Omitted", 900, "2026", "annual"), ("003", "Omitted", 1100, "2027", "annual"),
        ])
    # Deliberately do not invoke application lifespan or unrelated cron hooks.
    return TestClient(main.app, raise_server_exceptions=False), path


def read_rows(path, sql):
    with sqlite3.connect(path) as db:
        return db.execute(sql).fetchall()


def ledger(path):
    return read_rows(path, "SELECT userid,period,kind,balance FROM leave_balances ORDER BY userid,period,kind")


def preview(client, data):
    response = client.post(PREFIX + "/preview", params=YEAR, content=data, headers=AUTH)
    assert response.status_code == 200, response.text
    return response.json()


def commit(client, data, token, *, force=False, year="2026"):
    headers = {**AUTH, "X-Annual-Preview": token}
    if force:
        headers["X-Annual-Continue"] = "true"
    return client.post(PREFIX + "/commit", params={"year": year}, content=data, headers=headers)


def test_routes_auth_and_template(admin):
    client, _ = admin
    public = client.get("/")
    annual = client.get("/annual")
    assert (public.status_code, annual.status_code) == (200, 200)
    assert '<h1><button type="button" aria-expanded="false" aria-controls="leaveLinks">公休余额管理' in public.text
    assert '<h1><button type="button" aria-expanded="false" aria-controls="leaveLinks">年假余额管理' in annual.text
    assert '<a href="/annual">年假余额管理</a>' in public.text
    assert '<a href="/">公休余额管理</a>' in annual.text
    assert 'id="leaveKind"' not in public.text and 'id="leaveKind"' not in annual.text
    assert 'id="departedTab"' not in public.text
    assert all('<a href="/admin/holiday">节假日调休管理</a>' in page.text for page in (public, annual))
    for label in ("人员管理", "操作日志", "备份记录"):
        assert label in annual.text
    for label in ("离职候选", "额度规则", "定时任务"):
        assert label not in annual.text
    for route in ("people", "logs", "snapshots", "template"):
        assert client.get(f"{PREFIX}/{route}", params=YEAR).status_code in (401, 403)
    payload = workbook(("001", 1))
    for route in ("preview", "commit"):
        assert client.post(f"{PREFIX}/{route}", params=YEAR, content=payload).status_code in (401, 403)
    template = client.get(PREFIX + "/template", headers=AUTH)
    assert template.status_code == 200
    book = load_workbook(io.BytesIO(template.content))
    try:
        sheet = book.active
        assert len(book.worksheets) == 1
        assert list(sheet.values) == [("userid", "余额(天)")]
        assert sheet.freeze_panes == "A2"
        assert sheet["A1"].font.bold
        assert sheet["A1"].comment and sheet["B1"].comment
        assert sheet.column_dimensions["A"].number_format == "@"
        sheet.append(("001", 1.25))
        filled = io.BytesIO()
        book.save(filled)
    finally:
        book.close()
    plan = preview(client, filled.getvalue())
    assert [(row["userid"], row["after_units"]) for row in plan["inserts"]] == [("001", 125)]


def test_preview_cancel_continue_retry_and_isolation(admin):
    client, path = admin
    data = workbook(("001", 1.23), ("002", 4), ("missing", 1))
    before = ledger(path)
    plan = preview(client, data)
    token = plan["preview_token"]
    assert [(r["row"], r["userid"]) for r in plan["unmatched"]] == [(4, "missing")]
    assert [[r["userid"] for r in plan[key]] for key in ("inserts", "updates", "clears")] == [["001"], ["002"], ["003"]]
    assert ledger(path) == before  # cancel is discarding a read-only preview
    assert read_rows(path, "SELECT * FROM quota_logs") == []
    assert read_rows(path, "SELECT * FROM balance_snapshots") == []
    assert commit(client, data, token).status_code in (409, 422)
    assert ledger(path) == before
    result = commit(client, data, token, force=True)
    assert result.status_code == 200, result.text
    batch = result.json()["batch_id"]
    assert ledger(path) == [
        ("001", "2026", "annual", 123), ("001", "2026", "public", 700),
        ("002", "2026", "annual", 400), ("003", "2026", "annual", 0),
        ("003", "2027", "annual", 1100),
    ]
    assert read_rows(path, "SELECT current_balance FROM employees WHERE userid BETWEEN '001' AND '004' ORDER BY userid") == [(7,), (8,), (9,), (10,)]
    logs = read_rows(path, "SELECT * FROM quota_logs")
    snapshots = read_rows(path, "SELECT * FROM balance_snapshots")
    assert logs and snapshots == []  # the annual before-image lives in its batch receipt
    duplicate = commit(client, data, token, force=True)
    assert duplicate.status_code == 200
    assert duplicate.json() == {**result.json(), "duplicate": True}
    assert read_rows(path, "SELECT * FROM quota_logs") == logs
    assert read_rows(path, "SELECT * FROM balance_snapshots") == snapshots
    for route in ("people", "logs", "snapshots"):
        view = client.get(f"{PREFIX}/{route}", params=YEAR, headers=AUTH)
        assert view.status_code == 200 and view.json()["rows"]
    backup = client.get(PREFIX + "/snapshots", params=YEAR, headers=AUTH).json()["rows"][0]
    assert backup["batch_id"] == batch
    assert {r["userid"] for r in backup["before"]} == {"002", "003"}
    assert backup["absent_userids"] == ["001"]
    public_logs = client.get("/api/quota-logs", headers=AUTH)
    assert public_logs.status_code == 200 and batch not in public_logs.text


@pytest.mark.parametrize("rows", [(), ((1, 2),), (("001", 1.234),), (("001", -1),), (("001", 1), ("001", 2))])
def test_bad_workbooks_cannot_commit(admin, rows):
    client, path = admin
    before = ledger(path)
    response = client.post(PREFIX + "/preview", params=YEAR, content=workbook(*rows), headers=AUTH)
    assert response.status_code in (400, 422), response.text
    assert ledger(path) == before


def test_preview_ignores_unrelated_year_and_public_changes(admin):
    client, path = admin
    data = workbook(("001", 2))
    token = preview(client, data)["preview_token"]
    status_url = PREFIX + "/commit-status"
    headers = {**AUTH, "X-Annual-Preview": token}
    assert client.get(status_url, params=YEAR, headers=headers).json() == {"state": "not_confirmed"}
    with sqlite3.connect(path) as db:
        db.execute("UPDATE leave_balances SET balance=1200 WHERE userid='003' AND period='2027' AND kind='annual'")
        db.execute("UPDATE leave_balances SET balance=800 WHERE userid='001' AND period='2026' AND kind='public'")
        db.execute("UPDATE employees SET current_balance=8 WHERE userid='001'")
    result = commit(client, data, token)
    assert result.status_code == 200, result.text
    status = client.get(status_url, params=YEAR, headers=headers)
    assert status.status_code == 200
    assert status.json()["state"] == "committed"
    assert status.json()["batch_id"] == result.json()["batch_id"]
    assert ("003", "2027", "annual", 1200) in ledger(path)


def test_annual_preview_fails_closed_without_independent_secret(admin, monkeypatch):
    client, path = admin
    monkeypatch.delenv("LEAVEADMIN_ANNUAL_PREVIEW_SECRET")
    response = client.post(PREFIX + "/preview", params=YEAR, content=workbook(("001", 1)), headers=AUTH)
    assert response.status_code == 503
    assert client.get(PREFIX + "/people", params=YEAR, headers=AUTH).status_code == 200
    assert not read_rows(path, "SELECT * FROM quota_logs")


def test_stale_preview_binds_year_content_and_ledger(admin):
    client, path = admin
    data = workbook(("001", 2))
    token = preview(client, data)["preview_token"]
    assert commit(client, data, token, year="2027").status_code in (400, 409, 422)
    assert commit(client, workbook(("001", 3)), token).status_code in (400, 409, 422)
    with sqlite3.connect(path) as db:
        db.execute("UPDATE leave_balances SET balance=1000 WHERE userid='003' AND period='2026' AND kind='annual'")
    before = ledger(path)
    assert commit(client, data, token).status_code == 409
    assert ledger(path) == before
    assert not read_rows(path, "SELECT * FROM quota_logs")


def test_zero_match_requires_explicit_continuation(admin):
    client, path = admin
    data = workbook(("missing", 1))
    plan = preview(client, data)
    assert not plan["inserts"] and not plan["updates"]
    assert {r["userid"] for r in plan["clears"]} >= {"002", "003"}
    assert commit(client, data, plan["preview_token"]).status_code in (409, 422)
    assert commit(client, data, plan["preview_token"], force=True).status_code == 200
    assert ("002", "2026", "annual", 0) in ledger(path)
    assert ("003", "2026", "annual", 0) in ledger(path)


def test_public_snapshot_endpoints_isolate_kinds(admin):
    from leaveadmin import database
    import asyncio

    _, path = admin
    with sqlite3.connect(path) as db:
        db.executemany(
            "INSERT INTO balance_snapshots(batch_id,userid,name,period,kind,created_at,expires_at) "
            "VALUES (?,?,?,?,?,'2020-01-01',?)",
            [("mixed", "001", "Public", "2026-06", "public", "2099-01-01"),
             ("mixed", "002", "Annual", "2026", "annual", "2020-01-02"),
             ("annual-only", "003", "Annual", "2026", "annual", "2020-01-02"),
             ("expired-public", "001", "Expired", "2026-06", "public", "2020-01-02")],
        )
    before = ledger(path)
    snapshots = read_rows(path, "SELECT * FROM balance_snapshots")

    async def verify():
        batches = await database.get_snapshots()
        assert {row['batch_id'] for row in batches} == {'mixed', 'expired-public'}
        assert next(row for row in batches if row['batch_id'] == 'mixed')['cnt'] == 1
        assert [row['userid'] for row in await database.get_snapshot_detail('mixed')] == ['001']
        assert not await database.get_snapshot_detail('annual-only')
        for batch in ('mixed', 'annual-only'):
            result = await database.rollback_snapshot(batch)
            assert not result['ok']
        assert ledger(path) == before
        assert read_rows(path, "SELECT * FROM balance_snapshots") == snapshots
        assert not read_rows(path, "SELECT * FROM quota_logs")
        assert not read_rows(path, "SELECT * FROM balance_transactions")
        await database.cleanup_expired_snapshots()
        assert read_rows(path, "SELECT batch_id, kind FROM balance_snapshots ORDER BY id") == [
            ('mixed', 'public'), ('mixed', 'annual'), ('annual-only', 'annual'),
        ]

    asyncio.run(verify())


@pytest.mark.parametrize(('instant', 'expected'), [
    (datetime(2028, 2, 29, 15, 59, 59, tzinfo=timezone.utc),
     {'year': 2027, 'start': '2027-03-01', 'end': '2028-02-29'}),
    (datetime(2028, 2, 29, 16, 0, 0, tzinfo=timezone.utc),
     {'year': 2028, 'start': '2028-03-01', 'end': '2029-02-28'}),
])
def test_annual_period_uses_shanghai_boundary(instant, expected):
    from leaveadmin import annual_round2

    assert annual_round2.current_period(instant) == expected


def post_adjust(client, *userids, operation='add', days='1.25', request_id=None, year='2026', headers=AUTH, reason='synthetic adjustment'):
    import uuid

    return client.post(PREFIX + '/adjust', params={'year': year}, headers=headers, json={
        'userids': list(userids), 'operation': operation, 'days': days, 'reason': reason,
        'request_id': request_id or str(uuid.uuid4()),
    })


def post_rollback(client, batch, year='2026'):
    return client.post(PREFIX + '/rollback', headers=AUTH, json={'batch_id': batch, 'year': year})


def test_round2_adjust_rollback_preserves_missing_row_and_other_ledgers(admin):
    client, path = admin
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO leave_balances(userid,name,balance,period,kind) VALUES('004','Untouched',0,'2026','annual')")
    baseline = ledger(path)
    people = client.get(PREFIX + '/people', params=[('year', '2026'), ('userid', '001'), ('userid', '004')], headers=AUTH)
    assert people.status_code == 200, people.text
    assert {r['userid']: r['balance_units'] for r in people.json()['rows']} == {'001': 0, '004': 0}
    assert post_adjust(client, '001', headers={}).status_code in (401, 403)
    assert post_adjust(client, '001', year='2027').status_code == 409
    request_id = 'e5162faf-62c2-40db-94bf-3ad5d56b1a0d'
    changed = post_adjust(client, '001', '002', '004', request_id=request_id)
    assert changed.status_code == 200, changed.text
    batch = changed.json()['batch_id']
    assert post_adjust(client, '001', '002', '004', request_id=request_id).json()['batch_id'] == batch
    assert ('001', '2026', 'annual', 125) in ledger(path)
    assert ('002', '2026', 'annual', 725) in ledger(path)
    assert ('004', '2026', 'annual', 125) in ledger(path)
    for route in ('logs', 'snapshots'):
        history = client.get(f'{PREFIX}/{route}', headers=AUTH)
        assert history.status_code == 200, history.text
        assert any(r['batch_id'] == batch and r['year'] == '2026' for r in history.json()['rows'])
    restored = post_rollback(client, batch)
    assert restored.status_code == 200, restored.text
    assert ledger(path) == baseline
    logs = read_rows(path, 'SELECT * FROM quota_logs')
    assert post_rollback(client, batch).status_code == 200
    assert ledger(path) == baseline and read_rows(path, 'SELECT * FROM quota_logs') == logs
    params = {'year': '2026', 'userid': '001'}
    assert client.get(PREFIX + '/balance-history', params=params).status_code in (401, 403)
    details = client.get(PREFIX + '/balance-history', params=params, headers=AUTH).json()
    assert details['balance_units'] is None
    assert not details['incomplete']
    assert [(r['action'], r['before_units'], r['after_units'], r['delta_units']) for r in details['rows']] == [
        ('rollback', 125, None, -125), ('adjust', None, 125, 125),
    ]
    untouched_year = client.get(PREFIX + '/balance-history', params={**params, 'year': '2027'}, headers=AUTH).json()
    assert untouched_year['rows'] == []


def test_round2_rollback_rejects_intervening_aba_for_whole_batch(admin):
    client, path = admin
    first = post_adjust(client, '001', '002')
    assert first.status_code == 200, first.text
    for operation in ('add', 'subtract'):
        result = post_adjust(client, '002', operation=operation, days='1')
        assert result.status_code == 200, result.text
    before = ledger(path)
    logs = read_rows(path, 'SELECT * FROM quota_logs')
    rejected = post_rollback(client, first.json()['batch_id'])
    assert rejected.status_code == 409, rejected.text
    assert ledger(path) == before and read_rows(path, 'SELECT * FROM quota_logs') == logs


def test_round2_cross_period_import_is_not_redirected_and_rollback_uses_original(admin, monkeypatch):
    from leaveadmin import annual_round2

    client, path = admin
    data = workbook(('001', 2))
    token = preview(client, data)['preview_token']
    baseline = ledger(path)
    changed = post_adjust(client, '004')
    assert changed.status_code == 200, changed.text
    batch = changed.json()['batch_id']
    monkeypatch.setattr(annual_round2, 'current_period', lambda: {
        'year': 2027, 'start': '2027-03-01', 'end': '2028-02-29',
    })
    before = ledger(path)
    assert commit(client, data, token).status_code == 409
    assert post_adjust(client, '004').status_code == 409
    assert ledger(path) == before
    restored = post_rollback(client, batch)
    assert restored.status_code == 200, restored.text
    assert ledger(path) == baseline


def test_round2_import_rollback_restores_covered_and_cleared_rows(admin):
    client, path = admin
    baseline = ledger(path)
    data = workbook(('001', 1.25), ('002', 2))
    result = commit(client, data, preview(client, data)['preview_token'])
    assert result.status_code == 200, result.text
    batch = result.json()['batch_id']
    assert ('003', '2026', 'annual', 0) in ledger(path)
    restored = post_rollback(client, batch)
    assert restored.status_code == 200, restored.text
    assert ledger(path) == baseline


def test_adjust_rechecks_active_targets_but_honors_completed_receipt(admin):
    client, path = admin
    request_id = 'previous-adjustment'
    original = post_adjust(client, '002', request_id=request_id)
    assert original.status_code == 200, original.text
    with sqlite3.connect(path) as db:
        db.execute('ALTER TABLE employees ADD COLUMN is_disabled INTEGER')
        db.execute("UPDATE employees SET is_disabled=1 WHERE userid='002'")
    listed = client.get(PREFIX + '/people', params=YEAR, headers=AUTH)
    assert listed.status_code == 200 and '002' not in {r['userid'] for r in listed.json()['rows']}
    before = ledger(path)
    logs = read_rows(path, 'SELECT * FROM quota_logs')
    assert post_adjust(client, '001', '002').status_code == 422
    duplicate = post_adjust(client, '002', request_id=request_id)
    assert duplicate.status_code == 200 and duplicate.json()['duplicate'] is True
    assert duplicate.json()['batch_id'] == original.json()['batch_id']
    assert ledger(path) == before and read_rows(path, 'SELECT * FROM quota_logs') == logs


def test_new_adjust_requires_reason_and_allows_zero_only_for_set(admin):
    client, path = admin
    before = ledger(path)
    for kwargs in ({'reason': '  '}, {'operation': 'add', 'days': '0'},
                   {'operation': 'subtract', 'days': '0'}, {'operation': 'set', 'days': '0', 'reason': ''}):
        assert post_adjust(client, '002', **kwargs).status_code == 422
    assert ledger(path) == before and read_rows(path, 'SELECT * FROM quota_logs') == []
    result = post_adjust(client, '002', operation='set', days='0')
    assert result.status_code == 200, result.text
    assert ('002', '2026', 'annual', 0) in ledger(path)


def test_round2_adjust_audit_failure_rolls_back_whole_batch(admin):
    client, path = admin
    before = ledger(path)
    with sqlite3.connect(path) as db:
        db.execute("CREATE TRIGGER reject_adjust_audit BEFORE INSERT ON quota_logs BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END")
    assert post_adjust(client, '001', '002').status_code >= 500
    assert ledger(path) == before and not read_rows(path, 'SELECT * FROM quota_logs')


def test_import_rolls_back_ledger_snapshot_and_log(admin):
    client, path = admin
    data = workbook(("001", 2))
    token = preview(client, data)["preview_token"]
    before = ledger(path)
    with sqlite3.connect(path) as db:
        db.execute("CREATE TRIGGER fail_batch BEFORE INSERT ON quota_logs BEGIN SELECT RAISE(ABORT, 'test failure'); END")
    assert commit(client, data, token).status_code >= 500
    assert ledger(path) == before
    assert read_rows(path, "SELECT * FROM quota_logs") == []
    assert read_rows(path, "SELECT * FROM balance_snapshots") == []
