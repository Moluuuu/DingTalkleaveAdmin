"""Exercise the internal annual ledger and admin interaction on temporary SQLite."""
from concurrent.futures import ThreadPoolExecutor
import sqlite3

import pytest

from test_annual_admin import AUTH, PREFIX as ADMIN, admin, commit, ledger, post_adjust, post_rollback, preview, workbook


PREFIX = '/api/leave/annual'
REQUEST = dict(request_id='annual-test-1', userid='002', period='2026', amount_units=150)


@pytest.fixture
def annual(admin, monkeypatch):
    monkeypatch.setenv('LEAVEADMIN_ANNUAL_LEDGER', '1')
    _, path = admin
    with sqlite3.connect(path) as db:
        db.execute('ALTER TABLE employees ADD COLUMN is_disabled INTEGER DEFAULT 0')
    return admin


def send(client, action, **overrides):
    return client.post(f'{PREFIX}/{action}', headers=AUTH, json={**REQUEST, **overrides})


def balance(client, userid='002'):
    response = client.get(f'{PREFIX}/balance', headers=AUTH, params={'userid': userid})
    assert response.status_code == 200, response.text
    return response.json()['data']


def assert_error(response, status, code):
    assert response.status_code == status, response.text
    assert response.json()['detail']['code'] == code


def assert_state(response, state, **overrides):
    assert response.status_code == 200, response.text
    assert response.json() == {'code': 200, 'data': {**REQUEST, **overrides, 'state': state}}


def test_default_off_and_auth(annual, monkeypatch):
    client, path = annual
    before = ledger(path)
    assert client.post(f'{PREFIX}/reserve', json=REQUEST).status_code == 401
    assert client.get(f'{PREFIX}/balance', params={'userid': '002'}).status_code == 401
    assert client.get(f'{PREFIX}/requests/{REQUEST["request_id"]}').status_code == 401
    monkeypatch.delenv('LEAVEADMIN_ANNUAL_LEDGER')
    for action in ('reserve', 'settle', 'release', 'refund'):
        assert_error(send(client, action), 404, 'annual_ledger_disabled')
    for route in ('balance?userid=002', f'requests/{REQUEST["request_id"]}'):
        assert_error(client.get(f'{PREFIX}/{route}', headers=AUTH), 404, 'annual_ledger_disabled')
    assert ledger(path) == before


def test_reserve_admission(annual):
    client, path = annual
    with sqlite3.connect(path) as db:
        db.execute("UPDATE employees SET is_disabled=1 WHERE userid='003'")
    before = ledger(path)
    assert balance(client, '001') == dict(userid='001', period='2026', remaining_units=None)
    assert_error(send(client, 'reserve', userid='001'), 409, 'insufficient_balance')
    assert_error(send(client, 'reserve', userid='003'), 409, 'insufficient_balance')
    assert_error(send(client, 'reserve', amount_units=601), 409, 'insufficient_balance')
    assert_error(send(client, 'reserve', period='2027'), 409, 'window_closed')
    for invalid in (True, 0, -1, 1.0, '150', 2**53):
        assert_error(send(client, 'reserve', amount_units=invalid), 422, 'invalid_request')
    for action in ('settle', 'release', 'refund'):
        assert_error(send(client, action), 404, 'reservation_not_found')
    assert_error(client.get(f'{PREFIX}/requests/{REQUEST["request_id"]}', headers=AUTH), 404, 'reservation_not_found')
    assert ledger(path) == before


