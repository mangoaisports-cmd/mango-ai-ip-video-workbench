from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from .runtime_paths import RuntimePaths


_TRUE_VALUES = {"1", "true"}


def _explicit_path(
    value: str | None, *, source_root: Path
) -> Path | None:
    text = str(value or "").strip()
    if not text:
        return None
    path = Path(text).expanduser()
    if not path.is_absolute():
        path = source_root / path
    return path.resolve()


@dataclass(frozen=True)
class RuntimeSettings:
    publishing_enabled: bool
    sau_root: Path | None
    sau_bin: Path | None
    ffmpeg_bin: Path | None
    hyperframes_runtime_dir: Path | None
    hyperframes_bin: Path | None
    heygen_bin: Path | None
    dreamina_bin: Path | None
    jianying_skill_root: Path | None
    cover_font_paths: tuple[Path, ...]

    @property
    def publishing_status(self) -> str:
        if not self.publishing_enabled:
            return "disabled"
        if self.sau_root is None or self.sau_bin is None:
            return "adapter_not_configured"
        return "enabled"


def resolve_runtime_settings(
    environ: Mapping[str, str] | None = None,
    *,
    paths: RuntimePaths,
) -> RuntimeSettings:
    environment = os.environ if environ is None else environ
    publishing_enabled = str(environment.get("MANGO_ENABLE_PUBLISH") or "").strip().lower() in _TRUE_VALUES
    sau_root = _explicit_path(environment.get("MANGO_SAU_ROOT"), source_root=paths.source_root)
    sau_bin = _explicit_path(environment.get("MANGO_SAU_BIN"), source_root=paths.source_root)
    if sau_bin is None and sau_root is not None:
        sau_bin = sau_root / ".venv" / "bin" / "sau"
    cover_font_paths = tuple(
        path
        for raw_path in str(environment.get("MANGO_COVER_FONT_PATHS") or "").split(os.pathsep)
        if (path := _explicit_path(raw_path, source_root=paths.source_root)) is not None
    )
    return RuntimeSettings(
        publishing_enabled=publishing_enabled,
        sau_root=sau_root,
        sau_bin=sau_bin,
        ffmpeg_bin=_explicit_path(
            environment.get("MANGO_FFMPEG"), source_root=paths.source_root
        ),
        hyperframes_runtime_dir=_explicit_path(
            environment.get("MANGO_HYPERFRAMES_RUNTIME_DIR"),
            source_root=paths.source_root,
        ),
        hyperframes_bin=_explicit_path(
            environment.get("MANGO_HYPERFRAMES_BIN"),
            source_root=paths.source_root,
        ),
        heygen_bin=_explicit_path(environment.get("MANGO_HEYGEN_BIN"), source_root=paths.source_root),
        dreamina_bin=_explicit_path(environment.get("MANGO_DREAMINA_BIN"), source_root=paths.source_root),
        jianying_skill_root=_explicit_path(
            environment.get("MANGO_JY_SKILL_ROOT"), source_root=paths.source_root
        ),
        cover_font_paths=cover_font_paths,
    )
