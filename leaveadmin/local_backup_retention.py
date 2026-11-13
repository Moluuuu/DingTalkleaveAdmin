"""Bounded, offline retention of leaveAdmin archives (Linux, Asia/Shanghai)."""
from __future__ import annotations

import datetime as dt
import gzip
import hashlib
import json
import os
import re
import signal
import stat
import tarfile
import time
import zlib
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

try:
    import fcntl
except ImportError:  # Importing this module must not load the application stack.
    fcntl = None

SHANGHAI = ZoneInfo("Asia/Shanghai")
KEEP_LATEST = 24
MAX_ARCHIVES = 200
MAX_BYTES = 512 * 1024 * 1024
MAX_SECONDS = 10
_CHUNK_SIZE = 1024 * 1024
_MANIFEST_LIMIT = 64 * 1024
_PACKAGE_NAME = re.compile(r"leaveAdmin-backup-(\d{8}-\d{6})\.tar\.gz", re.ASCII)


class RetentionError(ValueError):
    def __init__(self, message: str, *, deleted: tuple[str, ...] = (), actual_bytes: int = 0):
        super().__init__(message)
        self.deleted = deleted
        self.actual_reclaimed_bytes = actual_bytes


class RetentionLimitError(RetentionError):
    """Exhausting a budget aborts the whole operation, never just one archive."""


@dataclass
class _Budget:
    started: float = field(default_factory=lambda: time.monotonic())
    archives: int = 0
    bytes_read: int = 0

    deleted: list[str] = field(default_factory=list)
    actual_reclaimed_bytes: int = 0
    def check(self):
        if time.monotonic() - self.started >= MAX_SECONDS:
            raise RetentionLimitError("10 second operation limit exceeded")

    def archive(self):
        self.check()
        if self.archives >= MAX_ARCHIVES:
            raise RetentionLimitError("200 archive validation limit exceeded")
        self.archives += 1

    def consume(self, count: int):
        self.check()
        self.bytes_read += count
        if self.bytes_read > MAX_BYTES:
            raise RetentionLimitError("512 MiB decompressed validation limit exceeded")


