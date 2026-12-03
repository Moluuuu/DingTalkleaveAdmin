from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from threading import Barrier, Event
import sqlite3
import time

import pytest

from leaveadmin.holiday_ledger import HolidayLedger, HolidayLedgerError


CUTOFF = datetime(2026, 12, 10, 5, tzinfo=timezone.utc)
OPEN = CUTOFF - timedelta(days=5)
PERIOD = '2026-12'
LATER = CUTOFF + timedelta(days=10)
NEW_MONTH = datetime(2026, 12, 31, 16, tzinfo=timezone.utc)
EARLIER = CUTOFF - timedelta(days=1)


class VirtualTime:
    """Controllable clock: sleeping advances virtual time, so tests stay instant."""

    def __init__(self, wall):
        self._wall = wall
        self._offset = 0.0

    def clock(self):
        return self._wall + timedelta(seconds=self._offset)

    def monotonic(self):
        return self._offset

    def sleep(self, seconds):
        self._offset += seconds

    def advance(self, seconds):
        self._offset += seconds


@pytest.fixture
def account(tmp_path):
    path = tmp_path / 'holiday.sqlite3'
    clock = VirtualTime(OPEN)
    ledger = HolidayLedger(path, clock=clock.clock, monotonic=clock.monotonic, sleep=clock.sleep)
    ledger.initialize_schema()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('CREATE TABLE employees (userid TEXT PRIMARY KEY NOT NULL, name TEXT,'
                   ' is_disabled INTEGER NOT NULL DEFAULT 0)')
    ledger.register_rule('first', PERIOD, OPEN, CUTOFF, 2)
    return ledger, clock, path


def person(path, userid, disabled=0):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('INSERT INTO employees (userid, name, is_disabled) VALUES (?, ?, ?)',
                   (userid, userid, disabled))


def reject(code, action, *args, **kwargs):
    with pytest.raises(HolidayLedgerError) as err:
        action(*args, **kwargs)
    assert err.value.code == code


def roster(path):
    with closing(sqlite3.connect(path)) as db:
        return {row[0] for row in db.execute('SELECT userid FROM holiday_roster')}


def snapshot_state(path):
    with closing(sqlite3.connect(path)) as db:
        return (
            db.execute('SELECT coverage_through FROM holiday_rules').fetchone()[0],
            db.execute('SELECT count(*) FROM holiday_requests').fetchone()[0],
        )


def test_freeze_snapshots_enabled_employees(account):
    ledger, clock, path = account
    person(path, 'keep')
    person(path, 'second')
    person(path, 'disabled', disabled=1)
    clock.advance(5 * 86400 - 0.5)
    batch = ledger.freeze_at_cutoff('first')
    assert (batch.state, batch.roster_size) == ('granting', 2)
    assert roster(path) == {'keep', 'second'}


def test_freeze_must_start_inside_last_second(account):
    ledger, clock, path = account
    person(path, 'keep')
    clock.advance(5 * 86400 - 30)
    reject('trusted_coverage_missing', ledger.freeze_at_cutoff, 'first')
    assert snapshot_state(path) == (None, 0)
    assert roster(path) == set()
    clock.advance(29.5)
    assert ledger.freeze_at_cutoff('first').roster_size == 1


def test_freeze_after_cutoff_never_backfills(account):
    ledger, clock, path = account
    person(path, 'keep')
    clock.advance(5 * 86400 + 1)
    reject('trusted_coverage_missing', ledger.freeze_at_cutoff, 'first')
    clock.advance(60)
    reject('trusted_coverage_missing', ledger.freeze_at_cutoff, 'first')
    assert snapshot_state(path) == (None, 0)
    assert roster(path) == set()


def test_freeze_includes_a_writer_that_committed_first(account):
    ledger, clock, path = account
    person(path, 'early')
    clock.advance(5 * 86400 - 0.5)
    with closing(sqlite3.connect(path)) as writer:
        writer.execute('BEGIN IMMEDIATE')
        writer.execute("INSERT INTO employees (userid, name, is_disabled) "
                       "VALUES ('committed', 'committed', 0)")
        writer.commit()
    assert ledger.freeze_at_cutoff('first').roster_size == 2
    assert roster(path) == {'early', 'committed'}