def test_concurrent_reserve_settle_and_refund_keep_original_period(annual, monkeypatch):
    from leaveadmin import annual_round2

    client, path = annual
    before = ledger(path)
    assert balance(client)['remaining_units'] == 600
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(send, client, 'reserve')
        second = pool.submit(send, client, 'reserve')
        assert_state(first.result(), 'reserved')
        assert_state(second.result(), 'reserved')
    for change in ({'userid': '003'}, {'period': '2027'}, {'amount_units': 151}):
        assert_error(send(client, 'settle', **change), 409, 'idempotency_conflict')
    assert balance(client)['remaining_units'] == 450
    assert_error(send(client, 'refund'), 409, 'invalid_transition')
    assert_state(send(client, 'settle'), 'settled')
    assert_state(send(client, 'settle'), 'settled')
    assert balance(client)['remaining_units'] == 450
    assert_error(send(client, 'release'), 409, 'invalid_transition')

    monkeypatch.setattr(annual_round2, 'current_period', lambda: {'year': 2027, **annual_round2.period_dates(2027)})
    assert balance(client) == dict(userid='002', period='2027', remaining_units=None)
    assert_error(send(client, 'reserve', period='2027'), 409, 'idempotency_conflict')
    assert_state(send(client, 'refund'), 'refunded')
    assert_state(send(client, 'refund'), 'refunded')
    assert_state(send(client, 'settle'), 'refunded')
    assert_state(send(client, 'reserve'), 'refunded')
    assert_state(client.get(f'{PREFIX}/requests/{REQUEST["request_id"]}', headers=AUTH), 'refunded')
    assert ledger(path) == before


def test_business_activity_stales_preview_and_blocks_admin_rollback(annual):
    client, path = annual
    # Admin adjustment and business request deliberately use the same request ID.
    adjustment = post_adjust(client, '002', days='1', request_id=REQUEST['request_id'])
    assert adjustment.status_code == 200, adjustment.text
    adjusted = ledger(path)
    data = workbook(('002', 7), ('003', 9))
    token = preview(client, data)['preview_token']
    assert_state(send(client, 'reserve'), 'reserved')
    assert_state(send(client, 'release'), 'released')
    assert_state(send(client, 'release'), 'released')
    assert_error(send(client, 'settle'), 409, 'invalid_transition')
    assert_error(send(client, 'refund'), 409, 'invalid_transition')
    assert ledger(path) == adjusted
    assert_error(commit(client, data, token), 409, 'annual_preview_stale')
    assert_error(post_rollback(client, adjustment.json()['batch_id']), 409, 'annual_rollback_conflict')

    logs = client.get(f'{ADMIN}/logs', headers=AUTH).json()['rows']
    assert [row['action'] for row in logs] == ['release', 'reserve', 'adjust']
    for row in logs[:2]:
        assert row['request_id'] == REQUEST['request_id']
        assert row['rollbackable'] is False
        assert_error(post_rollback(client, row['batch_id']), 409, 'annual_rollback_unsupported')
    snapshots = client.get(f'{ADMIN}/snapshots', headers=AUTH).json()['rows']
    assert [row['batch_id'] for row in snapshots] == [adjustment.json()['batch_id']]
    history = client.get(f'{ADMIN}/balance-history', headers=AUTH, params={'year': '2026', 'userid': '002'}).json()
    assert [(row['action'], row['delta_units']) for row in history['rows']] == [('release', 150), ('reserve', -150), ('adjust', 100)]
    assert history['incomplete'] is False


def test_receipt_failure_rolls_back_balance_and_unknown_receipt_does_not_refund(annual):
    client, path = annual
    with sqlite3.connect(path) as db:
        db.execute("""CREATE TRIGGER fail_receipt BEFORE INSERT ON quota_logs WHEN NEW.kind='annual'
                    BEGIN SELECT RAISE(ABORT, 'synthetic write failure'); END""")
    before = ledger(path)
    assert send(client, 'reserve').status_code == 500
    assert ledger(path) == before
    assert_error(client.get(f'{PREFIX}/requests/{REQUEST["request_id"]}', headers=AUTH), 404, 'reservation_not_found')
    with sqlite3.connect(path) as db:
        db.execute('DROP TRIGGER fail_receipt')
    assert_state(send(client, 'reserve'), 'reserved')
    with sqlite3.connect(path) as db:
        db.execute("UPDATE quota_logs SET reason='{}' WHERE kind='annual'")
    assert_error(send(client, 'release'), 500, 'annual_ledger_invalid')
    assert balance(client)['remaining_units'] == 450
