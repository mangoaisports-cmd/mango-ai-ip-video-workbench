from __future__ import annotations

import importlib.util
import os
import shutil
from pathlib import Path
from typing import Any, Callable

from .runtime_paths import RuntimePaths
from .runtime_settings import RuntimeSettings


DoctorStatus = dict[str, Any]


def _status(status: str, message: str, **details: Any) -> DoctorStatus:
    return {"status": status, "message": message, **details}


def _module_available(name: str) -> bool:
    return importlib.util.find_spec(name) is not None


def _is_executable(path: Path | None) -> bool:
    return bool(path and path.is_file() and os.access(path, os.X_OK))


def _discover_executable(
    explicit_path: Path | None,
    command: str,
    which: Callable[[str], str | None],
) -> tuple[Path | None, bool]:
    if explicit_path is not None:
        return explicit_path, True
    discovered = which(command)
    return (Path(discovered).expanduser().resolve(), False) if discovered else (None, False)


def _nearest_existing_parent(path: Path) -> Path:
    candidate = path
    while not candidate.exists() and candidate != candidate.parent:
        candidate = candidate.parent
    return candidate


def _data_root_status(paths: RuntimePaths) -> DoctorStatus:
    parent = _nearest_existing_parent(paths.data_root)
    if parent.is_dir() and os.access(parent, os.W_OK | os.X_OK):
        return _status("ready", "运行数据目录可在首次任务时创建")
    return _status("unavailable", "运行数据目录不可写；请调整 MANGO_DATA_ROOT")


def _ffmpeg_status(
    settings: RuntimeSettings, which: Callable[[str], str | None]
) -> tuple[DoctorStatus, bool]:
    ffmpeg, explicitly_configured = _discover_executable(
        settings.ffmpeg_bin, "ffmpeg", which
    )
    if not _is_executable(ffmpeg):
        status = "misconfigured" if explicitly_configured else "unavailable"
        return (
            _status(
                status,
                "FFmpeg 不可用；安装完整 FFmpeg 后加入 PATH，或设置 MANGO_FFMPEG",
                ffprobe_available=False,
            ),
            False,
        )
    sibling_probe = ffmpeg.with_name("ffprobe") if ffmpeg is not None else None
    ffprobe = sibling_probe if _is_executable(sibling_probe) else None
    if ffprobe is None:
        discovered_probe = which("ffprobe")
        ffprobe = Path(discovered_probe).expanduser().resolve() if discovered_probe else None
    if not _is_executable(ffprobe):
        return (
            _status(
                "misconfigured",
                "已发现 FFmpeg，但缺少 ffprobe；请安装完整 FFmpeg 套件并加入 PATH",
                ffprobe_available=False,
            ),
            True,
        )
    return _status("available", "FFmpeg 与 ffprobe 均可用", ffprobe_available=True), True


def _hyperframes_runtime_from_binary(binary: Path | None) -> Path | None:
    if binary is None or binary.parent.name != ".bin":
        return None
    node_modules = binary.parent.parent
    if node_modules.name != "node_modules":
        return None
    return node_modules.parent


def _hyperframes_status(
    settings: RuntimeSettings,
    which: Callable[[str], str | None],
    *,
    ffmpeg_available: bool,
) -> DoctorStatus:
    configured = bool(
        settings.hyperframes_runtime_dir or settings.hyperframes_bin
    )
    if not configured:
        return _status(
            "optional_unavailable",
            "HyperFrames 未配置；设置 MANGO_HYPERFRAMES_RUNTIME_DIR 或 MANGO_HYPERFRAMES_BIN 后可启用",
        )
    runtime_dir = settings.hyperframes_runtime_dir or _hyperframes_runtime_from_binary(
        settings.hyperframes_bin
    )
    binary = settings.hyperframes_bin or (
        runtime_dir / "node_modules" / ".bin" / "hyperframes"
        if runtime_dir is not None
        else None
    )
    gsap = (
        runtime_dir / "node_modules" / "gsap" / "dist" / "gsap.min.js"
        if runtime_dir is not None
        else None
    )
    node, _ = _discover_executable(None, "node", which)
    ready = bool(
        runtime_dir
        and runtime_dir.is_dir()
        and _is_executable(binary)
        and gsap is not None
        and gsap.is_file()
        and _is_executable(node)
        and ffmpeg_available
    )
    if ready:
        return _status("available", "HyperFrames 本地运行时可用")
    return _status(
        "misconfigured",
        "HyperFrames 配置不完整；需要运行时目录、HyperFrames 二进制、GSAP、Node 和 FFmpeg",
    )


def _whisper_status(
    *, ffmpeg_available: bool, module_available: Callable[[str], bool]
) -> DoctorStatus:
    if not module_available("whisper"):
        return _status(
            "optional_unavailable",
            "本地 Whisper 未安装；需要逐字稿时再安装 openai-whisper",
        )
    if not ffmpeg_available:
        return _status(
            "optional_unavailable",
            "Whisper 已安装，但仍需要可用的 FFmpeg",
        )
    return _status("available", "本地 Whisper 转写组件可用")


def _jianying_status(settings: RuntimeSettings) -> DoctorStatus:
    root = settings.jianying_skill_root
    if root is None:
        return _status(
            "optional_unavailable",
            "剪映 Skill 未配置；需要本地草稿交接时再设置 MANGO_JY_SKILL_ROOT",
        )
    if (root / "SKILL.md").is_file():
        return _status("available", "剪映草稿交接 Skill 可用")
    return _status(
        "misconfigured",
        "剪映 Skill 路径无效；请确认目录中存在 SKILL.md",
    )


def _publisher_status(settings: RuntimeSettings) -> DoctorStatus:
    if not settings.publishing_enabled:
        return _status(
            "disabled",
            "本地发布适配器默认关闭；即使启用仍需逐平台人工确认",
        )
    if (
        settings.sau_root is None
        or settings.sau_bin is None
        or not _is_executable(settings.sau_bin)
    ):
        return _status(
            "misconfigured",
            "发布已请求启用，但本地适配器不可用；请配置 MANGO_SAU_ROOT 或 MANGO_SAU_BIN",
        )
    return _status(
        "available",
        "本地发布适配器可用；提交前仍需逐平台人工确认",
    )


def _digital_human_status(settings: RuntimeSettings) -> DoctorStatus:
    if settings.heygen_bin is None:
        return _status(
            "disabled",
            "数字人默认关闭；启用前需要本地 CLI、本人授权资产与人工确认",
        )
    if not _is_executable(settings.heygen_bin):
        return _status("misconfigured", "已配置 HeyGen CLI 路径，但该文件不可执行")
    return _status(
        "available",
        "HeyGen 本地 CLI 可调用；生成前仍需核验本人授权资产和额度",
    )


def collect_runtime_doctor(
    paths: RuntimePaths,
    settings: RuntimeSettings,
    *,
    which: Callable[[str], str | None] = shutil.which,
    module_available: Callable[[str], bool] = _module_available,
) -> dict[str, DoctorStatus]:
    """Inspect local prerequisites without reading credentials or calling providers."""
    ffmpeg, ffmpeg_available = _ffmpeg_status(settings, which)
    return {
        "data_root": _data_root_status(paths),
        "ffmpeg": ffmpeg,
        "whisper": _whisper_status(
            ffmpeg_available=ffmpeg_available, module_available=module_available
        ),
        "hyperframes": _hyperframes_status(
            settings, which, ffmpeg_available=ffmpeg_available
        ),
        "jianying": _jianying_status(settings),
        "digital_human": _digital_human_status(settings),
        "publisher": _publisher_status(settings),
    }