def test_freeze_refuses_when_a_writer_holds_the_lock_past_the_cutoff(account):
    ledger, clock, path = account
    person(path, 'held')
    clock.advance(5 * 86400 - 0.5)
    with closing(sqlite3.connect(path)) as writer:
        writer.execute('BEGIN IMMEDIATE')
        writer.execute("INSERT INTO employees (userid, name, is_disabled) "
                       "VALUES ('blocked', 'blocked', 0)")
        clock.advance(1)
        writer.commit()
    reject('trusted_coverage_missing', ledger.freeze_at_cutoff, 'first')
    assert snapshot_state(path) == (None, 0)
    assert roster(path) == set()


def test_freeze_write_failure_rolls_back_and_never_backfills(account):
    ledger, clock, path = account
    person(path, 'keep')
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TRIGGER fail_roster BEFORE INSERT ON holiday_roster "
                   "BEGIN SELECT RAISE(ABORT, 'synthetic fault'); END")
    clock.advance(5 * 86400 - 0.5)
    with pytest.raises(sqlite3.IntegrityError, match='synthetic fault'):
        ledger.freeze_at_cutoff('first')
    assert snapshot_state(path) == (None, 0)
    assert roster(path) == set()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('DROP TRIGGER fail_roster')
    reject('trusted_coverage_missing', ledger.freeze_at_cutoff, 'first')
    assert snapshot_state(path) == (None, 0)


def test_frozen_roster_is_stable(account):
    ledger, clock, path = account
    person(path, 'keep')
    person(path, 'off', disabled=1)
    clock.advance(5 * 86400 - 0.5)
    frozen = ledger.freeze_at_cutoff('first')
    person(path, 'joined-later')
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE employees SET is_disabled = 0 WHERE userid = 'off'")
    clock.advance(120)
    assert ledger.freeze_at_cutoff('first') == frozen
    assert roster(path) == {'keep'}


def test_grant_and_ledger_transitions_after_freeze(account):
    ledger, clock, path = account
    person(path, 'u')
    reject('trusted_coverage_missing', ledger.grant_batch, 'first')
    clock.advance(5 * 86400 - 0.5)
    ledger.freeze_at_cutoff('first')
    reject('grant_in_progress', ledger.reserve, 'wait', 'u', PERIOD, 1)
    granted = ledger.grant_batch('first')
    assert ledger.grant_batch('first') == granted
    assert granted.state == 'granted'
    assert ledger.reserve('one', 'u', PERIOD, 1).allocations == (('first', 1),)
    assert ledger.settle('one').state == 'settled'
    assert ledger.refund('one') == ledger.refund('one')
    assert ledger.settle('one').state == 'refunded'  # settling a refunded request stays idempotent
    assert ledger.reserve('more', 'u', PERIOD, 1).state == 'reserved'
    reject('insufficient_balance', ledger.reserve, 'too-much', 'u', PERIOD, 2)


def test_open_window_reserve_uses_current_enabled_employee(account):
    ledger, _, path = account
    person(path, 'enabled')
    person(path, 'disabled', disabled=1)
    assert ledger.reserve('ok', 'enabled', PERIOD, 1).allocations == (('first', 1),)
    reject('insufficient_balance', ledger.reserve, 'no-row', 'stranger', PERIOD, 1)
    reject('insufficient_balance', ledger.reserve, 'disabled', 'disabled', PERIOD, 1)


def test_rule_retry_and_integer_units(account):
    ledger, clock, _ = account
    clock.advance(5 * 86400 - 0.5)
    ledger.register_rule('first', PERIOD, OPEN, CUTOFF, 2)
    reject('idempotency_conflict', ledger.register_rule, 'first', PERIOD, OPEN, CUTOFF, 3)
    reject('invalid_timestamp', ledger.register_rule, 'naive', PERIOD, OPEN.replace(tzinfo=None), CUTOFF, 2)
    for amount in (0, -1, 1.5, True):
        reject('invalid_half_days', ledger.reserve, 'invalid', 'u', PERIOD, amount)


def test_competing_requests_cannot_overbook(account):
    ledger, _, path = account
    person(path, 'u')
    start = Barrier(2)

    def reserve(key):
        start.wait(timeout=5)
        try:
            return ledger.reserve(key, 'u', PERIOD, 2).state
        except HolidayLedgerError as err:
            return err.code

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(reserve, ['one', 'two'])) == ['insufficient_balance', 'reserved']


