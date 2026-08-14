from __future__ import annotations

import json
import hashlib
import logging
import os
import fcntl
import re
import shutil
import threading
import time
import uuid
from dataclasses import asdict
from decimal import Decimal, InvalidOperation
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Any, BinaryIO, Callable

from .benchmark_analysis import analyze_benchmark_video
from .content_ai import generate_content_package
from .content_automation import automate_content_package
from .content_foundation import extract_supported_url, get_asset, load_state
from .digital_human import (
    digital_human_preflight,
    persist_digital_human_plan,
    verify_spoken_script,
)
from .form_contracts import AuthorityManifest, FormQAReport
from .form_state_store import (
    FormStateStore,
    PostCommitMirrorSyncError,
    StateConflictError,
)
from .form_selection import build_form_candidates, build_form_preview, validate_form_selection
from .link_import_jobs import (
    job_dir as import_job_dir,
    load_import_job,
    prepare_import_job,
    run_import_job,
)
from .hyperframes_renderer import render_hyperframes_primary
from .ip_memory_hashing import profile_snapshot_sha256
from .media_engines import (
    generate_static_visuals,
    generate_visual_materials,
    load_engine_settings,
    render_digital_human,
)
from .one_click_recovery import build_failure_summary, recovery_delay
from .pipeline import (
    FFMPEG,
    JOBS_DIR,
    JobSpec,
    Segment,
    create_job_dir,
    extract_cover,
    load_brand_profile,
    media_duration,
    process_video,
    probe_media,
    publish_pack,
    run,
    spoken_hook_score,
    transcribe,
    write_markdown_pack,
)
from .production_planning import build_production_plan
from .production_rules import load_production_rules
from .premium_preview import render_preview
from .viral_cover import generate_viral_covers
from .style_selection import (
    build_content_review,
    build_style_candidates,
    refreeze_content,
    render_style_storyboards,
    validate_content_confirmation,
    validate_style_selection,
)
from .runtime_paths import resolve_runtime_paths
from .transcript_normalization import normalize_chinese


ONE_CLICK_DIR = resolve_runtime_paths().one_click_jobs_root
JOB_ID_PATTERN = re.compile(r"^[a-f0-9]{12}$")
DIGITAL_HUMAN_MODES = {"heygen_api_auto", "heygen_web_manual"}
MAX_HEYGEN_WEB_IMPORT_BYTES = 600 * 1024 * 1024
BASE_CHINESE_CHARACTERS_PER_MINUTE = 240.0
LATIN_WORD_EQUIVALENT_CHARACTERS = 1.6
LONG_SILENCE_THRESHOLD_SECONDS = 0.22
ABNORMAL_SILENCE_THRESHOLD_SECONDS = 0.8
MAX_PLANNED_PAUSE_SECONDS = 1.2
JOB_LOCK = threading.RLock()
ACTIVE_JOBS: set[str] = set()
LOGGER = logging.getLogger(__name__)
STARTUP_RECONCILIATION_TOKEN = uuid.uuid4().hex
CURRENT_WORKFLOW_SCHEMA_VERSION = "single-video-form-v2"
LEGACY_WORKFLOW_SCHEMA_VERSION = "pre-form-selection-v1"
LEGACY_ONE_CLICK_MIGRATION_MANIFEST = MappingProxyType(
    {
        "migration_id": "one-click-unversioned-to-pre-form-selection-v1-2026-07-30",
        "source_schema": "unversioned-one-click-v0",
        "target_schema": LEGACY_WORKFLOW_SCHEMA_VERSION,
        "created_before": "2026-07-30T00:00:00+08:00",
        "required_fields": (
            "job_id",
            "created_at",
            "state",
            "stage",
            "text",
            "digital_human_requested",
            "digital_human_mode",
            "production_mode",
            "initiated_by",
        ),
        "forbidden_fields": (
            "workflow_schema_version",
            "legacy_migration",
        ),
        "forbidden_prefixes": ("form_",),
    }
)
IP_CONTEXT_LOADING = "IP_CONTEXT_LOADING"
IP_CONTEXT_INPUT_REQUIRED = "IP_CONTEXT_INPUT_REQUIRED"
IP_CONTEXT_BLOCKED = "IP_CONTEXT_BLOCKED"
IP_CONTEXT_READY = "IP_CONTEXT_READY"
IP_SNAPSHOT_CONFIRMATION_REQUIRED = "IP_SNAPSHOT_CONFIRMATION_REQUIRED"
IP_SNAPSHOT_FROZEN = "IP_SNAPSHOT_FROZEN"
FORM_QA_AUDIT_SCHEMA_VERSION = "form-qa-audit-v1"
FORM_QA_PROFILE_EVIDENCE_SCHEMA_VERSION = "form-qa-profile-evidence-v1"
FORM_QA_SOURCE_AUTHORITY_SCHEMA_VERSION = "form-qa-source-authority-v1"
FORM_REVIEW_PACKAGE_VERSION = "form-review-package-v2"
_FORM_REVIEW_PROTECTED_UPDATE_FIELDS = {
    "workflow_schema_version",
    "form_qa",
    "form_qa_run_id",
    "form_qa_binding",
    "blocking_issues",
    "review_package",
    "manual_review_required",
    "final_review_approved_by",
    "final_review_approved_at",
    "final_review_note",
    "form_qa_source_authority",
    "form_qa_aligned_script_source",
    "form_qa_fact_asset_source",
    "form_qa_content_review_ref",
    "form_qa_fact_asset_refs",
}
_FORM_QA_UPSTREAM_SOURCE_FIELDS = {
    "form_qa_aligned_script_source",
    "form_qa_fact_asset_source",
    "form_qa_source_authority",
    "form_qa_content_review_ref",
    "form_qa_fact_asset_refs",
}
_FORM_QA_FROZEN_SOURCE_BINDING_FIELDS = {
    "approved_script",
    "content_confirmed_fingerprint",
    "script_fingerprint",
    "fact_asset_ids",
}
_FORM_QA_AUTHORITY_REF_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class FormSelectionError(ValueError):
    """A form selection failure with an API-safe error classification."""

    def __init__(self, error_code: str, message: str, status_code: int) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.status_code = status_code


_RECONCILABLE_RESTART_STATES = {
    "running",
    "diagnosing_failure",
    "auto_repair_waiting",
    "auto_repairing",
}


def _supported_voice_settings(
    delivery_profile: dict[str, Any] | None,
) -> dict[str, float | int]:
    delivery = dict(delivery_profile or {})
    try:
        speed = float(delivery.get("speed") or 1.10)
    except (TypeError, ValueError):
        speed = 1.10
    try:
        pitch = int(delivery.get("pitch") or 0)
    except (TypeError, ValueError):
        pitch = 0
    return {
        "speed": round(max(0.75, min(1.25, speed)), 2),
        "pitch": max(-10, min(10, pitch)),
    }


