"""Holiday-comp HTTP v1 over an isolated ASGI app and a synthetic temporary SQLite."""
import asyncio
import socket
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from leaveadmin.holiday_ledger import HolidayLedger

PREFIX = '/api/leave/holiday'
AUTH = {'X-Auth': 'synthetic-admin'}
PERIOD = '2027-01'
CUTOFF = datetime(2027, 1, 10, 5, tzinfo=timezone.utc)
OPEN = CUTOFF - timedelta(days=60)
RULE = {
    'holiday_id': 'h1',
    'period': PERIOD,
    'opens_at': OPEN.isoformat(),
    'cutoff_at': CUTOFF.isoformat(),
    'quota_half_days': 2,
}
REQUEST = {'request_id': 'r1', 'userid': 'u1', 'period': PERIOD, 'half_days': 1}


def _no_network(*args, **kwargs):
    raise AssertionError('network is not allowed in holiday HTTP tests')


def _employees(path, *userids):
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE IF NOT EXISTS employees (userid TEXT PRIMARY KEY NOT NULL,'
                   ' name TEXT, is_disabled INTEGER NOT NULL DEFAULT 0)')
        for userid in userids:
            db.execute('INSERT INTO employees (userid, name, is_disabled) VALUES (?, ?, 0)',
                       (userid, userid))


@pytest.fixture
def api(monkeypatch, tmp_path):
    monkeypatch.setattr(socket.socket, 'connect', _no_network)
    monkeypatch.setenv('LEAVEADMIN_HOME', str(tmp_path))
    monkeypatch.setenv('LEAVEADMIN_ENV_FILE', str(tmp_path / 'missing.env'))
    monkeypatch.setenv('LEAVEADMIN_AUTH_PASSWORD', AUTH['X-Auth'])
    monkeypatch.setenv('LEAVEADMIN_CONSTANTS', str(Path(__file__).parents[1] / 'constants.example.yaml'))
    from leaveadmin import database, main

    monkeypatch.setattr(main, 'AUTH_PASSWORD', AUTH['X-Auth'])
    path = tmp_path / 'holiday-api.db'
    monkeypatch.setattr(database, 'DB_PATH', path)
    HolidayLedger(path).initialize_schema()
    _employees(path, 'u1', 'u2')
    return TestClient(main.app, raise_server_exceptions=False), path, monkeypatch


def enabled(monkeypatch):
    monkeypatch.setenv('LEAVEADMIN_HOLIDAY_LEDGER', '1')


def rows(path, sql):
    with sqlite3.connect(path) as db:
        return db.execute(sql).fetchall()


def test_switch_off_answers_404_and_creates_no_tables(api, tmp_path):
    client, _, monkeypatch = api
    from leaveadmin import database

    fresh = tmp_path / 'never-initialised.db'
    monkeypatch.setattr(database, 'DB_PATH', fresh)
    monkeypatch.delenv('LEAVEADMIN_HOLIDAY_LEDGER', raising=False)
    for method, url, body in (
        ('post', f'{PREFIX}/rules', RULE),
        ('post', f'{PREFIX}/reserve', REQUEST),
        ('post', f'{PREFIX}/settle', REQUEST),
        ('get', f'{PREFIX}/requests/r1', None),
    ):
        response = client.post(url, json=body, headers=AUTH) if method == 'post' else client.get(url, headers=AUTH)
        assert response.status_code == 404
        assert response.json() == {'detail': {'code': 'holiday_ledger_disabled'}}
    assert not fresh.exists() or rows(fresh, "SELECT name FROM sqlite_master WHERE name LIKE 'holiday_%'") == []


def test_existing_x_auth_is_required(api):
    client, _, monkeypatch = api
    enabled(monkeypatch)
    response = client.post(f'{PREFIX}/reserve', json=REQUEST)
    assert response.status_code == 401


