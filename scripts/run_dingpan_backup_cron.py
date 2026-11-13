#!/usr/bin/env python3
"""Scheduled DingPan backup runner for leaveAdmin.

This is the bridge used by the leaveadmin-scheduler `dingpan_backup` task.
It keeps the actual backup logic in dingpan_backup.py and adds the production
defaults, local retention and failure notification.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import List, Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from leaveadmin import dingpan_backup
from leaveadmin.env import load_dotenv, project_root
from leaveadmin.local_backup_retention import run_local_retention


load_dotenv()
BASE_DIR = project_root()


def _notify(title: str, content: str) -> None:
    """Best-effort DingTalk admin notification for scheduled backup failures."""
    try:
        from leaveadmin.dingtalk_ops import send_notify

        asyncio.run(send_notify(title, content))
    except Exception as exc:  # pragma: no cover - notification must never mask backup result
        print(f"[DingPanBackup] 通知发送失败: {exc}", file=sys.stderr)


class LocalRetentionError(RuntimeError):
    """Keep the completed backup result when only local cleanup failed."""

    def __init__(self, report: dict):
        self.report = report
        super().__init__(f"备份已完成，但本地留存失败: {report['local_retention']['error']}")


def run_once(args: argparse.Namespace) -> dict:
    client, cfg = dingpan_backup.build_client_from_configs(args.app_config, args.dingpan_config)
    keep = args.keep if args.keep is not None else cfg["keep"]
    report = dingpan_backup.run_backup(
        db_path=args.db,
        out_dir=args.out_dir,
        client=client,
        space_name=cfg["space_name"],
        keep=keep,
        dry_run=args.dry_run,
        notify=_notify,
        union_id=cfg["union_id"],
        parent_id=cfg["parent_id"],
        viewer_user_id=cfg.get("viewer_user_id"),
        corp_id=cfg.get("corp_id"),
        log_path=cfg.get("log_path"),
        source_host=args.source_host,
    )
    if not args.dry_run:
        try:
            report["local_retention"] = run_local_retention(args.out_dir, apply=True)
        except Exception as exc:
            report["local_retention"] = {"error": str(exc)}
            raise LocalRetentionError(report) from exc
        if "error" in report["local_retention"]:
            raise LocalRetentionError(report)
    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="leaveAdmin 钉盘定时备份 runner")
    parser.add_argument("--db", default=os.getenv("LEAVEADMIN_DB_PATH", str(BASE_DIR / "admin.db")))
    parser.add_argument("--out-dir", default=str(BASE_DIR / "backups" / "dingpan_hourly"))
    parser.add_argument("--app-config", default=os.getenv("LEAVEADMIN_CONFIG", str(BASE_DIR / "config.json")))
    parser.add_argument("--dingpan-config", default=str(BASE_DIR / "dingpan_backup_config.json"))
    parser.add_argument("--keep", type=int, help="cloud backup count only; local retention always keeps the newest 24")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--source-host")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = run_once(args)
        print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
        return 0
    except LocalRetentionError as exc:
        print(json.dumps(exc.report, ensure_ascii=False, indent=2, default=str))
        _notify("本地备份留存失败", str(exc))
        print(f"[DingPanBackup] {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        _notify("钉盘备份失败", f"### 钉盘小时备份失败\n- 错误: {exc}")
        print(f"[DingPanBackup] 失败: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