def _speech_delivery_diagnostics(
    segments: list[Segment],
    actual_script: str,
    *,
    target_speed: float,
    emphasis_words: list[str] | None = None,
    pause_plan: list[str] | None = None,
    loudness_diagnostics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    ordered = sorted(segments, key=lambda item: (float(item.start), float(item.end)))
    duration_seconds = max(
        (max(0.0, float(item.end)) for item in ordered),
        default=0.0,
    )
    normalized_script = normalize_chinese(actual_script)
    cjk_character_count = sum(
        1 for character in normalized_script if "\u4e00" <= character <= "\u9fff"
    )
    latin_word_count = len(
        re.findall(
            r"[A-Za-z0-9]+(?:[._+-][A-Za-z0-9]+)*",
            normalized_script,
        )
    )
    character_count = (
        cjk_character_count
        + latin_word_count * LATIN_WORD_EQUIVALENT_CHARACTERS
    )
    characters_per_minute = (
        character_count / duration_seconds * 60 if duration_seconds > 0 else 0.0
    )
    target_characters_per_minute = (
        BASE_CHINESE_CHARACTERS_PER_MINUTE * target_speed
    )
    speed_deviation_ratio = (
        abs(characters_per_minute - target_characters_per_minute)
        / target_characters_per_minute
        if target_characters_per_minute > 0 and duration_seconds > 0
        else None
    )
    silence_intervals: list[dict[str, float]] = []
    previous_end = 0.0
    for segment in ordered:
        start = max(0.0, float(segment.start))
        end = max(start, float(segment.end))
        gap = start - previous_end
        if gap >= LONG_SILENCE_THRESHOLD_SECONDS:
            silence_intervals.append(
                {
                    "start": round(previous_end, 3),
                    "end": round(start, 3),
                    "duration": round(gap, 3),
                }
            )
        previous_end = max(previous_end, end)

    planned_pause_durations: list[float] = []
    for item in pause_plan or []:
        match = re.search(r"(\d+(?:\.\d+)?)\s*秒", str(item))
        planned_pause_durations.append(float(match.group(1)) if match else 0.25)
    planned_intervals: list[dict[str, float]] = []
    unexpected_intervals: list[dict[str, float]] = []
    remaining_plans = list(planned_pause_durations)
    for interval in silence_intervals:
        duration = float(interval["duration"])
        matched_plan_index: int | None = None
        for index, planned_duration in enumerate(remaining_plans):
            tolerance = max(0.2, planned_duration * 0.75)
            if (
                duration <= MAX_PLANNED_PAUSE_SECONDS
                and abs(duration - planned_duration) <= tolerance
            ):
                matched_plan_index = index
                break
        if matched_plan_index is not None:
            planned_intervals.append(interval)
            remaining_plans.pop(matched_plan_index)
        elif duration >= ABNORMAL_SILENCE_THRESHOLD_SECONDS:
            unexpected_intervals.append(interval)

    normalized_actual = re.sub(
        r"[^\w\u4e00-\u9fff]+",
        "",
        normalized_script,
    ).lower()
    required_emphasis = [
        str(item).strip()
        for item in emphasis_words or []
        if str(item).strip()
    ]
    missing_emphasis = [
        item
        for item in required_emphasis
        if re.sub(
            r"[^\w\u4e00-\u9fff]+",
            "",
            normalize_chinese(item),
        ).lower()
        not in normalized_actual
    ]
    loudness = dict(
        loudness_diagnostics
        or {
            "available": False,
            "status": "unavailable",
            "needs_manual_review": False,
        }
    )
    return {
        "target_speed": target_speed,
        "target_characters_per_minute": round(target_characters_per_minute, 2),
        "duration_seconds": round(duration_seconds, 3),
        "characters_per_minute": round(characters_per_minute, 2),
        "speech_unit_count": round(character_count, 2),
        "cjk_character_count": cjk_character_count,
        "latin_word_count": latin_word_count,
        "mixed_language_model": "cjk_plus_latin_word_equivalent",
        "speed_deviation_ratio": (
            round(speed_deviation_ratio, 4)
            if speed_deviation_ratio is not None
            else None
        ),
        "long_silence_diagnostics": {
            "available": bool(ordered),
            "source": "asr_segment_timestamps",
            "threshold_seconds": LONG_SILENCE_THRESHOLD_SECONDS,
            "abnormal_threshold_seconds": ABNORMAL_SILENCE_THRESHOLD_SECONDS,
            "count": len(silence_intervals),
            "intervals": silence_intervals,
            "planned_count": len(planned_intervals),
            "planned_intervals": planned_intervals,
            "unexpected_count": len(unexpected_intervals),
            "unexpected_intervals": unexpected_intervals,
        },
        "emphasis_diagnostics": {
            "required": required_emphasis,
            "matched": [
                item for item in required_emphasis if item not in missing_emphasis
            ],
            "missing": missing_emphasis,
            "passed": not missing_emphasis,
        },
        "loudness_diagnostics": loudness,
    }


def _audio_loudness_diagnostics(source_path: Path) -> dict[str, Any]:
    try:
        result = run(
            [
                FFMPEG,
                "-hide_banner",
                "-nostats",
                "-i",
                str(source_path),
                "-vn",
                "-af",
                "volumedetect",
                "-f",
                "null",
                "-",
            ],
            capture=True,
        )
        output = str(result.stderr or "")
        mean_match = re.search(r"mean_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", output)
        max_match = re.search(r"max_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", output)
        if not mean_match or not max_match:
            raise ValueError("volumedetect output missing volume metrics")
        mean_volume = float(mean_match.group(1))
        max_volume = float(max_match.group(1))
    except Exception as exc:
        return {
            "available": False,
            "source": "ffmpeg_volumedetect",
            "status": "unavailable",
            "needs_manual_review": False,
            "diagnostic_error": str(exc),
        }

    status = "passed"
    if max_volume >= -0.5:
        status = "clipping_risk"
    elif mean_volume < -24.0:
        status = "too_quiet"
    elif mean_volume > -8.0:
        status = "too_loud"
    return {
        "available": True,
        "source": "ffmpeg_volumedetect",
        "mean_volume_db": mean_volume,
        "max_volume_db": max_volume,
        "target_mean_volume_range_db": [-24.0, -8.0],
        "clipping_threshold_db": -0.5,
        "status": status,
        "needs_manual_review": status != "passed",
    }


def _speech_manual_review_reasons(verification: dict[str, Any]) -> list[str]:
    reasons: list[str] = []
    if float(verification.get("duration_seconds") or 0.0) <= 0:
        reasons.append("数字人口播时长不可用")
    speed_deviation = verification.get("speed_deviation_ratio")
    if speed_deviation is not None and float(speed_deviation) > 0.25:
        reasons.append("数字人口播语速偏离导演目标超过25%")
    silence = dict(verification.get("long_silence_diagnostics") or {})
    if int(silence.get("unexpected_count") or 0) > 0:
        reasons.append("数字人口播存在未规划的异常长停顿")
    emphasis = dict(verification.get("emphasis_diagnostics") or {})
    missing_emphasis = list(emphasis.get("missing") or [])
    if missing_emphasis:
        reasons.append(f"数字人口播缺少强调词：{'、'.join(missing_emphasis)}")
    loudness = dict(verification.get("loudness_diagnostics") or {})
    if loudness.get("needs_manual_review"):
        reasons.append(f"数字人口播响度异常：{loudness.get('status') or 'unknown'}")
    return reasons


def _read_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(f"{path.suffix}.tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    temporary.replace(path)


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _file_matches_record(
    path: Path, record: dict[str, Any], *, require_hash: bool = False
) -> bool:
    if not path.is_file() or path.stat().st_size <= 0:
        return False
    expected_size = int(record.get("size") or record.get("raw_file_size") or 0)
    if expected_size and path.stat().st_size != expected_size:
        return False
    expected_hash = str(
        record.get("sha256")
        or record.get("content_sha256")
        or record.get("file_sha256")
        or record.get("raw_file_sha256")
        or ""
    ).strip()
    if require_hash and not expected_hash:
        return False
    return not expected_hash or _file_sha256(path) == expected_hash


def _validated_digital_human_raw_path(
    render_dir: Path, raw_video: Path
) -> Path | None:
    if render_dir.is_symlink():
        return None
    resolved_render_dir = render_dir.resolve()
    canonical_raw = render_dir / "digital-human-raw.mp4"
    if raw_video.absolute() != canonical_raw.absolute():
        return None
    if raw_video.is_symlink() or not raw_video.is_file():
        return None
    resolved_raw = raw_video.resolve()
    if (
        resolved_raw.name != "digital-human-raw.mp4"
        or resolved_raw.parent != resolved_render_dir
        or not resolved_raw.is_file()
    ):
        return None
    return resolved_raw


_PROFILE_SNAPSHOT_BINDING_FIELDS = (
    "ip_id",
    "content_lane_id",
    "profile_version",
    "profile_snapshot_id",
    "profile_snapshot_sha256",
)


def _profile_snapshot_binding(payload: dict[str, Any]) -> dict[str, Any]:
    """Return the immutable profile identity copied into downstream artifacts."""

    binding = {
        "ip_id": str(payload.get("ip_id") or "").strip(),
        "content_lane_id": str(payload.get("content_lane_id") or "").strip(),
        "profile_snapshot_id": str(
            payload.get("profile_snapshot_id") or ""
        ).strip(),
        "profile_snapshot_sha256": str(
            payload.get("profile_snapshot_sha256") or ""
        ).strip(),
    }
    try:
        profile_version = int(payload.get("profile_version"))
    except (TypeError, ValueError) as error:
        raise RuntimeError("IP 资料冻结快照绑定不完整") from error
    if profile_version <= 0 or not all(binding.values()):
        raise RuntimeError("IP 资料冻结快照绑定不完整")
    return {
        "ip_id": binding["ip_id"],
        "content_lane_id": binding["content_lane_id"],
        "profile_version": profile_version,
        "profile_snapshot_id": binding["profile_snapshot_id"],
        "profile_snapshot_sha256": binding["profile_snapshot_sha256"],
    }


def _task_profile_snapshot_binding(
    payload: dict[str, Any],
) -> dict[str, Any] | None:
    """Normalize a task binding while keeping legacy jobs explicitly unscoped."""

    has_snapshot_fields = any(
        payload.get(field) not in (None, "")
        for field in (
            "profile_version",
            "profile_snapshot_id",
            "profile_snapshot_sha256",
        )
    )
    if not has_snapshot_fields:
        return None
    try:
        return _profile_snapshot_binding(payload)
    except (TypeError, RuntimeError, ValueError):
        return {}


def _attach_profile_snapshot_binding(
    artifact: dict[str, Any],
    binding: dict[str, Any],
) -> dict[str, Any]:
    normalized = _profile_snapshot_binding(binding)
    existing = artifact.get("profile_snapshot")
    if existing:
        if not isinstance(existing, dict):
            raise RuntimeError("产物中的 IP 资料冻结快照绑定不完整")
        if _profile_snapshot_binding(existing) != normalized:
            raise RuntimeError("产物已绑定不同的 IP 资料冻结快照，不能覆盖")
    artifact["profile_snapshot"] = dict(normalized)
    return artifact


def _bind_profile_snapshot_to_copy_package(
    copy_package: dict[str, Any], binding: dict[str, Any]
) -> dict[str, Any]:
    """Bind the copy and every platform package without mutating callers."""

    package = dict(copy_package)
    _attach_profile_snapshot_binding(package, binding)
    raw_platform_packages = package.get("platform_packages") or {}
    if not isinstance(raw_platform_packages, dict):
        raise RuntimeError("平台发布包结构无效")
    platform_packages: dict[str, dict[str, Any]] = {}
    for platform, raw_package in raw_platform_packages.items():
        if not isinstance(raw_package, dict):
            raise RuntimeError(f"{platform} 平台发布包结构无效")
        platform_package = dict(raw_package)
        _attach_profile_snapshot_binding(platform_package, binding)
        platform_packages[str(platform)] = platform_package
    package["platform_packages"] = platform_packages
    return package


def _write_digital_human_binding(
    render_dir: Path,
    *,
    raw_video: Path,
    approved_script_sha256: str,
    provider: str,
    mode: str,
    provider_video_id: str = "",
    provider_task_id: str = "",
    provider_applied_voice_settings: dict[str, Any] | None = None,
    evidence: str = "provider_render_return",
    profile_snapshot_binding: dict[str, Any] | None = None,
) -> dict[str, Any]:
    canonical_raw = _validated_digital_human_raw_path(render_dir, raw_video)
    if canonical_raw is None:
        if raw_video.is_symlink():
            raise RuntimeError("数字人原片不能是符号链接")
        raise RuntimeError("数字人原片路径不是当前渲染任务的 canonical 原片")
    if canonical_raw.stat().st_size <= 0:
        raise RuntimeError("数字人原片为空，不能建立付费产物绑定")
    provider = str(provider).strip()
    mode = str(mode).strip()
    provider_video_id = str(provider_video_id).strip()
    provider_task_id = str(provider_task_id or provider_video_id).strip()
    applied_voice_settings = {
        key: value
        for key, value in dict(provider_applied_voice_settings or {}).items()
        if key in {"speed", "pitch"}
    }
    if mode == "heygen_api_auto" and (
        provider != "heygen" or not (provider_video_id or provider_task_id)
    ):
        raise RuntimeError("HeyGen API 绑定缺少 Provider 视频或任务 ID")
    if mode == "heygen_web_manual" and (
        provider != "heygen_web" or evidence != "user_confirmed_web_import"
    ):
        raise RuntimeError("HeyGen 网页绑定缺少明确的人工导入凭证")
    binding = {
        "provider": provider,
        "mode": mode,
        "provider_video_id": provider_video_id,
        "provider_task_id": provider_task_id,
        "provider_applied_voice_settings": applied_voice_settings,
        "approved_script_sha256": str(approved_script_sha256).strip(),
        "raw_file_path": str(canonical_raw),
        "raw_file_sha256": _file_sha256(canonical_raw),
        "raw_file_size": canonical_raw.stat().st_size,
        "evidence": evidence,
        "bound_at": now_iso(),
    }
    if profile_snapshot_binding is not None:
        _attach_profile_snapshot_binding(binding, profile_snapshot_binding)
    _atomic_write_json(render_dir / "digital-human-binding.json", binding)
    return binding


def _validated_digital_human_binding(
    render_dir: Path | None,
    *,
    approved_script_sha256: str,
    mode: str,
    profile_snapshot_binding: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if render_dir is None:
        return {}
    raw_video = render_dir / "digital-human-raw.mp4"
    canonical_raw = _validated_digital_human_raw_path(render_dir, raw_video)
    if canonical_raw is None:
        return {}
    binding_path = render_dir / "digital-human-binding.json"
    binding = _read_json(binding_path)
    expected_provider = "heygen_web" if mode == "heygen_web_manual" else "heygen"
    if not binding:
        return {}
    bound_path_text = str(binding.get("raw_file_path") or "").strip()
    bound_path = Path(bound_path_text) if bound_path_text else Path()
    raw_hash = str(binding.get("raw_file_sha256") or "").strip()
    raw_size = int(binding.get("raw_file_size") or 0)
    provider_video_id = str(binding.get("provider_video_id") or "").strip()
    provider_task_id = str(binding.get("provider_task_id") or "").strip()
    if (
        not approved_script_sha256
        or bound_path.absolute() != canonical_raw.absolute()
        or bound_path.is_symlink()
        or binding.get("provider") != expected_provider
        or binding.get("mode") != mode
        or binding.get("approved_script_sha256") != approved_script_sha256
        or not raw_hash
        or raw_size <= 0
        or not _file_matches_record(bound_path, binding, require_hash=True)
    ):
        return {}
    if mode == "heygen_api_auto" and not (provider_video_id or provider_task_id):
        return {}
    if mode == "heygen_web_manual":
        handoff = _read_json(render_dir / "heygen_web_handoff.json")
        if (
            binding.get("evidence") != "user_confirmed_web_import"
            or handoff.get("state") != "imported"
            or handoff.get("script_fingerprint") != approved_script_sha256
        ):
            return {}
    if profile_snapshot_binding is not None:
        if not isinstance(binding.get("profile_snapshot"), dict):
            return {}
        try:
            if _profile_snapshot_binding(
                dict(binding["profile_snapshot"])
            ) != _profile_snapshot_binding(profile_snapshot_binding):
                return {}
        except (TypeError, RuntimeError, ValueError):
            return {}
    return binding


def _write_render_review_status(render_dir: Path) -> None:
    _atomic_write_json(
        render_dir / "status.json",
        {
            "stage": "complete",
            "progress": 100,
            "message": "成片与发布包已完成，等待人工确认",
        },
    )


def _sync_delivery_qa_report(render_dir: Path, final_video: Path) -> dict[str, Any]:
    """Replace pre-finish media facts with the actual delivery artifact facts."""
    report_path = render_dir / "qa_report.json"
    report = _read_json(report_path)
    final_probe = probe_media(final_video)
    video_stream = next(
        (
            item
            for item in final_probe.get("streams", [])
            if item.get("codec_type") == "video"
        ),
        {},
    )
    width = int(video_stream.get("width") or 0)
    height = int(video_stream.get("height") or 0)
    checks = dict(report.get("checks") or {})
    checks["vertical_9x16"] = bool(width and height and width * 16 == height * 9)
    checks["vertical_1080x1920"] = width == 1080 and height == 1920
    report.update(
        {
            "final": final_probe,
            "final_duration": float(
                (final_probe.get("format") or {}).get("duration") or 0
            ),
            "delivery_resolution": {"width": width, "height": height},
            "checks": checks,
        }
    )
    report_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return report


def _cinematic_title(value: str, fallback: str) -> str:
    cleaned = re.sub(r"\s+", "", value).strip("，。！？；：") or fallback
    if len(cleaned) <= 13:
        return cleaned
    return f"{cleaned[:13]}\n{cleaned[13:26]}"


def build_dynamic_cinematic_scenes(
    copy_package: dict[str, Any],
    duration: float,
    *,
    segments: list[Segment] | None = None,
) -> list[dict[str, Any]]:
    plan = dict(copy_package.get("production_plan") or {})
    beats = list((plan.get("visual_beat_plan") or {}).get("beats") or [])
    if segments:
        cards = list(copy_package.get("visual_cards") or [])
        beats = [
            {
                "start": item.start,
                "end": item.end,
                "spoken_text": item.text,
                "title": str((cards[index % len(cards)] if cards else {}).get("title") or item.text),
                "points": list((cards[index % len(cards)] if cards else {}).get("points") or []),
            }
            for index, item in enumerate(segments)
            if item.text.strip() and item.start < duration
        ]
    if not beats:
        beats = [
            {
                "start": 0.0,
                "end": max(1.0, duration),
                "spoken_text": copy_package.get("hook") or copy_package.get("title") or "本地口播",
                "title": copy_package.get("title") or "先讲清楚，再做选择",
                "points": [],
            }
        ]
    renderer_ids = ("real_question", "ability_chain", "release_signal", "reframe")
    fallback_points = list(copy_package.get("keywords") or []) + ["判断", "表达", "作品"]
    scenes: list[dict[str, Any]] = []
    for index, beat in enumerate(beats):
        start = max(0.0, float(beat.get("start") or 0.0))
        if start >= duration:
            continue
        end = min(duration, max(start + 0.8, float(beat.get("end") or start + 3.0)))
        spoken = str(beat.get("spoken_text") or copy_package.get("hook") or "").strip()
        raw_title = str(beat.get("title") or beat.get("title_extension") or copy_package.get("title") or "")
        points = [str(item) for item in (beat.get("points") or []) if str(item).strip()]
        points = (points + fallback_points)[:3]
        scene_id = renderer_ids[index % len(renderer_ids)]
        title = _cinematic_title(raw_title, "把观点变成可理解的画面")
        base = {
            "start": start,
            "end": end,
            "id": scene_id,
            "spoken": spoken or raw_title,
            "kicker": str(beat.get("kicker") or "MANGO AI INSIGHT")[:28],
            "title": title,
            "explain": str(copy_package.get("result") or "让观众更快理解这句话")[:34],
        }
        if scene_id == "ability_chain":
            base["nodes"] = (points + ["判断", "表达", "作品"])[:3]
        elif scene_id == "release_signal":
            base["metric"] = f"{start:.0f}–{end:.0f}s"
        elif scene_id == "reframe":
            base["old"] = _cinematic_title(points[0] if points else "只复述口播", "只复述口播").replace("\n", "")[:13]
            base["new"] = _cinematic_title(raw_title, "扩展观众理解").replace("\n", "")[:15]
        scenes.append(base)
    if scenes and scenes[-1]["end"] < duration:
        scenes[-1]["end"] = duration
    return scenes


def _visual_cutaway_source(
    source: Path,
    manifest: dict[str, Any],
    render_dir: Path,
    duration: float,
) -> Path:
    clips = [item for item in manifest.get("clips", []) if item.get("state") == "generated"]
    clips = [item for item in clips if Path(str(item.get("path") or "")).is_file()]
    if not clips:
        return source
    destination = render_dir / "visual-composite.mp4"
    command = [FFMPEG, "-y", "-hide_banner", "-loglevel", "error", "-i", str(source)]
    for item in clips:
        command.extend(["-i", str(item["path"])])
    filters = ["[0:v]scale=720:1280,setsar=1[base]"]
    previous = "base"
    for index, item in enumerate(clips, start=1):
        start = max(0.2, min(float(item.get("start") or 0.0), max(0.2, duration - 1.0)))
        visible = min(2.6, max(1.0, duration - start))
        filters.append(
            f"[{index}:v]scale=720:1280:force_original_aspect_ratio=increase,"
            f"crop=720:1280,trim=duration={visible:.3f},setpts=PTS-STARTPTS+{start:.3f}/TB,"
            "drawbox=x=24:y=78:w=150:h=42:color=black@0.62:t=fill,"
            "drawtext=text='AI VISUAL':x=42:y=88:fontsize=22:fontcolor=white[vai"
            f"{index}]"
        )
        current = f"mix{index}"
        filters.append(
            f"[{previous}][vai{index}]overlay=0:0:eof_action=pass:shortest=0:"
            f"enable='between(t,{start:.3f},{start + visible:.3f})'[{current}]"
        )
        previous = current
        item["inserted_at"] = start
        item["inserted_duration"] = visible
    command.extend(
        [
            "-filter_complex",
            ";".join(filters),
            "-map",
            f"[{previous}]",
            "-map",
            "0:a:0?",
            "-t",
            f"{duration:.3f}",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "18",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-pix_fmt",
            "yuv420p",
            str(destination),
        ]
    )
    try:
        run(command)
        manifest["inserted_into_video"] = True
        return destination
    except Exception as error:
        manifest["inserted_into_video"] = False
        manifest["insert_error"] = str(error)[-600:]
        return source


def _static_keyframes_as_visual_manifest(
    static_manifest: dict[str, Any], render_dir: Path
) -> dict[str, Any]:
    """动态供应商不可用时，把真实 GPT 关键帧做成轻推镜备用 B-roll。"""
    images = [item for item in static_manifest.get("images", []) if item.get("state") == "generated"]
    images = [item for item in images if Path(str(item.get("path") or "")).is_file()]
    fallback: dict[str, Any] = {
        "state": "not_needed",
        "provider": "gpt_image_keyframe_motion",
        "clips": [],
        "message": "没有可转换的 GPT 关键帧",
        "rule": static_manifest.get("rule"),
    }
    if not images:
        return fallback
    output_dir = render_dir / "visual-assets"
    output_dir.mkdir(parents=True, exist_ok=True)
    for index, item in enumerate(images, start=1):
        source = Path(str(item["path"]))
        destination = output_dir / f"gpt-keyframe-motion-{index:02d}.mp4"
        try:
            run(
                [
                    FFMPEG,
                    "-y",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-loop",
                    "1",
                    "-i",
                    str(source),
                    "-t",
                    "2.6",
                    "-vf",
                    "scale=760:1340:force_original_aspect_ratio=increase,crop=720:1280,"
                    "zoompan=z='min(zoom+0.0012,1.08)':d=78:s=720x1280:fps=30,format=yuv420p",
                    "-an",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-crf",
                    "18",
                    str(destination),
                ]
            )
            fallback["clips"].append(
                {
                    **item,
                    "clip_id": f"gpt-keyframe-motion-{index:02d}",
                    "path": str(destination),
                    "state": "generated",
                    "mode": "keyframe_motion_fallback",
                    "source_image": str(source),
                }
            )
        except Exception as error:
            fallback["clips"].append(
                {**item, "state": "failed", "message": str(error)[-600:]}
            )
    generated = [item for item in fallback["clips"] if item.get("state") == "generated"]
    fallback.update(
        {
            "state": "generated" if generated else "failed",
            "message": f"已把 {len(generated)}/{len(images)} 张 GPT 关键帧转为轻推镜备用素材",
        }
    )
    return fallback


def apply_latest_cinematic_finish(
    job_id: str,
    render_dir: Path,
    result: dict[str, Any],
    copy_package: dict[str, Any],
    *,
    visual_materials: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """历史任务电影排版兼容路径；新任务统一使用 HyperFrames。"""
    tight_video = render_dir / "tight.mp4"
    if not tight_video.is_file():
        return result
    update_one_click_job(
        job_id,
        stage="cinematic_finish",
        progress=88,
        message="历史任务基础剪辑已完成，正在应用兼容电影排版和三张网感封面",
    )
    cover_sources = sorted(render_dir.glob("source.*"))
    source_for_finish = _visual_cutaway_source(
        tight_video,
        visual_materials or {},
        render_dir,
        float(result.get("duration") or 0),
    )
    scenes = build_dynamic_cinematic_scenes(
        copy_package, float(result.get("duration") or 0)
    )
    cover_suggestions = [
        str(item.get("title") or item.get("hook") or "")
        for item in copy_package.get("cover_variants", [])
        if isinstance(item, dict)
    ]
    finish = render_preview(
        source_for_finish,
        render_dir,
        duration=float(result.get("duration") or 0),
        variant="cinematic",
        atmosphere=1.15,
        cover_source=cover_sources[0] if cover_sources else tight_video,
        scenes=scenes,
        cover_title=str(copy_package.get("title") or ""),
        cover_hook=str(copy_package.get("hook") or ""),
        suggested_hooks=cover_suggestions or None,
    )
    finished_video = Path(str(finish["final"]))
    final_video = render_dir / "final.mp4"
    if finished_video.resolve() != final_video.resolve():
        shutil.copy2(finished_video, final_video)
    _sync_delivery_qa_report(render_dir, final_video)
    upgraded = dict(result)
    upgraded.update(
        {
            "final_video": str(final_video),
            "cover": str(render_dir / "cover.jpg"),
            "cover_manifest": finish.get("cover_manifest") or {},
            "render_variant": "legacy cinematic",
            "atmosphere_boost_percent": 15,
            "premium_concept": str(render_dir / "concept.json"),
            "dynamic_scene_count": len(scenes),
            "visual_materials_inserted": bool(
                visual_materials and visual_materials.get("inserted_into_video")
            ),
        }
    )
    (render_dir / "result.json").write_text(
        json.dumps(upgraded, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return upgraded


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def validate_job_id(job_id: str) -> str:
    if not JOB_ID_PATTERN.fullmatch(job_id):
        raise ValueError("一键任务 ID 无效")
    return job_id


def status_path(job_id: str) -> Path:
    return ONE_CLICK_DIR / validate_job_id(job_id) / "status.json"


def form_state_db_path() -> Path:
    return ONE_CLICK_DIR / "form-state.sqlite3"


def _form_state_store(job_id: str) -> FormStateStore:
    store = FormStateStore(
        form_state_db_path(), mirror_path=status_path(job_id)
    )
    store.initialize()
    return store


def _existing_form_state_store(job_id: str) -> FormStateStore:
    validate_job_id(job_id)
    database = form_state_db_path()
    if not database.is_file():
        raise FileNotFoundError("权威一键任务不存在")
    return FormStateStore(database, mirror_path=status_path(job_id))


def read_authoritative_one_click_job(job_id: str) -> dict[str, Any]:
    """Read an existing SQLite job without initialization or legacy migration."""

    store = _existing_form_state_store(job_id)
    try:
        snapshot = store.read_job(job_id)
    except KeyError as error:
        raise FileNotFoundError("权威一键任务不存在") from error
    return _one_click_snapshot_payload(snapshot)


def rotate_one_click_authority(
    job_id: str,
    *,
    expected_revision: int,
    change_kind: str,
    manifest: AuthorityManifest,
    reason: str,
) -> dict[str, Any]:
    """Rotate one-click authority through the SQLite transaction boundary."""

    validate_job_id(job_id)
    with JOB_LOCK:
        store = _form_state_store(job_id)
        rotation_result = store.rotate_authority(
            job_id,
            expected_revision=expected_revision,
            change_kind=change_kind,
            manifest=manifest,
            reason=reason,
        )
        snapshot = store.read_job(job_id)
        store.sync_compatibility_mirror_after_commit(
            snapshot,
            operation="authority_rotation",
            reconciliation_action="retry_compatibility_mirror_from_sqlite",
            status=rotation_result.status,
            metadata={
                "rotation_id": rotation_result.rotation_id,
                "new_generation_id": rotation_result.new_generation_id,
                "rotation_result": rotation_result,
            },
        )
        payload = _one_click_snapshot_payload(snapshot)
        payload.update(
            {
                "committed": True,
                "mirror_sync": "synced",
                "new_generation_id": rotation_result.new_generation_id,
                "rotation_id": rotation_result.rotation_id,
                "rotation_result": asdict(rotation_result),
            }
        )
        return payload


def _one_click_snapshot_payload(snapshot: Any) -> dict[str, Any]:
    payload = dict(snapshot.payload)
    payload["job_id"] = snapshot.job_id
    payload["status_revision"] = snapshot.status_revision
    payload["publish_allowed"] = snapshot.publish_allowed
    payload["updated_at"] = snapshot.updated_at
    return payload


def _one_click_status(payload: dict[str, Any]) -> str:
    return str(payload.get("stage") or payload.get("state") or "CREATED")


def _one_click_input_fingerprint(payload: dict[str, Any]) -> str:
    source = json.dumps(
        {
            "source_asset_id": payload.get("source_asset_id", ""),
            "text": payload.get("text", ""),
            "url": payload.get("url", ""),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return "sha256:" + hashlib.sha256(source.encode("utf-8")).hexdigest()


def _atomic_write_one_click_job(payload: dict[str, Any]) -> dict[str, Any]:
    payload = dict(payload)
    supplied_revision = payload.pop("status_revision", None)
    payload.pop("updated_at", None)
    payload["publish_allowed"] = False
    job_id = str(payload["job_id"])
    destination = status_path(job_id)
    store = _form_state_store(job_id)
    created = False
    try:
        snapshot = store.read_job(job_id)
    except KeyError:
        if destination.exists():
            snapshot = store.load_or_migrate_job(job_id, destination)
        else:
            snapshot = store.create_job(
                job_id, input_fingerprint=_one_click_input_fingerprint(payload)
            )
            created = True
    if not created and (
        isinstance(supplied_revision, bool)
        or not isinstance(supplied_revision, int)
        or supplied_revision < 0
    ):
        raise StateConflictError(
            f"job {job_id!r} save requires its authoritative status_revision"
        )
    expected_revision = snapshot.status_revision if created else supplied_revision
    snapshot = store.transition(
        job_id,
        expected_revision=expected_revision,
        status=_one_click_status(payload),
        payload=payload,
    )
    store.sync_compatibility_mirror_after_commit(
        snapshot,
        operation="job_mutation",
        reconciliation_action="retry_compatibility_mirror_from_sqlite",
    )
    return _one_click_snapshot_payload(snapshot)


def save_one_click_job(payload: dict[str, Any]) -> dict[str, Any]:
    payload = dict(payload)
    destination = status_path(str(payload["job_id"]))
    destination.parent.mkdir(parents=True, exist_ok=True)
    if "publish_allowed" in payload and payload["publish_allowed"] is not False:
        raise ValueError("publish_allowed 必须严格保持为 false，真实发布始终关闭")
    payload["publish_allowed"] = False
    next_schema = payload.get("workflow_schema_version")
    if not isinstance(next_schema, str) or not next_schema:
        raise ValueError("workflow schema 版本由服务器锁定，普通持久化不能写入无版本任务")
    store = _form_state_store(str(payload["job_id"]))
    try:
        persisted_snapshot = store.read_job(str(payload["job_id"]))
    except KeyError:
        persisted_snapshot = (
            store.load_or_migrate_job(str(payload["job_id"]), destination)
            if destination.exists()
            else None
        )
    if persisted_snapshot is not None:
        persisted = _one_click_snapshot_payload(persisted_snapshot)
        persisted_schema = persisted.get("workflow_schema_version")
        if not isinstance(persisted_schema, str) or persisted_schema != next_schema:
            raise ValueError("workflow_schema_version 由服务器锁定，不能通过普通持久化修改")
        changed_source_fields = {
            field
            for field in _FORM_QA_UPSTREAM_SOURCE_FIELDS
            if payload.get(field) != persisted.get(field)
        }
        if changed_source_fields:
            raise ValueError(
                "形式 QA 上游只读来源不可变："
                + "、".join(sorted(changed_source_fields))
            )
        if persisted.get("form_qa_source_authority") is not None:
            changed_frozen_fields = {
                field
                for field in _FORM_QA_FROZEN_SOURCE_BINDING_FIELDS
                if payload.get(field) != persisted.get(field)
            }
            if changed_frozen_fields:
                raise ValueError(
                    "形式 QA 冻结稿与事实来源绑定不可变："
                    + "、".join(sorted(changed_frozen_fields))
                )
    elif next_schema != CURRENT_WORKFLOW_SCHEMA_VERSION:
        raise ValueError("普通持久化只能创建当前 workflow schema 的新任务")
    elif _FORM_QA_UPSTREAM_SOURCE_FIELDS.intersection(payload):
        raise ValueError("形式 QA 上游只读来源不能通过普通持久化首次建立")
    return _atomic_write_one_click_job(payload)


def update_one_click_job(job_id: str, **updates: Any) -> dict[str, Any]:
    with JOB_LOCK:
        payload = load_one_click_job(job_id, include_render=False)
        if "publish_allowed" in updates and updates["publish_allowed"] is not False:
            raise ValueError("publish_allowed 必须严格保持为 false，真实发布始终关闭")
        if updates.get("stage") == "complete" or updates.get("state") == "succeeded":
            raise ValueError("complete 只能通过 complete_after_form_review 进入")
        protected = _FORM_REVIEW_PROTECTED_UPDATE_FIELDS.intersection(updates)
        if protected:
            raise ValueError(
                "形式 QA 与人工审阅字段受保护，不能通过通用更新入口修改："
                + "、".join(sorted(protected))
            )
        payload.update(updates)
        return save_one_click_job(payload)


def _validated_legacy_migration_source(
    payload: dict[str, Any], job_id: str
) -> dict[str, Any]:
    manifest = LEGACY_ONE_CLICK_MIGRATION_MANIFEST
    persisted_schema = payload.get("workflow_schema_version")
    if persisted_schema == LEGACY_WORKFLOW_SCHEMA_VERSION and isinstance(
        payload.get("legacy_migration"), dict
    ):
        raise ValueError("历史任务已迁移，拒绝重复迁移")
    if "workflow_schema_version" in payload:
        raise ValueError("带 workflow schema 的当前或已迁移任务不能作为无版本历史任务迁移")
    if "legacy_migration" in payload:
        raise ValueError("任务包含已迁移标记，拒绝重复迁移")

    forbidden_prefixes = tuple(manifest["forbidden_prefixes"])
    current_form_fields = sorted(
        key
        for key in payload
        if isinstance(key, str) and key.startswith(forbidden_prefixes)
    )
    if current_form_fields:
        raise ValueError(
            "无版本任务包含当前形式选择字段，不能迁移："
            + "、".join(current_form_fields)
        )

    missing_fields = [
        field
        for field in manifest["required_fields"]
        if field not in payload or payload[field] in (None, "")
    ]
    if missing_fields:
        raise ValueError("历史任务缺少旧形态必要证据：" + "、".join(missing_fields))
    if payload.get("job_id") != job_id:
        raise ValueError("历史任务旧形态 job_id 与迁移目标不一致")
    if payload.get("production_mode") != "digital_human_primary":
        raise ValueError("历史任务缺少旧形态 production_mode 证据")
    if payload.get("initiated_by") != "one_click":
        raise ValueError("历史任务缺少旧形态 initiated_by 证据")
    if payload.get("digital_human_requested") is not True:
        raise ValueError("历史任务缺少旧形态数字人请求证据")
    if payload.get("digital_human_mode") not in DIGITAL_HUMAN_MODES:
        raise ValueError("历史任务旧形态 digital_human_mode 无效")
    if payload.get("publish_allowed") not in (None, False):
        raise ValueError("历史任务包含不安全的发布权限，不能迁移")

    created_at_raw = payload.get("created_at")
    try:
        created_at = datetime.fromisoformat(str(created_at_raw).replace("Z", "+00:00"))
        cutoff = datetime.fromisoformat(str(manifest["created_before"]))
    except ValueError as error:
        raise ValueError("历史任务 created_at 不是可审计时间") from error
    if created_at.tzinfo is None or created_at.utcoffset() is None:
        raise ValueError("历史任务 created_at 必须包含时区")
    if created_at >= cutoff:
        raise ValueError("任务创建时间不早于形式选择功能上线 cutoff，不能迁移")
    return dict(payload)


def migrate_legacy_one_click_job(job_id: str) -> dict[str, Any]:
    """Atomically migrate one eligible pre-form-selection status for startup/ops."""

    with JOB_LOCK:
        destination = status_path(job_id)
        if not destination.exists():
            raise FileNotFoundError("一键任务不存在")
        migration_lock = destination.parent / ".legacy-form-selection-migration.lock"
        migration_lock.parent.mkdir(parents=True, exist_ok=True)
        with migration_lock.open("a+", encoding="utf-8") as lock_handle:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
            try:
                payload = json.loads(destination.read_text(encoding="utf-8"))
                source = _validated_legacy_migration_source(payload, job_id)
                canonical_source = json.dumps(
                    source,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
                manifest = LEGACY_ONE_CLICK_MIGRATION_MANIFEST
                migrated_at = now_iso()
                migrated = dict(source)
                migrated["workflow_schema_version"] = str(manifest["target_schema"])
                migrated["legacy_migration"] = {
                    "migration_id": str(manifest["migration_id"]),
                    "source_schema": str(manifest["source_schema"]),
                    "target_schema": str(manifest["target_schema"]),
                    "created_before": str(manifest["created_before"]),
                    "source_sha256": "sha256:"
                    + hashlib.sha256(canonical_source).hexdigest(),
                    "migrated_at": migrated_at,
                }
                migrated["publish_allowed"] = False
                migrated["updated_at"] = migrated_at
                temporary = destination.with_name(
                    f".{destination.name}.{uuid.uuid4().hex}.migration.tmp"
                )
                temporary.write_text(
                    json.dumps(migrated, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                temporary.replace(destination)
                return migrated
            finally:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)


def load_one_click_job(job_id: str, *, include_render: bool = True) -> dict[str, Any]:
    path = status_path(job_id)
    store = _form_state_store(job_id)
    try:
        snapshot = store.load_or_migrate_job(job_id, path)
    except FileNotFoundError as error:
        raise FileNotFoundError("一键任务不存在") from error
    payload = _one_click_snapshot_payload(snapshot)
    failure_summary = payload.get("failure_summary")
    if isinstance(failure_summary, dict):
        failure_summary = dict(failure_summary)
        failure_summary["manual_retry_allowed"] = _manual_retry_eligibility(
            {**payload, "failure_summary": failure_summary}
        )["allowed"]
        payload["failure_summary"] = failure_summary
    result = payload.get("result")
    if isinstance(result, dict) and not result.get("render_batches"):
        batch_report_path = Path(str(result.get("batch_report") or ""))
        if batch_report_path.is_file():
            try:
                result["render_batches"] = json.loads(
                    batch_report_path.read_text(encoding="utf-8")
                )
            except (OSError, json.JSONDecodeError):
                pass
    render_job_id = payload.get("render_job_id")
    import_job_id = payload.get("import_job_id")
    if include_render and import_job_id and payload.get("state") == "running":
        try:
            import_job = load_import_job(str(import_job_id))
            payload["import"] = import_job
            if payload.get("stage") == "import":
                import_percent = float(import_job.get("percent") or 0)
                payload["progress"] = max(
                    int(payload.get("progress") or 0),
                    5 + int(max(0, min(100, import_percent)) * 0.15),
                )
                payload["message"] = import_job.get("message") or payload.get("message")
        except (OSError, ValueError, json.JSONDecodeError):
            pass
    if include_render and render_job_id and payload.get("state") == "running":
        render_path = JOBS_DIR / str(render_job_id) / "status.json"
        if render_path.exists():
            try:
                render = json.loads(render_path.read_text(encoding="utf-8"))
                payload["render"] = render
                render_progress = int(render.get("progress") or 0)
                payload["progress"] = max(int(payload.get("progress") or 0), 68 + int(render_progress * 0.28))
                payload["message"] = render.get("message") or payload.get("message")
            except (OSError, json.JSONDecodeError):
                pass
    return payload


def record_content_edit_pattern(
    job_id: str,
    before: str,
    after: str,
    *,
    ip_memory_learning: Any,
) -> dict[str, Any]:
    """Record a saved edit, retaining retryable evidence when learning is unavailable."""

    payload = load_one_click_job(job_id, include_render=False)
    ip_id = str(payload.get("ip_id") or "").strip()
    content_lane_id = str(payload.get("content_lane_id") or "").strip()
    if not ip_id or not content_lane_id or before == after:
        return {"learning_status": "not_applicable"}
    try:
        candidate = ip_memory_learning.record_edit_pattern(
            ip_id, content_lane_id, job_id, before, after
        )
    except ValueError as error:
        if "deterministic preference catalog" in str(error):
            return {"learning_status": "not_applicable"}
        return _retain_learning_outbox(
            job_id, ip_id, content_lane_id, before, after, error
        )
    except Exception as error:
        return _retain_learning_outbox(
            job_id, ip_id, content_lane_id, before, after, error
        )
    return {"learning_status": "recorded", "learning_candidate": candidate}


def _retain_learning_outbox(
    job_id: str,
    ip_id: str,
    content_lane_id: str,
    before: str,
    after: str,
    error: Exception,
) -> dict[str, Any]:
    outbox_path = status_path(job_id).parent / "ip_memory_learning_outbox.json"
    record = {
        "state": "pending",
        "job_id": job_id,
        "ip_id": ip_id,
        "content_lane_id": content_lane_id,
        "before": before,
        "after": after,
        "error": str(error),
        "recorded_at": now_iso(),
    }
    try:
        _atomic_write_json(outbox_path, record)
        return {
            "learning_status": "pending",
            "learning_error": str(error),
            "learning_outbox": str(outbox_path),
        }
    except OSError as outbox_error:
        return {
            "learning_status": "pending",
            "learning_error": f"{error}; outbox write failed: {outbox_error}",
        }


def drain_ip_memory_learning_outbox(
    job_id: str,
    *,
    ip_memory_learning: Any,
) -> dict[str, Any]:
    """Replay one retained edit exactly once after the learning store recovers."""

    job_id = validate_job_id(job_id)
    outbox_path = status_path(job_id).parent / "ip_memory_learning_outbox.json"
    if not outbox_path.exists():
        return {"learning_status": "not_pending"}
    if outbox_path.is_symlink() or not outbox_path.is_file():
        raise ValueError("IP memory learning outbox is invalid")
    try:
        record = json.loads(outbox_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError("IP memory learning outbox is invalid") from error
    if not isinstance(record, dict) or record.get("state") != "pending":
        return {"learning_status": "not_pending"}

    current = load_one_click_job(job_id, include_render=False)
    ip_id = str(current.get("ip_id") or "").strip()
    content_lane_id = str(current.get("content_lane_id") or "").strip()
    if (
        record.get("job_id") != job_id
        or record.get("ip_id") != ip_id
        or record.get("content_lane_id") != content_lane_id
    ):
        raise ValueError("IP memory learning outbox scope mismatch")

    candidate = ip_memory_learning.record_edit_pattern(
        ip_id,
        content_lane_id,
        job_id,
        str(record.get("before") or ""),
        str(record.get("after") or ""),
    )
    try:
        outbox_path.unlink()
    except FileNotFoundError:
        pass
    return {"learning_status": "recorded", "learning_candidate": candidate}


def reconcile_ip_memory_learning_outboxes(
    *,
    ip_memory_learning: Any,
) -> list[dict[str, Any]]:
    """Retry every pending learning outbox without affecting video production."""

    results: list[dict[str, Any]] = []
    if not ONE_CLICK_DIR.is_dir():
        return results
    for path in sorted(ONE_CLICK_DIR.glob("*/ip_memory_learning_outbox.json")):
        try:
            result = drain_ip_memory_learning_outbox(
                path.parent.name,
                ip_memory_learning=ip_memory_learning,
            )
        except (OSError, ValueError, LookupError):
            continue
        if result.get("learning_status") == "recorded":
            results.append(
                {"job_id": path.parent.name, "learning_status": "recorded"}
            )
    return results


def list_one_click_jobs(limit: int = 20) -> list[dict[str, Any]]:
    ONE_CLICK_DIR.mkdir(parents=True, exist_ok=True)
    paths = sorted(
        ONE_CLICK_DIR.glob("*/status.json"),
        key=lambda item: item.stat().st_mtime,
        reverse=True,
    )
    result: list[dict[str, Any]] = []
    for path in paths[: max(1, min(limit, 100))]:
        try:
            result.append(load_one_click_job(path.parent.name))
        except (OSError, ValueError, json.JSONDecodeError):
            continue
    return result


# TASK8_SECURE_IMPLEMENTATION
_FORM_QA_PROFILE_BY_TYPE = {
    "solo_talk": "solo_talk_v1",
    "ip_qa": "ip_qa_v1",
    "vlog_process": "vlog_process_v1",
    "onsite_case_comparison": "onsite_case_comparison_v1",
}
_FORM_QA_PROFILE_CHECKS = {
    "solo_talk_v1": (
        ("solo_hook_timing_unconfirmed", "hook_timing_confirmed", True),
        ("solo_subtitles_unapproved", "approved_subtitles", True),
        ("solo_semantic_overlays_unconfirmed", "semantic_overlays_confirmed", True),
        ("solo_presenter_quality_unconfirmed", "presenter_quality_confirmed", True),
        ("solo_presenter_rights_missing", "presenter_rights_confirmed", True),
    ),
    "ip_qa_v1": (
        ("ip_question_source_missing", "question_sources_confirmed", True),
        ("ip_answer_mapping_invalid", "one_to_one_answer_mapping", True),
        ("ip_fabricated_identity_or_chat", "no_fabricated_identity_chat_feedback", True),
    ),
    "vlog_process_v1": (
        ("vlog_process_order_unconfirmed", "chronological_process_confirmed", True),
        ("vlog_key_nodes_missing", "key_nodes_covered", True),
        ("vlog_ai_used_as_site", "ai_site_representation_present", False),
        ("vlog_privacy_unreviewed", "privacy_reviewed", True),
    ),
    "onsite_case_comparison_v1": (
        ("case_conditions_not_comparable", "comparable_conditions_confirmed", True),
        ("case_fact_traceability_missing", "fact_traceability_confirmed", True),
        ("case_outcome_guarantee", "outcome_guarantee_present", False),
        ("case_anonymization_incomplete", "anonymization_complete", True),
        ("case_ai_used_as_evidence", "case_ai_evidence_present", False),
    ),
}


def _form_qa_json_snapshot(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False, default=str))


def _form_qa_digest(value: Any) -> str:
    canonical = json.dumps(
        _form_qa_json_snapshot(value),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _canonical_form_qa_source_authority(
    *,
    content_fingerprint: str,
    aligned_script_segments: Any,
    fact_assets: Any,
    current_fact_asset_ids: Any,
) -> dict[str, Any]:
    fingerprint = str(content_fingerprint or "").strip()
    if not fingerprint:
        raise ValueError("来源权威快照缺少当前冻结内容指纹")
    if not isinstance(aligned_script_segments, list) or not aligned_script_segments:
        raise ValueError("来源权威快照缺少已批准且已对齐的脚本片段")
    if not isinstance(fact_assets, list):
        raise ValueError("来源权威快照的事实资产结构无效")
    if not isinstance(current_fact_asset_ids, list):
        raise ValueError("当前任务的只读 fact_asset_ids 结构无效")

    approved_segments: list[dict[str, Any]] = []
    seen_segment_ids: set[str] = set()
    for raw_segment in aligned_script_segments:
        if not isinstance(raw_segment, dict):
            raise ValueError("权威脚本片段必须是对象")
        segment_id = str(raw_segment.get("segment_id") or "").strip()
        approved_text = str(raw_segment.get("approved_text") or "").strip()
        approved = raw_segment.get("approved") is True or str(
            raw_segment.get("approval_status") or ""
        ).strip().lower() in {"approved", "verified"}
        aligned = raw_segment.get("aligned") is True or str(
            raw_segment.get("alignment_status") or ""
        ).strip().lower() in {"aligned", "verified"}
        if (
            not segment_id
            or segment_id in seen_segment_ids
            or not approved_text
            or not approved
            or not aligned
        ):
            raise ValueError("权威脚本片段必须具有唯一稳定 ID、批准文本及批准/对齐状态")
        seen_segment_ids.add(segment_id)
        approved_segments.append(
            {
                "segment_id": segment_id,
                "approved_text": approved_text,
                "approved": True,
                "aligned": True,
                "content_fingerprint": fingerprint,
            }
        )

    allowed_fact_ids = {
        str(item).strip()
        for item in current_fact_asset_ids
        if isinstance(item, str) and item.strip()
    }
    canonical_facts: list[dict[str, Any]] = []
    seen_fact_ids: set[str] = set()
    for raw_asset in fact_assets:
        if not isinstance(raw_asset, dict):
            raise ValueError("权威事实资产必须是对象")
        fact_asset_id = str(raw_asset.get("fact_asset_id") or "").strip()
        raw_refs = raw_asset.get("source_refs")
        source_refs = sorted(
            {
                item.strip()
                for item in (raw_refs or [])
                if isinstance(item, str) and item.strip()
            }
        )
        source_fingerprint = str(
            raw_asset.get("source_fingerprint") or ""
        ).strip()
        version = str(raw_asset.get("version") or "").strip()
        if (
            not fact_asset_id
            or fact_asset_id in seen_fact_ids
            or fact_asset_id not in allowed_fact_ids
            or raw_asset.get("confirmed") is not True
            or not isinstance(raw_refs, list)
            or not source_refs
            or len(source_refs) != len(raw_refs)
            or not source_fingerprint
            or not version
        ):
            raise ValueError("权威事实资产必须绑定只读 ID、非空来源引用、来源指纹及版本")
        seen_fact_ids.add(fact_asset_id)
        canonical_facts.append(
            {
                "fact_asset_id": fact_asset_id,
                "confirmed": True,
                "source_refs": source_refs,
                "source_fingerprint": source_fingerprint,
                "version": version,
                "content_fingerprint": fingerprint,
            }
        )

    return {
        "schema_version": FORM_QA_SOURCE_AUTHORITY_SCHEMA_VERSION,
        "content_fingerprint": fingerprint,
        "approved_script_segments": approved_segments,
        "fact_assets": canonical_facts,
    }


def _validated_form_qa_authority_ref(value: Any, label: str) -> str:
    reference = str(value or "").strip()
    if not _FORM_QA_AUTHORITY_REF_PATTERN.fullmatch(reference):
        raise ValueError(f"{label}只读存储引用无效")
    return reference


def _read_form_qa_authority_record(path: Path, label: str) -> dict[str, Any]:
    if not path.is_file():
        raise ValueError(f"{label}权威只读存储不存在")
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"{label}权威只读存储无法验证") from exc
    if not isinstance(record, dict):
        raise ValueError(f"{label}权威只读存储结构无效")
    stored_digest = str(record.get("record_digest") or "").strip()
    unsigned_record = dict(record)
    unsigned_record.pop("record_digest", None)
    if not stored_digest or stored_digest != _form_qa_digest(unsigned_record):
        raise ValueError(f"{label}权威只读存储摘要无效")
    return record


def _read_form_qa_authoritative_store(
    current: dict[str, Any],
    *,
    content_review_ref: Any,
    fact_asset_refs: Any,
) -> dict[str, Any]:
    job_id = validate_job_id(str(current.get("job_id") or ""))
    review_ref = _validated_form_qa_authority_ref(
        content_review_ref, "冻结稿 content review"
    )
    if not isinstance(fact_asset_refs, list):
        raise ValueError("事实资产只读存储引用结构无效")
    normalized_fact_refs = [
        _validated_form_qa_authority_ref(item, "事实资产")
        for item in fact_asset_refs
    ]
    if len(set(normalized_fact_refs)) != len(normalized_fact_refs):
        raise ValueError("事实资产只读存储引用重复")

    current_fact_ids = sorted(
        {
            str(item).strip()
            for item in (current.get("fact_asset_ids") or [])
            if isinstance(item, str) and item.strip()
        }
    )
    if sorted(normalized_fact_refs) != current_fact_ids:
        raise ValueError("事实资产只读存储引用与当前任务不一致")

    root = status_path(job_id).parent
    review_record = _read_form_qa_authority_record(
        root / "content_review" / f"{review_ref}.json", "冻结稿 content review"
    )
    review_version = str(review_record.get("version") or "").strip()
    review_source_fingerprint = str(
        review_record.get("source_fingerprint") or ""
    ).strip()
    expected_fingerprint = str(
        current.get("content_confirmed_fingerprint")
        or current.get("script_fingerprint")
        or ""
    ).strip()
    approved_script = str(review_record.get("approved_script") or "").strip()
    if (
        review_record.get("content_review_ref") != review_ref
        or not review_version
        or not review_source_fingerprint
        or not expected_fingerprint
        or review_record.get("content_fingerprint") != expected_fingerprint
        or not approved_script
    ):
        raise ValueError("冻结稿 content review 的引用、版本或指纹无效")

    fact_records: list[dict[str, Any]] = []
    for fact_ref in normalized_fact_refs:
        record = _read_form_qa_authority_record(
            root / "fact_assets" / f"{fact_ref}.json", f"事实资产 {fact_ref}"
        )
        if (
            record.get("fact_asset_id") != fact_ref
            or record.get("content_fingerprint") != expected_fingerprint
        ):
            raise ValueError("事实资产只读存储引用、版本或指纹无效")
        fact_records.append(record)

    canonical = _canonical_form_qa_source_authority(
        content_fingerprint=expected_fingerprint,
        aligned_script_segments=review_record.get("aligned_script_segments"),
        fact_assets=fact_records,
        current_fact_asset_ids=current.get("fact_asset_ids"),
    )
    if any(
        str(item.get("approved_text") or "").strip() not in approved_script
        for item in canonical["approved_script_segments"]
    ):
        raise ValueError("权威脚本片段不属于持久化冻结稿")
    return {
        "canonical": canonical,
        "approved_script": approved_script,
        "content_review_ref": review_ref,
        "content_review_version": review_version,
        "content_review_source_fingerprint": review_source_fingerprint,
        "fact_asset_refs": normalized_fact_refs,
    }


def _form_qa_persisted_upstream_sources(
    loaded: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    canonical = loaded["canonical"]
    script_source = {
        "content_review_ref": loaded["content_review_ref"],
        "content_review_version": loaded["content_review_version"],
        "source_fingerprint": loaded["content_review_source_fingerprint"],
        "content_fingerprint": canonical["content_fingerprint"],
        "frozen_script_digest": _form_qa_digest(loaded["approved_script"]),
        "aligned_script_segments": canonical["approved_script_segments"],
    }
    script_source["snapshot_digest"] = _form_qa_digest(script_source)
    fact_source = {
        "content_fingerprint": canonical["content_fingerprint"],
        "fact_asset_refs": list(loaded["fact_asset_refs"]),
        "fact_assets": canonical["fact_assets"],
    }
    fact_source["snapshot_digest"] = _form_qa_digest(fact_source)
    return script_source, fact_source


def _verified_form_qa_upstream_source(
    current: dict[str, Any],
) -> dict[str, Any]:
    fingerprint = str(
        current.get("content_confirmed_fingerprint")
        or current.get("script_fingerprint")
        or ""
    ).strip()
    script_source = current.get("form_qa_aligned_script_source")
    fact_source = current.get("form_qa_fact_asset_source")
    if not fingerprint:
        raise ValueError("当前任务缺少冻结内容指纹")
    if not isinstance(script_source, dict) or not isinstance(fact_source, dict):
        raise ValueError("当前任务缺少服务器持久化的脚本或事实只读来源")
    loaded = _read_form_qa_authoritative_store(
        current,
        content_review_ref=current.get("form_qa_content_review_ref"),
        fact_asset_refs=current.get("form_qa_fact_asset_refs"),
    )
    canonical = loaded["canonical"]
    expected_script_source, expected_fact_source = _form_qa_persisted_upstream_sources(
        loaded
    )
    if (
        str(current.get("approved_script") or "").strip()
        != loaded["approved_script"]
        or script_source != expected_script_source
        or fact_source != expected_fact_source
    ):
        raise ValueError("服务器持久化来源与权威只读存储的版本或指纹不一致")
    return canonical


def persist_form_qa_source_authority(
    job_id: str,
    *,
    content_review_ref: str | None = None,
    fact_asset_refs: list[str] | None = None,
    **untrusted_authority_content: Any,
) -> dict[str, Any]:
    """Build form-QA authority only by re-reading server-owned upstream refs."""

    validate_job_id(job_id)
    if untrusted_authority_content:
        raise ValueError("来源权威入口不接受调用方传入的脚本或事实内容")
    with JOB_LOCK:
        current = load_one_click_job(job_id, include_render=False)
        if current.get("workflow_schema_version") != CURRENT_WORKFLOW_SCHEMA_VERSION:
            raise ValueError("当前任务 schema 不支持来源权威快照")
        loaded = _read_form_qa_authoritative_store(
            current,
            content_review_ref=content_review_ref,
            fact_asset_refs=fact_asset_refs,
        )
        authoritative = loaded["canonical"]
        script_source, fact_source = _form_qa_persisted_upstream_sources(loaded)
        snapshot = _form_qa_json_snapshot(authoritative)
        snapshot["snapshot_digest"] = _form_qa_digest(snapshot)
        existing = current.get("form_qa_source_authority")
        if existing is not None and existing != snapshot:
            raise ValueError("已建立的形式 QA 来源权威不可替换")
        current["approved_script"] = loaded["approved_script"]
        current["form_qa_content_review_ref"] = loaded["content_review_ref"]
        current["form_qa_fact_asset_refs"] = list(loaded["fact_asset_refs"])
        current["form_qa_aligned_script_source"] = script_source
        current["form_qa_fact_asset_source"] = fact_source
        current["form_qa_source_authority"] = snapshot
        _atomic_write_one_click_job(current)
        return _form_qa_json_snapshot(snapshot)


def _authoritative_form_qa_source_snapshot(
    current: dict[str, Any],
) -> dict[str, Any]:
    fingerprint = str(
        current.get("content_confirmed_fingerprint")
        or current.get("script_fingerprint")
        or ""
    ).strip()
    fail_closed = {
        "schema_version": FORM_QA_SOURCE_AUTHORITY_SCHEMA_VERSION,
        "content_fingerprint": fingerprint,
        "approved_script_segments": [],
        "fact_assets": [],
        "snapshot_digest": "",
    }
    raw_snapshot = current.get("form_qa_source_authority")
    if not isinstance(raw_snapshot, dict):
        return fail_closed
    try:
        upstream = _verified_form_qa_upstream_source(current)
        canonical = _canonical_form_qa_source_authority(
            content_fingerprint=str(raw_snapshot.get("content_fingerprint") or ""),
            aligned_script_segments=raw_snapshot.get("approved_script_segments"),
            fact_assets=raw_snapshot.get("fact_assets"),
            current_fact_asset_ids=current.get("fact_asset_ids"),
        )
    except ValueError:
        return fail_closed
    expected_digest = _form_qa_digest(canonical)
    if (
        canonical["content_fingerprint"] != fingerprint
        or raw_snapshot.get("schema_version")
        != FORM_QA_SOURCE_AUTHORITY_SCHEMA_VERSION
        or str(raw_snapshot.get("snapshot_digest") or "") != expected_digest
        or canonical != upstream
    ):
        return fail_closed
    canonical["snapshot_digest"] = expected_digest
    return canonical


def _authoritative_form_qa_source_evidence(
    current: dict[str, Any], source_snapshot: dict[str, Any]
) -> dict[str, Any]:
    snapshot_valid = bool(source_snapshot.get("snapshot_digest"))
    segments = (
        list(source_snapshot.get("approved_script_segments") or [])
        if snapshot_valid
        else []
    )
    facts = list(source_snapshot.get("fact_assets") or []) if snapshot_valid else []
    return {
        "approved_source_segment_ids": sorted(
            str(item.get("segment_id") or "").strip()
            for item in segments
            if isinstance(item, dict) and str(item.get("segment_id") or "").strip()
        ),
        "approved_fact_source_refs": sorted(
            {
                str(ref).strip()
                for item in facts
                if isinstance(item, dict) and isinstance(item.get("source_refs"), list)
                for ref in item["source_refs"]
                if isinstance(ref, str) and ref.strip()
            }
        ),
        "required_fact_asset_ids": sorted(
            {
                str(item).strip()
                for item in (current.get("fact_asset_ids") or [])
                if isinstance(item, str) and item.strip()
            }
        ),
        "fact_assets": facts,
    }


def _qa_dict_list(
    payload: dict[str, Any], field: str
) -> tuple[list[dict[str, Any]], bool]:
    raw = payload.get(field)
    if not isinstance(raw, list) or any(not isinstance(item, dict) for item in raw):
        return [], False
    return [dict(item) for item in raw], True


def _persisted_authorization_ref_ids(payload: dict[str, Any]) -> set[str]:
    raw_refs = payload.get("authorization_refs")
    if not isinstance(raw_refs, list):
        return set()
    return {
        str(
            item.get("authorization_ref")
            if isinstance(item, dict)
            else item
            or ""
        ).strip()
        for item in raw_refs
        if str(
            item.get("authorization_ref")
            if isinstance(item, dict)
            else item
            or ""
        ).strip()
    }


def _persisted_authorization_records(payload: dict[str, Any]) -> list[dict[str, Any]]:
    allowed_refs = _persisted_authorization_ref_ids(payload)
    candidates: list[dict[str, Any]] = []
    raw_assets = payload.get("available_assets")
    if isinstance(raw_assets, list):
        candidates.extend(dict(item) for item in raw_assets if isinstance(item, dict))
    raw_refs = payload.get("authorization_refs")
    if isinstance(raw_refs, list):
        candidates.extend(dict(item) for item in raw_refs if isinstance(item, dict))
    records: dict[str, dict[str, Any]] = {}
    for candidate in candidates:
        nested = candidate.get("authorization")
        record = dict(nested) if isinstance(nested, dict) else dict(candidate)
        authorization_ref = str(record.get("authorization_ref") or "").strip()
        if not authorization_ref or authorization_ref not in allowed_refs:
            continue
        records[authorization_ref] = {
            "authorization_ref": authorization_ref,
            "authorization_type": str(record.get("authorization_type") or "").strip(),
            "subject_id": str(record.get("subject_id") or "").strip(),
            "scope": str(record.get("scope") or "").strip(),
            "valid": record.get("valid") is True,
        }
    return [records[key] for key in sorted(records)]


def _director_media_bindings(plan: dict[str, Any]) -> Any:
    bindings = plan.get("media_bindings")
    if not isinstance(bindings, list):
        return bindings
    return _form_qa_json_snapshot(bindings)


def _media_binding_authorization_requirement(
    binding: dict[str, Any],
) -> dict[str, str] | None:
    if binding.get("source_type") != "real":
        return None
    usage_role = str(binding.get("usage_role") or "").strip()
    if usage_role == "presenter":
        authorization_type = "portrait"
        subject_id = str(binding.get("subject_id") or "").strip()
    elif usage_role in {"process", "real_evidence"}:
        authorization_type = "source_media"
        subject_id = str(binding.get("asset_id") or "").strip()
    else:
        return None
    return {
        "authorization_type": authorization_type,
        "subject_id": subject_id,
        "scope": "single_video",
    }


def _authoritative_authorization_requirements(
    payload: dict[str, Any],
    plan: dict[str, Any],
    selection: dict[str, str],
    records: list[dict[str, Any]],
    persisted_context: dict[str, Any],
) -> list[dict[str, str]]:
    requirements: dict[tuple[str, str, str], dict[str, str]] = {}

    def require(authorization_type: str, subject_id: str, scope: str) -> None:
        key = (
            str(authorization_type or "").strip(),
            str(subject_id or "").strip(),
            str(scope or "").strip(),
        )
        requirements[key] = {
            "authorization_type": key[0],
            "subject_id": key[1],
            "scope": key[2],
        }

    media_bindings = _director_media_bindings(plan)
    for binding in media_bindings if isinstance(media_bindings, list) else []:
        if not isinstance(binding, dict):
            continue
        requirement = _media_binding_authorization_requirement(binding)
        if requirement is not None:
            require(
                requirement["authorization_type"],
                requirement["subject_id"],
                requirement["scope"],
            )

    mode = selection["presentation_mode"]
    if mode in {"human", "hybrid"}:
        human_subject = str(
            payload.get("human_presenter_subject")
            or persisted_context.get("human_presenter_subject")
            or plan.get("human_presenter_subject")
            or ""
        ).strip()
        require("portrait", human_subject, "single_video")
    if mode in {"digital_human", "hybrid"}:
        digital_subject = str(payload.get("digital_human_subject") or "").strip()
        require("portrait", digital_subject, "digital_human")
        require("voice", digital_subject, "digital_human")
    return [requirements[key] for key in sorted(requirements)]


def _persisted_paid_call_confirmation_ledger(
    payload: dict[str, Any], persisted_context: dict[str, Any]
) -> list[dict[str, Any]]:
    candidates: list[Any] = []
    for field in ("paid_call_confirmation_ledger", "paid_call_ledger"):
        raw = payload.get(field)
        if isinstance(raw, list):
            candidates.extend(raw)
    audit = persisted_context.get("audit_evidence")
    if isinstance(audit, dict) and isinstance(audit.get("paid_call_ledger"), list):
        candidates.extend(audit["paid_call_ledger"])
    return [dict(item) for item in candidates if isinstance(item, dict)]


def _current_paid_confirmation_scope(payload: dict[str, Any]) -> dict[str, str]:
    target_selection = payload.get("form_rerender_target_selection")
    return {
        "analysis_id": str(payload.get("form_rerender_analysis_id") or "").strip(),
        "analysis_digest": str(
            payload.get("form_rerender_analysis_digest") or ""
        ).strip(),
        "selection_digest": (
            _form_qa_digest(target_selection)
            if isinstance(target_selection, dict)
            else ""
        ),
    }


def _provider_outbox_snapshot(payload: dict[str, Any]) -> list[dict[str, Any]]:
    job_id = str(payload.get("job_id") or "").strip()
    analysis_id = str(payload.get("form_rerender_analysis_id") or "").strip()
    if not job_id or not analysis_id:
        return []
    expected_scope = _current_paid_confirmation_scope(payload)
    root = ONE_CLICK_DIR / job_id / "incremental_paid_outbox" / analysis_id
    if not root.is_dir():
        return []
    entries: list[dict[str, Any]] = []
    for path in sorted(root.glob("*.json")):
        errors: list[str] = []
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            entry = {}
            errors.append("invalid_json")
        if not isinstance(entry, dict):
            entry = {}
            errors.append("entry_not_object")
        if any(not value for value in expected_scope.values()):
            errors.append("current_analysis_scope_incomplete")
        if entry.get("analysis_id") != analysis_id:
            errors.append("analysis_id_mismatch")
        raw_scope = entry.get("analysis_scope")
        if not isinstance(raw_scope, dict):
            errors.append("analysis_scope_missing")
        elif any(raw_scope.get(key) != value for key, value in expected_scope.items()):
            errors.append("analysis_scope_mismatch")
        call = entry.get("call")
        if not isinstance(call, dict):
            errors.append("call_missing")
        elif not str(call.get("call_id") or "").strip():
            errors.append("canonical_call_id_missing")
        entries.append(
            {
                "path": path.name,
                "entry": entry,
                "analysis_scope": expected_scope,
                "malformed_authority": bool(errors),
                "authority_errors": sorted(set(errors)),
            }
        )
    return entries


_PAID_AUTHORITY_ID_FIELDS = {
    "call_id",
    "provider_idempotency_key",
    "provider_receipt_id",
    "provider_submission_id",
    "provider_id",
    "video_id",
    "task_id",
    "provider_video_id",
    "provider_task_id",
}


def _paid_authority_aliases(value: Any) -> set[str]:
    aliases: set[str] = set()

    def collect(item: Any, *, lineage: bool = False) -> None:
        if isinstance(item, dict):
            for key, raw in item.items():
                if key in _PAID_AUTHORITY_ID_FIELDS:
                    if isinstance(raw, str) and raw.strip():
                        aliases.add(raw.strip())
                    elif isinstance(raw, list):
                        collect(raw, lineage=True)
                elif key in {"aliases", "lineage"}:
                    collect(raw, lineage=True)
        elif isinstance(item, list):
            for raw in item:
                collect(raw, lineage=lineage)
        elif lineage and isinstance(item, str) and item.strip():
            aliases.add(item.strip())

    collect(value)
    return aliases


def _resolve_current_paid_confirmation(
    confirmations: list[dict[str, Any]],
    aliases: set[str],
    expected_scope: dict[str, str],
) -> dict[str, Any] | None:
    if any(not value for value in expected_scope.values()):
        return None
    scoped: list[tuple[dict[str, Any], datetime]] = []
    seen: set[str] = set()
    for item in confirmations:
        if not aliases.intersection(_paid_authority_aliases(item)):
            continue
        if any(item.get(key) != value for key, value in expected_scope.items()):
            continue
        revision = item.get("revision")
        confirmed_at = str(item.get("confirmed_at") or "").strip()
        if (
            not isinstance(revision, int)
            or isinstance(revision, bool)
            or revision < 1
            or not confirmed_at
            or not isinstance(item.get("user_confirmed"), bool)
        ):
            return None
        try:
            parsed_confirmed_at = datetime.fromisoformat(
                confirmed_at.replace("Z", "+00:00")
            )
            if (
                parsed_confirmed_at.tzinfo is None
                or parsed_confirmed_at.utcoffset() is None
            ):
                return None
            confirmed_at_utc = parsed_confirmed_at.astimezone(timezone.utc)
        except (TypeError, ValueError, OverflowError):
            return None
        digest = _form_qa_digest(item)
        if digest not in seen:
            seen.add(digest)
            scoped.append((item, confirmed_at_utc))
    if not scoped:
        return None
    highest_revision = max(int(item["revision"]) for item, _ in scoped)
    latest_revision = [
        (item, confirmed_at_utc)
        for item, confirmed_at_utc in scoped
        if int(item["revision"]) == highest_revision
    ]
    latest_timestamp = max(confirmed_at_utc for _, confirmed_at_utc in latest_revision)
    decisive = [
        item
        for item, confirmed_at_utc in latest_revision
        if confirmed_at_utc == latest_timestamp
    ]
    if len(decisive) != 1:
        return None
    decision = decisive[0]
    if (
        decision.get("user_confirmed") is not True
        or str(decision.get("state") or "").strip()
        in {"revoked", "denied", "cancelled"}
    ):
        return None
    return decision


def _authoritative_paid_qa_evidence(
    payload: dict[str, Any], persisted_context: dict[str, Any]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    records: list[dict[str, Any]] = []

    def add_call(
        call_id: str,
        call_type: str,
        state: str,
        *,
        aliases: set[str] | None = None,
        source_priority: int = 10,
        malformed_authority: bool = False,
        authority_errors: list[str] | None = None,
    ) -> None:
        normalized_id = str(call_id or "").strip()
        if not normalized_id:
            return
        normalized_state = str(state or "").strip()
        if normalized_state in {"submitted_download_pending", "provider_submitted_download_pending"}:
            normalized_state = "submitted"
        if normalized_state not in {"submitted", "completed", "not_required"}:
            normalized_state = "pending"
        normalized_aliases = set(aliases or set())
        normalized_aliases.add(normalized_id)
        records.append({
            "call_id": normalized_id,
            "type": str(call_type or "unknown_paid_call").strip(),
            "state": normalized_state,
            "aliases": normalized_aliases,
            "source_priority": source_priority,
            "malformed_authority": malformed_authority,
            "authority_errors": list(authority_errors or []),
        })

    def add_malformed(wrapper: dict[str, Any]) -> None:
        path = str(wrapper.get("path") or "unknown")
        digest = hashlib.sha256(path.encode("utf-8")).hexdigest()[:16]
        add_call(
            f"malformed-authority:{digest}",
            "malformed_paid_authority",
            "pending",
            source_priority=0,
            malformed_authority=True,
            authority_errors=[
                str(item)
                for item in wrapper.get("authority_errors") or ["malformed_authority"]
            ],
        )

    raw_incremental = payload.get("incremental_paid_calls")
    if isinstance(raw_incremental, list):
        for call in raw_incremental:
            if isinstance(call, dict):
                add_call(
                    str(call.get("call_id") or ""),
                    str(call.get("type") or ""),
                    str(call.get("state") or "pending"),
                    aliases=_paid_authority_aliases(call),
                    source_priority=2,
                )
    for wrapper in _provider_outbox_snapshot(payload):
        if wrapper.get("malformed_authority") is True:
            add_malformed(wrapper)
            continue
        entry = wrapper.get("entry")
        if not isinstance(entry, dict):
            add_malformed({**wrapper, "authority_errors": ["entry_not_object"]})
            continue
        call = entry.get("call")
        if not isinstance(call, dict):
            add_malformed({**wrapper, "authority_errors": ["call_missing"]})
            continue
        receipt = entry.get("receipt")
        add_call(
            str(call.get("call_id") or ""),
            str(call.get("type") or ""),
            str(entry.get("state") or "pending"),
            aliases=_paid_authority_aliases(call)
            | _paid_authority_aliases(receipt),
            source_priority=0,
        )

    submission = payload.get("provider_submission")
    submission_data = dict(submission) if isinstance(submission, dict) else {}
    provider = str(submission_data.get("provider") or "heygen").strip()
    submission_id = str(payload.get("provider_submission_id") or "").strip()
    submission_aliases = _paid_authority_aliases(submission_data)
    if submission_id:
        submission_aliases.add(submission_id)
    if submission_aliases:
        canonical_provider_id = submission_id or sorted(submission_aliases)[0]
        add_call(
            f"provider:{provider}:{canonical_provider_id}",
            "digital_human_render",
            str(submission_data.get("state") or "submitted"),
            aliases=submission_aliases,
            source_priority=3,
        )
    binding = payload.get("digital_human_binding")
    binding_data = dict(binding) if isinstance(binding, dict) else {}
    binding_provider = str(binding_data.get("provider") or provider or "heygen").strip()
    binding_aliases = _paid_authority_aliases(binding_data)
    if binding_aliases:
        add_call(
            f"provider:{binding_provider}:{sorted(binding_aliases)[0]}",
            "digital_human_render",
            "completed",
            aliases=binding_aliases,
            source_priority=4,
        )

    groups: list[dict[str, Any]] = []
    for record in records:
        matching = [
            group
            for group in groups
            if group["aliases"].intersection(record["aliases"])
        ]
        if not matching:
            groups.append(
                {
                    "records": [record],
                    "aliases": set(record["aliases"]),
                }
            )
            continue
        primary = matching[0]
        primary["records"].append(record)
        primary["aliases"].update(record["aliases"])
        for duplicate in matching[1:]:
            primary["records"].extend(duplicate["records"])
            primary["aliases"].update(duplicate["aliases"])
            groups.remove(duplicate)

    # A newly merged group may bridge two earlier groups; close the transitive lineage.
    merged = True
    while merged:
        merged = False
        for index, group in enumerate(groups):
            for other in groups[index + 1 :]:
                if group["aliases"].intersection(other["aliases"]):
                    group["records"].extend(other["records"])
                    group["aliases"].update(other["aliases"])
                    groups.remove(other)
                    merged = True
                    break
            if merged:
                break

    confirmations = _persisted_paid_call_confirmation_ledger(
        payload, persisted_context
    )
    confirmation_scope = _current_paid_confirmation_scope(payload)

    paid_calls: list[dict[str, Any]] = []
    ledger: list[dict[str, Any]] = []
    canonical_groups: list[tuple[str, dict[str, Any]]] = []
    for group in groups:
        group_records = list(group["records"])
        canonical = min(
            group_records,
            key=lambda item: (int(item["source_priority"]), str(item["call_id"])),
        )
        canonical_groups.append((str(canonical["call_id"]), group))

    for call_id, group in sorted(canonical_groups, key=lambda item: item[0]):
        group_records = list(group["records"])
        aliases = set(group["aliases"])
        confirmation = _resolve_current_paid_confirmation(
            confirmations, aliases, confirmation_scope
        )
        user_confirmed = bool(
            confirmation is not None and confirmation.get("user_confirmed") is True
        )
        authoritative_records = [
            item for item in group_records if int(item["source_priority"]) == 0
        ]
        state_records = authoritative_records or group_records
        states = {str(item["state"]) for item in state_records}
        if "pending" in states:
            state = "pending"
        elif "completed" in states:
            state = "completed"
        elif "submitted" in states:
            state = "submitted"
        else:
            state = "not_required"
        malformed = any(item["malformed_authority"] for item in group_records)
        authority_errors = sorted(
            {
                str(error)
                for item in group_records
                for error in item["authority_errors"]
            }
        )
        call_type = min(
            group_records,
            key=lambda item: (int(item["source_priority"]), str(item["type"])),
        )["type"]
        paid_calls.append(
            {
                "call_id": call_id,
                "type": call_type,
                "confirmed": bool(user_confirmed and not malformed),
                "state": state,
                "provider_id": (
                    str(confirmation.get("provider_submission_id") or "").strip()
                    if confirmation is not None
                    else ""
                ),
                "aliases": sorted(aliases - {call_id}),
                "malformed_authority": malformed,
                "authority_errors": authority_errors,
            }
        )
        ledger.append(
            {
                "call_id": call_id,
                "user_confirmed": bool(user_confirmed and not malformed),
                "state": state,
            }
        )
    return paid_calls, ledger


def _confirmed_selection_snapshot(
    selection: dict[str, Any],
    style_selection: dict[str, Any] | None = None,
) -> dict[str, str]:
    style = dict(style_selection or {})
    result = {
        "form_id": str(selection.get("form_id") or "").strip(),
        "form_type": str(selection.get("form_type") or "").strip(),
        "form_version": str(selection.get("form_version") or "").strip(),
        "presentation_mode": str(selection.get("presentation_mode") or "").strip(),
        "selection_id": str(selection.get("selection_id") or "").strip(),
        "idempotency_key": str(selection.get("idempotency_key") or "").strip(),
        "style_id": str(style.get("style_id") or selection.get("style_id") or "").strip(),
        "style_version": str(
            style.get("style_version") or selection.get("style_version") or ""
        ).strip(),
    }
    if (
        not result["form_id"]
        or result["form_type"] not in _FORM_QA_PROFILE_BY_TYPE
        or not result["form_version"]
        or result["presentation_mode"] not in {"human", "digital_human", "hybrid"}
    ):
        raise ValueError("当前已确认的视频表现形式选择结构无效")
    return result


def _form_qa_profile(
    director_plan: dict[str, Any],
    selection: dict[str, Any],
) -> str:
    profile = _FORM_QA_PROFILE_BY_TYPE.get(str(selection.get("form_type") or ""), "")
    if not profile:
        raise ValueError("当前选择缺少受支持的 QA Profile")
    declared = str(director_plan.get("qa_profile") or "").strip()
    if declared and declared != profile:
        raise ValueError("导演计划 QA Profile 与当前已确认形式选择不一致")
    return profile


def _form_qa_evidence_generation_ids(
    director_plan: dict[str, Any],
    render_artifacts: dict[str, Any],
    context: dict[str, Any],
    generation_id: str | None,
) -> set[str]:
    values = {
        str(value).strip()
        for value in (
            generation_id,
            director_plan.get("generation_id"),
            render_artifacts.get("generation_id"),
            context.get("generation_id"),
        )
        if isinstance(value, str) and value.strip()
    }
    return values


def _form_qa_authority_binding(
    *,
    state_store: FormStateStore | None,
    job_id: str | None,
    generation_ids: set[str],
) -> tuple[bool, str, str]:
    requested = state_store is not None or job_id is not None or bool(generation_ids)
    if not requested:
        return True, "", ""
    if state_store is None or not isinstance(job_id, str) or not job_id.strip():
        return False, "", "authority store, job, or evidence generation is missing"
    try:
        current = state_store.current_authority_generation(job_id.strip())
    except KeyError:
        return False, "", "job has no current authority generation"
    if len(generation_ids) != 1:
        return False, current.generation_id, "evidence generation binding is incomplete"
    evidence_generation_id = next(iter(generation_ids))
    if evidence_generation_id != current.generation_id:
        return False, current.generation_id, "evidence belongs to an old authority generation"
    return True, current.generation_id, ""


def run_form_qa(
    director_plan: dict,
    render_artifacts: dict,
    context: dict,
    *,
    state_store: FormStateStore | None = None,
    job_id: str | None = None,
    generation_id: str | None = None,
) -> FormQAReport:
    plan = dict(director_plan or {})
    artifacts = dict(render_artifacts or {})
    qa_context = dict(context or {})
    evidence_generation_ids = _form_qa_evidence_generation_ids(
        plan, artifacts, qa_context, generation_id
    )
    authority_current, _current_generation_id, authority_detail = (
        _form_qa_authority_binding(
            state_store=state_store,
            job_id=job_id,
            generation_ids=evidence_generation_ids,
        )
    )
    raw_selection = qa_context.get("confirmed_form_selection")
    if not isinstance(raw_selection, dict):
        raise ValueError("形式 QA 缺少当前已确认的 FormSelection")
    selection = _confirmed_selection_snapshot(dict(raw_selection))
    profile = _form_qa_profile(plan, selection)
    checks: list[dict[str, object]] = []
    blocking: list[str] = []

    def add(code: str, passed: bool, detail: str, scope: str = "common") -> None:
        checks.append(
            {
                "code": code,
                "passed": passed,
                "blocking": True,
                "detail": detail,
                "scope": scope,
                "profile": profile,
            }
        )
        if not passed and code not in blocking:
            blocking.append(code)

    identity_ok = all(
        str(plan.get(key) or "").strip() == selection[key]
        for key in ("form_id", "form_type", "form_version", "presentation_mode")
    )
    if selection["style_id"]:
        identity_ok = identity_ok and (
            str(plan.get("style_id") or "").strip() == selection["style_id"]
        )
    if selection["style_version"]:
        identity_ok = identity_ok and (
            str(plan.get("style_version") or "").strip()
            == selection["style_version"]
        )
    add("silent_form_change", identity_ok, "导演计划与当前确认选择一致")

    raw_audit = qa_context.get("audit_evidence")
    audit = dict(raw_audit) if isinstance(raw_audit, dict) else {}
    schema_ok = audit.get("schema_version") == FORM_QA_AUDIT_SCHEMA_VERSION

    shots = plan.get("shots")
    approved_segment_raw = audit.get("approved_source_segment_ids")
    approved_segment_ids = {
        item.strip()
        for item in (approved_segment_raw or [])
        if isinstance(item, str) and item.strip()
    }
    shots_ok = (
        isinstance(shots, list)
        and bool(shots)
        and bool(approved_segment_ids)
        and all(
        isinstance(shot, dict)
        and isinstance(shot.get("source_segment_ids"), list)
        and bool(shot.get("source_segment_ids"))
        and all(
            isinstance(item, str) and bool(item.strip())
            for item in shot.get("source_segment_ids", [])
        )
        and set(shot.get("source_segment_ids") or []).issubset(approved_segment_ids)
        and isinstance(shot.get("fact_asset_ids"), list)
        for shot in (shots or [])
        )
    )
    required_raw = audit.get("required_fact_asset_ids")
    required_ok = isinstance(required_raw, list) and all(
        isinstance(item, str) and bool(item.strip()) for item in (required_raw or [])
    )
    required_fact_ids = {
        str(item).strip()
        for item in (required_raw or [])
        if isinstance(item, str) and item.strip()
    }
    if isinstance(shots, list):
        for shot in shots:
            if isinstance(shot, dict) and isinstance(shot.get("fact_asset_ids"), list):
                required_fact_ids.update(
                    str(item).strip()
                    for item in shot["fact_asset_ids"]
                    if isinstance(item, str) and item.strip()
                )
    facts, facts_ok = _qa_dict_list(audit, "fact_assets")
    approved_source_raw = audit.get("approved_fact_source_refs")
    approved_source_refs = {
        item.strip()
        for item in (approved_source_raw or [])
        if isinstance(item, str) and item.strip()
    }
    current_fact_ids = qa_context.get("_current_fact_asset_ids")
    no_fact_requirements = bool(
        isinstance(required_raw, list)
        and not required_fact_ids
        and isinstance(current_fact_ids, list)
        and not current_fact_ids
    )
    facts_ok = facts_ok and (
        (
            no_fact_requirements
            and not facts
            and isinstance(approved_source_raw, list)
            and not approved_source_refs
        )
        or (
            not no_fact_requirements
            and bool(approved_source_refs)
            and all(
                bool(str(item.get("fact_asset_id") or "").strip())
                and item.get("confirmed") is True
                and isinstance(item.get("source_refs"), list)
                and bool(item.get("source_refs"))
                and all(
                    isinstance(ref, str) and bool(ref.strip())
                    for ref in item.get("source_refs", [])
                )
                and set(item.get("source_refs") or []).issubset(
                    approved_source_refs
                )
                for item in facts
            )
        )
    )
    confirmed_fact_ids = {
        str(item.get("fact_asset_id") or "").strip() for item in facts
    }
    current_facts_ok = current_fact_ids is None or (
        isinstance(current_fact_ids, list)
        and required_fact_ids.issubset(
            {str(item).strip() for item in current_fact_ids if isinstance(item, str)}
        )
    )
    add(
        "unconfirmed_fact",
        bool(
            schema_ok
            and shots_ok
            and required_ok
            and facts_ok
            and required_fact_ids.issubset(confirmed_fact_ids)
            and current_facts_ok
        ),
        "事实镜头均绑定已确认事实资产和来源",
    )

    requirements, requirements_ok = _qa_dict_list(audit, "required_authorizations")
    records, records_ok = _qa_dict_list(audit, "authorization_records")
    requirements_ok = requirements_ok and all(
        all(
            bool(str(item.get(key) or "").strip())
            for key in ("authorization_type", "subject_id", "scope")
        )
        for item in requirements
    )
    records_ok = records_ok and all(
        all(
            bool(str(item.get(key) or "").strip())
            for key in (
                "authorization_ref",
                "authorization_type",
                "subject_id",
                "scope",
            )
        )
        and item.get("valid") is True
        for item in records
    )
    valid_refs = {
        str(item.get("authorization_ref") or "").strip()
        for item in records
        if item.get("valid") is True
    }
    current_refs = qa_context.get("_current_authorization_refs")
    current_refs_ok = current_refs is None or (
        isinstance(current_refs, list)
        and valid_refs.issubset(
            {str(item).strip() for item in current_refs if isinstance(item, str)}
        )
    )

    def requirement_met(requirement: dict[str, Any]) -> bool:
        return any(
            record.get("valid") is True
            and all(
                str(record.get(key) or "").strip()
                == str(requirement.get(key) or "").strip()
                for key in ("authorization_type", "subject_id", "scope")
            )
            for record in records
        )

    bindings, bindings_ok = _qa_dict_list(audit, "media_bindings")
    bindings_ok = bindings_ok and all(
        bool(str(item.get("asset_id") or "").strip())
        and item.get("source_type") in {"real", "ai"}
        and item.get("usage_role")
        in {"real_evidence", "illustration", "presenter", "process", "background"}
        and isinstance(item.get("authorization_refs"), list)
        and all(
            isinstance(ref, str) and bool(ref.strip())
            for ref in item.get("authorization_refs", [])
        )
        for item in bindings
    )
    records_by_ref = {
        str(record.get("authorization_ref") or "").strip(): record
        for record in records
    }

    def binding_authorization_matches(item: dict[str, Any]) -> bool:
        requirement = _media_binding_authorization_requirement(item)
        if requirement is None:
            return True
        refs = item.get("authorization_refs")
        if not isinstance(refs, list) or not refs:
            return False
        return all(
            isinstance(ref, str)
            and ref.strip() in records_by_ref
            and records_by_ref[ref.strip()].get("valid") is True
            and all(
                str(records_by_ref[ref.strip()].get(key) or "").strip()
                == requirement[key]
                for key in ("authorization_type", "subject_id", "scope")
            )
            for ref in refs
        )

    binding_rights_ok = bindings_ok and all(
        binding_authorization_matches(item)
        for item in bindings
    )
    add(
        "authorization_missing",
        bool(
            schema_ok
            and requirements_ok
            and records_ok
            and current_refs_ok
            and all(requirement_met(item) for item in requirements)
            and binding_rights_ok
        ),
        "授权类型、主体、范围和素材绑定完整",
    )

    evidence, evidence_ok = _qa_dict_list(artifacts, "evidence_assets")
    evidence_ok = evidence_ok and all(
        bool(str(item.get("asset_id") or "").strip())
        and isinstance(item.get("generated_by_ai"), bool)
        and isinstance(item.get("used_as_real_evidence"), bool)
        for item in evidence
    )
    evidence_bindings = [
        item for item in bindings if item.get("usage_role") == "real_evidence"
    ]
    evidence_binding_ids = {
        str(item.get("asset_id") or "").strip() for item in evidence_bindings
    }
    evidence_by_id = {
        str(item.get("asset_id") or "").strip(): item for item in evidence
    }
    artifact_evidence_claims_safe = evidence_ok and all(
        item.get("generated_by_ai") is False
        for item in evidence
        if item.get("used_as_real_evidence") is True
    )
    evidence_bindings_ok = artifact_evidence_claims_safe and (
        not evidence_binding_ids
        or (
            all(item.get("source_type") == "real" for item in evidence_bindings)
            and all(
                asset_id in evidence_by_id
                and evidence_by_id[asset_id].get("generated_by_ai") is False
                and evidence_by_id[asset_id].get("used_as_real_evidence") is True
                for asset_id in evidence_binding_ids
            )
        )
    )
    add(
        "ai_used_as_real_evidence",
        bool(
            schema_ok
            and bindings_ok
            and evidence_bindings_ok
        ),
        "AI 素材未进入真实证据槽位且来源元数据完整",
    )

    subject = str(qa_context.get("digital_human_subject") or "").strip()
    digital_rights_ok = True
    if selection["presentation_mode"] in {"digital_human", "hybrid"}:
        digital_rights_ok = bool(subject) and all(
            any(
                record.get("valid") is True
                and record.get("authorization_type") == authorization_type
                and str(record.get("subject_id") or "").strip() == subject
                and str(record.get("scope") or "").strip() == "digital_human"
                for record in records
            )
            for authorization_type in ("portrait", "voice")
        )
    add(
        "digital_human_authorization_missing",
        bool(schema_ok and records_ok and digital_rights_ok),
        "数字人主体的肖像与声音授权完整",
    )

    subtitle = audit.get("subtitle_alignment")
    add(
        "subtitle_alignment_unconfirmed",
        bool(
            schema_ok
            and isinstance(subtitle, dict)
            and subtitle.get("confirmed") is True
            and bool(str(qa_context.get("content_fingerprint") or "").strip())
            and str(subtitle.get("content_fingerprint") or "").strip()
            == str(qa_context.get("content_fingerprint") or "").strip()
        ),
        "字幕对齐证据与当前冻结内容一致",
    )

    paid_calls, paid_ok = _qa_dict_list(artifacts, "paid_calls")
    ledger, ledger_ok = _qa_dict_list(audit, "paid_call_ledger")
    paid_ok = paid_ok and all(
        bool(str(item.get("call_id") or "").strip())
        and bool(str(item.get("type") or "").strip())
        and isinstance(item.get("confirmed"), bool)
        for item in paid_calls
    )
    ledger_ok = ledger_ok and all(
        bool(str(item.get("call_id") or "").strip())
        and isinstance(item.get("user_confirmed"), bool)
        and str(item.get("state") or "")
        in {"submitted", "completed", "not_required"}
        for item in ledger
    )
    paid_ids = {str(item.get("call_id") or "") for item in paid_calls}
    ledger_by_id = {str(item.get("call_id") or ""): item for item in ledger}
    add(
        "unconfirmed_paid_call",
        bool(
            schema_ok
            and paid_ok
            and ledger_ok
            and paid_ids == set(ledger_by_id)
            and all(item.get("confirmed") is True for item in paid_calls)
            and all(item.get("user_confirmed") is True for item in ledger)
        ),
        "付费账本完整覆盖实际调用且均获用户确认",
    )

    raw_profile = audit.get("profile_evidence")
    profile_evidence = dict(raw_profile) if isinstance(raw_profile, dict) else {}
    profile_schema_ok = (
        profile_evidence.get("schema_version")
        == FORM_QA_PROFILE_EVIDENCE_SCHEMA_VERSION
    )
    for code, field, safe_value in _FORM_QA_PROFILE_CHECKS[profile]:
        add(
            code,
            bool(
                schema_ok
                and profile_schema_ok
                and profile_evidence.get(field) is safe_value
            ),
            f"{profile} 专项证据：{field}",
            "profile",
        )

    if not authority_current:
        add(
            "stale_authority_binding",
            False,
            authority_detail or "形式 QA 证据未绑定当前权威代次",
            "authority",
        )

    report: FormQAReport = {
        "form_id": selection["form_id"],
        "form_version": selection["form_version"],
        "passed": not blocking,
        "checks": checks,
        "blocking_issues": blocking,
        "warnings": [],
    }
    if not authority_current:
        report["publish_allowed"] = False  # type: ignore[typeddict-unknown-key]
    return report


def build_review_package(
    job_id: str,
    director_plan: dict,
    render_artifacts: dict,
    context: dict,
    *,
    state_store: FormStateStore | None = None,
    generation_id: str | None = None,
) -> dict[str, Any]:
    """Build a fail-closed review package bound to current SQLite authority."""

    store = state_store or _form_state_store(job_id)
    plan_snapshot = _form_qa_json_snapshot(dict(director_plan or {}))
    artifact_snapshot = _form_qa_json_snapshot(dict(render_artifacts or {}))
    context_snapshot = _form_qa_json_snapshot(dict(context or {}))
    generation_ids = _form_qa_evidence_generation_ids(
        plan_snapshot, artifact_snapshot, context_snapshot, generation_id
    )
    authority_current, current_generation_id, _detail = _form_qa_authority_binding(
        state_store=store,
        job_id=job_id,
        generation_ids=generation_ids,
    )
    report = run_form_qa(
        plan_snapshot,
        artifact_snapshot,
        context_snapshot,
        state_store=store,
        job_id=job_id,
        generation_id=generation_id,
    )
    evidence_generation_id = next(iter(generation_ids)) if len(generation_ids) == 1 else ""
    package: dict[str, Any] = {
        "version": FORM_REVIEW_PACKAGE_VERSION,
        "job_id": job_id,
        "binding": {
            "generation_id": evidence_generation_id,
            "current_generation_id": current_generation_id,
        },
        "director_plan": plan_snapshot,
        "render_artifacts": artifact_snapshot,
        "context_snapshot": context_snapshot,
        "form_qa": report,
        "manual_review_required": True,
        "publish_allowed": False,
    }
    if not authority_current:
        package["blocking_issues"] = ["stale_authority_binding"]
    return package


def _job_form_qa_state_snapshot(payload: dict[str, Any]) -> dict[str, Any]:
    return _form_qa_json_snapshot(
        {
            "workflow_schema_version": payload.get("workflow_schema_version"),
            "content_confirmed_fingerprint": payload.get("content_confirmed_fingerprint"),
            "script_fingerprint": payload.get("script_fingerprint"),
            "content_revision": payload.get("content_revision"),
            "form_selection": payload.get("form_selection"),
            "style_selection": payload.get("style_selection"),
            "digital_human_subject": payload.get("digital_human_subject"),
            "human_presenter_subject": payload.get("human_presenter_subject"),
            "form_qa_context": payload.get("form_qa_context"),
            "form_qa_source_authority": payload.get("form_qa_source_authority"),
            "form_qa_aligned_script_source": payload.get(
                "form_qa_aligned_script_source"
            ),
            "form_qa_fact_asset_source": payload.get(
                "form_qa_fact_asset_source"
            ),
            "fact_asset_ids": payload.get("fact_asset_ids"),
            "authorization_refs": payload.get("authorization_refs"),
            "available_assets": payload.get("available_assets"),
            "generated_assets": payload.get("generated_assets"),
            "evidence_assets": payload.get("evidence_assets"),
            "incremental_paid_calls": payload.get("incremental_paid_calls"),
            "provider_submission_id": payload.get("provider_submission_id"),
            "provider_submission": payload.get("provider_submission"),
            "digital_human_binding": payload.get("digital_human_binding"),
            "provider_outbox": _provider_outbox_snapshot(payload),
            "speech_verification": payload.get("speech_verification"),
            "result": payload.get("result"),
        }
    )


def _review_package_digest(package: dict[str, Any]) -> str:
    return _form_qa_digest(
        {
            key: package.get(key)
            for key in (
                "version",
                "job_id",
                "binding",
                "qa_profile",
                "director_plan",
                "render_artifacts",
                "context_snapshot",
                "form_qa",
                "manual_review_required",
                "publish_allowed",
            )
        }
    )


def _form_qa_run_dir(job_id: str, qa_run_id: str) -> Path:
    match = re.fullmatch(r"sha256:([0-9a-f]{64})", str(qa_run_id or ""))
    if not match:
        raise ValueError("形式 QA run digest 无效")
    return ONE_CLICK_DIR / validate_job_id(job_id) / "form_qa_runs" / match.group(1)


def _default_fail_closed_audit_evidence(
    current: dict[str, Any], render_artifacts: dict[str, Any]
) -> dict[str, Any]:
    content_fingerprint = str(
        current.get("content_confirmed_fingerprint")
        or current.get("script_fingerprint")
        or ""
    )
    paid_ledger = []
    paid_calls = render_artifacts.get("paid_calls")
    if isinstance(paid_calls, list):
        for item in paid_calls:
            if isinstance(item, dict):
                paid_ledger.append(
                    {
                        "call_id": str(item.get("call_id") or ""),
                        "user_confirmed": item.get("confirmed") is True,
                        "state": str(item.get("state") or "submitted"),
                    }
                )
    speech = dict(current.get("speech_verification") or {})
    return {
        "schema_version": FORM_QA_AUDIT_SCHEMA_VERSION,
        "required_fact_asset_ids": list(current.get("fact_asset_ids") or []),
        "fact_assets": [],
        "required_authorizations": [],
        "authorization_records": [],
        "media_bindings": [],
        "paid_call_ledger": paid_ledger,
        "subtitle_alignment": {
            "confirmed": speech.get("passed") is True
            and speech.get("transcript_match") is True,
            "content_fingerprint": content_fingerprint,
        },
        "profile_evidence": {
            "schema_version": FORM_QA_PROFILE_EVIDENCE_SCHEMA_VERSION
        },
    }


def persist_form_qa_review(
    job_id: str,
    director_plan: dict,
    render_artifacts: dict,
    context: dict,
) -> dict[str, Any]:
    validate_job_id(job_id)
    with JOB_LOCK:
        current = load_one_click_job(job_id, include_render=False)
        if current.get("workflow_schema_version") != CURRENT_WORKFLOW_SCHEMA_VERSION:
            raise ValueError("当前任务 schema 不支持形式 QA")
        if current.get("stage") not in {"hyperframes_qa", "final_review"}:
            raise ValueError("当前任务不在形式 QA 或最终人工审阅关卡")
        if not isinstance(current.get("form_selection"), dict):
            raise ValueError("缺少已确认的视频表现形式，不能运行形式 QA")
        selection = _confirmed_selection_snapshot(
            dict(current["form_selection"]),
            dict(current.get("style_selection") or {}),
        )
        if not selection["style_id"] or not selection["style_version"]:
            raise ValueError("当前任务缺少已确认的 style_id/style_version，不能运行形式 QA")
        plan_snapshot = _form_qa_json_snapshot(dict(director_plan or {}))
        artifact_snapshot = _form_qa_json_snapshot(dict(render_artifacts or {}))
        persisted_context = current.get("form_qa_context")
        context_snapshot = _form_qa_json_snapshot(
            dict(persisted_context) if isinstance(persisted_context, dict) else {}
        )
        authorization_records = _persisted_authorization_records(current)
        media_bindings = _director_media_bindings(plan_snapshot)
        requirements = _authoritative_authorization_requirements(
            current,
            plan_snapshot,
            selection,
            authorization_records,
            context_snapshot,
        )
        paid_calls, paid_ledger = _authoritative_paid_qa_evidence(
            current, context_snapshot
        )
        artifact_snapshot["paid_calls"] = paid_calls
        artifact_snapshot["evidence_assets"] = _form_qa_json_snapshot(
            current.get("evidence_assets")
            if isinstance(current.get("evidence_assets"), list)
            else []
        )
        raw_audit = context_snapshot.get("audit_evidence")
        audit = dict(raw_audit) if isinstance(raw_audit, dict) else {}
        source_authority = _authoritative_form_qa_source_snapshot(current)
        audit.update(
            {
                "schema_version": FORM_QA_AUDIT_SCHEMA_VERSION,
                **_authoritative_form_qa_source_evidence(
                    current, source_authority
                ),
                "required_authorizations": requirements,
                "authorization_records": authorization_records,
                "media_bindings": media_bindings,
                "paid_call_ledger": paid_ledger,
            }
        )
        context_snapshot["audit_evidence"] = audit
        context_snapshot["source_authority_snapshot"] = source_authority
        context_snapshot["confirmed_form_selection"] = selection
        context_snapshot["content_fingerprint"] = str(
            current.get("content_confirmed_fingerprint")
            or current.get("script_fingerprint")
            or ""
        )
        context_snapshot["style_id"] = selection["style_id"]
        context_snapshot["style_version"] = selection["style_version"]
        context_snapshot["digital_human_subject"] = str(
            current.get("digital_human_subject") or ""
        ).strip()
        context_snapshot["human_presenter_subject"] = str(
            current.get("human_presenter_subject")
            or context_snapshot.get("human_presenter_subject")
            or ""
        ).strip()
        context_snapshot["authorization_subjects"] = sorted(
            {
                str(item.get("subject_id") or "").strip()
                for item in authorization_records
                if str(item.get("subject_id") or "").strip()
            }
        )
        context_snapshot["persisted_form_qa_context_digest"] = _form_qa_digest(
            current.get("form_qa_context")
        )
        context_snapshot["_current_fact_asset_ids"] = list(
            current.get("fact_asset_ids") or []
        )
        context_snapshot["_current_authorization_refs"] = list(
            current.get("authorization_refs") or []
        )
        state_store = _form_state_store(job_id)
        evidence_generation_ids = _form_qa_evidence_generation_ids(
            plan_snapshot, artifact_snapshot, context_snapshot, None
        )
        evidence_generation_id = (
            next(iter(evidence_generation_ids))
            if len(evidence_generation_ids) == 1
            else ""
        )
        _authority_current, current_generation_id, _authority_detail = (
            _form_qa_authority_binding(
                state_store=state_store,
                job_id=job_id,
                generation_ids=evidence_generation_ids,
            )
        )
        report = run_form_qa(
            plan_snapshot,
            artifact_snapshot,
            context_snapshot,
            state_store=state_store,
            job_id=job_id,
            generation_id=evidence_generation_id or None,
        )
        binding = {
            "workflow_schema_version": CURRENT_WORKFLOW_SCHEMA_VERSION,
            "generation_id": evidence_generation_id,
            "current_generation_id": current_generation_id,
            "content_fingerprint": context_snapshot["content_fingerprint"],
            "selection_digest": _form_qa_digest(selection),
            "style_id": selection["style_id"],
            "style_version": selection["style_version"],
            "digital_human_subject": context_snapshot["digital_human_subject"],
            "authorization_subjects_digest": _form_qa_digest(
                context_snapshot["authorization_subjects"]
            ),
            "form_qa_context_digest": context_snapshot[
                "persisted_form_qa_context_digest"
            ],
            "source_authority_digest": str(
                source_authority.get("snapshot_digest") or ""
            ),
            "paid_calls_digest": _form_qa_digest(paid_calls),
            "provider_outbox_digest": _form_qa_digest(
                _provider_outbox_snapshot(current)
            ),
            "director_plan_digest": _form_qa_digest(plan_snapshot),
            "render_artifacts_digest": _form_qa_digest(artifact_snapshot),
            "audit_evidence_digest": _form_qa_digest(
                context_snapshot.get("audit_evidence")
            ),
            "job_state_digest": _form_qa_digest(
                _job_form_qa_state_snapshot(current)
            ),
        }
        package: dict[str, Any] = {
            "version": FORM_REVIEW_PACKAGE_VERSION,
            "job_id": job_id,
            "binding": binding,
            "qa_profile": _FORM_QA_PROFILE_BY_TYPE[selection["form_type"]],
            "director_plan": plan_snapshot,
            "render_artifacts": artifact_snapshot,
            "context_snapshot": context_snapshot,
            "form_qa": report,
            "manual_review_required": True,
            "publish_allowed": False,
        }
        qa_run_id = _review_package_digest(package)
        package["qa_run_id"] = qa_run_id
        package["generated_at"] = now_iso()
        run_dir = _form_qa_run_dir(job_id, qa_run_id)
        _atomic_write_json(run_dir / "form_qa.json", report)
        _atomic_write_json(run_dir / "review_package.json", package)
        _atomic_write_json(
            run_dir / "commit.json",
            {
                "state": "committed",
                "qa_run_id": qa_run_id,
                "package_digest": qa_run_id,
                "committed_at": now_iso(),
            },
        )
        work_dir = ONE_CLICK_DIR / job_id
        _atomic_write_json(work_dir / "form_qa.json", report)
        _atomic_write_json(work_dir / "review_package.json", package)
        authority_blocked = "stale_authority_binding" in report["blocking_issues"]
        current.update(
            {
                "state": (
                    "failed_needs_action"
                    if authority_blocked
                    else "awaiting_final_review"
                ),
                "stage": (
                    "AUTHORITY_GENERATION_REQUIRED"
                    if authority_blocked
                    else "final_review"
                ),
                "progress": 98 if authority_blocked else 99,
                "message": (
                    "当前权威代次缺失或证据已过期，已阻止进入最终审阅"
                    if authority_blocked
                    else "形式 QA 存在阻断项，已生成审阅包，请修复后重新 QA"
                    if report["blocking_issues"]
                    else "形式 QA 已通过，已生成审阅包，等待人工最终确认"
                ),
                "form_qa": report,
                "form_qa_run_id": qa_run_id,
                "form_qa_binding": binding,
                "blocking_issues": list(report["blocking_issues"]),
                "review_package": package,
                "manual_review_required": True,
                "publish_allowed": False,
            }
        )
        return save_one_click_job(current)


def complete_after_form_review(
    job_id: str,
    *,
    approved_by: str,
    note: str = "",
) -> dict[str, Any]:
    reviewer = str(approved_by or "").strip()
    if not reviewer:
        raise ValueError("人工最终审核人不能为空")
    with JOB_LOCK:
        current = load_one_click_job(job_id, include_render=False)
        package_binding = dict(
            dict(current.get("review_package") or {}).get("binding") or {}
        )
        evidence_generation_id = str(
            package_binding.get("generation_id") or ""
        ).strip()
        store = _form_state_store(job_id)
        try:
            current_generation = store.current_authority_generation(job_id)
        except KeyError as error:
            raise ValueError(
                "stale_authority_binding: current authority generation is missing"
            ) from error
        if not evidence_generation_id:
            raise ValueError(
                "stale_authority_binding: final review package has no authority generation"
            )
        if current_generation.generation_id != evidence_generation_id:
            raise ValueError(
                "stale_authority_binding: final review evidence belongs to an old generation"
            )
        if current.get("workflow_schema_version") != CURRENT_WORKFLOW_SCHEMA_VERSION:
            raise ValueError("当前任务 schema 不允许形式审核完成")
        if (
            current.get("state") != "awaiting_final_review"
            or current.get("stage") != "final_review"
        ):
            raise ValueError("当前任务不在最终人工审阅关卡")
        qa_run_id = str(current.get("form_qa_run_id") or "")
        run_dir = _form_qa_run_dir(job_id, qa_run_id)
        commit = _read_json(run_dir / "commit.json")
        package = _read_json(run_dir / "review_package.json")
        report = _read_json(run_dir / "form_qa.json")
        if (
            commit.get("state") != "committed"
            or commit.get("qa_run_id") != qa_run_id
            or commit.get("package_digest") != qa_run_id
            or package.get("qa_run_id") != qa_run_id
            or _review_package_digest(package) != qa_run_id
        ):
            raise ValueError("形式 QA review package digest 无效，必须重新 QA")
        if (
            report != package.get("form_qa")
            or report != current.get("form_qa")
            or package != current.get("review_package")
            or _read_json(ONE_CLICK_DIR / job_id / "form_qa.json") != report
            or _read_json(ONE_CLICK_DIR / job_id / "review_package.json") != package
        ):
            raise ValueError("形式 QA run 文件混配或已失效，必须重新 QA")
        current_source_authority = _authoritative_form_qa_source_snapshot(current)
        if (
            not current_source_authority.get("snapshot_digest")
            or current_source_authority != current.get("form_qa_source_authority")
        ):
            raise ValueError("冻结稿或事实权威来源已变化，旧 QA 失效")
        if run_form_qa(
            dict(package.get("director_plan") or {}),
            dict(package.get("render_artifacts") or {}),
            dict(package.get("context_snapshot") or {}),
            state_store=_form_state_store(job_id),
            job_id=job_id,
            generation_id=str(package_binding.get("generation_id") or "") or None,
        ) != report:
            raise ValueError("形式 QA 规则或证据已变化，必须重新 QA")
        binding = dict(package.get("binding") or {})
        selection = _confirmed_selection_snapshot(
            dict(current.get("form_selection") or {}),
            dict(current.get("style_selection") or {}),
        )
        current_content = str(
            current.get("content_confirmed_fingerprint")
            or current.get("script_fingerprint")
            or ""
        )
        if (
            binding != current.get("form_qa_binding")
            or binding.get("content_fingerprint") != current_content
            or binding.get("selection_digest") != _form_qa_digest(selection)
            or binding.get("director_plan_digest")
            != _form_qa_digest(package.get("director_plan"))
            or binding.get("render_artifacts_digest")
            != _form_qa_digest(package.get("render_artifacts"))
            or binding.get("audit_evidence_digest")
            != _form_qa_digest(
                dict(package.get("context_snapshot") or {}).get("audit_evidence")
            )
            or binding.get("job_state_digest")
            != _form_qa_digest(_job_form_qa_state_snapshot(current))
        ):
            raise ValueError("内容、形式、模式、素材、授权或付费状态已变化，旧 QA 失效")
        if report.get("passed") is not True or list(report.get("blocking_issues") or []):
            raise ValueError("形式 QA 仍有阻断项，修复并重新运行 QA 后才能完成")
        approved_at = now_iso()
        approval = {
            "qa_run_id": qa_run_id,
            "approved_by": reviewer,
            "approved_at": approved_at,
            "note": str(note or "").strip(),
            "publish_allowed": False,
        }
        _atomic_write_json(run_dir / "approval.json", approval)
        current.update(
            {
                "state": "succeeded",
                "stage": "complete",
                "progress": 100,
                "message": "形式 QA 与人工最终审核均已完成，发布仍保持关闭",
                "blocking_issues": [],
                "manual_review_required": False,
                "publish_allowed": False,
                "review_approval": approval,
                "final_review_approved_by": reviewer,
                "final_review_approved_at": approved_at,
                "final_review_note": str(note or "").strip(),
            }
        )
        return save_one_click_job(current)


def complete_form_review(
    job_id: str,
    *,
    approved_by: str,
    note: str = "",
) -> dict[str, Any]:
    return complete_after_form_review(job_id, approved_by=approved_by, note=note)


def finalize_completed_form_render(
    job_id: str,
    *,
    director_plan: dict,
    render_artifacts: dict,
    context: dict,
    completion_updates: dict[str, Any] | None = None,
) -> dict[str, Any]:
    updates = dict(completion_updates or {})
    forbidden = {
        "state",
        "stage",
        "publish_allowed",
        "form_qa",
        "form_qa_run_id",
        "review_package",
        "blocking_issues",
    }.intersection(updates)
    if "publish_allowed" in updates or forbidden:
        raise ValueError("渲染完成参数包含受保护状态或发布字段")
    with JOB_LOCK:
        current = load_one_click_job(job_id, include_render=False)
        schema = str(current.get("workflow_schema_version") or "")
        if schema == LEGACY_WORKFLOW_SCHEMA_VERSION:
            current.update(updates)
            current.update(
                {
                    "state": "succeeded",
                    "stage": "complete",
                    "progress": 100,
                    "message": "明确标记的历史任务已完成兼容渲染，发布仍保持关闭",
                    "publish_allowed": False,
                }
            )
            return save_one_click_job(current)
        if schema != CURRENT_WORKFLOW_SCHEMA_VERSION or not isinstance(
            current.get("form_selection"), dict
        ):
            current.update(
                {
                    "state": "failed_needs_action",
                    "stage": "FORM_SELECTION_REQUIRED",
                    "message": "当前任务缺少明确 schema 或已确认形式，已阻止绕过 QA",
                    "publish_allowed": False,
                }
            )
            return save_one_click_job(current)
        current.update(updates)
        current.update(
            {"state": "running", "stage": "hyperframes_qa", "publish_allowed": False}
        )
        save_one_click_job(current)
    return persist_form_qa_review(job_id, director_plan, render_artifacts, context)

def _reconciliation_failure_summary(payload: dict[str, Any]) -> dict[str, Any]:
    """Describe a service stop without spending a new automatic retry."""

    return build_failure_summary(
        "workbench service exited before this stage was durably completed",
        str(payload.get("stage") or payload.get("failed_stage") or ""),
        str(payload.get("digital_human_mode") or "heygen_api_auto"),
        provider_submission_id=str(payload.get("provider_submission_id") or ""),
        attempt=int(payload.get("auto_recovery_attempts") or 0),
    )


def _startup_reconciliation_claim(payload: dict[str, Any]) -> dict[str, Any]:
    """Bind one startup scan to the exact persisted recovery ownership tuple."""

    return {
        "startup_token": STARTUP_RECONCILIATION_TOKEN,
        "recovery_generation": int(payload.get("recovery_generation") or 0),
        "auto_recovery_attempts": int(payload.get("auto_recovery_attempts") or 0),
        "recovery_attempt_token": str(payload.get("recovery_attempt_token") or ""),
    }


def _has_current_startup_reconciliation_claim(payload: dict[str, Any]) -> bool:
    return dict(payload.get("startup_reconciliation_claim") or {}) == (
        _startup_reconciliation_claim(payload)
    )


def _stop_reconciliation(
    payload: dict[str, Any],
    summary: dict[str, Any],
    *,
    message: str,
    validation: dict[str, Any] | None = None,
) -> None:
    """Persist a fail-closed restart outcome without resetting recovery state."""

    stored_summary = dict(summary)
    if validation is not None:
        stored_summary["checkpoint_validation"] = validation
    history = _append_recovery_history(
        payload,
        {
            "event": "service_restart_blocked",
            "recorded_at": now_iso(),
            "message": message,
            "category": stored_summary.get("category"),
            "validation": validation or {},
        },
    )
    payload.update(
        {
            "state": "failed_needs_action",
            "failure_summary": stored_summary,
            "recovery_history": history,
            "message": message,
            "error": str(payload.get("error") or stored_summary.get("technical_detail") or ""),
            "original_error": str(
                payload.get("original_error")
                or payload.get("error")
                or stored_summary.get("technical_detail")
                or ""
            ),
            "active_attempt_token": "",
            "startup_reconciliation_claim": _startup_reconciliation_claim(payload),
        }
    )
    save_one_click_job(payload)


def _reconcile_pending_recovery(payload: dict[str, Any]) -> bool:
    """Validate an already-scheduled repair without changing its budget or delay."""

    summary = dict(payload.get("failure_summary") or {})
    solution = dict(summary.get("matched_solution") or {})
    category = str(summary.get("category") or "")
    validation = _validate_recovery_solution(payload, solution)
    is_human_or_provider_gate = category in {
        "human_gate",
        "provider_credit",
        "provider_identity",
        "provider_unknown_submission",
        "content_mismatch",
    }
    if not summary.get("recoverable") or is_human_or_provider_gate or not validation["passed"]:
        _stop_reconciliation(
            payload,
            summary,
            message="服务重启后恢复断点未通过校验，请先人工检查任务状态和产物",
            validation=validation,
        )
        return False
    if payload.get("state") == "auto_repairing":
        generation = int(payload.get("recovery_generation") or 0)
        attempts = int(payload.get("auto_recovery_attempts") or 0)
        token = str(payload.get("recovery_attempt_token") or "")
        prepared = (
            token
            and int(payload.get("prepared_recovery_generation") or -1) == generation
            and int(payload.get("prepared_auto_recovery_attempts") or -1) == attempts
            and str(payload.get("prepared_recovery_attempt_token") or "") == token
        )
        if not prepared:
            _stop_reconciliation(
                payload,
                summary,
                message="服务重启时自动恢复准备状态不完整，已停在人工处理",
                validation=validation,
            )
            return False
    history = _append_recovery_history(
        payload,
        {
            "event": "service_restart_recovery_validated",
            "validated_at": now_iso(),
            "validation": validation,
        },
    )
    payload.update(
        {
            "failure_summary": {**summary, "checkpoint_validation": validation},
            "recovery_history": history,
            "active_attempt_token": "",
            "message": "服务已恢复，正在按原有断点和等待时间继续",
            "startup_reconciliation_claim": _startup_reconciliation_claim(payload),
        }
    )
    save_one_click_job(payload)
    return True


def reconcile_interrupted_one_click_jobs() -> list[str]:
    """Find safe interrupted jobs during startup; worker creation is deliberately separate.

    The scan holds the job lock only while reading and persisting task states. It
    never starts a worker, never submits a provider job, and never creates a
    fresh retry budget.
    """

    with JOB_LOCK:
        if not ONE_CLICK_DIR.exists():
            return []
        recovered: list[str] = []
        for path in sorted(ONE_CLICK_DIR.glob("*/status.json")):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("status payload is not an object")
                job_id = validate_job_id(str(payload.get("job_id") or path.parent.name))
                if job_id != path.parent.name:
                    raise ValueError("status job ID does not match its directory")
                _require_verified_ip_snapshot(
                    job_id, payload=payload, action="在启动恢复时继续任务"
                )
                state = str(payload.get("state") or "")
                if job_id in ACTIVE_JOBS:
                    continue
                if _has_current_startup_reconciliation_claim(payload):
                    continue
                if (
                    state == "awaiting_content_review"
                    and payload.get("stage") == "FORM_OPTIONS_READY"
                ):
                    prepare_form_options(job_id)
                    recovered.append(job_id)
                    continue
                if state not in _RECONCILABLE_RESTART_STATES:
                    continue
                if state in {"auto_repair_waiting", "auto_repairing"}:
                    if _reconcile_pending_recovery(payload):
                        recovered.append(job_id)
                    continue

                summary = _reconciliation_failure_summary(payload)
                if summary.get("category") == "provider_unknown_submission":
                    _stop_reconciliation(
                        payload,
                        summary,
                        message="服务在 HeyGen API 数字人提交阶段中断，请先检查 Provider 任务和扣费状态",
                    )
                    continue

                validation = _validate_recovery_solution(
                    payload,
                    dict(summary.get("matched_solution") or {}),
                )
                resume_stage = select_safe_resume_stage(payload)
                if not validation["passed"] or not resume_stage:
                    _stop_reconciliation(
                        payload,
                        summary,
                        message="服务中断后没有通过产物核验的安全断点，请人工确认后继续",
                        validation=validation,
                    )
                    continue

                history = _append_recovery_history(
                    payload,
                    {
                        "event": "service_restart_reconciled",
                        "reconciled_at": now_iso(),
                        "resume_stage": resume_stage,
                        "validation": validation,
                    },
                )
                payload.update(
                    {
                        "state": "queued",
                        "stage": resume_stage,
                        "resume_stage": resume_stage,
                        "failure_summary": {**summary, "checkpoint_validation": validation},
                        "recovery_history": history,
                        "message": "服务已恢复，已核验断点并重新排队",
                        "error": str(payload.get("error") or summary.get("technical_detail") or ""),
                        "original_error": str(
                            payload.get("original_error")
                            or payload.get("error")
                            or summary.get("technical_detail")
                            or ""
                        ),
                        "active_attempt_token": "",
                        "startup_reconciliation_claim": _startup_reconciliation_claim(
                            payload
                        ),
                    }
                )
                save_one_click_job(payload)
                recovered.append(job_id)
            except Exception as error:
                LOGGER.warning(
                    "Skipping one-click task during startup reconciliation: %s (%s)",
                    path,
                    error,
                )
                continue
        return recovered


def start_reconciled_one_click_jobs(job_ids: list[str]) -> None:
    """Start a single daemon for each already-validated startup recovery task."""

    seen: set[str] = set()
    for job_id in job_ids:
        if job_id in seen:
            continue
        seen.add(job_id)
        try:
            validate_job_id(job_id)
            _require_verified_ip_snapshot(
                job_id, action="启动恢复任务"
            )
            threading.Thread(
                target=run_one_click_job,
                args=(job_id,),
                name=f"one-click-recovery-{job_id}",
                daemon=True,
            ).start()
        except Exception as error:
            LOGGER.warning(
                "Could not start reconciled one-click worker %s (%s)",
                job_id,
                error,
            )


def _ip_memory_service(service: Any | None = None) -> Any:
    if service is not None:
        return service
    # Keep the worker module independent of the API composition root at import time.
    from .main import get_ip_memory_service

    return get_ip_memory_service()


def _is_ip_scoped_job(payload: dict[str, Any]) -> bool:
    return bool(
        str(payload.get("ip_id") or "").strip()
        or str(payload.get("content_lane_id") or "").strip()
        or str(payload.get("profile_snapshot_id") or "").strip()
    )


def _snapshot_artifact_path(job_id: str) -> Path:
    return ONE_CLICK_DIR / validate_job_id(job_id) / "ip_profile_snapshot.json"


def _validate_profile_snapshot(
    payload: dict[str, Any], service: Any | None = None
) -> dict[str, Any]:
    snapshot_id = str(payload.get("profile_snapshot_id") or "").strip()
    expected_digest = str(payload.get("profile_snapshot_sha256") or "").strip()
    ip_id = str(payload.get("ip_id") or "").strip()
    content_lane_id = str(payload.get("content_lane_id") or "").strip()
    if not (snapshot_id and expected_digest and ip_id and content_lane_id):
        raise ValueError("资料冻结快照不完整，不能进入内容生产")
    snapshot = dict(_ip_memory_service(service).load_snapshot(snapshot_id))
    digest = str(snapshot.get("profile_snapshot_sha256") or "").strip()
    if (
        digest != expected_digest
        or snapshot.get("ip_id") != ip_id
        or snapshot.get("content_lane_id") != content_lane_id
        or digest != profile_snapshot_sha256(
            {key: value for key, value in snapshot.items() if key != "profile_snapshot_sha256"}
        )
    ):
        raise ValueError("资料冻结快照摘要不匹配，已阻止继续生产")
    artifact_path = _snapshot_artifact_path(str(payload["job_id"]))
    try:
        artifact = json.loads(artifact_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError("资料冻结快照副本不可用，已阻止继续生产") from error
    if (
        artifact != snapshot
        or str(artifact.get("profile_snapshot_sha256") or "") != digest
    ):
        raise ValueError("资料冻结快照摘要不匹配，已阻止继续生产")
    return snapshot


def _write_profile_snapshot_copy(job_id: str, snapshot: dict[str, Any]) -> None:
    snapshot = dict(snapshot)
    digest = str(snapshot.get("profile_snapshot_sha256") or "").strip()
    if not digest or digest != profile_snapshot_sha256(
        {key: value for key, value in snapshot.items() if key != "profile_snapshot_sha256"}
    ):
        raise ValueError("资料冻结快照摘要不匹配，不能写入任务副本")
    path = _snapshot_artifact_path(job_id)
    if path.exists():
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise ValueError("资料冻结快照副本不可用，不能覆盖") from error
        if existing != snapshot:
            raise ValueError("资料冻结快照副本已变化，不能覆盖")
        return
    _atomic_write_json(path, snapshot)


def _block_ip_context(job_id: str, message: str) -> dict[str, Any]:
    return update_one_click_job(
        job_id,
        state="ip_context_blocked",
        stage=IP_CONTEXT_BLOCKED,
        progress=1,
        message=message,
        error=message,
        publish_allowed=False,
    )


def _require_verified_ip_snapshot(
    job_id: str,
    *,
    payload: dict[str, Any] | None = None,
    action: str,
) -> dict[str, Any]:
    """Persist a fail-closed IP gate before any continuation can advance."""

    current = payload or load_one_click_job(job_id, include_render=False)
    if not _is_ip_scoped_job(current):
        if (
            current.get("state") != "ip_context_input_required"
            or current.get("stage") != IP_CONTEXT_INPUT_REQUIRED
        ):
            update_one_click_job(
                job_id,
                state="ip_context_input_required",
                stage=IP_CONTEXT_INPUT_REQUIRED,
                progress=1,
                message=f"IP 资料上下文未绑定，不能{action}",
                error="",
                publish_allowed=False,
            )
        raise ValueError(f"IP 资料上下文未绑定，不能{action}")
    if not str(current.get("profile_snapshot_id") or "").strip():
        if (
            current.get("state") == "ip_context_loading"
            and current.get("stage") == IP_CONTEXT_LOADING
        ):
            raise ValueError(f"IP 资料冻结快照尚未确认，不能{action}")
        _block_ip_context(job_id, f"IP 资料上下文已阻断：资料冻结快照不完整")
        raise ValueError(f"IP 资料上下文已阻断，不能{action}")
    try:
        _validate_profile_snapshot(current)
    except Exception as error:
        _block_ip_context(job_id, f"IP 资料上下文已阻断：{error}")
        raise ValueError(f"IP 资料上下文已阻断，不能{action}") from error
    return current


def prepare_ip_context(job_id: str, *, ip_memory_service: Any | None = None) -> dict[str, Any]:
    """Check a persisted IP scope and stop at the human snapshot confirmation gate."""

    payload = load_one_click_job(job_id, include_render=False)
    if not _is_ip_scoped_job(payload):
        return update_one_click_job(
            job_id,
            state="ip_context_input_required",
            stage=IP_CONTEXT_INPUT_REQUIRED,
            progress=1,
            message="历史任务未绑定 IP 资料；请迁移后再创建新的受管任务",
            publish_allowed=False,
        )
    ip_id = str(payload.get("ip_id") or "").strip()
    content_lane_id = str(payload.get("content_lane_id") or "").strip()
    if not ip_id or not content_lane_id:
        return update_one_click_job(
            job_id,
            state="ip_context_input_required",
            stage=IP_CONTEXT_INPUT_REQUIRED,
            progress=1,
            message="缺少 IP 或内容线标识，不能创建资料冻结快照",
            publish_allowed=False,
        )
    try:
        service = _ip_memory_service(ip_memory_service)
        if payload.get("profile_snapshot_id"):
            snapshot = _validate_profile_snapshot(payload, service)
            return update_one_click_job(
                job_id,
                state="ip_snapshot_frozen",
                stage=IP_SNAPSHOT_FROZEN,
                progress=8,
                message="历史 IP 资料冻结快照已核验，等待内容准备",
                profile_version=snapshot["profile_version"],
                publish_allowed=False,
            )
        if service.store.get_ip(ip_id) is None or service.store.get_content_lane(
            ip_id, content_lane_id
        ) is None:
            raise ValueError("IP 或内容线不存在，不能创建资料冻结快照")
    except Exception as error:
        return _block_ip_context(job_id, f"IP 资料上下文已阻断：{error}")
    return update_one_click_job(
        job_id,
        state="ip_snapshot_confirmation_required",
        stage=IP_SNAPSHOT_CONFIRMATION_REQUIRED,
        progress=5,
        message="IP 资料已就绪，请确认冻结快照后再准备内容",
        publish_allowed=False,
    )


def confirm_ip_snapshot(
    job_id: str, *, ip_memory_service: Any | None = None
) -> dict[str, Any]:
    """Freeze one task snapshot or return the already-verified frozen snapshot."""

    payload = load_one_click_job(job_id, include_render=False)
    if not _is_ip_scoped_job(payload):
        raise ValueError("历史未绑定任务不能确认 IP 资料冻结快照")
    service = _ip_memory_service(ip_memory_service)
    try:
        if payload.get("profile_snapshot_id"):
            snapshot = _validate_profile_snapshot(payload, service)
        else:
            requested = payload.get("requested_profile_version", "current")
            snapshot = service.freeze_task_snapshot(
                job_id,
                str(payload.get("ip_id") or ""),
                str(payload.get("content_lane_id") or ""),
                requested,
            )
            _write_profile_snapshot_copy(job_id, snapshot)
            snapshot = _validate_profile_snapshot(
                {
                    **payload,
                    "profile_snapshot_id": snapshot["profile_snapshot_id"],
                    "profile_snapshot_sha256": snapshot["profile_snapshot_sha256"],
                },
                service,
            )
    except Exception as error:
        return _block_ip_context(job_id, f"IP 资料上下文已阻断：{error}")
    return update_one_click_job(
        job_id,
        state="ip_snapshot_frozen",
        stage=IP_SNAPSHOT_FROZEN,
        progress=8,
        message="IP 资料冻结快照已确认，等待内容准备",
        profile_version=snapshot["profile_version"],
        profile_snapshot_id=snapshot["profile_snapshot_id"],
        profile_snapshot_sha256=snapshot["profile_snapshot_sha256"],
        publish_allowed=False,
    )


def prepare_one_click_job(
    text: str,
    source_asset_id: str = "",
    *,
    digital_human: bool = True,
    digital_human_mode: str = "heygen_api_auto",
    initiated_by: str = "one_click",
    ip_id: str | None = None,
    content_lane_id: str | None = None,
    requested_profile_version: str | int | None = None,
    profile_snapshot_id: str | None = None,
    ip_memory_service: Any | None = None,
) -> dict[str, Any]:
    if digital_human_mode not in DIGITAL_HUMAN_MODES:
        raise ValueError("数字人模式仅支持 HeyGen API 全自动或 HeyGen 网页半自动")
    ip_id = str(ip_id or "").strip()
    content_lane_id = str(content_lane_id or "").strip()
    profile_snapshot_id = str(profile_snapshot_id or "").strip()
    if bool(ip_id) != bool(content_lane_id):
        raise ValueError("ip_id 和 content_lane_id 必须同时提供")
    if profile_snapshot_id and requested_profile_version is not None:
        raise ValueError("requested_profile_version 和 profile_snapshot_id 互斥")
    scoped = bool(ip_id and content_lane_id)
    if profile_snapshot_id and not scoped:
        raise ValueError("历史资料冻结快照必须提供 ip_id 和 content_lane_id")
    url = extract_supported_url(text)
    job_id = uuid.uuid4().hex[:12]
    payload = {
            "job_id": job_id,
            "state": "ip_context_loading" if scoped else "ip_context_input_required",
            "stage": IP_CONTEXT_LOADING if scoped else IP_CONTEXT_INPUT_REQUIRED,
            "progress": 1,
            "message": (
                "正在加载 IP 资料上下文"
                if scoped
                else "历史兼容任务等待明确绑定 IP 和内容线；未绑定资料不能开始生产"
            ),
            "text": text.strip(),
            "url": url,
            "source_asset_id": source_asset_id.strip(),
            "digital_human_requested": True,
            "digital_human_mode": digital_human_mode,
            "production_mode": "digital_human_primary",
            "initiated_by": initiated_by,
            "digital_human": None,
            "benchmark_asset_id": "",
            "render_job_id": "",
            "copy": None,
            "error": "",
            "auto_recovery_attempts": 0,
            "recovery_generation": 0,
            "recovery_attempt_token": "",
            "active_attempt_token": "",
            "workflow_schema_version": CURRENT_WORKFLOW_SCHEMA_VERSION,
            "ip_id": ip_id,
            "content_lane_id": content_lane_id,
            "requested_profile_version": (
                requested_profile_version if requested_profile_version is not None else "current"
            ),
            "profile_version": None,
            "profile_snapshot_id": profile_snapshot_id,
            "profile_snapshot_sha256": "",
            "ip_context_legacy_unbound": not scoped,
            "created_at": now_iso(),
        }
    job = save_one_click_job(payload)
    if scoped and profile_snapshot_id:
        try:
            snapshot = dict(_ip_memory_service(ip_memory_service).load_snapshot(profile_snapshot_id))
            _write_profile_snapshot_copy(job_id, snapshot)
            job = update_one_click_job(
                job_id,
                profile_version=snapshot["profile_version"],
                profile_snapshot_sha256=snapshot["profile_snapshot_sha256"],
            )
        except Exception as error:
            return _block_ip_context(job_id, f"IP 资料上下文已阻断：{error}")
        return prepare_ip_context(job_id, ip_memory_service=ip_memory_service)
    return job


def prepare_one_click_retry(job_id: str) -> dict[str, Any]:
    previous = load_one_click_job(job_id)
    _require_verified_ip_snapshot(
        job_id, payload=previous, action="重新排队继续任务"
    )
    if (
        previous.get("state") == "awaiting_content_review"
        and previous.get("stage") == "FORM_OPTIONS_READY"
    ):
        return prepare_form_options(job_id)
    eligibility = _manual_retry_eligibility(previous)
    if not eligibility["allowed"]:
        raise ValueError(str(eligibility["reason"]))
    resume_stage = str(eligibility["resume_stage"] or "")
    return update_one_click_job(
        job_id,
        state="queued",
        stage="queued",
        progress=1,
        message="断点任务已重新排队",
        error="",
        resume_stage=resume_stage,
        retry_count=int(previous.get("retry_count") or 0) + 1,
        retried_at=now_iso(),
    )


def _approved_script_and_fingerprint(payload: dict[str, Any]) -> tuple[str, str]:
    copy_package = dict(payload.get("copy") or {})
    script = str(
        payload.get("approved_script")
        or copy_package.get("shootable_script")
        or copy_package.get("short_script")
        or ""
    ).strip()
    computed = hashlib.sha256(script.encode("utf-8")).hexdigest() if script else ""
    declared = str(payload.get("script_fingerprint") or "").strip()
    if declared and declared != computed:
        return script, ""
    return script, declared or computed


def _render_dir_for(payload: dict[str, Any]) -> Path | None:
    render_job_id = str(payload.get("render_job_id") or "").strip()
    if not re.fullmatch(r"oneclick-[a-f0-9]{10}", render_job_id):
        return None
    jobs_root = JOBS_DIR.resolve()
    candidate = JOBS_DIR / render_job_id
    if candidate.is_symlink():
        return None
    try:
        resolved = candidate.resolve()
    except OSError:
        return None
    if resolved.parent != jobs_root:
        return None
    if candidate.exists() and not candidate.is_dir():
        return None
    return resolved


def _style_selection_matches(
    payload: dict[str, Any], render_dir: Path | None
) -> bool:
    review = dict(payload.get("content_review") or {})
    expected = str(review.get("script_fingerprint") or "").strip()
    approved_script, approved_fingerprint = _approved_script_and_fingerprint(payload)
    selection = dict(payload.get("style_selection") or {})
    expected_profile_binding = _task_profile_snapshot_binding(payload)
    if expected_profile_binding == {}:
        return False
    if expected_profile_binding is not None:
        selection_binding = selection.get("profile_snapshot")
        if not isinstance(selection_binding, dict):
            return False
        try:
            if _profile_snapshot_binding(dict(selection_binding)) != expected_profile_binding:
                return False
        except (TypeError, RuntimeError, ValueError):
            return False
    review_script = str(
        ((review.get("rewrite") or {}).get("primary") or {}).get("script")
        or (review.get("autofill") or {}).get("primary_script")
        or ""
    ).strip()
    if (
        not expected
        or not approved_fingerprint
        or review_script != approved_script
        or selection.get("content_fingerprint") != expected
    ):
        return False
    if render_dir is None:
        return True
    work_dir = ONE_CLICK_DIR / str(payload.get("job_id") or "")
    persisted_review = _read_json(work_dir / "content_review.json")
    persisted_selection = _read_json(work_dir / "style_selection.json")
    if expected_profile_binding is not None:
        persisted_binding = persisted_selection.get("profile_snapshot")
        if not isinstance(persisted_binding, dict):
            return False
        try:
            if _profile_snapshot_binding(dict(persisted_binding)) != expected_profile_binding:
                return False
        except (TypeError, RuntimeError, ValueError):
            return False
    return bool(
        persisted_review.get("script_fingerprint") == expected
        and persisted_selection.get("content_fingerprint") == expected
        and persisted_selection.get("style_id") == selection.get("style_id")
        and persisted_selection.get("style_version") == selection.get("style_version")
    )


def _speech_verification_matches(
    payload: dict[str, Any], render_dir: Path | None
) -> bool:
    if render_dir is None:
        return False
    _, fingerprint = _approved_script_and_fingerprint(payload)
    mode = str(payload.get("digital_human_mode") or "heygen_api_auto")
    binding = _validated_digital_human_binding(
        render_dir,
        approved_script_sha256=fingerprint,
        mode=mode,
        profile_snapshot_binding=_task_profile_snapshot_binding(payload),
    )
    verification = _read_json(render_dir / "speech_verification.json")
    verification_hash = str(verification.get("raw_file_sha256") or "").strip()
    verification_size = int(verification.get("raw_file_size") or 0)
    return bool(
        fingerprint
        and binding
        and verification.get("passed") is True
        and verification.get("script_fingerprint") == fingerprint
        and verification.get("provider") == binding.get("provider")
        and verification.get("digital_human_mode") == binding.get("mode")
        and verification_hash
        and verification_hash == binding.get("raw_file_sha256")
        and verification_size > 0
        and verification_size == int(binding.get("raw_file_size") or 0)
    )


def select_safe_resume_stage(payload: dict[str, Any]) -> str:
    """Return the latest artifact-backed checkpoint, never a guessed one."""

    render_dir = _render_dir_for(payload)
    _, fingerprint = _approved_script_and_fingerprint(payload)
    mode = str(payload.get("digital_human_mode") or "heygen_api_auto")
    binding = _validated_digital_human_binding(
        render_dir,
        approved_script_sha256=fingerprint,
        mode=mode,
        profile_snapshot_binding=_task_profile_snapshot_binding(payload),
    )
    has_bound_raw = bool(binding)
    copy_package = dict(payload.get("copy") or {})
    has_copy = bool(
        str(payload.get("approved_script") or "").strip()
        or str(copy_package.get("shootable_script") or "").strip()
        or str(copy_package.get("short_script") or "").strip()
    )
    has_aligned_segments = bool(payload.get("aligned_segments"))

    if (
        has_bound_raw
        and has_aligned_segments
        and _speech_verification_matches(payload, render_dir)
        and _style_selection_matches(payload, render_dir)
    ):
        return "hyperframes_plan"
    if has_bound_raw and has_copy:
        return "verify_speech"
    if has_copy and _style_selection_matches(payload, None):
        return "style_confirmed"
    return ""


def _validate_import_resume_artifacts(payload: dict[str, Any]) -> bool:
    import_job_id = str(payload.get("import_job_id") or "").strip()
    if not import_job_id:
        return False
    try:
        import_job = load_import_job(import_job_id)
        if import_job.get("job_id") != import_job_id:
            return False
        state = str(import_job.get("state") or "")
        if state not in {"queued", "running", "failed", "succeeded"}:
            return False
        asset = dict(import_job.get("asset") or {})
        asset_path = Path(str(asset.get("path") or ""))
        if asset and _file_matches_record(asset_path, asset):
            return True
        staging = import_job_dir(import_job_id) / "staging"
        return staging.is_dir() and any(
            item.is_file() and item.stat().st_size > 0 for item in staging.rglob("*")
        )
    except (OSError, ValueError, FileNotFoundError, json.JSONDecodeError):
        return False


def _validate_benchmark_source(payload: dict[str, Any]) -> bool:
    benchmark_artifact = dict(payload.get("benchmark_artifact") or {})
    if benchmark_artifact:
        return _file_matches_record(
            Path(str(benchmark_artifact.get("path") or "")),
            benchmark_artifact,
            require_hash=True,
        )
    candidates: list[dict[str, Any]] = []
    benchmark = dict(payload.get("benchmark") or {})
    if benchmark:
        candidates.append(benchmark)
    import_job_id = str(payload.get("import_job_id") or "").strip()
    if import_job_id:
        try:
            imported = load_import_job(import_job_id)
            imported_asset = dict(imported.get("asset") or {})
            if imported.get("state") == "succeeded" and imported_asset:
                candidates.append(imported_asset)
        except (OSError, ValueError, FileNotFoundError, json.JSONDecodeError):
            pass
    benchmark_asset_id = str(payload.get("benchmark_asset_id") or "").strip()
    if benchmark_asset_id:
        asset = get_asset(benchmark_asset_id)
        if asset:
            candidates.append(dict(asset))
    return any(
        _file_matches_record(
            Path(str(item.get("path") or "")), item, require_hash=True
        )
        for item in candidates
    )


def _validate_recovery_solution(
    payload: dict[str, Any], solution: dict[str, Any]
) -> dict[str, Any]:
    """Validate the policy-declared inputs before reusing any checkpoint."""

    validation_id = str(solution.get("validation_id") or "")
    required = [str(item) for item in list(solution.get("required_artifacts") or [])]
    render_dir = _render_dir_for(payload)
    _, fingerprint = _approved_script_and_fingerprint(payload)
    checks: dict[str, bool] = {}
    for artifact in required:
        if artifact == "digital-human-raw.mp4":
            checks[artifact] = bool(
                _validated_digital_human_binding(
                    render_dir,
                    approved_script_sha256=fingerprint,
                    mode=str(payload.get("digital_human_mode") or "heygen_api_auto"),
                    profile_snapshot_binding=_task_profile_snapshot_binding(payload),
                )
            )
        elif artifact == "speech_verification.json":
            checks[artifact] = _speech_verification_matches(payload, render_dir)
        elif artifact == "approved_script_fingerprint":
            checks[artifact] = bool(fingerprint)
        elif artifact == "style_selection.json":
            checks[artifact] = _style_selection_matches(payload, render_dir)
        elif artifact == "task_state.json":
            checks[artifact] = status_path(str(payload.get("job_id") or "")).is_file()
        elif artifact == "import_staging":
            checks[artifact] = _validate_import_resume_artifacts(payload)
        elif artifact == "benchmark_source":
            checks[artifact] = _validate_benchmark_source(payload)
        elif artifact == "provider_submission_id":
            checks[artifact] = bool(payload.get("provider_submission_id"))
        else:
            checks[artifact] = False

    if validation_id == "validate_hyperframes_resume_inputs":
        checks["aligned_segments"] = bool(payload.get("aligned_segments"))
        checks["style_content_fingerprint"] = _style_selection_matches(payload, render_dir)
    elif validation_id == "validate_speech_resume_inputs":
        checks["safe_checkpoint"] = select_safe_resume_stage(payload) in {
            "verify_speech",
            "hyperframes_plan",
        }
    elif validation_id == "validate_safe_checkpoint":
        checks["safe_checkpoint"] = bool(select_safe_resume_stage(payload))
    elif validation_id not in {
        "validate_import_resume_inputs",
        "validate_local_analysis_resume_inputs",
    }:
        checks["known_validation_id"] = False

    missing = [name for name, passed in checks.items() if not passed]
    return {
        "validation_id": validation_id,
        "required_artifacts": required,
        "checks": checks,
        "passed": not missing,
        "missing": missing,
    }


_MANUAL_RETRY_TERMINAL_STATES = {
    "failed",
    "failed_needs_action",
    "render_repair_required",
}
_RESOLVED_PROVIDER_SUBMISSION_STATES = {"not_submitted", "failed", "cancelled"}
_SAFE_RESTART_FROM_SCRATCH_STAGES = {
    "import",
    "transcribe_benchmark",
    "analyze_benchmark",
    "copy",
    "audit",
    "material_analysis",
}


def _manual_retry_eligibility(payload: dict[str, Any]) -> dict[str, Any]:
    """Return the fail-closed retry capability exposed to the UI and endpoint.

    This is intentionally derived from persisted task evidence. It does not
    trust an old UI value, and it does not perform provider or filesystem
    writes while deciding whether a user may request another attempt.
    """

    state = str(payload.get("state") or "")
    stage = str(payload.get("stage") or payload.get("failed_stage") or "")
    summary = dict(payload.get("failure_summary") or {})
    category = str(summary.get("category") or "")
    solution = dict(summary.get("matched_solution") or {})

    def blocked(reason: str) -> dict[str, Any]:
        return {"allowed": False, "reason": reason, "resume_stage": ""}

    if stage == "STYLE_SELECTION_REQUIRED" or state == "awaiting_style_selection":
        return blocked("请先确认制作风格，普通重试不能绕过风格选择关卡")
    if stage == "FORM_SELECTION_REQUIRED" or state == "awaiting_form_selection":
        return blocked("请先确认视频表现形式，普通重试不能绕过表现形式选择关卡")
    if state in {"paused", "awaiting_manual"} or category == "human_gate":
        return blocked("当前任务仍在人工交接关卡，不能自动或普通重试")
    if state not in _MANUAL_RETRY_TERMINAL_STATES:
        return blocked("当前任务仍在运行或已完成，无需重复提交")
    if category == "content_mismatch":
        return blocked("冻结稿与实际语音不一致，请先人工复核并重新冻结文案")

    render_dir = _render_dir_for(payload)
    raw_video = render_dir / "digital-human-raw.mp4" if render_dir else None
    _, approved_fingerprint = _approved_script_and_fingerprint(payload)
    binding = _validated_digital_human_binding(
        render_dir,
        approved_script_sha256=approved_fingerprint,
        mode=str(payload.get("digital_human_mode") or "heygen_api_auto"),
        profile_snapshot_binding=_task_profile_snapshot_binding(payload),
    )
    if raw_video and raw_video.is_file() and raw_video.stat().st_size > 0 and not binding:
        return blocked("数字人原片缺少可验证绑定，请先检查 Provider 任务与扣费状态")

    resume_stage = select_safe_resume_stage(payload)
    # Older jobs may predate structured failure summaries. They can still
    # resume only when a bound raw file proves the exact frozen script and
    # provider identity; absent diagnostics never permit a fresh provider run.
    if not category:
        if binding and resume_stage in {"verify_speech", "hyperframes_plan"}:
            return {
                "allowed": True,
                "reason": "历史任务的数字人原片与冻结稿已核验，可从安全断点继续。",
                "resume_stage": resume_stage,
            }
        return blocked("当前错误没有可验证的安全重试方案，请先人工检查")
    if category in {"unknown", "missing_artifact"}:
        return blocked("当前错误没有可验证的安全重试方案，请先人工检查")

    provider_submission_state = str(
        payload.get("provider_submission_state") or ""
    ).strip().lower()
    if category == "provider_unknown_submission":
        if provider_submission_state not in _RESOLVED_PROVIDER_SUBMISSION_STATES:
            return blocked("Provider 提交状态尚未外部确认，禁止重试以避免重复扣费")
        return {
            "allowed": True,
            "reason": "Provider 已外部确认未提交、失败或已取消，可人工重新排队。",
            "resume_stage": resume_stage,
        }
    if category in {"provider_credit", "provider_identity"}:
        return {
            "allowed": True,
            "reason": "请先完成 Provider 额度或身份修复，再从当前安全断点继续。",
            "resume_stage": resume_stage,
        }

    if category not in {"local_runtime", "transient_network", "service_interrupted"}:
        return blocked("当前失败类型不允许从断点继续")

    validation = _validate_recovery_solution(payload, solution)
    requested_stage = str(solution.get("resume_stage") or "")
    checkpoint_is_safe = bool(validation["passed"] and resume_stage)
    if requested_stage == "verify_speech":
        checkpoint_is_safe = checkpoint_is_safe and resume_stage in {
            "verify_speech",
            "hyperframes_plan",
        }
    elif requested_stage == "hyperframes_plan":
        checkpoint_is_safe = checkpoint_is_safe and resume_stage == "hyperframes_plan"
    elif requested_stage and requested_stage != "checkpoint_validation":
        checkpoint_is_safe = checkpoint_is_safe and resume_stage == requested_stage

    if checkpoint_is_safe:
        return {
            "allowed": True,
            "reason": "安全断点和所需产物已核验，可重新排队继续。",
            "resume_stage": resume_stage,
        }
    if state != "render_repair_required" and stage in _SAFE_RESTART_FROM_SCRATCH_STAGES:
        return {
            "allowed": True,
            "reason": "本地前置阶段可安全从头重试，不会重复提交数字人或发布。",
            "resume_stage": "",
        }
    return blocked("恢复断点缺少已核验产物，不能直接重做")


def _append_recovery_history(
    payload: dict[str, Any], entry: dict[str, Any]
) -> list[dict[str, Any]]:
    """Copy prior diagnostics before appending; historical entries are immutable."""

    history = [dict(item) for item in list(payload.get("recovery_history") or [])]
    history.append(dict(entry))
    return history


def record_failure_diagnosis(
    job_id: str,
    error: Exception,
    *,
    expected_attempt_token: str = "",
    expected_recovery_generation: int | None = None,
) -> dict[str, Any]:
    """Persist a policy diagnosis without losing the stage or first real error."""

    with JOB_LOCK:
        previous = load_one_click_job(job_id, include_render=False)
        _require_verified_ip_snapshot(
            job_id, payload=previous, action="记录恢复诊断"
        )
        current_generation = int(previous.get("recovery_generation") or 0)
        active_attempt_token = str(previous.get("active_attempt_token") or "")
        if (
            previous.get("state") != "running"
            or not active_attempt_token
            or (expected_attempt_token and active_attempt_token != expected_attempt_token)
            or (
                expected_recovery_generation is not None
                and current_generation != expected_recovery_generation
            )
        ):
            return previous
        failed_stage = str(
            previous.get("stage") or previous.get("failed_stage") or ""
        ).strip()
        next_attempt = int(previous.get("auto_recovery_attempts") or 0) + 1
        summary = build_failure_summary(
            str(error),
            failed_stage,
            str(previous.get("digital_human_mode") or "heygen_api_auto"),
            provider_submission_id=str(previous.get("provider_submission_id") or ""),
            attempt=next_attempt,
        )
        validation = _validate_recovery_solution(
            previous, dict(summary.get("matched_solution") or {}))
        summary["checkpoint_validation"] = validation
        summary["manual_retry_allowed"] = _manual_retry_eligibility(
            {
                **previous,
                "state": "failed_needs_action",
                "failure_summary": summary,
            }
        )["allowed"]
        delay = recovery_delay(next_attempt)
        can_auto_repair = bool(
            summary.get("recoverable") and validation["passed"] and delay is not None
        )
        diagnosed_at = now_iso()
        recovery_generation = current_generation + 1
        recovery_attempt_token = uuid.uuid4().hex
        history = _append_recovery_history(
            previous,
            {
                "event": "failure_diagnosed",
                "diagnosed_at": diagnosed_at,
                "attempt_token": active_attempt_token,
                "recovery_generation": recovery_generation,
                **summary,
            },
        )
        updates: dict[str, Any] = {
            "state": "auto_repair_waiting" if can_auto_repair else "failed_needs_action",
            "stage": failed_stage,
            "failed_stage": failed_stage,
            "failure_summary": summary,
            "recovery_history": history,
            "error": str(error),
            "original_error": str(previous.get("original_error") or error),
            "active_attempt_token": "",
            "recovery_generation": recovery_generation,
            "message": (
                "已识别可恢复故障，等待从安全断点自动修复"
                if can_auto_repair
                else str(summary.get("shortest_action") or "任务需要人工处理")
            ),
        }
        if can_auto_repair:
            scheduled_at = datetime.now().astimezone()
            updates.update(
                {
                    "auto_recovery_attempts": next_attempt,
                    "recovery_attempt_token": recovery_attempt_token,
                    "recovery_delay_seconds": int(delay),
                    "recovery_scheduled_at": scheduled_at.isoformat(),
                }
            )
            updates["next_recovery_at"] = (
                scheduled_at + timedelta(seconds=int(delay))
            ).isoformat()
        return update_one_click_job(job_id, **updates)


def prepare_automatic_recovery(
    job_id: str,
    *,
    expected_generation: int | None = None,
    expected_attempts: int | None = None,
    expected_recovery_token: str = "",
) -> dict[str, Any]:
    """Move a diagnosed job to a validated local checkpoint without providers."""

    with JOB_LOCK:
        payload = load_one_click_job(job_id, include_render=False)
        _require_verified_ip_snapshot(
            job_id, payload=payload, action="准备自动恢复"
        )
        summary = dict(payload.get("failure_summary") or {})
        category = str(summary.get("category") or "")
        if payload.get("state") != "auto_repair_waiting":
            raise ValueError("当前任务不在可自动恢复的等待状态")
        if (
            (expected_generation is not None and int(payload.get("recovery_generation") or 0) != expected_generation)
            or (expected_attempts is not None and int(payload.get("auto_recovery_attempts") or 0) != expected_attempts)
            or (
                expected_recovery_token
                and str(payload.get("recovery_attempt_token") or "")
                != expected_recovery_token
            )
        ):
            return payload
        if not summary.get("recoverable") or category in {
            "human_gate",
            "provider_credit",
            "provider_identity",
            "provider_unknown_submission",
            "content_mismatch",
        }:
            raise ValueError("该失败原因不能自动恢复，需先完成人工确认")
        solution = dict(summary.get("matched_solution") or {})
        validation = _validate_recovery_solution(payload, solution)
        if not validation["passed"]:
            history = _append_recovery_history(
                payload,
                {
                    "event": "automatic_recovery_blocked",
                    "blocked_at": now_iso(),
                    "validation": validation,
                },
            )
            update_one_click_job(
                job_id,
                state="failed_needs_action",
                recovery_history=history,
                message="恢复前置产物校验失败，请先补齐后再人工继续",
            )
            raise ValueError("自动恢复所需产物校验未通过")
        resume_stage = select_safe_resume_stage(payload)
        requested_stage = str(solution.get("resume_stage") or "")
        if requested_stage == "hyperframes_plan" and resume_stage != "hyperframes_plan":
            raise ValueError("HyperFrames 断点未通过完整核验")
        if requested_stage == "verify_speech" and resume_stage not in {
            "verify_speech",
            "hyperframes_plan",
        }:
            raise ValueError("语音核验断点未通过完整核验")
        chosen_stage = resume_stage or requested_stage
        history = _append_recovery_history(
            payload,
            {
                "event": "automatic_recovery_prepared",
                "prepared_at": now_iso(),
                "solution_id": solution.get("id"),
                "resume_stage": chosen_stage,
                "validation": validation,
            },
        )
        return update_one_click_job(
            job_id,
            state="auto_repairing",
            stage=chosen_stage,
            resume_stage=chosen_stage,
            recovery_history=history,
            protected_artifacts=list(solution.get("required_artifacts") or []),
            prepared_recovery_generation=int(payload.get("recovery_generation") or 0),
            prepared_auto_recovery_attempts=int(payload.get("auto_recovery_attempts") or 0),
            prepared_recovery_attempt_token=str(
                payload.get("recovery_attempt_token") or ""
            ),
            message="恢复产物已校验，将从安全断点继续",
        )


def _material_summary(
    benchmark_analysis: dict[str, Any], workspace: dict[str, Any]
) -> dict[str, Any]:
    serialized = json.dumps(benchmark_analysis, ensure_ascii=False).lower()
    assets = list(workspace.get("assets") or [])
    return {
        "talking_head": any(
            signal in serialized for signal in ("人物", "人像", "口播", "talking")
        )
        or not any(signal in serialized for signal in ("录屏", "界面", "screen")),
        "screen_recording": any(
            signal in serialized for signal in ("录屏", "界面", "ui", "screen")
        ),
        "product_shots": any(
            signal in serialized for signal in ("产品", "商品", "品牌", "product")
        ),
        "workspace_asset_count": len(assets),
        "authorized_assets": len(
            [item for item in assets if item.get("rights_confirmed") or item.get("authorized")]
        ),
        "source": "benchmark_analysis_and_local_workspace",
    }


def _persist_style_gate_artifacts(
    work_dir: Path,
    review: dict[str, Any],
    candidates: list[dict[str, Any]],
    selection: dict[str, Any] | None = None,
) -> None:
    _atomic_write_json(work_dir / "content_review.json", review)
    _atomic_write_json(work_dir / "style_candidates.json", candidates)
    _atomic_write_json(
        work_dir / "render_capabilities.json",
        {
            "primary_renderer": "HyperFrames",
            "supporting_capabilities": ["Remotion", "FFmpeg", "MoviePy", "剪映"],
            "silent_fallback_allowed": False,
            "paid_generation_blocked_until_style_confirmation": selection is None,
        },
    )
    if selection is not None:
        _atomic_write_json(work_dir / "style_selection.json", selection)


def _form_context(payload: dict[str, Any]) -> dict[str, Any]:
    """Build the selection context exclusively from the current frozen job state."""

    review = dict(payload.get("content_review") or {})
    workspace = dict(payload.get("workspace_summary") or {})
    material_summary = dict(payload.get("material_summary") or {})
    assets = payload.get("available_assets") or workspace.get("available_assets")
    if not isinstance(assets, list):
        assets = material_summary.get("available_assets") or []
    authorization_refs = payload.get("authorization_refs") or workspace.get(
        "authorization_refs"
    )
    try:
        frozen_profile_snapshot = json.loads(
            _snapshot_artifact_path(str(payload["job_id"])).read_text(encoding="utf-8")
        )
    except (KeyError, OSError, json.JSONDecodeError):
        frozen_profile_snapshot = {}
    return {
        "approved_script": {"text": str(payload.get("approved_script") or "")},
        "script_fingerprint": str(review.get("script_fingerprint") or ""),
        "content_revision": int(review.get("content_revision") or 0),
        "available_assets": list(assets) if isinstance(assets, list) else [],
        "authorization_refs": (
            list(authorization_refs) if isinstance(authorization_refs, list) else []
        ),
        "fact_asset_ids": list(payload.get("fact_asset_ids") or []),
        "digital_human_subject": str(
            payload.get("digital_human_subject")
            or workspace.get("digital_human_subject")
            or ""
        ),
        "profile_snapshot_id": str(payload.get("profile_snapshot_id") or ""),
        "profile_snapshot_sha256": str(payload.get("profile_snapshot_sha256") or ""),
        "profile_version": payload.get("profile_version"),
        "ip_id": str(payload.get("ip_id") or ""),
        "content_lane_id": str(payload.get("content_lane_id") or ""),
        "owning_one_click_job": {
            key: payload.get(key)
            for key in (
                "job_id",
                "profile_snapshot_id",
                "profile_snapshot_sha256",
                "profile_version",
                "ip_id",
                "content_lane_id",
            )
        },
        "frozen_profile_snapshot": frozen_profile_snapshot,
    }


def _persist_form_gate_artifacts(
    work_dir: Path,
    candidates: list[dict[str, Any]],
    context: dict[str, Any],
) -> None:
    _atomic_write_json(work_dir / "form_candidates.json", candidates)
    preview_dir = work_dir / "form_preview"
    revisions_dir = work_dir / "form_revisions"
    preview_dir.mkdir(parents=True, exist_ok=True)
    revisions_dir.mkdir(parents=True, exist_ok=True)
    for candidate in candidates:
        _atomic_write_json(
            preview_dir / f"{candidate['form_type']}.json",
            build_form_preview(candidate, context),
        )


def prepare_form_options(job_id: str) -> dict[str, Any]:
    """Persist local form options after a valid content confirmation."""

    payload = load_one_click_job(job_id, include_render=False)
    _require_verified_ip_snapshot(
        job_id, payload=payload, action="准备视频表现形式候选"
    )
    if payload.get("state") == "awaiting_form_selection":
        return payload
    if payload.get("state") != "awaiting_content_review":
        raise ValueError("当前任务不在内容确认关卡")
    expected_fingerprint = _validate_content_review_binding(payload)
    update_one_click_job(
        job_id,
        stage="FORM_OPTIONS_READY",
        message="内容已确认，正在准备视频表现形式候选",
        publish_allowed=False,
    )
    payload = load_one_click_job(job_id, include_render=False)
    context = _form_context(payload)
    candidates = build_form_candidates(context)
    with JOB_LOCK:
        current = load_one_click_job(job_id, include_render=False)
        if current.get("state") != "awaiting_content_review":
            raise ValueError("内容确认期间任务关卡已变更，确认已失效")
        if _validate_content_review_binding(current) != expected_fingerprint:
            raise ValueError("内容确认期间冻结内容已变更，确认已失效")
        current_context = _form_context(current)
        _persist_form_gate_artifacts(ONE_CLICK_DIR / job_id, candidates, current_context)
        current.update(
            {
                "state": "awaiting_form_selection",
                "stage": "FORM_SELECTION_REQUIRED",
                "progress": 60,
                "message": "内容已确认冻结，请选择视频表现形式",
                "resume_stage": "FORM_CONFIRMED",
                "form_candidates": candidates,
                "form_selection": None,
                "content_confirmed_at": now_iso(),
                "content_confirmed_fingerprint": expected_fingerprint,
                "publish_allowed": False,
            }
        )
        return save_one_click_job(current)


def get_form_options(job_id: str) -> dict[str, Any]:
    """Return the persisted form gate without recomputing an old catalog."""

    payload = load_one_click_job(job_id, include_render=False)
    if payload.get("stage") not in {"FORM_OPTIONS_READY", "FORM_SELECTION_REQUIRED", "FORM_CONFIRMED"}:
        raise ValueError("当前任务尚未准备视频表现形式候选")
    return payload


def refresh_form_options(job_id: str) -> dict[str, Any]:
    """Rebuild form options for the current frozen content only."""

    payload = load_one_click_job(job_id, include_render=False)
    _require_verified_ip_snapshot(
        job_id, payload=payload, action="刷新视频表现形式候选"
    )
    if payload.get("state") != "awaiting_form_selection":
        raise ValueError("当前任务不在视频表现形式选择关卡")
    _require_current_content_confirmation(payload)
    context = _form_context(payload)
    candidates = build_form_candidates(context)
    _persist_form_gate_artifacts(ONE_CLICK_DIR / job_id, candidates, context)
    return update_one_click_job(
        job_id,
        form_candidates=candidates,
        form_selection=None,
        message="已按当前冻结内容刷新视频表现形式候选，等待确认",
    )


def _form_selection_idempotency_key(
    job_id: str, selection: dict[str, Any]
) -> str:
    canonical = {
        "job_id": job_id,
        "script_fingerprint": str(selection.get("script_fingerprint") or ""),
        "content_revision": selection.get("content_revision"),
        "form_type": str(selection.get("form_type") or ""),
        "form_version": str(selection.get("form_version") or ""),
        "presentation_mode": str(selection.get("presentation_mode") or ""),
        "accepted_cost_ceiling": selection.get("accepted_cost_ceiling"),
        "expected_generation_id": str(selection.get("expected_generation_id") or ""),
    }
    encoded = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _raise_form_selection_error(validation: dict[str, Any]) -> None:
    error_code = str(validation.get("error_code") or "invalid_form_selection")
    if error_code in {"stale_script_fingerprint", "stale_content_revision"}:
        raise FormSelectionError(
            "content_version_conflict", "冻结内容版本已变化，请刷新后重新选择", 409
        )
    if error_code in {"stale_form_version", "unknown_form_candidate"}:
        raise FormSelectionError(error_code, "视频表现形式候选已变化，请刷新后重新选择", 409)
    if error_code == "insufficient_cost_ceiling":
        raise FormSelectionError(error_code, "接受的费用上限不足，不能进入付费制作流程", 422)
    raise FormSelectionError(error_code, "视频表现形式选择无效", 422)


def _confirmed_form_authority_manifest(payload: dict[str, Any]) -> AuthorityManifest:
    profile = _profile_snapshot_binding(payload)
    review = dict(payload.get("content_review") or {})
    profile_version = int(profile["profile_version"])
    content_revision = int(
        review.get("content_revision") or payload.get("content_revision") or 0
    )
    if profile_version <= 0 or content_revision <= 0:
        raise ValueError("确认形式缺少可版本化的 IP 或冻结内容权威")
    return AuthorityManifest(
        ip_profile_version=f"ip-v{profile_version}",
        fact_asset_ids=tuple(
            sorted(
                {
                    str(value).strip()
                    for value in payload.get("fact_asset_ids") or []
                    if isinstance(value, str) and value.strip()
                }
            )
        ),
        authorization_refs=tuple(
            sorted(
                {
                    str(value).strip()
                    for value in payload.get("authorization_refs") or []
                    if isinstance(value, str) and value.strip()
                }
            )
        ),
        upstream_refs=(f"script-v{content_revision}",),
    )


def select_form(
    job_id: str,
    payload: dict[str, Any],
    *,
    expected_revision: int | None = None,
) -> dict[str, Any]:
    """Confirm one revalidated form, then enter the existing style gate locally."""
    with JOB_LOCK:
        store = _existing_form_state_store(job_id)
        try:
            current = _one_click_snapshot_payload(store.read_job(job_id))
        except KeyError as error:
            raise FileNotFoundError("权威一键任务不存在") from error
        selection = dict(payload)
        idempotency_key = _form_selection_idempotency_key(job_id, selection)
        existing = dict(current.get("form_selection") or {})
        if existing.get("idempotency_key") == idempotency_key and (
            expected_revision is None
            or existing.get("confirmation_revision") == expected_revision
        ):
            return current
        requested_revision = (
            int(current["status_revision"])
            if expected_revision is None
            else expected_revision
        )
        if int(current["status_revision"]) != requested_revision:
            raise StateConflictError(
                f"job {job_id!r} is not at revision {requested_revision}"
            )
        if current.get("state") not in {
            "awaiting_form_selection",
            "awaiting_form_asset_revalidation",
        }:
            raise ValueError("当前任务不在视频表现形式选择或重验证关卡")
        current_generation_id = str(
            current.get("authority_generation_id")
            or current.get("generation_id")
            or ""
        )
        expected_generation_id = str(selection.get("expected_generation_id") or "")
        if current.get("state") == "awaiting_form_asset_revalidation" and (
            not expected_generation_id
            or expected_generation_id != current_generation_id
        ):
            raise StateConflictError("权威 generation 已变化，请刷新后重新确认")
        if (
            expected_generation_id
            and current_generation_id
            and expected_generation_id != current_generation_id
        ):
            raise StateConflictError("权威 generation 已变化，请刷新后重新确认")
        _require_verified_ip_snapshot(
            job_id, payload=current, action="确认视频表现形式"
        )
        try:
            _require_current_content_confirmation(current)
        except ValueError as error:
            raise FormSelectionError(
                "content_version_conflict", "冻结内容版本已变化，请刷新后重新选择", 409
            ) from error
        context = _form_context(current)
        validation_selection = dict(selection)
        validation_selection.pop("expected_generation_id", None)
        validation = validate_form_selection(
            validation_selection,
            list(current.get("form_candidates") or []),
            context,
        )
        if not validation.get("valid"):
            _raise_form_selection_error(validation)
        candidate = dict(validation["candidate"])
        selected = {
            "selected_by": "user",
            "selection_id": "form-selection-"
            + idempotency_key.removeprefix("sha256:")[:16],
            "idempotency_key": idempotency_key,
            "confirmation_revision": requested_revision,
            "selected_at": now_iso(),
            "form_id": candidate["form_id"],
            "form_type": candidate["form_type"],
            "form_version": candidate["form_version"],
            "presentation_mode": validation_selection["presentation_mode"],
            "accepted_cost_ceiling": validation_selection["accepted_cost_ceiling"],
            "script_fingerprint": context["script_fingerprint"],
            "content_revision": context["content_revision"],
            "rationale": str(validation_selection.get("rationale") or ""),
            "profile_snapshot": _profile_snapshot_binding(current),
        }
        if current_generation_id:
            selected["generation_id"] = current_generation_id
        work_dir = ONE_CLICK_DIR / job_id
        confirmed_payload = dict(current)
        confirmed_payload.pop("form_asset_revalidation", None)
        confirmed_payload.pop("blocking_issues", None)
        confirmed_payload.update(
            {
                "stage": "FORM_CONFIRMED",
                "form_selection": selected,
                "resume_stage": "FORM_CONFIRMED",
                "publish_allowed": False,
            }
        )
        confirmed_payload.setdefault("paid_calls", [])
        if current_generation_id:
            confirmed_snapshot = store.transition(
                job_id,
                expected_revision=requested_revision,
                status="FORM_CONFIRMED",
                payload=confirmed_payload,
            )
        else:
            confirmed_snapshot, _authority_generation = (
                store.confirm_form_with_initial_authority(
                    job_id,
                    expected_revision=requested_revision,
                    payload=confirmed_payload,
                    manifest=_confirmed_form_authority_manifest(current),
                )
            )
        store.sync_compatibility_mirror_after_commit(
            confirmed_snapshot,
            operation="form_confirmation",
            reconciliation_action="resume_confirmed_form_from_sqlite",
        )
        latest = _one_click_snapshot_payload(confirmed_snapshot)
        selected = dict(latest["form_selection"])
        style_candidates = build_style_candidates(
            dict(latest.get("copy") or {}),
            dict(latest.get("benchmark_analysis") or {}),
            dict(latest.get("material_summary") or {}),
            limit=4,
        )
        style_candidates = render_style_storyboards(
            style_candidates,
            dict(latest.get("content_review") or {}),
            work_dir / "style_previews",
        )
        _atomic_write_json(work_dir / "form_selection.json", selected)
        _atomic_write_json(
            work_dir / "form_revisions" / f"{selected['selection_id']}.json",
            selected,
        )
        _persist_style_gate_artifacts(
            work_dir,
            dict(latest.get("content_review") or {}),
            style_candidates,
        )
        latest.update(
            {
                "state": "awaiting_style_selection",
                "stage": "STYLE_SELECTION_REQUIRED",
                "progress": 61,
                "message": "视频表现形式已确认，请选择制作风格",
                "resume_stage": "FORM_CONFIRMED",
                "style_candidates": style_candidates,
                "style_selection": None,
                "style_candidate_offset": 0,
                "publish_allowed": False,
            }
        )
        return save_one_click_job(latest)


_FORM_ID_TO_TYPE = {
    "solo_talk_v1": "solo_talk",
    "ip_qa_v1": "ip_qa",
    "vlog_process_v1": "vlog_process",
    "onsite_case_comparison_v1": "onsite_case_comparison",
}
_INDEPENDENT_ASSET_TYPES = {"fact", "authorization", "source_media"}
_GENERATED_ASSET_TYPES = {
    "frozen_script",
    "speech",
    "digital_human_presenter",
    "human_video",
    "scene",
    "render",
}
_PAID_CALL_COSTS = {
    "speech_generation": 20.0,
    "digital_human_render": 100.0,
    "scene_generation": 30.0,
}


def _trimmed_form_value(payload: dict[str, Any], key: str) -> str:
    return str(payload.get(key) or "").strip()


def _form_type(selection: dict[str, Any]) -> str:
    form_type = _trimmed_form_value(selection, "form_type")
    if form_type:
        return form_type
    return _FORM_ID_TO_TYPE.get(_trimmed_form_value(selection, "form_id"), "")


def _asset_fingerprint_context(
    payload: dict[str, Any],
) -> dict[str, str]:
    review = dict(payload.get("content_review") or {})
    return {
        "content_fingerprint": _trimmed_form_value(payload, "content_fingerprint")
        or _trimmed_form_value(payload, "script_fingerprint")
        or _trimmed_form_value(review, "script_fingerprint"),
        "segment_fingerprint": _trimmed_form_value(payload, "segment_fingerprint"),
        "timing_fingerprint": _trimmed_form_value(payload, "timing_fingerprint"),
    }


def _normalized_generated_assets(job: dict[str, Any]) -> list[dict[str, Any]]:
    raw_assets = job.get("generated_assets") or []
    if not isinstance(raw_assets, list):
        raise ValueError("生成资产记录必须为列表")
    assets: list[dict[str, Any]] = []
    for raw_asset in raw_assets:
        if not isinstance(raw_asset, dict):
            raise ValueError("生成资产记录无效")
        asset = dict(raw_asset)
        asset_id = _trimmed_form_value(asset, "asset_id")
        asset_type = _trimmed_form_value(asset, "asset_type")
        if not asset_id or not asset_type:
            raise ValueError("生成资产 ID 和类型不能为空")
        asset["asset_id"] = asset_id
        asset["asset_type"] = asset_type
        assets.append(asset)
    return assets


def _asset_matches_fingerprints(
    asset: dict[str, Any],
    source: dict[str, str],
    proposed: dict[str, str],
    *,
    require_segments: bool = True,
) -> bool:
    if not _trimmed_form_value(asset, "asset_fingerprint"):
        return False
    for key in ("content_fingerprint",):
        value = _trimmed_form_value(asset, key)
        if not value or not source[key] or value != source[key] or value != proposed[key]:
            return False
    if not require_segments:
        return True
    for key in ("segment_fingerprint", "timing_fingerprint"):
        value = _trimmed_form_value(asset, key)
        if not value or not source[key] or value != source[key] or value != proposed[key]:
            return False
    return True


def _is_supported_scene(asset: dict[str, Any], form_type: str) -> bool:
    supported = asset.get("supported_form_types")
    return isinstance(supported, list) and form_type in {
        str(item).strip() for item in supported if str(item).strip()
    }


def _estimated_paid_calls(
    invalidated: list[dict[str, Any]], target_mode: str
) -> list[dict[str, Any]]:
    invalidated_types = {asset["asset_type"] for asset in invalidated}
    call_types: list[str] = []
    if "speech" in invalidated_types:
        call_types.append("speech_generation")
    if target_mode in {"digital_human", "hybrid"} and (
        "digital_human_presenter" in invalidated_types
        or "human_video" in invalidated_types
    ):
        call_types.append("digital_human_render")
    if "scene" in invalidated_types:
        call_types.append("scene_generation")
    return [
        {
            "call_type": call_type,
            "estimated_cost": _PAID_CALL_COSTS[call_type],
            "currency": "CNY",
        }
        for call_type in call_types
    ]


def analyze_form_asset_compatibility(
    job: dict[str, Any], proposed_selection: dict[str, Any]
) -> dict[str, Any]:
    """Return a fingerprint-based, side-effect-free rerender compatibility report."""

    current_selection = dict(job.get("form_selection") or {})
    source_form = _form_type(current_selection)
    target_form = _form_type(proposed_selection)
    source_mode = _trimmed_form_value(current_selection, "presentation_mode")
    target_mode = _trimmed_form_value(proposed_selection, "presentation_mode")
    if not source_form or not target_form or not source_mode or not target_mode:
        raise ValueError("当前和目标表现形式及出镜模式不能为空")

    source_fingerprints = _asset_fingerprint_context(job)
    proposed_fingerprints = {
        key: _trimmed_form_value(proposed_selection, key)
        or source_fingerprints[key]
        for key in source_fingerprints
    }
    assets = _normalized_generated_assets(job)
    reusable: list[dict[str, Any]] = []
    invalidated: list[dict[str, Any]] = []

    def retain_independent(asset: dict[str, Any]) -> bool:
        asset_type = asset["asset_type"]
        if asset_type in {"fact", "authorization"}:
            return bool(asset.get("authorized", True))
        return asset_type == "source_media"

    def add(asset: dict[str, Any], compatible: bool) -> None:
        (reusable if compatible else invalidated).append(asset)

    style_only = source_form == target_form and source_mode == target_mode
    solo_to_ip_qa = source_form == "solo_talk" and target_form == "ip_qa"
    human_to_digital = (
        source_form == target_form
        and source_mode == "human"
        and target_mode == "digital_human"
    )
    digital_to_hybrid = (
        source_form == target_form
        and source_mode == "digital_human"
        and target_mode == "hybrid"
    )
    vlog_to_case = (
        source_form == "vlog_process" and target_form == "onsite_case_comparison"
    )

    for asset in assets:
        asset_type = asset["asset_type"]
        matched = _asset_matches_fingerprints(
            asset, source_fingerprints, proposed_fingerprints
        )
        if vlog_to_case:
            add(
                asset,
                asset_type in {"fact", "authorization"}
                and retain_independent(asset)
                or (
                    asset_type == "same_condition_evidence"
                    and bool(asset.get("same_conditions"))
                ),
            )
        elif style_only:
            add(
                asset,
                retain_independent(asset)
                or (
                    asset_type in _GENERATED_ASSET_TYPES
                    and matched
                    and (asset_type != "scene" or _is_supported_scene(asset, target_form))
                ),
            )
        elif solo_to_ip_qa:
            add(
                asset,
                retain_independent(asset)
                or (
                    asset_type == "frozen_script"
                    and _asset_matches_fingerprints(
                        asset,
                        source_fingerprints,
                        proposed_fingerprints,
                        require_segments=False,
                    )
                )
                or (
                    asset_type in {"speech", "digital_human_presenter"}
                    and matched
                ),
            )
        elif human_to_digital:
            add(
                asset,
                retain_independent(asset)
                or (
                    asset_type in {"frozen_script", "speech", "scene"}
                    and matched
                    and (asset_type != "scene" or _is_supported_scene(asset, target_form))
                ),
            )
        elif digital_to_hybrid:
            add(
                asset,
                retain_independent(asset)
                or (
                    asset_type in _GENERATED_ASSET_TYPES
                    and matched
                    and (asset_type != "scene" or _is_supported_scene(asset, target_form))
                ),
            )
        else:
            add(asset, retain_independent(asset))

    new_paid_calls = _estimated_paid_calls(invalidated, target_mode)
    amount = round(sum(item["estimated_cost"] for item in new_paid_calls), 2)
    return {
        "reusable_asset_ids": [asset["asset_id"] for asset in reusable],
        "invalidated_asset_ids": [asset["asset_id"] for asset in invalidated],
        "new_paid_calls": new_paid_calls,
        "estimated_incremental_cost": {
            "currency": "CNY",
            "amount": amount,
            "breakdown": {
                item["call_type"]: item["estimated_cost"]
                for item in new_paid_calls
            },
        },
        "confirmation_required": bool(new_paid_calls),
    }


def _form_rerender_idempotency_key(
    job_id: str,
    selection: dict[str, Any],
    job: dict[str, Any],
    accepted_ceiling: object,
) -> str:
    source_assets = [
        {
            "asset_id": asset["asset_id"],
            "asset_fingerprint": _trimmed_form_value(asset, "asset_fingerprint"),
        }
        for asset in _normalized_generated_assets(job)
    ]
    canonical = {
        "job_id": job_id,
        "form_type": _form_type(selection),
        "form_version": _trimmed_form_value(selection, "form_version"),
        "presentation_mode": _trimmed_form_value(selection, "presentation_mode"),
        "style_id": _trimmed_form_value(selection, "style_id"),
        "fingerprints": _asset_fingerprint_context(job),
        "source_assets": sorted(source_assets, key=lambda item: item["asset_id"]),
        "accepted_incremental_cost_ceiling": accepted_ceiling,
    }
    encoded = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _execute_confirmed_incremental_paid_calls(
    job_id: str, _analysis: dict[str, Any]
) -> None:
    """Submit the already-deduplicated confirmed rerender to the existing worker."""

    raise RuntimeError("增量付费调用必须通过受限 outbox dispatcher 提交")


def rerender_with_form(job_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Persist analysis first; only a confirmed, capped request may start paid work."""

    selection = {
        key: value
        for key, value in dict(payload).items()
        if key not in {"confirm_incremental_cost", "accepted_incremental_cost_ceiling"}
    }
    confirmed = bool(payload.get("confirm_incremental_cost"))
    with JOB_LOCK:
        current = load_one_click_job(job_id, include_render=False)
        analysis = analyze_form_asset_compatibility(current, selection)
        work_dir = ONE_CLICK_DIR / job_id
        _atomic_write_json(work_dir / "asset_compatibility.json", analysis)
        if analysis["confirmation_required"] and not confirmed:
            return update_one_click_job(
                job_id,
                state="awaiting_form_rerender_confirmation",
                stage="FORM_RERENDER_COST_CONFIRMATION",
                message="表现形式变更会产生增量费用，请确认费用上限后继续",
                asset_compatibility=analysis,
                confirmation_required=True,
                publish_allowed=False,
            )

        ceiling = payload.get("accepted_incremental_cost_ceiling")
        try:
            accepted_ceiling = float(ceiling)
        except (TypeError, ValueError):
            accepted_ceiling = -1.0
        estimated = float(analysis["estimated_incremental_cost"]["amount"])
        if analysis["confirmation_required"] and accepted_ceiling < estimated:
            raise ValueError("接受的增量费用上限不足，不能执行付费调用")
        if not confirmed and analysis["confirmation_required"]:
            raise ValueError("增量费用尚未确认")

        idempotency_key = _form_rerender_idempotency_key(
            job_id, selection, current, ceiling
        )
        if current.get("rerender_idempotency_key") == idempotency_key:
            return current
        selected = {
            **dict(current.get("form_selection") or {}),
            **selection,
            "selected_by": "user",
            "selected_at": now_iso(),
            "rerender_idempotency_key": idempotency_key,
            "accepted_incremental_cost_ceiling": accepted_ceiling,
        }
        result = update_one_click_job(
            job_id,
            state="queued",
            stage="FORM_RERENDER_CONFIRMED",
            message="表现形式与增量费用已确认，正在按新的资产计划制作",
            form_selection=selected,
            rerender_only=False,
            rerender_idempotency_key=idempotency_key,
            asset_compatibility=analysis,
            confirmation_required=False,
            incremental_paid_calls=analysis["new_paid_calls"],
            publish_allowed=False,
        )
    _execute_confirmed_incremental_paid_calls(job_id, analysis)
    return result


# The definitions below intentionally supersede the first Task 7 draft above.
# They retain the public API while enforcing the persisted two-phase protocol.
_PAID_CALL_CATALOG: dict[str, tuple[str, Decimal]] = {
    "speech": ("speech_generation", Decimal("20.00")),
    "digital_human_presenter": ("digital_human_render", Decimal("100.00")),
    "scene": ("scene_generation", Decimal("30.00")),
}
_OUTBOX_ALLOWED_CALL_TYPES = {
    "speech_generation",
    "digital_human_render",
    "scene_generation",
}


def _canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _target_fingerprints(selection: dict[str, Any]) -> dict[str, str]:
    raw = selection.get("expected_asset_fingerprints") or {}
    if not isinstance(raw, dict):
        raise ValueError("目标资产指纹必须为对象")
    fingerprints: dict[str, str] = {}
    for asset_id, fingerprint in raw.items():
        normalized_id = str(asset_id or "").strip()
        normalized_fingerprint = str(fingerprint or "").strip()
        if not normalized_id or not normalized_fingerprint:
            raise ValueError("目标资产 ID 和指纹不能为空")
        fingerprints[normalized_id] = normalized_fingerprint
    return fingerprints


def _strict_independent_asset(asset: dict[str, Any]) -> bool:
    return asset.get("valid") is True and asset.get("authorized") is True


def _safe_asset_matches(
    asset: dict[str, Any],
    source: dict[str, str],
    proposed: dict[str, str],
    expected_asset_fingerprints: dict[str, str],
    *,
    require_segments: bool = True,
) -> bool:
    asset_id = _trimmed_form_value(asset, "asset_id")
    expected = expected_asset_fingerprints.get(asset_id, "")
    if not expected or _trimmed_form_value(asset, "asset_fingerprint") != expected:
        return False
    for key in ("content_fingerprint",):
        actual = _trimmed_form_value(asset, key)
        if not actual or actual != source[key] or actual != proposed[key]:
            return False
    if require_segments:
        for key in ("segment_fingerprint", "timing_fingerprint"):
            actual = _trimmed_form_value(asset, key)
            if not actual or actual != source[key] or actual != proposed[key]:
                return False
    return True


def _safe_scene_matches(
    asset: dict[str, Any], selection: dict[str, Any], form_type: str
) -> bool:
    if not _is_supported_scene(asset, form_type):
        return False
    style_id = _trimmed_form_value(selection, "style_id")
    supported_styles = asset.get("supported_style_ids")
    return bool(style_id) and isinstance(supported_styles, list) and style_id in {
        str(item).strip() for item in supported_styles if str(item).strip()
    }


def _target_asset_requirements(selection: dict[str, Any]) -> list[tuple[str, int]]:
    raw = selection.get("target_asset_requirements")
    if raw is None:
        mode = _trimmed_form_value(selection, "presentation_mode")
        requirements = [("speech", 1), ("scene", 1)]
        if mode in {"digital_human", "hybrid"}:
            requirements.append(("digital_human_presenter", 1))
        return requirements
    if not isinstance(raw, list) or not raw:
        raise ValueError("目标所需资产清单不能为空")
    requirements: list[tuple[str, int]] = []
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("目标所需资产记录无效")
        asset_type = _trimmed_form_value(item, "asset_type")
        count = item.get("count")
        if not asset_type or isinstance(count, bool) or not isinstance(count, int) or count < 1:
            raise ValueError("目标所需资产类型和数量无效")
        requirements.append((asset_type, count))
    return requirements


def _planned_paid_calls(
    selection: dict[str, Any], reusable: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], bool]:
    reusable_counts: dict[str, int] = {}
    for asset in reusable:
        asset_type = asset["asset_type"]
        reusable_counts[asset_type] = reusable_counts.get(asset_type, 0) + 1
    calls: list[dict[str, Any]] = []
    configured = True
    target_seed = _canonical_json(selection)
    for asset_type, required_count in _target_asset_requirements(selection):
        covered = min(required_count, reusable_counts.get(asset_type, 0))
        reusable_counts[asset_type] = max(0, reusable_counts.get(asset_type, 0) - covered)
        call_config = _PAID_CALL_CATALOG.get(asset_type)
        for index in range(required_count - covered):
            call_type, max_cost = call_config if call_config else (asset_type, None)
            configured = configured and max_cost is not None
            call_seed = f"{target_seed}:{asset_type}:{index}"
            call_id = "call-" + hashlib.sha256(call_seed.encode("utf-8")).hexdigest()[:20]
            calls.append(
                {
                    "call_id": call_id,
                    "type": call_type,
                    "count": 1,
                    "max_cost": format(max_cost, ".2f") if max_cost is not None else None,
                    "provider_idempotency_key": "provider-"
                    + hashlib.sha256(("provider:" + call_seed).encode("utf-8")).hexdigest(),
                }
            )
    return calls, configured


def _analyze_form_asset_compatibility_round_one(
    job: dict[str, Any], proposed_selection: dict[str, Any]
) -> dict[str, Any]:
    """Analyze only; all reuse requires an explicit target fingerprint contract."""

    current = dict(job.get("form_selection") or {})
    source_form, target_form = _form_type(current), _form_type(proposed_selection)
    source_version = _trimmed_form_value(current, "form_version")
    target_version = _trimmed_form_value(proposed_selection, "form_version")
    source_mode = _trimmed_form_value(current, "presentation_mode")
    target_mode = _trimmed_form_value(proposed_selection, "presentation_mode")
    if not all((source_form, target_form, source_version, target_version, source_mode, target_mode)):
        raise ValueError("当前和目标表现形式、版本及出镜模式不能为空")
    source_fingerprints = _asset_fingerprint_context(job)
    target_fingerprints = {
        key: _trimmed_form_value(proposed_selection, key) or source_fingerprints[key]
        for key in source_fingerprints
    }
    expected_fingerprints = _target_fingerprints(proposed_selection)
    assets = _normalized_generated_assets(job)
    reusable: list[dict[str, Any]] = []
    invalidated: list[dict[str, Any]] = []
    fingerprints_equal = source_fingerprints == target_fingerprints
    same_form = source_form == target_form and source_version == target_version
    matrix_forms = {"solo_talk", "ip_qa", "vlog_process", "onsite_case_comparison"}
    style_only = (
        source_form in matrix_forms
        and source_version == target_version == "1.0.0"
        and same_form
        and source_mode == target_mode
        and source_mode in {"human", "digital_human", "hybrid"}
        and fingerprints_equal
    )
    solo_to_ip_qa = (
        (source_form, source_version, source_mode)
        == ("solo_talk", "1.0.0", "digital_human")
        and (target_form, target_version, target_mode)
        == ("ip_qa", "1.0.0", "digital_human")
    )
    explicit_forms = matrix_forms
    human_to_digital = (
        source_form in explicit_forms
        and source_version == target_version == "1.0.0"
        and source_form == target_form
        and (source_mode, target_mode) == ("human", "digital_human")
    )
    digital_to_hybrid = (
        source_form in explicit_forms
        and source_version == target_version == "1.0.0"
        and source_form == target_form
        and (source_mode, target_mode) == ("digital_human", "hybrid")
    )
    vlog_to_case = (
        source_form == "vlog_process"
        and target_form == "onsite_case_comparison"
        and source_version == target_version == "1.0.0"
        and source_mode == target_mode
        and source_mode in {"human", "digital_human", "hybrid"}
    )
    for asset in assets:
        asset_type = asset["asset_type"]
        independent = asset_type in _INDEPENDENT_ASSET_TYPES and _strict_independent_asset(asset)
        matched = _safe_asset_matches(
            asset, source_fingerprints, target_fingerprints, expected_fingerprints
        )
        compatible = independent
        if not independent and style_only:
            compatible = asset_type in {"frozen_script", "speech", "digital_human_presenter"} and matched
            if asset_type == "scene":
                compatible = matched and _safe_scene_matches(asset, proposed_selection, target_form)
        elif not independent and solo_to_ip_qa:
            compatible = (
                asset_type == "frozen_script"
                and _safe_asset_matches(asset, source_fingerprints, target_fingerprints, expected_fingerprints, require_segments=False)
            ) or (asset_type in {"speech", "digital_human_presenter"} and matched)
        elif not independent and human_to_digital:
            compatible = asset_type in {"frozen_script", "speech"} and matched
        elif not independent and digital_to_hybrid:
            compatible = asset_type == "digital_human_presenter" and matched
        elif not independent and vlog_to_case:
            compatible = asset_type == "same_condition_evidence" and asset.get("valid") is True and asset.get("authorized") is True and asset.get("same_conditions") is True
        (reusable if compatible else invalidated).append(asset)
    new_paid_calls, costs_configured = _planned_paid_calls(proposed_selection, reusable)
    amount = (
        sum((Decimal(str(call["max_cost"])) for call in new_paid_calls if call["max_cost"] is not None), Decimal("0"))
        if costs_configured
        else None
    )
    return {
        "reusable_asset_ids": [asset["asset_id"] for asset in reusable],
        "invalidated_asset_ids": [asset["asset_id"] for asset in invalidated],
        "new_paid_calls": new_paid_calls,
        "estimated_incremental_cost": {
            "currency": "CNY",
            "amount": format(amount, ".2f") if amount is not None else None,
            "breakdown": {
                call["type"]: str(
                    sum(Decimal(str(item["max_cost"])) for item in new_paid_calls if item["type"] == call["type"] and item["max_cost"] is not None)
                )
                for call in new_paid_calls
            },
            "costs_configured": costs_configured,
        },
        "confirmation_required": bool(new_paid_calls),
    }


def _normalized_ceiling(value: object) -> str:
    if isinstance(value, bool):
        raise ValueError("费用上限必须是有限金额")
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError("费用上限必须是有限金额") from None
    if not amount.is_finite() or amount < 0 or amount.as_tuple().exponent < -2:
        raise ValueError("费用上限必须是最多两位小数的有限金额")
    return format(amount.quantize(Decimal("0.01")), ".2f")


def _analysis_digest(selection: dict[str, Any], analysis: dict[str, Any]) -> str:
    return "sha256:" + hashlib.sha256(
        _canonical_json({"selection": selection, "analysis": analysis}).encode("utf-8")
    ).hexdigest()


def _form_rerender_idempotency_key(
    job_id: str, selection: dict[str, Any], analysis_digest: str, ceiling: str
) -> str:
    return "sha256:" + hashlib.sha256(
        _canonical_json(
            {
                "job_id": job_id,
                "analysis_digest": analysis_digest,
                "target_selection": selection,
                "accepted_incremental_cost_ceiling": ceiling,
            }
        ).encode("utf-8")
    ).hexdigest()


def _outbox_dir(job_id: str) -> Path:
    path = ONE_CLICK_DIR / job_id / "incremental_paid_outbox"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _dispatch_incremental_paid_call(_job_id: str, call: dict[str, Any]) -> dict[str, Any]:
    if call.get("type") not in _OUTBOX_ALLOWED_CALL_TYPES:
        raise ValueError("增量付费调用类型不在允许清单中")
    # Provider adapters must consume provider_idempotency_key; no broad pipeline is allowed here.
    return {"provider_idempotency_key": call["provider_idempotency_key"], "submitted": True}


def recover_pending_form_rerender_calls(job_id: str) -> list[str]:
    payload = load_one_click_job(job_id, include_render=False)
    _require_verified_ip_snapshot(
        job_id, payload=payload, action="提交待处理增量付费调用"
    )
    ceiling = _normalized_ceiling(payload.get("accepted_incremental_cost_ceiling"))
    submitted: list[str] = []
    entries = [
        (path, json.loads(path.read_text(encoding="utf-8")))
        for path in sorted(_outbox_dir(job_id).glob("*.json"))
    ]
    total = sum(
        (
            Decimal(str((entry.get("call") or {}).get("max_cost")))
            * int((entry.get("call") or {}).get("count") or 0)
            for _, entry in entries
        ),
        Decimal("0"),
    )
    if total > Decimal(ceiling):
        raise ValueError("增量付费调用超过已接受的费用上限")
    for path, entry in entries:
        if entry.get("state") == "submitted":
            continue
        call = dict(entry.get("call") or {})
        if call.get("type") not in _OUTBOX_ALLOWED_CALL_TYPES:
            raise ValueError("增量付费调用类型不在允许清单中")
        claim_path = path.with_suffix(".claim")
        try:
            claim_path.open("x", encoding="utf-8").write("claimed")
        except FileExistsError:
            # Provider idempotency makes a recovered claimed call safe to retry.
            pass
        receipt = _dispatch_incremental_paid_call(job_id, call)
        _atomic_write_json(path, {**entry, "state": "submitted", "receipt": receipt})
        submitted.append(str(call["call_id"]))
    return submitted


def rerender_with_form(job_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Enforce immutable analysis confirmation, then dispatch only durable outbox calls."""

    controls = {"confirm_incremental_cost", "accepted_incremental_cost_ceiling", "analysis_id"}
    selection = {key: value for key, value in dict(payload).items() if key not in controls}
    with JOB_LOCK:
        current = load_one_click_job(job_id, include_render=False)
        work_dir = ONE_CLICK_DIR / job_id
        if current.get("stage") == "FORM_RERENDER_DISPATCHING" and current.get(
            "rerender_idempotency_key"
        ):
            return current
        if current.get("state") != "awaiting_form_rerender_confirmation":
            analysis = analyze_form_asset_compatibility(current, selection)
            analysis_id = "analysis-" + uuid.uuid4().hex
            digest = _analysis_digest(selection, analysis)
            envelope = {"analysis_id": analysis_id, "analysis_digest": digest, "target_selection": selection, "analysis": analysis}
            _atomic_write_json(work_dir / "asset_compatibility.json", envelope)
            return update_one_click_job(
                job_id,
                state="awaiting_form_rerender_confirmation",
                stage="FORM_RERENDER_COST_CONFIRMATION",
                asset_compatibility=analysis,
                form_rerender_analysis_id=analysis_id,
                form_rerender_analysis_digest=digest,
                form_rerender_target_selection=selection,
                confirmation_required=True,
                publish_allowed=False,
                message="已生成不可变增量费用分析，请确认后继续",
            )
        if current.get("stage") != "FORM_RERENDER_COST_CONFIRMATION":
            raise ValueError("当前任务不在表现形式增量费用确认关卡")
        if payload.get("confirm_incremental_cost") is not True:
            raise ValueError("必须以 literal True 确认增量费用")
        persisted = json.loads((work_dir / "asset_compatibility.json").read_text(encoding="utf-8"))
        analysis = dict(persisted.get("analysis") or {})
        analysis_id = str(persisted.get("analysis_id") or "").strip()
        digest = str(persisted.get("analysis_digest") or "").strip()
        if not analysis_id or not digest or payload.get("analysis_id") != analysis_id:
            raise ValueError("分析 ID 不匹配，请重新查看增量费用分析")
        if _analysis_digest(dict(persisted.get("target_selection") or {}), analysis) != digest:
            raise ValueError("增量费用分析摘要校验失败")
        if _canonical_json(selection) != _canonical_json(persisted.get("target_selection") or {}):
            raise ValueError("确认请求不得更改已分析的表现形式选择")
        ceiling = _normalized_ceiling(payload.get("accepted_incremental_cost_ceiling"))
        estimated = analysis.get("estimated_incremental_cost") or {}
        if estimated.get("costs_configured") is not True or estimated.get("amount") is None:
            raise ValueError("增量费用缺少完整成本配置，不能确认")
        calls = list(analysis.get("new_paid_calls") or [])
        total = sum((Decimal(str(call.get("max_cost"))) * int(call.get("count") or 0) for call in calls), Decimal("0"))
        if total != Decimal(str(estimated["amount"])) or total > Decimal(ceiling):
            raise ValueError("增量付费调用超过已接受的费用上限")
        key = _form_rerender_idempotency_key(job_id, selection, digest, ceiling)
        if current.get("rerender_idempotency_key") == key:
            return current
        outbox = _outbox_dir(job_id)
        for call in calls:
            if call.get("type") not in _OUTBOX_ALLOWED_CALL_TYPES:
                raise ValueError("增量付费调用类型不在允许清单中")
            _atomic_write_json(outbox / f"{call['call_id']}.json", {"state": "pending", "analysis_id": analysis_id, "call": call})
        result = update_one_click_job(
            job_id,
            state="form_rerender_dispatching",
            stage="FORM_RERENDER_DISPATCHING",
            rerender_idempotency_key=key,
            accepted_incremental_cost_ceiling=ceiling,
            confirmation_required=False,
            incremental_paid_calls=calls,
            publish_allowed=False,
        )
        confirmation_claim = work_dir / f"form-rerender-{analysis_id}.claim"
        try:
            with confirmation_claim.open("x", encoding="utf-8") as claim:
                claim.write(key)
        except FileExistsError:
            return result
    recover_pending_form_rerender_calls(job_id)
    return result


# Round-two hardening: server-derived requirements, durable anchors, and adapters.
OUTBOX_CLAIM_TTL_SECONDS = 300
PAID_CALL_ADAPTERS: dict[str, Callable[[dict[str, Any], str], dict[str, Any]]] = {}


def _persisted_target_candidates(
    job: dict[str, Any], selection: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    form_type = _form_type(selection)
    version = _trimmed_form_value(selection, "form_version")
    mode = _trimmed_form_value(selection, "presentation_mode")
    form_candidate = next(
        (
            dict(item)
            for item in list(job.get("form_candidates") or [])
            if isinstance(item, dict)
            and _form_type(item) == form_type
            and _trimmed_form_value(item, "form_version") == version
            and any(
                isinstance(option, dict)
                and _trimmed_form_value(option, "mode") == mode
                and option.get("available") is True
                for option in list(item.get("presentation_modes") or [])
            )
        ),
        None,
    )
    if form_candidate is None:
        raise ValueError("目标表现形式不在当前持久化候选中")
    style_id = _trimmed_form_value(selection, "style_id")
    style_version = _trimmed_form_value(selection, "style_version")
    style_candidate = None
    if style_id or style_version:
        style_candidate = next(
            (
                dict(item)
                for item in list(job.get("style_candidates") or [])
                if isinstance(item, dict)
                and _trimmed_form_value(item, "style_id") == style_id
                and _trimmed_form_value(item, "style_version") == style_version
            ),
            None,
        )
        if style_candidate is None:
            raise ValueError("目标风格不在当前持久化候选中")
    return form_candidate, style_candidate


def _server_target_asset_requirements(
    job: dict[str, Any], selection: dict[str, Any]
) -> list[tuple[str, int]]:
    form_candidate, style_candidate = _persisted_target_candidates(job, selection)
    requirements = list(form_candidate.get("paid_asset_requirements") or [])
    if style_candidate is not None:
        requirements.extend(list(style_candidate.get("paid_capabilities") or []))
    counts: dict[str, int] = {}
    for item in requirements:
        if not isinstance(item, dict):
            raise ValueError("服务器目标资产需求无效")
        asset_type = _trimmed_form_value(item, "asset_type")
        count = item.get("count")
        if not asset_type or isinstance(count, bool) or not isinstance(count, int) or count < 1:
            raise ValueError("服务器目标资产需求无效")
        counts[asset_type] = counts.get(asset_type, 0) + count
    return sorted(counts.items())


_TARGET_SELECTION_FIELDS = {
    "form_type", "form_version", "presentation_mode", "style_id",
    "style_version", "content_fingerprint", "segment_fingerprint",
    "timing_fingerprint", "expected_asset_fingerprints",
}


def _normalized_target_selection(job: dict[str, Any], selection: dict[str, Any]) -> dict[str, Any]:
    if set(selection) - _TARGET_SELECTION_FIELDS:
        raise ValueError("目标选择包含未知字段")
    source = _asset_fingerprint_context(job)
    expected_asset_fingerprints = _target_fingerprints(selection)
    source_asset_ids = {
        asset["asset_id"] for asset in _normalized_generated_assets(job)
    }
    if set(expected_asset_fingerprints) - source_asset_ids:
        raise ValueError("目标资产指纹包含不存在的资产 ID")
    normalized = {
        "form_type": _form_type(selection),
        "form_version": _trimmed_form_value(selection, "form_version"),
        "presentation_mode": _trimmed_form_value(selection, "presentation_mode"),
        "style_id": _trimmed_form_value(selection, "style_id"),
        "style_version": _trimmed_form_value(selection, "style_version"),
        "content_fingerprint": _trimmed_form_value(selection, "content_fingerprint") or source["content_fingerprint"],
        "segment_fingerprint": _trimmed_form_value(selection, "segment_fingerprint") or source["segment_fingerprint"],
        "timing_fingerprint": _trimmed_form_value(selection, "timing_fingerprint") or source["timing_fingerprint"],
        "expected_asset_fingerprints": expected_asset_fingerprints,
    }
    if not all(normalized[key] for key in ("form_type", "form_version", "presentation_mode")):
        raise ValueError("目标选择字段不完整")
    _persisted_target_candidates(job, normalized)
    return normalized


def _source_snapshot(job: dict[str, Any]) -> dict[str, Any]:
    assets = _normalized_generated_assets(job)
    return {
        "fingerprints": _asset_fingerprint_context(job),
        "assets": sorted(
            [
                {
                    "asset_id": asset["asset_id"],
                    "asset_fingerprint": _trimmed_form_value(asset, "asset_fingerprint"),
                }
                for asset in assets
            ],
            key=lambda item: item["asset_id"],
        ),
    }


def _source_snapshot_digest(job: dict[str, Any]) -> str:
    return "sha256:" + hashlib.sha256(_canonical_json(_source_snapshot(job)).encode("utf-8")).hexdigest()


def _planned_paid_calls(
    job: dict[str, Any], selection: dict[str, Any] | list[dict[str, Any]], reusable: list[dict[str, Any]] | None = None
) -> tuple[list[dict[str, Any]], bool]:
    if reusable is None:
        # The round-one compatibility layer supplies only reuse decisions.
        # Round two always replaces this placeholder with the trusted server plan.
        return [], True
    if not isinstance(selection, dict):
        raise ValueError("目标表现形式选择无效")
    reusable_counts: dict[str, int] = {}
    for asset in reusable:
        reusable_counts[asset["asset_type"]] = reusable_counts.get(asset["asset_type"], 0) + 1
    source_digest = _source_snapshot_digest(job)
    requirements = _server_target_asset_requirements(job, selection)
    target_digest = "sha256:" + hashlib.sha256(
        _canonical_json({"target": selection, "server_plan": requirements}).encode("utf-8")
    ).hexdigest()
    job_identity = str(job.get("job_id") or "analysis").strip()
    calls: list[dict[str, Any]] = []
    configured = True
    for asset_type, required_count in requirements:
        covered = min(required_count, reusable_counts.get(asset_type, 0))
        reusable_counts[asset_type] = reusable_counts.get(asset_type, 0) - covered
        config = _PAID_CALL_CATALOG.get(asset_type)
        for index in range(required_count - covered):
            call_type, cost = config if config else (asset_type, None)
            configured = configured and cost is not None
            seed = f"{job_identity}:{source_digest}:{target_digest}:{call_type}:{index}"
            calls.append(
                {
                    "call_id": "call-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:20],
                    "type": call_type,
                    "count": 1,
                    "max_cost": format(cost, ".2f") if cost is not None else None,
                    "provider_idempotency_key": "provider-" + hashlib.sha256(("provider:" + seed).encode("utf-8")).hexdigest(),
                }
            )
    return calls, configured


def analyze_form_asset_compatibility(
    job: dict[str, Any], proposed_selection: dict[str, Any]
) -> dict[str, Any]:
    # Reuse policy remains the prior explicit analysis; only call planning is replaced.
    proposed_selection = _normalized_target_selection(job, proposed_selection)
    base = _analyze_form_asset_compatibility_round_one(job, proposed_selection)
    reusable_ids = set(base["reusable_asset_ids"])
    reusable = [asset for asset in _normalized_generated_assets(job) if asset["asset_id"] in reusable_ids]
    calls, configured = _planned_paid_calls(job, proposed_selection, reusable)
    amount = (
        sum((Decimal(str(call["max_cost"])) for call in calls if call["max_cost"] is not None), Decimal("0"))
        if configured
        else None
    )
    return {
        **base,
        "new_paid_calls": calls,
        "estimated_incremental_cost": {
            "currency": "CNY",
            "amount": format(amount, ".2f") if amount is not None else None,
            "breakdown": {},
            "costs_configured": configured,
        },
        "confirmation_required": bool(calls),
    }


def _dispatch_incremental_paid_call(job_id: str, call: dict[str, Any]) -> dict[str, Any]:
    _require_verified_ip_snapshot(job_id, action="提交增量付费调用")
    adapter = PAID_CALL_ADAPTERS.get(str(call.get("type") or ""))
    if adapter is None:
        return {"state": "adapter_required"}
    receipt = adapter(call, str(call["provider_idempotency_key"]))
    receipt_id = str((receipt or {}).get("provider_receipt_id") or "").strip()
    return {"state": "submitted", "provider_receipt_id": receipt_id} if receipt_id else {"state": "adapter_required"}


def _claim_outbox_call(path: Path, owner: str) -> bool:
    claim = path.with_suffix(".claim")
    lock_path = path.with_suffix(".lock")
    now = time.time()
    payload = {"owner": owner, "claimed_at": now}
    with lock_path.open("a+", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            if claim.exists():
                existing = json.loads(claim.read_text(encoding="utf-8"))
                if now - float(existing.get("claimed_at") or 0) <= OUTBOX_CLAIM_TTL_SECONDS:
                    return False
            _atomic_write_json(claim, payload)
            return True
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _outbox_dir(job_id: str, analysis_id: str = "") -> Path:
    path = ONE_CLICK_DIR / job_id / "incremental_paid_outbox" / (analysis_id or "legacy")
    path.mkdir(parents=True, exist_ok=True)
    return path


def recover_pending_form_rerender_calls(job_id: str) -> list[str]:
    payload = load_one_click_job(job_id, include_render=False)
    _require_verified_ip_snapshot(
        job_id, payload=payload, action="提交待处理增量付费调用"
    )
    ceiling = _normalized_ceiling(payload.get("accepted_incremental_cost_ceiling"))
    analysis_id = str(payload.get("form_rerender_analysis_id") or "").strip()
    entries = [(path, json.loads(path.read_text(encoding="utf-8"))) for path in sorted(_outbox_dir(job_id, analysis_id).glob("*.json"))]
    total = sum((Decimal(str((entry.get("call") or {}).get("max_cost"))) for _, entry in entries), Decimal("0"))
    if total > Decimal(ceiling):
        raise ValueError("增量付费调用超过已接受的费用上限")
    submitted: list[str] = []
    owner = uuid.uuid4().hex
    for path, entry in entries:
        if entry.get("state") == "submitted" or not _claim_outbox_call(path, owner):
            continue
        call = dict(entry.get("call") or {})
        receipt = _dispatch_incremental_paid_call(job_id, call)
        if receipt.get("state") == "submitted":
            _atomic_write_json(path, {**entry, "state": "submitted", "receipt": receipt})
            submitted.append(str(call["call_id"]))
        else:
            _atomic_write_json(path, {**entry, "state": "pending", "adapter_required": True})
            path.with_suffix(".claim").unlink(missing_ok=True)
    if entries and all(json.loads(path.read_text(encoding="utf-8")).get("state") == "submitted" for path, _ in entries):
        update_one_click_job(job_id, state="queued", stage="FORM_RERENDER_SUBMITTED", message="增量付费调用已提交")
    return submitted


def _start_form_rerender_analysis(
    job_id: str,
    current: dict[str, Any],
    selection: dict[str, Any],
    work_dir: Path,
) -> dict[str, Any]:
    analysis = analyze_form_asset_compatibility(current, selection)
    source_digest = _source_snapshot_digest(current)
    version = int(current.get("form_rerender_analysis_version") or 0) + 1
    analysis_id = "analysis-" + uuid.uuid4().hex
    digest = _analysis_digest(selection, analysis)
    envelope = {
        "analysis_id": analysis_id,
        "analysis_digest": digest,
        "target_selection": selection,
        "source_snapshot_digest": source_digest,
        "version": version,
        "analysis": analysis,
    }
    _atomic_write_json(work_dir / "asset_compatibility.json", envelope)
    confirmation_required = bool(analysis["new_paid_calls"])
    return update_one_click_job(
        job_id,
        state=("awaiting_form_rerender_confirmation" if confirmation_required else "queued"),
        stage=("FORM_RERENDER_COST_CONFIRMATION" if confirmation_required else "FORM_RERENDER_READY"),
        asset_compatibility=analysis,
        form_rerender_analysis_id=analysis_id,
        form_rerender_analysis_digest=digest,
        form_rerender_target_selection=selection,
        form_rerender_source_snapshot_digest=source_digest,
        form_rerender_analysis_version=version,
        rerender_idempotency_key=None,
        accepted_incremental_cost_ceiling=None,
        incremental_paid_calls=[],
        confirmation_required=confirmation_required,
        publish_allowed=False,
    )


def _is_current_form_rerender_replay(
    job_id: str,
    current: dict[str, Any],
    payload: dict[str, Any],
    selection: dict[str, Any],
) -> bool:
    if current.get("stage") not in {
        "FORM_RERENDER_DISPATCHING",
        "FORM_RERENDER_SUBMITTED",
    }:
        return False
    if (
        payload.get("confirm_incremental_cost") is not True
        or payload.get("analysis_id") != current.get("form_rerender_analysis_id")
        or _canonical_json(selection)
        != _canonical_json(current.get("form_rerender_target_selection") or {})
        or _source_snapshot_digest(current)
        != current.get("form_rerender_source_snapshot_digest")
    ):
        return False
    ceiling = _normalized_ceiling(payload.get("accepted_incremental_cost_ceiling"))
    if ceiling != current.get("accepted_incremental_cost_ceiling"):
        return False
    expected_key = _form_rerender_idempotency_key(
        job_id,
        {"source_snapshot": _source_snapshot(current), "target": selection},
        str(current.get("form_rerender_analysis_digest") or ""),
        ceiling,
    )
    return bool(expected_key == current.get("rerender_idempotency_key"))


def rerender_with_form(job_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    controls = {"confirm_incremental_cost", "accepted_incremental_cost_ceiling", "analysis_id"}
    raw_selection = {key: value for key, value in dict(payload).items() if key not in controls}
    dispatching = False
    with JOB_LOCK:
        current = load_one_click_job(job_id, include_render=False)
        _require_verified_ip_snapshot(
            job_id, payload=current, action="执行表现形式重渲染"
        )
        work_dir = ONE_CLICK_DIR / job_id
        selection = _normalized_target_selection(current, raw_selection)
        replay = _is_current_form_rerender_replay(
            job_id, current, payload, selection
        )
        if replay:
            if current.get("stage") == "FORM_RERENDER_SUBMITTED":
                return current
            dispatching = True
            result = current
        elif current.get("stage") == "FORM_RERENDER_DISPATCHING":
            raise ValueError("当前增量付费调用正在提交，确认请求不匹配")
        elif current.get("stage") == "FORM_RERENDER_SUBMITTED":
            return _start_form_rerender_analysis(
                job_id, current, selection, work_dir
            )
        elif current.get("state") != "awaiting_form_rerender_confirmation":
            return _start_form_rerender_analysis(
                job_id, current, selection, work_dir
            )
        else:
            if current.get("stage") != "FORM_RERENDER_COST_CONFIRMATION" or payload.get("confirm_incremental_cost") is not True:
                raise ValueError("当前任务不在表现形式增量费用确认关卡")
            envelope = json.loads((work_dir / "asset_compatibility.json").read_text(encoding="utf-8"))
            anchored = ("analysis_id", "analysis_digest", "target_selection", "source_snapshot_digest", "version")
            if any(envelope.get(key) != current.get("form_rerender_" + ("analysis_id" if key == "analysis_id" else "analysis_digest" if key == "analysis_digest" else "target_selection" if key == "target_selection" else "source_snapshot_digest" if key == "source_snapshot_digest" else "analysis_version")) for key in anchored) or payload.get("analysis_id") != envelope.get("analysis_id") or _canonical_json(selection) != _canonical_json(envelope.get("target_selection") or {}):
                raise ValueError("分析锚点不匹配")
            if _analysis_digest(dict(envelope.get("target_selection") or {}), dict(envelope.get("analysis") or {})) != current.get("form_rerender_analysis_digest"):
                raise ValueError("分析锚点摘要校验失败")
            if _source_snapshot_digest(current) != current.get("form_rerender_source_snapshot_digest"):
                raise ValueError("源快照已变化，不能确认")
            ceiling = _normalized_ceiling(payload.get("accepted_incremental_cost_ceiling"))
            analysis = dict(envelope.get("analysis") or {})
            if (analysis.get("estimated_incremental_cost") or {}).get("costs_configured") is not True:
                raise ValueError("增量费用缺少完整成本配置，不能确认")
            calls = list(analysis.get("new_paid_calls") or [])
            total = sum((Decimal(str(call["max_cost"])) for call in calls), Decimal("0"))
            if total > Decimal(ceiling):
                raise ValueError("增量付费调用超过已接受的费用上限")
            key = _form_rerender_idempotency_key(job_id, {"source_snapshot": _source_snapshot(current), "target": selection}, str(envelope["analysis_digest"]), ceiling)
            outbox = _outbox_dir(job_id, str(envelope["analysis_id"]))
            analysis_scope = {
                "analysis_id": str(envelope["analysis_id"]),
                "analysis_digest": str(envelope["analysis_digest"]),
                "selection_digest": _form_qa_digest(
                    dict(envelope.get("target_selection") or {})
                ),
            }
            for call in calls:
                _atomic_write_json(
                    outbox / f"{call['call_id']}.json",
                    {
                        "state": "pending",
                        "analysis_id": envelope["analysis_id"],
                        "analysis_scope": analysis_scope,
                        "call": call,
                    },
                )
            result = update_one_click_job(job_id, state="form_rerender_dispatching", stage="FORM_RERENDER_DISPATCHING", rerender_idempotency_key=key, accepted_incremental_cost_ceiling=ceiling, confirmation_required=False, incremental_paid_calls=calls, publish_allowed=False)
    if dispatching:
        recover_pending_form_rerender_calls(job_id)
        return load_one_click_job(job_id, include_render=False)
    if result.get("stage") == "FORM_RERENDER_DISPATCHING":
        recover_pending_form_rerender_calls(job_id)
    return result


def _persist_content_review_artifact(work_dir: Path, review: dict[str, Any]) -> None:
    _atomic_write_json(work_dir / "content_review.json", review)
    _atomic_write_json(work_dir / "style_candidates.json", [])
    _atomic_write_json(
        work_dir / "render_capabilities.json",
        {
            "primary_renderer": "HyperFrames",
            "supporting_capabilities": ["Remotion", "FFmpeg", "MoviePy", "剪映"],
            "silent_fallback_allowed": False,
            "paid_generation_blocked_until_style_confirmation": True,
        },
    )
    (work_dir / "style_selection.json").unlink(missing_ok=True)
    shutil.rmtree(work_dir / "style_previews", ignore_errors=True)
    (work_dir / "form_candidates.json").unlink(missing_ok=True)
    (work_dir / "form_selection.json").unlink(missing_ok=True)
    shutil.rmtree(work_dir / "form_preview", ignore_errors=True)
    shutil.rmtree(work_dir / "form_revisions", ignore_errors=True)


def execute_paid_outbox_intent(
    *,
    state_store: FormStateStore,
    intent_id: str,
    lease_owner: str,
    expected_revision: int,
    provider_call: Callable[[Any], dict[str, Any] | str],
    lease_seconds: int = 300,
) -> tuple[Any, Any] | None:
    """Expose the SQLite paid boundary without selecting a real provider."""

    from .media_engines import execute_paid_intent

    return execute_paid_intent(
        state_store=state_store,
        intent_id=intent_id,
        lease_owner=lease_owner,
        expected_revision=expected_revision,
        provider_call=provider_call,
        lease_seconds=lease_seconds,
    )


def _validate_content_review_binding(payload: dict[str, Any]) -> str:
    raw_review = payload.get("content_review")
    if not isinstance(raw_review, dict):
        raise ValueError("内容审阅结构无效，不能确认")
    review = dict(raw_review)
    for key in ("benchmark", "autofill", "account_context", "rewrite"):
        if not isinstance(review.get(key), dict):
            raise ValueError(f"内容审阅字段结构无效：{key}")
    if not isinstance((review.get("rewrite") or {}).get("primary"), dict):
        raise ValueError("内容审阅字段结构无效：rewrite.primary")
    try:
        validate_content_confirmation(review)
    except ValueError:
        raise
    except (AttributeError, TypeError) as error:
        raise ValueError("内容审阅结构无效，不能确认") from error
    review_fingerprint = str(review.get("script_fingerprint") or "").strip()
    if not review_fingerprint:
        raise ValueError("内容审阅指纹为空，不能确认")

    revision = review.get("content_revision")
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
        raise ValueError("内容审阅版本无效，不能确认")
    autofill = dict(review["autofill"])
    title = str(autofill.get("title") or "").strip()
    autofill_script = str(autofill.get("primary_script") or "").strip()
    rewrite_script = str(
        ((review.get("rewrite") or {}).get("primary") or {}).get("script") or ""
    ).strip()
    if not title or not autofill_script or rewrite_script != autofill_script:
        raise ValueError("内容审阅主稿不一致，不能确认")
    expected_review_fingerprint = hashlib.sha256(
        json.dumps(
            {
                "primary_script": autofill_script,
                "title": title,
                "revision": revision,
            },
            ensure_ascii=False,
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()
    if review_fingerprint != expected_review_fingerprint:
        raise ValueError("内容审阅指纹与冻结主稿不一致，不能确认")

    approved_script = str(payload.get("approved_script") or "").strip()
    approved_fingerprint = str(payload.get("script_fingerprint") or "").strip()
    if not approved_script or not approved_fingerprint:
        raise ValueError("任务缺少已批准主稿或其指纹")
    expected_approved_fingerprint = hashlib.sha256(
        approved_script.encode("utf-8")
    ).hexdigest()
    if approved_fingerprint != expected_approved_fingerprint:
        raise ValueError("已批准主稿指纹不匹配")
    if autofill_script != approved_script:
        raise ValueError("内容审阅主稿与已批准主稿不一致")

    raw_copy_package = payload.get("copy")
    if not isinstance(raw_copy_package, dict):
        raise ValueError("冻结文案结构无效")
    copy_package = dict(raw_copy_package)
    copy_scripts = [
        str(copy_package.get(key) or "").strip()
        for key in ("short_script", "shootable_script")
        if str(copy_package.get(key) or "").strip()
    ]
    if not copy_scripts or any(script != approved_script for script in copy_scripts):
        raise ValueError("冻结文案与已批准主稿不一致")
    return review_fingerprint


def _require_current_content_confirmation(payload: dict[str, Any]) -> str:
    review_fingerprint = _validate_content_review_binding(payload)
    if (
        not str(payload.get("content_confirmed_at") or "").strip()
        or str(payload.get("content_confirmed_fingerprint") or "").strip()
        != review_fingerprint
    ):
        raise ValueError("内容确认已失效，请先确认内容")
    return review_fingerprint


def _has_current_content_confirmation(payload: dict[str, Any]) -> bool:
    try:
        _require_current_content_confirmation(payload)
    except (TypeError, ValueError):
        return False
    return True


def _confirmed_approved_script_and_fingerprint(
    payload: dict[str, Any],
) -> tuple[str, str]:
    _require_current_content_confirmation(payload)
    return (
        str(payload.get("approved_script") or "").strip(),
        str(payload.get("script_fingerprint") or "").strip(),
    )


_POST_CONFIRMATION_STAGES = {
    "style_confirmed",
    "digital_human",
    "heygen_web_manual",
    "verify_speech",
    "hyperframes_plan",
    "hyperframes_qa",
    "visual_materials",
    "cinematic_finish",
    "render_repair_required",
    "complete",
}


def _requires_confirmed_production_authority(payload: dict[str, Any]) -> bool:
    """Recognize persisted evidence that mutable copy can no longer be authority."""

    if (
        payload.get("style_selection")
        or str(payload.get("content_confirmed_at") or "").strip()
        or str(payload.get("content_confirmed_fingerprint") or "").strip()
        or payload.get("digital_human_binding")
        or payload.get("manual_handoff")
        or payload.get("rerender_only")
    ):
        return True
    if str(payload.get("stage") or "") in _POST_CONFIRMATION_STAGES:
        return True
    if str(payload.get("resume_stage") or "") in _POST_CONFIRMATION_STAGES:
        return True
    return any(
        payload.get(field)
        for field in (
            "render_job_id",
            "provider_submission_id",
            "digital_human",
            "speech_verification",
            "aligned_segments",
            "hyperframes",
            "result",
        )
    )


def prepare_content_review(job_id: str) -> dict[str, Any]:
    payload = load_one_click_job(job_id, include_render=False)
    _require_verified_ip_snapshot(
        job_id, payload=payload, action="准备内容审阅"
    )
    copy_package = dict(payload.get("copy") or {})
    if not copy_package:
        raise ValueError("任务尚未生成冻结文案，不能进入内容确认")
    benchmark_analysis = dict(
        payload.get("benchmark_analysis")
        or copy_package.get("benchmark_deep_analysis")
        or _read_json(ONE_CLICK_DIR / job_id / "benchmark_deep_analysis.json")
    )
    workspace = dict(payload.get("workspace_summary") or {})
    material_summary = dict(payload.get("material_summary") or {}) or _material_summary(
        benchmark_analysis, workspace
    )
    review = build_content_review(
        copy_package,
        benchmark_analysis,
        material_summary,
        account=dict(workspace.get("account") or {}),
    )
    _persist_content_review_artifact(ONE_CLICK_DIR / job_id, review)
    return update_one_click_job(
        job_id,
        state="awaiting_content_review",
        stage="CONTENT_REVIEW_REQUIRED",
        progress=57,
        message="完整对标、赛道方向和原创新稿已准备，请确认内容",
        content_review=review,
        material_summary=material_summary,
        style_candidates=[],
        style_selection=None,
        content_confirmed_at="",
        content_confirmed_fingerprint="",
        publish_allowed=False,
    )


def confirm_frozen_content(
    job_id: str,
    *,
    expected_content_revision: int,
    expected_script_fingerprint: str,
) -> dict[str, Any]:
    payload = load_one_click_job(job_id, include_render=False)
    _require_verified_ip_snapshot(
        job_id, payload=payload, action="确认冻结内容"
    )
    if payload.get("state") != "awaiting_content_review":
        raise ValueError("当前任务不在内容确认关卡")
    raw_review = payload.get("content_review")
    if not isinstance(raw_review, dict):
        raise ValueError("内容审阅结构无效，不能确认")
    review = dict(raw_review)
    if (
        int(review.get("content_revision") or 0) != int(expected_content_revision)
        or str(review.get("script_fingerprint") or "")
        != str(expected_script_fingerprint or "")
    ):
        raise ValueError("内容版本或指纹已变化，请刷新后重新确认")
    return prepare_form_options(job_id)
    expected_review_fingerprint = _validate_content_review_binding(payload)
    candidates = build_style_candidates(
        dict(payload.get("copy") or {}),
        dict(payload.get("benchmark_analysis") or {}),
        dict(payload.get("material_summary") or {}),
        limit=4,
    )
    work_dir = ONE_CLICK_DIR / job_id
    staging_dir = work_dir / f".style-previews-{uuid.uuid4().hex}"
    try:
        candidates = render_style_storyboards(candidates, review, staging_dir)
        with JOB_LOCK:
            current = load_one_click_job(job_id, include_render=False)
            if current.get("state") != "awaiting_content_review":
                raise ValueError("内容确认期间任务关卡已变更，确认已失效")
            try:
                current_review_fingerprint = _validate_content_review_binding(current)
            except (TypeError, ValueError) as error:
                raise ValueError("内容确认期间冻结内容已变更，确认已失效") from error
            if current_review_fingerprint != expected_review_fingerprint:
                raise ValueError("内容确认期间冻结内容已变更，确认已失效")
            current_review = dict(current.get("content_review") or {})
            if (
                int(current_review.get("content_revision") or 0)
                != int(expected_content_revision)
                or str(current_review.get("script_fingerprint") or "")
                != str(expected_script_fingerprint or "")
            ):
                raise ValueError("内容确认期间版本或指纹已变更，确认已失效")

            final_preview_dir = work_dir / "style_previews"
            if staging_dir.is_dir():
                for candidate in candidates:
                    storyboard = Path(str(candidate.get("storyboard_path") or ""))
                    try:
                        relative = storyboard.relative_to(staging_dir)
                    except ValueError:
                        continue
                    candidate["storyboard_path"] = str(final_preview_dir / relative)
                shutil.rmtree(final_preview_dir, ignore_errors=True)
                staging_dir.replace(final_preview_dir)
            _persist_style_gate_artifacts(
                work_dir,
                dict(current.get("content_review") or {}),
                candidates,
            )
            current.update(
                {
                    "state": "awaiting_style_selection",
                    "stage": "STYLE_SELECTION_REQUIRED",
                    "progress": 60,
                    "message": "内容已确认冻结，请选择制作风格",
                    "resume_stage": "style_confirmed",
                    "style_candidates": candidates,
                    "style_selection": None,
                    "style_candidate_offset": 0,
                    "content_confirmed_at": now_iso(),
                    "content_confirmed_fingerprint": current_review_fingerprint,
                    "primary_renderer": "HyperFrames",
                    "publish_allowed": False,
                }
            )
            return save_one_click_job(current)
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)


def prepare_style_selection(
    job_id: str,
    *,
    expected_content_revision: int,
    expected_script_fingerprint: str,
) -> dict[str, Any]:
    """Compatibility entry point; style candidates require content confirmation."""

    return confirm_frozen_content(
        job_id,
        expected_content_revision=expected_content_revision,
        expected_script_fingerprint=expected_script_fingerprint,
    )


def save_frozen_content(job_id: str, updates: dict[str, Any]) -> dict[str, Any]:
    payload = load_one_click_job(job_id, include_render=False)
    _require_verified_ip_snapshot(
        job_id, payload=payload, action="保存冻结内容"
    )
    if payload.get("state") != "awaiting_content_review":
        raise ValueError("只有等待内容确认时才能修改并重新冻结内容")
    raw_review = payload.get("content_review")
    if not isinstance(raw_review, dict) or not raw_review:
        raise ValueError("任务缺少内容审阅包")
    review = dict(raw_review)
    expected_review_fingerprint = str(review.get("script_fingerprint") or "").strip()
    if not expected_review_fingerprint:
        raise ValueError("任务缺少内容审阅指纹")
    content_updates = dict(updates)
    client_expected_revision = content_updates.pop(
        "expected_content_revision", None
    )
    client_expected_fingerprint = str(
        content_updates.pop("expected_script_fingerprint", "") or ""
    ).strip()
    if (client_expected_revision is None) != (not client_expected_fingerprint):
        raise ValueError("内容保存缺少完整的版本与指纹绑定")
    if client_expected_revision is not None and (
        int(review.get("content_revision") or 0) != int(client_expected_revision)
        or expected_review_fingerprint != client_expected_fingerprint
    ):
        raise ValueError("内容版本或指纹已变化，请刷新后再保存")
    regenerate_from_context = bool(content_updates.pop("regenerate_from_context", False))
    copy_package = dict(payload.get("copy") or {})
    benchmark_analysis = dict(payload.get("benchmark_analysis") or {})
    material_summary = dict(payload.get("material_summary") or {})
    workspace = dict(payload.get("workspace_summary") or {})
    if regenerate_from_context:
        account = dict(workspace.get("account") or {})
        account.update(dict(review.get("account_context") or {}))
        account.update(dict(content_updates.get("account_context") or {}))
        profile = load_brand_profile()
        regenerated = generate_content_package(
            account=account,
            benchmark=dict(payload.get("benchmark") or {}),
            benchmark_text=str(
                (benchmark_analysis.get("transcript") or {}).get("text") or ""
            ),
            source_text="",
            source_hook="",
            brand_tags=list(profile["education"].get("tags", [])),
            benchmark_analysis=benchmark_analysis,
            production_mode="digital_human_primary",
        )
        regenerated["production_mode"] = "digital_human_primary"
        regenerated["benchmark_deep_analysis"] = benchmark_analysis
        copy_package = automate_content_package(
            regenerated,
            account=account,
            guardrails=list(profile.get("guardrails", [])),
        )
        rebuilt = build_content_review(
            copy_package,
            benchmark_analysis,
            material_summary,
            account=account,
        )
        rebuilt["content_revision"] = int(review.get("content_revision") or 0)
        review = rebuilt
    with JOB_LOCK:
        current = load_one_click_job(job_id, include_render=False)
        current_review_fingerprint = str(
            (current.get("content_review") or {}).get("script_fingerprint") or ""
        ).strip()
        if (
            current.get("state") != "awaiting_content_review"
            or current_review_fingerprint != expected_review_fingerprint
        ):
            raise ValueError("内容编辑期间任务关卡或冻结内容已变更，编辑已失效")

        revised = refreeze_content(
            review, content_updates, ONE_CLICK_DIR / job_id / "content_revisions"
        )
        autofill = dict(revised.get("autofill") or {})
        mapping = {
            "title": "title",
            "hook": "hook",
            "primary_script": "short_script",
            "alternate_script": "long_script",
            "description": "description",
            "tags": "tags",
            "cover_variants": "cover_variants",
            "cta": "cta",
        }
        for source_key, destination_key in mapping.items():
            if source_key in autofill:
                copy_package[destination_key] = autofill[source_key]
        copy_package["shootable_script"] = str(
            copy_package.get("short_script") or ""
        )
        approved_script = copy_package["shootable_script"]
        _persist_content_review_artifact(ONE_CLICK_DIR / job_id, revised)
        current.update(
            {
                "state": "awaiting_content_review",
                "stage": "CONTENT_REVIEW_REQUIRED",
                "copy": copy_package,
                "content_review": revised,
                "style_candidates": [],
                "style_selection": None,
                "approved_script": approved_script,
                "script_fingerprint": hashlib.sha256(
                    approved_script.encode("utf-8")
                ).hexdigest(),
                "content_confirmed_at": "",
                "content_confirmed_fingerprint": "",
                "publish_allowed": False,
                "message": "修改内容已重新冻结，请确认内容",
            }
        )
        return save_one_click_job(current)


def retranscribe_benchmark_content(job_id: str) -> dict[str, Any]:
    with JOB_LOCK:
        payload = load_one_click_job(job_id, include_render=False)
        _require_verified_ip_snapshot(
            job_id, payload=payload, action="重新转写对标内容"
        )
        if payload.get("state") != "awaiting_content_review":
            raise ValueError("只有等待内容确认时才能重新转写对标")
        review = dict(payload.get("content_review") or {})
        expected_fingerprint = str(review.get("script_fingerprint") or "").strip()
        expected_revision = int(review.get("content_revision") or 0)
        artifact = dict(payload.get("benchmark_artifact") or {})
        source_path = Path(str(artifact.get("path") or ""))
        if not _file_matches_record(source_path, artifact, require_hash=True):
            raise ValueError(
                "本地对标音画缓存不可用，不能联网重抓；请重新创建任务"
            )

    work_dir = ONE_CLICK_DIR / job_id
    segments = _transcribe_benchmark(source_path, work_dir)
    analysis = analyze_benchmark_video(
        source_path,
        [asdict(item) for item in segments],
        work_dir,
        interval_seconds=2.5,
    )
    analysis["transcript_provenance"] = {
        "source": "local_asr",
        "retranscribed_at": now_iso(),
        "provider_calls": False,
    }

    with JOB_LOCK:
        current = load_one_click_job(job_id, include_render=False)
        current_review = dict(current.get("content_review") or {})
        if (
            current.get("state") != "awaiting_content_review"
            or int(current_review.get("content_revision") or 0) != expected_revision
            or str(current_review.get("script_fingerprint") or "")
            != expected_fingerprint
        ):
            raise ValueError("重新转写期间内容版本已变化，本次结果已失效")
        material_summary = _material_summary(
            analysis, dict(current.get("workspace_summary") or {})
        )
        rebuilt = build_content_review(
            dict(current.get("copy") or {}),
            analysis,
            material_summary,
            account=dict(
                (current.get("workspace_summary") or {}).get("account") or {}
            ),
        )
        rebuilt["account_context"] = dict(
            current_review.get("account_context")
            or rebuilt.get("account_context")
            or {}
        )
        rebuilt["delivery_profile"] = dict(
            current_review.get("delivery_profile")
            or rebuilt.get("delivery_profile")
            or {}
        )
        rebuilt["content_revision"] = expected_revision + 1
        rebuilt["frozen_at"] = now_iso()
        autofill = dict(rebuilt.get("autofill") or {})
        rebuilt["script_fingerprint"] = hashlib.sha256(
            json.dumps(
                {
                    "primary_script": str(autofill.get("primary_script") or ""),
                    "title": str(autofill.get("title") or ""),
                    "revision": rebuilt["content_revision"],
                },
                ensure_ascii=False,
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()
        revision_dir = work_dir / "content_revisions"
        revision_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(
            revision_dir / f"revision-{expected_revision:04d}.json",
            current_review,
        )
        _atomic_write_json(work_dir / "benchmark_deep_analysis.json", analysis)
        _persist_content_review_artifact(work_dir, rebuilt)
        current.update(
            {
                "state": "awaiting_content_review",
                "stage": "CONTENT_REVIEW_REQUIRED",
                "progress": 57,
                "message": "对标已在本地重新转写并生成新审阅版本，请再次确认",
                "benchmark_analysis": analysis,
                "content_review": rebuilt,
                "material_summary": material_summary,
                "style_candidates": [],
                "style_selection": None,
                "content_confirmed_at": "",
                "content_confirmed_fingerprint": "",
                "publish_allowed": False,
            }
        )
        return save_one_click_job(current)


def refresh_style_candidates(job_id: str) -> dict[str, Any]:
    payload = load_one_click_job(job_id, include_render=False)
    _require_verified_ip_snapshot(
        job_id, payload=payload, action="刷新风格候选"
    )
    if payload.get("state") != "awaiting_style_selection":
        raise ValueError("当前任务不在风格选择关卡")
    _require_current_content_confirmation(payload)
    offset = int(payload.get("style_candidate_offset") or 0) + 1
    candidates = build_style_candidates(
        dict(payload.get("copy") or {}),
        dict(payload.get("benchmark_analysis") or {}),
        dict(payload.get("material_summary") or {}),
        offset=offset,
        limit=4,
    )
    candidates = render_style_storyboards(
        candidates,
        dict(payload.get("content_review") or {}),
        ONE_CLICK_DIR / job_id / "style_previews",
    )
    _persist_style_gate_artifacts(
        ONE_CLICK_DIR / job_id,
        dict(payload.get("content_review") or {}),
        candidates,
    )
    return update_one_click_job(
        job_id,
        style_candidates=candidates,
        style_candidate_offset=offset,
        message="已按本条内容更换一批风格候选，等待确认",
    )


def select_one_click_style(job_id: str, selection: dict[str, Any]) -> dict[str, Any]:
    payload = load_one_click_job(job_id, include_render=False)
    _require_verified_ip_snapshot(
        job_id, payload=payload, action="确认制作风格"
    )
    if payload.get("state") != "awaiting_style_selection":
        raise ValueError("当前任务不在风格选择关卡")
    _require_current_content_confirmation(payload)
    review = dict(payload.get("content_review") or {})
    selected = validate_style_selection(
        list(payload.get("style_candidates") or []), selection
    )
    selected.update(
        {
            "selected_at": now_iso(),
            "selected_by": "user",
            "content_fingerprint": str(review.get("script_fingerprint") or ""),
            "profile_snapshot": _profile_snapshot_binding(payload),
        }
    )
    _persist_style_gate_artifacts(
        ONE_CLICK_DIR / job_id,
        review,
        list(payload.get("style_candidates") or []),
        selected,
    )
    resume_stage = "hyperframes_plan" if payload.get("rerender_only") else "style_confirmed"
    return update_one_click_job(
        job_id,
        state="queued",
        stage="style_confirmed",
        progress=61,
        message="制作风格已确认，任务将从数字人和 HyperFrames 制作断点继续",
        resume_stage=resume_stage,
        style_selection=selected,
        publish_allowed=False,
    )


def prepare_speech_review_decision(
    job_id: str,
    *,
    decision: str,
    note: str = "",
) -> dict[str, Any]:
    payload = load_one_click_job(job_id, include_render=False)
    _require_verified_ip_snapshot(
        job_id, payload=payload, action="提交语音人工复核"
    )
    if payload.get("state") != "needs_manual_review" or payload.get("stage") != "verify_speech":
        raise ValueError("当前任务不在语音人工复核关卡")
    if decision not in {"approve", "reject"}:
        raise ValueError("语音复核决定无效")
    render_dir = _render_dir_for(payload)
    if render_dir is None:
        raise ValueError("语音核验产物目录无效")
    verification_path = render_dir / "speech_verification.json"
    verification = _read_json(verification_path)
    if not verification:
        raise ValueError("语音核验报告不存在")
    if decision == "approve" and (
        verification.get("passed") is not True
        or verification.get("transcript_match") is not True
    ):
        raise ValueError("逐字稿不一致属于硬阻断，不能人工放行")

    manual_decision = {
        "decision": decision,
        "note": str(note or "").strip(),
        "decided_at": now_iso(),
        "decided_by": "user",
    }
    verification["manual_decision"] = manual_decision
    if decision == "approve":
        verification["needs_manual_review"] = False
        verification["status"] = "manually_approved"
    else:
        verification["status"] = "manually_rejected"
    verification_path.write_text(
        json.dumps(verification, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    plan_path = render_dir / "digital_human_plan.json"
    plan = _read_json(plan_path)
    if plan:
        plan["speech_verification"] = verification
        plan["state"] = (
            "speech_verified" if decision == "approve" else "awaiting_manual"
        )
        plan_path.write_text(
            json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    if decision == "reject":
        return update_one_click_job(
            job_id,
            state="awaiting_manual",
            stage="heygen_web_manual",
            progress=65,
            message="当前语音已退回，请在 HeyGen 重新生成并导入",
            resume_stage="style_confirmed",
            speech_verification=verification,
            publish_allowed=False,
        )
    return update_one_click_job(
        job_id,
        state="queued",
        stage="hyperframes_plan",
        progress=75,
        message="语音已由用户试听确认，正在从 HyperFrames 制作断点继续",
        resume_stage="hyperframes_plan",
        speech_verification=verification,
        publish_allowed=False,
    )


def prepare_style_rerender(job_id: str) -> dict[str, Any]:
    payload = load_one_click_job(job_id, include_render=False)
    _require_verified_ip_snapshot(
        job_id, payload=payload, action="准备风格重渲染"
    )
    if payload.get("state") not in {
        "succeeded",
        "render_repair_required",
        "failed",
    }:
        raise ValueError("当前任务尚未完成，不能重新选择风格")
    raw_review = payload.get("content_review")
    if not isinstance(raw_review, dict):
        raise ValueError("历史内容审阅结构无效，不能直接重选风格")
    review = dict(raw_review)
    if not review or not payload.get("style_candidates"):
        raise ValueError("历史任务没有风格审阅元数据，不能直接重选")
    if select_safe_resume_stage(payload) != "hyperframes_plan":
        raise ValueError("数字人绑定、语音核验或风格断点不完整，不能直接重做 HyperFrames")
    review_fingerprint = _validate_content_review_binding(payload)
    history = list(payload.get("style_history") or [])
    if payload.get("style_selection"):
        history.append(dict(payload["style_selection"]))
    confirmation_updates: dict[str, Any] = {}
    if not _has_current_content_confirmation(payload):
        selected_fingerprint = str(
            (payload.get("style_selection") or {}).get("content_fingerprint") or ""
        ).strip()
        if selected_fingerprint != review_fingerprint or not review_fingerprint:
            raise ValueError("历史内容确认指纹不完整，不能直接重选风格")
        confirmation_updates = {
            "content_confirmed_at": str(
                (payload.get("style_selection") or {}).get("selected_at") or now_iso()
            ),
            "content_confirmed_fingerprint": review_fingerprint,
        }
    return update_one_click_job(
        job_id,
        state="awaiting_style_selection",
        stage="STYLE_SELECTION_REQUIRED",
        progress=60,
        message="原数字人口播和语音核验已保留，请重新选择 HyperFrames 风格",
        style_selection=None,
        style_history=history,
        rerender_only=True,
        resume_stage="hyperframes_plan",
        publish_allowed=False,
        **confirmation_updates,
    )


def prepare_heygen_web_handoff(
    *,
    render_dir: Path,
    copy_package: dict[str, Any],
    engine_settings: dict[str, Any],
    approved_script: str,
    script_fingerprint: str,
    delivery_profile: dict[str, Any] | None = None,
    profile_snapshot_binding: dict[str, Any] | None = None,
) -> dict[str, Any]:
    script = str(approved_script or "").strip()
    if not script:
        raise RuntimeError("已批准主稿为空，无法准备 HeyGen 网页半自动交接")
    computed_fingerprint = hashlib.sha256(script.encode("utf-8")).hexdigest()
    script_fingerprint = str(script_fingerprint or "").strip()
    if not script_fingerprint or script_fingerprint != computed_fingerprint:
        raise RuntimeError("已批准主稿指纹不匹配，无法准备 HeyGen 网页半自动交接")
    config = dict(engine_settings.get("heygen") or {})
    delivery = dict(delivery_profile or {})
    supported_voice_settings = _supported_voice_settings(delivery)
    director_only_voice_controls = {
        key: value
        for key, value in delivery.items()
        if key not in supported_voice_settings
    }
    handoff = {
        "state": "awaiting_manual",
        "provider": "heygen_web",
        "official_url": "https://app.heygen.com/",
        "title": str(copy_package.get("title") or "本地口播").strip(),
        "approved_script": script,
        "script_fingerprint": script_fingerprint,
        "avatar_id": str(config.get("avatar_id") or "").strip(),
        "voice_id": str(config.get("voice_id") or "").strip(),
        "resolution": str(config.get("resolution") or "1080p"),
        "delivery_profile": delivery,
        "provider_supported_voice_settings": supported_voice_settings,
        "provider_applied_voice_settings": {},
        "director_only_voice_controls": director_only_voice_controls,
        "prepared_at": now_iso(),
        "message": (
            "冻结稿与口播导演参数已准备，待在 HeyGen 网页人工生成并导入；"
            "语速和音高待网页设置，其余导演要求仅供人工表达参考"
        ),
    }
    if profile_snapshot_binding is not None:
        _attach_profile_snapshot_binding(handoff, profile_snapshot_binding)
    render_dir.mkdir(parents=True, exist_ok=True)
    (render_dir / "heygen_web_handoff.json").write_text(
        json.dumps(handoff, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return handoff


def prepare_heygen_web_import(
    job_id: str,
    filename: str,
    stream: BinaryIO,
) -> dict[str, Any]:
    validate_job_id(job_id)
    payload = load_one_click_job(job_id, include_render=False)
    _require_verified_ip_snapshot(
        job_id, payload=payload, action="导入 HeyGen 网页成片"
    )
    if payload.get("digital_human_mode") != "heygen_web_manual":
        raise ValueError("当前任务不是 HeyGen 网页半自动模式")
    if payload.get("state") != "awaiting_manual":
        raise ValueError("当前任务不在等待 HeyGen 网页成片导入的状态")
    if not payload.get("copy") or not payload.get("manual_handoff"):
        raise ValueError("任务缺少冻结稿交接信息，不能导入 HeyGen 成片")
    if Path(filename or "").suffix.lower() != ".mp4":
        raise ValueError("仅支持导入从 HeyGen 下载的 MP4 成片")
    approved_script, script_fingerprint = (
        _confirmed_approved_script_and_fingerprint(payload)
    )
    handoff = dict(payload.get("manual_handoff") or {})
    profile_binding = _profile_snapshot_binding(payload)
    _attach_profile_snapshot_binding(handoff, profile_binding)
    if (
        str(handoff.get("approved_script") or "").strip() != approved_script
        or str(handoff.get("script_fingerprint") or "").strip()
        != script_fingerprint
    ):
        raise ValueError("HeyGen 网页交接稿与已批准主稿不一致，不能导入成片")
    render_job_id = str(payload.get("render_job_id") or "")
    render_dir = _render_dir_for(payload)
    if render_dir is None:
        raise ValueError("任务渲染目录无效，不能导入 HeyGen 成片")
    render_dir.mkdir(parents=True, exist_ok=True)
    destination = render_dir / "digital-human-raw.mp4"
    temporary = render_dir / "digital-human-raw.import.tmp"
    size = 0
    try:
        with temporary.open("wb") as output:
            while True:
                chunk = stream.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_HEYGEN_WEB_IMPORT_BYTES:
                    raise ValueError("HeyGen 成片不能超过600MB")
                output.write(chunk)
        if size == 0:
            raise ValueError("导入的 HeyGen MP4 文件为空")
        temporary.replace(destination)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    handoff.update(
        {
            "state": "imported",
            "script_fingerprint": script_fingerprint,
            "imported_at": now_iso(),
            "imported_filename": Path(filename).name,
            "raw_video": str(destination),
        }
    )
    _atomic_write_json(render_dir / "heygen_web_handoff.json", handoff)
    binding = _write_digital_human_binding(
        render_dir,
        raw_video=destination,
        approved_script_sha256=script_fingerprint,
        provider="heygen_web",
        mode="heygen_web_manual",
        provider_video_id=str(handoff.get("provider_video_id") or ""),
        provider_task_id=str(handoff.get("provider_task_id") or ""),
        provider_applied_voice_settings=dict(
            handoff.get("provider_applied_voice_settings") or {}
        ),
        evidence="user_confirmed_web_import",
        profile_snapshot_binding=profile_binding,
    )
    return update_one_click_job(
        job_id,
        state="queued",
        stage="queued",
        progress=66,
        message="HeyGen 网页成片已导入，正在从语音核验断点继续",
        error="",
        resume_stage="verify_speech",
        manual_handoff=handoff,
        imported_heygen_video=str(destination),
        approved_script=approved_script,
        script_fingerprint=script_fingerprint,
        digital_human_binding=binding,
    )


def _wait_for_import(import_job_id: str, timeout: int = 3600) -> dict[str, Any]:
    started = time.monotonic()
    while time.monotonic() - started < timeout:
        payload = load_import_job(import_job_id)
        if payload.get("state") in {"succeeded", "failed"}:
            return payload
        time.sleep(1)
    raise RuntimeError("对标视频导入超时，下载进度已保留")


def _select_source(source_asset_id: str = "") -> dict[str, Any]:
    if source_asset_id:
        asset = get_asset(source_asset_id)
        candidates = [asset] if asset else []
    else:
        candidates = load_state().get("assets", [])
    for asset in candidates:
        if not asset:
            continue
        path = Path(str(asset.get("path", "")))
        if asset.get("kind") == "video" and asset.get("rights_confirmed") and path.exists():
            return asset
    raise RuntimeError("没有可自动使用的本人授权原片，请先在高级设置上传一次真人口播原片")


def _select_bgm() -> dict[str, Any] | None:
    for asset in load_state().get("assets", []):
        path = Path(str(asset.get("path", "")))
        if asset.get("kind") == "audio" and asset.get("rights_confirmed") and path.exists():
            return asset
    return None


def _segments_text(segments: list[Segment]) -> str:
    return "".join(item.text.strip() for item in segments if item.text.strip())


def _transcribe_benchmark(path: Path, work_dir: Path) -> list[Segment]:
    audio = work_dir / "benchmark_audio.wav"
    transcript_path = work_dir / "benchmark_transcript.json"
    run(
        [
            FFMPEG,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(path),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            str(audio),
        ]
    )
    try:
        return transcribe(audio, transcript_path, model="small")
    finally:
        audio.unlink(missing_ok=True)


def _best_source_hook(segments: list[Segment]) -> Segment:
    usable = [item for item in segments if item.end - item.start >= 0.8 and item.text.strip()]
    if not usable:
        raise RuntimeError("本人原片没有识别到可用口播内容")
    candidates = list(usable)
    for start_index, first in enumerate(usable):
        text_parts = [first.text.strip()]
        last = first
        for next_item in usable[start_index + 1 : start_index + 3]:
            if next_item.start - last.end > 1.4:
                break
            if next_item.end - first.start > 10.5:
                break
            text_parts.append(next_item.text.strip())
            candidates.append(Segment(first.start, next_item.end, "，".join(text_parts)))
            last = next_item
    return max(candidates, key=spoken_hook_score)


def _friendly_error(error: Exception) -> str:
    message = str(error)
    lowered = message.lower()
    if "heygen" in lowered and (
        "insufficient credit" in lowered
        or "insufficient balance" in lowered
        or "remaining_balance=0" in lowered
        or "wallet balance" in lowered
    ):
        return "HeyGen API 余额不足；API wallet 与网页订阅额度相互独立，可切换到 HeyGen 网页半自动继续使用网页月度额度"
    if "授权原片" in message:
        return message
    if "FFmpeg" in message:
        return "完整逐字稿生成失败：本机 FFmpeg 路径不可用，工作台已记录具体诊断信息"
    if "Whisper" in message or "转写" in message:
        return f"完整逐字稿生成失败：{message}"
    if "导入" in message or "下载" in message or "提取" in message:
        cleaned = message.replace("继续下载", "继续提取音画").replace("下载进度", "提取进度")
        return f"对标音画提取未完成：{cleaned}"
    return f"一键任务暂时失败：{message}"


def _prepare_frozen_copy(
    job_id: str,
    work_dir: Path,
    previous_payload: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    resume_copy_package = (
        dict(previous_payload.get("copy") or {})
        if _requires_confirmed_production_authority(previous_payload)
        else {}
    )
    if resume_copy_package:
        benchmark = dict(previous_payload.get("benchmark") or {})
        if not benchmark:
            benchmark = {
                "asset_id": str(previous_payload.get("benchmark_asset_id") or ""),
                "title": "已分析对标",
                "source_url": str(previous_payload.get("url") or ""),
            }
        benchmark_analysis = dict(
            resume_copy_package.get("benchmark_deep_analysis")
            or _read_json(work_dir / "benchmark_deep_analysis.json")
        )
        update_one_click_job(
            job_id,
            state="running",
            stage=str(previous_payload.get("resume_stage") or "digital_human"),
            progress=61,
            message="已恢复冻结稿、审阅内容和制作选择，正在从确认断点继续",
        )
        return resume_copy_package, benchmark, benchmark_analysis, load_state()

    temporary_benchmark_path: Path | None = None
    frozen_copy_prepared = False
    try:
        payload = update_one_click_job(
            job_id,
            state="running",
            stage="import",
            progress=5,
            message="正在临时读取对标低清音画，不进入素材库",
        )
        resume_artifact = dict(previous_payload.get("benchmark_artifact") or {})
        can_reuse_benchmark = bool(
            previous_payload.get("resume_stage")
            in {"transcribe_benchmark", "analyze_benchmark", "copy", "audit"}
            and resume_artifact
            and _file_matches_record(
                Path(str(resume_artifact.get("path") or "")),
                resume_artifact,
                require_hash=True,
            )
        )
        if can_reuse_benchmark:
            benchmark_path = Path(str(resume_artifact["path"]))
            temporary_benchmark_path = benchmark_path
            benchmark_metadata = dict(previous_payload.get("benchmark") or {})
            benchmark_metadata.setdefault(
                "asset_id", str(previous_payload.get("benchmark_asset_id") or "")
            )
            benchmark_metadata.setdefault("title", "已保留的临时对标")
            benchmark_metadata.setdefault("source_url", str(previous_payload.get("url") or ""))
            update_one_click_job(
                job_id,
                stage="transcribe_benchmark",
                progress=20,
                message="临时对标哈希校验通过，正在从本地转写断点继续",
            )
        else:
            import_job, should_start = prepare_import_job(
                payload["text"], rights_confirmed=False, temporary=True
            )
            update_one_click_job(job_id, import_job_id=import_job["job_id"])
            if should_start:
                run_import_job(import_job["job_id"])
                import_job = load_import_job(import_job["job_id"])
            elif import_job.get("state") not in {"succeeded", "failed"}:
                import_job = _wait_for_import(import_job["job_id"])
            if import_job.get("state") != "succeeded":
                raise RuntimeError(import_job.get("message") or "对标音画提取失败")
            benchmark = import_job.get("asset")
            if not benchmark:
                raise RuntimeError("对标音画已提取，但临时分析缓存不存在")
            benchmark_path = Path(str(benchmark["path"]))
            if not benchmark_path.is_file() or benchmark_path.stat().st_size <= 0:
                raise RuntimeError("对标音画临时分析缓存为空或不存在")
            temporary_benchmark_path = benchmark_path
            benchmark_artifact = {
                "path": str(benchmark_path),
                "size": benchmark_path.stat().st_size,
                "sha256": _file_sha256(benchmark_path),
                "recorded_at": now_iso(),
            }
            benchmark_metadata = {
                "asset_id": str(benchmark.get("asset_id") or ""),
                "title": str(benchmark.get("title") or ""),
                "source_url": str(
                    benchmark.get("source_url") or previous_payload.get("url") or ""
                ),
            }
            update_one_click_job(
                job_id,
                benchmark_asset_id=benchmark_metadata["asset_id"],
                benchmark=benchmark_metadata,
                benchmark_artifact=benchmark_artifact,
                stage="transcribe_benchmark",
                progress=20,
                message="正在生成对标视频完整逐字稿，不再只截取前45秒",
            )
        benchmark_segments = _transcribe_benchmark(benchmark_path, work_dir)
        update_one_click_job(
            job_id,
            stage="analyze_benchmark",
            progress=27,
            message="正在每2.5秒抽取一帧，用本机视觉模型拆解画面与话术",
        )

        def on_analysis_progress(current: int, total: int) -> None:
            ratio = current / max(1, total)
            update_one_click_job(
                job_id,
                stage="analyze_benchmark",
                progress=27 + int(ratio * 11),
                message=f"正在深度分析第 {current}/{total} 组画面：钩子、信息点、证据窗与切换节奏",
            )

        benchmark_analysis = analyze_benchmark_video(
            benchmark_path,
            [asdict(item) for item in benchmark_segments],
            work_dir,
            interval_seconds=2.5,
            progress_callback=on_analysis_progress,
        )
        (work_dir / "benchmark_deep_analysis.json").write_text(
            json.dumps(benchmark_analysis, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        update_one_click_job(
            job_id,
            stage="copy",
            progress=43,
            message="正在依据对标结构与IP档案生成全新标题、钩子和数字人口播稿",
        )
        workspace = load_state()
        account = workspace.get("account", {})
        profile = load_brand_profile()
        copy_package = generate_content_package(
            account=account,
            benchmark=benchmark_metadata,
            benchmark_text=_segments_text(benchmark_segments),
            source_text="",
            source_hook="",
            brand_tags=list(profile["education"].get("tags", [])),
            benchmark_analysis=benchmark_analysis,
            production_mode="digital_human_primary",
        )
        copy_package["production_mode"] = "digital_human_primary"
        copy_package["benchmark_deep_analysis"] = benchmark_analysis
        update_one_click_job(
            job_id,
            stage="audit",
            progress=55,
            message="正在审查并冻结本次唯一新口播稿",
        )
        copy_package = automate_content_package(
            copy_package,
            account=account,
            guardrails=list(profile.get("guardrails", [])),
        )
        frozen_copy_prepared = True
        return copy_package, benchmark_metadata, benchmark_analysis, workspace
    finally:
        if frozen_copy_prepared and temporary_benchmark_path is not None:
            if temporary_benchmark_path.is_file():
                suffix = temporary_benchmark_path.suffix or ".mp4"
                retained_path = work_dir / f"benchmark-retranscribe-source{suffix}"
                if temporary_benchmark_path.resolve() != retained_path.resolve():
                    shutil.copy2(temporary_benchmark_path, retained_path)
                retained_artifact = {
                    "path": str(retained_path),
                    "size": retained_path.stat().st_size,
                    "sha256": _file_sha256(retained_path),
                    "recorded_at": now_iso(),
                    "purpose": "local_retranscription_only",
                }
                update_one_click_job(
                    job_id,
                    benchmark_artifact=retained_artifact,
                )
                if temporary_benchmark_path.resolve() != retained_path.resolve():
                    temporary_benchmark_path.unlink(missing_ok=True)


def _prepare_digital_human_primary_source(
    *,
    job_id: str,
    work_dir: Path,
    render_dir: Path,
    copy_package: dict[str, Any],
    engine_settings: dict[str, Any],
    workspace: dict[str, Any],
    approved_script: str,
    approved_script_fingerprint: str,
    digital_human_mode: str = "heygen_api_auto",
    delivery_profile: dict[str, Any] | None = None,
    profile_snapshot_binding: dict[str, Any] | None = None,
) -> dict[str, Any]:
    script = str(approved_script or "").strip()
    if not script:
        raise RuntimeError("已批准主稿为空，已阻止数字人生成")
    computed_fingerprint = hashlib.sha256(script.encode("utf-8")).hexdigest()
    approved_script_fingerprint = str(approved_script_fingerprint or "").strip()
    if (
        not approved_script_fingerprint
        or approved_script_fingerprint != computed_fingerprint
    ):
        raise RuntimeError("已批准主稿指纹不匹配，已阻止数字人生成")
    render_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    plan_path = render_dir / "digital_human_plan.json"
    existing_raw_video = render_dir / "digital-human-raw.mp4"
    script_fingerprint = approved_script_fingerprint
    profile_binding = (
        _profile_snapshot_binding(profile_snapshot_binding)
        if profile_snapshot_binding is not None
        else None
    )
    binding = _validated_digital_human_binding(
        render_dir,
        approved_script_sha256=script_fingerprint,
        mode=digital_human_mode,
        profile_snapshot_binding=profile_binding,
    )
    if binding and profile_binding is not None:
        _attach_profile_snapshot_binding(binding, profile_binding)
        _atomic_write_json(render_dir / "digital-human-binding.json", binding)
    if digital_human_mode == "heygen_web_manual":
        handoff = _read_json(render_dir / "heygen_web_handoff.json")
        if not binding:
            raise RuntimeError("待在 HeyGen 网页人工生成并导入 MP4 成片")
        plan = {
            "state": "imported",
            "provider": "heygen_web",
            "production_mode": "digital_human_primary",
            "digital_human_mode": digital_human_mode,
            "message": "已导入用户在 HeyGen 网页确认生成的数字人原片",
            "preflight": {
                "avatar_id_configured": bool(str(handoff.get("avatar_id") or "").strip()),
                "voice_id_configured": bool(str(handoff.get("voice_id") or "").strip()),
            },
            "voice": {
                "mode": "web_subscription_manual",
                "label": str(handoff.get("voice_id") or "HeyGen 网页所选音色"),
            },
            "output": {"primary": "数字人新口播 HyperFrames 主版"},
        }
        if profile_binding is not None:
            _attach_profile_snapshot_binding(plan, profile_binding)
        rendered = {
            "state": "rendered",
            "provider": "heygen_web",
            "raw_video": str(binding.get("raw_file_path") or existing_raw_video),
            "video_id": str(binding.get("provider_video_id") or ""),
            "provider_applied_voice_settings": dict(
                binding.get("provider_applied_voice_settings") or {}
            ),
            "message": "已读取导入的 HeyGen 网页成片",
        }
        update_one_click_job(
            job_id,
            stage="digital_human",
            progress=69,
            message="网页成片导入断点校验通过，未调用 HeyGen API",
        )
    else:
        if binding:
            plan = _read_json(plan_path) or {
                "state": "bound_raw_reused",
                "provider": "heygen",
                "production_mode": "digital_human_primary",
            }
            if profile_binding is not None:
                _attach_profile_snapshot_binding(plan, profile_binding)
            rendered = {
                "state": "rendered",
                "provider": "heygen",
                "raw_video": str(binding.get("raw_file_path") or existing_raw_video),
                "video_id": str(binding.get("provider_video_id") or ""),
                "provider_applied_voice_settings": dict(
                    binding.get("provider_applied_voice_settings") or {}
                ),
                "message": "已复用同一冻结新稿生成的数字人原片",
            }
            update_one_click_job(
                job_id,
                stage="digital_human",
                progress=69,
                message="断点校验通过，复用已生成的数字人新口播，不重复调用 HeyGen",
            )
        else:
            if existing_raw_video.is_file() and existing_raw_video.stat().st_size > 0:
                raise RuntimeError(
                    "数字人原片缺少可验证绑定，请先检查 Provider 任务状态，已阻止重复付费生成"
                )
            preflight = digital_human_preflight(engine_settings)
            if not preflight.get("ready"):
                raise RuntimeError(str(preflight.get("message") or "数字人主链路尚未就绪"))
            plan = persist_digital_human_plan(plan_path, workspace, script=script)
            if profile_binding is not None:
                _attach_profile_snapshot_binding(plan, profile_binding)
                _atomic_write_json(plan_path, plan)

            def persist_provider_submission(evidence: dict[str, Any]) -> None:
                video_id = str(
                    evidence.get("video_id") or evidence.get("task_id") or ""
                ).strip()
                if not video_id:
                    raise RuntimeError("HeyGen 已提交但未返回可持久化的任务 ID")
                with JOB_LOCK:
                    current = load_one_click_job(job_id, include_render=False)
                    existing_submission = str(
                        current.get("provider_submission_id") or ""
                    ).strip()
                    if existing_submission and existing_submission != video_id:
                        raise RuntimeError(
                            "任务已绑定另一个 HeyGen 远端任务，已阻止重复付费提交"
                        )
                    submission = {
                        "provider": str(evidence.get("provider") or "heygen"),
                        "video_id": video_id,
                        "task_id": str(evidence.get("task_id") or video_id),
                        "provider_applied_voice_settings": dict(
                            evidence.get("provider_applied_voice_settings") or {}
                        ),
                        "submitted_at": str(evidence.get("submitted_at") or now_iso()),
                        "state": "submitted_download_pending",
                    }
                    if profile_binding is not None:
                        _attach_profile_snapshot_binding(
                            submission, profile_binding
                        )
                    _atomic_write_json(
                        work_dir / "provider_submission.json", submission
                    )
                    current.update(
                        {
                            "provider_submission_id": video_id,
                            "provider_submission": submission,
                            "provider_applied_voice_settings": dict(
                                submission["provider_applied_voice_settings"]
                            ),
                            "message": (
                                "HeyGen 远端任务号已保存，下载失败时将复用此任务"
                            ),
                        }
                    )
                    save_one_click_job(current)
                    plan.update(submission)
                    plan["state"] = "provider_submitted_download_pending"
                    _atomic_write_json(plan_path, plan)

            try:
                pending_submission_id = str(
                    load_one_click_job(job_id, include_render=False).get(
                        "provider_submission_id"
                    )
                    or ""
                ).strip()
            except FileNotFoundError:
                pending_submission_id = ""
            rendered = render_digital_human(
                script=script,
                title=str(copy_package.get("title") or "本地口播"),
                output_dir=render_dir,
                settings=engine_settings,
                delivery_profile=delivery_profile,
                submission_callback=persist_provider_submission,
                resume_video_id=pending_submission_id,
                progress_callback=lambda message: update_one_click_job(
                    job_id,
                    stage="digital_human",
                    progress=69,
                    message=message,
                ),
            )
            if rendered.get("state") == "rendered":
                rendered_path = Path(str(rendered.get("raw_video") or ""))
                binding = _write_digital_human_binding(
                    render_dir,
                    raw_video=rendered_path,
                    approved_script_sha256=script_fingerprint,
                    provider=str(rendered.get("provider") or "heygen"),
                    mode=digital_human_mode,
                    provider_video_id=str(rendered.get("video_id") or ""),
                    provider_task_id=str(
                        rendered.get("task_id") or rendered.get("video_id") or ""
                    ),
                    provider_applied_voice_settings=dict(
                        rendered.get("provider_applied_voice_settings") or {}
                    ),
                    profile_snapshot_binding=profile_binding,
                )
    if rendered.get("state") != "rendered":
        raise RuntimeError(str(rendered.get("message") or "数字人原片未生成"))
    source_path = Path(str(rendered.get("raw_video") or ""))
    if not source_path.is_file() or source_path.stat().st_size == 0:
        raise RuntimeError("数字人引擎未返回可用原片")
    if not binding:
        raise RuntimeError("数字人原片绑定校验失败，已阻止继续制作")
    applied_voice_settings = dict(
        binding.get("provider_applied_voice_settings") or {}
    )
    plan.update(rendered)
    plan.update(
        {
            "state": "rendered",
            "production_mode": "digital_human_primary",
            "digital_human_mode": digital_human_mode,
            "provider_applied_voice_settings": applied_voice_settings,
            "artifact_binding": binding,
        }
    )
    if profile_binding is not None:
        _attach_profile_snapshot_binding(plan, profile_binding)
    plan_path.write_text(
        json.dumps(plan, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    update_one_click_job(
        job_id,
        stage="verify_speech",
        progress=72,
        message="数字人原片已下载，正在核对新文案与实际语音",
        digital_human_binding=binding,
        provider_applied_voice_settings=applied_voice_settings,
    )
    transcript_path = render_dir / "digital-human-transcript.json"
    segments = transcribe(source_path, transcript_path, model="base")
    actual_script = _segments_text(segments)
    verification = verify_spoken_script(script, actual_script)
    supported_voice_settings = _supported_voice_settings(delivery_profile)
    delivery = dict(delivery_profile or {})
    verification.update(
        _speech_delivery_diagnostics(
            segments,
            actual_script,
            target_speed=float(supported_voice_settings["speed"]),
            emphasis_words=list(delivery.get("emphasis_words") or []),
            pause_plan=list(delivery.get("pause_plan") or []),
            loudness_diagnostics=_audio_loudness_diagnostics(source_path),
        )
    )
    verification["transcript_match"] = bool(verification.get("passed"))
    manual_review_reasons = _speech_manual_review_reasons(verification)
    verification["manual_review_reasons"] = manual_review_reasons
    verification["needs_manual_review"] = bool(
        verification["transcript_match"] and manual_review_reasons
    )
    verification["status"] = (
        "blocking_asr_mismatch"
        if not verification["transcript_match"]
        else (
            "needs_manual_review"
            if verification["needs_manual_review"]
            else "passed"
        )
    )
    verification.update(
        {
            "expected_script": script,
            "script_fingerprint": script_fingerprint,
            "provider": binding.get("provider"),
            "digital_human_mode": binding.get("mode"),
            "provider_video_id": binding.get("provider_video_id"),
            "provider_task_id": binding.get("provider_task_id"),
            "raw_file_sha256": binding.get("raw_file_sha256"),
            "raw_file_size": binding.get("raw_file_size"),
            "actual_transcript": actual_script,
            "transcript_path": str(transcript_path),
            "verified_at": now_iso(),
        }
    )
    if profile_binding is not None:
        _attach_profile_snapshot_binding(verification, profile_binding)
    (render_dir / "speech_verification.json").write_text(
        json.dumps(verification, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    if not verification["passed"]:
        raise RuntimeError("数字人实际语音与冻结新文案不一致，已阻止进入 HyperFrames 剪辑")
    if verification["needs_manual_review"]:
        manual_review_message = "；".join(manual_review_reasons) + "，需要人工复核"
        update_one_click_job(
            job_id,
            state="needs_manual_review",
            stage="verify_speech",
            progress=72,
            message=manual_review_message,
            publish_allowed=False,
            speech_verification=verification,
            digital_human_binding=binding,
            provider_applied_voice_settings=applied_voice_settings,
        )
    plan.update(
        {
            "state": (
                "needs_manual_review"
                if verification["needs_manual_review"]
                else "speech_verified"
            ),
            "production_mode": "digital_human_primary",
            "digital_human_mode": digital_human_mode,
            "speech_verification": verification,
            "artifact_binding": binding,
        }
    )
    plan_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        "source_path": source_path,
        "segments": segments,
        "speech_verification": verification,
        "digital_human": plan,
        "script_fingerprint": script_fingerprint,
    }


_HYPERFRAMES_TRANSIENT_ERRORS = (
    "timeout",
    "timed out",
    "unexpected eof",
    "connection reset",
    "connection refused",
    "page crashed",
    "browser process interrupted",
    "browser process exited",
    "browser closed",
    "browser crashed",
    "chromium crashed",
    "chromium exited",
    "process interrupted",
    "render process interrupted",
    "render process exited",
    "killed",
    "signal",
    "网络超时",
    "连接重置",
    "浏览器进程中断",
    "渲染进程中断",
)
_HYPERFRAMES_DETERMINISTIC_ERRORS = (
    "missing runtime",
    "runtime not found",
    "lint",
    "compile",
    "syntax",
    "layout",
    "safe area",
    "qa hard",
    "preflight",
    "运行时缺失",
    "编译",
    "语法",
    "布局",
    "安全区",
)


def _hyperframes_transient_failure(result: dict[str, Any]) -> str:
    """Return the whitelisted transient renderer error, otherwise empty."""

    if result.get("state") != "render_repair_required":
        return ""
    failed_stage = str(result.get("failed_stage") or "").strip().lower()
    error = str(result.get("error") or "").strip()
    lowered = error.lower()
    if failed_stage == "preflight" or any(
        token in lowered for token in _HYPERFRAMES_DETERMINISTIC_ERRORS
    ):
        return ""
    if not any(token in lowered for token in _HYPERFRAMES_TRANSIENT_ERRORS):
        return ""
    return error


def _run_one_click_attempt(job_id: str) -> None:
    """Run one one-click attempt; recovery policy belongs to the public worker."""

    validate_job_id(job_id)
    work_dir = ONE_CLICK_DIR / job_id
    try:
        previous_payload = load_one_click_job(job_id)
        _require_verified_ip_snapshot(
            job_id, payload=previous_payload, action="继续内容生产"
        )
        profile_binding = _profile_snapshot_binding(previous_payload)
        resume_stage = str(previous_payload.get("resume_stage") or "")
        requires_confirmed_authority = _requires_confirmed_production_authority(
            previous_payload
        )
        confirmed_approved_script = ""
        confirmed_script_fingerprint = ""
        if requires_confirmed_authority:
            try:
                (
                    confirmed_approved_script,
                    confirmed_script_fingerprint,
                ) = _confirmed_approved_script_and_fingerprint(previous_payload)
            except ValueError as error:
                raise RuntimeError(
                    "已确认内容与冻结主稿不一致，已阻止继续制作"
                ) from error
        resume_copy_package = (
            dict(previous_payload.get("copy") or {})
            if requires_confirmed_authority
            else {}
        )
        digital_human_mode = str(
            previous_payload.get("digital_human_mode") or "heygen_api_auto"
        )
        copy_package, benchmark, benchmark_analysis, workspace = _prepare_frozen_copy(
            job_id, work_dir, previous_payload
        )
        copy_package = _bind_profile_snapshot_to_copy_package(
            copy_package, profile_binding
        )
        approved_script = confirmed_approved_script or str(
            copy_package.get("short_script")
            or copy_package.get("shootable_script")
            or ""
        ).strip()
        script_fingerprint = confirmed_script_fingerprint or hashlib.sha256(
            approved_script.encode("utf-8")
        ).hexdigest()
        if confirmed_approved_script:
            copy_package["short_script"] = approved_script
        copy_package["shootable_script"] = approved_script
        copy_package["approved_script_variant"] = "short_15_25"
        copy_package["long_script_rendered"] = False
        if not previous_payload.get("style_selection") and resume_stage != "verify_speech":
            update_one_click_job(
                job_id,
                copy=copy_package,
                approved_script=approved_script,
                script_fingerprint=script_fingerprint,
                benchmark=benchmark,
                benchmark_analysis=benchmark_analysis,
                workspace_summary={
                    "account": dict(workspace.get("account") or {}),
                    "assets": list(workspace.get("assets") or []),
                },
                production_mode="digital_human_primary",
                primary_renderer="HyperFrames",
                publish_allowed=False,
            )
            prepare_content_review(job_id)
            return
        style_selection = dict(previous_payload.get("style_selection") or {})
        content_review = dict(previous_payload.get("content_review") or {})
        delivery_profile = dict(content_review.get("delivery_profile") or {})
        if style_selection:
            expected_fingerprint = str(content_review.get("script_fingerprint") or "")
            if style_selection.get("content_fingerprint") != expected_fingerprint:
                raise RuntimeError("冻结内容已变化，请重新确认 HyperFrames 制作风格")
        render_job_id = (
            str(previous_payload.get("render_job_id") or "")
            if resume_copy_package
            else ""
        ) or f"oneclick-{job_id[:10]}"
        expected_render_dir = _render_dir_for({"render_job_id": render_job_id})
        if expected_render_dir is None:
            raise RuntimeError("渲染任务目录不合法，已阻止读取或写入任务目录外的文件")
        created_render_dir = create_job_dir(render_job_id)
        if created_render_dir.resolve() != expected_render_dir:
            raise RuntimeError("渲染任务目录与 JOBS_DIR 边界不一致")
        render_dir = expected_render_dir
        engine_settings = load_engine_settings()
        update_one_click_job(
            job_id,
            render_job_id=render_job_id,
            copy=copy_package,
            approved_script=approved_script,
            script_fingerprint=script_fingerprint,
            production_mode="digital_human_primary",
            digital_human_mode=digital_human_mode,
            stage="digital_human",
            progress=62,
            message=(
                "HeyGen 网页成片已导入，正在核对实际语音"
                if resume_stage == "verify_speech" and digital_human_mode == "heygen_web_manual"
                else "新文案已冻结，正在用本人克隆音色生成数字人新口播"
            ),
        )
        if digital_human_mode == "heygen_web_manual" and resume_stage == "style_confirmed":
            handoff = prepare_heygen_web_handoff(
                render_dir=render_dir,
                copy_package=copy_package,
                engine_settings=engine_settings,
                approved_script=approved_script,
                script_fingerprint=script_fingerprint,
                delivery_profile=delivery_profile,
                profile_snapshot_binding=profile_binding,
            )
            update_one_click_job(
                job_id,
                state="awaiting_manual",
                stage="heygen_web_manual",
                progress=65,
                message=handoff["message"],
                copy=copy_package,
                manual_handoff=handoff,
                digital_human={
                    "state": "awaiting_manual",
                    "provider": "heygen_web",
                    "message": handoff["message"],
                },
                resume_stage="style_confirmed",
            )
            return
        if resume_stage == "hyperframes_plan":
            checkpoint_payload = {
                **previous_payload,
                "render_job_id": render_job_id,
                "copy": copy_package,
                "approved_script": approved_script,
                "script_fingerprint": script_fingerprint,
                "content_review": content_review,
                "style_selection": style_selection,
            }
            if select_safe_resume_stage(checkpoint_payload) != "hyperframes_plan":
                raise RuntimeError(
                    "HyperFrames 重渲染断点复核失败：数字人绑定、语音、时间轴或风格已失效"
                )
            source_path = render_dir / "digital-human-raw.mp4"
            aligned = list(previous_payload.get("aligned_segments") or [])
            source_segments = [
                Segment(
                    float(item.get("start") or 0.0),
                    float(item.get("end") or 0.0),
                    str(item.get("text") or ""),
                )
                for item in aligned
            ]
            speech_verification = _read_json(render_dir / "speech_verification.json")
            digital_human = dict(previous_payload.get("digital_human") or {})
            update_one_click_job(
                job_id,
                stage="hyperframes_plan",
                progress=75,
                message="已复用数字人原片和语音核验，只重做 HyperFrames 包装",
            )
        else:
            primary_source = _prepare_digital_human_primary_source(
                job_id=job_id,
                work_dir=work_dir,
                render_dir=render_dir,
                copy_package=copy_package,
                engine_settings=engine_settings,
                workspace=workspace,
                digital_human_mode=digital_human_mode,
                approved_script=approved_script,
                approved_script_fingerprint=script_fingerprint,
                delivery_profile=delivery_profile,
                profile_snapshot_binding=profile_binding,
            )
            source_path = Path(primary_source["source_path"])
            source_segments = list(primary_source["segments"])
            speech_verification = dict(primary_source["speech_verification"])
            digital_human = dict(primary_source["digital_human"])
            update_one_click_job(
                job_id,
                aligned_segments=[asdict(item) for item in source_segments],
            )
            if speech_verification.get("needs_manual_review"):
                return
        update_one_click_job(
            job_id,
            digital_human=digital_human,
            speech_verification=speech_verification,
            stage="hyperframes_plan" if style_selection else "legacy_plan",
            progress=75,
            message="新文案与新语音一致，正在生成 HyperFrames 剪辑时间轴",
        )
        rule_library = load_production_rules()
        production_plan = build_production_plan(
            segments=[asdict(item) for item in source_segments],
            package=copy_package,
            duration=media_duration(probe_media(source_path)),
            visual_cards=list(copy_package.get("visual_cards", [])),
            rules=list(rule_library.get("rules", [])),
            batch_seconds=30,
        )
        copy_package["production_plan"] = production_plan
        copy_package["visual_cards"] = production_plan["visual_cards"]
        copy_package["production_rules"] = rule_library
        copy_package["automation_summary"].update(
            {
                "render_batches": production_plan["summary"]["batches"],
                "semantic_tasks": production_plan["summary"]["semantic_tasks"],
                "production_rules": len(rule_library.get("rules", [])),
                "visual_beats": production_plan["summary"]["visual_beats"],
                "visual_beat_interval": production_plan["summary"]["visual_beat_interval"],
            }
        )
        bgm = _select_bgm()
        copy_package["automation_summary"]["bgm"] = (
            f"已自动匹配：{bgm.get('title') or bgm['asset_id']}" if bgm else "素材库暂无授权BGM，安全留空"
        )
        (work_dir / "copy_package.json").write_text(
            json.dumps(copy_package, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        (render_dir / "one_click_package.json").write_text(
            json.dumps(copy_package, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        (render_dir / "benchmark_deep_analysis.json").write_text(
            json.dumps(benchmark_analysis, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        (render_dir / "automation_report.json").write_text(
            json.dumps(
                {
                    "compliance_audit": copy_package.get("compliance_audit"),
                    "alternate_compliance_audit": copy_package.get("alternate_compliance_audit"),
                    "script_variants": copy_package.get("script_variants"),
                    "editor_recommendations": copy_package.get("editor_recommendations"),
                    "style_profile": copy_package.get("style_profile"),
                    "topic_candidates": copy_package.get("topic_candidates"),
                    "cover_variants": copy_package.get("cover_variants"),
                    "visual_cards": copy_package.get("visual_cards"),
                    "platform_packages": copy_package.get("platform_packages"),
                    "production_plan": copy_package.get("production_plan"),
                    "production_rules": copy_package.get("production_rules"),
                    "benchmark_deep_analysis": benchmark_analysis,
                    "profile_snapshot": profile_binding,
                    "summary": copy_package.get("automation_summary"),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        spec = JobSpec(
            title=copy_package["title"],
            hook=copy_package["hook"],
            content_line=str(copy_package.get("content_line") or "education"),
            objective="认知",
            transcript_override=[asdict(item) for item in source_segments],
            source_name="HeyGen数字人新口播",
            source_url=None,
            script_id=f"auto-{job_id}",
            script_body=approved_script,
            benchmark_asset_id=benchmark["asset_id"],
            benchmark_title=benchmark.get("title"),
            benchmark_url=benchmark.get("source_url"),
            benchmark_path=None,
            benchmark_notes=list(
                benchmark_analysis.get("summary", {}).get("reusable_rules", [])
                or copy_package.get("benchmark_patterns", [])
            ),
            rebuild_hook=False,
            hook_source_override=None,
            visual_cards=list(copy_package.get("visual_cards", [])),
            platform_packages=dict(copy_package.get("platform_packages", {})),
            production_plan=dict(copy_package.get("production_plan", {})),
            visual_beats=list(
                copy_package.get("production_plan", {})
                .get("visual_beat_plan", {})
                .get("beats", [])
            ),
            visual_beat_context={
                key: copy_package.get(key)
                for key in (
                    "title",
                    "hook",
                    "audience",
                    "pain",
                    "result",
                    "evidence",
                    "keywords",
                    "related_terms",
                )
            },
            bgm_path=str(bgm["path"]) if bgm else None,
            bgm_asset_id=str(bgm["asset_id"]) if bgm else None,
        )
        if style_selection:
            update_one_click_job(
                job_id,
                render_job_id=render_job_id,
                copy=copy_package,
                stage="hyperframes_plan",
                progress=78,
                message="正在把冻结稿、语音时间轴和已选风格写入可编辑 HyperFrames 项目",
            )
            hyperframes = render_hyperframes_primary(
                source_video=source_path,
                output_dir=render_dir,
                approved_script=approved_script,
                aligned_segments=[asdict(item) for item in source_segments],
                scene_plan=production_plan,
                style_selection=style_selection,
                brand_profile=load_brand_profile(),
                profile_snapshot_binding=profile_binding,
            )
            if hyperframes.get("state") != "rendered":
                transient_error = _hyperframes_transient_failure(hyperframes)
                if transient_error:
                    update_one_click_job(job_id, hyperframes=hyperframes)
                    raise RuntimeError(
                        f"HyperFrames 本地运行时瞬时中断：{transient_error}"
                    )
                update_one_click_job(
                    job_id,
                    state="render_repair_required",
                    stage="render_repair_required",
                    progress=84,
                    message=str(
                        hyperframes.get("shortest_repair_action")
                        or "HyperFrames 渲染需要修复，任务已停在断点"
                    ),
                    hyperframes=hyperframes,
                    publish_allowed=False,
                )
                return
            update_one_click_job(
                job_id,
                stage="hyperframes_qa",
                progress=92,
                message="HyperFrames 主版已渲染，正在生成三比例封面、发布包和 QA 报告",
            )
            final_video = render_dir / "final.mp4"
            shutil.copy2(Path(str(hyperframes["final_video"])), final_video)
            final_probe = probe_media(final_video)
            final_duration = media_duration(final_probe)
            cover_manifest = generate_viral_covers(
                final_video,
                render_dir,
                title=spec.title,
                hook=spec.hook,
                suggested_hooks=list(copy_package.get("cover_variants") or []),
            )
            pack = publish_pack(spec, final_duration)
            _attach_profile_snapshot_binding(pack, profile_binding)
            _atomic_write_json(render_dir / "publish_pack.json", pack)
            write_markdown_pack(render_dir / "publish_pack.md", pack)
            _atomic_write_json(
                render_dir / "qa_report.json",
                {
                    "state": "human_review_required",
                    "renderer": "HyperFrames",
                    "final": final_probe,
                    "checks": {
                        "frozen_script_used": True,
                        "style_confirmed": True,
                        "silent_fallback": False,
                        "publish_blocked": True,
                        "cover_v2_generated": True,
                    },
                    "style_selection": style_selection,
                    "profile_snapshot": profile_binding,
                },
            )
            result = {
                "duration": final_duration,
                "final_video": str(final_video),
                "cover": str(render_dir / "cover.jpg"),
                "cover_manifest": cover_manifest,
                "publish_pack": str(render_dir / "publish_pack.md"),
                "qa_report": str(render_dir / "qa_report.json"),
                "renderer": "HyperFrames",
                "hyperframes": hyperframes,
                "style_selection": style_selection,
                "profile_snapshot": profile_binding,
                "publish_allowed": False,
            }
            _write_render_review_status(render_dir)
            static_visual_materials = {
                "state": "not_used",
                "provider": "HyperFrames semantic scenes",
                "images": [],
            }
            visual_materials = {
                "state": "not_used",
                "provider": "HyperFrames semantic scenes",
                "clips": [],
            }
            visual_fallback = {
                "state": "not_needed",
                "provider": "HyperFrames",
                "clips": [],
            }
        else:
            update_one_click_job(
                job_id,
                render_job_id=render_job_id,
                copy=copy_package,
                stage="visual_materials",
                progress=78,
                message="历史任务正在沿用原渲染路径，不改变既有产物",
            )
            static_visual_materials = generate_static_visuals(
                copy_package=copy_package,
                output_dir=render_dir / "static-visual-assets",
                settings=engine_settings,
            )
            generated_keyframes = [
                item
                for item in static_visual_materials.get("images", [])
                if item.get("state") == "generated"
            ]
            visual_materials = generate_visual_materials(
                copy_package=copy_package,
                output_dir=render_dir / "visual-assets",
                settings=engine_settings,
                reference_images=generated_keyframes,
            )
            generated_motion = [
                item
                for item in visual_materials.get("clips", [])
                if item.get("state") == "generated"
            ]
            visual_fallback = (
                {"state": "not_needed", "provider": "none", "clips": []}
                if generated_motion
                else _static_keyframes_as_visual_manifest(static_visual_materials, render_dir)
            )
            cutaway_materials = visual_materials if generated_motion else visual_fallback
            result = process_video(source_path, spec, render_dir, model="tiny")
            result = apply_latest_cinematic_finish(
                job_id,
                render_dir,
                result,
                copy_package,
                visual_materials=cutaway_materials,
            )
        _atomic_write_json(render_dir / "static_visual_materials.json", static_visual_materials)
        _atomic_write_json(render_dir / "visual_materials.json", visual_materials)
        result["visual_materials"] = visual_materials
        result["static_visual_materials"] = static_visual_materials
        result["visual_fallback"] = visual_fallback
        if result.get("visual_beat_plan"):
            copy_package["production_plan"]["visual_beat_plan"] = result["visual_beat_plan"]
            copy_package["production_plan"]["summary"].update(
                {
                    "visual_beats": result["visual_beat_plan"]["summary"]["beat_count"],
                    "visual_beat_interval": result["visual_beat_plan"]["summary"]["average_interval_seconds"],
                }
            )
            copy_package["automation_summary"].update(
                {
                    "visual_beats": result["visual_beat_plan"]["summary"]["beat_count"],
                    "visual_beat_interval": result["visual_beat_plan"]["summary"]["average_interval_seconds"],
                }
            )
            for package_path in (
                work_dir / "copy_package.json",
                render_dir / "one_click_package.json",
            ):
                package_path.write_text(
                    json.dumps(copy_package, ensure_ascii=False, indent=2), encoding="utf-8"
                )
        final_video_url = f"/api/jobs/{render_job_id}/files/final.mp4"
        digital_human.update(
            {
                "state": "succeeded",
                "message": "新文案、新语音、数字人口播与 HyperFrames 主成片均已生成",
                "final_video": str(result.get("final_video") or render_dir / "final.mp4"),
            }
        )
        (render_dir / "digital_human_plan.json").write_text(
            json.dumps(digital_human, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        result["digital_human"] = digital_human
        result["speech_verification"] = speech_verification
        result["production_mode"] = "digital_human_primary"
        result["approved_script"] = approved_script
        result["script_fingerprint"] = script_fingerprint
        result["outputs"] = {
            "digital_human": {
                "state": "succeeded",
                "label": "数字人新口播 HyperFrames 主版",
                "url": final_video_url,
                "message": digital_human["message"],
            },
            "visual_materials": {
                "state": visual_materials.get("state"),
                "provider": visual_materials.get("provider"),
                "generated": len(
                    [item for item in visual_materials.get("clips", []) if item.get("state") == "generated"]
                ),
                "inserted": bool(visual_materials.get("inserted_into_video")),
            },
            "static_visual_materials": {
                "state": static_visual_materials.get("state"),
                "provider": static_visual_materials.get("provider"),
                "generated": len(
                    [
                        item
                        for item in static_visual_materials.get("images", [])
                        if item.get("state") == "generated"
                    ]
                ),
                "inserted": bool(static_visual_materials.get("inserted_into_video")),
            },
        }
        completion_updates = {
            "result": result,
            "digital_human": digital_human,
            "speech_verification": speech_verification,
            "profile_snapshot": profile_binding,
            "approved_script": approved_script,
            "script_fingerprint": script_fingerprint,
            "production_mode": "digital_human_primary",
            "final_video_url": final_video_url,
            "digital_human_video_url": final_video_url,
            "static_visual_materials": static_visual_materials,
            "visual_materials": visual_materials,
            "review_job_id": render_job_id,
        }
        form_selection = dict(previous_payload.get("form_selection") or {})
        if form_selection:
            authority_generation_id = str(
                previous_payload.get("authority_generation_id")
                or previous_payload.get("generation_id")
                or form_selection.get("generation_id")
                or ""
            ).strip()
            selected_form_id = str(form_selection.get("form_id") or "").strip()
            selected_form_version = str(
                form_selection.get("form_version") or ""
            ).strip()
            qa_director_plan = dict(production_plan)
            qa_director_plan.update(
                {
                    "form_id": selected_form_id,
                    "form_type": str(form_selection.get("form_type") or ""),
                    "form_version": selected_form_version,
                    "presentation_mode": str(
                        form_selection.get("presentation_mode") or ""
                    ),
                    "style_id": str(
                        dict(previous_payload.get("style_selection") or {}).get(
                            "style_id"
                        )
                        or ""
                    ),
                    "style_version": str(
                        dict(previous_payload.get("style_selection") or {}).get(
                            "style_version"
                        )
                        or ""
                    ),
                    "generation_id": authority_generation_id,
                }
            )
            qa_artifacts = {
                "generation_id": authority_generation_id,
                "result": result,
                "evidence_assets": list(
                    previous_payload.get("evidence_assets") or []
                ),
                "paid_calls": list(
                    previous_payload.get("incremental_paid_calls") or []
                ),
            }
            qa_context = dict(previous_payload.get("form_qa_context") or {})
            qa_context.update(
                {
                    "expected_form_id": selected_form_id,
                    "expected_form_version": selected_form_version,
                    "generation_id": authority_generation_id,
                }
            )
            qa_context.setdefault(
                "facts_confirmed",
                not bool(previous_payload.get("unconfirmed_fact_ids")),
            )
            qa_context.setdefault(
                "authorizations_complete",
                not bool(previous_payload.get("missing_authorization_refs")),
            )
            qa_context.setdefault(
                "digital_human_authorization_confirmed",
                bool(previous_payload.get("authorization_refs")),
            )
            qa_context.setdefault(
                "subtitle_alignment_confirmed",
                speech_verification.get("passed") is True
                and speech_verification.get("transcript_match") is True,
            )
            qa_context.setdefault(
                "paid_calls_confirmed",
                all(
                    item.get("confirmed") is True
                    for item in qa_artifacts["paid_calls"]
                    if isinstance(item, dict)
                ),
            )
            finalize_completed_form_render(
                job_id,
                director_plan=qa_director_plan,
                render_artifacts=qa_artifacts,
                context=qa_context,
                completion_updates=completion_updates,
            )
        else:
            finalize_completed_form_render(
                job_id,
                director_plan={},
                render_artifacts={"paid_calls": [], "evidence_assets": []},
                context={},
                completion_updates=completion_updates,
            )
    except Exception:
        raise


_AUTO_RECOVERY_BLOCKED_STATES = {
    "awaiting_style_selection",
    "awaiting_manual",
    "awaiting_final_review",
    "paused",
    "render_repair_required",
    "failed_needs_action",
    "succeeded",
}
_AUTO_RECOVERY_BLOCKED_STAGES = {
    "STYLE_SELECTION_REQUIRED",
    "final_review",
    "heygen_web_manual",
    "render_repair_required",
    "hyperframes_qa",
    "complete",
}
def _automatic_recovery_is_stopped(payload: dict[str, Any]) -> bool:
    state = str(payload.get("state") or "")
    stage = str(payload.get("stage") or payload.get("failed_stage") or "")
    return (
        state in _AUTO_RECOVERY_BLOCKED_STATES
        or stage in _AUTO_RECOVERY_BLOCKED_STAGES
        or stage.startswith("hyperframes_qa")
    )


def _claim_one_click_attempt(job_id: str) -> dict[str, Any]:
    """Atomically claim only queued or fully prepared recovery work."""

    with JOB_LOCK:
        payload = load_one_click_job(job_id, include_render=False)
        if _automatic_recovery_is_stopped(payload):
            return {}
        state = str(payload.get("state") or "")
        if state == "auto_repairing":
            generation = int(payload.get("recovery_generation") or 0)
            attempts = int(payload.get("auto_recovery_attempts") or 0)
            recovery_token = str(payload.get("recovery_attempt_token") or "")
            if (
                not recovery_token
                or int(payload.get("prepared_recovery_generation") or -1)
                != generation
                or int(payload.get("prepared_auto_recovery_attempts") or -1)
                != attempts
                or str(payload.get("prepared_recovery_attempt_token") or "")
                != recovery_token
            ):
                return {}
        elif state != "queued":
            return {}
        attempt_token = uuid.uuid4().hex
        return update_one_click_job(
            job_id,
            state="running",
            active_attempt_token=attempt_token,
            attempt_recovery_generation=int(payload.get("recovery_generation") or 0),
            attempt_auto_recovery_attempts=int(
                payload.get("auto_recovery_attempts") or 0
            ),
            attempt_started_at=now_iso(),
        )


def _remaining_recovery_delay(payload: dict[str, Any]) -> float:
    value = str(payload.get("next_recovery_at") or "").strip()
    if not value:
        return 0.0
    try:
        target = datetime.fromisoformat(value)
        if target.tzinfo is None:
            target = target.astimezone()
    except ValueError:
        return 0.0
    return max(0.0, (target - datetime.now().astimezone()).total_seconds())


def _prepare_persisted_recovery(
    job_id: str,
    sleep_fn: Callable[[float], None],
    *,
    delay_override: float | None = None,
) -> bool:
    """Wait, CAS the persisted recovery token, then prepare its safe checkpoint."""

    with JOB_LOCK:
        snapshot = load_one_click_job(job_id, include_render=False)
        if snapshot.get("state") != "auto_repair_waiting":
            return False
        generation = int(snapshot.get("recovery_generation") or 0)
        attempts = int(snapshot.get("auto_recovery_attempts") or 0)
        recovery_token = str(snapshot.get("recovery_attempt_token") or "")
        next_recovery_at = str(snapshot.get("next_recovery_at") or "")
        if generation <= 0 or attempts <= 0 or not recovery_token or not next_recovery_at:
            return False
    delay = (
        max(0.0, float(delay_override))
        if delay_override is not None
        else _remaining_recovery_delay(snapshot)
    )
    if delay > 0:
        sleep_fn(delay)
    with JOB_LOCK:
        current = load_one_click_job(job_id, include_render=False)
        if (
            current.get("state") != "auto_repair_waiting"
            or int(current.get("recovery_generation") or 0) != generation
            or int(current.get("auto_recovery_attempts") or 0) != attempts
            or str(current.get("recovery_attempt_token") or "") != recovery_token
            or str(current.get("next_recovery_at") or "") != next_recovery_at
        ):
            return False
        prepared = prepare_automatic_recovery(
            job_id,
            expected_generation=generation,
            expected_attempts=attempts,
            expected_recovery_token=recovery_token,
        )
        return bool(
            prepared.get("state") == "auto_repairing"
            and int(prepared.get("prepared_recovery_generation") or -1) == generation
            and int(prepared.get("prepared_auto_recovery_attempts") or -1) == attempts
            and str(prepared.get("prepared_recovery_attempt_token") or "")
            == recovery_token
        )


def _mark_auto_recovery_terminal(
    job_id: str,
    *,
    message: str,
    error: Exception | None = None,
    original_error: Exception | str | None = None,
    event: str = "auto_recovery_stopped",
    expected_attempt_token: str = "",
    expected_recovery_generation: int | None = None,
    expected_recovery_token: str = "",
) -> dict[str, Any]:
    """Fail closed when recovery must not continue or preparation cannot validate."""

    with JOB_LOCK:
        payload = load_one_click_job(job_id, include_render=False)
        if _automatic_recovery_is_stopped(payload):
            return payload
        if (
            (expected_attempt_token and str(payload.get("active_attempt_token") or "") != expected_attempt_token)
            or (
                expected_recovery_generation is not None
                and int(payload.get("recovery_generation") or 0)
                != expected_recovery_generation
            )
            or (
                expected_recovery_token
                and str(payload.get("recovery_attempt_token") or "")
                != expected_recovery_token
            )
        ):
            return payload
        original_text = str(
            payload.get("original_error") or original_error or error or ""
        )[-3000:]
        entry: dict[str, Any] = {
            "event": event,
            "recorded_at": now_iso(),
            "message": message,
        }
        if error is not None:
            entry["technical_detail"] = str(error)[-3000:]
        return update_one_click_job(
            job_id,
            state="failed_needs_action",
            recovery_history=_append_recovery_history(payload, entry),
            message=message,
            error=original_text,
            original_error=original_text,
            active_attempt_token="",
        )


def _record_auto_recovery_success(job_id: str) -> None:
    try:
        with JOB_LOCK:
            payload = load_one_click_job(job_id, include_render=False)
            if (
                int(payload.get("auto_recovery_attempts") or 0) <= 0
                or payload.get("state") != "succeeded"
            ):
                return
            history = _append_recovery_history(
                payload,
                {
                    "event": "auto_recovery_succeeded",
                    "succeeded_at": now_iso(),
                    "attempts": int(payload.get("auto_recovery_attempts") or 0),
                },
            )
            update_one_click_job(job_id, recovery_history=history)
    except Exception:
        return


def _best_effort_terminal(job_id: str, **kwargs: Any) -> None:
    try:
        _mark_auto_recovery_terminal(job_id, **kwargs)
    except Exception:
        return


def _ip_snapshot_worker_ready(payload: dict[str, Any]) -> bool:
    try:
        _require_verified_ip_snapshot(
            str(payload["job_id"]),
            payload=payload,
            action="启动内容生产",
        )
    except ValueError:
        return False
    if str(payload.get("state") or "") == "ip_snapshot_frozen":
        update_one_click_job(
            str(payload["job_id"]),
            state="queued",
            stage="queued",
            progress=10,
            message="IP 资料冻结快照已核验，正在准备内容",
            publish_allowed=False,
        )
    return True


def run_one_click_job(
    job_id: str, sleep_fn: Callable[[float], None] = time.sleep
) -> None:
    """Run one job with bounded, artifact-validated local recovery only."""

    validate_job_id(job_id)
    with JOB_LOCK:
        if job_id in ACTIVE_JOBS:
            return
        ACTIVE_JOBS.add(job_id)
    pending_delay: float | None = None
    try:
        while True:
            try:
                persisted = load_one_click_job(job_id, include_render=False)
            except Exception:
                return
            if not _ip_snapshot_worker_ready(persisted):
                return
            if _automatic_recovery_is_stopped(persisted):
                return
            if persisted.get("state") == "auto_repair_waiting":
                generation = int(persisted.get("recovery_generation") or 0)
                recovery_token = str(persisted.get("recovery_attempt_token") or "")
                original_error = str(persisted.get("original_error") or persisted.get("error") or "")
                try:
                    prepared = _prepare_persisted_recovery(
                        job_id, sleep_fn, delay_override=pending_delay
                    )
                except Exception as recovery_error:
                    _best_effort_terminal(
                        job_id,
                        message="自动恢复前的断点校验失败，任务已停在人工处理状态",
                        error=recovery_error,
                        original_error=original_error,
                        event="auto_recovery_prepare_failed",
                        expected_recovery_generation=generation,
                        expected_recovery_token=recovery_token,
                    )
                    return
                pending_delay = None
                if not prepared:
                    return
                continue
            try:
                claimed = _claim_one_click_attempt(job_id)
            except Exception as claim_error:
                _best_effort_terminal(
                    job_id,
                    message="本地任务状态读取或保存失败，请检查任务目录权限和磁盘状态后重试",
                    error=claim_error,
                    original_error=claim_error,
                    event="claim_persistence_failed",
                )
                return
            if not claimed:
                return
            attempt_token = str(claimed.get("active_attempt_token") or "")
            attempt_generation = int(claimed.get("recovery_generation") or 0)
            try:
                _run_one_click_attempt(job_id)
            except Exception as error:
                try:
                    diagnosis = record_failure_diagnosis(
                        job_id,
                        error,
                        expected_attempt_token=attempt_token,
                        expected_recovery_generation=attempt_generation,
                    )
                except Exception as diagnosis_error:
                    _best_effort_terminal(
                        job_id,
                        message="故障诊断未能完成，请保留原始错误后人工处理",
                        error=diagnosis_error,
                        original_error=error,
                        event="auto_recovery_diagnosis_failed",
                        expected_attempt_token=attempt_token,
                        expected_recovery_generation=attempt_generation,
                    )
                    return
                if diagnosis.get("state") != "auto_repair_waiting":
                    return
                pending_delay = float(
                    (diagnosis.get("failure_summary") or {}).get(
                        "next_delay_seconds"
                    )
                    or 0
                )
                continue
            else:
                try:
                    _record_auto_recovery_success(job_id)
                except Exception:
                    pass
                return
    finally:
        with JOB_LOCK:
            ACTIVE_JOBS.discard(job_id)
