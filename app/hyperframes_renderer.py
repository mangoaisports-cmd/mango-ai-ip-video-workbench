from __future__ import annotations

import copy
import html
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any, get_origin, get_type_hints

from app.form_contracts import (
    DirectorPlan,
    DirectorPlanShot,
    FallbackEvent,
    MissingFallbackRecordError,
)
from app.production_planning import director_plan_content_hash, stable_fingerprint
from app.runtime_paths import resolve_runtime_paths
from app.runtime_settings import resolve_runtime_settings


RUNTIME_PATHS = resolve_runtime_paths()
RUNTIME_SETTINGS = resolve_runtime_settings(paths=RUNTIME_PATHS)
DEFAULT_RUNTIME_DIR = RUNTIME_SETTINGS.hyperframes_runtime_dir
DEFAULT_HYPERFRAMES_BIN = RUNTIME_SETTINGS.hyperframes_bin
KNOWN_TOOL_PATHS: dict[str, tuple[Path, ...]] = {}
DIRECTOR_PLAN_MANIFEST_FIELDS = (
    "form_type",
    "presentation_mode",
    "qa_profile",
    "shot_plan",
    "source_fingerprints",
)
FALLBACK_EVENT_EXTENSION_FIELDS = {
    "stage",
    "original_route",
    "fallback_route",
    "reason_code",
    "explicit_fallback",
    "affected_segment_ids",
    "requires_user_review",
}
COMPATIBILITY_FALLBACK_STATUSES = frozenset({"recorded", "fallback", "blocked"})
COMPATIBILITY_FALLBACK_TRIGGERS = frozenset(
    {
        "authorization_missing",
        "real_process_asset_missing",
        "ip_qa_media_identity_or_feedback_disallowed",
        "ip_qa_ai_content_policy_unsafe",
        "ip_qa_question_source_policy_missing",
        "ip_qa_question_source_policy_unsafe",
        "shot_fact_asset_id_missing",
    }
)
PROFILE_SNAPSHOT_BINDING_FIELDS = (
    "ip_id",
    "content_lane_id",
    "profile_version",
    "profile_snapshot_id",
    "profile_snapshot_sha256",
)


def _normalize_source_video_identity(source_video: Any) -> str:
    """Normalize a video request identity without requiring the file to exist."""
    if isinstance(source_video, (str, os.PathLike)):
        return str(Path(os.path.expanduser(os.fspath(source_video))).resolve(strict=False))
    raise ValueError("authoritative source_video must be str or os.PathLike")


def _normalize_sha256(value: Any) -> str:
    normalized = str(value or "").strip().lower()
    if re.fullmatch(r"[0-9a-f]{64}", normalized):
        normalized = f"sha256:{normalized}"
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", normalized):
        raise ValueError("authoritative source_content_hash must be a SHA-256 hash")
    return normalized


@dataclass(frozen=True)
class _PreparedAuthoritativeRender:
    staged_source: Path
    staging_dir: Path
    content_hash: str
    source_segment_ids: tuple[str, ...]
    compatibility_mode: bool
    fallback_event: FallbackEvent | None
    profile_snapshot_binding: dict[str, Any] | None

    def cleanup(self) -> None:
        shutil.rmtree(self.staging_dir, ignore_errors=True)


