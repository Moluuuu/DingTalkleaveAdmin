"""Offline Linux checks; every write/unlink is inside TemporaryDirectory."""
from __future__ import annotations

import datetime as dt
import gzip
import hashlib
import io
import json
import os
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from leaveadmin import local_backup_retention as retention

CLI = Path(__file__).resolve().parents[1] / "scripts" / "retain_local_backups.py"
NOW = dt.datetime(2026, 11, 15, 12, tzinfo=retention.SHANGHAI)


@unittest.skipUnless(retention.fcntl is not None and hasattr(signal, "setitimer") and hasattr(signal, "pthread_sigmask"), "requires Linux flock/timer")
class LocalBackupRetentionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="leaveadmin-retention-test-")
        self.addCleanup(temporary.cleanup)
        self.tmp_path = Path(temporary.name).resolve()
        self.backups = self.tmp_path / "backups"
        self.backups.mkdir()

    def _package(self, age=0, *, hour=12, at=None, metadata=None, members=None):
        stamp = at or (NOW - dt.timedelta(days=age)).replace(hour=hour)
        path = self.backups / f"leaveAdmin-backup-{stamp:%Y%m%d-%H%M%S}.tar.gz"
        payload = f"synthetic database {stamp}".encode()
        manifest = {"service": "leaveAdmin", "version": 1, "db_file": "admin.db",
                    "db_size": len(payload), "db_sha256": hashlib.sha256(payload).hexdigest()}
        manifest.update(metadata or {})
        contents = members if members is not None else [
            ("admin.db", payload), ("manifest.json", json.dumps(manifest).encode())]
        with tarfile.open(path, "w:gz") as archive:
            for name, data in contents:
                member = tarfile.TarInfo(name)
                if data is None:
                    member.type = tarfile.SYMTYPE
                    member.linkname = "../outside.db"
                    archive.addfile(member)
                else:
                    member.size = len(data)
                    archive.addfile(member, io.BytesIO(data))
        return path

    def _fresh(self, count=24):
        return [self._package(at=NOW - dt.timedelta(hours=age)) for age in range(count)]

    def _plan(self, **kwargs):
        return retention.plan_local_retention(self.backups, now=kwargs.pop("now", NOW), **kwargs)

    def _apply(self, plan=None):
        return retention.apply_local_retention(plan or self._plan(), now=NOW)

    def _run(self, apply=False):
        return retention.run_local_retention(self.backups, apply=apply, now=NOW)

    def _cli(self, *args):
        return subprocess.run([sys.executable, "-B", str(CLI), "--directory", str(self.backups), *args],
                              cwd=self.tmp_path, capture_output=True, text=True, check=False)

    def test_24_25_boundary_filename_order_and_preview_no_writes(self):
        fresh = self._fresh()
        plan = self._plan()
        self.assertFalse(plan.blocked_reasons)
        self.assertEqual([item.name for item in plan.retained], [path.name for path in fresh])
        self.assertEqual(plan.to_delete, ())
        self.assertEqual(self._run(apply=True)["deleted"], [])
        oldest = self._package(at=NOW - dt.timedelta(hours=24))
        for index, path in enumerate([*fresh, oldest]):
            os.utime(path, (10000 + index, 10000 + index))
        before = {path.name: path.read_bytes() for path in self.backups.iterdir()}
        plan = self._plan()
        self.assertFalse(plan.blocked_reasons)
        self.assertEqual([item.name for item in plan.retained], [path.name for path in fresh])
        self.assertEqual([item.name for item in plan.to_delete], [oldest.name])
        self.assertEqual(plan.estimated_reclaimed_bytes, oldest.stat().st_size)
        report = self._run()
        self.assertEqual(report["keep_latest"], 24)
        self.assertEqual(report["deleted"], [])
        self.assertEqual({path.name: path.read_bytes() for path in self.backups.iterdir()}, before)
        self.assertTrue(all(item.reasons for item in (*plan.retained, *plan.to_delete)))

    def test_shanghai_timezone_aware_clock_and_future_exclusion(self):
        # UTC 16:00 is the next Shanghai day, regardless of the process TZ.
        now_utc = dt.datetime(2026, 11, 15, 16, tzinfo=dt.timezone.utc)
        self._fresh(3)
        self._package(at=now_utc.astimezone(retention.SHANGHAI))
        path = self._package(at=dt.datetime(2026, 11, 2, 23, tzinfo=retention.SHANGHAI))
        future = self._package(at=dt.datetime(2026, 11, 16, 1, tzinfo=retention.SHANGHAI))
        plan = self._plan(now=now_utc)
        entry = next(item for item in plan.retained if item.name == path.name)
        self.assertIn("newest_24_by_filename", entry.reasons)
        self.assertFalse(plan.blocked_reasons)
        self.assertEqual(plan.now.hour, 0)
        self.assertIn(future.name, dict(plan.skipped))
        for now in (NOW.replace(tzinfo=None), "2026-11-15"):
            with self.subTest(now=now), self.assertRaises(retention.RetentionError):
                self._plan(now=now)

    def test_apply_bytes_and_idempotency(self):
        fresh = self._fresh()
        expired = self._package(365)
        older = self._package(20)
        expected_bytes = expired.stat().st_size + older.stat().st_size
        report = self._run(apply=True)
        self.assertNotIn("error", report)
        self.assertEqual(set(report["deleted"]), {expired.name, older.name})
        self.assertEqual(report["estimated_reclaimed_bytes"], expected_bytes)
        self.assertEqual(report["actual_reclaimed_bytes"], expected_bytes)
        self.assertTrue(all(path.exists() for path in fresh))
        self.assertEqual(len(list(self.backups.iterdir())), 24)
        second = self._run(apply=True)
        self.assertEqual(second["deleted"], [])
        self.assertEqual(second["actual_reclaimed_bytes"], 0)

    def test_three_fresh_archives_gate_empty_insufficient_and_corrupt(self):
        for case in ("empty", "two", "corrupt_first", "corrupt_third"):
            with self.subTest(case=case), tempfile.TemporaryDirectory(dir=self.tmp_path) as directory:
                previous = self.backups
                self.backups = Path(directory)
                try:
                    originals = []
                    if case == "two":
                        originals = self._fresh(2)
                    elif case.startswith("corrupt"):
                        originals = self._fresh()
                        index = 0 if case == "corrupt_first" else 2
                        originals[index].write_bytes(b"corrupt keeper; older valid files cannot mask it")
                        originals.append(self._package(400))
                    report = self._run(apply=True)
                    self.assertIn("error", report)
                    self.assertFalse(report["deletion_allowed"])
                    self.assertEqual(report["deleted"], [])
                    self.assertEqual(report["actual_reclaimed_bytes"], 0)
                    self.assertTrue(all(path.exists() for path in originals))
                finally:
                    self.backups = previous

    def test_latest_archive_must_be_within_two_hours(self):
        for delay, blocked in ((dt.timedelta(hours=2), False),
                               (dt.timedelta(hours=2, seconds=1), True)):
            with self.subTest(delay=delay), tempfile.TemporaryDirectory(dir=self.tmp_path) as directory:
                previous = self.backups
                self.backups = Path(directory)
                try:
                    for age in range(24):
                        self._package(at=NOW - delay - dt.timedelta(hours=age))
                    expired = self._package(400)
                    report = self._run(apply=True)
                    self.assertEqual("error" in report, blocked)
                    if blocked:
                        self.assertEqual(report["deleted"], [])
                        self.assertTrue(expired.exists())
                    else:
                        self.assertEqual(report["deleted"], [expired.name])
                        self.assertFalse(expired.exists())
                finally:
                    self.backups = previous

    def test_bad_keeper_cannot_be_replaced_by_older_valid_archive(self):
        for index in (3, 23):
            with self.subTest(index=index), tempfile.TemporaryDirectory(dir=self.tmp_path) as directory:
                previous = self.backups
                self.backups = Path(directory)
                try:
                    packages = self._fresh(25)
                    packages[index].write_bytes(b"invalid keeper beyond newest three")
                    older = self._package(400)
                    plan = self._plan()
                    self.assertTrue(plan.blocked_reasons)
                    self.assertEqual(len(plan.retained), 23)
                    self.assertNotIn(packages[24].name, {item.name for item in plan.retained})
                    self.assertEqual({item.name for item in plan.to_delete}, {packages[24].name, older.name})
                    report = self._run(apply=True)
                    self.assertIn("newest 24", report["error"])
                    self.assertEqual(report["deleted"], [])
                    self.assertEqual(report["actual_reclaimed_bytes"], 0)
                    self.assertTrue(all(path.exists() for path in [*packages, older]))
                finally:
                    self.backups = previous

    def test_fewer_than_24_valid_archives_have_no_calendar_expiry(self):
        packages = [self._package(age) for age in (0, 14, 400)]
        report = self._run(apply=True)
        self.assertNotIn("error", report)
        self.assertEqual(report["deleted"], [])
        self.assertEqual({item["name"] for item in report["retained"]}, {path.name for path in packages})

    def test_manifest_and_archive_failures_are_preserved(self):
        self._fresh()
        metadata = [{"service": "other"}, {"version": True}, {"version": 2},
                    {"db_file": "other.db"}, {"db_size": True}, {"db_size": 999},
                    {"db_sha256": "0" * 64}]
        invalid = [self._package(30 + index, metadata=value) for index, value in enumerate(metadata)]
        variants = [[("../admin.db", b"synthetic")], [("admin.db", None)], [("admin.db", b"db")],
                    [("admin.db", b"a"), ("admin.db", b"b")],
                    [("admin.db", b"db"), ("manifest.json", b"[]")],
                    [("admin.db", b"db"), ("manifest.json", b"not-json")],
                    [("manifest.json", b" " * (64 * 1024 + 1))],
                    [("admin.db", b"db"), ("manifest.json", b"[" * 20000 + b"0" + b"]" * 20000)]]
        invalid += [self._package(50 + index, members=members) for index, members in enumerate(variants)]
        crc_bad = self._package(80)
        damaged = bytearray(crc_bad.read_bytes())
        damaged[-8] ^= 1
        crc_bad.write_bytes(damaged)
        invalid.append(crc_bad)
        deflate_bad = self._package(81)
        damaged = bytearray(gzip.compress(gzip.decompress(deflate_bad.read_bytes())))
        damaged[10] = 0x06  # Reserved DEFLATE block type.
        deflate_bad.write_bytes(damaged)
        invalid.append(deflate_bad)
        report = self._run(apply=True)
        self.assertNotIn("error", report)
        self.assertEqual({item["name"] for item in report["skipped"]}, {path.name for path in invalid})
        self.assertTrue(all(path.exists() for path in invalid))
        self.assertFalse((self.tmp_path / "admin.db").exists())
        self.assertFalse((self.tmp_path / "outside.db").exists())

    def test_nonzero_data_after_tar_end_marker_is_rejected(self):
        self._fresh()
        expired = self._package(400)
        trailing = io.BytesIO()
        with tarfile.open(fileobj=trailing, mode="w") as archive:
            member = tarfile.TarInfo("unexpected.txt")
            member.size = 1
            archive.addfile(member, io.BytesIO(b"x"))
        raw_tar = gzip.decompress(expired.read_bytes())
        expired.write_bytes(gzip.compress(raw_tar + trailing.getvalue()))
        report = self._run(apply=True)
        self.assertNotIn("error", report)
        self.assertIn(expired.name, {item["name"] for item in report["skipped"]})
        self.assertTrue(expired.exists())

    def test_unknown_partial_nested_and_symlink_entries_are_preserved(self):
        fresh = self._fresh()
        expired = self._package(400)
        link = self.backups / "leaveAdmin-backup-20200101-120000.tar.gz"
        link.symlink_to(expired)
        future = self._package(at=NOW + dt.timedelta(hours=1))
        ignored = [self.backups / "unrelated", self.backups / (expired.name + ".part"),
                   self.backups / "leaveAdmin-backup-20261301-120000.tar.gz"]
        for path in ignored:
            path.write_bytes(b"unrelated synthetic data")
        nested = self.backups / "nested"
        nested.mkdir()
        (nested / expired.name).write_bytes(expired.read_bytes())
        report = self._run(apply=True)
        self.assertNotIn("error", report)
        self.assertEqual(report["deleted"], [expired.name])
        self.assertTrue(link.is_symlink())
        self.assertTrue(future.exists())
        self.assertEqual({item["name"] for item in report["retained"]}, {path.name for path in fresh})
        self.assertTrue(all(path.exists() for path in ignored))
        self.assertTrue((nested / expired.name).exists())

    def test_nonregular_keeper_blocks_deletion(self):
        for kind in ("symlink", "directory"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory(dir=self.tmp_path) as directory:
                previous = self.backups
                self.backups = Path(directory)
                try:
                    self._fresh(23)
                    older = self._package(400)
                    stamp = NOW - dt.timedelta(hours=23)
                    keeper = self.backups / f"leaveAdmin-backup-{stamp:%Y%m%d-%H%M%S}.tar.gz"
                    if kind == "symlink":
                        keeper.symlink_to(older)
                    else:
                        keeper.mkdir()
                    report = self._run(apply=True)
                    self.assertIn("newest 24", report["error"])
                    self.assertEqual(report["deleted"], [])
                    self.assertIn(keeper.name, {item["name"] for item in report["skipped"]})
                    self.assertTrue(older.exists())
                    self.assertTrue(keeper.exists())
                finally:
                    self.backups = previous

    def test_directory_validation_and_missing_directory_no_creation(self):
        missing = self.tmp_path / "missing"
        regular = self.tmp_path / "file"
        regular.write_bytes(b"synthetic")
        link = self.tmp_path / "linked"
        link.symlink_to(self.backups, target_is_directory=True)
        child = self.backups / "child"
        child.mkdir()
        for directory in (missing, regular, link, link / "child", self.backups / ".." / "backups"):
            with self.subTest(directory=directory), self.assertRaises(retention.RetentionError):
                retention.plan_local_retention(directory, now=NOW)
        self.assertFalse(missing.exists())

    def test_old_plan_mutation_addition_and_new_date_abort(self):
        fresh = self._fresh()
        expired = self._package(400)
        plan = self._plan()
        fresh[0].write_bytes(b"changed newest keeper")
        with self.assertRaises(retention.RetentionError):
            self._apply(plan)
        self._package(0)
        plan = self._plan()
        self._package(5)
        with self.assertRaises(retention.RetentionError):
            self._apply(plan)
        plan = self._plan()
        with self.assertRaises(retention.RetentionError):
            retention.apply_local_retention(plan, now=NOW + dt.timedelta(days=20))
        self.assertTrue(expired.exists())

    def test_nonblocking_flock_conflict_no_lock_file(self):
        self._fresh()
        expired = self._package(400)
        descriptor = os.open(self.backups, os.O_RDONLY | os.O_DIRECTORY)
        try:
            retention.fcntl.flock(descriptor, retention.fcntl.LOCK_EX | retention.fcntl.LOCK_NB)
            report = self._run(apply=True)
            self.assertIn("locked", report["error"])
            cli = self._cli("--apply")
            self.assertNotEqual(cli.returncode, 0)
            self.assertIn("locked", json.loads(cli.stdout)["error"])
        finally:
            os.close(descriptor)
        self.assertTrue(expired.exists())
        self.assertEqual(len(list(self.backups.iterdir())), 25)

    def test_200_archive_limit_aborts_before_unlink(self):
        self._fresh(3)
        for age in range(20, 218):  # 201 total recognized archives.
            self._package(age)
        report = self._run(apply=True)
        self.assertIn("200 archive", report["error"])
        self.assertEqual(report["deleted"], [])
        self.assertEqual(len(list(self.backups.iterdir())), 201)

    def test_cumulative_decompressed_limit_aborts_and_bounds_gzip_padding(self):
        self._fresh(3)
        expired = self._package(400)
        with patch.object(retention, "MAX_BYTES", 25 * 1024):
            report = self._run(apply=True)
        self.assertIn("512 MiB", report["error"])
        self.assertEqual(report["deleted"], [])
        self.assertTrue(expired.exists())
        bomb = self._package(300)
        bomb.write_bytes(gzip.compress(b"\0" * (300 * 1024)))
        with patch.object(retention, "MAX_BYTES", 100 * 1024):
            report = self._run(apply=True)
        self.assertIn("512 MiB", report["error"])
        self.assertEqual(report["deleted"], [])
        self.assertTrue(bomb.exists())

    def test_real_timer_interrupts_blocked_validation_and_restores_handler(self):
        self._fresh()
        expired = self._package(400)
        previous = signal.getsignal(signal.SIGALRM)
        with patch.object(retention, "MAX_SECONDS", 0.03), \
                patch.object(retention, "_inventory", side_effect=lambda *args: time.sleep(0.2)):
            report = self._run(apply=True)
        self.assertIn("second operation limit", report["error"])
        self.assertEqual(report["deleted"], [])
        self.assertTrue(expired.exists())
        self.assertEqual(signal.getsignal(signal.SIGALRM), previous)
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0))

    def test_unlink_failure_and_mid_apply_keeper_mutation_report_partial_bytes(self):
        fresh = self._fresh()
        first = self._package(400)
        second = self._package(401)
        first_bytes = first.stat().st_size
        unlink = os.unlink

        def fail_second(name, *, dir_fd):
            if name == second.name:
                raise PermissionError("synthetic failure")
            unlink(name, dir_fd=dir_fd)

        with patch.object(retention.os, "unlink", side_effect=fail_second):
            report = self._run(apply=True)
        self.assertIn("error", report)
        self.assertEqual(report["deleted"], [first.name])
        self.assertEqual(report["actual_reclaimed_bytes"], first_bytes)
        self.assertTrue(second.exists())
        first = self._package(400)

        def change_keeper(name, *, dir_fd):
            unlink(name, dir_fd=dir_fd)
            fresh[0].write_bytes(b"concurrent keeper replacement")

        with patch.object(retention.os, "unlink", side_effect=change_keeper):
            report = self._run(apply=True)
        self.assertIn("validation group changed", report["error"])
        self.assertEqual(report["deleted"], [first.name])
        self.assertTrue(second.exists())

    def test_timeout_after_unlink_reports_completed_delete(self):
        self._fresh()
        expired = self._package(400)
        expected_bytes = expired.stat().st_size
        unlink = os.unlink

        def unlink_then_signal(name, *, dir_fd):
            unlink(name, dir_fd=dir_fd)
            signal.raise_signal(signal.SIGALRM)

        with patch.object(retention.os, "unlink", side_effect=unlink_then_signal):
            report = self._run(apply=True)
        self.assertIn("error", report)
        self.assertEqual(report["deleted"], [expired.name])
        self.assertEqual(report["actual_reclaimed_bytes"], expected_bytes)
        self.assertFalse(expired.exists())

    def test_cli_required_directory_default_preview_explicit_apply_and_json(self):
        # Real current clock is used by the CLI; test archives stay isolated.
        current = dt.datetime.now(retention.SHANGHAI).replace(microsecond=0)
        fresh = [self._package(at=current - dt.timedelta(hours=age)) for age in range(24)]
        old = self._package(at=current - dt.timedelta(days=400))
        before = {path.name: path.read_bytes() for path in self.backups.iterdir()}
        for flags in ((), ("--preview",)):
            result = self._cli(*flags)
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(result.stdout)
            self.assertEqual(report["mode"], "preview")
            self.assertEqual(report["keep_latest"], 24)
            self.assertEqual(report["deleted"], [])
            self.assertEqual(report["actual_reclaimed_bytes"], 0)
            self.assertEqual(report["to_delete"][0]["name"], old.name)
            self.assertEqual({path.name: path.read_bytes() for path in self.backups.iterdir()}, before)
        for flags in (("--apply", "--preview"), ("--keep", "1"), ("--backup-dir", str(self.backups))):
            result = self._cli(*flags)
            self.assertEqual(result.returncode, 2)
            self.assertEqual(json.loads(result.stderr)["deleted"], [])
            self.assertTrue(old.exists())
        missing = subprocess.run([sys.executable, "-B", str(CLI), "--apply"],
                                 cwd=self.tmp_path, capture_output=True, text=True)
        self.assertEqual(missing.returncode, 2)
        self.assertIn("--directory", json.loads(missing.stderr)["error"])
        result = self._cli("--apply")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)["deleted"], [old.name])
        self.assertTrue(all(path.exists() for path in fresh))


if __name__ == "__main__":
    unittest.main()
