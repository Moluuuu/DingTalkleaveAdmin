"""Isolated holiday-comp ledger for a single leave kind.

All amounts are integer half-days. A granted roster is the credit journal; the
available monthly pool is derived from its credits less active allocations.
Batch membership is read once from the shared LA `employees` table at the cutoff
instant and never recomputed; no public-leave or annual-leave table is touched.
"""

from __future__ import annotations

import re
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import date, datetime, time as wall_time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

_BEIJING = ZoneInfo("Asia/Shanghai")
_FREEZE_ACQUIRE_WINDOW = 1.0  # seconds before the cutoff when the write lock must be taken
_FREEZE_WAIT_BUDGET = 1.0  # bounded active waiting, measured on the monotonic clock
_FREEZE_BUSY_TIMEOUT = 0.1  # seconds; the freezing connection only, global settings untouched
_CATALOG_SELECT = """
SELECT holiday_id, name, date, advance_days, quota_half_days, actor_id, period, opens_at, cutoff_at
FROM holiday_catalog JOIN holiday_rules USING (holiday_id)
"""
_SCHEMA = """
CREATE TABLE IF NOT EXISTS holiday_rules (
    holiday_id TEXT PRIMARY KEY NOT NULL,
    period TEXT NOT NULL,
    opens_at TEXT NOT NULL,
    cutoff_at TEXT NOT NULL,
    quota_half_days INTEGER NOT NULL CHECK (quota_half_days > 0),
    coverage_through TEXT,
    granted_at TEXT
);
CREATE INDEX IF NOT EXISTS holiday_rules_period ON holiday_rules(period);
CREATE TABLE IF NOT EXISTS holiday_catalog (
    holiday_id TEXT PRIMARY KEY NOT NULL REFERENCES holiday_rules(holiday_id),
    name TEXT NOT NULL,
    date TEXT NOT NULL UNIQUE,
    advance_days INTEGER NOT NULL CHECK (advance_days >= 0),
    actor_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS holiday_roster (
    holiday_id TEXT NOT NULL REFERENCES holiday_rules(holiday_id),
    userid TEXT NOT NULL,
    PRIMARY KEY (holiday_id, userid)
);
CREATE TABLE IF NOT EXISTS holiday_requests (
    request_id TEXT PRIMARY KEY NOT NULL,
    userid TEXT NOT NULL,
    period TEXT NOT NULL,
    half_days INTEGER NOT NULL CHECK (half_days > 0),
    state TEXT NOT NULL CHECK (state IN ('reserved', 'settled', 'released', 'refunded'))
);
CREATE INDEX IF NOT EXISTS holiday_requests_pool ON holiday_requests(userid, period, state);
CREATE TABLE IF NOT EXISTS holiday_allocations (
    request_id TEXT NOT NULL REFERENCES holiday_requests(request_id),
    holiday_id TEXT NOT NULL REFERENCES holiday_rules(holiday_id),
    half_days INTEGER NOT NULL CHECK (half_days > 0),
    PRIMARY KEY (request_id, holiday_id)
);
"""


class HolidayLedgerError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _timestamp(value: datetime) -> str:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise HolidayLedgerError("invalid_timestamp")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _period_end(period: str) -> str:
    if not isinstance(period, str) or not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", period):
        raise HolidayLedgerError("invalid_period")
    year, month = map(int, period.split("-"))
    if not 1 <= year < 9999:
        raise HolidayLedgerError("invalid_period")
    return _timestamp(datetime(year + (month == 12), month % 12 + 1, 1, tzinfo=_BEIJING))


def _id(value: str) -> None:
    if not isinstance(value, str) or not value or value != value.strip():
        raise HolidayLedgerError("invalid_id")


def _amount(value: int) -> None:
    if type(value) is not int or not 0 < value < 2**63:
        raise HolidayLedgerError("invalid_half_days")


@dataclass(frozen=True)
class Batch:
    holiday_id: str
    state: str
    roster_size: int


@dataclass(frozen=True)
class Receipt:
    request_id: str
    userid: str
    period: str
    half_days: int
    state: str
    allocations: tuple[tuple[str, int], ...]


