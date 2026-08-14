from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.runtime_doctor import collect_runtime_doctor
from app.runtime_paths import resolve_runtime_paths
from app.runtime_settings import resolve_runtime_settings


def main() -> int:
    parser = argparse.ArgumentParser(description="Inspect local Mango AI runtime prerequisites")
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    arguments = parser.parse_args()
    paths = resolve_runtime_paths()
    settings = resolve_runtime_settings(paths=paths)
    report = collect_runtime_doctor(paths, settings)
    if arguments.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        for name, item in report.items():
            print(f"{name}: {item['status']} - {item['message']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