def test_rule_registration_is_idempotent(api):
    client, _, monkeypatch = api
    enabled(monkeypatch)
    assert client.post(f'{PREFIX}/rules', json=RULE, headers=AUTH).json() == {
        'code': 200, 'data': {'holiday_id': 'h1'}}
    assert client.post(f'{PREFIX}/rules', json=RULE, headers=AUTH).status_code == 200
    changed = dict(RULE, quota_half_days=4)
    conflict = client.post(f'{PREFIX}/rules', json=changed, headers=AUTH)
    assert (conflict.status_code, conflict.json()) == (409, {'detail': {'code': 'idempotency_conflict'}})


def test_reserve_then_read_receipt_without_writing(api):
    client, path, monkeypatch = api
    enabled(monkeypatch)
    client.post(f'{PREFIX}/rules', json=RULE, headers=AUTH)
    response = client.post(f'{PREFIX}/reserve', json=REQUEST, headers=AUTH)
    assert response.status_code == 200
    data = response.json()['data']
    assert (data['request_id'], data['userid'], data['period'], data['half_days']) == (
        'r1', 'u1', PERIOD, 1)
    assert data['state'] == 'reserved'
    assert data['allocations'] == [['h1', 1]]
    assert client.get(f'{PREFIX}/requests/r1', headers=AUTH).json()['data'] == data
    assert rows(path, 'SELECT count(*) FROM holiday_requests')[0][0] == 1
    missing = client.get(f'{PREFIX}/requests/unknown', headers=AUTH)
    assert (missing.status_code, missing.json()) == (404, {'detail': {'code': 'reservation_not_found'}})


def test_transition_requires_the_original_identity(api):
    client, _, monkeypatch = api
    enabled(monkeypatch)
    client.post(f'{PREFIX}/rules', json=RULE, headers=AUTH)
    client.post(f'{PREFIX}/reserve', json=REQUEST, headers=AUTH)
    wrong_user = dict(REQUEST, userid='u2')
    wrong_amount = dict(REQUEST, half_days=2)
    for body in (wrong_user, wrong_amount):
        response = client.post(f'{PREFIX}/settle', json=body, headers=AUTH)
        assert (response.status_code, response.json()) == (409, {'detail': {'code': 'idempotency_conflict'}})
    assert client.get(f'{PREFIX}/requests/r1', headers=AUTH).json()['data']['state'] == 'reserved'
    settled = client.post(f'{PREFIX}/settle', json=REQUEST, headers=AUTH)
    assert settled.json()['data']['state'] == 'settled'
    assert client.post(f'{PREFIX}/settle', json=REQUEST, headers=AUTH).json()['data']['state'] == 'settled'


def test_previous_period_request_transitions_and_is_idempotent(api):
    client, path, monkeypatch = api
    enabled(monkeypatch)
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO holiday_rules VALUES ('old', '2026-11', ?, ?, 2, ?, ?)",
                   ('2026-11-01T05:00:00.000000+00:00', '2026-11-10T05:00:00.000000+00:00',
                    '2026-11-10T05:00:00.000000+00:00', '2026-11-10T05:00:00.000000+00:00'))
        db.execute("INSERT INTO holiday_requests VALUES ('legacy', 'u1', '2026-11', 1, 'reserved')")
        db.execute("INSERT INTO holiday_allocations VALUES ('legacy', 'old', 1)")
    body = {'request_id': 'legacy', 'userid': 'u1', 'period': '2026-11', 'half_days': 1}
    first = client.post(f'{PREFIX}/settle', json=body, headers=AUTH)
    assert first.status_code == 200
    assert first.json()['data']['state'] == 'settled'
    assert client.post(f'{PREFIX}/settle', json=body, headers=AUTH).json()['data'] == first.json()['data']
    refund = client.post(f'{PREFIX}/refund', json=body, headers=AUTH)
    assert refund.json()['data']['state'] == 'refunded'
    assert client.post(f'{PREFIX}/refund', json=body, headers=AUTH).json()['data'] == refund.json()['data']