@contextmanager
def _operation():
    # A real timer also interrupts blocked reads. Without it, fail before touching files.
    if fcntl is None or not all(hasattr(signal, name) for name in ("setitimer", "pthread_sigmask")):
        raise RetentionError("Linux flock, signal masking and a real-time signal timer are required")
    if signal.SIGALRM in signal.pthread_sigmask(signal.SIG_BLOCK, set()):
        raise RetentionError("SIGALRM is already blocked")
    if signal.getitimer(signal.ITIMER_REAL)[0]:
        raise RetentionError("another real-time timer is active")
    budget = _Budget()

    def expired(signum, frame):
        raise RetentionLimitError("10 second operation limit exceeded")

    try:
        previous = signal.signal(signal.SIGALRM, expired)
    except ValueError as exc:
        raise RetentionError("retention must run in the main thread") from exc
    try:
        signal.setitimer(signal.ITIMER_REAL, MAX_SECONDS)
        yield budget
    except RetentionError as exc:
        if budget.deleted:
            raise RetentionError(
                str(exc), deleted=tuple(budget.deleted),
                actual_bytes=budget.actual_reclaimed_bytes,
            ) from exc
        raise
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def _now(now: dt.datetime | None) -> dt.datetime:
    now = dt.datetime.now(SHANGHAI) if now is None else now
    if not isinstance(now, dt.datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise RetentionError("now must be a timezone-aware datetime")
    return now.astimezone(SHANGHAI)


def _file_state(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_mode)


def _directory_state(directory: Path) -> tuple[int, int]:
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or directory.resolve(strict=True) != directory:
        raise RetentionError("directory and its parents must be real, normalized directories")
    return info.st_dev, info.st_ino


@contextmanager
def _locked_directory(directory: Path):
    identity = _directory_state(directory)
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(descriptor)
        if (info.st_dev, info.st_ino) != identity:
            raise RetentionError("backup directory changed while opening")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RetentionError("backup directory is locked by another retention operation") from exc
        yield descriptor, identity
    finally:
        os.close(descriptor)


@dataclass(frozen=True)
class LocalArchive:
    name: str
    timestamp: dt.datetime
    state: tuple[int, ...]
    reasons: tuple[str, ...] = ()

    @property
    def size_bytes(self) -> int:
        return self.state[2]

    def as_dict(self) -> dict:
        return {"name": self.name, "timestamp": self.timestamp.isoformat(),
                "size_bytes": self.size_bytes, "reasons": list(self.reasons), "validated": True}


@dataclass(frozen=True)
class RetentionPlan:
    directory: Path
    directory_state: tuple[int, int]
    now: dt.datetime = field(compare=False)
    inventory: tuple[tuple[str, tuple[int, ...]], ...]
    retained: tuple[LocalArchive, ...]
    to_delete: tuple[LocalArchive, ...]
    skipped: tuple[tuple[str, str], ...]
    blocked_reasons: tuple[str, ...]
    validated_archives: int = field(compare=False)
    validated_bytes: int = field(compare=False)

    @property
    def estimated_reclaimed_bytes(self) -> int:
        return sum(item.size_bytes for item in self.to_delete)

    def as_dict(self, *, mode: str = "preview", deleted: tuple[str, ...] = (), actual_bytes: int = 0) -> dict:
        return {
            "mode": mode, "directory": str(self.directory), "timezone": "Asia/Shanghai",
            "now": self.now.isoformat(), "keep_latest": KEEP_LATEST,
            "deletion_allowed": not self.blocked_reasons,
            "blocked_reasons": list(self.blocked_reasons),
            "retained": [item.as_dict() for item in self.retained],
            "to_delete": [item.as_dict() for item in self.to_delete],
            "skipped": [{"name": name, "reason": reason} for name, reason in self.skipped],
            "deleted": list(deleted),
            "estimated_reclaimed_bytes": self.estimated_reclaimed_bytes,
            "actual_reclaimed_bytes": actual_bytes,
            "validation": {"archives": self.validated_archives, "decompressed_bytes": self.validated_bytes},
            "limits": {"archives": MAX_ARCHIVES, "decompressed_bytes": MAX_BYTES, "seconds": MAX_SECONDS},
        }


class _BoundedReader:
    def __init__(self, stream, budget: _Budget):
        self.stream = stream
        self.budget = budget

    def read(self, size: int = -1) -> bytes:
        self.budget.check()
        count = min(_CHUNK_SIZE, MAX_BYTES - self.budget.bytes_read + 1)
        if size >= 0:
            count = min(count, size)
        data = self.stream.read(count)
        self.budget.consume(len(data))
        return data


def _inventory(descriptor: int, budget: _Budget) -> tuple[tuple[str, tuple[int, ...]], ...]:
    items = []
    with os.scandir(descriptor) as entries:
        for entry in entries:
            budget.check()
            items.append((entry.name, _file_state(entry.stat(follow_symlinks=False))))
    return tuple(sorted(items, reverse=True))


def _inspect_archive(descriptor: int, item: LocalArchive, budget: _Budget):
    budget.archive()
    if item.size_bytes > MAX_BYTES:
        raise RetentionLimitError("archive exceeds the 512 MiB input limit")
    handle_fd = os.open(item.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=descriptor)
    with os.fdopen(handle_fd, "rb") as handle:
        if _file_state(os.fstat(handle.fileno())) != item.state:
            raise RetentionError("archive changed while opening")
        manifest = None
        db_hash = None
        db_size = 0
        seen: set[str] = set()
        with gzip.GzipFile(fileobj=handle, mode="rb") as compressed:
            bounded = _BoundedReader(compressed, budget)
            with tarfile.open(fileobj=bounded, mode="r|") as archive:
                for member in archive:
                    budget.check()
                    if member.name not in {"admin.db", "manifest.json"} or member.name in seen:
                        raise RetentionError("unexpected or duplicate archive member")
                    if not member.isfile() or member.issparse():
                        raise RetentionError("archive members must be regular, non-sparse files")
                    if member.name == "manifest.json" and member.size > _MANIFEST_LIMIT:
                        raise RetentionError("manifest exceeds 64 KiB")
                    if member.size > MAX_BYTES:
                        raise RetentionLimitError("archive member exceeds 512 MiB")
                    seen.add(member.name)
                    stream = archive.extractfile(member)
                    if stream is None:
                        raise RetentionError("unreadable archive member")
                    with stream:
                        if member.name == "manifest.json":
                            manifest = json.loads(stream.read(_MANIFEST_LIMIT + 1).decode("utf-8"))
                        else:
                            digest = hashlib.sha256()
                            while chunk := stream.read(_CHUNK_SIZE):
                                budget.check()
                                digest.update(chunk)
                                db_size += len(chunk)
                            db_hash = digest.hexdigest()
            # Drain through the bounded reader to verify CRC/truncation and bound padding.
            # Streaming tar stops at its first end block; only zero padding may follow.
            stream = archive.fileobj
            while chunk := stream.read(_CHUNK_SIZE):
                budget.check()
                if any(chunk):
                    raise RetentionError("non-zero data after tar end marker")
        if _file_state(os.fstat(handle.fileno())) != item.state:
            raise RetentionError("archive changed while reading")
    if _file_state(os.stat(item.name, dir_fd=descriptor, follow_symlinks=False)) != item.state:
        raise RetentionError("archive was replaced while reading")
    if seen != {"admin.db", "manifest.json"} or not isinstance(manifest, dict):
        raise RetentionError("missing database or object manifest")
    if (manifest.get("service") != "leaveAdmin"
            or type(manifest.get("version")) is not int or manifest["version"] != 1
            or manifest.get("db_file") != "admin.db"
            or type(manifest.get("db_size")) is not int or manifest["db_size"] != db_size
            or db_size == 0 or manifest.get("db_sha256") != db_hash):
        raise RetentionError("manifest identity, database size or SHA-256 mismatch")


def _plan(directory: Path, descriptor: int, identity: tuple[int, int], now: dt.datetime,
          budget: _Budget) -> RetentionPlan:
    inventory = _inventory(descriptor, budget)
    named: list[LocalArchive] = []
    valid: list[LocalArchive] = []
    skipped: list[tuple[str, str]] = []
    for name, state in inventory:
        budget.check()
        match = _PACKAGE_NAME.fullmatch(name)
        if match is None:
            skipped.append((name, "unrecognized filename; preserved"))
            continue
        try:
            timestamp = dt.datetime.strptime(match[1], "%Y%m%d-%H%M%S").replace(tzinfo=SHANGHAI)
        except ValueError:
            skipped.append((name, "invalid filename timestamp; preserved"))
            continue
        if timestamp > now:
            skipped.append((name, "future filename timestamp; preserved"))
            continue
        item = LocalArchive(name, timestamp, state)
        named.append(item)
        if len(named) > MAX_ARCHIVES:
            raise RetentionLimitError("200 archive scan limit exceeded")
        if not stat.S_ISREG(state[5]):
            skipped.append((name, "not a regular file; links and directories are preserved"))
            continue
        try:
            _inspect_archive(descriptor, item, budget)
            valid.append(item)
        except RetentionLimitError:
            raise
        except (OSError, ValueError, tarfile.TarError, EOFError, zlib.error, RecursionError) as exc:
            skipped.append((name, f"validation failed; preserved: {type(exc).__name__}: {exc}"))

    valid_names = {item.name for item in valid}
    # Strict filenames in the descending inventory are Shanghai timestamp order, never mtime.
    # Select the window before checking validity: older good archives cannot replace bad keepers.
    keep_names = {item.name for item in named[:KEEP_LATEST]}
    freshest = named[:3]
    blocked = []
    if len(freshest) < 3:
        blocked.append("at least three recent archives are required")
    elif now - freshest[0].timestamp > dt.timedelta(hours=2):
        blocked.append("the newest archive is older than two hours")
    elif any(item.name not in valid_names for item in freshest):
        blocked.append("the newest three archives must all validate")
    if not keep_names <= valid_names:
        blocked.append(f"all of the newest {KEEP_LATEST} archives must validate; older archives cannot replace them")
    fresh_names = {item.name for item in freshest}
    retained, candidates = [], []
    for item in valid:
        if item.name in keep_names:
            reasons = [f"newest_{KEEP_LATEST}_by_filename"]
            if item.name in fresh_names:
                reasons.append("newest_three_safety")
            retained.append(LocalArchive(item.name, item.timestamp, item.state, tuple(reasons)))
        else:
            candidates.append(LocalArchive(item.name, item.timestamp, item.state,
                                           (f"outside_newest_{KEEP_LATEST}_by_filename",)))
    budget.check()
    if _directory_state(directory) != identity or _inventory(descriptor, budget) != inventory:
        raise RetentionError("backup directory changed while planning")
    return RetentionPlan(directory, identity, now, inventory, tuple(retained), tuple(candidates),
                         tuple(skipped), tuple(blocked), budget.archives, budget.bytes_read)


def plan_local_retention(directory: str | Path, *, now: dt.datetime | None = None) -> RetentionPlan:
    """Preview only; an injected clock must be aware. No files are written."""
    directory = Path(directory).absolute()
    now = _now(now)
    try:
        with _operation() as budget, _locked_directory(directory) as (descriptor, identity):
            return _plan(directory, descriptor, identity, now, budget)
    except OSError as exc:
        raise RetentionError(f"cannot inspect backup directory: {exc}") from exc

def _delete(plan: RetentionPlan, descriptor: int, budget: _Budget) -> tuple[str, ...]:
    if plan.blocked_reasons:
        raise RetentionError("; ".join(plan.blocked_reasons))
    try:
        for candidate in plan.to_delete:
            budget.check()
            # Keepers and all remaining inventory entries must still match the validated snapshot.
            expected = tuple(entry for entry in plan.inventory if entry[0] not in budget.deleted)
            if _inventory(descriptor, budget) != expected:
                raise RetentionError("backup directory or validation group changed before deletion")
            if _directory_state(plan.directory) != plan.directory_state:
                raise RetentionError("backup directory was replaced")
            info = os.stat(candidate.name, dir_fd=descriptor, follow_symlinks=False)
            if _file_state(info) != candidate.state:
                raise RetentionError("archive changed before deletion")
            previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM})
            try:
                os.unlink(candidate.name, dir_fd=descriptor)
                budget.deleted.append(candidate.name)
                budget.actual_reclaimed_bytes += candidate.size_bytes
            finally:
                signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
    except (OSError, RetentionError) as exc:
        raise RetentionError(
            f"retention stopped: {exc}", deleted=tuple(budget.deleted),
            actual_bytes=budget.actual_reclaimed_bytes,
        ) from exc
    return tuple(budget.deleted)


