"""Run with Python + aiosqlite; temporary SQLite and mock sends only, no credentials/network."""
import asyncio
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ['LEAVEADMIN_ENV_FILE'] = str(Path(tempfile.gettempdir())/'no-cancellation-test.env')
from leaveadmin import database
from leaveadmin import attendance_cancellation as cancel
from leaveadmin.attendance_effects import public_leave_payload


async def check():
    with tempfile.TemporaryDirectory() as tmp:
        database.DB_PATH = Path(tmp)/'admin.db'
        await database.init_db()
        period = database._current_period()
        with sqlite3.connect(database.DB_PATH) as db:
            has_kind = any(row[1] == "kind" for row in db.execute("PRAGMA table_info(leave_balances)"))
            kind_column, kind_value = (",kind", ",'public'") if has_kind else ("", "")
            db.execute(f"INSERT INTO leave_balances(userid,name,balance,period{kind_column}) VALUES ('test-user','test',0,?{kind_value})", (period,))

        def seed(name, *, month=period, state='confirmed', units=50):
            payload = json.dumps(public_leave_payload(userid='test-user', approve_id=name,
                from_time=month+'-05 AM', to_time=month+'-05 AM', jump_url='https://example.invalid/approval'))
            with sqlite3.connect(database.DB_PATH) as db:
                db.execute("INSERT INTO attendance_effect_requests(corp_id,application_id,revision,predebit_ref,approve_id,payload_json,created_at) VALUES ('corp',?,1,?,?,?,?)",
                    (name, 'ref-'+name, name, payload, period+'-01'))
                db.execute("INSERT INTO attendance_effect_sends(corp_id,application_id,revision,approve_id,payload_json,state,created_at) VALUES ('corp',?,1,?,?,?,?)",
                    (name, name, payload, state, period+'-01'))
                db.execute("INSERT INTO balance_transactions(userid,action,days,ref_id,created_at) VALUES ('test-user','deduct',?,?,?)",
                    (-units, 'ref-'+name, period+'-01'))

        calls = []
        async def success(payload):
            calls.append(payload.copy())
            # A legacy refund racing the in-flight cancellation must not bypass its state gate.
            try:
                await database.refund_leave_balance('test-user',50,'legacy race','ref-'+payload['approve_id'],period=period)
                assert False, 'ordinary refund bypassed sending'
            except ValueError:
                pass
            await asyncio.sleep(.02)
            return {'errcode': 0, 'errmsg': 'ok'}

        async def invoke(name, *, send=success, cancellation_id=None):
            return await cancel.cancel_public_leave_once(corp_id='corp', application_id=name,
                cancellation_id=cancellation_id or 'cancel-'+name, predebit_ref='ref-'+name,
                userid='test-user', send=send)

        seed('normal')
        results = await asyncio.gather(invoke('normal'), invoke('normal', cancellation_id='second-cancel'))
        assert any(r['state']=='refunded' for r in results)
        assert (await invoke('normal', cancellation_id='third-cancel'))['state']=='refunded'
        assert len(calls)==1 and calls[0]=={'userid':'test-user','approve_id':'normal'}
        with sqlite3.connect(database.DB_PATH) as db:
            assert db.execute("SELECT count(*) FROM balance_transactions WHERE ref_id='ref-normal' AND action='refund'").fetchone()[0]==1
            assert db.execute("SELECT balance FROM leave_balances WHERE userid='test-user' AND period=?",(period,)).fetchone()[0]==50

        for name, response in [('string-zero',{'errcode':'0'}),('bool-zero',{'errcode':False}),('reject',{'errcode':1})]:
            seed(name)
            async def bad(payload, response=response):
                calls.append(payload)
                return response
            assert (await invoke(name,send=bad))['state']=='unknown'
            count=len(calls)
            assert (await invoke(name))['state']=='unknown' and len(calls)==count
            try:
                await database.refund_leave_balance('test-user',50,'legacy unknown','ref-'+name,period=period)
                assert False, 'ordinary refund bypassed unknown'
            except ValueError:
                pass
        seed('timeout')
        async def timeout(payload):
            calls.append(payload)
            raise TimeoutError('simulated')
        assert (await invoke('timeout',send=timeout))['state']=='unknown'
        count=len(calls)
        assert (await invoke('timeout'))['state']=='unknown' and len(calls)==count

        # Crash after send occupancy: no retry and no refund.
        seed('interrupted')
        async def interrupted(payload):
            raise asyncio.CancelledError()
        try:
            await invoke('interrupted',send=interrupted)
            assert False
        except asyncio.CancelledError:
            pass
        assert (await invoke('interrupted'))['state']=='sending'

        # Fail after refund insert but before final state: whole refund transaction rolls back.
        seed('refund-recovery')
        sync = database._sync_current_balance
        async def fail_sync(*args):
            raise RuntimeError('synthetic refund failure')
        database._sync_current_balance = fail_sync
        try:
            assert (await invoke('refund-recovery'))['state']=='cancel_confirmed'
        finally:
            database._sync_current_balance = sync
        with sqlite3.connect(database.DB_PATH) as db:
            assert db.execute("SELECT count(*) FROM balance_transactions WHERE ref_id='ref-refund-recovery' AND action='refund'").fetchone()[0]==0
        try:
            await database.refund_leave_balance('test-user',50,'legacy confirmed','ref-refund-recovery',period=period)
            assert False, 'ordinary refund bypassed confirmed-only refund path'
        except ValueError:
            pass
        count=len(calls)
        assert (await invoke('refund-recovery'))['state']=='refunded' and len(calls)==count

        for name, kwargs in [('cross-month',{'month':'2001-01'}),('unknown-original',{'state':'unknown'}),('wrong-amount',{'units':100})]:
            seed(name,**kwargs)
            count=len(calls)
            try:
                await invoke(name)
                assert False, name
            except ValueError:
                pass
            assert len(calls)==count
        try:
            await invoke(next(iter(cancel.MANUALLY_CANCELLED)))
            assert False
        except ValueError:
            pass
        # Existing rejection/withdrawal protection still rejects already-sent attendance.
        try:
            await database.refund_leave_balance('test-user',50,'test','ref-normal',period=period,
                terminal_application_id='normal',terminal_leave_period=period)
            assert False
        except ValueError:
            pass
        with sqlite3.connect(database.DB_PATH) as db:
            assert db.execute("SELECT count(*) FROM balance_transactions WHERE action='refund'").fetchone()[0]==2
            assert db.execute("SELECT balance FROM leave_balances WHERE userid='test-user' AND period=?",(period,)).fetchone()[0]==100
        seed('legacy-no-cancel')
        assert (await database.refund_leave_balance('test-user',50,'legacy unchanged','ref-legacy-no-cancel',period=period))['ok']
        assert (await database.refund_leave_balance('test-user',50,'legacy unchanged','ref-legacy-no-cancel',period=period))['idempotent']
        print('PASS: duplicate/concurrent cancellations, unknown/interrupt guards, atomic refund recovery, month/amount/manual guards; SQLite only')


if __name__ == '__main__':
    asyncio.run(check())
