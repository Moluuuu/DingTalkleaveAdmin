"""Holiday-comp scheduling over a synthetic temporary SQLite and a fake scheduler."""
import asyncio
import logging
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from leaveadmin import holiday_schedule
from leaveadmin.holiday_ledger import HolidayLedger

CUTOFF = datetime(2027, 1, 10, 5, tzinfo=timezone.utc)
OPEN = CUTOFF - timedelta(days=5)
PERIOD = '2027-01'
STAMP = CUTOFF.isoformat(timespec="seconds")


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


class FakeScheduler:
    def __init__(self, *job_ids):
        self.jobs = {}
        self.added = []
        for job_id in job_ids:
            self.add_job(lambda: None, None, id=job_id)

    def get_jobs(self):
        return list(self.jobs.values())

    def get_job(self, job_id):
        return self.jobs.get(job_id)

    def add_job(self, func, trigger, args=(), id=None, name=None,
                replace_existing=False, misfire_grace_time=None):
        self.added.append(id)
        self.jobs[id] = SimpleNamespace(id=id, func=func, trigger=trigger, args=args)

    def remove_job(self, job_id):
        self.jobs.pop(job_id, None)


class Recorder(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


@pytest.fixture
def store(tmp_path):
    path = tmp_path / 'schedule.db'
    clock = VirtualTime(OPEN)
    ledger = HolidayLedger(path, clock=clock.clock, monotonic=clock.monotonic, sleep=clock.sleep)
    ledger.initialize_schema()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('CREATE TABLE employees (userid TEXT PRIMARY KEY NOT NULL, name TEXT,'
                   ' is_disabled INTEGER NOT NULL DEFAULT 0)')
        db.execute("INSERT INTO employees VALUES ('u1', 'u1', 0)")
    return ledger, clock, path


def roster(path):
    with closing(sqlite3.connect(path)) as db:
        return db.execute('SELECT count(*) FROM holiday_roster').fetchone()[0]


def frozen(path):
    with closing(sqlite3.connect(path)) as db:
        return [row[0] for row in db.execute(
            'SELECT holiday_id FROM holiday_rules WHERE coverage_through IS NOT NULL'
            ' ORDER BY holiday_id')]


def test_disabled_switch_leaves_only_foreign_jobs(monkeypatch):
    monkeypatch.delenv('LEAVEADMIN_HOLIDAY_LEDGER', raising=False)
    monkeypatch.setenv('LEAVEADMIN_AUTH_PASSWORD', 'synthetic-admin')
    from leaveadmin import scheduler as scheduler_module

    fake = FakeScheduler('7', holiday_schedule.job_id(CUTOFF))
    assert asyncio.run(scheduler_module.reload_holiday_jobs(fake)) == 0
    assert set(fake.jobs) == {'7'}


def test_plan_groups_same_cutoff_and_ignores_nothing_else(store):
    ledger, _, path = store
    ledger.register_rule('h1', PERIOD, OPEN, CUTOFF, 2)
    ledger.register_rule('h2', PERIOD, OPEN, CUTOFF, 2)
    ledger.register_rule('later', PERIOD, OPEN, CUTOFF + timedelta(days=1), 2)
    steps = holiday_schedule.plan_from_db(path, now=OPEN)
    freezes = {step.cutoff: step.holiday_ids for step in steps if step.kind == 'freeze'}
    assert freezes[CUTOFF] == ('h1', 'h2')
    assert freezes[CUTOFF + timedelta(days=1)] == ('later',)


def test_arranged_job_is_one_shot_inside_the_horizon(store):
    step = holiday_schedule.Step('freeze', CUTOFF, ('h1', 'h2'))
    jobs, immediate = holiday_schedule.wanted_jobs([step], now=CUTOFF - timedelta(hours=1))
    assert list(jobs) == [holiday_schedule.job_id(CUTOFF)]
    assert jobs[holiday_schedule.job_id(CUTOFF)] == CUTOFF - holiday_schedule.FREEZE_LEAD
    assert immediate == []
    far_jobs, _ = holiday_schedule.wanted_jobs([step], now=CUTOFF - timedelta(days=3))
    assert far_jobs == {}


def test_freeze_then_grant_covers_the_whole_cutoff_group(store):
    ledger, clock, path = store
    ledger.register_rule('h1', PERIOD, OPEN, CUTOFF, 2)
    ledger.register_rule('h2', PERIOD, OPEN, CUTOFF, 2)
    clock.advance((CUTOFF - timedelta(seconds=0.5) - clock.clock()).total_seconds())
    steps = holiday_schedule.plan_from_db(path, now=clock.clock())
    results = holiday_schedule.execute(ledger, steps)
    assert sorted(result['state'] for result in results) == ['granted', 'granted']
    assert frozen(path) == ['h1', 'h2']
    assert roster(path) == 2
    # A duplicate trigger must not re-screen or double-grant.
    assert holiday_schedule.execute(ledger, steps) == [
        {'kind': 'grant', 'holiday_id': 'h1', 'state': 'granted'},
        {'kind': 'grant', 'holiday_id': 'h2', 'state': 'granted'},
    ]
    assert roster(path) == 2


def test_missed_cutoff_is_reported_and_never_frozen(store):
    ledger, _, path = store
    ledger.register_rule('h1', PERIOD, OPEN, CUTOFF, 2)
    recorder = Recorder()
    log = logging.getLogger('holiday-schedule-missed')
    log.addHandler(recorder)
    log.setLevel(logging.ERROR)
    try:
        now = CUTOFF + timedelta(seconds=1)
        seen = set()
        steps = holiday_schedule.plan_from_db(path, now=now)
        results = holiday_schedule.execute(ledger, steps, seen=seen, log=log)
        assert results == [{'kind': 'missed', 'cutoff': STAMP,
                            'reason': 'cutoff_missed_without_freeze'}]
        assert frozen(path) == []
        assert roster(path) == 0
        holiday_schedule.execute(ledger, steps, seen=seen, log=log)  # repeat: no second line
        assert len([line for line in recorder.lines if 'holiday_cutoff_missed' in line]) == 1
    finally:
        log.removeHandler(recorder)


def test_restart_resumes_only_ungranted_rules(store):
    ledger, clock, path = store
    ledger.register_rule('h1', PERIOD, OPEN, CUTOFF, 2)
    ledger.register_rule('h2', PERIOD, OPEN, CUTOFF, 2)
    clock.advance((CUTOFF - timedelta(seconds=0.5) - clock.clock()).total_seconds())
    ledger.freeze_at_cutoff('h1')
    ledger.grant_batch('h1')  # simulated crash between the two grants
    steps = holiday_schedule.plan_from_db(path, now=clock.clock())
    assert steps == [holiday_schedule.Step('grant', CUTOFF, ('h2',))]
    assert holiday_schedule.execute_from_db(path, steps) == [
        {'kind': 'grant', 'holiday_id': 'h2', 'state': 'granted'}]
    assert holiday_schedule.plan_from_db(path, now=clock.clock()) == []


def test_existing_cron_jobs_survive_a_holiday_reload(store, monkeypatch):
    ledger, clock, path = store
    ledger.register_rule('h1', PERIOD, OPEN, CUTOFF, 2)
    monkeypatch.setenv('LEAVEADMIN_AUTH_PASSWORD', 'synthetic-admin')
    from leaveadmin import scheduler as scheduler_module

    with closing(sqlite3.connect(path)) as db, db:
        db.execute('CREATE TABLE scheduled_tasks (id INTEGER PRIMARY KEY, name TEXT,'
                   ' task_type TEXT, cron_expr TEXT, config TEXT, enabled INTEGER)')
        db.execute("INSERT INTO scheduled_tasks VALUES (7, 'backup', 'backup', '0 3 * * *', '{}', 1)")
    monkeypatch.setattr(scheduler_module, 'DB_PATH', path)
    monkeypatch.setenv('LEAVEADMIN_HOLIDAY_LEDGER', '1')
    fake = FakeScheduler('7')
    clock.advance((CUTOFF - timedelta(hours=1) - clock.clock()).total_seconds())
    assert asyncio.run(scheduler_module.reload_holiday_jobs(fake, now=clock.clock())) == 1
    assert set(fake.jobs) == {'7', holiday_schedule.job_id(CUTOFF)}
    assert asyncio.run(scheduler_module.reload_jobs(fake)) == 1  # cron reload keeps both
    assert set(fake.jobs) == {'7', holiday_schedule.job_id(CUTOFF)}


def test_reload_is_idempotent_and_picks_up_new_cutoffs(store, monkeypatch):
    ledger, clock, path = store
    ledger.register_rule('h1', PERIOD, OPEN, CUTOFF, 2)
    monkeypatch.setenv('LEAVEADMIN_AUTH_PASSWORD', 'synthetic-admin')
    from leaveadmin import scheduler as scheduler_module

    monkeypatch.setattr(scheduler_module, 'DB_PATH', path)
    monkeypatch.setenv('LEAVEADMIN_HOLIDAY_LEDGER', '1')
    fake = FakeScheduler()
    now = CUTOFF - timedelta(days=1)
    assert asyncio.run(scheduler_module.reload_holiday_jobs(fake, now=now)) == 1
    first = set(fake.jobs)
    assert first == {holiday_schedule.job_id(CUTOFF)}
    # Repeated reloads must not register a second copy of the same cutoff.
    assert asyncio.run(scheduler_module.reload_holiday_jobs(fake, now=now)) == 1
    assert set(fake.jobs) == first
    # A rule registered later at another cutoff becomes its own one-shot job.
    ledger.register_rule('later', PERIOD, OPEN, CUTOFF + timedelta(days=1), 2)
    assert asyncio.run(scheduler_module.reload_holiday_jobs(fake, now=now)) == 2
    assert set(fake.jobs) == {holiday_schedule.job_id(CUTOFF),
                              holiday_schedule.job_id(CUTOFF + timedelta(days=1))}


def _scheduler_module(monkeypatch, path):
    monkeypatch.setenv('LEAVEADMIN_AUTH_PASSWORD', 'synthetic-admin')
    from leaveadmin import scheduler as module

    monkeypatch.setattr(module, 'DB_PATH', path)
    monkeypatch.setenv('LEAVEADMIN_HOLIDAY_LEDGER', '1')
    return module


def test_slow_cron_read_leaves_the_loop_free(monkeypatch):
    release = threading.Event()
    entered = threading.Event()

    def slow_read():
        entered.set()
        release.wait(5)
        return []

    monkeypatch.setenv('LEAVEADMIN_AUTH_PASSWORD', 'synthetic-admin')
    from leaveadmin import scheduler as module
    monkeypatch.setattr(module, 'get_tasks', slow_read)
    outcome = {}

    async def scenario():
        fake = FakeScheduler()
        waiting = asyncio.create_task(module.reload_jobs(fake))
        ticked = []

        async def ticker():
            await asyncio.sleep(0.2)
            ticked.append(True)

        asyncio.create_task(ticker())
        await waiting
        await asyncio.sleep(0)
        return ticked

    def runner():
        try:
            outcome['value'] = asyncio.run(scenario())
        except BaseException as exc:  # noqa: BLE001 - surfaced below
            outcome['error'] = exc

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    assert entered.wait(2), 'the cron read never started'
    time.sleep(0.3)  # a read on the event loop could not let this coroutine tick
    release.set()
    thread.join(5)
    assert not thread.is_alive(), 'event loop stayed blocked by the synchronous read'
    assert 'error' not in outcome, outcome.get('error')
    assert outcome['value'] == [True]


def test_refresh_keeps_an_arranged_one_shot(store, monkeypatch):
    ledger, clock, path = store
    ledger.register_rule('h1', PERIOD, OPEN, CUTOFF, 2)
    module = _scheduler_module(monkeypatch, path)
    fake = FakeScheduler()
    now = CUTOFF - timedelta(days=1)
    assert asyncio.run(module.reload_holiday_jobs(fake, now=now)) == 1
    arranged = fake.jobs[holiday_schedule.job_id(CUTOFF)]
    assert asyncio.run(module.reload_holiday_jobs(fake, now=now)) == 1
    assert fake.jobs[holiday_schedule.job_id(CUTOFF)] is arranged
    assert fake.added == [holiday_schedule.job_id(CUTOFF)]


def test_late_discovery_still_goes_through_a_one_shot(store, monkeypatch):
    ledger, clock, path = store
    ledger.register_rule('h1', PERIOD, OPEN, CUTOFF, 2)
    module = _scheduler_module(monkeypatch, path)
    fake = FakeScheduler()
    late = CUTOFF - timedelta(seconds=0.2)  # first seen inside the freeze window
    assert asyncio.run(module.reload_holiday_jobs(fake, now=late)) == 1
    arranged = fake.jobs[holiday_schedule.job_id(CUTOFF)]
    assert arranged.trigger.run_date == late  # due now, but still a job
    assert frozen(path) == []  # the refresh itself never froze the batch


def test_missed_cutoff_is_never_frozen_by_a_refresh(store, monkeypatch):
    ledger, clock, path = store
    ledger.register_rule('h1', PERIOD, OPEN, CUTOFF, 2)
    module = _scheduler_module(monkeypatch, path)
    fake = FakeScheduler()
    assert asyncio.run(module.reload_holiday_jobs(fake, now=CUTOFF + timedelta(seconds=1))) == 0
    assert fake.jobs == {}
    assert frozen(path) == []
    assert roster(path) == 0