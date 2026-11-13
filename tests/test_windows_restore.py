"""LA 本地快照恢复：全部使用 tmp_path，任何实际网络连接均拒绝。"""
import ast
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tarfile

import pytest

from leaveadmin import dingpan_backup as db_mod
from leaveadmin import windows_restore_leave_balance as wr


@pytest.fixture(autouse=True)
def refuse_network(monkeypatch):
    def refused(*args, **kwargs):
        raise AssertionError("本地恢复测试禁止实际网络")
    monkeypatch.setattr("socket.socket.connect", refused)
    monkeypatch.setattr("urllib.request.urlopen", refused)


def database_contents(path):
    with closing(sqlite3.connect(str(path))) as conn:
        return {
            "dump": list(conn.iterdump()),
            "user_version": conn.execute("PRAGMA user_version").fetchone(),
            "application_id": conn.execute("PRAGMA application_id").fetchone(),
        }


@pytest.fixture
def backup_package(sample_db, tmp_path):
    # 不改变公休 schema/算法，同时证明额外的表、索引、视图、触发器也完整保留。
    with closing(sqlite3.connect(str(sample_db))) as conn:
        conn.executescript("""
            CREATE TABLE local_settings (key TEXT PRIMARY KEY, value TEXT);
            INSERT INTO local_settings VALUES ('marker', 'original snapshot');
            CREATE INDEX settings_value_idx ON local_settings(value);
            CREATE VIEW settings_view AS SELECT * FROM local_settings;
            CREATE TRIGGER settings_insert AFTER INSERT ON local_settings
                BEGIN UPDATE local_settings SET value=upper(new.value) WHERE key=new.key; END;
            PRAGMA user_version=17;
            PRAGMA application_id=1234;
        """)
        conn.commit()
    return db_mod.create_backup_package(sample_db, tmp_path / "packages")


def test_package_verification_and_extraction(backup_package, sample_db, tmp_path):
    verification = db_mod.verify_backup_package(backup_package["path"])
    assert verification["ok"] is True
    extracted = db_mod.extract_backup_package(backup_package["path"], tmp_path / "extracted")
    assert extracted["manifest"] == verification["manifest"]
    assert db_mod.sha256_file(extracted["db_path"]) == verification["manifest"]["db_sha256"]
    assert database_contents(extracted["db_path"]) == database_contents(sample_db)


@pytest.mark.parametrize("existing", [False, True])
def test_default_dry_run_does_not_write_target(backup_package, tmp_path, existing):
    target = tmp_path / "local.db"
    if existing:
        target.write_bytes(b"existing target is untouched by preview")
    before = target.read_bytes() if existing else None
    report = wr.restore_from_backup_file(backup_package["path"], target, work_dir=tmp_path / "work")
    assert report["dry_run"] is True
    assert report["executed"] is False
    assert report["rollback_backup"] is None
    assert report["row_counts"] == {"employees": 3, "leave_balances": 3, "balance_transactions": 2}
    assert report["manifest"] == backup_package["manifest"]
    assert (target.read_bytes() if target.exists() else None) == before
    assert not list(tmp_path.glob("local.db.*"))


def test_execute_without_confirmation_refuses(backup_package, sample_db, tmp_path):
    target = tmp_path / "local.db"
    with pytest.raises(wr.ConfirmationRequired):
        wr.restore_from_backup_file(backup_package["path"], target, execute=True)
    with pytest.raises(wr.ConfirmationRequired):
        wr.restore(sample_db, target, execute=True)
    assert not target.exists()
    assert not list(tmp_path.glob("local.db.*"))


def test_restore_preserves_all_data_and_schema(backup_package, sample_db, tmp_path):
    target = tmp_path / "local.db"
    source_hash = db_mod.sha256_file(sample_db)
    package_hash = db_mod.sha256_file(backup_package["path"])
    report = wr.restore_from_backup_file(
        backup_package["path"], target, work_dir=tmp_path / "work",
        execute=True, confirm_restore=True,
    )
    assert report["executed"] is True
    assert report["dry_run"] is False
    assert report["rollback_backup"] is None
    assert database_contents(target) == database_contents(sample_db)
    assert db_mod.sha256_file(sample_db) == source_hash
    assert db_mod.sha256_file(backup_package["path"]) == package_hash
    with closing(sqlite3.connect(str(target))) as conn:
        assert conn.execute("SELECT is_disabled FROM employees WHERE userid='u003'").fetchone() == (1,)
        assert conn.execute("SELECT balance FROM leave_balances WHERE userid='u002'").fetchone() == (425,)
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)