def apply_local_retention(plan: RetentionPlan, *, now: dt.datetime | None = None) -> tuple[str, ...]:
    """Lock, fully revalidate and compare a prior plan, then delete verified candidates."""
    try:
        with _operation() as budget, _locked_directory(plan.directory) as (descriptor, identity):
            current = _plan(plan.directory, descriptor, identity, _now(now), budget)
            if current != plan:
                raise RetentionError("backup directory or retention decisions changed; create a new plan")
            return _delete(current, descriptor, budget)
    except OSError as exc:
        raise RetentionError(f"cannot apply retention: {exc}") from exc


def run_local_retention(directory: str | Path, *, apply: bool = False,
                        now: dt.datetime | None = None) -> dict:
    """One CLI run shares one lock and one 200/512 MiB/10 s budget."""
    mode = "apply" if apply else "preview"
    plan = None
    try:
        budget = None
        directory = Path(directory).absolute()
        now = _now(now)
        with _operation() as budget, _locked_directory(directory) as (descriptor, identity):
            plan = _plan(directory, descriptor, identity, now, budget)
            deleted = _delete(plan, descriptor, budget) if apply else ()
            actual_bytes = budget.actual_reclaimed_bytes
            return plan.as_dict(mode=mode, deleted=deleted, actual_bytes=actual_bytes)
    except (OSError, RetentionError) as exc:
        error = exc if isinstance(exc, RetentionError) else RetentionError(str(exc))
        completed_deleted = tuple(budget.deleted) if budget is not None else error.deleted
        actual_bytes = budget.actual_reclaimed_bytes if budget is not None else error.actual_reclaimed_bytes
        report = plan.as_dict(mode=mode, deleted=completed_deleted, actual_bytes=actual_bytes) if plan else {
            "mode": mode, "directory": str(directory), "timezone": "Asia/Shanghai",
            "keep_latest": KEEP_LATEST,
            "deleted": list(completed_deleted), "estimated_reclaimed_bytes": 0,
            "actual_reclaimed_bytes": actual_bytes,
        }
        report.update(error=str(error), deletion_allowed=False)
        return report
