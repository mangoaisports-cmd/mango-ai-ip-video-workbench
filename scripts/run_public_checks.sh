#!/usr/bin/env bash
set -euo pipefail

root_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
python_bin="${PYTHON_BIN:-python3}"
version="${MANGO_PUBLIC_VERSION:-v0.1.0}"
artifact_dir=""

while test "$#" -gt 0
do
  case "$1" in
    --artifact-dir)
      artifact_dir="$2"
      shift 2
      ;;
    *)
      printf 'Unknown argument: %s\n' "$1" >&2
      exit 64
      ;;
  esac
done

work_dir="$(mktemp -d "${TMPDIR:-/tmp}/mango-public-checks.XXXXXX")"
trap 'rm -rf "$work_dir"' EXIT

export MANGO_DATA_ROOT="$work_dir/data"
export MANGO_CONFIG_ROOT="$work_dir/config"
export MANGO_ENABLE_PUBLISH=false
export MANGO_OPENAI_API_KEY=""
export MANGO_HEYGEN_API_KEY=""
export MANGO_SAU_BIN=""
export PYTHONDONTWRITEBYTECODE=1
export PYTHONPYCACHEPREFIX="$work_dir/pycache"

if test -z "$artifact_dir"
then
  artifact_dir="$work_dir/artifacts"
fi
mkdir -p "$artifact_dir"
artifact_dir="$(cd "$artifact_dir" && pwd)"

archive_path="$artifact_dir/mango-ai-ip-video-workbench-${version}.zip"
hash_path="$artifact_dir/SHA256SUMS"
report_path="$artifact_dir/public-verification.json"

if test -e "$archive_path" || test -e "$hash_path" || test -e "$report_path"
then
  printf 'Artifact directory already contains a verification result for %s.\n' "$version" >&2
  exit 65
fi

"$python_bin" -m compileall -q "$root_dir/app" "$root_dir/tests"

(
  cd "$root_dir"
  "$python_bin" scripts/export_open_source.py \
    --source "$root_dir" \
    --destination "$work_dir/public-export" \
    --version "$version"
)

(
  cd "$work_dir/public-export"
  node --check app/static/app.js
  "$python_bin" -m unittest discover -s tests -p 'test_*.py' -q
  docker compose config > "$work_dir/docker-compose.resolved.yml"
  "$python_bin" scripts/check_public_export.py . --json \
    > "$work_dir/public-export-scan.json"
)

"$python_bin" - "$work_dir/public-export" "$archive_path" <<'PY'
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo
import sys

source = Path(sys.argv[1])
archive = Path(sys.argv[2])
timestamp = (2026, 1, 1, 0, 0, 0)

with ZipFile(archive, "w", compression=ZIP_DEFLATED, compresslevel=9) as bundle:
    for path in sorted(item for item in source.rglob("*") if item.is_file()):
        info = ZipInfo(path.relative_to(source).as_posix(), timestamp)
        info.compress_type = ZIP_DEFLATED
        info.external_attr = 0o100644 << 16
        bundle.writestr(info, path.read_bytes())
PY

"$python_bin" - "$archive_path" "$hash_path" "$report_path" "$version" <<'PY'
from hashlib import sha256
from pathlib import Path
from zipfile import ZipFile
import json
import sys

archive = Path(sys.argv[1])
hash_file = Path(sys.argv[2])
report = Path(sys.argv[3])
version = sys.argv[4]
digest = sha256(archive.read_bytes()).hexdigest()

with ZipFile(archive) as bundle:
    bad_member = bundle.testzip()
    if bad_member:
        raise SystemExit(f"Invalid archive member: {bad_member}")
    file_count = len(bundle.infolist())

hash_file.write_text(f"{digest}  {archive.name}\n", encoding="utf-8")
report.write_text(
    json.dumps(
        {
            "ok": True,
            "version": version,
            "archive": archive.name,
            "sha256": digest,
            "file_count": file_count,
            "publishing_enabled": False,
            "external_delivery_performed": False,
        },
        ensure_ascii=False,
        indent=2,
    )
    + "\n",
    encoding="utf-8",
)
PY

printf 'Public checks passed. Validated archive: %s\n' "$archive_path"
