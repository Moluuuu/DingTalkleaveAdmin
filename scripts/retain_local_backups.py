#!/usr/bin/env python3
"""Keep the newest 24 local backups; preview by default, --apply deletes (Linux)."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from leaveadmin.local_backup_retention import run_local_retention


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        print(json.dumps({"error": message, "deleted": [], "estimated_reclaimed_bytes": 0,
                          "actual_reclaimed_bytes": 0}, ensure_ascii=False), file=sys.stderr)
        self.exit(2)


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True, help="local backup directory to inspect")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="delete verified packages outside the newest 24")
    mode.add_argument("--preview", action="store_true", help="preview only (the default)")
    args = parser.parse_args(argv)
    report = run_local_retention(args.directory, apply=args.apply)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 1 if "error" in report else 0


if __name__ == "__main__":
    raise SystemExit(main())
