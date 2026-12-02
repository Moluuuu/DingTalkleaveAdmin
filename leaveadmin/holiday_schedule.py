"""Automatic holiday-comp scheduling: freeze at the cutoff, then grant per rule.

Only rules already registered in the ledger produce work. The caller arranges one
one-shot job per normalized cutoff; this module never treats a polling loop as a
trigger, never re-screens a frozen roster, and never reconstructs a batch whose
cutoff has passed. Logs carry holiday ids and timestamps only — no employee data.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from leaveadmin.holiday_ledger import HolidayLedger, HolidayLedgerError

LOG = logging.getLogger(__name__)
ENABLE_ENV = "LEAVEADMIN_HOLIDAY_LEDGER"
JOB_PREFIX = "holiday-freeze-"
FREEZE_LEAD = timedelta(seconds=0.5)
HORIZON = timedelta(days=2)  # arrange at most two days ahead; every reload drops stale ids


def enabled() -> bool:
    return os.getenv(ENABLE_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Step:
    kind: str  # 'freeze' | 'grant' | 'missed'
    cutoff: datetime
    holiday_ids: tuple[str, ...]


def plan(rules, *, now: datetime) -> list[Step]:
    """Group registered rules by normalized cutoff and decide what is due."""
    groups: dict[datetime, list] = {}
    for row in rules:
        groups.setdefault(datetime.fromisoformat(row["cutoff_at"]), []).append(row)
    steps = []
    for cutoff in sorted(groups):
        rows = sorted(groups[cutoff], key=lambda row: row["holiday_id"])
        ids = tuple(row["holiday_id"] for row in rows)
        if all(row["coverage_through"] for row in rows):
            # Frozen groups are never re-screened; only incomplete grants remain.
            pending = tuple(row["holiday_id"] for row in rows if not row["granted_at"])
            if pending:
                steps.append(Step("grant", cutoff, pending))
            continue
        if cutoff <= now:
            steps.append(Step("missed", cutoff, ids))
            continue
        steps.append(Step("freeze", cutoff, ids))
    return steps


def plan_from_db(db_path: Path | str, *, now: datetime) -> list[Step]:
    return plan(HolidayLedger(db_path).schedule_plan(), now=now)


def freeze_run_at(cutoff: datetime, *, now: datetime) -> datetime:
    at = cutoff - FREEZE_LEAD
    return at if at > now else now


def job_id(cutoff: datetime) -> str:
    return JOB_PREFIX + cutoff.astimezone(timezone.utc).isoformat(timespec="seconds")


def wanted_jobs(steps, *, now: datetime) -> tuple[dict[str, datetime], list[Step]]:
    """Split steps into one-shot jobs to arrange and work to run straight away."""
    jobs: dict[str, datetime] = {}
    immediate: list[Step] = []
    for step in steps:
        if step.kind != "freeze":
            immediate.append(step)
            continue
        if step.cutoff - now > HORIZON:
            continue
        # A freeze is always handed to a one-shot job, even when discovered late:
        # the refresh never freezes inline and never has to pre-empt a pending job.
        jobs[job_id(step.cutoff)] = freeze_run_at(step.cutoff, now=now)
    return jobs, immediate


def drop_jobs(scheduler, keep=frozenset()) -> int:
    removed = 0
    for job in list(scheduler.get_jobs()):
        if job.id.startswith(JOB_PREFIX) and job.id not in keep:
            scheduler.remove_job(job.id)
            removed += 1
    return removed


def execute(ledger: HolidayLedger, steps, *, seen: set[str] | None = None,
            log=LOG) -> list[dict]:
    """Run the given steps in order. Freezing is followed by granting the group."""
    seen = set() if seen is None else seen
    results: list[dict] = []
    for step in steps:
        stamp = step.cutoff.astimezone(timezone.utc).isoformat(timespec="seconds")
        if step.kind == "missed":
            if stamp not in seen:
                seen.add(stamp)
                log.error("holiday_cutoff_missed cutoff=%s holidays=%s code=cutoff_missed_without_freeze",
                          stamp, ",".join(step.holiday_ids))
            results.append({"kind": "missed", "cutoff": stamp, "reason": "cutoff_missed_without_freeze"})
            continue
        if step.kind == "freeze":
            try:
                ledger.freeze_at_cutoff(step.holiday_ids[0])
            except HolidayLedgerError as exc:
                log.warning("holiday_freeze_refused cutoff=%s holidays=%s code=%s",
                            stamp, ",".join(step.holiday_ids), exc.code)
                results.append({"kind": "freeze", "cutoff": stamp, "reason": exc.code})
                continue
        for holiday_id in step.holiday_ids:
            try:
                receipt = ledger.grant_batch(holiday_id)
            except HolidayLedgerError as exc:
                log.warning("holiday_grant_refused holiday=%s code=%s", holiday_id, exc.code)
                results.append({"kind": "grant", "holiday_id": holiday_id, "reason": exc.code})
                continue
            results.append({"kind": "grant", "holiday_id": holiday_id, "state": receipt.state})
    return results


def execute_from_db(db_path: Path | str, steps, *, seen: set[str] | None = None,
                    log=LOG) -> list[dict]:
    return execute(HolidayLedger(db_path), steps, seen=seen, log=log)