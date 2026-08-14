from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping


def _source_root(value: Path | None) -> Path:
    return (value or Path(__file__).resolve().parents[1]).expanduser().resolve()


def _resolve_root(value: str | None, *, source_root: Path, default: Path) -> Path:
    if value is None or not str(value).strip():
        candidate = default
    else:
        candidate = Path(str(value).strip()).expanduser()
        if not candidate.is_absolute():
            candidate = source_root / candidate
    return candidate.resolve()


def _require_directory_or_absent(path: Path, *, label: str) -> None:
    if path.exists() and not path.is_dir():
        raise ValueError(f"{label} must be a directory: {path}")


@dataclass(frozen=True)
class RuntimePaths:
    source_root: Path
    data_root: Path
    config_root: Path
    foundation_root: Path
    assets_root: Path
    jobs_root: Path
    import_jobs_root: Path
    one_click_jobs_root: Path
    exports_root: Path
    bin_root: Path
    ip_memory_root: Path
    ip_memory_database: Path
    secret_path: Path
    workspace_state_path: Path
    brand_profile_path: Path
    engine_settings_path: Path
    platform_accounts_path: Path
    ip_autofill_path: Path
    production_rules_path: Path
    source_config_examples_root: Path


def resolve_runtime_paths(
    environ: Mapping[str, str] | None = None,
    *,
    source_root: Path | None = None,
) -> RuntimePaths:
    environment = os.environ if environ is None else environ
    resolved_source_root = _source_root(source_root)
    data_root = _resolve_root(
        environment.get("MANGO_DATA_ROOT"),
        source_root=resolved_source_root,
        default=resolved_source_root / "data",
    )
    if data_root == resolved_source_root:
        raise ValueError("data root must not be the application source root")
    _require_directory_or_absent(data_root, label="data root")

    config_root = _resolve_root(
        environment.get("MANGO_CONFIG_ROOT"),
        source_root=resolved_source_root,
        default=data_root / "config",
    )
    _require_directory_or_absent(config_root, label="config root")

    foundation_root = data_root / "foundation"
    assets_root = data_root / "assets"
    jobs_root = data_root / "jobs"
    import_jobs_root = data_root / "import_jobs"
    one_click_jobs_root = data_root / "one_click_jobs"
    exports_root = data_root / "exports"
    bin_root = data_root / "bin"
    ip_memory_root = data_root / "ip_memory"
    for label, path in {
        "foundation root": foundation_root,
        "assets root": assets_root,
        "jobs root": jobs_root,
        "import jobs root": import_jobs_root,
        "one-click jobs root": one_click_jobs_root,
        "exports root": exports_root,
        "binary cache root": bin_root,
        "IP memory root": ip_memory_root,
    }.items():
        _require_directory_or_absent(path, label=label)

    return RuntimePaths(
        source_root=resolved_source_root,
        data_root=data_root,
        config_root=config_root,
        foundation_root=foundation_root,
        assets_root=assets_root,
        jobs_root=jobs_root,
        import_jobs_root=import_jobs_root,
        one_click_jobs_root=one_click_jobs_root,
        exports_root=exports_root,
        bin_root=bin_root,
        ip_memory_root=ip_memory_root,
        ip_memory_database=ip_memory_root / "ip_memory.sqlite3",
        secret_path=config_root / "secrets.json",
        workspace_state_path=foundation_root / "workspace.json",
        brand_profile_path=config_root / "brand_profile.json",
        engine_settings_path=foundation_root / "media_engines.json",
        platform_accounts_path=foundation_root / "platform_accounts.json",
        ip_autofill_path=foundation_root / "ip_autofill_latest.json",
        production_rules_path=foundation_root / "production_rules.json",
        source_config_examples_root=resolved_source_root / "config" / "examples",
    )


def ensure_runtime_directories(paths: RuntimePaths) -> None:
    for path in (
        paths.data_root,
        paths.config_root,
        paths.foundation_root,
        paths.assets_root,
        paths.jobs_root,
        paths.import_jobs_root,
        paths.one_click_jobs_root,
        paths.exports_root,
        paths.bin_root,
        paths.ip_memory_root,
    ):
        path.mkdir(parents=True, exist_ok=True)