def test_errors_map_to_stable_codes(api):
    client, _, monkeypatch = api
    enabled(monkeypatch)
    client.post(f'{PREFIX}/rules', json=RULE, headers=AUTH)
    for bad in (1.5, True, 0, '1'):
        response = client.post(f'{PREFIX}/reserve', json=dict(REQUEST, half_days=bad), headers=AUTH)
        assert (response.status_code, response.json()) == (422, {'detail': {'code': 'invalid_half_days'}})
    for field in ('request_id', 'userid'):
        response = client.post(f'{PREFIX}/reserve', json=dict(REQUEST, **{field: ' bad'}), headers=AUTH)
        assert (response.status_code, response.json()) == (422, {'detail': {'code': 'invalid_id'}})
    closed = client.post(f'{PREFIX}/reserve', json=dict(REQUEST, period='2030-01'), headers=AUTH)
    assert (closed.status_code, closed.json()) == (409, {'detail': {'code': 'window_closed'}})
    bad_period = client.post(f'{PREFIX}/reserve', json=dict(REQUEST, period='2027-13'), headers=AUTH)
    assert (bad_period.status_code, bad_period.json()) == (422, {'detail': {'code': 'invalid_period'}})
    assert client.post(f'{PREFIX}/rules', json=dict(RULE, cutoff_at='2026-12-10T05:00:00'),
                       headers=AUTH).json() == {'detail': {'code': 'invalid_timestamp'}}


def test_transitions_reject_missing_or_null_identity(api):
    client, _, monkeypatch = api
    enabled(monkeypatch)
    client.post(f'{PREFIX}/rules', json=RULE, headers=AUTH)
    client.post(f'{PREFIX}/reserve', json=REQUEST, headers=AUTH)
    missing = {key: value for key, value in REQUEST.items() if key != 'half_days'}
    null = dict(REQUEST, userid=None)
    for action in ('settle', 'release', 'refund'):
        for body in (missing, null):
            response = client.post(f'{PREFIX}/{action}', json=body, headers=AUTH)
            assert (response.status_code, response.json()) == (422, {'detail': {'code': 'invalid_request'}})
    assert client.get(f'{PREFIX}/requests/r1', headers=AUTH).json()['data']['state'] == 'reserved'


def test_lifespan_creates_catalog_even_with_the_switch_off(api, tmp_path, monkeypatch):
    from leaveadmin import database, main

    db = tmp_path / 'startup-on.db'
    monkeypatch.setenv('LEAVEADMIN_HOLIDAY_LEDGER', '1')
    monkeypatch.setattr(database, 'DB_PATH', db)
    with TestClient(main.app):
        pass
    assert rows(db, "SELECT name FROM sqlite_master WHERE name LIKE 'holiday_%'") != []

    off_db = tmp_path / 'startup-off.db'
    monkeypatch.delenv('LEAVEADMIN_HOLIDAY_LEDGER', raising=False)
    monkeypatch.setattr(database, 'DB_PATH', off_db)
    with TestClient(main.app):
        pass
    assert rows(off_db, "SELECT name FROM sqlite_master WHERE name = 'holiday_catalog'") == [('holiday_catalog',)]


def test_receipt_read_never_creates_tables(api, tmp_path, monkeypatch):
    from leaveadmin import database, main

    db = tmp_path / 'read-only.db'
    monkeypatch.setenv('LEAVEADMIN_HOLIDAY_LEDGER', '1')
    monkeypatch.setattr(database, 'DB_PATH', db)
    client = TestClient(main.app, raise_server_exceptions=False)  # deliberately no lifespan
    response = client.get(f'{PREFIX}/requests/r1', headers=AUTH)
    assert (response.status_code, response.json()) == (500, {'detail': {'code': 'internal_error'}})
    assert rows(db, "SELECT name FROM sqlite_master WHERE name LIKE 'holiday_%'") == []