def test_read_clock_after_begin_immediate(account, monkeypatch):
    ledger, clock, path = account
    person(path, 'u')
    clock.advance(5 * 86400 - 1)
    began = Event()
    connect = sqlite3.connect

    def observed_connect(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_trace_callback(lambda sql: began.set() if sql == 'BEGIN IMMEDIATE' else None)
        return db

    monkeypatch.setattr(sqlite3, 'connect', observed_connect)
    with ThreadPoolExecutor(1) as pool, closing(connect(path)) as lock:
        lock.execute('BEGIN IMMEDIATE')
        future = pool.submit(ledger.reserve, 'queued', 'u', PERIOD, 1)
        assert began.wait(5)
        clock.advance(1)
        lock.commit()
        reject('trusted_coverage_missing', future.result, timeout=5)


def test_allocation_write_failure_rolls_back_request(account):
    ledger, _, path = account
    person(path, 'u')
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TRIGGER fail_alloc BEFORE INSERT ON holiday_allocations "
                   "BEGIN SELECT RAISE(ABORT, 'synthetic fault'); END")
    with pytest.raises(sqlite3.IntegrityError, match='synthetic fault'):
        ledger.reserve('retry', 'u', PERIOD, 2)
    with closing(sqlite3.connect(path)) as db, db:
        assert db.execute('SELECT count(*) FROM holiday_requests').fetchone()[0] == 0
        db.execute('DROP TRIGGER fail_alloc')
    assert ledger.reserve('retry', 'u', PERIOD, 2).state == 'reserved'


def test_window_closed_at_month_end(account):
    ledger, clock, path = account
    person(path, 'u')
    clock.advance(5 * 86400 - 0.5)
    ledger.freeze_at_cutoff('first')
    ledger.grant_batch('first')
    assert ledger.reserve('month-end', 'u', PERIOD, 2).state == 'reserved'
    clock.advance((NEW_MONTH - clock.clock()).total_seconds())
    reject('window_closed', ledger.reserve, 'closed', 'u', PERIOD, 1)
    ledger.register_rule('jan', '2027-01', NEW_MONTH, NEW_MONTH + timedelta(hours=13), 1)
    reject('insufficient_balance', ledger.reserve, 'no-carry', 'u', '2027-01', 2)
    assert ledger.reserve('jan-only', 'u', '2027-01', 1).allocations == (('jan', 1),)


class Oversleep(VirtualTime):
    """Sleep overshoots the requested duration, as a woken-up thread can."""

    def sleep(self, seconds):
        self._offset += seconds + 5


def test_oversleep_past_budget_never_writes_the_roster(tmp_path):
    path = tmp_path / 'holiday.sqlite3'
    clock = Oversleep(CUTOFF - timedelta(seconds=0.5))
    ledger = HolidayLedger(path, clock=clock.clock, monotonic=clock.monotonic, sleep=clock.sleep)
    ledger.initialize_schema()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('CREATE TABLE employees (userid TEXT PRIMARY KEY NOT NULL, name TEXT,'
                   ' is_disabled INTEGER NOT NULL DEFAULT 0)')
        db.execute("INSERT INTO employees VALUES ('keep', 'keep', 0)")
    ledger.register_rule('first', PERIOD, OPEN, CUTOFF, 2)
    reject('trusted_coverage_missing', ledger.freeze_at_cutoff, 'first')
    assert snapshot_state(path) == (None, 0)
    assert roster(path) == set()


def test_granted_source_is_allocated_before_open_source(account):
    ledger, clock, path = account
    person(path, 'u')
    ledger.register_rule('second', PERIOD, OPEN, LATER, 3)
    clock.advance(5 * 86400 - 0.5)
    ledger.freeze_at_cutoff('first')
    ledger.grant_batch('first')
    clock.advance(1)
    assert ledger.reserve('mix', 'u', PERIOD, 3).allocations == (('first', 2), ('second', 1))


def test_open_source_funds_request_without_waiting_for_unfrozen_batch(account):
    ledger, clock, path = account
    person(path, 'u')
    ledger.register_rule('second', PERIOD, OPEN, LATER, 3)
    clock.advance(5 * 86400 + 1)
    assert ledger.reserve('other', 'u', PERIOD, 2).allocations == (('second', 2),)


def test_mixed_pending_and_unproven_shortfall(account):
    ledger, clock, path = account
    person(path, 'u')
    ledger.register_rule('second', PERIOD, OPEN, EARLIER, 3)
    clock.advance(5 * 86400 - 0.5)
    ledger.freeze_at_cutoff('first')
    clock.advance(1)
    reject('grant_in_progress', ledger.reserve, 'fits-pending', 'u', PERIOD, 2)
    reject('trusted_coverage_missing', ledger.reserve, 'needs-unproven', 'u', PERIOD, 4)
    reject('insufficient_balance', ledger.reserve, 'too-big', 'u', PERIOD, 6)


