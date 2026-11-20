"""Offline real FastAPI/SQLite check, run in a Linux network namespace."""
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

assert sys.platform == 'linux'
routes = [line for line in Path('/proc/net/route').read_text().splitlines() if line.strip()]
assert not routes or (len(routes) == 1 and routes[0].startswith('Iface'))
assert {line.split(':')[0].strip() for line in Path('/proc/net/dev').read_text().splitlines() if ':' in line} <= {'lo'}
assert all(line.split()[-1] == 'lo' for line in Path('/proc/net/ipv6_route').read_text().splitlines() if line.strip())
source = Path(__file__).resolve().parents[1]
with tempfile.TemporaryDirectory() as directory:
    root = Path(directory)
    package = root / 'leaveadmin'
    package.mkdir()
    for path in (source / 'leaveadmin').glob('*.py'):
        shutil.copy2(path, package / path.name)
    (package / 'templates').mkdir()
    shutil.copy2(source / 'constants.example.yaml', root / 'constants.yaml')
    (root / 'config.json').write_text('{}')
    os.environ.update(LEAVEADMIN_HOME=str(root), LEAVEADMIN_DB_PATH=str(root / 'synthetic.db'),
        LEAVEADMIN_CONFIG=str(root / 'config.json'), LEAVEADMIN_CONSTANTS=str(root / 'constants.yaml'),
        LEAVEADMIN_ENV_FILE=str(root / 'absent.env'), LEAVEADMIN_AUTH_PASSWORD='synthetic-admin',
        LEAVEADMIN_CANCELLATION_AUTH='synthetic-cancellation', LEAVEADMIN_CANCELLATION_USERIDS='test-user')
    sys.path.insert(0, str(root))
    from leaveadmin import main, database
    from fastapi.testclient import TestClient

    def sql(query, params=()):
        with sqlite3.connect(database.DB_PATH) as conn:
            return conn.execute(query, params).fetchall()

    def ledger_snapshot():
        return tuple(sql(f'SELECT * FROM {table} ORDER BY rowid') for table in
                     ('employees', 'leave_balances', 'balance_transactions'))

    with TestClient(main.app) as client:
        month = database._current_period()
        sql("INSERT INTO employees(userid,name,current_balance) VALUES('test-user','Test',1)")
        has_kind = any(row[1] == "kind" for row in sql("PRAGMA table_info(leave_balances)"))
        kind_column, kind_value = (",kind", ",'public'") if has_kind else ("", "")
        sql(f"INSERT INTO leave_balances(userid,name,balance,period{kind_column}) VALUES('test-user','Test',100,?{kind_value})", (month,))
        ref = 'employee:' + str(uuid4())
        sql('''INSERT INTO balance_transactions(userid,name,action,days,balance_before,balance_after,ref_id,created_at)
            VALUES ('test-user','Test','deduct',-50,150,100,?,?)''', (ref, month+'-01T08:00:00'))
        body = dict(userid='test-user', days=50, ref_id=ref, period=month, cancellation_id=str(uuid4()))
        headers = {'X-Auth': 'synthetic-admin'}
        route = '/api/leave/refund-cancelled'
        assert client.post(route, json=body, headers=headers).status_code == 403
        headers['X-Cancellation-Auth'] = 'synthetic-cancellation'
        assert client.post(route, json={**body, 'userid': 'another'}, headers=headers).status_code == 403
        assert client.post(route, json={**body, 'days': 25}, headers=headers).json()['code'] == 409
        assert client.post(route, json={**body, 'period': '2000-01'}, headers=headers).json()['code'] == 409
        assert sql("SELECT COUNT(*) FROM balance_transactions WHERE action='refund'") == [(0,)]
        for _ in range(2):
            response = client.post(route, json=body, headers=headers)
            assert response.status_code == 200 and response.json()['data']['ok'] is True
        assert sql("SELECT balance FROM leave_balances WHERE userid='test-user'") == [(150.0,)]
        assert sql("SELECT COUNT(*) FROM balance_transactions WHERE action='refund'") == [(1,)]
        assert body['cancellation_id'] in sql("SELECT reason FROM balance_transactions WHERE action='refund'")[0][0]
        scopes = [
            ('restricted', 'listed-user', False),
            ('exact-match', '{userid}-extra', False),
            ('unset', None, True),
            ('empty', '', True),
            ('whitespace', ' \t ', True),
            ('empty-items', ' ,\t, , ', True),
            ('trimmed', ' listed-user, {userid} , , ', True),
        ]
        for index, (label, scope, permitted) in enumerate(scopes):
            userid = f'scope-user-{index}'
            if scope is None:
                os.environ.pop('LEAVEADMIN_CANCELLATION_USERIDS', None)
            else:
                os.environ['LEAVEADMIN_CANCELLATION_USERIDS'] = scope.format(userid=userid)
            sql('INSERT INTO employees(userid,name,current_balance) VALUES(?,?,1)', (userid, 'Test'))
            sql(f'INSERT INTO leave_balances(userid,name,balance,period{kind_column}) VALUES(?,?,100,?{kind_value})',
                (userid, 'Test', month))
            scope_ref = 'employee:' + str(uuid4())
            sql('''INSERT INTO balance_transactions(userid,name,action,days,balance_before,balance_after,ref_id,created_at)
                VALUES (?,?,'deduct',-50,150,100,?,?)''', (userid, 'Test', scope_ref, month+'-01T08:00:00'))
            scope_body = dict(userid=userid, days=50, ref_id=scope_ref, period=month, cancellation_id=str(uuid4()))
            before = ledger_snapshot()
            for credential in (None, 'synthetic-wrong', 'synthetic-admin'):
                rejected_headers = {'X-Auth': 'synthetic-admin'}
                if credential is not None:
                    rejected_headers['X-Cancellation-Auth'] = credential
                assert client.post(route, json=scope_body, headers=rejected_headers).status_code == 403, label
                assert ledger_snapshot() == before, label
            for credential in (None, 'synthetic-wrong'):
                rejected_headers = {'X-Cancellation-Auth': 'synthetic-cancellation'}
                if credential is not None:
                    rejected_headers['X-Auth'] = credential
                assert client.post(route, json=scope_body, headers=rejected_headers).status_code == 401, label
                assert ledger_snapshot() == before, label
            response = client.post(route, json=scope_body, headers=headers)
            if not permitted:
                assert response.status_code == 403, label
                assert ledger_snapshot() == before, label
                continue
            assert response.status_code == 200 and response.json()['data']['ok'] is True, label
            assert client.post(route, json=scope_body, headers=headers).json()['data']['ok'] is True, label
            assert sql('SELECT balance FROM leave_balances WHERE userid=?', (userid,)) == [(150.0,)], label
            assert sql("SELECT COUNT(*) FROM balance_transactions WHERE ref_id=? AND action='refund'", (scope_ref,)) == [(1,)], label
        print('PASS: unset/empty/whitespace/empty-item scopes refund once; trimmed/exact nonempty scopes; both credentials enforced; rejected ledger unchanged')
        print('PASS: real local API/SQLite; shared credential refused; user scope; whole-amount/month gates; one refund; cancellation id recorded')
