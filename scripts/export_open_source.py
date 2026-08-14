from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import shutil
import stat
import sys
from pathlib import Path
from typing import Any, Iterable


MEDIA_SUFFIXES = {
    ".aac",
    ".avi",
    ".flac",
    ".gif",
    ".jpeg",
    ".jpg",
    ".m4a",
    ".m4v",
    ".mkv",
    ".mov",
    ".mp3",
    ".mp4",
    ".mpeg",
    ".png",
    ".wav",
    ".webm",
    ".webp",
}
GENERATED_EXPORT_FILES = {"export-report.json"}
PRIVATE_USER_PATH = "/" + "Users/"
PRIVATE_RUNTIME_PATH = "/" + "private/var/"


class ExportPolicyError(RuntimeError):
    def __init__(self, errors: list[dict[str, str]]) -> None:
        super().__init__("公开导出未通过安全策略")
        self.errors = errors


def _safe_error(code: str, path: str) -> dict[str, str]:
    return {"code": code, "path": path}


def _load_manifest(path: Path) -> dict[str, Any]:
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ExportPolicyError([_safe_error("invalid_manifest", "export-manifest.yml")]) from error
    required = {
        "include": list,
        "preserve_paths": list,
        "exclude_globs": list,
        "approved_synthetic_fixtures": dict,
        "required_files": list,
        "text_scan": dict,
    }
    if manifest.get("schema_version") != 1 or any(
        not isinstance(manifest.get(key), value_type)
        for key, value_type in required.items()
    ):
        raise ExportPolicyError([_safe_error("invalid_manifest", "export-manifest.yml")])
    return manifest


def _matches(path: str, patterns: Iterable[str]) -> bool:
    return any(fnmatch.fnmatchcase(path, pattern) for pattern in patterns)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_binary(data: bytes) -> bool:
    return b"\x00" in data[:8192]


def _text_scan_errors(
    relative_path: str, text: str, manifest: dict[str, Any]
) -> list[dict[str, str]]:
    if relative_path == "export-manifest.yml":
        return []
    errors: list[dict[str, str]] = []
    rules = manifest["text_scan"]
    private_paths = {PRIVATE_USER_PATH, PRIVATE_RUNTIME_PATH}
    if any(item in text for item in private_paths):
        errors.append(_safe_error("private_path", relative_path))
    profile_terms = {
        str(item)
        for item in rules.get("forbidden_substrings", [])
        if str(item) and str(item) not in private_paths
    }
    if any(item in text for item in profile_terms):
        errors.append(_safe_error("prohibited_profile_content", relative_path))
    for raw_pattern in rules.get("forbidden_regexes", []):
        try:
            import re

            if re.search(str(raw_pattern), text):
                errors.append(_safe_error("sensitive_assignment", relative_path))
                break
        except re.error:
            errors.append(_safe_error("invalid_manifest", "export-manifest.yml"))
            break
    return errors


def _file_scan_errors(
    root: Path, relative_path: str, manifest: dict[str, Any]
) -> list[dict[str, str]]:
    path = root / relative_path
    if path.is_symlink() or not path.is_file():
        return [_safe_error("non_regular_file", relative_path)]
    lower_path = relative_path.lower()
    if "/node_modules/" in f"/{lower_path}" or lower_path.startswith("node_modules/"):
        return [_safe_error("node_modules", relative_path)]
    if lower_path.endswith((".sqlite", ".sqlite3", ".db")):
        return [_safe_error("database_payload", relative_path)]
    if lower_path == ".env" or lower_path.endswith("/.env"):
        return [_safe_error("environment_file", relative_path)]
    if lower_path.startswith("cookies/"):
        return [_safe_error("cookie_payload", relative_path)]
    if lower_path.startswith("data/") and relative_path != "data/.gitkeep":
        return [_safe_error("runtime_data", relative_path)]

    digest = _sha256(path)
    approved = {
        str(key): str(value).removeprefix("sha256:")
        for key, value in manifest["approved_synthetic_fixtures"].items()
    }
    fixture_approved = (
        relative_path.startswith("samples/synthetic/")
        and approved.get(relative_path) == digest
    )
    if path.suffix.lower() in MEDIA_SUFFIXES and not fixture_approved:
        return [_safe_error("media_not_approved", relative_path)]

    data = path.read_bytes()
    if data.startswith(b"SQLite format 3"):
        return [_safe_error("database_payload", relative_path)]
    if _is_binary(data) and not fixture_approved:
        return [_safe_error("binary_not_approved", relative_path)]
    if _is_binary(data):
        return []
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return [_safe_error("binary_not_approved", relative_path)]
    return _text_scan_errors(relative_path, text, manifest)