def create_old_target(target):
    with closing(sqlite3.connect(str(target))) as conn:
        conn.execute("CREATE TABLE previous_state (value TEXT)")
        conn.execute("INSERT INTO previous_state VALUES ('rollback marker')")
        conn.commit()
    return database_contents(target)


def test_existing_target_has_recoverable_backup(backup_package, sample_db, tmp_path):
    target = tmp_path / "local.db"
    previous = create_old_target(target)
    report = wr.restore_from_backup_file(backup_package["path"], target, execute=True, confirm_restore=True)
    assert report["executed"] is True
    assert database_contents(report["rollback_backup"]) == previous
    assert database_contents(target) == database_contents(sample_db)


@pytest.mark.parametrize("damage", ["checksum", "sqlite", "missing_table", "invalid_archive"])
def test_bad_backup_does_not_damage_target(backup_package, tmp_path, damage):
    target = tmp_path / "local.db"
    create_old_target(target)
    previous = target.read_bytes()
    broken = tmp_path / "broken.tar.gz"
    if damage == "invalid_archive":
        broken.write_bytes(b"not an archive")
    else:
        extracted = db_mod.extract_backup_package(backup_package["path"], tmp_path / "broken-source")
        db = extracted["db_path"]
        if damage == "checksum":
            with db.open("ab") as output:
                output.write(b"corruption")
        else:
            if damage == "sqlite":
                db.write_bytes(b"not a SQLite database")
            else:
                # 用全新的缺表库，不执行 DROP 或修改原始包/源数据库。
                db = tmp_path / "missing.db"
                with closing(sqlite3.connect(str(db))) as conn:
                    conn.execute("CREATE TABLE employees (userid TEXT)")
            manifest = extracted["manifest"]
            manifest["db_sha256"] = db_mod.sha256_file(db)
            extracted["manifest_path"].write_text(json.dumps(manifest), encoding="utf-8")
        with tarfile.open(broken, "w:gz") as archive:
            archive.add(db, arcname="admin.db")
            archive.add(extracted["manifest_path"], arcname="manifest.json")
    with pytest.raises((db_mod.BackupError, ValueError, sqlite3.DatabaseError)):
        wr.restore_from_backup_file(broken, target, execute=True, confirm_restore=True)
    assert target.read_bytes() == previous
    assert not list(tmp_path.glob("local.db.*"))
    assert db_mod.verify_backup_package(backup_package["path"])["ok"] is True


def test_same_source_and_target_refuses(backup_package, sample_db, tmp_path):
    before = sample_db.read_bytes()
    with pytest.raises(ValueError, match="同一文件"):
        wr.restore(sample_db, sample_db, execute=True, confirm_restore=True)
    alias = tmp_path / "hardlink.db"
    alias.hardlink_to(sample_db)
    with pytest.raises(ValueError, match="同一文件"):
        wr.restore(sample_db, alias, execute=True, confirm_restore=True)
    with pytest.raises(ValueError, match="同一文件"):
        wr.restore_from_backup_file(backup_package["path"], backup_package["path"], execute=True, confirm_restore=True)
    assert sample_db.read_bytes() == before


def test_source_wal_uses_sqlite_backup(sample_db, tmp_path):
    target = tmp_path / "local.db"
    with closing(sqlite3.connect(str(sample_db))) as conn:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        conn.execute("UPDATE employees SET name='committed in WAL' WHERE userid='u001'")
        conn.commit()
        before = sample_db.read_bytes()
        wal = Path(str(sample_db) + "-wal")
        wal_before = wal.read_bytes()
        report = wr.restore(sample_db, target, execute=True, confirm_restore=True)
        assert report["executed"] is True
        assert sample_db.read_bytes() == before
        assert wal.read_bytes() == wal_before
        assert database_contents(target) == database_contents(sample_db)
    assert not Path(str(target) + "-wal").exists()


def test_target_with_wal_refuses_without_changes(sample_db, tmp_path):
    target = tmp_path / "local.db"
    with closing(sqlite3.connect(str(target))) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE existing (value TEXT)")
        conn.commit()
        before = target.read_bytes()
        wal = Path(str(target) + "-wal")
        wal_before = wal.read_bytes()
        with pytest.raises(ValueError, match="日志文件"):
            wr.restore(sample_db, target, execute=True, confirm_restore=True)
        assert target.read_bytes() == before
        assert wal.read_bytes() == wal_before
    assert not list(tmp_path.glob("local.db.*"))