def test_freeze_holds_the_lock_and_blocks_a_concurrent_writer(tmp_path):
    path = tmp_path / 'holiday.sqlite3'
    clock = VirtualTime(CUTOFF - timedelta(seconds=0.5))
    attempts = []

    def probe(seconds):
        # Called from the wait that runs inside the freeze transaction, after
        # BEGIN IMMEDIATE and before the roster is written: a second connection
        # must be refused with SQLITE_BUSY, deterministically, in this thread.
        clock.sleep(seconds)
        with closing(sqlite3.connect(path, timeout=0.05)) as writer:
            try:
                writer.execute("INSERT INTO employees VALUES ('late', 'late', 0)")
            except sqlite3.OperationalError as err:
                attempts.append((err.sqlite_errorcode, str(err)))
            else:
                attempts.append(('inserted', ''))

    ledger = HolidayLedger(path, clock=clock.clock, monotonic=clock.monotonic, sleep=probe)
    ledger.initialize_schema()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('CREATE TABLE employees (userid TEXT PRIMARY KEY NOT NULL, name TEXT,'
                   ' is_disabled INTEGER NOT NULL DEFAULT 0)')
        db.execute("INSERT INTO employees VALUES ('first', 'first', 0)")
        db.execute('INSERT INTO holiday_rules (holiday_id, period, opens_at, cutoff_at, quota_half_days)'
                   ' VALUES (?, ?, ?, ?, ?)',
                   ('t', '2026-12', (CUTOFF - timedelta(days=1)).isoformat(), CUTOFF.isoformat(), 2))
    batch = ledger.freeze_at_cutoff('t')
    assert [code for code, _ in attempts] == [sqlite3.SQLITE_BUSY], attempts
    assert (batch.state, batch.roster_size) == ('granting', 1)
    assert roster(path) == {'first'}
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT count(*) FROM employees WHERE userid = 'late'").fetchone()[0] == 0
    # The very same writer retries after the freeze commits: the row now lands.
    person(path, 'late')
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT count(*) FROM employees WHERE userid = 'late'").fetchone()[0] == 1
    assert roster(path) == {'first'}
    assert ledger.freeze_at_cutoff('t') == batch
    assert roster(path) == {'first'}


def test_same_instant_rules_freeze_as_one_group(account):
    ledger, clock, path = account
    person(path, 'u')
    ledger.register_rule('twin-a', PERIOD, OPEN, CUTOFF, 2)
    ledger.register_rule('twin-b', PERIOD, OPEN, CUTOFF, 3)
    ledger.register_rule('later', PERIOD, OPEN, LATER, 2)
    clock.advance(5 * 86400 - 0.5)
    assert ledger.freeze_at_cutoff('twin-a').roster_size == 1
    with closing(sqlite3.connect(path)) as db:
        frozen = {row[0] for row in db.execute(
            'SELECT holiday_id FROM holiday_rules WHERE coverage_through IS NOT NULL')}
    assert frozen == {'first', 'twin-a', 'twin-b'}  # same cutoff only, never LATER
    with closing(sqlite3.connect(path)) as db:
        assert {row[0] for row in db.execute(
            "SELECT userid FROM holiday_roster WHERE holiday_id = 'twin-b'")} == {'u'}
    # Every frozen rule can be granted and replayed on its own.
    g1 = ledger.grant_batch('twin-a')
    assert ledger.grant_batch('twin-b').state == 'granted'
    assert ledger.grant_batch('twin-a') == g1
    assert ledger.freeze_at_cutoff('twin-b').state == 'granted'


def test_same_instant_group_write_failure_rolls_back_every_rule(account):
    ledger, clock, path = account
    person(path, 'u')
    ledger.register_rule('twin-b', PERIOD, OPEN, CUTOFF, 3)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TRIGGER fail_twin BEFORE INSERT ON holiday_roster "
                   "WHEN NEW.holiday_id = 'twin-b' BEGIN SELECT RAISE(ABORT, 'synthetic fault'); END")
    clock.advance(5 * 86400 - 0.5)
    with pytest.raises(sqlite3.IntegrityError, match='synthetic fault'):
        ledger.freeze_at_cutoff('first')
    with closing(sqlite3.connect(path)) as db:
        assert db.execute('SELECT count(*) FROM holiday_rules '
                          'WHERE coverage_through IS NOT NULL').fetchone()[0] == 0
    assert roster(path) == set()