def _stage_verified_source(
    source_identity: str, declared_content_hash: str
) -> tuple[Path, Path, str]:
    try:
        source_fd = os.open(source_identity, os.O_RDONLY)
    except OSError as error:
        raise ValueError(
            "authoritative source_video must be an existing regular file"
        ) from error
    staging_dir: Path | None = None
    try:
        with os.fdopen(source_fd, "rb", closefd=True) as source:
            before = os.fstat(source.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise ValueError(
                    "authoritative source_video must be an existing regular file"
                )
            staging_dir = Path(tempfile.mkdtemp(prefix="hyperframes-source-"))
            staged_source = staging_dir / "source.mp4"
            digest = sha256()
            with staged_source.open("xb") as staged:
                while True:
                    chunk = source.read(1024 * 1024)
                    if not chunk:
                        break
                    digest.update(chunk)
                    staged.write(chunk)
                staged.flush()
                os.fsync(staged.fileno())
            after = os.fstat(source.fileno())
            stable_fields = (
                "st_dev",
                "st_ino",
                "st_size",
                "st_mtime_ns",
                "st_ctime_ns",
            )
            if any(
                getattr(before, field) != getattr(after, field)
                for field in stable_fields
            ):
                raise ValueError(
                    "authoritative source_video changed during verification"
                )
        actual_content_hash = f"sha256:{digest.hexdigest()}"
        if actual_content_hash != declared_content_hash:
            raise ValueError("authoritative source_video SHA-256 hash does not match")
        staged_source.chmod(0o400)
        return staged_source, staging_dir, source_identity
    except Exception:
        if staging_dir is not None:
            shutil.rmtree(staging_dir, ignore_errors=True)
        raise


def _profile_snapshot_binding(payload: dict[str, Any]) -> dict[str, Any]:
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
        raise ValueError("IP 资料冻结快照绑定不完整") from error
    if profile_version <= 0 or not all(binding.values()):
        raise ValueError("IP 资料冻结快照绑定不完整")
    return {
        "ip_id": binding["ip_id"],
        "content_lane_id": binding["content_lane_id"],
        "profile_version": profile_version,
        "profile_snapshot_id": binding["profile_snapshot_id"],
        "profile_snapshot_sha256": binding["profile_snapshot_sha256"],
    }


def _normalize_authoritative_render_options(
    *,
    compatibility_mode: Any,
    fallback_event: Any,
    profile_snapshot_binding: Any,
) -> tuple[bool, FallbackEvent | None, dict[str, Any] | None]:
    if type(compatibility_mode) is not bool:
        raise ValueError("authoritative compatibility_mode must be a literal bool")
    normalized_profile = None
    if profile_snapshot_binding is not None:
        if not isinstance(profile_snapshot_binding, dict):
            raise ValueError("IP 资料冻结快照绑定不完整")
        normalized_profile = copy.deepcopy(
            _profile_snapshot_binding(profile_snapshot_binding)
        )
    if not compatibility_mode:
        if fallback_event is not None:
            raise ValueError(
                "authoritative fallback_event requires compatibility_mode=True"
            )
        return False, None, normalized_profile
    if not _has_complete_explicit_fallback_record(fallback_event):
        raise MissingFallbackRecordError(
            "Compatibility rendering requires a complete explicit fallback record"
        )
    return True, copy.deepcopy(fallback_event), normalized_profile


def build_hyperframes_manifest(
    *, director_plan: DirectorPlan, output_dir: Path
) -> dict[str, Any]:
    manifest = {"project_dir": str(Path(output_dir))}
    shot_plan: list[DirectorPlanShot] = director_plan["shot_plan"]
    manifest.update(
        copy.deepcopy(
            {
                "form_type": director_plan["form_type"],
                "presentation_mode": director_plan["presentation_mode"],
                "qa_profile": director_plan["qa_profile"],
                "shot_plan": shot_plan,
                "source_fingerprints": director_plan["source_fingerprints"],
            }
        )
    )
    return manifest


def _has_complete_explicit_fallback_record(fallback_event: Any) -> bool:
    if not isinstance(fallback_event, dict):
        return False
    required_fields = FallbackEvent.__required_keys__
    type_hints = get_type_hints(FallbackEvent)
    if not required_fields <= fallback_event.keys():
        return False
    if not FALLBACK_EVENT_EXTENSION_FIELDS <= fallback_event.keys():
        return False
    if fallback_event["explicit_fallback"] is not True:
        return False
    if not isinstance(fallback_event["requires_user_review"], bool):
        return False
    if fallback_event["trigger"] not in COMPATIBILITY_FALLBACK_TRIGGERS:
        return False
    if fallback_event["status"] not in COMPATIBILITY_FALLBACK_STATUSES:
        return False
    for field in required_fields:
        value = fallback_event[field]
        annotation = type_hints.get(field)
        if annotation is str and (not isinstance(value, str) or not value.strip()):
            return False
        if get_origin(annotation) is list and (
            not isinstance(value, list)
            or not value
            or any(
                not isinstance(segment_id, str) or not segment_id.strip()
                for segment_id in value
            )
        ):
            return False
    for field in ("stage", "original_route", "fallback_route", "reason_code"):
        if not isinstance(fallback_event[field], str) or not fallback_event[field].strip():
            return False
    affected_segment_ids = fallback_event["affected_segment_ids"]
    if not isinstance(affected_segment_ids, list) or not affected_segment_ids:
        return False
    if any(
        not isinstance(segment_id, str) or not segment_id.strip()
        for segment_id in affected_segment_ids
    ):
            return False
    return True


def build_compatibility_render_manifest(
    *,
    director_plan: DirectorPlan,
    fallback_event: FallbackEvent | None,
    output_dir: Path,
) -> dict[str, Any]:
    if not _has_complete_explicit_fallback_record(fallback_event):
        raise MissingFallbackRecordError(
            "Compatibility rendering requires a complete explicit fallback record"
        )
    manifest = build_hyperframes_manifest(
        director_plan=director_plan,
        output_dir=output_dir,
    )
    manifest["fallback_event"] = copy.deepcopy(fallback_event)
    manifest["explicit_fallback"] = True
    return manifest


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(f"{path.suffix}.tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    temporary.replace(path)


def _run_command(
    command: list[str], *, cwd: Path, timeout: int = 1800
) -> dict[str, Any]:
    environment = dict(os.environ)
    completed = subprocess.run(
        command,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        env=environment,
    )
    payload: dict[str, Any] = {
        "command": command,
        "cwd": str(cwd),
        "returncode": completed.returncode,
        "stdout": completed.stdout[-12000:],
        "stderr": completed.stderr[-12000:],
    }
    for candidate in (completed.stdout, completed.stderr):
        try:
            parsed = json.loads(candidate)
        except (TypeError, json.JSONDecodeError):
            continue
        payload["json"] = parsed
        break
    return payload


def _resolve_tool(name: str) -> str:
    discovered = shutil.which(name)
    if discovered:
        return discovered
    for candidate in KNOWN_TOOL_PATHS.get(name, ()):
        if candidate.is_file():
            return str(candidate)
    return ""


def _runtime_dir_from_binary(binary: Path | None) -> Path | None:
    if binary is None or binary.parent.name != ".bin":
        return None
    node_modules = binary.parent.parent
    return node_modules.parent if node_modules.name == "node_modules" else None


def hyperframes_preflight(
    runtime_dir: Path | None = DEFAULT_RUNTIME_DIR,
    *,
    hyperframes_bin: Path | None = DEFAULT_HYPERFRAMES_BIN,
) -> dict[str, Any]:
    configured_binary = Path(hyperframes_bin) if hyperframes_bin is not None else None
    resolved_runtime_dir = (
        Path(runtime_dir)
        if runtime_dir is not None
        else _runtime_dir_from_binary(configured_binary)
    )
    binary = configured_binary or (
        resolved_runtime_dir / "node_modules" / ".bin" / "hyperframes"
        if resolved_runtime_dir is not None
        else None
    )
    gsap = (
        resolved_runtime_dir / "node_modules" / "gsap" / "dist" / "gsap.min.js"
        if resolved_runtime_dir is not None
        else None
    )
    node = _resolve_tool("node")
    ffmpeg = _resolve_tool("ffmpeg")
    node_major = 0
    node_version = ""
    if node:
        try:
            node_version = subprocess.check_output(
                [node, "--version"], text=True, timeout=10
            ).strip()
            match = re.search(r"(\d+)", node_version)
            node_major = int(match.group(1)) if match else 0
        except (OSError, subprocess.SubprocessError, ValueError):
            node_version = "unavailable"
    checks = {
        "runtime_configuration": bool(resolved_runtime_dir or configured_binary),
        "node": bool(node and node_major >= 22),
        "ffmpeg": bool(ffmpeg),
        "hyperframes_binary": bool(binary and binary.is_file()),
        "gsap_runtime": bool(gsap and gsap.is_file()),
        "runtime_dir": bool(resolved_runtime_dir and resolved_runtime_dir.is_dir()),
    }
    ready = all(checks.values())
    missing = [name for name, passed in checks.items() if not passed]
    return {
        "ready": ready,
        "checks": checks,
        "missing": missing,
        "node_version": node_version,
        "node_path": node or "",
        "ffmpeg_path": ffmpeg or "",
        "binary": str(binary) if binary is not None else "",
        "gsap": str(gsap) if gsap is not None else "",
        "message": (
            "HyperFrames 本地运行时可用"
            if ready
            else f"HyperFrames 本地运行时缺少：{', '.join(missing)}"
        ),
    }


def _segments(approved_script: str, aligned_segments: list[dict]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for item in aligned_segments:
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        start = max(0.0, float(item.get("start") or 0.0))
        end = max(start + 0.8, float(item.get("end") or start + 2.0))
        normalized.append({"start": round(start, 3), "end": round(end, 3), "text": text})
    if normalized:
        return normalized
    sentences = [
        item.strip()
        for item in re.split(r"(?<=[。！？!?；;])", approved_script)
        if item.strip()
    ] or [approved_script.strip() or "待确认口播"]
    cursor = 0.0
    for text in sentences:
        duration = max(1.2, min(5.0, len(text) / 4.0))
        normalized.append(
            {"start": round(cursor, 3), "end": round(cursor + duration, 3), "text": text}
        )
        cursor += duration
    return normalized


def _style_identity(
    style_selection: dict[str, Any], brand_profile: dict[str, Any]
) -> dict[str, str]:
    colors = dict(brand_profile.get("colors") or {})
    style_id = str(style_selection.get("style_id") or "dense_ip_talk")
    defaults = {
        "dense_ip_talk": ("#0B0D10", "#F04B2A", "#F5F7FA"),
        "emotional_documentary": ("#151515", "#D8A657", "#F7F2E8"),
        "rhythm_montage": ("#0D1117", "#24D18F", "#F8FAFC"),
        "minimal_business": ("#F5F7FA", "#1565C0", "#111827"),
        "cinematic_brand": ("#090909", "#D4AF37", "#F4F1E8"),
        "faceless_explainer": ("#101827", "#38BDF8", "#F8FAFC"),
    }
    background, accent, foreground = defaults.get(style_id, defaults["dense_ip_talk"])
    return {
        "style_id": style_id,
        "background": str(colors.get("background") or background),
        "accent": str(colors.get("accent") or accent),
        "foreground": str(colors.get("foreground") or foreground),
        "font": str(brand_profile.get("font") or "PingFang SC"),
    }


def _authoritative_preflight(
    *,
    state_store: Any,
    director_plan: DirectorPlan | None,
    job_id: str,
    generation_id: str,
    render_artifact_id: str,
    form: str,
    source_video: Any,
    source_asset_id: str | None,
    source_content_hash: str | None,
    approved_script: str,
    aligned_segments: list[dict],
    scene_plan: dict,
    style_selection: dict,
    brand_profile: dict,
    compatibility_mode: Any,
    fallback_event: Any,
    profile_snapshot_binding: Any,
) -> _PreparedAuthoritativeRender:
    if director_plan is None:
        raise ValueError("authoritative HyperFrames rendering requires a director plan")
    required = (
        "generation_id",
        "artifact_id",
        "artifact_type",
        "content_hash",
        "source_segment_ids",
    )
    if any(not str(director_plan.get(field) or "").strip() for field in required):
        raise ValueError("authoritative HyperFrames rendering requires a bound director plan")
    if director_plan["artifact_type"] != "director_plan":
        from app.form_state_store import StaleAuthorityError

        raise StaleAuthorityError("director plan artifact type does not match its binding")
    if str(director_plan.get("job_id") or "") != job_id:
        raise ValueError("renderer job does not match the bound director plan")
    if str(director_plan.get("generation_id") or "") != generation_id:
        raise ValueError("renderer generation does not match the bound director plan")
    director_form = str(director_plan.get("form_type") or "").strip()
    director_style = str(director_plan.get("style_id") or "").strip()
    request_style = str(style_selection.get("style_id") or style_selection.get("selected_style_id") or "").strip()
    selected_form = str(style_selection.get("selected_form") or "").strip()
    if not all((director_form, director_style, form, request_style, selected_form)):
        raise ValueError("authoritative HyperFrames rendering requires non-empty form and style")
    if director_form != form or selected_form != form:
        raise ValueError("renderer form does not match the bound director plan")
    if director_style != request_style:
        raise ValueError("renderer style selection does not match the bound director plan")
    if str(approved_script) != str(director_plan.get("approved_script_text") or ""):
        from app.form_state_store import StaleAuthorityError

        raise StaleAuthorityError("approved script does not match the bound director plan")
    source_fingerprints = director_plan.get("source_fingerprints")
    if (
        not isinstance(source_fingerprints, dict)
        or stable_fingerprint(style_selection)
        != source_fingerprints.get("style_selection")
    ):
        from app.form_state_store import StaleAuthorityError

        raise StaleAuthorityError("style selection does not match the bound director plan")
    requested_source_ids = tuple(sorted(str(item.get("segment_id") or "") for item in aligned_segments))
    bound_source_ids = tuple(sorted(str(item) for item in director_plan["source_segment_ids"]))
    if not requested_source_ids or any(not item for item in requested_source_ids):
        raise ValueError("authoritative HyperFrames rendering requires source segment IDs")
    if requested_source_ids != bound_source_ids:
        from app.form_state_store import StaleAuthorityError

        raise StaleAuthorityError("renderer source segments do not match the bound director plan")
    envelope_segments: list[dict[str, Any]] = []
    for segment in aligned_segments:
        if not all(key in segment for key in ("segment_id", "text", "start", "end")):
            raise ValueError("authoritative HyperFrames rendering requires complete segments")
        envelope_segments.append(
            {
                "segment_id": str(segment["segment_id"]),
                "text": str(segment["text"]),
                "start": float(segment["start"]),
                "end": float(segment["end"]),
            }
        )
    if envelope_segments != director_plan.get("render_source_contract"):
        from app.form_state_store import StaleAuthorityError

        raise StaleAuthorityError(
            "renderer source contract does not match the bound director plan"
        )
    if director_plan_content_hash(director_plan) != director_plan["content_hash"]:
        from app.form_state_store import StaleAuthorityError

        raise StaleAuthorityError("director plan content no longer matches its binding")
    state_store.assert_artifact_usable(
        job_id,
        str(director_plan["artifact_id"]),
        generation_id=generation_id,
        content_hash=str(director_plan["content_hash"]),
        source_segment_ids=bound_source_ids,
        expected_artifact_type="director_plan",
    )
    normalized_asset_id = str(source_asset_id or "").strip()
    source_identity = _normalize_source_video_identity(source_video)
    if not normalized_asset_id:
        raise ValueError("authoritative source_asset_id must be non-empty")
    normalized_content_hash = _normalize_sha256(source_content_hash)
    (
        normalized_compatibility_mode,
        normalized_fallback_event,
        normalized_profile_snapshot_binding,
    ) = _normalize_authoritative_render_options(
        compatibility_mode=compatibility_mode,
        fallback_event=fallback_event,
        profile_snapshot_binding=profile_snapshot_binding,
    )
    staged_source, staging_dir, source_identity = _stage_verified_source(
        source_identity, normalized_content_hash
    )
    try:
        envelope = {
            "source_video": source_identity,
            "source_asset_id": normalized_asset_id,
            "source_content_hash": normalized_content_hash,
            "approved_script": str(approved_script),
            "segments": envelope_segments,
            "scene_plan": scene_plan,
            "form": form,
            "style_selection": style_selection,
            "brand_profile": brand_profile,
            "compatibility_mode": normalized_compatibility_mode,
            "fallback_event": normalized_fallback_event,
            "profile_snapshot_binding": normalized_profile_snapshot_binding,
            "director_artifact_id": str(director_plan["artifact_id"]),
            "director_content_hash": str(director_plan["content_hash"]),
            "director_source_segment_ids": list(bound_source_ids),
            "generation_id": generation_id,
        }
        serialized = json.dumps(
            envelope, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
    except (TypeError, ValueError) as error:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise ValueError("authoritative HyperFrames render request must be JSON-like") from error
    content_hash = f"sha256:{sha256(serialized.encode('utf-8')).hexdigest()}"
    return _PreparedAuthoritativeRender(
        staged_source=staged_source,
        staging_dir=staging_dir,
        content_hash=content_hash,
        source_segment_ids=bound_source_ids,
        compatibility_mode=normalized_compatibility_mode,
        fallback_event=normalized_fallback_event,
        profile_snapshot_binding=normalized_profile_snapshot_binding,
    )


def _bind_authoritative_render_plan(
    *,
    state_store: Any,
    job_id: str,
    generation_id: str,
    render_artifact_id: str,
    content_hash: str,
    source_segment_ids: tuple[str, ...],
) -> None:
    state_store.bind_artifact(
        job_id,
        artifact_id=render_artifact_id,
        artifact_type="render_plan",
        generation_id=generation_id,
        content_hash=content_hash,
        source_segment_ids=source_segment_ids,
    )
    state_store.assert_artifact_usable(
        job_id,
        render_artifact_id,
        generation_id=generation_id,
        content_hash=content_hash,
        source_segment_ids=source_segment_ids,
        expected_artifact_type="render_plan",
    )


def _authority_intended(
    *,
    state_store: Any | None,
    director_plan: DirectorPlan | None,
    job_id: str | None,
    generation_id: str | None,
    render_artifact_id: str | None,
    form: str | None,
    source_asset_id: str | None,
    source_content_hash: str | None,
) -> bool:
    return director_plan is not None or any(
        value is not None
        for value in (
            state_store,
            job_id,
            generation_id,
            render_artifact_id,
            form,
            source_asset_id,
            source_content_hash,
        )
    )


def _require_complete_authority(
    *,
    state_store: Any | None,
    director_plan: DirectorPlan | None,
    job_id: str | None,
    generation_id: str | None,
    render_artifact_id: str | None,
    form: str | None,
    source_asset_id: str | None,
    source_content_hash: str | None,
) -> None:
    if state_store is None or not isinstance(director_plan, dict):
        raise ValueError("authoritative HyperFrames 适配器需要完整提供所有输入")
    identifiers = (
        job_id,
        generation_id,
        render_artifact_id,
        form,
        source_asset_id,
        source_content_hash,
    )
    if any(not isinstance(value, str) or not value.strip() for value in identifiers):
        raise ValueError("authoritative HyperFrames 适配器需要完整提供所有输入")


def _prepare_authoritative_render(
    *,
    state_store: Any,
    director_plan: DirectorPlan,
    job_id: str,
    generation_id: str,
    render_artifact_id: str,
    form: str,
    source_video: Any,
    source_asset_id: str,
    source_content_hash: str,
    approved_script: str,
    aligned_segments: list[dict],
    scene_plan: dict,
    style_selection: dict,
    brand_profile: dict,
    compatibility_mode: Any,
    fallback_event: Any,
    profile_snapshot_binding: Any,
) -> _PreparedAuthoritativeRender:
    return _authoritative_preflight(
        state_store=state_store,
        director_plan=director_plan,
        job_id=job_id.strip(),
        generation_id=generation_id.strip(),
        render_artifact_id=render_artifact_id.strip(),
        form=form.strip(),
        source_video=source_video,
        source_asset_id=source_asset_id,
        source_content_hash=source_content_hash,
        approved_script=approved_script,
        aligned_segments=aligned_segments,
        scene_plan=scene_plan,
        style_selection=style_selection,
        brand_profile=brand_profile,
        compatibility_mode=compatibility_mode,
        fallback_event=fallback_event,
        profile_snapshot_binding=profile_snapshot_binding,
    )


def author_hyperframes_project(
    source_video: Path,
    output_dir: Path,
    approved_script: str,
    aligned_segments: list[dict],
    scene_plan: dict,
    style_selection: dict,
    brand_profile: dict,
    director_plan: DirectorPlan | None = None,
    compatibility_mode: bool = False,
    fallback_event: FallbackEvent | None = None,
    profile_snapshot_binding: dict[str, Any] | None = None,
    state_store: Any | None = None,
    renderer: Any | None = None,
    job_id: str | None = None,
    generation_id: str | None = None,
    render_artifact_id: str | None = None,
    form: str | None = None,
    source_asset_id: str | None = None,
    source_content_hash: str | None = None,
) -> dict[str, Any]:
    authoritative = _authority_intended(
        state_store=state_store,
        director_plan=director_plan,
        job_id=job_id,
        generation_id=generation_id,
        render_artifact_id=render_artifact_id,
        form=form,
        source_asset_id=source_asset_id,
        source_content_hash=source_content_hash,
    )
    if not authoritative:
        return _author_hyperframes_project_impl(
            source_video,
            output_dir,
            approved_script,
            aligned_segments,
            scene_plan,
            style_selection,
            brand_profile,
            director_plan=director_plan,
            compatibility_mode=compatibility_mode,
            fallback_event=fallback_event,
            profile_snapshot_binding=profile_snapshot_binding,
            renderer=renderer,
        )
    _require_complete_authority(
        state_store=state_store,
        director_plan=director_plan,
        job_id=job_id,
        generation_id=generation_id,
        render_artifact_id=render_artifact_id,
        form=form,
        source_asset_id=source_asset_id,
        source_content_hash=source_content_hash,
    )
    prepared = _prepare_authoritative_render(
        state_store=state_store,
        director_plan=director_plan,
        job_id=job_id,
        generation_id=generation_id,
        render_artifact_id=render_artifact_id,
        form=form,
        source_video=source_video,
        source_asset_id=source_asset_id,
        source_content_hash=source_content_hash,
        approved_script=approved_script,
        aligned_segments=aligned_segments,
        scene_plan=scene_plan,
        style_selection=style_selection,
        brand_profile=brand_profile,
        compatibility_mode=compatibility_mode,
        fallback_event=fallback_event,
        profile_snapshot_binding=profile_snapshot_binding,
    )
    try:
        _bind_authoritative_render_plan(
            state_store=state_store,
            job_id=job_id.strip(),
            generation_id=generation_id.strip(),
            render_artifact_id=render_artifact_id.strip(),
            content_hash=prepared.content_hash,
            source_segment_ids=prepared.source_segment_ids,
        )
        return _author_hyperframes_project_impl(
            prepared.staged_source,
            output_dir,
            approved_script,
            aligned_segments,
            scene_plan,
            style_selection,
            brand_profile,
            director_plan=director_plan,
            compatibility_mode=prepared.compatibility_mode,
            fallback_event=prepared.fallback_event,
            profile_snapshot_binding=prepared.profile_snapshot_binding,
            renderer=renderer,
            authoritative_options=True,
        )
    finally:
        prepared.cleanup()


def _author_hyperframes_project_impl(
    source_video: Path,
    output_dir: Path,
    approved_script: str,
    aligned_segments: list[dict],
    scene_plan: dict,
    style_selection: dict,
    brand_profile: dict,
    director_plan: DirectorPlan | None = None,
    compatibility_mode: bool = False,
    fallback_event: FallbackEvent | None = None,
    profile_snapshot_binding: dict[str, Any] | None = None,
    renderer: Any | None = None,
    authoritative_options: bool = False,
) -> dict[str, Any]:
    if renderer is not None:
        renderer_kwargs = {
            "source_video": source_video,
            "output_dir": output_dir,
            "approved_script": approved_script,
            "aligned_segments": aligned_segments,
            "scene_plan": scene_plan,
            "style_selection": style_selection,
            "brand_profile": brand_profile,
            "director_plan": director_plan,
        }
        if authoritative_options:
            renderer_kwargs.update(
                compatibility_mode=compatibility_mode,
                fallback_event=copy.deepcopy(fallback_event),
                profile_snapshot_binding=copy.deepcopy(profile_snapshot_binding),
            )
        return renderer(**renderer_kwargs)
    project_dir = Path(output_dir)
    compatibility_manifest: dict[str, Any] | None = None
    if compatibility_mode:
        if director_plan is None:
            raise MissingFallbackRecordError(
                "Compatibility rendering requires a confirmed director plan"
            )
        compatibility_manifest = build_compatibility_render_manifest(
            director_plan=director_plan,
            fallback_event=fallback_event,
            output_dir=project_dir,
        )
    source_video = Path(source_video)
    if not source_video.is_file():
        raise FileNotFoundError("HyperFrames 输入视频不存在")
    media_dir = project_dir / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    media_source = media_dir / "source.mp4"
    if source_video.resolve() != media_source.resolve():
        shutil.copy2(source_video, media_source)
    segments = _segments(approved_script, aligned_segments)
    duration = max(2.0, float(segments[-1]["end"]))
    identity = _style_identity(style_selection, brand_profile)
    style_name = str(style_selection.get("name_zh") or identity["style_id"])
    design = f"""# HyperFrames Visual Identity

## Style Prompt
{style_name}。人物与冻结文案是主体，视觉只解释当前语义，不制造不存在的事实。

## Colors
- Background: {identity['background']}
- Accent: {identity['accent']}
- Foreground: {identity['foreground']}

## Typography
- {identity['font']}, sans-serif

## Motion
- 所有场景有 0.2 秒后的入口动效。
- 场景之间统一使用 0.4 秒方向模糊交接。
- 动效必须可确定性重渲染。

## What NOT to Do
- 不使用随机素材、随机动画或网络资源。
- 不把 AI 演绎画面当作真实凭证。
- 不遮挡人物面部、字幕安全区或关键证据。
- 不使用未经确认的数字、案例和效果。
"""
    (project_dir / "DESIGN.md").write_text(design, encoding="utf-8")
    scene_html: list[str] = []
    timeline_js: list[str] = []
    for index, item in enumerate(segments):
        scene_number = index + 1
        text = html.escape(str(item["text"]))
        emphasis = html.escape(re.sub(r"[，。！？；：,.!?;:\s]", "", str(item["text"]))[:10])
        opacity = "1" if index == 0 else "0"
        scene_html.append(
            f'<section id="scene-{scene_number}" class="scene" style="opacity:{opacity}">'
            f'<div class="scene-content"><i>0{scene_number}</i><h1>{text}</h1>'
            f'<p>{emphasis}</p><small>HYPERFRAMES · {html.escape(style_name)}</small></div></section>'
        )
        start = float(item["start"])
        timeline_js.extend(
            [
                f'tl.from("#scene-{scene_number} h1", {{ y: 60, opacity: 0, duration: 0.55, ease: "power3.out" }}, {start + 0.2:.3f});',
                f'tl.from("#scene-{scene_number} p", {{ x: -36, opacity: 0, duration: 0.42, ease: "expo.out" }}, {start + 0.35:.3f});',
                f'tl.from("#scene-{scene_number} small", {{ scale: 0.92, opacity: 0, duration: 0.38, ease: "power2.out" }}, {start + 0.48:.3f});',
            ]
        )
        if index:
            transition_out_at = max(0.0, start - 0.18)
            previous = scene_number - 1
            timeline_js.extend(
                [
                    f'// Semantic directional-blur transition {previous} -> {scene_number}',
                    f'tl.to("#scene-{previous}", {{ filter: "blur(12px)", opacity: 0, duration: 0.18, ease: "power2.in" }}, {transition_out_at:.3f});',
                    f'tl.fromTo("#scene-{scene_number}", {{ filter: "blur(12px)", opacity: 0, scale: 0.985 }}, {{ filter: "blur(0px)", opacity: 1, scale: 1, duration: 0.18, ease: "power2.out" }}, {start:.3f});',
                ]
            )
    index_html = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8" />
<script src="media/gsap.min.js"></script>
<style>
@font-face{{font-family:"{identity['font']}";src:local("{identity['font']}");font-weight:100 900;}}
html,body{{margin:0;width:1080px;height:1920px;overflow:hidden;background:{identity['background']};font-family:"{identity['font']}",sans-serif;}}
#main{{position:relative;width:1080px;height:1920px;overflow:hidden;background:{identity['background']};color:{identity['foreground']};}}
.source-wrap{{position:absolute;inset:0;z-index:0;overflow:hidden;background:#000;}}
.source-wrap video{{width:100%;height:100%;object-fit:cover;filter:saturate(.92) contrast(1.04);}}
.source-shade{{position:absolute;inset:0;background:rgba(0,0,0,.18);}}
.scene{{position:absolute;inset:0;z-index:2;overflow:hidden;}}
.scene-content{{display:flex;flex-direction:column;justify-content:flex-end;width:100%;height:100%;box-sizing:border-box;padding:160px 72px 310px;gap:24px;}}
.scene-content i{{width:max-content;padding:8px 13px;border:2px solid {identity['accent']};border-radius:4px;background:{identity['background']};color:{identity['foreground']};font-style:normal;font-size:28px;font-weight:800;}}
.scene-content h1{{max-width:900px;margin:0;padding:22px 26px;background:rgba(8,10,14,.82);border-left:9px solid {identity['accent']};font-size:68px;line-height:1.24;letter-spacing:0;box-sizing:border-box;}}
.scene-content p{{width:max-content;max-width:780px;margin:0;padding:10px 18px;background:{identity['accent']};color:{identity['background']};font-size:34px;font-weight:850;}}
.scene-content small{{color:{identity['foreground']};font-size:20px;letter-spacing:0;opacity:.82;}}
</style></head><body>
<div id="main" data-composition-id="main" data-width="1080" data-height="1920" data-start="0" data-duration="{duration:.3f}">
  <div class="source-wrap"><video id="source-video" data-start="0" data-duration="{duration:.3f}" data-track-index="0" src="media/source.mp4" muted playsinline></video><div class="source-shade"></div></div>
  <audio id="source-audio" data-start="0" data-duration="{duration:.3f}" data-track-index="3" src="media/source.mp4" data-volume="1"></audio>
  {''.join(scene_html)}
</div>
<script>
window.__timelines = window.__timelines || {{}};
const tl = gsap.timeline({{ paused: true }});
{chr(10).join(timeline_js)}
window.__timelines["main"] = tl;
</script></body></html>
"""
    index_path = project_dir / "index.html"
    index_path.write_text(index_html, encoding="utf-8")
    manifest = {
        "schema_version": "1.0",
        "renderer": "HyperFrames",
        "project_dir": str(project_dir),
        "source_video": str(source_video),
        "approved_script": approved_script,
        "aligned_segments": segments,
        "scene_plan": scene_plan,
        "style_selection": style_selection,
        "brand_profile": brand_profile,
        "duration": duration,
        "width": 1080,
        "height": 1920,
        "deterministic": True,
        "network_assets": [],
    }
    if director_plan is not None:
        manifest.update(
            build_hyperframes_manifest(
                director_plan=director_plan,
                output_dir=project_dir,
            )
        )
    if compatibility_manifest is not None:
        manifest.update(compatibility_manifest)
    normalized_profile_binding = None
    if profile_snapshot_binding is not None:
        normalized_profile_binding = _profile_snapshot_binding(
            profile_snapshot_binding
        )
        manifest["profile_snapshot"] = normalized_profile_binding
    _write_json(project_dir / "input-manifest.json", manifest)
    result = {
        "state": "authored",
        "project_dir": str(project_dir),
        "index_html": str(index_path),
        "manifest": str(project_dir / "input-manifest.json"),
        "design": str(project_dir / "DESIGN.md"),
        "duration": duration,
    }
    if normalized_profile_binding is not None:
        result["profile_snapshot"] = normalized_profile_binding
    return result


def render_hyperframes_project(
    project_dir: Path,
    *,
    runtime_dir: Path | None = DEFAULT_RUNTIME_DIR,
    hyperframes_bin: Path | None = DEFAULT_HYPERFRAMES_BIN,
    quality: str = "high",
) -> dict[str, Any]:
    project_dir = Path(project_dir)
    preflight = hyperframes_preflight(
        runtime_dir, hyperframes_bin=hyperframes_bin
    )
    if not preflight["ready"]:
        raise RuntimeError(preflight["message"])
    binary = str(preflight["binary"])
    shutil.copy2(preflight["gsap"], project_dir / "media" / "gsap.min.js")
    reports: dict[str, Any] = {}
    commands = (
        ("lint", [binary, "lint", str(project_dir), "--json"]),
        (
            "inspect",
            [
                binary,
                "check",
                str(project_dir),
                "--json",
                "--samples",
                "15",
                "--at-transitions",
            ],
        ),
    )
    for stage, command in commands:
        report = _run_command(command, cwd=project_dir)
        reports[stage] = report
        _write_json(project_dir / f"{stage}-report.json", report)
        if report["returncode"] != 0:
            raise RuntimeError(f"HyperFrames {stage} 失败：{report['stderr'][-1000:]}")
    final_path = project_dir / "final-hyperframes.mp4"
    render_report = _run_command(
        [binary, "render", "--quality", quality, "--output", str(final_path)],
        cwd=project_dir,
    )
    reports["render"] = render_report
    _write_json(project_dir / "render-report.json", render_report)
    if render_report["returncode"] != 0 or not final_path.is_file():
        raise RuntimeError(f"HyperFrames render 失败：{render_report['stderr'][-1000:]}")
    return {
        "state": "rendered",
        "renderer": "HyperFrames",
        "project_dir": str(project_dir),
        "final_video": str(final_path),
        "reports": reports,
        "fallback_used": False,
    }


def render_hyperframes_primary(
    source_video: Path,
    output_dir: Path,
    approved_script: str,
    aligned_segments: list[dict],
    scene_plan: dict,
    style_selection: dict,
    brand_profile: dict,
    runtime_dir: Path | None = DEFAULT_RUNTIME_DIR,
    hyperframes_bin: Path | None = DEFAULT_HYPERFRAMES_BIN,
    director_plan: DirectorPlan | None = None,
    compatibility_mode: bool = False,
    fallback_event: FallbackEvent | None = None,
    profile_snapshot_binding: dict[str, Any] | None = None,
    state_store: Any | None = None,
    renderer: Any | None = None,
    job_id: str | None = None,
    generation_id: str | None = None,
    render_artifact_id: str | None = None,
    form: str | None = None,
    source_asset_id: str | None = None,
    source_content_hash: str | None = None,
) -> dict[str, Any]:
    project_dir = Path(output_dir) / "hyperframes-project"
    authoritative = _authority_intended(
        state_store=state_store,
        director_plan=director_plan,
        job_id=job_id,
        generation_id=generation_id,
        render_artifact_id=render_artifact_id,
        form=form,
        source_asset_id=source_asset_id,
        source_content_hash=source_content_hash,
    )
    if not authoritative:
        authored = author_hyperframes_project(
            source_video,
            project_dir,
            approved_script,
            aligned_segments,
            scene_plan,
            style_selection,
            brand_profile,
            director_plan=director_plan,
            compatibility_mode=compatibility_mode,
            fallback_event=fallback_event,
            profile_snapshot_binding=profile_snapshot_binding,
            renderer=renderer,
        )
        if renderer is not None:
            return authored
        preflight = hyperframes_preflight(
            runtime_dir, hyperframes_bin=hyperframes_bin
        )
        _write_json(project_dir / "preflight-report.json", preflight)
        if not preflight["ready"]:
            result = {
                **authored,
                "state": "render_repair_required",
                "failed_stage": "preflight",
                "fallback_used": False,
                "preflight": preflight,
                "shortest_repair_action": "安装固定 HyperFrames 运行时后从渲染断点继续",
            }
            _write_json(project_dir / "hyperframes-result.json", result)
            return result
        return _render_authored_hyperframes_project(
            authored=authored,
            project_dir=project_dir,
            runtime_dir=runtime_dir,
            hyperframes_bin=hyperframes_bin,
        )

    _require_complete_authority(
        state_store=state_store,
        director_plan=director_plan,
        job_id=job_id,
        generation_id=generation_id,
        render_artifact_id=render_artifact_id,
        form=form,
        source_asset_id=source_asset_id,
        source_content_hash=source_content_hash,
    )
    prepared = _prepare_authoritative_render(
        state_store=state_store,
        director_plan=director_plan,
        job_id=job_id,
        generation_id=generation_id,
        render_artifact_id=render_artifact_id,
        form=form,
        source_video=source_video,
        source_asset_id=source_asset_id,
        source_content_hash=source_content_hash,
        approved_script=approved_script,
        aligned_segments=aligned_segments,
        scene_plan=scene_plan,
        style_selection=style_selection,
        brand_profile=brand_profile,
        compatibility_mode=compatibility_mode,
        fallback_event=fallback_event,
        profile_snapshot_binding=profile_snapshot_binding,
    )
    try:
        if renderer is None:
            preflight = hyperframes_preflight(
                runtime_dir, hyperframes_bin=hyperframes_bin
            )
            if not preflight["ready"]:
                return {
                    "state": "render_repair_required",
                    "failed_stage": "preflight",
                    "fallback_used": False,
                    "preflight": preflight,
                    "shortest_repair_action": "安装固定 HyperFrames 运行时后从渲染断点继续",
                }
        _bind_authoritative_render_plan(
            state_store=state_store,
            job_id=job_id.strip(),
            generation_id=generation_id.strip(),
            render_artifact_id=render_artifact_id.strip(),
            content_hash=prepared.content_hash,
            source_segment_ids=prepared.source_segment_ids,
        )
        authored = _author_hyperframes_project_impl(
            prepared.staged_source,
            project_dir,
            approved_script,
            aligned_segments,
            scene_plan,
            style_selection,
            brand_profile,
            director_plan=director_plan,
            compatibility_mode=prepared.compatibility_mode,
            fallback_event=prepared.fallback_event,
            profile_snapshot_binding=prepared.profile_snapshot_binding,
            renderer=renderer,
            authoritative_options=True,
        )
        if renderer is not None:
            return authored
        _write_json(project_dir / "preflight-report.json", preflight)
        return _render_authored_hyperframes_project(
            authored=authored,
            project_dir=project_dir,
            runtime_dir=runtime_dir,
            hyperframes_bin=hyperframes_bin,
        )
    finally:
        prepared.cleanup()


def _render_authored_hyperframes_project(
    *,
    authored: dict[str, Any],
    project_dir: Path,
    runtime_dir: Path | None,
    hyperframes_bin: Path | None,
) -> dict[str, Any]:
    try:
        result = render_hyperframes_project(
            project_dir,
            runtime_dir=runtime_dir,
            hyperframes_bin=hyperframes_bin,
            quality="high",
        )
    except Exception as error:
        result = {
            **authored,
            "state": "render_repair_required",
            "failed_stage": "lint_inspect_or_render",
            "fallback_used": False,
            "error": str(error)[-3000:],
            "shortest_repair_action": "查看项目内报告，修复后只重跑 HyperFrames 渲染",
        }
        _write_json(project_dir / "hyperframes-result.json", result)
        return result
    result.update(authored)
    result["state"] = "rendered"
    _write_json(project_dir / "hyperframes-result.json", result)
    return result