def test_catalog_offline_publish_is_authenticated_persistent_and_idempotent(api):
    client, path, monkeypatch = api
    monkeypatch.delenv('LEAVEADMIN_HOLIDAY_LEDGER', raising=False)
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from leaveadmin import holiday_api, scheduler as scheduler_module

    monkeypatch.setattr(scheduler_module, 'DB_PATH', path)
    monkeypatch.setattr(holiday_api, '_ledger', lambda: HolidayLedger(path, clock=lambda: OPEN))
    url = f'{PREFIX}/catalog'
    body = {'holiday_id': 'admin-holiday', 'name': '合成节日', 'date': '2027-01-10',
            'advance_days': 3, 'actor_id': 'test-admin'}
    assert client.get(url).status_code == 401
    assert client.post(url, json=body).status_code == 401
    assert client.get(url, headers=AUTH).json() == {'code': 200, 'data': {'items': [], 'ledger_enabled': False}}
    response = client.post(url, json=body, headers=AUTH)
    assert response.status_code == 200
    entry = dict(body, period=PERIOD, quota_half_days=2, opens_at='2027-01-06T16:00:00.000000+00:00',
                 cutoff_at='2027-01-10T05:00:00.000000+00:00')
    assert response.json() == {'code': 200, 'data': entry}
    assert client.post(url, json=body, headers=AUTH).json() == response.json()
    for change in ({'holiday_id': 'duplicate'}, {'actor_id': 'other-admin'}, {'quota_half_days': 1}):
        duplicate = client.post(url, json=body | change, headers=AUTH)
        assert duplicate.status_code == 409
        assert duplicate.json() == {'detail': {'code': 'idempotency_conflict'}}
    assert client.get(url, headers=AUTH).json()['data'] == {'items': [entry], 'ledger_enabled': False}
    assert rows(path, 'SELECT actor_id, created_at FROM holiday_catalog') == [
        ('test-admin', OPEN.isoformat(timespec='microseconds'))]
    assert client.get(f'{PREFIX}/availability', params={'userid': 'u1', 'period': PERIOD}, headers=AUTH).status_code == 404
    assert client.post(f'{PREFIX}/reserve', json=REQUEST, headers=AUTH).status_code == 404
    scheduler = AsyncIOScheduler()
    asyncio.run(scheduler_module.reload_holiday_jobs(scheduler, now=CUTOFF - timedelta(minutes=5)))
    assert scheduler.get_jobs() == []
    assert rows(path, 'SELECT coverage_through, granted_at FROM holiday_rules') == [(None, None)]
    enabled(monkeypatch)
    assert client.get(url, headers=AUTH).json()['data'] == {'items': [entry], 'ledger_enabled': True}
    dup = client.post(f'{PREFIX}/rules', json=RULE, headers=AUTH)
    assert dup.status_code == 409
    assert dup.json() == {'detail': {'code': 'idempotency_conflict'}}


def test_availability_http_reports_units_errors_and_does_not_write(api):
    client, path, monkeypatch = api
    from leaveadmin import holiday_api

    enabled(monkeypatch)
    monkeypatch.setattr(holiday_api, '_ledger', lambda: HolidayLedger(path, clock=lambda: OPEN))
    assert client.post(f'{PREFIX}/rules', json=RULE, headers=AUTH).status_code == 200
    url = f'{PREFIX}/availability'
    params = {'userid': 'u1', 'period': PERIOD}
    assert client.get(url, params=params).status_code == 401
    before = path.read_bytes()
    assert client.get(url, params=params, headers=AUTH).json() == {
        'code': 200, 'data': dict(params, available_half_days=2, status='available')}
    assert path.read_bytes() == before
    assert client.get(url, params=params | {'period': 'bad'}, headers=AUTH).json() == {
        'detail': {'code': 'invalid_period'}}
    with sqlite3.connect(path) as db:
        db.execute('DROP TABLE employees')
    failure = client.get(url, params=params, headers=AUTH)
    assert failure.status_code == 500
    assert failure.json() == {'detail': {'code': 'internal_error'}}