def test_freeze_pre_read_maps_an_exclusive_lock_to_missing_evidence(account):
    ledger, clock, path = account
    person(path, 'u')
    clock.advance(5 * 86400 - 0.5)
    started = time.monotonic()
    with closing(sqlite3.connect(path)) as hog:
        hog.execute('BEGIN EXCLUSIVE')
        reject('trusted_coverage_missing', ledger.freeze_at_cutoff, 'first')
        hog.rollback()
    assert time.monotonic() - started < 1.0  # its own 100 ms busy timeout, not the 5 s default
    assert snapshot_state(path) == (None, 0)
    assert roster(path) == set()


def test_freeze_keeps_non_lock_errors_unmapped(account):
    ledger, clock, path = account
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('DROP TABLE employees')
    clock.advance(5 * 86400 - 0.5)
    with pytest.raises(sqlite3.OperationalError, match='no such table'):
        ledger.freeze_at_cutoff('first')
    assert snapshot_state(path) == (None, 0)


def test_availability_matches_reserve_through_cutoff_and_period_end(account):
    ledger, clock, path = account
    person(path, 'u')
    person(path, 'disabled', disabled=1)

    def check(half_days, status, userid='u', period=PERIOD):
        assert ledger.availability(userid, period) == {
            'userid': userid, 'period': period, 'available_half_days': half_days, 'status': status}

    check(0, 'closed', period='2027-01')
    clock.advance(5 * 86400 - 1)
    check(2, 'available')
    check(0, 'exhausted', userid='disabled')
    ledger.reserve('r1', 'u', PERIOD, 1)
    check(1, 'available')
    clock.advance(1)
    check(0, 'coverage_unverified')
    reject('trusted_coverage_missing', ledger.reserve, 'r2', 'u', PERIOD, 1)
    # This fixture has no scheduler: inject a synthetic already-frozen roster.
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE holiday_rules SET coverage_through = cutoff_at")
        db.execute("INSERT INTO holiday_roster VALUES ('first', 'u')")
    check(0, 'grant_in_progress')
    check(0, 'exhausted', userid='disabled')
    reject('grant_in_progress', ledger.reserve, 'r2', 'u', PERIOD, 1)
    ledger.grant_batch('first')
    check(1, 'available')
    ledger.reserve('r2', 'u', PERIOD, 1)
    check(0, 'exhausted')
    clock.advance((NEW_MONTH - CUTOFF).total_seconds())
    check(0, 'closed')


def test_catalog_creation_cutoff_and_idempotent_retry(account):
    ledger, clock, path = account
    person(path, 'u')
    publish = ledger.publish_catalog_rule
    reject('idempotency_conflict', publish, 'other', 'duplicate', '2026-12-10', 2, 1, 'admin')
    assert ledger.catalog() == []
    clock.advance(6 * 86400 - 1)
    args = ('soon', 'near cutoff', '2026-12-11', 0, 1, 'admin')
    entry = publish(*args)
    clock.advance(1)
    assert publish(*args) == entry
    reject('trusted_coverage_missing', ledger.freeze_at_cutoff, 'soon')
    assert roster(path) == set()
    clock.advance(86400)
    boundary = ('boundary', 'at cutoff', '2026-12-12', 1, 2, 'admin')
    reject('window_closed', publish, *boundary)
    clock.advance(1)
    reject('window_closed', publish, *boundary)
    assert publish(*args) == entry
    assert ledger.catalog() == [entry]
    assert len(ledger.schedule_plan()) == 2


def test_catalog_concurrent_same_date_only_publishes_once(account):
    ledger, _, _ = account
    barrier = Barrier(2)

    def publish(holiday_id):
        barrier.wait(timeout=5)
        try:
            return ledger.publish_catalog_rule(holiday_id, 'December holiday', '2026-12-11', 1, 1, 'admin')
        except HolidayLedgerError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(publish, ('a', 'b')))
    assert results.count('idempotency_conflict') == 1
    entry, = ledger.catalog()
    assert entry in results
    assert len(ledger.schedule_plan()) == 2


def test_availability_combines_same_month_but_not_open_neighbor_month(account):
    ledger, _, path = account
    person(path, 'u')
    ledger.publish_catalog_rule('other-dec', 'December holiday', '2026-12-11', 10, 1, 'admin')
    ledger.publish_catalog_rule('jan', 'January holiday', '2027-01-01', 30, 2, 'admin')
    assert ledger.availability('u', PERIOD)['available_half_days'] == 3
    assert ledger.availability('u', '2027-01')['available_half_days'] == 2
    ledger.reserve('r1', 'u', PERIOD, 3)
    assert ledger.availability('u', PERIOD)['status'] == 'exhausted'
    assert ledger.availability('u', '2027-01')['available_half_days'] == 2