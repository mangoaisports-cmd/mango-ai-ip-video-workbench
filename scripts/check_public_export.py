from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True

from export_open_source import scan_export


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify an existing public source export")
    parser.add_argument("export_dir", type=Path)
    parser.add_argument("--json", action="store_true", help="emit JSON only")
    arguments = parser.parse_args()
    report = scan_export(arguments.export_dir)
    if arguments.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        outcome = "passed" if report["ok"] else "failed"
        print(f"public export scan {outcome}: {report['files_scanned']} files")
        for error in report["errors"]:
            print(f"- {error['code']}: {error['path']}")
    return 0 if report["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