def test_admin_console_month_and_atomic_operations(api):
    client, path, monkeypatch = api
    from leaveadmin import holiday_admin

    prefix = '/api/admin/holiday'
    same_site = AUTH | {'Origin': 'http://testserver'}
    clock = [OPEN]
    ledger = HolidayLedger(path, clock=lambda: clock[0])
    ledger.register_rule('h1', PERIOD, OPEN, CUTOFF, 2)
    clock[0] = CUTOFF + timedelta(seconds=1)
    monkeypatch.setattr(holiday_admin, '_ledger', lambda: ledger)
    monkeypatch.delenv('LEAVEADMIN_HOLIDAY_LEDGER', raising=False)

    def month():
        response = client.get(f'{prefix}/months/{PERIOD}', headers=AUTH)
        assert response.status_code == 200, response.text
        return response.json()['data']

    def post(endpoint, body, headers=same_site):
        return client.post(prefix + endpoint, json=body, headers=headers)

    assert client.get('/admin/holiday').status_code == 200
    assert client.get(f'{prefix}/months/{PERIOD}').status_code == 401
    initial = path.read_bytes()
    assert month()['rules'][0]['state'] == 'missed'
    assert not month()['ledger_enabled'] and not month()['manual_ready']
    assert post('/batches/h1/retry', {'reason': 'verify'}).json()['detail']['code'] == 'holiday_ledger_disabled'
    assert path.read_bytes() == initial

    enabled(monkeypatch)
    assert post('/batches/h1/retry', {'reason': 'verify'}, AUTH | {'Origin': 'https://testserver'}).status_code == 403
    assert post('/batches/h1/retry', {'reason': 'verify'}).json()['detail']['code'] == 'manual_schema_required'
    with sqlite3.connect(path) as db:
        db.executescript((Path(__file__).parents[1] / 'docs/holiday-manual-adjustment-up.sql').read_text())
    assert post('/batches/h1/retry', {'reason': 'verify'}).json()['detail']['code'] == 'trusted_coverage_missing'
    with sqlite3.connect(path) as db:
        db.execute('UPDATE holiday_rules SET coverage_through=cutoff_at WHERE holiday_id=?', ('h1',))
        db.execute('INSERT INTO holiday_roster VALUES (?,?)', ('h1', 'u1'))
    assert post('/batches/h1/retry', {'reason': 'verify'}).json()['data']['already_granted'] is False
    assert post('/batches/h1/retry', {'reason': 'verify'}).json()['data']['already_granted'] is True
    assert ledger.availability('u1', PERIOD)['available_half_days'] == 2
    assert ledger.availability('u2', PERIOD)['available_half_days'] == 0

    data = {'userid':'u1', 'period':PERIOD, 'mode':'add', 'half_days':1}
    assert post('/adjustments/preview', data | {'userid':'u2'}).json()['detail']['code'] == 'not_granted'
    old = post('/adjustments/preview', data).json()['data']
    ledger.reserve('released-after-preview', 'u1', PERIOD, 1)
    ledger.release('released-after-preview')
    apply = data | {'operation_id':'op1', 'reason':'verified', 'digest':old['digest']}
    assert ledger.availability('u1', PERIOD)['available_half_days'] == 2
    assert post('/adjustments/confirm', apply).json()['detail']['code'] == 'preview_stale'

    for idx, (mode, amount, balance) in enumerate([('add', 1, 3), ('subtract', 2, 1), ('set', 0, 0)]):
        payload = data | {'mode':mode, 'half_days':amount}
        plan = post('/adjustments/preview', payload).json()['data']
        confirm = payload | {'operation_id':f'actual-{idx}', 'reason':'verified', 'digest':plan['digest']}
        assert post('/adjustments/confirm', confirm).json()['data']['after_half_days'] == balance
        assert post('/adjustments/confirm', confirm).json()['data']['already_applied'] is True
        assert post('/adjustments/confirm', confirm | {'reason':'different'}).json()['detail']['code'] == 'idempotency_conflict'
        assert ledger.availability('u1', PERIOD)['available_half_days'] == balance
    assert month()['requests']['released'] == 1
    assert len(month()['adjustments']) == 3
    clock[0] = CUTOFF + timedelta(days=30)
    assert not month()['writable']
    assert post('/adjustments/preview', data).json()['detail']['code'] == 'window_closed'