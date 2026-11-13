"""Tests for the DingPan scheduled-task runner wrapper."""
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from scripts import run_dingpan_backup_cron as runner


def test_cron_runner_dry_run_uses_configs_without_upload(sample_db, tmp_path, capsys, monkeypatch):
    local_retention = Mock(side_effect=AssertionError("dry-run must not clean local backups"))
    monkeypatch.setattr(runner, "run_local_retention", local_retention)
    app_config = tmp_path / "config.json"
    dingpan_config = tmp_path / "dingpan_backup_config.json"
    out_dir = tmp_path / "out"
    app_config.write_text(json.dumps({"appKey": "ak", "appSecret": "sk"}), encoding="utf-8")
    dingpan_config.write_text(json.dumps({
        "unionId": "union",
        "spaceName": "公休余额灾备",
        "spaceId": "space",
        "parentId": "0",
        "keep": 24,
        "logPath": str(tmp_path / "dingpan.log"),
    }), encoding="utf-8")

    code = runner.main([
        "--dry-run",
        "--db", str(sample_db),
        "--out-dir", str(out_dir),
        "--app-config", str(app_config),
        "--dingpan-config", str(dingpan_config),
    ])

    assert code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["dry_run"] is True
    assert report["uploaded"] is False
    assert Path(report["package_path"]).exists()
    assert report["manifest"]["service"] == "leaveAdmin"
    assert "local_retention" not in report
    local_retention.assert_not_called()


@pytest.fixture
def completed_backup(monkeypatch, tmp_path):
    operations = Mock()
    operations.backup.return_value = {
        "dry_run": False, "uploaded": True, "package_path": str(tmp_path / "synthetic.tar.gz"),
    }
    operations.retention.return_value = {
        "mode": "apply", "keep_latest": 24, "deletion_allowed": True, "deleted": [],
    }
    cfg = {"keep": 43, "space_name": "synthetic", "union_id": "union", "parent_id": "0"}
    monkeypatch.setattr(runner.dingpan_backup, "build_client_from_configs", Mock(return_value=(object(), cfg)))
    monkeypatch.setattr(runner.dingpan_backup, "run_backup", operations.backup)
    monkeypatch.setattr(runner, "run_local_retention", operations.retention)
    monkeypatch.setattr(runner, "_notify", operations.notify)
    args = runner.build_parser().parse_args(["--out-dir", str(tmp_path)])
    return args, operations


@pytest.mark.parametrize("cloud_keep,expected", [(None, 43), (7, 7)])
def test_completed_backup_runs_local_retention_independent_of_cloud_keep(completed_backup, cloud_keep, expected):
    args, operations = completed_backup
    args.keep = cloud_keep
    report = runner.run_once(args)
    assert [call[0] for call in operations.mock_calls] == ["backup", "retention"]
    assert operations.backup.call_args.kwargs["keep"] == expected
    operations.retention.assert_called_once_with(args.out_dir, apply=True)
    assert report["uploaded"] is True
    assert report["local_retention"]["keep_latest"] == 24
    operations.notify.assert_not_called()


@pytest.mark.parametrize("failure", ["report", "exception"])
def test_local_retention_failure_keeps_completed_backup_and_returns_nonzero(completed_backup, capsys, failure):
    args, operations = completed_backup
    if failure == "report":
        operations.retention.return_value = {
            "error": "synthetic local retention failure", "deleted": ["synthetic-old.tar.gz"],
            "actual_reclaimed_bytes": 123,
        }
    else:
        operations.retention.side_effect = OSError("synthetic local retention failure")
    assert runner.main(["--out-dir", args.out_dir]) == 1
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert report["uploaded"] is True
    assert report["package_path"] == operations.backup.return_value["package_path"]
    assert "synthetic local retention failure" in report["local_retention"]["error"]
    assert "备份已完成，但本地留存失败" in captured.err
    if failure == "report":
        assert report["local_retention"]["deleted"] == ["synthetic-old.tar.gz"]
        assert report["local_retention"]["actual_reclaimed_bytes"] == 123
    assert [call[0] for call in operations.mock_calls] == ["backup", "retention", "notify"]
    operations.notify.assert_called_once_with("本地备份留存失败", f"备份已完成，但本地留存失败: {report['local_retention']['error']}")


def test_backup_failure_does_not_run_local_retention(completed_backup, capsys):
    args, operations = completed_backup
    operations.backup.side_effect = RuntimeError("synthetic backup failure")
    assert runner.main(["--out-dir", args.out_dir]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "synthetic backup failure" in captured.err
    assert "备份已完成" not in captured.err
    operations.retention.assert_not_called()
    assert operations.notify.call_args.args[0] == "钉盘备份失败"