def test_atomic_replace_failure_keeps_target_and_rollback(sample_db, tmp_path, monkeypatch):
    target = tmp_path / "local.db"
    previous = create_old_target(target)
    before = target.read_bytes()
    def fail_replace(*args):
        raise PermissionError("target is locked")
    monkeypatch.setattr(wr.os, "replace", fail_replace)
    with pytest.raises(PermissionError, match="locked"):
        wr.restore(sample_db, target, execute=True, confirm_restore=True)
    assert target.read_bytes() == before
    backups = list(tmp_path.glob("local.db.pre-restore-*.db"))
    assert len(backups) == 1
    assert database_contents(backups[0]) == previous


def test_target_change_during_preparation_refuses(sample_db, tmp_path, monkeypatch):
    target = tmp_path / "local.db"
    create_old_target(target)
    snapshot = wr._snapshot
    def change_target(source, destination):
        snapshot(source, destination)
        if ".restore-" in destination.name:
            with closing(sqlite3.connect(str(target))) as conn:
                conn.execute("INSERT INTO previous_state VALUES ('concurrent change')")
                conn.commit()
    monkeypatch.setattr(wr, "_snapshot", change_target)
    with pytest.raises(RuntimeError, match="发生变化"):
        wr.restore(sample_db, target, execute=True, confirm_restore=True)
    with closing(sqlite3.connect(str(target))) as conn:
        assert conn.execute("SELECT COUNT(*) FROM previous_state").fetchone() == (2,)


def test_cli_defaults_to_preview_and_requires_confirmation(backup_package, tmp_path, capsys):
    target = tmp_path / "local.db"
    args = ["--backup-file", str(backup_package["path"]), "--target-db", str(target)]
    assert wr.main(args) == 0
    assert json.loads(capsys.readouterr().out)["dry_run"] is True
    assert not target.exists()
    with pytest.raises(SystemExit) as exc:
        wr.main(args + ["--execute"])
    assert exc.value.code == 1
    assert not target.exists()


def test_modules_do_not_expose_retired_balance_writers():
    forbidden = {
        "QuotaClient", "DingTalkQuotaClient", "DryRunClient", "build_quota_payloads",
        "quota_update", "TOKEN_URL", "QUOTA_UPDATE_URL", "create_remote_backup_via_ssh",
    }
    root = Path(__file__).resolve().parents[1]
    for path in (Path(wr.__file__), root / "scripts" / "windows_restore_gui.pyw"):
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        symbols = {
            node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else node.name
            for node in ast.walk(tree)
            if isinstance(node, (ast.Name, ast.Attribute, ast.FunctionDef, ast.ClassDef))
        }
        assert not forbidden.intersection(symbols)
        assert "oapi.dingtalk.com" not in source
        assert "quota/update" not in source
        assert "覆盖钉钉" not in source


def test_gui_report_failure_still_reports_actual_restore(sample_db, tmp_path):
    """无桌面的环境只加载真实 worker 方法，恢复仍使用真实临时 SQLite。"""
    import datetime as dt
    import queue
    from types import SimpleNamespace

    gui_path = Path(__file__).resolve().parents[1] / "scripts" / "windows_restore_gui.pyw"
    tree = ast.parse(gui_path.read_text(encoding="utf-8"))
    gui_class = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "RestoreGui")
    worker = next(node for node in gui_class.body if isinstance(node, ast.FunctionDef) and node.name == "_worker")
    blocked_reports = tmp_path / "not-a-directory"
    blocked_reports.write_text("preserve this file", encoding="utf-8")
    namespace = {"restore_core": wr, "WORK_DIR": tmp_path / "work", "REPORT_DIR": blocked_reports, "dt": dt, "json": json}
    exec(compile(ast.Module(body=[worker], type_ignores=[]), str(gui_path), "exec"), namespace)
    gui = SimpleNamespace(queue=queue.Queue())
    target = tmp_path / "local.db"
    namespace["_worker"](gui, True, "db", str(sample_db), str(target))
    kind, report, _ = gui.queue.get_nowait()
    assert kind == "done"
    assert report["executed"] is True
    assert "report_error" in report
    assert database_contents(target) == database_contents(sample_db)
    assert gui.queue.empty()
