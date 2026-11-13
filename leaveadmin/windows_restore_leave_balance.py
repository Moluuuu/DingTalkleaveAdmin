"""LA本地灾难恢复工具：默认校验/预览，显式确认后恢复完整 SQLite 快照。

执行前必须停止 LA 服务及所有数据库访问者；不查询人员、不合并业务数据。
"""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from uuid import uuid4

from leaveadmin import dingpan_backup


REQUIRED_TABLES = ("employees", "leave_balances", "balance_transactions")


class ConfirmationRequired(RuntimeError):
    """恢复尚未得到显式确认。"""


def _open_readonly(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)


def _check_integrity(conn: sqlite3.Connection) -> None:
    if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("SQLite 完整性校验失败")


def _inspect_database(conn: sqlite3.Connection) -> dict:
    _check_integrity(conn)
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    missing = set(REQUIRED_TABLES) - tables
    if missing:
        raise ValueError("备份缺少必要表: " + ", ".join(sorted(missing)))
    return {
        "table_count": len(tables),
        "row_counts": {
            table: conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
            for table in REQUIRED_TABLES
        },
    }


def _same_file(source: Path, target: Path) -> bool:
    return source == target or (target.exists() and source.samefile(target))


def _target_state(target: Path) -> tuple | None:
    if target.is_symlink():
        raise ValueError("目标不能是符号链接")
    # 不能把旧 WAL/热日志留给新快照，也不删除或盲拷贝这些文件。
    for suffix in ("-wal", "-shm", "-journal"):
        if Path(str(target) + suffix).exists():
            raise ValueError("目标存在 SQLite 日志文件；请先停止 LA 服务并正常关闭所有数据库连接")
    if not target.exists():
        return None
    if not target.is_file():
        raise ValueError("目标必须是 SQLite 文件路径")
    stat = target.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def _snapshot(source: sqlite3.Connection, destination: Path) -> None:
    """通过 SQLite backup API 纳入已提交 WAL，产出可独立替换的完整快照。"""
    with closing(sqlite3.connect(str(destination))) as output:
        source.backup(output)
        output.execute("PRAGMA journal_mode=DELETE")
        _check_integrity(output)
    with destination.open("rb") as output_file:
        os.fsync(output_file.fileno())


def restore(
    db_path: str | Path,
    target_db_path: str | Path,
    *,
    execute: bool = False,
    confirm_restore: bool = False,
) -> dict:
    """恢复本地完整快照；默认不写目标库，已有目标先保存可回退快照。"""
    if not str(db_path).strip() or not str(target_db_path).strip():
        raise ValueError("必须显式指定源数据库和 LA 本地目标 SQLite 路径")
    source = Path(db_path).expanduser().resolve(strict=True)
    target_input = Path(target_db_path).expanduser().absolute()
    if target_input.is_symlink():
        raise ValueError("目标不能是符号链接")
    target = target_input.resolve()
    if _same_file(source, target):
        raise ValueError("源数据库与目标不能是同一文件")
    if not target.parent.is_dir():
        raise ValueError("目标父目录不存在")
    initial_state = _target_state(target)
    if execute and not confirm_restore:
        raise ConfirmationRequired("恢复必须显式确认；请先停止 LA 服务及所有数据库访问者")

    with closing(_open_readonly(source)) as source_conn:
        # 预览计数和实际 backup 使用同一个 SQLite 读取快照。
        source_conn.execute("BEGIN")
        report = {
            "dry_run": not execute,
            "executed": False,
            "source_db": str(source),
            "target_db": str(target),
            "target_exists": initial_state is not None,
            "rollback_backup": None,
            **_inspect_database(source_conn),
        }
        if not execute:
            return report

        # 与目标同目录，只有完整、已校验快照准备好后才原子替换。
        staged = target.with_name(target.name + f".restore-{uuid4().hex}.db")
        _snapshot(source_conn, staged)
        if initial_state is not None:
            rollback = target.with_name(target.name + f".pre-restore-{uuid4().hex}.db")
            with closing(_open_readonly(target)) as original:
                _snapshot(original, rollback)
            report["rollback_backup"] = str(rollback)
        if _target_state(target) != initial_state:
            raise RuntimeError("目标在准备恢复期间发生变化；已拒绝替换，请停止所有数据库访问者")
        os.replace(staged, target)
        report["executed"] = True
        return report


def restore_from_backup_file(
    backup_path: str | Path,
    target_db_path: str | Path,
    *,
    work_dir: str | Path | None = None,
    execute: bool = False,
    confirm_restore: bool = False,
) -> dict:
    """复用现有包校验/解包，再恢复到调用者明确选择的本地 SQLite。"""
    package = Path(backup_path).expanduser().resolve(strict=True)
    if not str(target_db_path).strip():
        raise ValueError("必须显式指定 LA 本地目标 SQLite 路径")
    if _same_file(package, Path(target_db_path).expanduser().resolve()):
        raise ValueError("备份包与目标不能是同一文件")
    if execute and not confirm_restore:
        raise ConfirmationRequired("恢复必须显式确认；请先停止 LA 服务及所有数据库访问者")
    verification = dingpan_backup.verify_backup_package(package)
    if not verification.get("ok"):
        raise dingpan_backup.BackupError(verification.get("error") or "备份包校验失败")
    if work_dir is not None:
        Path(work_dir).mkdir(parents=True, exist_ok=True)
    # 独立解包目录，绝不覆盖既有源库/工作文件；失败产物保留供核查。
    extracted_dir = Path(tempfile.mkdtemp(prefix="leaveadmin-restore-", dir=work_dir))
    extracted = dingpan_backup.extract_backup_package(package, extracted_dir)
    if dingpan_backup.sha256_file(extracted["db_path"]) != extracted["manifest"].get("db_sha256"):
        raise dingpan_backup.BackupError("解包后的数据库校验失败")
    report = restore(
        extracted["db_path"], target_db_path,
        execute=execute, confirm_restore=confirm_restore,
    )
    report["manifest"] = extracted["manifest"]
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="LA本地灾难恢复工具；默认仅校验/预览，不写目标库")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--backup-file", help="已下载的 LA 备份包 .tar.gz")
    source.add_argument("--db", help="本地 SQLite 快照；不联网、不自动合并")
    parser.add_argument("--target-db", required=True, help="显式指定 LA 本地 SQLite 目标路径")
    parser.add_argument("--work-dir", help="备份包解包工作目录")
    parser.add_argument("--execute", action="store_true", help="实际恢复（必须先停止 LA 服务）")
    parser.add_argument("--confirm-restore", action="store_true", help="确认已停止 LA 服务并接受完整快照覆盖")
    args = parser.parse_args(argv)
    kwargs = {"execute": args.execute, "confirm_restore": args.confirm_restore}
    try:
        if args.backup_file:
            report = restore_from_backup_file(
                args.backup_file, args.target_db, work_dir=args.work_dir, **kwargs,
            )
        else:
            report = restore(args.db, args.target_db, **kwargs)
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        parser.exit(1, f"恢复未完成: {exc}\n")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