class HolidayLedger:
    def __init__(self, db_path: Path | str, *, clock: Callable[[], datetime] | None = None,
                 monotonic: Callable[[], float] | None = None, sleep: Callable[[float], None] | None = None):
        self._db_path = db_path
        self._clock = clock if clock is not None else lambda: datetime.now(timezone.utc)
        self._monotonic = monotonic if monotonic is not None else time.monotonic
        self._sleep = sleep if sleep is not None else time.sleep

    def _now(self) -> str:
        return _timestamp(self._clock())

    def _connect(self, timeout: float | None = None) -> sqlite3.Connection:
        db = (sqlite3.connect(self._db_path) if timeout is None
              else sqlite3.connect(self._db_path, timeout=timeout))
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        return db

    def initialize_schema(self) -> None:
        """Explicit test/bootstrap operation; never runs automatically."""
        with closing(self._connect()) as db, db:
            db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA)

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    @contextmanager
    def _read_snapshot(self) -> Iterator[sqlite3.Connection]:
        uri = Path(self._db_path).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            yield db

    def catalog(self) -> list[dict]:
        with self._read_snapshot() as db:
            return [dict(row) for row in db.execute(_CATALOG_SELECT + " ORDER BY date, holiday_id")]

    def publish_catalog_rule(self, holiday_id: str, name: str, holiday_date: str,
                             advance_days: int, quota_half_days: int, actor_id: str) -> dict:
        for value in (holiday_id, name, actor_id):
            _id(value)
        _amount(quota_half_days)
        if (not isinstance(holiday_date, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", holiday_date)
                or type(advance_days) is not int or advance_days < 0):
            raise HolidayLedgerError("invalid_rule")
        try:
            day = date.fromisoformat(holiday_date)
            opens = _timestamp(datetime.combine(day - timedelta(days=advance_days), wall_time(), _BEIJING))
            cutoff = _timestamp(datetime.combine(day, wall_time(13), _BEIJING))
        except (ValueError, OverflowError):
            raise HolidayLedgerError("invalid_rule") from None
        period = holiday_date[:7]
        _period_end(period)
        with self._write() as db:
            old = db.execute(_CATALOG_SELECT + " WHERE holiday_id = ?", (holiday_id,)).fetchone()
            if old:
                if (old["name"], old["date"], old["advance_days"], old["quota_half_days"], old["actor_id"]) != (
                    name, holiday_date, advance_days, quota_half_days, actor_id,
                ):
                    raise HolidayLedgerError("idempotency_conflict")
                return dict(old)
            # A legacy rule already supplying this cutoff must not gain a second credit.
            if db.execute("SELECT 1 FROM holiday_rules WHERE holiday_id = ? OR cutoff_at = ?",
                          (holiday_id, cutoff)).fetchone():
                raise HolidayLedgerError("idempotency_conflict")
            now = self._now()
            if now >= cutoff:
                raise HolidayLedgerError("window_closed")
            self._insert_rule(db, holiday_id, (period, opens, cutoff, quota_half_days))
            db.execute("INSERT INTO holiday_catalog VALUES (?, ?, ?, ?, ?, ?)",
                       (holiday_id, name, holiday_date, advance_days, actor_id, now))
            return dict(db.execute(_CATALOG_SELECT + " WHERE holiday_id = ?", (holiday_id,)).fetchone())

    @staticmethod
    def _insert_rule(db: sqlite3.Connection, holiday_id: str, rule: tuple[str, str, str, int]) -> None:
        db.execute("INSERT INTO holiday_rules (holiday_id, period, opens_at, cutoff_at, quota_half_days) "
                   "VALUES (?, ?, ?, ?, ?)", (holiday_id, *rule))

    def register_rule(self, holiday_id: str, period: str, opens_at: datetime,
                      cutoff_at: datetime, quota_half_days: int) -> None:
        _id(holiday_id)
        _amount(quota_half_days)
        end = _period_end(period)
        opens, cutoff = _timestamp(opens_at), _timestamp(cutoff_at)
        local_cutoff = cutoff_at.astimezone(_BEIJING)
        if not opens < cutoff < end or local_cutoff.strftime("%Y-%m") != period or (
            local_cutoff.hour, local_cutoff.minute, local_cutoff.second, local_cutoff.microsecond
        ) != (13, 0, 0, 0):
            raise HolidayLedgerError("invalid_rule")
        rule = (period, opens, cutoff, quota_half_days)
        with self._write() as db:
            old = db.execute("SELECT period, opens_at, cutoff_at, quota_half_days FROM holiday_rules "
                             "WHERE holiday_id = ?", (holiday_id,)).fetchone()
            if old:
                if tuple(old) != rule:
                    raise HolidayLedgerError("idempotency_conflict")
                return
            if self._now() >= cutoff:
                raise HolidayLedgerError("window_closed")
            if db.execute("SELECT 1 FROM holiday_catalog JOIN holiday_rules USING (holiday_id) "
                          "WHERE cutoff_at = ?", (cutoff,)).fetchone():
                raise HolidayLedgerError("idempotency_conflict")
            self._insert_rule(db, holiday_id, rule)

    @staticmethod
    def _rule(db: sqlite3.Connection, holiday_id: str) -> sqlite3.Row:
        row = db.execute("SELECT * FROM holiday_rules WHERE holiday_id = ?", (holiday_id,)).fetchone()
        if row is None:
            raise HolidayLedgerError("rule_not_found")
        return row

    @staticmethod
    def _batch(db: sqlite3.Connection, rule: sqlite3.Row) -> Batch:
        holiday_id = rule["holiday_id"]
        size = db.execute("SELECT count(*) FROM holiday_roster WHERE holiday_id = ?", (holiday_id,)).fetchone()[0]
        state = "granted" if rule["granted_at"] else "granting" if rule["coverage_through"] else "pending"
        return Batch(holiday_id, state, size)

    @staticmethod
    def _lock_error(exc: sqlite3.OperationalError) -> bool:
        code = getattr(exc, "sqlite_errorcode", None)
        if code is None:
            return "locked" in str(exc).lower() or "busy" in str(exc).lower()
        return (code & 0xFF) in (5, 6)  # SQLITE_BUSY, SQLITE_LOCKED, extended codes included

    def freeze_at_cutoff(self, holiday_id: str) -> Batch:
        """Freeze every rule sharing this cutoff from one employee snapshot.

        The write lock is taken inside the last second before the cutoff and kept
        until after it, so no other transaction can commit in between: all rules
        with the same normalized cutoff are frozen from the set committed by that
        cutoff, in one atomic transaction. Already frozen batches and other
        cutoffs are left alone. Callers supply neither timestamps nor proofs; a
        missed window or a lost lock race leaves the whole group unfrozen.
        """
        _id(holiday_id)
        started = self._monotonic()
        try:
            with closing(self._connect(_FREEZE_BUSY_TIMEOUT)) as db:
                rule = self._rule(db, holiday_id)
                if rule["coverage_through"]:
                    return self._batch(db, rule)
                cutoff = datetime.fromisoformat(rule["cutoff_at"])
        except sqlite3.OperationalError as exc:
            if self._lock_error(exc):
                raise HolidayLedgerError("trusted_coverage_missing") from exc
            raise
        self._await_acquire_window(cutoff, started)
        db = self._connect(_FREEZE_BUSY_TIMEOUT)
        try:
            try:
                db.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                if self._lock_error(exc):
                    raise HolidayLedgerError("trusted_coverage_missing") from exc
                raise
            try:
                rule = self._rule(db, holiday_id)
                if rule["coverage_through"]:
                    return self._batch(db, rule)
                locked_at = self._clock()
                if not cutoff - timedelta(seconds=_FREEZE_ACQUIRE_WINDOW) <= locked_at < cutoff:
                    raise HolidayLedgerError("trusted_coverage_missing")
                self._await_cutoff(cutoff, started)
                frozen_at = self._clock()
                if frozen_at < cutoff:
                    raise HolidayLedgerError("trusted_coverage_missing")
                self._check_budget(started)
                mark = _timestamp(frozen_at)
                group = [row[0] for row in db.execute(
                    "SELECT holiday_id FROM holiday_rules WHERE cutoff_at = ? "
                    "AND coverage_through IS NULL ORDER BY holiday_id", (rule["cutoff_at"],))]
                for member in group:
                    db.execute(
                        "INSERT INTO holiday_roster (holiday_id, userid) "
                        "SELECT ?, userid FROM employees WHERE is_disabled = 0",
                        (member,),
                    )
                    db.execute("UPDATE holiday_rules SET coverage_through = ? WHERE holiday_id = ?",
                               (mark, member))
                batch = self._batch(db, self._rule(db, holiday_id))
                db.commit()
                return batch
            except BaseException:
                db.rollback()
                raise
        finally:
            db.close()

    def _check_budget(self, started: float) -> None:
        # Re-checked after every wake: the wall clock alone never ends a wait,
        # and an overslept budget must stop before the roster is written.
        if self._monotonic() - started > _FREEZE_WAIT_BUDGET:
            raise HolidayLedgerError("trusted_coverage_missing")

    def _await_acquire_window(self, cutoff: datetime, started: float) -> None:
        deadline = cutoff - timedelta(seconds=_FREEZE_ACQUIRE_WINDOW)
        while True:
            self._check_budget(started)
            now = self._clock()
            if now >= cutoff:
                raise HolidayLedgerError("trusted_coverage_missing")
            if now >= deadline:
                return
            remaining = (deadline - now).total_seconds()
            if remaining > _FREEZE_WAIT_BUDGET - (self._monotonic() - started):
                raise HolidayLedgerError("trusted_coverage_missing")
            self._sleep(remaining)

    def _await_cutoff(self, cutoff: datetime, started: float) -> None:
        while True:
            self._check_budget(started)
            now = self._clock()
            if now >= cutoff:
                return
            remaining = (cutoff - now).total_seconds()
            if remaining > _FREEZE_WAIT_BUDGET - (self._monotonic() - started):
                raise HolidayLedgerError("trusted_coverage_missing")
            self._sleep(remaining)

    def grant_batch(self, holiday_id: str) -> Batch:
        with self._write() as db:
            rule = self._rule(db, holiday_id)
            if not rule["coverage_through"]:
                raise HolidayLedgerError("trusted_coverage_missing")
            if not rule["granted_at"]:
                # This atomic state change makes the frozen roster's credits usable.
                db.execute("UPDATE holiday_rules SET granted_at = ? WHERE holiday_id = ?", (self._now(), holiday_id))
            return self._batch(db, self._rule(db, holiday_id))

    @staticmethod
    def _receipt(db: sqlite3.Connection, row: sqlite3.Row) -> Receipt:
        allocations = tuple(tuple(r) for r in db.execute(
            "SELECT holiday_id, half_days FROM holiday_allocations WHERE request_id = ? ORDER BY holiday_id",
            (row["request_id"],),
        ))
        return Receipt(*tuple(row), allocations)


    @staticmethod
    def _pool(db: sqlite3.Connection, userid: str, period: str, now: str, end: str
              ) -> tuple[list[tuple[str, int]], int, int] | None:
        rules = list(db.execute(
            "SELECT * FROM holiday_rules WHERE period = ? AND opens_at <= ? "
            "ORDER BY granted_at IS NULL, cutoff_at, holiday_id", (period, now),
        ))
        if now >= end or not rules:
            return None
        spent = dict(db.execute(
            """SELECT a.holiday_id, sum(a.half_days) FROM holiday_allocations a
               JOIN holiday_requests r USING (request_id)
               WHERE r.userid = ? AND r.period = ? AND r.state IN ('reserved', 'settled')
               GROUP BY a.holiday_id""", (userid, period),
        ))
        roster = {r[0] for r in db.execute(
            "SELECT holiday_id FROM holiday_roster JOIN holiday_rules USING (holiday_id) "
            "WHERE userid = ? AND period = ?", (userid, period),
        )}
        active = db.execute(
            "SELECT 1 FROM employees WHERE userid = ? AND is_disabled = 0", (userid,),
        ).fetchone() is not None
        sources = []
        pending = unproven = 0
        for rule in rules:
            holiday = rule["holiday_id"]
            available = rule["quota_half_days"] - spent.get(holiday, 0)
            if rule["granted_at"]:
                usable = holiday in roster
            elif now < rule["cutoff_at"]:
                usable = active
            else:
                usable = False
                if holiday in roster:
                    pending += available
                elif not rule["coverage_through"]:
                    unproven += available
            if usable and available > 0:
                sources.append((holiday, available))
        return sources, pending, unproven

    def availability(self, userid: str, period: str) -> dict:
        _id(userid)
        end = _period_end(period)
        available = 0
        status = "closed"
        with self._read_snapshot() as db:
            pool = self._pool(db, userid, period, self._now(), end)
            if pool is not None:
                sources, pending, unproven = pool
                available = sum(amount for _, amount in sources)
                if available:
                    status = "available"
                elif pending >= 1:
                    status = "grant_in_progress"
                elif pending + unproven >= 1:
                    status = "coverage_unverified"
                else:
                    status = "exhausted"
        return {"userid": userid, "period": period, "available_half_days": available, "status": status}

    def reserve(self, request_id: str, userid: str, period: str, half_days: int) -> Receipt:
        _id(request_id)
        _id(userid)
        _amount(half_days)
        end = _period_end(period)
        with self._write() as db:
            old = db.execute("SELECT * FROM holiday_requests WHERE request_id = ?", (request_id,)).fetchone()
            if old:
                if (old["userid"], old["period"], old["half_days"]) != (userid, period, half_days):
                    raise HolidayLedgerError("idempotency_conflict")
                return self._receipt(db, old)
            pool = self._pool(db, userid, period, self._now(), end)
            if pool is None:
                raise HolidayLedgerError("window_closed")
            sources, pending, unproven = pool
            left = half_days
            allocations = []
            for holiday, available in sources:
                take = min(left, available)
                allocations.append((request_id, holiday, take))
                left -= take
                if not left:
                    break
            if left:
                if pending >= left:
                    raise HolidayLedgerError("grant_in_progress")
                if pending + unproven >= left:
                    raise HolidayLedgerError("trusted_coverage_missing")
                raise HolidayLedgerError("insufficient_balance")
            db.execute("INSERT INTO holiday_requests VALUES (?, ?, ?, ?, 'reserved')",
                       (request_id, userid, period, half_days))
            db.executemany("INSERT INTO holiday_allocations VALUES (?, ?, ?)", allocations)
            row = db.execute("SELECT * FROM holiday_requests WHERE request_id = ?", (request_id,)).fetchone()
            return self._receipt(db, row)

    def _transition(self, request_id: str, source: str, target: str,
                    expected: tuple[str, str, int] | None = None) -> Receipt:
        _id(request_id)
        if expected is not None:
            userid, period, half_days = expected
            _id(userid)
            _period_end(period)
            _amount(half_days)
        with self._write() as db:
            row = db.execute("SELECT * FROM holiday_requests WHERE request_id = ?", (request_id,)).fetchone()
            if not row:
                raise HolidayLedgerError("reservation_not_found")
            # Identity is immutable: a mismatched tuple may never change state.
            if expected is not None and (row["userid"], row["period"], row["half_days"]) != expected:
                raise HolidayLedgerError("idempotency_conflict")
            state = row["state"]
            if state == target or (target == "settled" and state == "refunded"):
                return self._receipt(db, row)
            if state != source:
                raise HolidayLedgerError("invalid_transition")
            db.execute("UPDATE holiday_requests SET state = ? WHERE request_id = ?", (target, request_id))
            return self._receipt(db, db.execute("SELECT * FROM holiday_requests WHERE request_id = ?",
                                               (request_id,)).fetchone())

    def receipt(self, request_id: str) -> Receipt:
        """Read one receipt without writing anything."""
        _id(request_id)
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM holiday_requests WHERE request_id = ?", (request_id,)).fetchone()
            if not row:
                raise HolidayLedgerError("reservation_not_found")
            return self._receipt(db, row)

    def schedule_plan(self) -> list[dict]:
        """Read-only view of the rules the scheduler has to arrange."""
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT holiday_id, period, cutoff_at, coverage_through, granted_at "
                "FROM holiday_rules ORDER BY cutoff_at, holiday_id",
            ).fetchall()
        return [dict(row) for row in rows]

    def settle(self, request_id: str, *, expected: tuple[str, str, int] | None = None) -> Receipt:
        return self._transition(request_id, "reserved", "settled", expected)

    def release(self, request_id: str, *, expected: tuple[str, str, int] | None = None) -> Receipt:
        return self._transition(request_id, "reserved", "released", expected)

    def refund(self, request_id: str, *, expected: tuple[str, str, int] | None = None) -> Receipt:
        return self._transition(request_id, "settled", "refunded", expected)