def _iter_source_files(root: Path) -> list[str]:
    files: list[str] = []
    for current, directories, names in os.walk(root, followlinks=False):
        directories[:] = sorted(
            directory
            for directory in directories
            if directory != ".git"
        )
        current_path = Path(current)
        for name in sorted(names):
            path = current_path / name
            files.append(path.relative_to(root).as_posix())
    return sorted(files)


def _selected_source_files(
    source: Path, manifest: dict[str, Any]
) -> tuple[list[str], list[dict[str, str]]]:
    selected: list[str] = []
    excluded: list[dict[str, str]] = []
    preserve = set(str(item) for item in manifest["preserve_paths"])
    for relative_path in _iter_source_files(source):
        if not _matches(relative_path, manifest["include"]):
            excluded.append({"path": relative_path, "reason": "not_allowlisted"})
            continue
        if (
            relative_path not in preserve
            and _matches(relative_path, manifest["exclude_globs"])
        ):
            excluded.append({"path": relative_path, "reason": "excluded_by_policy"})
            continue
        selected.append(relative_path)
    return selected, excluded


def scan_export(root: Path) -> dict[str, Any]:
    root = Path(root).resolve()
    manifest_path = root / "export-manifest.yml"
    try:
        manifest = _load_manifest(manifest_path)
    except ExportPolicyError as error:
        return {"ok": False, "files_scanned": 0, "errors": error.errors}
    errors: list[dict[str, str]] = []
    preserve = set(str(item) for item in manifest["preserve_paths"])
    files = _iter_source_files(root)
    for relative_path in files:
        if relative_path in GENERATED_EXPORT_FILES:
            continue
        if not _matches(relative_path, manifest["include"]):
            errors.append(_safe_error("unallowlisted_path", relative_path))
            continue
        if (
            relative_path not in preserve
            and _matches(relative_path, manifest["exclude_globs"])
        ):
            errors.append(_safe_error("excluded_path_present", relative_path))
            continue
        errors.extend(_file_scan_errors(root, relative_path, manifest))
    for required_file in manifest["required_files"]:
        if not (root / str(required_file)).is_file():
            errors.append(_safe_error("required_file_missing", str(required_file)))
    return {
        "ok": not errors,
        "files_scanned": len(files),
        "errors": sorted(errors, key=lambda item: (item["path"], item["code"])),
    }


def export_source(source: Path, destination: Path, *, version: str) -> dict[str, Any]:
    source = Path(source).resolve()
    destination = Path(destination).resolve()
    if not source.is_dir():
        raise ExportPolicyError([_safe_error("source_missing", ".")])
    if destination == source or source in destination.parents:
        raise ExportPolicyError([_safe_error("invalid_destination", ".")])
    if destination.exists() and any(destination.iterdir()):
        raise ExportPolicyError([_safe_error("destination_not_empty", ".")])
    manifest = _load_manifest(source / "export-manifest.yml")
    selected, excluded = _selected_source_files(source, manifest)
    errors: list[dict[str, str]] = []
    for relative_path in selected:
        errors.extend(_file_scan_errors(source, relative_path, manifest))
    if errors:
        raise ExportPolicyError(sorted(errors, key=lambda item: (item["path"], item["code"])))

    destination.mkdir(parents=True, exist_ok=True)
    report_files: list[dict[str, Any]] = []
    for relative_path in selected:
        origin = source / relative_path
        target = destination / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(origin, target)
        executable = bool(origin.stat().st_mode & stat.S_IXUSR)
        target.chmod(0o755 if executable else 0o644)
        report_files.append(
            {
                "path": relative_path,
                "sha256": _sha256(target),
                "size": target.stat().st_size,
            }
        )
    excluded_summary = {
        reason: sum(1 for item in excluded if item["reason"] == reason)
        for reason in sorted({item["reason"] for item in excluded})
    }
    report = {
        "ok": True,
        "version": version,
        "files": report_files,
        "excluded_summary": excluded_summary,
        "scan_verdict": "passed",
    }
    (destination / "export-report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    independent = scan_export(destination)
    if not independent["ok"]:
        raise ExportPolicyError(independent["errors"])
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Build an allow-listed public source export")
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--destination", required=True, type=Path)
    parser.add_argument("--version", required=True)
    arguments = parser.parse_args()
    try:
        report = export_source(
            arguments.source, arguments.destination, version=arguments.version
        )
    except ExportPolicyError as error:
        print(json.dumps({"ok": False, "errors": error.errors}, ensure_ascii=False))
        return 2
    print(json.dumps({"ok": True, "files": len(report["files"])}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
