from __future__ import annotations

import io
import hashlib
import json
import inspect
import multiprocessing
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime, timedelta
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

import pytest

import app.one_click_jobs as one_click_jobs
import app.main as one_click_main
from app.one_click_jobs import (
    _audio_loudness_diagnostics,
    analyze_form_asset_compatibility,
    _best_source_hook,
    _friendly_error,
    _prepare_digital_human_primary_source,
    _speech_delivery_diagnostics,
    _speech_manual_review_reasons,
    _transcribe_benchmark,
    _write_render_review_status,
    build_dynamic_cinematic_scenes,
    confirm_frozen_content,
    load_one_click_job,
    prepare_one_click_job as _prepare_one_click_job,
    prepare_automatic_recovery,
    prepare_one_click_retry,
    prepare_speech_review_decision,
    reconcile_interrupted_one_click_jobs,
    record_failure_diagnosis,
    rerender_with_form,
    prepare_style_rerender,
    run_one_click_job,
    save_frozen_content,
    select_safe_resume_stage,
    start_reconciled_one_click_jobs,
    select_one_click_style,
)
from app.ip_memory_db import IPMemoryDatabase
from app.ip_memory_service import IPMemoryService
from app.ip_memory_store import IPMemoryStore
from app.pipeline import Segment


def _task6_write_compatibility_mirror(
    db_path: str,
    mirror_path: str,
    job_id: str,
    snapshot: object,
    stale_reader_ready: object | None = None,
    fresh_writer_done: object | None = None,
) -> None:
    """Coordinate a deterministic old-after-new cross-process mirror race."""

    from app.form_state_store import FormStateStore

    store = FormStateStore(db_path, mirror_path=mirror_path)
    original_read_text = Path.read_text

    def delayed_read_text(path: Path, *args: object, **kwargs: object) -> str:
        result = original_read_text(path, *args, **kwargs)
        if Path(path) == Path(mirror_path) and stale_reader_ready is not None:
            stale_reader_ready.set()
            fresh_writer_done.wait(0.5)
        return result

    with patch.object(store, "read_job", return_value=snapshot):
        if stale_reader_ready is None:
            store.write_compatibility_mirror(job_id)
            fresh_writer_done.set()
            return
        with patch.object(Path, "read_text", delayed_read_text):
            store.write_compatibility_mirror(job_id)


def prepare_one_click_job(*args: object, **kwargs: object) -> dict:
    """Create a production-eligible fixture unless a test explicitly scopes it."""

    if any(
        kwargs.get(key) is not None
        for key in (
            "ip_id",
            "content_lane_id",
            "requested_profile_version",
            "profile_snapshot_id",
            "ip_memory_service",
        )
    ):
        return _prepare_one_click_job(*args, **kwargs)
    root = one_click_jobs.ONE_CLICK_DIR.parent
    database = IPMemoryDatabase(root / "one-click-test-ip-memory.sqlite3")
    database.migrate()
    store = IPMemoryStore(database)
    ip_id = store.create_ip("One-click test IP")["ip_id"]
    lane_id = store.create_content_lane(
        ip_id, "Education", "Parents", "traffic"
    )["content_lane_id"]
    service = IPMemoryService(store)
    one_click_main._IP_MEMORY_SERVICE = service
    job = _prepare_one_click_job(
        *args,
        ip_id=ip_id,
        content_lane_id=lane_id,
        ip_memory_service=service,
        **kwargs,
    )
    one_click_jobs.prepare_ip_context(job["job_id"], ip_memory_service=service)
    return one_click_jobs.confirm_ip_snapshot(
        job["job_id"], ip_memory_service=service
    )


def prepare_legacy_one_click_job(*args: object, **kwargs: object) -> dict:
    return _prepare_one_click_job(*args, **kwargs)


def _test_profile_snapshot_binding(payload: dict) -> dict:
    return {
        key: payload[key]
        for key in (
            "ip_id",
            "content_lane_id",
            "profile_version",
            "profile_snapshot_id",
            "profile_snapshot_sha256",
        )
    }


def _content_gate_fixture(script: str = "家长先看结果。再用四问判断。") -> dict:
    package = {
        "title": "家长先看孩子做出的结果",
        "hook": "先别学完所有工具",
        "short_script": script,
        "shootable_script": script,
        "long_script": "这是人工备选长稿。",
        "automation_summary": {},
        "visual_cards": [],
        "platform_packages": {},
    }
    benchmark_analysis = {
        "duration_seconds": 2.0,
        "transcript": {
            "text": "对标原稿",
            "segments": [{"start": 0.0, "end": 2.0, "text": "对标原句"}],
        },
        "timeline": [],
        "summary": {},
    }
    review = one_click_jobs.build_content_review(
        package,
        benchmark_analysis,
        {},
        account={"positioning": "AI带娃实操", "audience": "家长"},
    )
    return {
        "package": package,
        "benchmark_analysis": benchmark_analysis,
        "review": review,
        "approved_script": script,
        "script_fingerprint": hashlib.sha256(script.encode("utf-8")).hexdigest(),
    }


def _confirm_current_content(job_id: str) -> dict:
    payload = load_one_click_job(job_id, include_render=False)
    raw_review = payload.get("content_review")
    review = dict(raw_review) if isinstance(raw_review, dict) else {}
    return confirm_frozen_content(
        job_id,
        expected_content_revision=int(review.get("content_revision") or 1),
        expected_script_fingerprint=str(
            review.get("script_fingerprint") or "invalid-review-fingerprint"
        ),
    )


def _assert_ip_context_input_required(job_id_or_payload: str | dict) -> dict:
    payload = (
        load_one_click_job(job_id_or_payload, include_render=False)
        if isinstance(job_id_or_payload, str)
        else job_id_or_payload
    )
    assert payload["state"] == "ip_context_input_required"
    assert payload["stage"] == "IP_CONTEXT_INPUT_REQUIRED"
    assert payload.get("content_review") is None
    return payload


def _prepare_confirmed_ip_job(
    root: Path, url: str, **kwargs: object
) -> tuple[dict, IPMemoryService]:
    database = IPMemoryDatabase(root / "ip-memory.sqlite3")
    database.migrate()
    store = IPMemoryStore(database)
    ip_id = store.create_ip("Scoped test IP")["ip_id"]
    lane_id = store.create_content_lane(
        ip_id, "Education", "Parents", "traffic"
    )["content_lane_id"]
    service = IPMemoryService(store)
    job = prepare_one_click_job(
        url,
        ip_id=ip_id,
        content_lane_id=lane_id,
        ip_memory_service=service,
        **kwargs,
    )
    one_click_jobs.prepare_ip_context(job["job_id"], ip_memory_service=service)
    return (
        one_click_jobs.confirm_ip_snapshot(job["job_id"], ip_memory_service=service),
        service,
    )


def _prepare_form_waiting_job(root: Path) -> dict:
    fixture = _content_gate_fixture()
    job = prepare_one_click_job("https://v.douyin.com/example/")
    one_click_jobs.update_one_click_job(
        job["job_id"],
        state="awaiting_content_review",
        stage="CONTENT_REVIEW_REQUIRED",
        content_review=fixture["review"],
        copy=fixture["package"],
        approved_script=fixture["approved_script"],
        script_fingerprint=fixture["script_fingerprint"],
        available_assets=[
            {
                "kind": "digital_human_authorization",
                "authorized": True,
                "authorization_ref": "auth-1",
                "authorization_subject": "narrator",
                "authorization_use_scope": "digital_human",
            }
        ],
        authorization_refs=["auth-1"],
        digital_human_subject="narrator",
    )
    return one_click_jobs.prepare_form_options(job["job_id"])


def _valid_form_selection_payload(waiting: dict) -> dict:
    candidate = next(
        item
        for item in waiting["form_candidates"]
        if any(mode["available"] for mode in item["presentation_modes"])
    )
    mode = next(mode["mode"] for mode in candidate["presentation_modes"] if mode["available"])
    review = dict(waiting["content_review"])
    return {
        "form_id": candidate["form_id"],
        "form_type": candidate["form_type"],
        "form_version": candidate["form_version"],
        "presentation_mode": mode,
        "script_fingerprint": review["script_fingerprint"],
        "content_revision": review["content_revision"],
        "accepted_cost_ceiling": candidate["estimated_cost"]["amount"],
    }


def _digital_human_form_authorization_updates() -> dict:
    subject = "narrator"
    portrait_ref = "auth-portrait-narrator"
    voice_ref = "auth-voice-narrator"
    return {
        "available_assets": [
            {
                "kind": "likeness_authorization",
                "authorized": True,
                "valid": True,
                "authorization_ref": portrait_ref,
                "authorization_subject": subject,
                "authorization_use_scope": "digital_human",
                "authorization_type": "portrait",
                "subject_id": subject,
                "scope": "digital_human",
            },
            {
                "kind": "voice_authorization",
                "authorized": True,
                "valid": True,
                "authorization_ref": voice_ref,
                "authorization_subject": subject,
                "authorization_use_scope": "digital_human",
                "authorization_type": "voice",
                "subject_id": subject,
                "scope": "digital_human",
            },
        ],
        "authorization_refs": [portrait_ref, voice_ref],
        "digital_human_subject": subject,
    }


def _write_legacy_job_fixture(job_id: str, **overrides: object) -> dict:
    path = one_click_jobs.status_path(job_id)
    payload = {
        "job_id": job_id,
        "state": "queued",
        "stage": "queued",
        "progress": 1,
        "message": "历史一键任务已排队",
        "text": "https://v.douyin.com/legacy-example/",
        "url": "https://v.douyin.com/legacy-example/",
        "source_asset_id": "",
        "digital_human_requested": True,
        "digital_human_mode": "heygen_api_auto",
        "production_mode": "digital_human_primary",
        "initiated_by": "one_click",
        "digital_human": None,
        "benchmark_asset_id": "",
        "render_job_id": "",
        "copy": None,
        "error": "",
        "auto_recovery_attempts": 0,
        "recovery_generation": 0,
        "recovery_attempt_token": "",
        "active_attempt_token": "",
        "publish_allowed": False,
        "created_at": "2026-07-01T12:00:00+08:00",
    }
    payload.update(overrides)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


def _migrate_legacy_job_fixture(job_id: str) -> dict:
    db_path = one_click_jobs.form_state_db_path()
    if db_path.exists():
        with sqlite3.connect(db_path) as conn:
            conn.execute("DELETE FROM audit_events WHERE job_id = ?", (job_id,))
            conn.execute("DELETE FROM jobs WHERE job_id = ?", (job_id,))
    _write_legacy_job_fixture(job_id)
    one_click_jobs.migrate_legacy_one_click_job(job_id)
    return load_one_click_job(job_id, include_render=False)


def _persist_legacy_completed_job(job_id: str, **updates: object) -> dict:
    current = load_one_click_job(job_id, include_render=False)
    ip_updates = {
        key: current[key]
        for key in (
            "ip_id",
            "content_lane_id",
            "requested_profile_version",
            "profile_version",
            "profile_snapshot_id",
            "profile_snapshot_sha256",
        )
        if key in current
    }
    recovery_updates = {
        key: current[key]
        for key in (
            "auto_recovery_attempts",
            "recovery_generation",
            "recovery_attempt_token",
            "recovery_history",
            "prepared_recovery_generation",
            "prepared_auto_recovery_attempts",
            "prepared_recovery_attempt_token",
        )
        if key in current
    }
    _migrate_legacy_job_fixture(job_id)
    completed = one_click_jobs.finalize_completed_form_render(
        job_id,
        director_plan={},
        render_artifacts={},
        context={},
        completion_updates={**recovery_updates, **dict(updates)},
    )
    return one_click_jobs.update_one_click_job(
        job_id, **ip_updates, ip_context_legacy_unbound=False
    )


def _rerender_asset_fixture() -> list[dict]:
    common = {
        "content_fingerprint": "content-123",
        "segment_fingerprint": "segments-123",
        "timing_fingerprint": "timing-123",
    }
    return [
        {"asset_id": "frozen-1", "asset_type": "frozen_script", "asset_fingerprint": "frozen-sha", **common},
        {"asset_id": "speech-1", "asset_type": "speech", "asset_fingerprint": "speech-sha", **common},
        {"asset_id": "presenter-1", "asset_type": "digital_human_presenter", "asset_fingerprint": "presenter-sha", **common},
        {"asset_id": "scene-1", "asset_type": "scene", "asset_fingerprint": "scene-sha", "supported_form_types": ["solo_talk"], "supported_style_ids": ["minimal_business"], **common},
        {"asset_id": "fact-1", "asset_type": "fact", "asset_fingerprint": "fact-sha", "valid": True, "authorized": True},
        {"asset_id": "auth-1", "asset_type": "authorization", "asset_fingerprint": "auth-sha", "valid": True, "authorized": True},
        {"asset_id": "source-1", "asset_type": "source_media", "asset_fingerprint": "source-sha", "valid": True, "authorized": True},
    ]


def _server_rerender_candidates() -> tuple[list[dict], list[dict]]:
    modes = [
        {"mode": "human", "available": True},
        {"mode": "digital_human", "available": True},
        {"mode": "hybrid", "available": True},
    ]
    forms = [
        {
            "form_type": form_type,
            "form_version": "1.0.0",
            "presentation_modes": modes,
            "paid_asset_requirements": [
                {"asset_type": "speech", "count": 1},
                {"asset_type": "digital_human_presenter", "count": 1},
                {"asset_type": "scene", "count": 1},
            ],
        }
        for form_type in ("solo_talk", "ip_qa", "vlog_process", "onsite_case_comparison")
    ]
    styles = [
        {"style_id": "minimal_business", "paid_capabilities": []},
        {"style_id": "server-style", "paid_capabilities": []},
    ]
    return forms, styles


def _write_test_digital_binding(
    render_dir: Path,
    script: str,
    *,
    mode: str = "heygen_api_auto",
    provider: str = "heygen",
    profile_snapshot_binding: dict | None = None,
) -> dict:
    raw_video = render_dir / "digital-human-raw.mp4"
    binding = {
        "provider": provider,
        "mode": mode,
        "provider_video_id": "video-test-123",
        "provider_task_id": "video-test-123",
        "approved_script_sha256": hashlib.sha256(script.encode("utf-8")).hexdigest(),
        "raw_file_path": str(raw_video.resolve()),
        "raw_file_sha256": hashlib.sha256(raw_video.read_bytes()).hexdigest(),
        "raw_file_size": raw_video.stat().st_size,
        "evidence": (
            "user_confirmed_web_import"
            if mode == "heygen_web_manual"
            else "provider_render_return"
        ),
        "bound_at": "2026-07-23T12:00:00+08:00",
    }
    if profile_snapshot_binding is not None:
        binding["profile_snapshot"] = dict(profile_snapshot_binding)
    (render_dir / "digital-human-binding.json").write_text(
        json.dumps(binding, ensure_ascii=False), encoding="utf-8"
    )
    return binding


def _seed_test_hyperframes_checkpoint(
    *,
    work_dir: Path,
    render_dir: Path,
    script: str,
) -> dict:
    task_payload = {}
    task_status = work_dir / "status.json"
    if task_status.is_file():
        task_payload = json.loads(task_status.read_text(encoding="utf-8"))
    profile_snapshot_binding = one_click_jobs._task_profile_snapshot_binding(
        task_payload
    )
    if profile_snapshot_binding == {}:
        raise AssertionError("test fixture has an incomplete profile snapshot")
    raw_video = render_dir / "digital-human-raw.mp4"
    if not raw_video.is_file():
        raw_video.write_bytes(b"digital")
    binding = _write_test_digital_binding(
        render_dir,
        script,
        profile_snapshot_binding=profile_snapshot_binding,
    )
    script_sha = hashlib.sha256(script.encode("utf-8")).hexdigest()
    verification = {
        "passed": True,
        "script_fingerprint": script_sha,
        "provider": "heygen",
        "digital_human_mode": "heygen_api_auto",
        "provider_video_id": binding["provider_video_id"],
        "provider_task_id": binding["provider_task_id"],
        "raw_file_sha256": binding["raw_file_sha256"],
        "raw_file_size": binding["raw_file_size"],
    }
    if profile_snapshot_binding is not None:
        verification["profile_snapshot"] = dict(profile_snapshot_binding)
    (render_dir / "speech_verification.json").write_text(
        json.dumps(verification, ensure_ascii=False), encoding="utf-8"
    )
    fixture = _content_gate_fixture(script)
    review = fixture["review"]
    review_fingerprint = review["script_fingerprint"]
    selection = {
        "style_id": "dense_ip_talk",
        "style_version": "1.0.0",
        "content_fingerprint": review_fingerprint,
    }
    if profile_snapshot_binding is not None:
        selection["profile_snapshot"] = dict(profile_snapshot_binding)
    work_dir.mkdir(parents=True, exist_ok=True)
    (work_dir / "content_review.json").write_text(
        json.dumps(review, ensure_ascii=False), encoding="utf-8"
    )
    (work_dir / "style_selection.json").write_text(
        json.dumps(selection, ensure_ascii=False), encoding="utf-8"
    )
    return {
        "approved_script": script,
        "script_fingerprint": script_sha,
        "copy": fixture["package"],
        "digital_human_mode": "heygen_api_auto",
        "content_review": review,
        "content_confirmed_at": "2026-07-23T12:00:00+08:00",
        "content_confirmed_fingerprint": review_fingerprint,
        "style_selection": selection,
        "style_candidates": [{"style_id": "dense_ip_talk"}],
        "aligned_segments": [{"start": 0.0, "end": 2.0, "text": script}],
        "speech_verification": verification,
        "digital_human": {"state": "speech_verified", "provider": "heygen"},
    }


def _persist_test_recovery_diagnosis(
    job_id: str,
    error: Exception,
    **_ownership: object,
) -> dict:
    payload = load_one_click_job(job_id, include_render=False)
    attempts = int(payload.get("auto_recovery_attempts") or 0) + 1
    delay = {1: 3, 2: 10}.get(attempts)
    summary = {
        "recoverable": delay is not None,
        "category": "transient_network",
        "next_delay_seconds": delay,
        "matched_solution": {"id": "resume_local_analysis"},
    }
    if delay is None:
        return one_click_jobs.update_one_click_job(
            job_id,
            state="failed_needs_action",
            failure_summary=summary,
            error=str(error),
        )
    generation = int(payload.get("recovery_generation") or 0) + 1
    recovery_token = f"test-recovery-{generation}-{attempts}"
    return one_click_jobs.update_one_click_job(
        job_id,
        state="auto_repair_waiting",
        auto_recovery_attempts=attempts,
        recovery_generation=generation,
        recovery_attempt_token=recovery_token,
        recovery_delay_seconds=delay,
        next_recovery_at=(
            datetime.now().astimezone() + timedelta(seconds=delay)
        ).isoformat(),
        failure_summary=summary,
        error=str(error),
    )


def _prepare_test_recovery(job_id: str, **expected: object) -> dict:
    payload = load_one_click_job(job_id, include_render=False)
    generation = int(payload.get("recovery_generation") or 0)
    attempts = int(payload.get("auto_recovery_attempts") or 0)
    recovery_token = str(payload.get("recovery_attempt_token") or "")
    if expected:
        assert expected.get("expected_generation") == generation
        assert expected.get("expected_attempts") == attempts
        assert expected.get("expected_recovery_token") == recovery_token
    return one_click_jobs.update_one_click_job(
        job_id,
        state="auto_repairing",
        prepared_recovery_generation=generation,
        prepared_auto_recovery_attempts=attempts,
        prepared_recovery_attempt_token=recovery_token,
    )


class OneClickJobTests(unittest.TestCase):
    def test_legacy_json_is_lazily_migrated_and_sqlite_wins_after_mirror_edit(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job_id = "a" * 12
            legacy_path = Path(temp) / job_id / "status.json"
            legacy_path.parent.mkdir(parents=True)
            legacy_path.write_text(
                json.dumps(
                    {
                        "job_id": job_id,
                        "state": "awaiting_content_review",
                        "stage": "FORM_OPTIONS_READY",
                        "publish_allowed": False,
                        "workflow_schema_version": one_click_jobs.CURRENT_WORKFLOW_SCHEMA_VERSION,
                    }
                ),
                encoding="utf-8",
            )

            migrated = load_one_click_job(job_id, include_render=False)
            legacy_path.write_text(
                json.dumps(
                    {
                        "job_id": job_id,
                        "state": "succeeded",
                        "stage": "complete",
                        "publish_allowed": True,
                    }
                ),
                encoding="utf-8",
            )
            authoritative = load_one_click_job(job_id, include_render=False)

            with sqlite3.connect(one_click_jobs.form_state_db_path()) as conn:
                migration_audits = conn.execute(
                    "SELECT COUNT(*) FROM audit_events WHERE job_id = ? AND event_type = ?",
                    (job_id, "legacy_migrated"),
                ).fetchone()[0]

        self.assertEqual(migrated["stage"], "FORM_OPTIONS_READY")
        self.assertEqual(authoritative["stage"], "FORM_OPTIONS_READY")
        self.assertIs(authoritative["publish_allowed"], False)
        self.assertEqual(migration_audits, 1)

    def test_compatibility_mirror_is_written_only_after_sqlite_commit(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job = prepare_legacy_one_click_job("https://v.douyin.com/example/")
            mirror = one_click_jobs.status_path(job["job_id"])
            before = mirror.read_text(encoding="utf-8")
            with sqlite3.connect(one_click_jobs.form_state_db_path()) as conn:
                conn.execute(
                    """
                    CREATE TRIGGER reject_one_click_audit
                    BEFORE INSERT ON audit_events
                    BEGIN
                        SELECT RAISE(ABORT, 'one-click audit rejected');
                    END
                    """
                )

            with self.assertRaisesRegex(
                sqlite3.IntegrityError, "one-click audit rejected"
            ):
                one_click_jobs.update_one_click_job(
                    job["job_id"], message="must roll back"
                )

            self.assertEqual(mirror.read_text(encoding="utf-8"), before)

    def test_schema_and_publish_boundary_is_server_locked(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job = prepare_one_click_job("https://v.douyin.com/example/")
            for value in (True, 1, "true", ["publish"]):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    one_click_jobs.update_one_click_job(
                        job["job_id"], publish_allowed=value
                    )
            with self.assertRaises(ValueError):
                one_click_jobs.update_one_click_job(
                    job["job_id"],
                    workflow_schema_version=one_click_jobs.LEGACY_WORKFLOW_SCHEMA_VERSION,
                )
            with self.assertRaises(ValueError):
                one_click_jobs.migrate_legacy_one_click_job(job["job_id"])
            persisted = load_one_click_job(job["job_id"], include_render=False)
            self.assertIs(persisted["publish_allowed"], False)
            self.assertEqual(
                persisted["workflow_schema_version"],
                one_click_jobs.CURRENT_WORKFLOW_SCHEMA_VERSION,
            )

    def test_form_gate_stops_before_style_or_paid_generation(self) -> None:
        fixture = _content_gate_fixture()
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ), patch("app.one_click_jobs.render_digital_human") as paid, patch(
            "app.one_click_jobs.render_hyperframes_primary"
        ) as hyperframes, patch("app.one_click_jobs.render_style_storyboards") as styles:
            job = prepare_one_click_job("https://v.douyin.com/example/")
            one_click_jobs.update_one_click_job(
                job["job_id"],
                state="awaiting_content_review",
                stage="CONTENT_REVIEW_REQUIRED",
                content_review=fixture["review"],
                copy=fixture["package"],
                approved_script=fixture["approved_script"],
                script_fingerprint=fixture["script_fingerprint"],
                available_assets=[
                    {
                        "kind": "digital_human_authorization",
                        "authorized": True,
                        "authorization_ref": "auth-1",
                        "authorization_subject": "narrator",
                        "authorization_use_scope": "digital_human",
                    }
                ],
                authorization_refs=["auth-1"],
                digital_human_subject="narrator",
            )

            waiting = one_click_jobs.prepare_form_options(job["job_id"])

        self.assertEqual(waiting["stage"], "FORM_SELECTION_REQUIRED")
        self.assertEqual(waiting["state"], "awaiting_form_selection")
        self.assertEqual(len(waiting["form_candidates"]), 4)
        paid.assert_not_called()
        hyperframes.assert_not_called()
        styles.assert_not_called()

    def test_form_selection_is_idempotent_and_only_enters_style_gate(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ), patch(
            "app.one_click_jobs.build_style_candidates",
            return_value=[{"style_id": "dense_ip_talk", "style_version": "1.0.0"}],
        ), patch(
            "app.one_click_jobs.render_style_storyboards",
            side_effect=lambda candidates, *_args: candidates,
        ), patch("app.one_click_jobs.render_digital_human") as paid:
            waiting = _prepare_form_waiting_job(Path(temp))
            body = _valid_form_selection_payload(waiting)
            first = one_click_jobs.select_form(waiting["job_id"], body)
            second = one_click_jobs.select_form(waiting["job_id"], body)
            stored = json.loads(
                (Path(temp) / waiting["job_id"] / "form_selection.json").read_text(
                    encoding="utf-8"
                )
            )

        self.assertEqual(first["stage"], "STYLE_SELECTION_REQUIRED")
        self.assertEqual(first["state"], "awaiting_style_selection")
        self.assertEqual(first["form_selection"]["selection_id"], second["form_selection"]["selection_id"])
        self.assertEqual(first["form_selection"]["idempotency_key"], second["form_selection"]["idempotency_key"])
        self.assertEqual(stored["selection_id"], first["form_selection"]["selection_id"])
        expected_profile_snapshot = {
            "ip_id": waiting["ip_id"],
            "content_lane_id": waiting["content_lane_id"],
            "profile_version": waiting["profile_version"],
            "profile_snapshot_id": waiting["profile_snapshot_id"],
            "profile_snapshot_sha256": waiting["profile_snapshot_sha256"],
        }
        self.assertEqual(
            first["form_selection"]["profile_snapshot"],
            expected_profile_snapshot,
        )
        self.assertEqual(stored["profile_snapshot"], expected_profile_snapshot)
        paid.assert_not_called()

    def test_profile_snapshot_binding_is_copied_to_each_platform_package(self) -> None:
        binding = {
            "ip_id": "ip-fixture",
            "content_lane_id": "lane-fixture",
            "profile_version": 3,
            "profile_snapshot_id": "snapshot-fixture",
            "profile_snapshot_sha256": "sha256:fixture",
        }
        package = {
            "title": "冻结标题",
            "platform_packages": {
                "douyin": {"title": "抖音标题"},
                "xiaohongshu": {"title": "小红书标题"},
            },
        }

        result = one_click_jobs._bind_profile_snapshot_to_copy_package(
            package, binding
        )

        self.assertEqual(result["profile_snapshot"], binding)
        self.assertEqual(
            result["platform_packages"]["douyin"]["profile_snapshot"], binding
        )
        self.assertEqual(
            result["platform_packages"]["xiaohongshu"]["profile_snapshot"],
            binding,
        )

    def test_profile_snapshot_binding_cannot_overwrite_another_snapshot(self) -> None:
        original = {
            "ip_id": "ip-fixture",
            "content_lane_id": "lane-fixture",
            "profile_version": 2,
            "profile_snapshot_id": "snapshot-original",
            "profile_snapshot_sha256": "sha256:original",
        }
        replacement = {
            **original,
            "profile_version": 3,
            "profile_snapshot_id": "snapshot-replacement",
            "profile_snapshot_sha256": "sha256:replacement",
        }

        with self.assertRaisesRegex(RuntimeError, "已绑定不同的 IP 资料冻结快照"):
            one_click_jobs._bind_profile_snapshot_to_copy_package(
                {"profile_snapshot": original, "platform_packages": {}},
                replacement,
            )

    def test_form_selection_rejects_stale_content_and_insufficient_cost_ceiling(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ), patch("app.one_click_jobs.render_digital_human") as paid:
            waiting = _prepare_form_waiting_job(Path(temp))
            stale = _valid_form_selection_payload(waiting)
            stale["script_fingerprint"] = "sha256:stale"
            with self.assertRaises(one_click_jobs.FormSelectionError) as stale_error:
                one_click_jobs.select_form(waiting["job_id"], stale)

            too_cheap = _valid_form_selection_payload(waiting)
            too_cheap["accepted_cost_ceiling"] = 0
            with self.assertRaises(one_click_jobs.FormSelectionError) as cost_error:
                one_click_jobs.select_form(waiting["job_id"], too_cheap)

        self.assertEqual(stale_error.exception.error_code, "content_version_conflict")
        self.assertEqual(stale_error.exception.status_code, 409)
        self.assertEqual(cost_error.exception.error_code, "insufficient_cost_ceiling")
        self.assertEqual(cost_error.exception.status_code, 422)
        paid.assert_not_called()

    def test_restart_and_retry_cannot_bypass_form_selection(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            waiting = _prepare_form_waiting_job(Path(temp))
            with self.assertRaisesRegex(ValueError, "表现形式"):
                prepare_one_click_retry(waiting["job_id"])
            self.assertEqual(reconcile_interrupted_one_click_jobs(), [])
            restored = load_one_click_job(waiting["job_id"], include_render=False)

        self.assertEqual(restored["stage"], "FORM_SELECTION_REQUIRED")
        self.assertEqual(restored["state"], "awaiting_form_selection")

    def test_form_selection_revalidates_current_asset_authorization_context(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            waiting = _prepare_form_waiting_job(Path(temp))
            body = _valid_form_selection_payload(waiting)
            one_click_jobs.update_one_click_job(
                waiting["job_id"], available_assets=[], authorization_refs=[]
            )
            with self.assertRaises(one_click_jobs.FormSelectionError) as error:
                one_click_jobs.select_form(waiting["job_id"], body)

        self.assertEqual(error.exception.error_code, "presentation_mode_not_allowed")
        self.assertEqual(error.exception.status_code, 422)

    def test_form_gate_options_ready_restart_and_retry_rebuild_to_selection_gate(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            interrupted = _prepare_form_waiting_job(Path(temp))
            interrupted_dir = Path(temp) / interrupted["job_id"]
            (interrupted_dir / "form_candidates.json").unlink()
            one_click_jobs.update_one_click_job(
                interrupted["job_id"],
                state="awaiting_content_review",
                stage="FORM_OPTIONS_READY",
                form_candidates=[],
                form_selection=None,
                content_confirmed_at="",
                content_confirmed_fingerprint="",
            )

            recovered = reconcile_interrupted_one_click_jobs()
            restored = load_one_click_job(interrupted["job_id"], include_render=False)

            retried = _prepare_form_waiting_job(Path(temp))
            retried_dir = Path(temp) / retried["job_id"]
            (retried_dir / "form_candidates.json").unlink()
            one_click_jobs.update_one_click_job(
                retried["job_id"],
                state="awaiting_content_review",
                stage="FORM_OPTIONS_READY",
                form_candidates=[],
                content_confirmed_at="",
                content_confirmed_fingerprint="",
            )
            retried_result = prepare_one_click_retry(retried["job_id"])

        self.assertEqual(recovered, [interrupted["job_id"]])
        self.assertEqual(restored["stage"], "FORM_SELECTION_REQUIRED")
        self.assertEqual(restored["state"], "awaiting_form_selection")
        self.assertEqual(len(restored["form_candidates"]), 4)
        self.assertEqual(retried_result["stage"], "FORM_SELECTION_REQUIRED")
        self.assertEqual(retried_result["state"], "awaiting_form_selection")

    def test_form_gate_options_ready_reconciliation_respects_active_and_claim_guards(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            active = _prepare_form_waiting_job(Path(temp))
            one_click_jobs.update_one_click_job(
                active["job_id"],
                state="awaiting_content_review",
                stage="FORM_OPTIONS_READY",
                form_candidates=[],
            )
            one_click_jobs.ACTIVE_JOBS.add(active["job_id"])
            try:
                with patch("app.one_click_jobs.prepare_form_options") as prepare:
                    active_recovered = reconcile_interrupted_one_click_jobs()
                    active_called = prepare.called
            finally:
                one_click_jobs.ACTIVE_JOBS.discard(active["job_id"])
            one_click_jobs.update_one_click_job(
                active["job_id"],
                state="awaiting_form_selection",
                stage="FORM_SELECTION_REQUIRED",
            )

            claimed = _prepare_form_waiting_job(Path(temp))
            one_click_jobs.update_one_click_job(
                claimed["job_id"],
                state="awaiting_content_review",
                stage="FORM_OPTIONS_READY",
                form_candidates=[],
            )
            claim_payload = load_one_click_job(claimed["job_id"], include_render=False)
            one_click_jobs.update_one_click_job(
                claimed["job_id"],
                startup_reconciliation_claim=one_click_jobs._startup_reconciliation_claim(
                    claim_payload
                ),
            )
            with patch("app.one_click_jobs.prepare_form_options") as prepare:
                claimed_recovered = reconcile_interrupted_one_click_jobs()
                claimed_called = prepare.called

        self.assertEqual(active_recovered, [])
        self.assertEqual(claimed_recovered, [])
        self.assertFalse(active_called)
        self.assertFalse(claimed_called)

    def test_form_selection_content_replacement_removes_obsolete_revisions(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            waiting = _prepare_form_waiting_job(Path(temp))
            work_dir = Path(temp) / waiting["job_id"]
            revision_dir = work_dir / "form_revisions"
            revision_dir.mkdir(exist_ok=True)
            (revision_dir / "form-selection-obsolete.json").write_text(
                json.dumps({"content_revision": 1}), encoding="utf-8"
            )
            obsolete_files = [
                work_dir / "style_selection.json",
                work_dir / "form_candidates.json",
                work_dir / "form_selection.json",
            ]
            obsolete_dirs = [
                work_dir / "style_previews",
                work_dir / "form_preview",
                revision_dir,
            ]
            for path in obsolete_files:
                path.write_text("{}", encoding="utf-8")
            for path in obsolete_dirs[:-1]:
                path.mkdir(exist_ok=True)
                (path / "obsolete.json").write_text("{}", encoding="utf-8")
            one_click_jobs.update_one_click_job(
                waiting["job_id"],
                state="awaiting_content_review",
                stage="CONTENT_REVIEW_REQUIRED",
            )

            save_frozen_content(
                waiting["job_id"], {"primary_script": "替换后的冻结主稿。"}
            )
            revision_exists = revision_dir.exists()
            obsolete_exists = [
                path.exists() for path in obsolete_files + obsolete_dirs
            ]

        self.assertFalse(revision_exists)
        self.assertEqual(obsolete_exists, [False] * len(obsolete_exists))

    def test_speech_manual_approval_resumes_only_after_transcript_match(self) -> None:
        script = "这是已冻结并通过逐字一致性核验的新口播稿。"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            jobs = root / "jobs"
            render_dir = jobs / "oneclick-abcdef1234"
            render_dir.mkdir(parents=True)
            (render_dir / "digital-human-raw.mp4").write_bytes(b"digital")
            binding = _write_test_digital_binding(render_dir, script)
            verification = {
                "passed": True,
                "transcript_match": True,
                "needs_manual_review": True,
                "status": "needs_manual_review",
                "manual_review_reasons": ["数字人口播响度异常：too_quiet"],
                "script_fingerprint": hashlib.sha256(script.encode("utf-8")).hexdigest(),
                "raw_file_sha256": binding["raw_file_sha256"],
            }
            (render_dir / "speech_verification.json").write_text(
                json.dumps(verification, ensure_ascii=False), encoding="utf-8"
            )
            with (
                patch("app.one_click_jobs.ONE_CLICK_DIR", root / "one-click"),
                patch("app.one_click_jobs.JOBS_DIR", jobs),
            ):
                job = prepare_one_click_job("https://v.douyin.com/example/")
                one_click_jobs.update_one_click_job(
                    job["job_id"],
                    state="needs_manual_review",
                    stage="verify_speech",
                    render_job_id=render_dir.name,
                    approved_script=script,
                    script_fingerprint=verification["script_fingerprint"],
                    speech_verification=verification,
                    digital_human_binding=binding,
                )

                approved = prepare_speech_review_decision(
                    job["job_id"],
                    decision="approve",
                    note="已完整试听，声音可辨认，接受当前响度。",
                )
                stored = json.loads(
                    (render_dir / "speech_verification.json").read_text(encoding="utf-8")
                )

        self.assertEqual(approved["state"], "queued")
        self.assertEqual(approved["resume_stage"], "hyperframes_plan")
        self.assertEqual(stored["status"], "manually_approved")
        self.assertFalse(stored["needs_manual_review"])
        self.assertEqual(stored["manual_decision"]["decision"], "approve")

    def test_speech_manual_approval_cannot_override_transcript_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            jobs = root / "jobs"
            render_dir = jobs / "oneclick-abcdef1234"
            render_dir.mkdir(parents=True)
            verification = {
                "passed": False,
                "transcript_match": False,
                "needs_manual_review": False,
                "status": "blocking_asr_mismatch",
            }
            (render_dir / "speech_verification.json").write_text(
                json.dumps(verification), encoding="utf-8"
            )
            with (
                patch("app.one_click_jobs.ONE_CLICK_DIR", root / "one-click"),
                patch("app.one_click_jobs.JOBS_DIR", jobs),
            ):
                job = prepare_one_click_job("https://v.douyin.com/example/")
                one_click_jobs.update_one_click_job(
                    job["job_id"],
                    state="needs_manual_review",
                    stage="verify_speech",
                    render_job_id=render_dir.name,
                    speech_verification=verification,
                )

                with self.assertRaisesRegex(ValueError, "逐字"):
                    prepare_speech_review_decision(
                        job["job_id"],
                        decision="approve",
                        note="不能覆盖硬阻断",
                    )

    def test_restart_reconciles_verified_hyperframes_checkpoint(self) -> None:
        script = "这是已冻结并通过语音核验的新口播稿。"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            jobs = root / "jobs"
            render_dir = jobs / "oneclick-abcdef1234"
            render_dir.mkdir(parents=True)
            with (
                patch("app.one_click_jobs.ONE_CLICK_DIR", root / "one-click"),
                patch("app.one_click_jobs.JOBS_DIR", jobs),
            ):
                job = prepare_one_click_job("https://v.douyin.com/example/")
                checkpoint = _seed_test_hyperframes_checkpoint(
                    work_dir=root / "one-click" / job["job_id"],
                    render_dir=render_dir,
                    script=script,
                )
                one_click_jobs.update_one_click_job(
                    job["job_id"],
                    state="running",
                    stage="hyperframes_plan",
                    render_job_id=render_dir.name,
                    **checkpoint,
                )

                recovered = reconcile_interrupted_one_click_jobs()
                restored = load_one_click_job(job["job_id"], include_render=False)

        self.assertEqual(recovered, [job["job_id"]])
        self.assertEqual(restored["state"], "queued")
        self.assertEqual(restored["resume_stage"], "hyperframes_plan")
        self.assertEqual(restored["failure_summary"]["category"], "service_interrupted")
        self.assertTrue(
            any(item["event"] == "service_restart_reconciled" for item in restored["recovery_history"])
        )

    def test_restart_keeps_human_gates_and_provider_submission_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with patch("app.one_click_jobs.ONE_CLICK_DIR", root / "one-click"):
                blocked: list[str] = []
                for state in (
                    "paused",
                    "awaiting_manual",
                    "awaiting_style_selection",
                    "render_repair_required",
                    "failed_needs_action",
                    "succeeded",
                ):
                    job = prepare_one_click_job("https://v.douyin.com/example/")
                    if state == "succeeded":
                        _persist_legacy_completed_job(job["job_id"])
                    else:
                        one_click_jobs.update_one_click_job(job["job_id"], state=state)
                    blocked.append(job["job_id"])
                provider_job = prepare_one_click_job("https://v.douyin.com/example/")
                one_click_jobs.update_one_click_job(
                    provider_job["job_id"],
                    state="running",
                    stage="digital_human",
                    provider_submission_id="maybe-submitted",
                )

                recovered = reconcile_interrupted_one_click_jobs()
                provider = load_one_click_job(provider_job["job_id"], include_render=False)

        self.assertEqual(recovered, [])
        self.assertEqual(provider["state"], "failed_needs_action")
        self.assertEqual(provider["failure_summary"]["category"], "provider_unknown_submission")
        self.assertEqual(provider["provider_submission_id"], "maybe-submitted")

    def test_restart_preserves_waiting_recovery_delay_and_skips_corrupt_status(self) -> None:
        script = "这是可继续渲染的冻结稿。"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            jobs = root / "jobs"
            render_dir = jobs / "oneclick-abcdef1234"
            render_dir.mkdir(parents=True)
            with (
                patch("app.one_click_jobs.ONE_CLICK_DIR", root / "one-click"),
                patch("app.one_click_jobs.JOBS_DIR", jobs),
            ):
                job = prepare_one_click_job("https://v.douyin.com/example/")
                checkpoint = _seed_test_hyperframes_checkpoint(
                    work_dir=root / "one-click" / job["job_id"],
                    render_dir=render_dir,
                    script=script,
                )
                scheduled = (datetime.now().astimezone() + timedelta(seconds=9)).isoformat()
                one_click_jobs.update_one_click_job(
                    job["job_id"],
                    state="auto_repair_waiting",
                    stage="hyperframes_plan",
                    render_job_id=render_dir.name,
                    auto_recovery_attempts=1,
                    recovery_generation=4,
                    recovery_attempt_token="preserved-token",
                    next_recovery_at=scheduled,
                    failure_summary={
                        "recoverable": True,
                        "matched_solution": {
                            "id": "resume_hyperframes_render",
                            "resume_stage": "hyperframes_plan",
                            "required_artifacts": [
                                "digital-human-raw.mp4",
                                "speech_verification.json",
                                "approved_script_fingerprint",
                                "style_selection.json",
                            ],
                            "validation_id": "validate_hyperframes_resume_inputs",
                        },
                    },
                    **checkpoint,
                )
                corrupt = root / "one-click" / "badbadbadbad" / "status.json"
                corrupt.parent.mkdir(parents=True)
                corrupt.write_text("{not json", encoding="utf-8")

                recovered = reconcile_interrupted_one_click_jobs()
                repeated = reconcile_interrupted_one_click_jobs()
                restored = load_one_click_job(job["job_id"], include_render=False)

        self.assertEqual(recovered, [job["job_id"]])
        self.assertEqual(repeated, [])
        self.assertEqual(restored["state"], "auto_repair_waiting")
        self.assertEqual(restored["auto_recovery_attempts"], 1)
        self.assertEqual(restored["recovery_generation"], 4)
        self.assertEqual(restored["recovery_attempt_token"], "preserved-token")
        self.assertEqual(restored["next_recovery_at"], scheduled)
        self.assertEqual(
            sum(
                item.get("event") == "service_restart_recovery_validated"
                for item in restored["recovery_history"]
            ),
            1,
        )

    def test_restart_scan_continues_after_one_task_persistence_failure(self) -> None:
        script = "这是服务重启后可安全续跑的冻结稿。"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            jobs_root = root / "jobs"
            with (
                patch("app.one_click_jobs.ONE_CLICK_DIR", root / "one-click"),
                patch("app.one_click_jobs.JOBS_DIR", jobs_root),
            ):
                seeded: list[dict] = []
                for render_name in ("oneclick-aaaaaaaaaa", "oneclick-bbbbbbbbbb"):
                    render_dir = jobs_root / render_name
                    render_dir.mkdir(parents=True)
                    job = prepare_one_click_job("https://v.douyin.com/example/")
                    checkpoint = _seed_test_hyperframes_checkpoint(
                        work_dir=root / "one-click" / job["job_id"],
                        render_dir=render_dir,
                        script=script,
                    )
                    one_click_jobs.update_one_click_job(
                        job["job_id"],
                        state="running",
                        stage="hyperframes_plan",
                        render_job_id=render_name,
                        **checkpoint,
                    )
                    seeded.append(job)
                failing_id, succeeding_id = sorted(item["job_id"] for item in seeded)
                real_save = one_click_jobs.save_one_click_job

                def selective_save(payload: dict) -> dict:
                    if payload["job_id"] == failing_id:
                        raise OSError("disk unavailable for one task")
                    return real_save(payload)

                with (
                    patch("app.one_click_jobs.save_one_click_job", side_effect=selective_save),
                    patch("app.one_click_jobs.LOGGER.warning") as warning,
                ):
                    recovered = reconcile_interrupted_one_click_jobs()

                later = load_one_click_job(succeeding_id, include_render=False)

        self.assertEqual(recovered, [succeeding_id])
        self.assertEqual(later["state"], "queued")
        warning.assert_called_once()

    def test_start_reconciled_jobs_starts_daemon_workers_after_scan(self) -> None:
        thread = Mock()
        with patch("app.one_click_jobs.threading.Thread", return_value=thread) as factory:
            start_reconciled_one_click_jobs(["abcdef123456", "abcdef123456"])

        factory.assert_not_called()
        thread.start.assert_not_called()

    def test_start_reconciled_jobs_isolates_invalid_id_and_thread_start_failure(self) -> None:
        failed_thread = Mock()
        failed_thread.start.side_effect = RuntimeError("thread unavailable")
        healthy_thread = Mock()
        with (
            patch(
                "app.one_click_jobs.threading.Thread",
                side_effect=[failed_thread, healthy_thread],
            ) as factory,
            patch("app.one_click_jobs.LOGGER.warning") as warning,
        ):
            start_reconciled_one_click_jobs(
                ["bad-id", "abcdef123456", "fedcba654321"]
            )

        factory.assert_not_called()
        failed_thread.start.assert_not_called()
        healthy_thread.start.assert_not_called()
        self.assertEqual(warning.call_count, 3)

    def test_hyperframes_delivery_writes_standard_review_status(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            render_dir = Path(temp) / "oneclick-abcdef1234"
            render_dir.mkdir()

            _write_render_review_status(render_dir)

            status = json.loads(
                (render_dir / "status.json").read_text(encoding="utf-8")
            )

        self.assertEqual(status["stage"], "complete")
        self.assertEqual(status["progress"], 100)
        self.assertIn("人工确认", status["message"])

    def test_benchmark_transcription_uses_full_quality_small_model(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "benchmark.mp4"
            source.write_bytes(b"video")
            with (
                patch("app.one_click_jobs.run"),
                patch("app.one_click_jobs.transcribe", return_value=[]) as transcribe_mock,
            ):
                _transcribe_benchmark(source, root)

        self.assertEqual(transcribe_mock.call_args.kwargs["model"], "small")

    def test_unscoped_new_job_stops_before_content_review_or_provider(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            package = {
                "title": "家长先看孩子做出的结果",
                "hook": "先别学完所有工具",
                "short_script": "家长先看结果。再用四问判断。",
                "long_script": "这是人工备选长稿。",
                "automation_summary": {},
                "visual_cards": [],
                "platform_packages": {},
            }
            with (
                patch("app.one_click_jobs.ONE_CLICK_DIR", root / "one-click"),
                patch(
                    "app.one_click_jobs._prepare_frozen_copy",
                    return_value=(
                        package,
                        {"asset_id": "benchmark", "title": "对标"},
                        {
                            "transcript": {
                                "text": "对标原稿",
                                "segments": [{"start": 0.0, "end": 2.0, "text": "对标原句"}],
                            },
                            "timeline": [],
                            "summary": {},
                        },
                        {"account": {}, "assets": []},
                    ),
                ),
                patch("app.one_click_jobs.load_engine_settings") as engine_settings,
                patch("app.one_click_jobs.digital_human_preflight") as preflight,
                patch("app.one_click_jobs.render_digital_human") as digital_human,
                patch("app.one_click_jobs.process_video") as process,
            ):
                job = prepare_legacy_one_click_job("https://v.douyin.com/example/")
                run_one_click_job(job["job_id"])
                restored = _assert_ip_context_input_required(job["job_id"])
                capability_path = (
                    root
                    / "one-click"
                    / job["job_id"]
                    / "render_capabilities.json"
                )
                self.assertFalse(capability_path.exists())

        engine_settings.assert_not_called()
        preflight.assert_not_called()
        digital_human.assert_not_called()
        process.assert_not_called()

    def test_content_confirmation_builds_form_gate_for_same_job(self) -> None:
        fixture = _content_gate_fixture()
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ), patch(
            "app.one_click_jobs.render_style_storyboards",
            side_effect=lambda candidates, *_args: candidates,
        ):
            job = prepare_one_click_job("https://v.douyin.com/example/")
            one_click_jobs.update_one_click_job(
                job["job_id"],
                state="awaiting_content_review",
                stage="CONTENT_REVIEW_REQUIRED",
                content_review=fixture["review"],
                copy=fixture["package"],
                approved_script=fixture["approved_script"],
                script_fingerprint=fixture["script_fingerprint"],
                benchmark_analysis=fixture["benchmark_analysis"],
                material_summary={},
            )

            confirmed = _confirm_current_content(job["job_id"])

        self.assertEqual(confirmed["state"], "awaiting_form_selection")
        self.assertEqual(confirmed["stage"], "FORM_SELECTION_REQUIRED")
        self.assertTrue(confirmed["form_candidates"])
        self.assertNotIn("style_candidates", confirmed)
        self.assertTrue(confirmed["content_confirmed_at"])
        self.assertEqual(
            confirmed["content_confirmed_fingerprint"],
            confirmed["content_review"]["script_fingerprint"],
        )

    def test_content_confirmation_rejects_stale_revision_and_fingerprint(self) -> None:
        fixture = _content_gate_fixture()
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ), patch("app.one_click_jobs.render_style_storyboards") as render:
            job = prepare_one_click_job("https://v.douyin.com/example/")
            one_click_jobs.update_one_click_job(
                job["job_id"],
                state="awaiting_content_review",
                stage="CONTENT_REVIEW_REQUIRED",
                content_review=fixture["review"],
                copy=fixture["package"],
                approved_script=fixture["approved_script"],
                script_fingerprint=fixture["script_fingerprint"],
                benchmark_analysis=fixture["benchmark_analysis"],
                material_summary={},
            )
            stale_revision = fixture["review"]["content_revision"]
            stale_fingerprint = fixture["review"]["script_fingerprint"]
            save_frozen_content(job["job_id"], {"primary_script": "另一标签页保存的新稿。"})

            with self.assertRaisesRegex(ValueError, "版本|指纹|失效"):
                confirm_frozen_content(
                    job["job_id"],
                    expected_content_revision=stale_revision,
                    expected_script_fingerprint=stale_fingerprint,
                )

        render.assert_not_called()

    def test_content_save_rejects_stale_client_revision_before_overwrite(self) -> None:
        fixture = _content_gate_fixture()
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job = prepare_one_click_job("https://v.douyin.com/example/")
            one_click_jobs.update_one_click_job(
                job["job_id"],
                state="awaiting_content_review",
                stage="CONTENT_REVIEW_REQUIRED",
                content_review=fixture["review"],
                copy=fixture["package"],
                approved_script=fixture["approved_script"],
                script_fingerprint=fixture["script_fingerprint"],
                benchmark_analysis=fixture["benchmark_analysis"],
                material_summary={},
            )
            stale_revision = fixture["review"]["content_revision"]
            stale_fingerprint = fixture["review"]["script_fingerprint"]
            save_frozen_content(
                job["job_id"],
                {
                    "primary_script": "新标签页已经保存的稿件。",
                    "expected_content_revision": stale_revision,
                    "expected_script_fingerprint": stale_fingerprint,
                },
            )

            with self.assertRaisesRegex(ValueError, "版本|指纹|失效"):
                save_frozen_content(
                    job["job_id"],
                    {
                        "primary_script": "旧标签页不应覆盖的稿件。",
                        "expected_content_revision": stale_revision,
                        "expected_script_fingerprint": stale_fingerprint,
                    },
                )
            restored = load_one_click_job(job["job_id"], include_render=False)

        self.assertEqual(restored["approved_script"], "新标签页已经保存的稿件。")

    def test_local_retranscription_invalidates_gates_and_preserves_revision(self) -> None:
        fixture = _content_gate_fixture()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "benchmark.mp4"
            source.write_bytes(b"local-video")
            artifact = {
                "path": str(source),
                "size": source.stat().st_size,
                "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            }
            with (
                patch("app.one_click_jobs.ONE_CLICK_DIR", root / "one-click"),
                patch(
                    "app.one_click_jobs._transcribe_benchmark",
                    return_value=[Segment(0.0, 3.0, "重新转写后的完整原稿。")],
                ),
                patch(
                    "app.one_click_jobs.analyze_benchmark_video",
                    return_value={
                        "duration_seconds": 3.0,
                        "transcript": {
                            "text": "重新转写后的完整原稿。",
                            "segments": [
                                {
                                    "start": 0.0,
                                    "end": 3.0,
                                    "text": "重新转写后的完整原稿。",
                                }
                            ],
                        },
                        "timeline": [],
                        "summary": {},
                    },
                ),
                patch("app.one_click_jobs.render_digital_human") as provider,
            ):
                job = prepare_one_click_job("https://v.douyin.com/example/")
                one_click_jobs.update_one_click_job(
                    job["job_id"],
                    state="awaiting_content_review",
                    stage="CONTENT_REVIEW_REQUIRED",
                    content_review=fixture["review"],
                    copy=fixture["package"],
                    approved_script=fixture["approved_script"],
                    script_fingerprint=fixture["script_fingerprint"],
                    benchmark_analysis=fixture["benchmark_analysis"],
                    benchmark_artifact=artifact,
                    material_summary={},
                    style_candidates=[{"style_id": "stale"}],
                    style_selection={"style_id": "stale"},
                    content_confirmed_at="old",
                    content_confirmed_fingerprint="old",
                )

                revised = one_click_jobs.retranscribe_benchmark_content(job["job_id"])

        self.assertEqual(revised["state"], "awaiting_content_review")
        self.assertEqual(revised["content_review"]["content_revision"], 2)
        self.assertEqual(
            revised["content_review"]["benchmark"]["transcript"],
            "重新转写后的完整原稿。",
        )
        self.assertEqual(revised["style_candidates"], [])
        self.assertIsNone(revised["style_selection"])
        self.assertEqual(revised["content_confirmed_at"], "")
        self.assertEqual(
            one_click_jobs._validate_content_review_binding(revised),
            revised["content_review"]["script_fingerprint"],
        )
        provider.assert_not_called()

    def test_provider_submission_is_persisted_before_download_failure(self) -> None:
        script = "冻结的新口播稿。"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)

            def fail_after_submission(**kwargs: object) -> dict:
                callback = kwargs["submission_callback"]
                callback(
                    {
                        "video_id": "paid-video-1",
                        "provider": "heygen",
                        "provider_applied_voice_settings": {
                            "speed": 1.1,
                            "pitch": 0,
                        },
                    }
                )
                raise RuntimeError("download failed")

            with (
                patch("app.one_click_jobs.ONE_CLICK_DIR", root / "one-click"),
                patch(
                    "app.one_click_jobs.digital_human_preflight",
                    return_value={"ready": True, "voice_id_configured": True},
                ),
                patch(
                    "app.one_click_jobs.persist_digital_human_plan",
                    return_value={"state": "ready_to_render"},
                ),
                patch(
                    "app.one_click_jobs.render_digital_human",
                    side_effect=fail_after_submission,
                ),
            ):
                job = prepare_one_click_job("https://v.douyin.com/example/")
                with self.assertRaisesRegex(RuntimeError, "download failed"):
                    _prepare_digital_human_primary_source(
                        job_id=job["job_id"],
                        work_dir=root / "one-click" / job["job_id"],
                        render_dir=root / "render",
                        copy_package={"title": "标题"},
                        engine_settings={
                            "digital_human_enabled": True,
                            "digital_human_provider": "heygen",
                            "heygen": {"avatar_id": "avatar", "voice_id": "voice"},
                        },
                        workspace={"account": {}, "assets": []},
                        approved_script=script,
                        approved_script_fingerprint=hashlib.sha256(
                            script.encode("utf-8")
                        ).hexdigest(),
                        delivery_profile={"speed": 1.1, "pitch": 0},
                    )
                persisted = load_one_click_job(job["job_id"], include_render=False)

        self.assertEqual(persisted["provider_submission_id"], "paid-video-1")
        self.assertEqual(
            persisted["provider_submission"]["provider_applied_voice_settings"],
            {"speed": 1.1, "pitch": 0},
        )
    def test_confirmation_rejects_malformed_or_mismatched_content_without_side_effects(
        self,
    ) -> None:
        fixture = _content_gate_fixture()

        def empty_review_fingerprint(payload: dict) -> None:
            payload["content_review"]["script_fingerprint"] = ""

        def invalid_review_shape(payload: dict) -> None:
            payload["content_review"] = 17

        def stale_review_fingerprint(payload: dict) -> None:
            payload["content_review"]["script_fingerprint"] = "stale"

        def mismatched_review_scripts(payload: dict) -> None:
            payload["content_review"]["rewrite"]["primary"]["script"] = "另一份主稿。"

        def mismatched_approved_script(payload: dict) -> None:
            payload["approved_script"] = "另一份已批准主稿。"
            payload["script_fingerprint"] = hashlib.sha256(
                payload["approved_script"].encode("utf-8")
            ).hexdigest()

        def mismatched_approved_fingerprint(payload: dict) -> None:
            payload["script_fingerprint"] = "stale"

        malformed_cases = {
            "invalid review shape": invalid_review_shape,
            "empty review fingerprint": empty_review_fingerprint,
            "stale review fingerprint": stale_review_fingerprint,
            "review script mismatch": mismatched_review_scripts,
            "approved script mismatch": mismatched_approved_script,
            "approved fingerprint mismatch": mismatched_approved_fingerprint,
        }
        for label, mutate in malformed_cases.items():
            with self.subTest(label=label), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                payload = {
                    "content_review": json.loads(json.dumps(fixture["review"])),
                    "copy": dict(fixture["package"]),
                    "approved_script": fixture["approved_script"],
                    "script_fingerprint": fixture["script_fingerprint"],
                    "benchmark_analysis": fixture["benchmark_analysis"],
                    "material_summary": {},
                }
                mutate(payload)
                with (
                    patch("app.one_click_jobs.ONE_CLICK_DIR", root),
                    patch(
                        "app.one_click_jobs.build_style_candidates",
                        return_value=[],
                    ) as build,
                    patch(
                        "app.one_click_jobs.render_style_storyboards",
                        return_value=[],
                    ) as render,
                    patch("app.one_click_jobs._persist_style_gate_artifacts") as persist,
                ):
                    job = prepare_one_click_job("https://v.douyin.com/example/")
                    one_click_jobs.update_one_click_job(
                        job["job_id"],
                        state="awaiting_content_review",
                        stage="CONTENT_REVIEW_REQUIRED",
                        **payload,
                    )

                    with self.assertRaises(ValueError):
                        _confirm_current_content(job["job_id"])

                    restored = load_one_click_job(job["job_id"], include_render=False)

                self.assertEqual(restored["state"], "awaiting_content_review")
                self.assertEqual(restored.get("style_candidates"), None)
                self.assertFalse((root / job["job_id"] / "style_previews").exists())
                build.assert_not_called()
                render.assert_not_called()
                persist.assert_not_called()

    def test_refresh_rejects_invalid_content_confirmation_without_side_effects(
        self,
    ) -> None:
        fixture = _content_gate_fixture()
        invalid_cases = {
            "absent confirmation": ("", fixture["approved_script"], fixture["script_fingerprint"]),
            "stale confirmation": ("stale", fixture["approved_script"], fixture["script_fingerprint"]),
            "approved script mismatch": (
                fixture["review"]["script_fingerprint"],
                "另一份已批准主稿。",
                hashlib.sha256("另一份已批准主稿。".encode("utf-8")).hexdigest(),
            ),
        }
        for label, (
            confirmed_fingerprint,
            approved_script,
            script_fingerprint,
        ) in invalid_cases.items():
            with self.subTest(label=label), tempfile.TemporaryDirectory() as temp:
                with (
                    patch("app.one_click_jobs.ONE_CLICK_DIR", Path(temp)),
                    patch(
                        "app.one_click_jobs.build_style_candidates",
                        return_value=[],
                    ) as build,
                    patch(
                        "app.one_click_jobs.render_style_storyboards",
                        return_value=[],
                    ) as render,
                    patch("app.one_click_jobs._persist_style_gate_artifacts") as persist,
                ):
                    job = prepare_one_click_job("https://v.douyin.com/example/")
                    one_click_jobs.update_one_click_job(
                        job["job_id"],
                        state="awaiting_style_selection",
                        stage="STYLE_SELECTION_REQUIRED",
                        content_review=fixture["review"],
                        copy=fixture["package"],
                        approved_script=approved_script,
                        script_fingerprint=script_fingerprint,
                        content_confirmed_at="2026-07-23T00:00:00+08:00",
                        content_confirmed_fingerprint=confirmed_fingerprint,
                        benchmark_analysis=fixture["benchmark_analysis"],
                        material_summary={},
                    )

                    with self.assertRaisesRegex(
                        ValueError, "内容.*确认|确认.*内容|主稿"
                    ):
                        one_click_jobs.refresh_style_candidates(job["job_id"])

                build.assert_not_called()
                render.assert_not_called()
                persist.assert_not_called()

    def test_style_selection_rejects_absent_or_stale_content_confirmation(self) -> None:
        fixture = _content_gate_fixture()
        candidate = {
            "style_id": "dense_ip_talk",
            "style_version": "1.0.0",
            "name_zh": "高密度 IP 口播",
            "parameters": {
                "pace": "fast",
                "caption_density": "high",
                "pip": True,
                "transition_intensity": 2,
                "color_intensity": 2,
            },
            "capabilities": ["HyperFrames", "FFmpeg"],
            "paid_services": [],
        }
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job = prepare_one_click_job("https://v.douyin.com/example/")
            for confirmed_fingerprint in ("", "stale"):
                with self.subTest(confirmed_fingerprint=confirmed_fingerprint):
                    one_click_jobs.update_one_click_job(
                        job["job_id"],
                        state="awaiting_style_selection",
                        stage="STYLE_SELECTION_REQUIRED",
                        content_review=fixture["review"],
                        copy=fixture["package"],
                        approved_script=fixture["approved_script"],
                        script_fingerprint=fixture["script_fingerprint"],
                        content_confirmed_fingerprint=confirmed_fingerprint,
                        content_confirmed_at="2026-07-23T00:00:00+08:00",
                        style_candidates=[candidate],
                    )
                    with self.assertRaisesRegex(ValueError, "内容.*确认|确认.*内容"):
                        select_one_click_style(
                            job["job_id"],
                            {"style_id": "dense_ip_talk", "parameters": {}},
                        )

    def test_refreezing_content_clears_confirmation_and_stays_in_content_review(self) -> None:
        fixture = _content_gate_fixture("原始主稿。")
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job = prepare_one_click_job("https://v.douyin.com/example/")
            one_click_jobs.update_one_click_job(
                job["job_id"],
                state="awaiting_content_review",
                stage="CONTENT_REVIEW_REQUIRED",
                copy=fixture["package"],
                content_review=fixture["review"],
                approved_script=fixture["approved_script"],
                script_fingerprint=fixture["script_fingerprint"],
                content_confirmed_at="2026-07-23T00:00:00+08:00",
                content_confirmed_fingerprint=fixture["review"]["script_fingerprint"],
                style_candidates=[{"style_id": "dense_ip_talk"}],
                style_selection={"style_id": "dense_ip_talk"},
            )
            work_dir = Path(temp) / job["job_id"]
            work_dir.mkdir(parents=True, exist_ok=True)
            (work_dir / "render_capabilities.json").write_text(
                json.dumps(
                    {"paid_generation_blocked_until_style_confirmation": False}
                ),
                encoding="utf-8",
            )

            revised = save_frozen_content(job["job_id"], {"primary_script": "更新后的主稿。"})
            capabilities = json.loads(
                (work_dir / "render_capabilities.json").read_text(encoding="utf-8")
            )

        self.assertEqual(revised["state"], "awaiting_content_review")
        self.assertEqual(revised["stage"], "CONTENT_REVIEW_REQUIRED")
        self.assertEqual(revised["content_confirmed_at"], "")
        self.assertEqual(revised["content_confirmed_fingerprint"], "")
        self.assertEqual(revised["style_candidates"], [])
        self.assertIsNone(revised["style_selection"])
        self.assertTrue(
            capabilities["paid_generation_blocked_until_style_confirmation"]
        )

    def test_content_confirmation_loses_compare_and_swap_to_content_edit(self) -> None:
        fixture = _content_gate_fixture()
        render_started = Event()
        release_render = Event()

        original_build_form_candidates = one_click_jobs.build_form_candidates

        def slow_build_form_candidates(context: dict) -> list[dict]:
            render_started.set()
            if not release_render.wait(timeout=5):
                raise TimeoutError("test did not release form candidate build")
            return original_build_form_candidates(context)

        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ), patch(
            "app.one_click_jobs.build_form_candidates",
            side_effect=slow_build_form_candidates,
        ):
            job = prepare_one_click_job("https://v.douyin.com/example/")
            one_click_jobs.update_one_click_job(
                job["job_id"],
                state="awaiting_content_review",
                stage="CONTENT_REVIEW_REQUIRED",
                content_review=fixture["review"],
                copy=fixture["package"],
                approved_script=fixture["approved_script"],
                script_fingerprint=fixture["script_fingerprint"],
                benchmark_analysis=fixture["benchmark_analysis"],
                material_summary={},
            )
            with ThreadPoolExecutor(max_workers=1) as executor:
                confirmation = executor.submit(
                    _confirm_current_content, job["job_id"]
                )
                self.assertTrue(render_started.wait(timeout=5))
                revised = save_frozen_content(
                    job["job_id"], {"primary_script": "并发修改后的主稿。"}
                )
                release_render.set()
                with self.assertRaisesRegex(ValueError, "内容.*变更|确认.*失效"):
                    confirmation.result(timeout=5)

            restored = load_one_click_job(job["job_id"], include_render=False)

        self.assertEqual(revised["state"], "awaiting_content_review")
        self.assertEqual(restored["state"], "awaiting_content_review")
        self.assertEqual(restored["style_candidates"], [])
        self.assertEqual(restored["approved_script"], "并发修改后的主稿。")

    def test_content_edit_loses_compare_and_swap_to_confirmation(self) -> None:
        fixture = _content_gate_fixture()
        generation_started = Event()
        release_generation = Event()

        def slow_generation(**_kwargs: object) -> dict:
            generation_started.set()
            if not release_generation.wait(timeout=5):
                raise TimeoutError("test did not release content generation")
            return dict(fixture["package"])

        with (
            tempfile.TemporaryDirectory() as temp,
            patch("app.one_click_jobs.ONE_CLICK_DIR", Path(temp)),
            patch(
                "app.one_click_jobs.generate_content_package",
                side_effect=slow_generation,
            ),
            patch(
                "app.one_click_jobs.automate_content_package",
                return_value=dict(fixture["package"]),
            ),
            patch(
                "app.one_click_jobs.load_brand_profile",
                return_value={"education": {"tags": []}, "guardrails": []},
            ),
            patch(
                "app.one_click_jobs.render_style_storyboards",
                side_effect=lambda candidates, *_args: candidates,
            ),
        ):
            job = prepare_one_click_job("https://v.douyin.com/example/")
            one_click_jobs.update_one_click_job(
                job["job_id"],
                state="awaiting_content_review",
                stage="CONTENT_REVIEW_REQUIRED",
                content_review=fixture["review"],
                copy=fixture["package"],
                approved_script=fixture["approved_script"],
                script_fingerprint=fixture["script_fingerprint"],
                benchmark={"asset_id": "benchmark"},
                benchmark_analysis=fixture["benchmark_analysis"],
                material_summary={},
                workspace_summary={"account": {}},
            )
            with ThreadPoolExecutor(max_workers=1) as executor:
                edit = executor.submit(
                    save_frozen_content,
                    job["job_id"],
                    {
                        "regenerate_from_context": True,
                        "account_context": {"audience": "家长"},
                    },
                )
                self.assertTrue(generation_started.wait(timeout=5))
                confirmed = _confirm_current_content(job["job_id"])
                release_generation.set()
                with self.assertRaisesRegex(ValueError, "内容.*变更|确认.*失效|关卡"):
                    edit.result(timeout=5)

            restored = load_one_click_job(job["job_id"], include_render=False)

        self.assertEqual(confirmed["state"], "awaiting_form_selection")
        self.assertEqual(restored["state"], "awaiting_form_selection")
        self.assertEqual(restored["stage"], "FORM_SELECTION_REQUIRED")
        self.assertTrue(restored["form_candidates"])
        self.assertNotIn("style_candidates", restored)

    def test_regenerate_from_context_avoids_provider_and_media_calls(self) -> None:
        fixture = _content_gate_fixture()
        regenerated = dict(fixture["package"])
        regenerated["short_script"] = "根据新账号上下文生成的主稿。"
        regenerated["shootable_script"] = regenerated["short_script"]
        with (
            tempfile.TemporaryDirectory() as temp,
            patch("app.one_click_jobs.ONE_CLICK_DIR", Path(temp)),
            patch(
                "app.one_click_jobs.generate_content_package",
                return_value=regenerated,
            ) as generate,
            patch(
                "app.one_click_jobs.automate_content_package",
                return_value=regenerated,
            ) as automate,
            patch(
                "app.one_click_jobs.load_brand_profile",
                return_value={"education": {"tags": []}, "guardrails": []},
            ),
            patch("app.one_click_jobs.build_style_candidates") as build_styles,
            patch("app.one_click_jobs.render_style_storyboards") as render_previews,
            patch("app.one_click_jobs.digital_human_preflight") as preflight,
            patch("app.one_click_jobs.render_digital_human") as render_digital_human,
            patch("app.one_click_jobs.process_video") as process_video,
            patch("app.one_click_jobs.load_engine_settings") as engine_settings,
        ):
            root = Path(temp)
            job = prepare_one_click_job("https://v.douyin.com/example/")
            one_click_jobs.update_one_click_job(
                job["job_id"],
                state="awaiting_content_review",
                stage="CONTENT_REVIEW_REQUIRED",
                content_review=fixture["review"],
                copy=fixture["package"],
                approved_script=fixture["approved_script"],
                script_fingerprint=fixture["script_fingerprint"],
                benchmark={"asset_id": "benchmark"},
                benchmark_analysis=fixture["benchmark_analysis"],
                material_summary={},
                workspace_summary={"account": {"positioning": "旧定位"}},
            )

            revised = save_frozen_content(
                job["job_id"],
                {
                    "regenerate_from_context": True,
                    "account_context": {
                        "content_lane": "新赛道",
                        "audience": "新受众",
                        "video_direction": "新方向",
                    },
                },
            )
            capability_path = (
                root
                / job["job_id"]
                / "render_capabilities.json"
            )
            self.assertTrue(capability_path.is_file())
            capabilities = json.loads(
                capability_path.read_text(encoding="utf-8")
            )

        self.assertEqual(revised["state"], "awaiting_content_review")
        self.assertEqual(
            generate.call_args.kwargs["benchmark_text"],
            fixture["benchmark_analysis"]["transcript"]["text"],
        )
        self.assertEqual(
            generate.call_args.kwargs["account"]["content_lane"], "新赛道"
        )
        generate.assert_called_once()
        automate.assert_called_once()
        build_styles.assert_not_called()
        render_previews.assert_not_called()
        preflight.assert_not_called()
        render_digital_human.assert_not_called()
        process_video.assert_not_called()
        engine_settings.assert_not_called()
        self.assertTrue(
            capabilities["paid_generation_blocked_until_style_confirmation"]
        )

    def test_retry_cannot_bypass_unconfirmed_style(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job = prepare_one_click_job("https://v.douyin.com/example/")
            one_click_jobs.update_one_click_job(
                job["job_id"],
                state="awaiting_style_selection",
                stage="STYLE_SELECTION_REQUIRED",
            )
            with self.assertRaisesRegex(ValueError, "先确认制作风格"):
                prepare_one_click_retry(job["job_id"])

    def test_style_confirmation_resumes_same_job(self) -> None:
        fixture = _content_gate_fixture()
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job = prepare_one_click_job("https://v.douyin.com/example/")
            candidate = {
                "style_id": "dense_ip_talk",
                "style_version": "1.0.0",
                "name_zh": "高密度 IP 口播",
                "parameters": {
                    "pace": "fast",
                    "caption_density": "high",
                    "pip": True,
                    "transition_intensity": 2,
                    "color_intensity": 2,
                },
                "capabilities": ["HyperFrames", "FFmpeg"],
                "paid_services": [],
            }
            one_click_jobs.update_one_click_job(
                job["job_id"],
                state="awaiting_style_selection",
                stage="STYLE_SELECTION_REQUIRED",
                content_review=fixture["review"],
                copy=fixture["package"],
                approved_script=fixture["approved_script"],
                script_fingerprint=fixture["script_fingerprint"],
                content_confirmed_at="2026-07-23T00:00:00+08:00",
                content_confirmed_fingerprint=fixture["review"]["script_fingerprint"],
                style_candidates=[candidate],
            )
            selected = select_one_click_style(
                job["job_id"], {"style_id": "dense_ip_talk", "parameters": {}}
            )

        self.assertEqual(selected["job_id"], job["job_id"])
        self.assertEqual(selected["state"], "queued")
        self.assertEqual(selected["resume_stage"], "style_confirmed")
        self.assertEqual(selected["style_selection"]["selected_by"], "user")
        self.assertEqual(
            selected["style_selection"]["profile_snapshot"],
            {
                "ip_id": job["ip_id"],
                "content_lane_id": job["content_lane_id"],
                "profile_version": job["profile_version"],
                "profile_snapshot_id": job["profile_snapshot_id"],
                "profile_snapshot_sha256": job["profile_snapshot_sha256"],
            },
        )

    def test_style_confirmed_copy_mutation_blocks_provider_and_speech_qa(self) -> None:
        fixture = _content_gate_fixture()
        mutated_copy = dict(fixture["package"])
        mutated_copy["short_script"] = "风格确认后被篡改的未批准口播稿。"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            jobs = root / "jobs"

            def create_render_dir(render_job_id: str) -> Path:
                render_dir = jobs / render_job_id
                render_dir.mkdir(parents=True, exist_ok=True)
                return render_dir

            def render_mutated_copy(**kwargs: object) -> dict:
                render_dir = Path(str(kwargs["output_dir"]))
                raw_video = render_dir / "digital-human-raw.mp4"
                raw_video.write_bytes(b"mutated-provider-video")
                return {
                    "state": "rendered",
                    "provider": "heygen",
                    "video_id": "mutated-provider-call",
                    "raw_video": str(raw_video),
                }

            with (
                patch("app.one_click_jobs.ONE_CLICK_DIR", root / "one-click"),
                patch("app.one_click_jobs.JOBS_DIR", jobs),
                patch("app.one_click_jobs.load_state", return_value={"account": {}, "assets": []}),
                patch("app.one_click_jobs.create_job_dir", side_effect=create_render_dir),
                patch("app.one_click_jobs.load_engine_settings", return_value={}),
                patch(
                    "app.one_click_jobs.digital_human_preflight",
                    return_value={"ready": True},
                ),
                patch("app.one_click_jobs.persist_digital_human_plan", return_value={}),
                patch(
                    "app.one_click_jobs.render_digital_human",
                    side_effect=render_mutated_copy,
                ) as render,
                patch(
                    "app.one_click_jobs.transcribe",
                    return_value=[Segment(0, 2, mutated_copy["short_script"])],
                ) as transcribe_mock,
                patch(
                    "app.one_click_jobs.verify_spoken_script",
                    side_effect=RuntimeError("stop after speech QA"),
                ) as speech_qa,
                patch(
                    "app.one_click_jobs.render_hyperframes_primary"
                ) as hyperframes,
                patch(
                    "app.one_click_jobs.record_failure_diagnosis",
                    return_value={"state": "failed_needs_action"},
                ),
            ):
                job = prepare_one_click_job("https://v.douyin.com/example/")
                one_click_jobs.update_one_click_job(
                    job["job_id"],
                    state="queued",
                    stage="queued",
                    resume_stage="style_confirmed",
                    digital_human_mode="heygen_api_auto",
                    benchmark={"asset_id": "benchmark", "title": "对标"},
                    content_review=fixture["review"],
                    copy=mutated_copy,
                    approved_script=fixture["approved_script"],
                    script_fingerprint=fixture["script_fingerprint"],
                    content_confirmed_at="2026-07-23T00:00:00+08:00",
                    content_confirmed_fingerprint=fixture["review"]["script_fingerprint"],
                    style_selection={
                        "style_id": "dense_ip_talk",
                        "style_version": "1.0.0",
                        "content_fingerprint": fixture["review"]["script_fingerprint"],
                    },
                )

                run_one_click_job(job["job_id"])

        render.assert_not_called()
        transcribe_mock.assert_not_called()
        speech_qa.assert_not_called()
        hyperframes.assert_not_called()

    def test_style_confirmed_copy_mutation_blocks_web_handoff(self) -> None:
        fixture = _content_gate_fixture()
        mutated_copy = dict(fixture["package"])
        mutated_copy["shootable_script"] = "风格确认后被篡改的网页交接稿。"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            jobs = root / "jobs"

            def create_render_dir(render_job_id: str) -> Path:
                render_dir = jobs / render_job_id
                render_dir.mkdir(parents=True, exist_ok=True)
                return render_dir

            with (
                patch("app.one_click_jobs.ONE_CLICK_DIR", root / "one-click"),
                patch("app.one_click_jobs.JOBS_DIR", jobs),
                patch("app.one_click_jobs.load_state", return_value={"account": {}, "assets": []}),
                patch("app.one_click_jobs.create_job_dir", side_effect=create_render_dir),
                patch("app.one_click_jobs.load_engine_settings", return_value={}),
                patch(
                    "app.one_click_jobs.prepare_heygen_web_handoff",
                    side_effect=RuntimeError("web handoff must not run"),
                ) as web_handoff,
                patch("app.one_click_jobs.render_digital_human") as render,
                patch("app.one_click_jobs.transcribe") as transcribe_mock,
                patch("app.one_click_jobs.verify_spoken_script") as speech_qa,
                patch(
                    "app.one_click_jobs.render_hyperframes_primary"
                ) as hyperframes,
                patch(
                    "app.one_click_jobs.record_failure_diagnosis",
                    return_value={"state": "failed_needs_action"},
                ),
            ):
                job = prepare_legacy_one_click_job(
                    "https://v.douyin.com/example/",
                    digital_human_mode="heygen_web_manual",
                )
                one_click_jobs.update_one_click_job(
                    job["job_id"],
                    state="queued",
                    stage="queued",
                    resume_stage="style_confirmed",
                    benchmark={"asset_id": "benchmark", "title": "对标"},
                    content_review=fixture["review"],
                    copy=mutated_copy,
                    approved_script=fixture["approved_script"],
                    script_fingerprint=fixture["script_fingerprint"],
                    content_confirmed_at="2026-07-23T00:00:00+08:00",
                    content_confirmed_fingerprint=fixture["review"]["script_fingerprint"],
                    style_selection={
                        "style_id": "dense_ip_talk",
                        "style_version": "1.0.0",
                        "content_fingerprint": fixture["review"]["script_fingerprint"],
                    },
                )

                run_one_click_job(job["job_id"])

        web_handoff.assert_not_called()
        render.assert_not_called()
        transcribe_mock.assert_not_called()
        speech_qa.assert_not_called()
        hyperframes.assert_not_called()

    def test_post_confirmation_evidence_with_invalid_resume_stage_fails_closed(
        self,
    ) -> None:
        fixture = _content_gate_fixture()
        for resume_stage in ("", "unexpected_production_stage"):
            with self.subTest(resume_stage=resume_stage), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                jobs = root / "jobs"
                mutated_copy = dict(fixture["package"])
                mutated_copy["short_script"] = (
                    f"确认后被篡改且断点为 {resume_stage or 'blank'} 的口播稿。"
                )

                def create_render_dir(render_job_id: str) -> Path:
                    render_dir = jobs / render_job_id
                    render_dir.mkdir(parents=True, exist_ok=True)
                    return render_dir

                def render_mutated_copy(**kwargs: object) -> dict:
                    render_dir = Path(str(kwargs["output_dir"]))
                    raw_video = render_dir / "digital-human-raw.mp4"
                    raw_video.write_bytes(b"mutated-provider-video")
                    return {
                        "state": "rendered",
                        "provider": "heygen",
                        "video_id": "mutated-provider-call",
                        "raw_video": str(raw_video),
                    }

                with (
                    patch("app.one_click_jobs.ONE_CLICK_DIR", root / "one-click"),
                    patch("app.one_click_jobs.JOBS_DIR", jobs),
                    patch(
                        "app.one_click_jobs._prepare_frozen_copy",
                        return_value=(
                            mutated_copy,
                            {"asset_id": "benchmark", "title": "对标"},
                            fixture["benchmark_analysis"],
                            {"account": {}, "assets": []},
                        ),
                    ) as prepare_copy,
                    patch("app.one_click_jobs.create_job_dir", side_effect=create_render_dir),
                    patch("app.one_click_jobs.load_engine_settings", return_value={}),
                    patch(
                        "app.one_click_jobs.digital_human_preflight",
                        return_value={"ready": True},
                    ),
                    patch(
                        "app.one_click_jobs.persist_digital_human_plan",
                        return_value={},
                    ),
                    patch(
                        "app.one_click_jobs.render_digital_human",
                        side_effect=render_mutated_copy,
                    ) as render,
                    patch(
                        "app.one_click_jobs.prepare_heygen_web_handoff"
                    ) as web_handoff,
                    patch(
                        "app.one_click_jobs.transcribe",
                        return_value=[Segment(0, 2, mutated_copy["short_script"])],
                    ) as transcribe_mock,
                    patch(
                        "app.one_click_jobs.verify_spoken_script",
                        side_effect=RuntimeError("stop after speech QA"),
                    ) as speech_qa,
                    patch(
                        "app.one_click_jobs.render_hyperframes_primary"
                    ) as hyperframes,
                    patch(
                        "app.one_click_jobs.record_failure_diagnosis",
                        return_value={"state": "failed_needs_action"},
                    ),
                ):
                    job = prepare_one_click_job("https://v.douyin.com/example/")
                    one_click_jobs.update_one_click_job(
                        job["job_id"],
                        state="queued",
                        stage="queued",
                        resume_stage=resume_stage,
                        digital_human_mode="heygen_api_auto",
                        benchmark={"asset_id": "benchmark", "title": "对标"},
                        content_review=fixture["review"],
                        copy=mutated_copy,
                        approved_script=fixture["approved_script"],
                        script_fingerprint=fixture["script_fingerprint"],
                        content_confirmed_at="2026-07-23T00:00:00+08:00",
                        content_confirmed_fingerprint=fixture["review"][
                            "script_fingerprint"
                        ],
                        style_selection={
                            "style_id": "dense_ip_talk",
                            "style_version": "1.0.0",
                            "content_fingerprint": fixture["review"][
                                "script_fingerprint"
                            ],
                        },
                    )

                    run_one_click_job(job["job_id"])

                prepare_copy.assert_not_called()
                render.assert_not_called()
                web_handoff.assert_not_called()
                transcribe_mock.assert_not_called()
                speech_qa.assert_not_called()
                hyperframes.assert_not_called()

    def test_style_rerender_preserves_digital_human_and_returns_to_gate(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            jobs = root / "jobs"
            render_dir = jobs / "oneclick-abcdef1234"
            render_dir.mkdir(parents=True)
            with (
                patch("app.one_click_jobs.ONE_CLICK_DIR", root / "one-click"),
                patch("app.one_click_jobs.JOBS_DIR", jobs),
            ):
                job = prepare_one_click_job("https://v.douyin.com/example/")
                checkpoint = _seed_test_hyperframes_checkpoint(
                    work_dir=root / "one-click" / job["job_id"],
                    render_dir=render_dir,
                    script="冻结稿",
                )
                _persist_legacy_completed_job(
                    job["job_id"],
                    render_job_id=render_dir.name,
                    **checkpoint,
                )
                waiting = prepare_style_rerender(job["job_id"])

        self.assertEqual(waiting["state"], "awaiting_style_selection")
        self.assertEqual(waiting["stage"], "STYLE_SELECTION_REQUIRED")
        self.assertTrue(waiting["rerender_only"])
        self.assertEqual(waiting["resume_stage"], "hyperframes_plan")
        self.assertEqual(waiting["style_history"][0]["style_id"], "dense_ip_talk")

    def test_style_rerender_rejects_malformed_historical_review_without_side_effects(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            jobs = root / "jobs"
            render_dir = jobs / "oneclick-abcdef1234"
            render_dir.mkdir(parents=True)
            with (
                patch("app.one_click_jobs.ONE_CLICK_DIR", root / "one-click"),
                patch("app.one_click_jobs.JOBS_DIR", jobs),
                patch("app.one_click_jobs.build_style_candidates") as build,
                patch("app.one_click_jobs.render_style_storyboards") as render,
                patch("app.one_click_jobs._persist_style_gate_artifacts") as persist,
            ):
                job = prepare_one_click_job("https://v.douyin.com/example/")
                checkpoint = _seed_test_hyperframes_checkpoint(
                    work_dir=root / "one-click" / job["job_id"],
                    render_dir=render_dir,
                    script="冻结稿",
                )
                checkpoint["content_review"]["rewrite"]["primary"][
                    "script"
                ] = "被篡改的历史主稿。"
                (
                    root
                    / "one-click"
                    / job["job_id"]
                    / "content_review.json"
                ).write_text(
                    json.dumps(checkpoint["content_review"], ensure_ascii=False),
                    encoding="utf-8",
                )
                _persist_legacy_completed_job(
                    job["job_id"],
                    render_job_id=render_dir.name,
                    **checkpoint,
                )

                with self.assertRaises(ValueError):
                    prepare_style_rerender(job["job_id"])

            build.assert_not_called()
            render.assert_not_called()
            persist.assert_not_called()
            self.assertFalse(
                (root / "one-click" / job["job_id"] / "style_previews").exists()
            )

    def test_style_rerender_rejects_unbound_raw_video(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            jobs = root / "jobs"
            render_dir = jobs / "oneclick-abcdef1234"
            render_dir.mkdir(parents=True)
            (render_dir / "digital-human-raw.mp4").write_bytes(b"unbound")
            with (
                patch("app.one_click_jobs.ONE_CLICK_DIR", root / "one-click"),
                patch("app.one_click_jobs.JOBS_DIR", jobs),
            ):
                job = prepare_one_click_job("https://v.douyin.com/example/")
                _persist_legacy_completed_job(
                    job["job_id"],
                    render_job_id=render_dir.name,
                    approved_script="冻结稿",
                    copy={"shootable_script": "冻结稿"},
                    content_review={"script_fingerprint": "review"},
                    style_candidates=[{"style_id": "dense_ip_talk"}],
                    style_selection={"style_id": "dense_ip_talk"},
                    aligned_segments=[{"start": 0.0, "end": 2.0, "text": "冻结稿"}],
                )
                with self.assertRaisesRegex(ValueError, "核验|断点|绑定"):
                    prepare_style_rerender(job["job_id"])

    def test_delivery_qa_uses_actual_cinematic_output_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            final_video = root / "final.mp4"
            final_video.write_bytes(b"video")
            (root / "qa_report.json").write_text(
                json.dumps(
                    {
                        "final": {"streams": [{"width": 1080, "height": 1920}]},
                        "checks": {"vertical_1080x1920": True},
                    }
                ),
                encoding="utf-8",
            )
            actual_probe = {
                "streams": [
                    {
                        "codec_type": "video",
                        "codec_name": "h264",
                        "width": 720,
                        "height": 1280,
                    }
                ],
                "format": {"duration": "17.95", "size": "4090465"},
            }

            with patch("app.one_click_jobs.probe_media", return_value=actual_probe):
                report = one_click_jobs._sync_delivery_qa_report(root, final_video)

        self.assertEqual(report["final"], actual_probe)
        self.assertEqual(report["delivery_resolution"], {"width": 720, "height": 1280})
        self.assertTrue(report["checks"]["vertical_9x16"])
        self.assertFalse(report["checks"]["vertical_1080x1920"])

    def test_digital_human_uses_short_primary_not_long_alternate(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            render_dir = root / "render"
            raw_video = render_dir / "digital-human-raw.mp4"
            short = "家长先看真实结果。孩子用Codex完成一个作品。"
            long = "长版只用于人工复核。" * 60

            def render_once(**_kwargs: object) -> dict:
                render_dir.mkdir(parents=True, exist_ok=True)
                raw_video.write_bytes(b"video")
                return {
                    "state": "rendered",
                    "provider": "heygen",
                    "video_id": "video-test-123",
                    "raw_video": str(raw_video),
                }

            with (
                patch(
                    "app.one_click_jobs.digital_human_preflight",
                    return_value={"ready": True},
                ),
                patch(
                    "app.one_click_jobs.persist_digital_human_plan",
                    return_value={},
                ),
                patch(
                    "app.one_click_jobs.render_digital_human",
                    side_effect=render_once,
                ) as render,
                patch(
                    "app.one_click_jobs.transcribe",
                    return_value=[Segment(0, 5, short)],
                ),
                patch(
                    "app.one_click_jobs.verify_spoken_script",
                    return_value={"passed": True, "similarity": 1.0, "coverage": 1.0},
                ),
                patch("app.one_click_jobs.update_one_click_job"),
            ):
                _prepare_digital_human_primary_source(
                    job_id="a" * 12,
                    work_dir=root / "work",
                    render_dir=render_dir,
                    copy_package={
                        "title": "新标题",
                        "short_script": short,
                        "long_script": long,
                        "shootable_script": long,
                    },
                    engine_settings={},
                    workspace={},
                    approved_script=short,
                    approved_script_fingerprint=hashlib.sha256(
                        short.encode("utf-8")
                    ).hexdigest(),
                )

        self.assertEqual(render.call_args.kwargs["script"], short)
        self.assertEqual(render.call_count, 1)

    def test_transcription_error_keeps_real_diagnostic(self) -> None:
        message = _friendly_error(RuntimeError("Whisper 转写失败：模型文件损坏"))

        self.assertIn("完整逐字稿生成失败", message)
        self.assertIn("模型文件损坏", message)

    def test_unscoped_prepare_job_is_persistent_and_waits_for_ip_input(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            with patch("app.one_click_jobs.ONE_CLICK_DIR", Path(temp)):
                job = prepare_legacy_one_click_job("分享 https://v.douyin.com/QRI0yhLDfeg/")
                restored = load_one_click_job(job["job_id"])

        self.assertEqual(restored["state"], "ip_context_input_required")
        self.assertEqual(restored["stage"], "IP_CONTEXT_INPUT_REQUIRED")
        self.assertIsNone(restored.get("content_review"))
        self.assertEqual(restored["url"], "https://v.douyin.com/QRI0yhLDfeg/")
        self.assertEqual(restored["progress"], 1)
        self.assertTrue(restored["digital_human_requested"])
        self.assertEqual(restored["production_mode"], "digital_human_primary")
        self.assertEqual(restored.get("digital_human_mode"), "heygen_api_auto")

    def test_prepare_job_exposes_separate_digital_human_mode_parameter(self) -> None:
        self.assertIn("digital_human_mode", inspect.signature(_prepare_one_click_job).parameters)

    def test_prepare_job_persists_web_manual_mode_without_changing_primary_output(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            with patch("app.one_click_jobs.ONE_CLICK_DIR", Path(temp)):
                job = prepare_one_click_job(
                    "分享 https://v.douyin.com/QRI0yhLDfeg/",
                    digital_human_mode="heygen_web_manual",
                )

        self.assertEqual(job["digital_human_mode"], "heygen_web_manual")
        self.assertEqual(job["production_mode"], "digital_human_primary")

    def test_web_handoff_contains_frozen_reusable_parameters_without_api_call(self) -> None:
        self.assertTrue(hasattr(one_click_jobs, "prepare_heygen_web_handoff"))
        delivery_profile = {
            "speed": 1.12,
            "pitch": 1,
            "emotion": "natural_confident",
            "energy": 4,
            "emphasis_words": ["冻结稿"],
            "pause_plan": ["钩子后停顿0.2秒"],
            "custom_direction": "短句、有重点",
        }
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.render_digital_human"
        ) as api_render:
            render_dir = Path(temp)
            handoff = one_click_jobs.prepare_heygen_web_handoff(
                render_dir=render_dir,
                copy_package={"title": "冻结标题", "shootable_script": "冻结后的唯一口播稿"},
                engine_settings={
                    "heygen": {
                        "avatar_id": "avatar-web-1",
                        "voice_id": "voice-web-1",
                        "resolution": "1080p",
                    }
                },
                approved_script="冻结后的唯一口播稿",
                script_fingerprint=hashlib.sha256(
                    "冻结后的唯一口播稿".encode("utf-8")
                ).hexdigest(),
                delivery_profile=delivery_profile,
            )
            handoff_saved = (render_dir / "heygen_web_handoff.json").is_file()

        api_render.assert_not_called()
        self.assertEqual(handoff["state"], "awaiting_manual")
        self.assertEqual(handoff["title"], "冻结标题")
        self.assertEqual(handoff["approved_script"], "冻结后的唯一口播稿")
        self.assertEqual(handoff["avatar_id"], "avatar-web-1")
        self.assertEqual(handoff["voice_id"], "voice-web-1")
        self.assertEqual(handoff["official_url"], "https://app.heygen.com/")
        self.assertEqual(handoff["delivery_profile"], delivery_profile)
        self.assertEqual(
            handoff["provider_supported_voice_settings"],
            {"speed": 1.12, "pitch": 1},
        )
        self.assertEqual(handoff["provider_applied_voice_settings"], {})
        self.assertEqual(
            handoff["director_only_voice_controls"]["emotion"],
            "natural_confident",
        )
        self.assertIn(
            "emphasis_words",
            handoff["director_only_voice_controls"],
        )
        self.assertTrue(handoff_saved)

    def test_web_import_queues_same_job_at_speech_verification_checkpoint(self) -> None:
        self.assertTrue(hasattr(one_click_jobs, "prepare_heygen_web_import"))
        fixture = _content_gate_fixture("冻结稿")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            jobs = root / "jobs"
            render_dir = jobs / "oneclick-abcdef1234"
            render_dir.mkdir(parents=True)
            with (
                patch("app.one_click_jobs.ONE_CLICK_DIR", root / "one-click"),
                patch("app.one_click_jobs.JOBS_DIR", jobs),
            ):
                job = prepare_one_click_job(
                    "https://v.douyin.com/example/",
                    digital_human_mode="heygen_web_manual",
                )
                one_click_jobs.update_one_click_job(
                    job["job_id"],
                    state="awaiting_manual",
                    stage="heygen_web_manual",
                    render_job_id=render_dir.name,
                    copy=fixture["package"],
                    approved_script=fixture["approved_script"],
                    script_fingerprint=fixture["script_fingerprint"],
                    content_review=fixture["review"],
                    content_confirmed_at="2026-07-23T00:00:00+08:00",
                    content_confirmed_fingerprint=fixture["review"]["script_fingerprint"],
                    manual_handoff={
                        "state": "awaiting_manual",
                        "approved_script": fixture["approved_script"],
                        "script_fingerprint": fixture["script_fingerprint"],
                    },
                )
                queued = one_click_jobs.prepare_heygen_web_import(
                    job["job_id"],
                    "heygen-result.mp4",
                    io.BytesIO(b"heygen-video"),
                )
                imported_bytes = (render_dir / "digital-human-raw.mp4").read_bytes()
                binding_path = render_dir / "digital-human-binding.json"
                binding_exists = binding_path.is_file()
                binding = (
                    json.loads(binding_path.read_text(encoding="utf-8"))
                    if binding_exists
                    else {}
                )

        self.assertEqual(queued["job_id"], job["job_id"])
        self.assertEqual(queued["state"], "queued")
        self.assertEqual(queued["resume_stage"], "verify_speech")
        self.assertEqual(imported_bytes, b"heygen-video")
        self.assertEqual(queued["manual_handoff"]["state"], "imported")
        self.assertTrue(binding_exists)
        self.assertEqual(binding["mode"], "heygen_web_manual")
        self.assertEqual(binding["approved_script_sha256"], queued["script_fingerprint"])
        self.assertEqual(
            binding["raw_file_sha256"], hashlib.sha256(imported_bytes).hexdigest()
        )

    def test_invalid_web_import_does_not_overwrite_existing_video(self) -> None:
        self.assertTrue(hasattr(one_click_jobs, "prepare_heygen_web_import"))
        fixture = _content_gate_fixture("冻结稿")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            jobs = root / "jobs"
            render_dir = jobs / "oneclick-abcdef1234"
            render_dir.mkdir(parents=True)
            raw_video = render_dir / "digital-human-raw.mp4"
            raw_video.write_bytes(b"existing-video")
            with (
                patch("app.one_click_jobs.ONE_CLICK_DIR", root / "one-click"),
                patch("app.one_click_jobs.JOBS_DIR", jobs),
            ):
                job = prepare_one_click_job(
                    "https://v.douyin.com/example/",
                    digital_human_mode="heygen_web_manual",
                )
                one_click_jobs.update_one_click_job(
                    job["job_id"],
                    state="awaiting_manual",
                    render_job_id=render_dir.name,
                    copy=fixture["package"],
                    approved_script=fixture["approved_script"],
                    script_fingerprint=fixture["script_fingerprint"],
                    content_review=fixture["review"],
                    content_confirmed_at="2026-07-23T00:00:00+08:00",
                    content_confirmed_fingerprint=fixture["review"]["script_fingerprint"],
                    manual_handoff={
                        "state": "awaiting_manual",
                        "approved_script": fixture["approved_script"],
                        "script_fingerprint": fixture["script_fingerprint"],
                    },
                )
                with self.assertRaisesRegex(ValueError, "MP4"):
                    one_click_jobs.prepare_heygen_web_import(
                        job["job_id"],
                        "not-a-video.txt",
                        io.BytesIO(b"bad"),
                    )
                with self.assertRaisesRegex(ValueError, "为空"):
                    one_click_jobs.prepare_heygen_web_import(
                        job["job_id"],
                        "empty.mp4",
                        io.BytesIO(b""),
                    )
                preserved_bytes = raw_video.read_bytes()

        self.assertEqual(preserved_bytes, b"existing-video")

    def test_retry_keeps_same_job_and_marks_speech_checkpoint(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            render_dir = root / "jobs" / "oneclick-abcdef1234"
            render_dir.mkdir(parents=True)
            (render_dir / "digital-human-raw.mp4").write_bytes(b"video")
            _write_test_digital_binding(render_dir, "冻结新稿")
            (render_dir / "speech_verification.json").write_text("{}", encoding="utf-8")
            with (
                patch("app.one_click_jobs.ONE_CLICK_DIR", root / "one-click"),
                patch("app.one_click_jobs.JOBS_DIR", root / "jobs"),
            ):
                job = prepare_one_click_job("https://v.douyin.com/example/")
                _write_test_digital_binding(
                    render_dir,
                    "冻结新稿",
                    profile_snapshot_binding=_test_profile_snapshot_binding(job),
                )
                update = {
                    "state": "failed",
                    "render_job_id": "oneclick-abcdef1234",
                    "copy": {"shootable_script": "冻结新稿"},
                }
                from app.one_click_jobs import update_one_click_job

                update_one_click_job(job["job_id"], **update)
                retried = prepare_one_click_retry(job["job_id"])

        self.assertEqual(retried["job_id"], job["job_id"])
        self.assertEqual(retried["state"], "queued")
        self.assertEqual(retried["resume_stage"], "verify_speech")
        self.assertEqual(retried["copy"]["shootable_script"], "冻结新稿")

    def test_checkpoint_prefers_hyperframes_when_verified_audio_exists(self) -> None:
        script = "这是已经冻结的新口播稿。"
        fingerprint = one_click_jobs.hashlib.sha256(script.encode("utf-8")).hexdigest()
        review_fingerprint = "review-fingerprint-123"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            render_dir = root / "jobs" / "oneclick-abcdef1234"
            render_dir.mkdir(parents=True)
            (render_dir / "digital-human-raw.mp4").write_bytes(b"video")
            binding = _write_test_digital_binding(render_dir, script)
            (render_dir / "speech_verification.json").write_text(
                json.dumps(
                    {
                        "passed": True,
                        "script_fingerprint": fingerprint,
                        "provider": "heygen",
                        "digital_human_mode": "heygen_api_auto",
                        "raw_file_sha256": binding["raw_file_sha256"],
                        "raw_file_size": binding["raw_file_size"],
                    }
                ),
                encoding="utf-8",
            )
            work_dir = root / "one-click" / "abcdef123456"
            work_dir.mkdir(parents=True)
            (work_dir / "content_review.json").write_text(
                json.dumps({"script_fingerprint": review_fingerprint}), encoding="utf-8"
            )
            (work_dir / "style_selection.json").write_text(
                json.dumps(
                    {
                        "style_id": "dense_ip_talk",
                        "style_version": "1.0.0",
                        "content_fingerprint": review_fingerprint,
                    }
                ),
                encoding="utf-8",
            )
            with (
                patch("app.one_click_jobs.JOBS_DIR", root / "jobs"),
                patch("app.one_click_jobs.ONE_CLICK_DIR", root / "one-click"),
            ):
                stage = select_safe_resume_stage(
                    {
                        "job_id": "abcdef123456",
                        "render_job_id": render_dir.name,
                        "approved_script": script,
                        "script_fingerprint": fingerprint,
                        "copy": {"shootable_script": script},
                        "aligned_segments": [{"start": 0, "end": 1, "text": script}],
                        "digital_human_mode": "heygen_api_auto",
                        "content_review": {
                            "script_fingerprint": review_fingerprint,
                            "rewrite": {"primary": {"script": script}},
                        },
                        "style_selection": {
                            "style_id": "dense_ip_talk",
                            "style_version": "1.0.0",
                            "content_fingerprint": review_fingerprint,
                        },
                    }
                )

        self.assertEqual(stage, "hyperframes_plan")

    def test_checkpoint_rejects_digital_human_from_another_profile_snapshot(self) -> None:
        script = "这是已经冻结的新口播稿。"
        fingerprint = hashlib.sha256(script.encode("utf-8")).hexdigest()
        review_fingerprint = "review-fingerprint-123"
        expected_profile_snapshot = {
            "ip_id": "ip-current",
            "content_lane_id": "lane-current",
            "profile_version": 2,
            "profile_snapshot_id": "snapshot-current",
            "profile_snapshot_sha256": "sha256:current",
        }
        stale_profile_snapshot = {
            **expected_profile_snapshot,
            "profile_version": 1,
            "profile_snapshot_id": "snapshot-stale",
            "profile_snapshot_sha256": "sha256:stale",
        }
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            render_dir = root / "jobs" / "oneclick-abcdef1234"
            render_dir.mkdir(parents=True)
            (render_dir / "digital-human-raw.mp4").write_bytes(b"video")
            binding = _write_test_digital_binding(render_dir, script)
            binding["profile_snapshot"] = stale_profile_snapshot
            (render_dir / "digital-human-binding.json").write_text(
                json.dumps(binding, ensure_ascii=False), encoding="utf-8"
            )
            (render_dir / "speech_verification.json").write_text(
                json.dumps(
                    {
                        "passed": True,
                        "script_fingerprint": fingerprint,
                        "provider": "heygen",
                        "digital_human_mode": "heygen_api_auto",
                        "raw_file_sha256": binding["raw_file_sha256"],
                        "raw_file_size": binding["raw_file_size"],
                    }
                ),
                encoding="utf-8",
            )
            work_dir = root / "one-click" / "abcdef123456"
            work_dir.mkdir(parents=True)
            (work_dir / "content_review.json").write_text(
                json.dumps({"script_fingerprint": review_fingerprint}),
                encoding="utf-8",
            )
            (work_dir / "style_selection.json").write_text(
                json.dumps(
                    {
                        "style_id": "dense_ip_talk",
                        "style_version": "1.0.0",
                        "content_fingerprint": review_fingerprint,
                        "profile_snapshot": expected_profile_snapshot,
                    }
                ),
                encoding="utf-8",
            )
            with (
                patch("app.one_click_jobs.JOBS_DIR", root / "jobs"),
                patch("app.one_click_jobs.ONE_CLICK_DIR", root / "one-click"),
            ):
                stage = select_safe_resume_stage(
                    {
                        "job_id": "abcdef123456",
                        "render_job_id": render_dir.name,
                        **expected_profile_snapshot,
                        "approved_script": script,
                        "script_fingerprint": fingerprint,
                        "copy": {"shootable_script": script},
                        "aligned_segments": [
                            {"start": 0, "end": 1, "text": script}
                        ],
                        "digital_human_mode": "heygen_api_auto",
                        "content_review": {
                            "script_fingerprint": review_fingerprint,
                            "rewrite": {"primary": {"script": script}},
                        },
                        "style_selection": {
                            "style_id": "dense_ip_talk",
                            "style_version": "1.0.0",
                            "content_fingerprint": review_fingerprint,
                            "profile_snapshot": expected_profile_snapshot,
                        },
                    }
                )

        self.assertNotEqual(stage, "hyperframes_plan")

    def test_checkpoint_rejects_digital_human_without_profile_snapshot_binding(self) -> None:
        script = "这是已经冻结的新口播稿。"
        fingerprint = hashlib.sha256(script.encode("utf-8")).hexdigest()
        profile_snapshot = {
            "ip_id": "ip-current",
            "content_lane_id": "lane-current",
            "profile_version": 2,
            "profile_snapshot_id": "snapshot-current",
            "profile_snapshot_sha256": "sha256:current",
        }
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            render_dir = root / "jobs" / "oneclick-abcdef1234"
            render_dir.mkdir(parents=True)
            (render_dir / "digital-human-raw.mp4").write_bytes(b"video")
            binding = _write_test_digital_binding(render_dir, script)
            (render_dir / "digital-human-binding.json").write_text(
                json.dumps(binding, ensure_ascii=False), encoding="utf-8"
            )
            (render_dir / "speech_verification.json").write_text(
                json.dumps(
                    {
                        "passed": True,
                        "script_fingerprint": fingerprint,
                        "provider": "heygen",
                        "digital_human_mode": "heygen_api_auto",
                        "raw_file_sha256": binding["raw_file_sha256"],
                        "raw_file_size": binding["raw_file_size"],
                    }
                ),
                encoding="utf-8",
            )
            work_dir = root / "one-click" / "abcdef123456"
            work_dir.mkdir(parents=True)
            review_fingerprint = "review-fingerprint-123"
            (work_dir / "content_review.json").write_text(
                json.dumps({"script_fingerprint": review_fingerprint}),
                encoding="utf-8",
            )
            (work_dir / "style_selection.json").write_text(
                json.dumps(
                    {
                        "style_id": "dense_ip_talk",
                        "style_version": "1.0.0",
                        "content_fingerprint": review_fingerprint,
                        "profile_snapshot": profile_snapshot,
                    }
                ),
                encoding="utf-8",
            )
            with (
                patch("app.one_click_jobs.JOBS_DIR", root / "jobs"),
                patch("app.one_click_jobs.ONE_CLICK_DIR", root / "one-click"),
            ):
                stage = select_safe_resume_stage(
                    {
                        "job_id": "abcdef123456",
                        "render_job_id": render_dir.name,
                        **profile_snapshot,
                        "approved_script": script,
                        "script_fingerprint": fingerprint,
                        "copy": {"shootable_script": script},
                        "aligned_segments": [
                            {"start": 0, "end": 1, "text": script}
                        ],
                        "digital_human_mode": "heygen_api_auto",
                        "content_review": {
                            "script_fingerprint": review_fingerprint,
                            "rewrite": {"primary": {"script": script}},
                        },
                        "style_selection": {
                            "style_id": "dense_ip_talk",
                            "style_version": "1.0.0",
                            "content_fingerprint": review_fingerprint,
                            "profile_snapshot": profile_snapshot,
                        },
                    }
                )

        self.assertEqual(stage, "style_confirmed")

    def test_checkpoint_accepts_real_content_review_and_selected_style_fingerprint(self) -> None:
        script = "家长不用先学会所有工具，先看孩子能不能讲清楚。"
        script_sha = hashlib.sha256(script.encode("utf-8")).hexdigest()
        copy_package = {
            "title": "家长先看孩子能不能讲清楚",
            "hook": "先别学完所有工具",
            "short_script": script,
            "shootable_script": script,
            "long_script": "这是人工备选长稿。",
            "visual_cards": [],
        }
        benchmark_analysis = {
            "duration_seconds": 2.0,
            "transcript": {
                "text": "对标原稿",
                "segments": [{"start": 0.0, "end": 2.0, "text": "对标原稿"}],
            },
            "summary": {},
        }
        material_summary = {"talking_head": True}
        review = one_click_jobs.build_content_review(
            copy_package,
            benchmark_analysis,
            material_summary,
            account={"positioning": "AI带娃实操", "audience": "家长"},
        )
        candidates = one_click_jobs.build_style_candidates(
            copy_package, benchmark_analysis, material_summary
        )
        self.assertNotEqual(review["script_fingerprint"], script_sha)

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            jobs = root / "jobs"
            render_dir = jobs / "oneclick-abcdef1234"
            render_dir.mkdir(parents=True)
            raw_video = render_dir / "digital-human-raw.mp4"
            raw_video.write_bytes(b"bound-video")
            raw_sha = hashlib.sha256(raw_video.read_bytes()).hexdigest()
            (render_dir / "digital-human-binding.json").write_text(
                json.dumps(
                    {
                        "provider": "heygen",
                        "mode": "heygen_api_auto",
                        "provider_video_id": "video-123",
                        "provider_task_id": "video-123",
                        "approved_script_sha256": script_sha,
                        "raw_file_path": str(raw_video.resolve()),
                        "raw_file_sha256": raw_sha,
                        "raw_file_size": raw_video.stat().st_size,
                        "evidence": "provider_render_return",
                        "bound_at": "2026-07-23T12:00:00+08:00",
                    }
                ),
                encoding="utf-8",
            )
            (render_dir / "speech_verification.json").write_text(
                json.dumps(
                    {
                        "passed": True,
                        "script_fingerprint": script_sha,
                        "provider": "heygen",
                        "digital_human_mode": "heygen_api_auto",
                        "raw_file_sha256": raw_sha,
                        "raw_file_size": raw_video.stat().st_size,
                    }
                ),
                encoding="utf-8",
            )
            with (
                patch("app.one_click_jobs.ONE_CLICK_DIR", root / "one-click"),
                patch("app.one_click_jobs.JOBS_DIR", jobs),
            ):
                job = prepare_one_click_job("https://v.douyin.com/example/")
                profile_snapshot_binding = _test_profile_snapshot_binding(job)
                digital_binding = json.loads(
                    (render_dir / "digital-human-binding.json").read_text(
                        encoding="utf-8"
                    )
                )
                digital_binding["profile_snapshot"] = profile_snapshot_binding
                (render_dir / "digital-human-binding.json").write_text(
                    json.dumps(digital_binding, ensure_ascii=False),
                    encoding="utf-8",
                )
                speech_verification = json.loads(
                    (render_dir / "speech_verification.json").read_text(
                        encoding="utf-8"
                    )
                )
                speech_verification["profile_snapshot"] = profile_snapshot_binding
                (render_dir / "speech_verification.json").write_text(
                    json.dumps(speech_verification, ensure_ascii=False),
                    encoding="utf-8",
                )
                one_click_jobs.update_one_click_job(
                    job["job_id"],
                    state="awaiting_style_selection",
                    stage="STYLE_SELECTION_REQUIRED",
                    render_job_id=render_dir.name,
                    approved_script=script,
                    script_fingerprint=script_sha,
                    copy=copy_package,
                    content_review=review,
                    content_confirmed_at="2026-07-23T00:00:00+08:00",
                    content_confirmed_fingerprint=review["script_fingerprint"],
                    style_candidates=candidates,
                    aligned_segments=[{"start": 0, "end": 3, "text": script}],
                )
                selected = select_one_click_style(
                    job["job_id"], {"style_id": candidates[0]["style_id"], "parameters": {}}
                )
                stage = select_safe_resume_stage(selected)

        self.assertEqual(stage, "hyperframes_plan")

    def test_checkpoint_uses_verify_speech_before_hyperframes(self) -> None:
        script = "冻结新稿"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            render_dir = root / "jobs" / "oneclick-abcdef1234"
            render_dir.mkdir(parents=True)
            (render_dir / "digital-human-raw.mp4").write_bytes(b"video")
            _write_test_digital_binding(render_dir, script)
            with patch("app.one_click_jobs.JOBS_DIR", root / "jobs"):
                stage = select_safe_resume_stage(
                    {
                        "render_job_id": render_dir.name,
                        "copy": {"shootable_script": script},
                    }
                )

        self.assertEqual(stage, "verify_speech")

    def test_unbound_raw_video_is_blocked_before_retry(self) -> None:
        script = "这是冻结新稿。"
        review_fingerprint = "review-current-123"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            render_dir = root / "jobs" / "oneclick-abcdef1234"
            render_dir.mkdir(parents=True)
            (render_dir / "digital-human-raw.mp4").write_bytes(b"unbound-video")
            with (
                patch("app.one_click_jobs.ONE_CLICK_DIR", root / "one-click"),
                patch("app.one_click_jobs.JOBS_DIR", root / "jobs"),
            ):
                job = prepare_one_click_job("https://v.douyin.com/example/")
                work_dir = root / "one-click" / job["job_id"]
                (work_dir / "content_review.json").write_text(
                    json.dumps({"script_fingerprint": review_fingerprint}),
                    encoding="utf-8",
                )
                (work_dir / "style_selection.json").write_text(
                    json.dumps(
                        {
                            "style_id": "dense_ip_talk",
                            "style_version": "1.0.0",
                            "content_fingerprint": review_fingerprint,
                        }
                    ),
                    encoding="utf-8",
                )
                one_click_jobs.update_one_click_job(
                    job["job_id"],
                    state="failed",
                    stage="digital_human",
                    render_job_id=render_dir.name,
                    approved_script=script,
                    script_fingerprint=hashlib.sha256(script.encode("utf-8")).hexdigest(),
                    copy={"shootable_script": script},
                    content_review={
                        "script_fingerprint": review_fingerprint,
                        "rewrite": {"primary": {"script": script}},
                    },
                    style_selection={
                        "style_id": "dense_ip_talk",
                        "style_version": "1.0.0",
                        "content_fingerprint": review_fingerprint,
                    },
                )
                with self.assertRaisesRegex(ValueError, "绑定|Provider"):
                    prepare_one_click_retry(job["job_id"])

    def test_checkpoint_rejects_stale_speech_or_style_fingerprints(self) -> None:
        script = "这是当前冻结的新口播稿。"
        fingerprint = one_click_jobs.hashlib.sha256(script.encode("utf-8")).hexdigest()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            render_dir = root / "jobs" / "oneclick-abcdef1234"
            render_dir.mkdir(parents=True)
            (render_dir / "digital-human-raw.mp4").write_bytes(b"video")
            _write_test_digital_binding(render_dir, script)
            (render_dir / "speech_verification.json").write_text(
                json.dumps({"passed": True, "script_fingerprint": "stale"}),
                encoding="utf-8",
            )
            (render_dir / "style_selection.json").write_text(
                json.dumps({"content_fingerprint": "stale"}), encoding="utf-8"
            )
            with patch("app.one_click_jobs.JOBS_DIR", root / "jobs"):
                stage = select_safe_resume_stage(
                    {
                        "render_job_id": render_dir.name,
                        "approved_script": script,
                        "script_fingerprint": fingerprint,
                        "copy": {"shootable_script": script},
                        "digital_human_mode": "heygen_api_auto",
                        "aligned_segments": [{"start": 0, "end": 1, "text": script}],
                        "content_review": {"script_fingerprint": fingerprint},
                        "style_selection": {"content_fingerprint": "stale"},
                    }
                )

        self.assertEqual(stage, "verify_speech")

    def test_binding_rejects_raw_path_outside_render_directory(self) -> None:
        script = "冻结稿"
        script_sha = hashlib.sha256(script.encode("utf-8")).hexdigest()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            render_dir = root / "render"
            render_dir.mkdir()
            (render_dir / "digital-human-raw.mp4").write_bytes(b"canonical")
            external = root / "unrelated-history.mp4"
            external.write_bytes(b"unrelated")
            (render_dir / "digital-human-binding.json").write_text(
                json.dumps(
                    {
                        "provider": "heygen",
                        "mode": "heygen_api_auto",
                        "provider_video_id": "video-123",
                        "provider_task_id": "video-123",
                        "approved_script_sha256": script_sha,
                        "raw_file_path": str(external),
                        "raw_file_sha256": hashlib.sha256(external.read_bytes()).hexdigest(),
                        "raw_file_size": external.stat().st_size,
                    }
                ),
                encoding="utf-8",
            )
            binding = one_click_jobs._validated_digital_human_binding(
                render_dir,
                approved_script_sha256=script_sha,
                mode="heygen_api_auto",
            )

        self.assertEqual(binding, {})

    def test_render_dir_rejects_absolute_render_job_id(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            jobs = root / "jobs"
            outside = root / "outside" / "oneclick-abcdef1234"
            outside.mkdir(parents=True)

            with patch("app.one_click_jobs.JOBS_DIR", jobs):
                render_dir = one_click_jobs._render_dir_for(
                    {"render_job_id": str(outside)}
                )

        self.assertIsNone(render_dir)

    def test_render_dir_rejects_traversal_render_job_id(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            jobs = root / "jobs"
            jobs.mkdir()

            with patch("app.one_click_jobs.JOBS_DIR", jobs):
                render_dir = one_click_jobs._render_dir_for(
                    {"render_job_id": "../oneclick-abcdef1234"}
                )

        self.assertIsNone(render_dir)

    def test_render_dir_rejects_symlink_child(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            jobs = root / "jobs"
            outside = root / "outside"
            jobs.mkdir()
            outside.mkdir()
            (jobs / "oneclick-abcdef1234").symlink_to(
                outside, target_is_directory=True
            )

            with patch("app.one_click_jobs.JOBS_DIR", jobs):
                render_dir = one_click_jobs._render_dir_for(
                    {"render_job_id": "oneclick-abcdef1234"}
                )

        self.assertIsNone(render_dir)

    def test_render_dir_preserves_valid_direct_child(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            jobs = Path(temp) / "jobs"
            expected = jobs / "oneclick-abcdef1234"
            expected.mkdir(parents=True)

            with patch("app.one_click_jobs.JOBS_DIR", jobs):
                render_dir = one_click_jobs._render_dir_for(
                    {"render_job_id": "oneclick-abcdef1234"}
                )

        self.assertEqual(render_dir, expected.resolve())

    def test_binding_validation_rejects_canonical_raw_symlink_to_outside(self) -> None:
        script = "这是冻结新稿。"
        script_sha = hashlib.sha256(script.encode("utf-8")).hexdigest()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            render_dir = root / "render"
            render_dir.mkdir()
            outside = root / "historical.mp4"
            outside.write_bytes(b"outside-history")
            raw_video = render_dir / "digital-human-raw.mp4"
            raw_video.symlink_to(outside)
            raw_sha = hashlib.sha256(outside.read_bytes()).hexdigest()
            (render_dir / "digital-human-binding.json").write_text(
                json.dumps(
                    {
                        "provider": "heygen",
                        "mode": "heygen_api_auto",
                        "provider_video_id": "video-123",
                        "provider_task_id": "video-123",
                        "approved_script_sha256": script_sha,
                        "raw_file_path": str(raw_video),
                        "raw_file_sha256": raw_sha,
                        "raw_file_size": outside.stat().st_size,
                        "evidence": "provider_render_return",
                    }
                ),
                encoding="utf-8",
            )

            binding = one_click_jobs._validated_digital_human_binding(
                render_dir,
                approved_script_sha256=script_sha,
                mode="heygen_api_auto",
            )

        self.assertEqual(binding, {})

    def test_binding_writer_rejects_canonical_raw_symlink_to_outside(self) -> None:
        script_sha = hashlib.sha256("冻结稿".encode("utf-8")).hexdigest()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            render_dir = root / "render"
            render_dir.mkdir()
            outside = root / "historical.mp4"
            outside.write_bytes(b"outside-history")
            raw_video = render_dir / "digital-human-raw.mp4"
            raw_video.symlink_to(outside)

            with self.assertRaisesRegex(RuntimeError, "符号链接"):
                one_click_jobs._write_digital_human_binding(
                    render_dir,
                    raw_video=raw_video,
                    approved_script_sha256=script_sha,
                    provider="heygen",
                    mode="heygen_api_auto",
                    provider_video_id="video-123",
                )

    def test_checkpoint_rejects_binding_and_speech_without_raw_hash(self) -> None:
        script = "冻结稿"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            render_dir = root / "jobs" / "oneclick-abcdef1234"
            render_dir.mkdir(parents=True)
            with (
                patch("app.one_click_jobs.ONE_CLICK_DIR", root / "one-click"),
                patch("app.one_click_jobs.JOBS_DIR", root / "jobs"),
            ):
                job = prepare_one_click_job("https://v.douyin.com/example/")
                checkpoint = _seed_test_hyperframes_checkpoint(
                    work_dir=root / "one-click" / job["job_id"],
                    render_dir=render_dir,
                    script=script,
                )
                binding = json.loads(
                    (render_dir / "digital-human-binding.json").read_text(encoding="utf-8")
                )
                binding.pop("raw_file_sha256")
                binding.pop("raw_file_size")
                (render_dir / "digital-human-binding.json").write_text(
                    json.dumps(binding), encoding="utf-8"
                )
                verification = json.loads(
                    (render_dir / "speech_verification.json").read_text(encoding="utf-8")
                )
                verification.pop("raw_file_sha256")
                verification.pop("raw_file_size")
                (render_dir / "speech_verification.json").write_text(
                    json.dumps(verification), encoding="utf-8"
                )
                payload = one_click_jobs.update_one_click_job(
                    job["job_id"], render_job_id=render_dir.name, **checkpoint
                )
                stage = select_safe_resume_stage(payload)

        self.assertNotEqual(stage, "hyperframes_plan")

    def test_binding_validation_is_side_effect_free_for_legacy_speech_proof(self) -> None:
        script = "冻结稿"
        script_sha = hashlib.sha256(script.encode("utf-8")).hexdigest()
        with tempfile.TemporaryDirectory() as temp:
            render_dir = Path(temp) / "render"
            render_dir.mkdir()
            raw_video = render_dir / "digital-human-raw.mp4"
            raw_video.write_bytes(b"legacy-proven-video")
            (render_dir / "speech_verification.json").write_text(
                json.dumps(
                    {
                        "passed": True,
                        "script_fingerprint": script_sha,
                        "provider": "heygen",
                        "digital_human_mode": "heygen_api_auto",
                        "provider_video_id": "video-legacy",
                        "provider_task_id": "video-legacy",
                        "raw_file_sha256": hashlib.sha256(raw_video.read_bytes()).hexdigest(),
                        "raw_file_size": raw_video.stat().st_size,
                    }
                ),
                encoding="utf-8",
            )
            binding = one_click_jobs._validated_digital_human_binding(
                render_dir,
                approved_script_sha256=script_sha,
                mode="heygen_api_auto",
            )
            binding_file_created = (render_dir / "digital-human-binding.json").exists()

        self.assertEqual(binding, {})
        self.assertFalse(binding_file_created)

    def test_diagnosis_appends_history_without_overwriting_original_error(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with patch("app.one_click_jobs.ONE_CLICK_DIR", root / "one-click"):
                job = prepare_one_click_job("https://v.douyin.com/example/")
                one_click_jobs.update_one_click_job(
                    job["job_id"],
                    state="running",
                    stage="transcribe_benchmark",
                    active_attempt_token="attempt-one",
                )
                first = record_failure_diagnosis(
                    job["job_id"],
                    RuntimeError("unexpected EOF"),
                    expected_attempt_token="attempt-one",
                    expected_recovery_generation=0,
                )
                one_click_jobs.update_one_click_job(
                    job["job_id"],
                    state="running",
                    stage="transcribe_benchmark",
                    active_attempt_token="attempt-two",
                )
                second = record_failure_diagnosis(
                    job["job_id"],
                    RuntimeError("timeout"),
                    expected_attempt_token="attempt-two",
                    expected_recovery_generation=int(
                        first.get("recovery_generation") or 0
                    ),
                )

        self.assertEqual(len(second["recovery_history"]), 2)
        self.assertEqual(
            second["recovery_history"][0]["technical_detail"], "unexpected EOF"
        )
        self.assertEqual(second["original_error"], "unexpected EOF")
        self.assertEqual(first["failure_summary"]["failed_stage"], "transcribe_benchmark")

    def test_speech_runtime_diagnosis_resumes_bound_raw_without_provider_render(self) -> None:
        script = "这是已经冻结的数字人口播稿。"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            jobs = root / "jobs"
            render_dir = jobs / "oneclick-abcdef1234"
            render_dir.mkdir(parents=True)
            raw_video = render_dir / "digital-human-raw.mp4"
            raw_video.write_bytes(b"bound-digital-human")
            _write_test_digital_binding(render_dir, script)
            with (
                patch("app.one_click_jobs.ONE_CLICK_DIR", root / "one-click"),
                patch("app.one_click_jobs.JOBS_DIR", jobs),
            ):
                job = prepare_one_click_job("https://v.douyin.com/example/")
                profile_snapshot_binding = _test_profile_snapshot_binding(job)
                _write_test_digital_binding(
                    render_dir,
                    script,
                    profile_snapshot_binding=profile_snapshot_binding,
                )
                one_click_jobs.update_one_click_job(
                    job["job_id"],
                    state="running",
                    stage="verify_speech",
                    active_attempt_token="speech-attempt",
                    render_job_id=render_dir.name,
                    approved_script=script,
                    script_fingerprint=hashlib.sha256(script.encode("utf-8")).hexdigest(),
                    copy={"title": "冻结标题", "short_script": script, "shootable_script": script},
                    digital_human_mode="heygen_api_auto",
                )
                diagnosed = record_failure_diagnosis(
                    job["job_id"],
                    RuntimeError("Whisper subprocess exited unexpectedly"),
                    expected_attempt_token="speech-attempt",
                    expected_recovery_generation=0,
                )
                resumed = prepare_automatic_recovery(
                    job["job_id"],
                    expected_generation=int(diagnosed["recovery_generation"]),
                    expected_attempts=int(diagnosed["auto_recovery_attempts"]),
                    expected_recovery_token=str(diagnosed["recovery_attempt_token"]),
                )
                with (
                    patch("app.one_click_jobs.render_digital_human") as render_provider,
                    patch("app.one_click_jobs.transcribe", return_value=[Segment(0, 2, script)]),
                    patch("app.one_click_jobs.update_one_click_job"),
                ):
                    source = _prepare_digital_human_primary_source(
                        job_id=job["job_id"],
                        work_dir=root / "one-click" / job["job_id"],
                        render_dir=render_dir,
                        copy_package={"title": "冻结标题", "short_script": script},
                        engine_settings={},
                        workspace={},
                        approved_script=script,
                        approved_script_fingerprint=hashlib.sha256(
                            script.encode("utf-8")
                        ).hexdigest(),
                        profile_snapshot_binding=profile_snapshot_binding,
                    )

        self.assertEqual(diagnosed["state"], "auto_repair_waiting")
        self.assertEqual(
            diagnosed["failure_summary"]["matched_solution"]["id"],
            "resume_speech_verification",
        )
        self.assertEqual(resumed["resume_stage"], "verify_speech")
        render_provider.assert_not_called()
        self.assertEqual(source["source_path"], raw_video.resolve())

    def test_manual_retry_eligibility_is_fail_closed_and_matches_retry_enforcement(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            jobs = root / "jobs"
            render_dir = jobs / "oneclick-abcdef1234"
            render_dir.mkdir(parents=True)
            (render_dir / "digital-human-raw.mp4").write_bytes(b"unbound-raw")
            with (
                patch("app.one_click_jobs.ONE_CLICK_DIR", root / "one-click"),
                patch("app.one_click_jobs.JOBS_DIR", jobs),
            ):
                safe_local = prepare_one_click_job("https://v.douyin.com/example/")
                one_click_jobs.update_one_click_job(
                    safe_local["job_id"],
                    state="failed_needs_action",
                    stage="import",
                    failure_summary={"category": "transient_network", "recoverable": True},
                )
                credit = prepare_one_click_job("https://v.douyin.com/example/")
                one_click_jobs.update_one_click_job(
                    credit["job_id"],
                    state="failed_needs_action",
                    stage="digital_human",
                    failure_summary={"category": "provider_credit", "recoverable": False},
                )
                unknown = prepare_one_click_job("https://v.douyin.com/example/")
                one_click_jobs.update_one_click_job(
                    unknown["job_id"],
                    state="failed_needs_action",
                    stage="digital_human",
                    failure_summary={"category": "provider_unknown_submission", "recoverable": False},
                )
                mismatch = prepare_one_click_job("https://v.douyin.com/example/")
                one_click_jobs.update_one_click_job(
                    mismatch["job_id"],
                    state="failed_needs_action",
                    stage="verify_speech",
                    failure_summary={"category": "content_mismatch", "recoverable": False},
                )
                unbound = prepare_one_click_job("https://v.douyin.com/example/")
                one_click_jobs.update_one_click_job(
                    unbound["job_id"],
                    state="failed_needs_action",
                    stage="verify_speech",
                    render_job_id=render_dir.name,
                    approved_script="冻结稿",
                    script_fingerprint=hashlib.sha256("冻结稿".encode("utf-8")).hexdigest(),
                    copy={"shootable_script": "冻结稿"},
                    failure_summary={"category": "local_runtime", "recoverable": True},
                )

                safe_payload = load_one_click_job(safe_local["job_id"], include_render=False)
                credit_payload = load_one_click_job(credit["job_id"], include_render=False)
                unknown_payload = load_one_click_job(unknown["job_id"], include_render=False)
                mismatch_payload = load_one_click_job(mismatch["job_id"], include_render=False)
                unbound_payload = load_one_click_job(unbound["job_id"], include_render=False)
                retried = prepare_one_click_retry(safe_local["job_id"])

                self.assertTrue(safe_payload["failure_summary"]["manual_retry_allowed"])
                self.assertTrue(credit_payload["failure_summary"]["manual_retry_allowed"])
                self.assertFalse(unknown_payload["failure_summary"]["manual_retry_allowed"])
                self.assertFalse(mismatch_payload["failure_summary"]["manual_retry_allowed"])
                self.assertFalse(unbound_payload["failure_summary"]["manual_retry_allowed"])
                self.assertEqual(retried["state"], "queued")
                with self.assertRaisesRegex(ValueError, "Provider"):
                    prepare_one_click_retry(unknown["job_id"])
                with self.assertRaisesRegex(ValueError, "冻结稿|语音"):
                    prepare_one_click_retry(mismatch["job_id"])
                with self.assertRaisesRegex(ValueError, "绑定|Provider"):
                    prepare_one_click_retry(unbound["job_id"])

    def test_terminal_diagnosis_persists_manual_retry_eligibility(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with patch("app.one_click_jobs.ONE_CLICK_DIR", root / "one-click"):
                job = prepare_one_click_job("https://v.douyin.com/example/")
                one_click_jobs.update_one_click_job(
                    job["job_id"],
                    state="running",
                    stage="digital_human",
                    active_attempt_token="credit-attempt",
                )
                diagnosed = record_failure_diagnosis(
                    job["job_id"],
                    RuntimeError("HeyGen insufficient_credit"),
                    expected_attempt_token="credit-attempt",
                    expected_recovery_generation=0,
                )
                persisted = json.loads(
                    (root / "one-click" / job["job_id"] / "status.json").read_text(
                        encoding="utf-8"
                    )
                )

        self.assertEqual(diagnosed["state"], "failed_needs_action")
        self.assertTrue(diagnosed["failure_summary"]["manual_retry_allowed"])
        self.assertTrue(persisted["failure_summary"]["manual_retry_allowed"])

    def test_automatic_recovery_rejects_human_gates_and_unknown_provider_submission(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with patch("app.one_click_jobs.ONE_CLICK_DIR", root / "one-click"):
                style_job = prepare_one_click_job("https://v.douyin.com/example/")
                one_click_jobs.update_one_click_job(
                    style_job["job_id"],
                    state="awaiting_style_selection",
                    stage="STYLE_SELECTION_REQUIRED",
                )
                with self.assertRaisesRegex(ValueError, "风格"):
                    prepare_one_click_retry(style_job["job_id"])

                provider_job = prepare_one_click_job("https://v.douyin.com/example/")
                one_click_jobs.update_one_click_job(
                    provider_job["job_id"],
                    state="failed_needs_action",
                    stage="digital_human",
                    failure_summary={
                        "category": "provider_unknown_submission",
                        "recoverable": False,
                    },
                )
                with self.assertRaisesRegex(ValueError, "Provider"):
                    prepare_one_click_retry(provider_job["job_id"])
                with self.assertRaisesRegex(ValueError, "自动"):
                    prepare_automatic_recovery(provider_job["job_id"])

    def test_automatic_recovery_blocks_missing_declared_hyperframes_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with patch("app.one_click_jobs.ONE_CLICK_DIR", root / "one-click"):
                job = prepare_one_click_job("https://v.douyin.com/example/")
                one_click_jobs.update_one_click_job(
                    job["job_id"],
                    state="auto_repair_waiting",
                    stage="hyperframes_plan",
                    failure_summary={
                        "category": "local_runtime",
                        "recoverable": True,
                        "matched_solution": {
                            "id": "resume_hyperframes_render",
                            "resume_stage": "hyperframes_plan",
                            "validation_id": "validate_hyperframes_resume_inputs",
                            "required_artifacts": [
                                "digital-human-raw.mp4",
                                "speech_verification.json",
                                "approved_script_fingerprint",
                                "style_selection.json",
                            ],
                        },
                    },
                )
                with self.assertRaisesRegex(ValueError, "产物"):
                    prepare_automatic_recovery(job["job_id"])
                blocked = load_one_click_job(job["job_id"], include_render=False)

        self.assertEqual(blocked["state"], "failed_needs_action")
        self.assertEqual(blocked["recovery_history"][-1]["event"], "automatic_recovery_blocked")

    def test_recovery_artifact_validation_requires_real_import_and_benchmark_paths(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            import_solution = {
                "validation_id": "validate_import_resume_inputs",
                "required_artifacts": ["import_staging"],
            }
            benchmark_solution = {
                "validation_id": "validate_local_analysis_resume_inputs",
                "required_artifacts": ["benchmark_source"],
            }
            with (
                patch(
                    "app.one_click_jobs.load_import_job",
                    return_value={"job_id": "abcdef123456", "state": "failed", "asset": None},
                ),
                patch(
                    "app.one_click_jobs.import_job_dir",
                    return_value=root / "import-job",
                    create=True,
                ),
            ):
                missing_import = one_click_jobs._validate_recovery_solution(
                    {"import_job_id": "abcdef123456"}, import_solution
                )
            missing_benchmark = one_click_jobs._validate_recovery_solution(
                {"benchmark": {"path": str(root / "missing.mp4")}}, benchmark_solution
            )

            staging = root / "import-job" / "staging"
            staging.mkdir(parents=True)
            (staging / "partial.mp4.part").write_bytes(b"partial")
            source = root / "benchmark.mp4"
            source.write_bytes(b"benchmark")
            source_sha = hashlib.sha256(source.read_bytes()).hexdigest()
            with (
                patch(
                    "app.one_click_jobs.load_import_job",
                    return_value={"job_id": "abcdef123456", "state": "failed", "asset": None},
                ),
                patch(
                    "app.one_click_jobs.import_job_dir",
                    return_value=root / "import-job",
                    create=True,
                ),
            ):
                valid_import = one_click_jobs._validate_recovery_solution(
                    {"import_job_id": "abcdef123456"}, import_solution
                )
            valid_benchmark = one_click_jobs._validate_recovery_solution(
                {"benchmark": {"path": str(source), "sha256": source_sha}},
                benchmark_solution,
            )

        self.assertFalse(missing_import["passed"])
        self.assertFalse(missing_benchmark["passed"])
        self.assertTrue(valid_import["passed"])
        self.assertTrue(valid_benchmark["passed"])

    def test_benchmark_validation_rejects_replaced_file_even_with_legacy_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "benchmark.mp4"
            source.write_bytes(b"original-benchmark")
            artifact = {
                "path": str(source),
                "size": source.stat().st_size,
                "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            }
            source.write_bytes(b"replacement-at-same-path")
            valid = one_click_jobs._validate_benchmark_source(
                {
                    "benchmark_artifact": artifact,
                    "benchmark": {"path": str(source), "title": "legacy metadata"},
                }
            )

        self.assertFalse(valid)

    def test_failed_benchmark_transcription_preserves_hash_backed_artifact(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            benchmark_path = root / "benchmark.mp4"
            benchmark_path.write_bytes(b"temporary-benchmark")
            with (
                patch("app.one_click_jobs.ONE_CLICK_DIR", root / "one-click"),
                patch(
                    "app.one_click_jobs.prepare_import_job",
                    return_value=(
                        {
                            "job_id": "abcdef123456",
                            "state": "succeeded",
                            "asset": {
                                "asset_id": "benchmark",
                                "path": str(benchmark_path),
                                "title": "临时对标",
                            },
                        },
                        False,
                    ),
                ),
                patch(
                    "app.one_click_jobs._transcribe_benchmark",
                    side_effect=RuntimeError("transcription interrupted"),
                ),
            ):
                job = prepare_one_click_job("https://v.douyin.com/example/")
                with self.assertRaisesRegex(RuntimeError, "transcription interrupted"):
                    one_click_jobs._prepare_frozen_copy(
                        job["job_id"], root / "one-click" / job["job_id"], job
                    )
                restored = load_one_click_job(job["job_id"], include_render=False)
                artifact = dict(restored.get("benchmark_artifact") or {})
                source_still_exists = benchmark_path.is_file()

        self.assertTrue(source_still_exists)
        self.assertEqual(artifact["path"], str(benchmark_path))
        self.assertGreater(artifact["size"], 0)
        self.assertEqual(
            artifact["sha256"], hashlib.sha256(b"temporary-benchmark").hexdigest()
        )

    def test_local_analysis_retry_reuses_proven_benchmark_then_cleans_after_freeze(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            benchmark_path = root / "benchmark.mp4"
            benchmark_path.write_bytes(b"temporary-benchmark")
            artifact = {
                "path": str(benchmark_path),
                "size": benchmark_path.stat().st_size,
                "sha256": hashlib.sha256(benchmark_path.read_bytes()).hexdigest(),
            }
            package = {
                "title": "冻结标题",
                "short_script": "冻结稿",
                "shootable_script": "冻结稿",
            }
            with (
                patch("app.one_click_jobs.ONE_CLICK_DIR", root / "one-click"),
                patch(
                    "app.one_click_jobs.prepare_import_job",
                    return_value=(
                        {
                            "job_id": "abcdef123456",
                            "state": "succeeded",
                            "asset": {
                                "asset_id": "benchmark",
                                "path": str(benchmark_path),
                                "title": "临时对标",
                            },
                        },
                        False,
                    ),
                ) as prepare_import,
                patch(
                    "app.one_click_jobs._transcribe_benchmark",
                    return_value=[Segment(0, 2, "完整对标稿")],
                ),
                patch(
                    "app.one_click_jobs.analyze_benchmark_video",
                    return_value={"summary": {}, "timeline": []},
                ),
                patch("app.one_click_jobs.load_state", return_value={"account": {}, "assets": []}),
                patch(
                    "app.one_click_jobs.load_brand_profile",
                    return_value={"education": {"tags": []}, "guardrails": []},
                ),
                patch("app.one_click_jobs.generate_content_package", return_value=package),
                patch("app.one_click_jobs.automate_content_package", return_value=package),
            ):
                job = prepare_one_click_job("https://v.douyin.com/example/")
                previous = one_click_jobs.update_one_click_job(
                    job["job_id"],
                    state="queued",
                    resume_stage="transcribe_benchmark",
                    benchmark_artifact=artifact,
                    benchmark={"asset_id": "benchmark", "title": "临时对标"},
                )
                result = one_click_jobs._prepare_frozen_copy(
                    job["job_id"], root / "one-click" / job["job_id"], previous
                )
                source_removed_after_success = not benchmark_path.exists()

        prepare_import.assert_not_called()
        self.assertEqual(result[0]["shootable_script"], "冻结稿")
        self.assertTrue(source_removed_after_success)

    def test_manual_retry_accepts_failed_needs_action_after_safe_checkpoint_validation(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            render_dir = root / "jobs" / "oneclick-abcdef1234"
            render_dir.mkdir(parents=True)
            (render_dir / "digital-human-raw.mp4").write_bytes(b"video")
            _write_test_digital_binding(render_dir, "冻结新稿")
            with (
                patch("app.one_click_jobs.ONE_CLICK_DIR", root / "one-click"),
                patch("app.one_click_jobs.JOBS_DIR", root / "jobs"),
            ):
                job = prepare_one_click_job("https://v.douyin.com/example/")
                _write_test_digital_binding(
                    render_dir,
                    "冻结新稿",
                    profile_snapshot_binding=_test_profile_snapshot_binding(job),
                )
                one_click_jobs.update_one_click_job(
                    job["job_id"],
                    state="failed_needs_action",
                    stage="verify_speech",
                    render_job_id=render_dir.name,
                    copy={"shootable_script": "冻结新稿"},
                )
                retried = prepare_one_click_retry(job["job_id"])

        self.assertEqual(retried["state"], "queued")
        self.assertEqual(retried["resume_stage"], "verify_speech")

    def test_api_balance_error_suggests_separate_web_subscription_mode(self) -> None:
        message = _friendly_error(
            RuntimeError("HeyGen render failed: insufficient credits; remaining_balance=0")
        )

        self.assertIn("HeyGen API 余额不足", message)
        self.assertIn("网页半自动", message)

    def test_primary_source_uses_frozen_script_and_downloaded_digital_video(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            render_dir = root / "render"
            raw_video = render_dir / "digital-human-raw.mp4"
            expected_script = "新文案第一句。新文案第二句。"
            settings = {
                "digital_human_enabled": True,
                "digital_human_provider": "heygen",
                "heygen": {"avatar_id": "avatar", "voice_id": "voice"},
            }
            delivery_profile = {
                "speed": 1.12,
                "pitch": 1,
                "emotion": "natural_confident",
            }

            def render_once(**_kwargs: object) -> dict:
                render_dir.mkdir(parents=True, exist_ok=True)
                raw_video.write_bytes(b"video")
                return {
                    "state": "rendered",
                    "provider": "heygen",
                    "video_id": "video-test-123",
                    "raw_video": str(raw_video),
                    "provider_applied_voice_settings": {"speed": 1.12, "pitch": 1},
                }

            with (
                patch(
                    "app.one_click_jobs.digital_human_preflight",
                    return_value={"ready": True, "voice_id_configured": True},
                ),
                patch(
                    "app.one_click_jobs.persist_digital_human_plan",
                    return_value={"state": "ready_to_render"},
                ),
                patch(
                    "app.one_click_jobs.render_digital_human",
                    side_effect=render_once,
                ) as render,
                patch(
                    "app.one_click_jobs.transcribe",
                    return_value=[Segment(0, 2, "新文案第一句"), Segment(2, 4, "新文案第二句")],
                ) as transcribe_mock,
                patch("app.one_click_jobs.update_one_click_job") as update_job,
            ):
                result = _prepare_digital_human_primary_source(
                    job_id="abcdef123456",
                    work_dir=root / "work",
                    render_dir=render_dir,
                    copy_package={"title": "新标题", "shootable_script": expected_script},
                    engine_settings=settings,
                    workspace={"account": {}, "assets": []},
                    approved_script=expected_script,
                    approved_script_fingerprint=hashlib.sha256(
                        expected_script.encode("utf-8")
                    ).hexdigest(),
                    delivery_profile=delivery_profile,
                )
                binding_path = root / "render" / "digital-human-binding.json"
                binding_exists = binding_path.is_file()
                binding = (
                    json.loads(binding_path.read_text(encoding="utf-8"))
                    if binding_exists
                    else {}
                )
                raw_video_size = raw_video.stat().st_size

        self.assertEqual(result["source_path"], raw_video)
        self.assertTrue(result["speech_verification"]["passed"])
        self.assertEqual(result["segments"][0].text, "新文案第一句")
        self.assertEqual(render.call_args.kwargs["script"], expected_script)
        self.assertEqual(
            render.call_args.kwargs["delivery_profile"],
            delivery_profile,
        )
        self.assertEqual(transcribe_mock.call_args.kwargs["model"], "base")
        self.assertTrue(binding_exists)
        self.assertEqual(binding["provider"], "heygen")
        self.assertEqual(binding["approved_script_sha256"], result["script_fingerprint"])
        self.assertEqual(binding["raw_file_size"], raw_video_size)
        self.assertEqual(
            binding["provider_applied_voice_settings"],
            {"speed": 1.12, "pitch": 1},
        )
        self.assertTrue(
            any(
                call.kwargs.get("provider_applied_voice_settings")
                == {"speed": 1.12, "pitch": 1}
                for call in update_job.call_args_list
            )
        )

    def test_speech_rate_deviation_requires_manual_review_without_asr_block(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            render_dir = root / "render"
            raw_video = render_dir / "digital-human-raw.mp4"
            script = "一二三四五六七八九十"

            def render_once(**_kwargs: object) -> dict:
                render_dir.mkdir(parents=True, exist_ok=True)
                raw_video.write_bytes(b"video")
                return {
                    "state": "rendered",
                    "provider": "heygen",
                    "video_id": "video-test-123",
                    "raw_video": str(raw_video),
                    "provider_applied_voice_settings": {"speed": 1.0, "pitch": 0},
                }

            with (
                patch(
                    "app.one_click_jobs.digital_human_preflight",
                    return_value={"ready": True, "voice_id_configured": True},
                ),
                patch(
                    "app.one_click_jobs.persist_digital_human_plan",
                    return_value={"state": "ready_to_render"},
                ),
                patch(
                    "app.one_click_jobs.render_digital_human",
                    side_effect=render_once,
                ),
                patch(
                    "app.one_click_jobs.transcribe",
                    return_value=[
                        Segment(0, 4, "一二三四五"),
                        Segment(6, 10, "六七八九十"),
                    ],
                ),
                patch("app.one_click_jobs.update_one_click_job") as update_job,
            ):
                result = _prepare_digital_human_primary_source(
                    job_id="abcdef123456",
                    work_dir=root / "work",
                    render_dir=render_dir,
                    copy_package={"title": "慢速口播", "shootable_script": script},
                    engine_settings={
                        "digital_human_enabled": True,
                        "digital_human_provider": "heygen",
                        "heygen": {"avatar_id": "avatar", "voice_id": "voice"},
                    },
                    workspace={"account": {}, "assets": []},
                    approved_script=script,
                    approved_script_fingerprint=hashlib.sha256(
                        script.encode("utf-8")
                    ).hexdigest(),
                    delivery_profile={"speed": 1.0, "pitch": 0},
                )

        verification = result["speech_verification"]
        self.assertTrue(verification["passed"])
        self.assertTrue(verification["transcript_match"])
        self.assertEqual(verification["target_speed"], 1.0)
        self.assertEqual(verification["characters_per_minute"], 60.0)
        self.assertGreater(verification["speed_deviation_ratio"], 0.25)
        self.assertEqual(verification["status"], "needs_manual_review")
        self.assertTrue(verification["needs_manual_review"])
        self.assertEqual(
            result["digital_human"]["state"], "needs_manual_review"
        )
        self.assertEqual(
            verification["long_silence_diagnostics"]["intervals"],
            [{"start": 4.0, "end": 6.0, "duration": 2.0}],
        )
        self.assertTrue(
            any(
                call.kwargs.get("state") == "needs_manual_review"
                for call in update_job.call_args_list
            )
        )

    def test_speech_rate_uses_mixed_chinese_english_equivalent_units(self) -> None:
        diagnostics = _speech_delivery_diagnostics(
            [Segment(0, 60, "中文， A1！ 文字")],
            "中文， A1！ 文字",
            target_speed=1.0,
        )

        self.assertEqual(diagnostics["characters_per_minute"], 5.6)
        self.assertEqual(diagnostics["mixed_language_model"], "cjk_plus_latin_word_equivalent")

    def test_planned_pause_is_distinguished_from_unexpected_long_pause(self) -> None:
        diagnostics = _speech_delivery_diagnostics(
            [
                Segment(0, 1, "重点"),
                Segment(1.7, 2.7, "内容"),
                Segment(4.1, 5.1, "结尾"),
            ],
            "重点内容结尾",
            target_speed=1.0,
            emphasis_words=["重点", "AI"],
            pause_plan=["钩子后停顿0.7秒"],
        )

        silence = diagnostics["long_silence_diagnostics"]
        self.assertEqual(silence["planned_count"], 1)
        self.assertEqual(silence["unexpected_count"], 1)
        self.assertEqual(silence["unexpected_intervals"][0]["duration"], 1.4)
        self.assertEqual(diagnostics["emphasis_diagnostics"]["missing"], ["AI"])

    def test_speech_anomalies_trigger_manual_review_reasons(self) -> None:
        diagnostics = _speech_delivery_diagnostics(
            [Segment(0, 1, "开头"), Segment(2.4, 3.4, "结尾")],
            "开头结尾",
            target_speed=1.0,
            emphasis_words=["关键结果"],
            loudness_diagnostics={
                "available": True,
                "status": "too_quiet",
                "mean_volume_db": -31.0,
                "max_volume_db": -8.0,
                "needs_manual_review": True,
            },
        )
        diagnostics["transcript_match"] = True

        reasons = _speech_manual_review_reasons(diagnostics)

        self.assertTrue(any("停顿" in reason for reason in reasons))
        self.assertTrue(any("强调词" in reason for reason in reasons))
        self.assertTrue(any("响度" in reason for reason in reasons))

    def test_loudness_diagnostics_flags_too_quiet_audio(self) -> None:
        with patch(
            "app.one_click_jobs.run",
            return_value=Mock(
                stderr=(
                    "[Parsed_volumedetect] mean_volume: -31.0 dB\n"
                    "[Parsed_volumedetect] max_volume: -8.0 dB\n"
                )
            ),
        ):
            diagnostics = _audio_loudness_diagnostics(Path("/tmp/test.mp4"))

        self.assertTrue(diagnostics["available"])
        self.assertEqual(diagnostics["status"], "too_quiet")
        self.assertTrue(diagnostics["needs_manual_review"])

    def test_matching_transcript_without_duration_requires_manual_review(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            render_dir = root / "render"
            raw_video = render_dir / "digital-human-raw.mp4"
            script = "冻结稿"

            def render_once(**_kwargs: object) -> dict:
                render_dir.mkdir(parents=True, exist_ok=True)
                raw_video.write_bytes(b"video")
                return {
                    "state": "rendered",
                    "provider": "heygen",
                    "video_id": "video-test-123",
                    "raw_video": str(raw_video),
                    "provider_applied_voice_settings": {"speed": 1.0, "pitch": 0},
                }

            with (
                patch(
                    "app.one_click_jobs.digital_human_preflight",
                    return_value={"ready": True, "voice_id_configured": True},
                ),
                patch(
                    "app.one_click_jobs.persist_digital_human_plan",
                    return_value={"state": "ready_to_render"},
                ),
                patch(
                    "app.one_click_jobs.render_digital_human",
                    side_effect=render_once,
                ),
                patch(
                    "app.one_click_jobs.transcribe",
                    return_value=[Segment(0, 0, script)],
                ),
                patch("app.one_click_jobs.update_one_click_job") as update_job,
            ):
                result = _prepare_digital_human_primary_source(
                    job_id="abcdef123456",
                    work_dir=root / "work",
                    render_dir=render_dir,
                    copy_package={"title": "零时长口播"},
                    engine_settings={
                        "digital_human_enabled": True,
                        "digital_human_provider": "heygen",
                        "heygen": {"avatar_id": "avatar", "voice_id": "voice"},
                    },
                    workspace={"account": {}, "assets": []},
                    approved_script=script,
                    approved_script_fingerprint=hashlib.sha256(
                        script.encode("utf-8")
                    ).hexdigest(),
                    delivery_profile={"speed": 1.0, "pitch": 0},
                )

        verification = result["speech_verification"]
        self.assertTrue(verification["transcript_match"])
        self.assertEqual(verification["duration_seconds"], 0.0)
        self.assertEqual(verification["status"], "needs_manual_review")
        self.assertTrue(verification["needs_manual_review"])
        self.assertTrue(
            any(
                call.kwargs.get("state") == "needs_manual_review"
                for call in update_job.call_args_list
            )
        )

    def test_web_imported_primary_source_never_calls_api_preflight_or_render(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            render_dir = root / "render"
            render_dir.mkdir()
            raw_video = render_dir / "digital-human-raw.mp4"
            raw_video.write_bytes(b"web-video")
            script = "这是网页订阅额度生成并下载的冻结新稿口播。"
            (render_dir / "heygen_web_handoff.json").write_text(
                json.dumps(
                    {
                        "state": "imported",
                        "provider": "heygen_web",
                        "approved_script": script,
                        "script_fingerprint": hashlib.sha256(
                            script.encode("utf-8")
                        ).hexdigest(),
                        "avatar_id": "avatar-web",
                        "voice_id": "voice-web",
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            _write_test_digital_binding(
                render_dir,
                script,
                mode="heygen_web_manual",
                provider="heygen_web",
            )
            with (
                patch("app.one_click_jobs.digital_human_preflight") as preflight,
                patch("app.one_click_jobs.persist_digital_human_plan") as persist_plan,
                patch("app.one_click_jobs.render_digital_human") as api_render,
                patch(
                    "app.one_click_jobs.transcribe",
                    return_value=[Segment(0, 4, script)],
                ),
                patch("app.one_click_jobs.update_one_click_job"),
            ):
                result = _prepare_digital_human_primary_source(
                    job_id="abcdef123456",
                    work_dir=root / "work",
                    render_dir=render_dir,
                    copy_package={"title": "网页成片", "shootable_script": script},
                    engine_settings={"heygen": {}},
                    workspace={},
                    approved_script=script,
                    approved_script_fingerprint=hashlib.sha256(
                        script.encode("utf-8")
                    ).hexdigest(),
                    digital_human_mode="heygen_web_manual",
                )

        preflight.assert_not_called()
        persist_plan.assert_not_called()
        api_render.assert_not_called()
        self.assertEqual(result["source_path"], raw_video.resolve())
        self.assertEqual(result["digital_human"]["provider"], "heygen_web")
        self.assertTrue(result["speech_verification"]["passed"])

    def test_primary_source_reuses_matching_rendered_video_on_retry(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            render_dir = root / "render"
            render_dir.mkdir()
            raw_video = render_dir / "digital-human-raw.mp4"
            raw_video.write_bytes(b"existing-video")
            script = "这是已经冻结且生成过数字人的新文案。"
            _write_test_digital_binding(render_dir, script)
            with (
                patch(
                    "app.one_click_jobs.digital_human_preflight",
                    return_value={"ready": True, "voice_id_configured": True},
                ),
                patch(
                    "app.one_click_jobs.persist_digital_human_plan",
                    return_value={"state": "ready_to_render"},
                ),
                patch(
                    "app.one_click_jobs.render_digital_human",
                    return_value={
                        "state": "rendered",
                        "provider": "heygen",
                        "video_id": "duplicate-paid-call",
                        "raw_video": str(raw_video),
                    },
                ) as render,
                patch(
                    "app.one_click_jobs.transcribe",
                    return_value=[Segment(0, 3, script)],
                ),
                patch("app.one_click_jobs.update_one_click_job"),
            ):
                result = _prepare_digital_human_primary_source(
                    job_id="abcdef123456",
                    work_dir=root / "work",
                    render_dir=render_dir,
                    copy_package={"title": "新标题", "shootable_script": script},
                    engine_settings={"digital_human_enabled": True},
                    workspace={"account": {}, "assets": []},
                    approved_script=script,
                    approved_script_fingerprint=hashlib.sha256(
                        script.encode("utf-8")
                    ).hexdigest(),
                )

        render.assert_not_called()
        self.assertEqual(result["source_path"], raw_video.resolve())
        self.assertTrue(result["speech_verification"]["passed"])

    def test_reused_render_evidence_is_persisted_before_transcription_error(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            render_dir = root / "render"
            render_dir.mkdir()
            raw_video = render_dir / "digital-human-raw.mp4"
            raw_video.write_bytes(b"existing-video")
            script = "这是已经冻结且生成过数字人的新文案。"
            profile_snapshot_binding = {
                "ip_id": "ip-fixture",
                "content_lane_id": "lane-fixture",
                "profile_version": 2,
                "profile_snapshot_id": "snapshot-fixture",
                "profile_snapshot_sha256": "sha256:fixture",
            }
            binding = _write_test_digital_binding(
                render_dir,
                script,
                profile_snapshot_binding=profile_snapshot_binding,
            )
            binding["provider_applied_voice_settings"] = {"speed": 1.08, "pitch": 1}
            (render_dir / "digital-human-binding.json").write_text(
                json.dumps(binding, ensure_ascii=False),
                encoding="utf-8",
            )
            plan_at_transcription: dict = {}

            def fail_transcription(*_args: object, **_kwargs: object) -> list[Segment]:
                plan_at_transcription.update(
                    json.loads(
                        (render_dir / "digital_human_plan.json").read_text(
                            encoding="utf-8"
                        )
                    )
                )
                raise RuntimeError("ASR unavailable")

            with (
                patch("app.one_click_jobs.digital_human_preflight") as preflight,
                patch("app.one_click_jobs.persist_digital_human_plan") as persist_plan,
                patch("app.one_click_jobs.render_digital_human") as render,
                patch(
                    "app.one_click_jobs.transcribe",
                    side_effect=fail_transcription,
                ),
                patch("app.one_click_jobs.update_one_click_job"),
            ):
                with self.assertRaisesRegex(RuntimeError, "ASR unavailable"):
                    _prepare_digital_human_primary_source(
                        job_id="abcdef123456",
                        work_dir=root / "work",
                        render_dir=render_dir,
                        copy_package={"title": "复用原片"},
                        engine_settings={"digital_human_enabled": True},
                        workspace={"account": {}, "assets": []},
                        approved_script=script,
                        approved_script_fingerprint=hashlib.sha256(
                            script.encode("utf-8")
                        ).hexdigest(),
                        delivery_profile={"speed": 1.08, "pitch": 1},
                        profile_snapshot_binding=profile_snapshot_binding,
                    )

        preflight.assert_not_called()
        persist_plan.assert_not_called()
        render.assert_not_called()
        self.assertEqual(plan_at_transcription["state"], "rendered")
        self.assertEqual(plan_at_transcription["provider"], "heygen")
        self.assertEqual(
            plan_at_transcription["provider_applied_voice_settings"],
            {"speed": 1.08, "pitch": 1},
        )
        self.assertEqual(
            plan_at_transcription["artifact_binding"],
            {**binding, "profile_snapshot": profile_snapshot_binding},
        )
        self.assertEqual(
            plan_at_transcription["profile_snapshot"],
            profile_snapshot_binding,
        )

    def test_primary_source_stops_when_spoken_copy_does_not_match(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            render_dir = root / "render"
            raw_video = render_dir / "digital-human-raw.mp4"

            def render_once(**_kwargs: object) -> dict:
                render_dir.mkdir(parents=True, exist_ok=True)
                raw_video.write_bytes(b"video")
                return {
                    "state": "rendered",
                    "provider": "heygen",
                    "video_id": "video-test-123",
                    "raw_video": str(raw_video),
                    "provider_applied_voice_settings": {"speed": 1.12, "pitch": 1},
                }

            with (
                patch(
                    "app.one_click_jobs.digital_human_preflight",
                    return_value={"ready": True, "voice_id_configured": True},
                ),
                patch(
                    "app.one_click_jobs.persist_digital_human_plan",
                    return_value={"state": "ready_to_render"},
                ),
                patch(
                    "app.one_click_jobs.render_digital_human",
                    side_effect=render_once,
                ),
                patch(
                    "app.one_click_jobs.transcribe",
                    return_value=[Segment(0, 3, "这还是完全无关的旧真人口播")],
                ),
                patch("app.one_click_jobs.update_one_click_job"),
            ):
                with self.assertRaisesRegex(RuntimeError, "冻结新文案不一致"):
                    _prepare_digital_human_primary_source(
                        job_id="abcdef123456",
                        work_dir=root / "work",
                        render_dir=render_dir,
                        copy_package={
                            "title": "新标题",
                            "shootable_script": "这是一段全新的数字人口播文案",
                        },
                        engine_settings={"digital_human_enabled": True},
                        workspace={"account": {}, "assets": []},
                        approved_script="这是一段全新的数字人口播文案",
                        approved_script_fingerprint=hashlib.sha256(
                            "这是一段全新的数字人口播文案".encode("utf-8")
                        ).hexdigest(),
                        delivery_profile={"speed": 1.12, "pitch": 1},
                    )
                plan = json.loads(
                    (render_dir / "digital_human_plan.json").read_text(encoding="utf-8")
                )

        self.assertEqual(plan["state"], "rendered")
        self.assertEqual(plan["video_id"], "video-test-123")
        self.assertEqual(
            plan["provider_applied_voice_settings"],
            {"speed": 1.12, "pitch": 1},
        )
        self.assertEqual(
            plan["artifact_binding"]["provider_applied_voice_settings"],
            {"speed": 1.12, "pitch": 1},
        )

    def test_run_job_never_reads_old_human_source_and_edits_digital_video(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            jobs = root / "jobs"
            render_dir = jobs / "oneclick-abcdef1234"
            render_dir.mkdir(parents=True)
            benchmark = root / "benchmark.mp4"
            benchmark.write_bytes(b"benchmark")
            raw_digital = render_dir / "digital-human-raw.mp4"
            raw_digital.write_bytes(b"digital")
            final_video = render_dir / "final.mp4"
            final_video.write_bytes(b"final")
            hyperframes_video = render_dir / "hyperframes-final.mp4"
            hyperframes_video.write_bytes(b"hyperframes")
            package = {
                "title": "数字人新标题",
                "hook": "这是新钩子",
                "shootable_script": "这是冻结后的全新数字人口播文案。",
                "publish_description": "新发布文案",
                "audience": "教育创业者",
                "pain": "旧素材没有真正换稿",
                "result": "数字人按新稿重新口播",
                "evidence": "真实流程测试",
                "fact_ledger": [
                    {
                        "statement": "真实流程测试",
                        "source": "本地测试夹具",
                        "authorized": True,
                        "confirmed": True,
                        "allowed_positions": ["正文"],
                    }
                ],
                "cta": "私信AI转型",
                "keywords": ["数字人", "新口播"],
                "tags": ["AI智能体"],
                "related_terms": ["克隆音色"],
                "benchmark_patterns": ["结果前置"],
                "visual_cards": [],
                "platform_packages": {},
                "automation_summary": {},
                "compliance_audit": {"status": "passed"},
            }
            digital_segments = [Segment(0, 4, "这是冻结后的全新数字人口播文案")]
            with ExitStack() as stack:
                stack.enter_context(patch("app.one_click_jobs.ONE_CLICK_DIR", root / "one-click"))
                stack.enter_context(patch("app.one_click_jobs.JOBS_DIR", jobs))
                stack.enter_context(patch(
                    "app.one_click_jobs.prepare_import_job",
                    return_value=(
                        {
                            "job_id": "import-1",
                            "state": "succeeded",
                            "asset": {
                                "asset_id": "benchmark",
                                "path": str(benchmark),
                                "title": "临时对标",
                            },
                        },
                        False,
                    ),
                ))
                stack.enter_context(patch(
                    "app.one_click_jobs._transcribe_benchmark",
                    return_value=[Segment(0, 3, "对标视频旧文案")],
                ))
                stack.enter_context(patch(
                    "app.one_click_jobs.analyze_benchmark_video",
                    return_value={
                        "duration_seconds": 3.0,
                        "summary": {},
                        "timeline": [],
                        "transcript": {
                            "text": "对标逐字稿",
                            "segments": [{"start": 0, "end": 3, "text": "对标逐字稿"}],
                        },
                    },
                ))
                stack.enter_context(patch("app.one_click_jobs._select_source", side_effect=AssertionError("不应读取旧真人原片")))
                stack.enter_context(patch("app.one_click_jobs.generate_content_package", return_value=package))
                stack.enter_context(patch("app.one_click_jobs.automate_content_package", return_value=package))
                stack.enter_context(patch("app.one_click_jobs.load_state", return_value={"account": {}, "assets": []}))
                stack.enter_context(patch("app.one_click_jobs.load_engine_settings", return_value={"digital_human_enabled": True}))
                stack.enter_context(patch("app.one_click_jobs.load_production_rules", return_value={"rules": []}))
                stack.enter_context(
                    patch(
                        "app.one_click_jobs.load_brand_profile",
                        return_value={
                            "education": {
                                "tags": [],
                                "cta": "私信AI转型",
                                "cta_keyword": "AI转型",
                            },
                            "guardrails": [],
                        },
                    )
                )
                stack.enter_context(
                    patch(
                        "app.pipeline.load_brand_profile",
                        return_value={
                            "education": {
                                "tags": [],
                                "cta": "私信AI转型",
                                "cta_keyword": "AI转型",
                            },
                            "guardrails": [],
                        },
                    )
                )
                def create_render_dir(render_job_id: str) -> Path:
                    target = jobs / render_job_id
                    target.mkdir(parents=True, exist_ok=True)
                    return target

                stack.enter_context(
                    patch(
                        "app.one_click_jobs.create_job_dir",
                        side_effect=create_render_dir,
                    )
                )
                primary_source = stack.enter_context(patch(
                    "app.one_click_jobs._prepare_digital_human_primary_source",
                    return_value={
                        "source_path": raw_digital,
                        "segments": digital_segments,
                        "speech_verification": {"passed": True},
                        "digital_human": {"state": "speech_verified"},
                        "script_fingerprint": "fingerprint",
                    },
                ))
                stack.enter_context(patch("app.one_click_jobs._select_bgm", return_value=None))
                stack.enter_context(patch(
                    "app.one_click_jobs.generate_static_visuals",
                    return_value={"state": "disabled", "images": []},
                ))
                stack.enter_context(patch(
                    "app.one_click_jobs.generate_visual_materials",
                    return_value={"state": "disabled", "clips": []},
                ))
                stack.enter_context(patch("app.one_click_jobs.probe_media", return_value={}))
                stack.enter_context(patch("app.one_click_jobs.media_duration", return_value=4.0))
                hyperframes = stack.enter_context(patch(
                    "app.one_click_jobs.render_hyperframes_primary",
                    return_value={
                        "state": "rendered",
                        "renderer": "HyperFrames",
                        "final_video": str(hyperframes_video),
                        "project_dir": str(render_dir / "hyperframes-project"),
                    },
                ))
                process = stack.enter_context(patch("app.one_click_jobs.process_video"))
                cinematic = stack.enter_context(patch("app.one_click_jobs.apply_latest_cinematic_finish"))
                stack.enter_context(patch(
                    "app.one_click_jobs.generate_viral_covers",
                    return_value={"version": 2, "variants": []},
                ))
                job, ip_memory_service = _prepare_confirmed_ip_job(
                    root, "https://v.douyin.com/example/"
                )
                stack.enter_context(
                    patch(
                        "app.one_click_jobs._ip_memory_service",
                        return_value=ip_memory_service,
                    )
                )
                run_one_click_job(job["job_id"])
                one_click_jobs.update_one_click_job(
                    job["job_id"], **_digital_human_form_authorization_updates()
                )
                waiting = _confirm_current_content(job["job_id"])
                self.assertEqual(waiting["state"], "awaiting_form_selection")
                waiting = one_click_jobs.select_form(
                    job["job_id"], _valid_form_selection_payload(waiting)
                )
                select_one_click_style(
                    job["job_id"],
                    {
                        "style_id": waiting["style_candidates"][0]["style_id"],
                        "parameters": {},
                    },
                )
                run_one_click_job(job["job_id"])
                restored = load_one_click_job(job["job_id"])

            self.assertEqual(
                restored["state"],
                "awaiting_final_review",
                restored.get("error") or restored.get("message"),
            )
        self.assertEqual(restored["stage"], "final_review")
        self.assertTrue(restored["manual_review_required"])
        self.assertFalse(restored["publish_allowed"])
        self.assertEqual(restored["production_mode"], "digital_human_primary")
        self.assertTrue(restored["speech_verification"]["passed"])
        process.assert_not_called()
        cinematic.assert_not_called()
        self.assertEqual(hyperframes.call_args.kwargs["source_video"], raw_digital)
        self.assertEqual(
            hyperframes.call_args.kwargs["aligned_segments"][0]["text"],
            "这是冻结后的全新数字人口播文案",
        )
        expected_profile_snapshot = {
            "ip_id": job["ip_id"],
            "content_lane_id": job["content_lane_id"],
            "profile_version": job["profile_version"],
            "profile_snapshot_id": job["profile_snapshot_id"],
            "profile_snapshot_sha256": job["profile_snapshot_sha256"],
        }
        self.assertEqual(
            primary_source.call_args.kwargs["profile_snapshot_binding"],
            expected_profile_snapshot,
        )
        self.assertEqual(
            hyperframes.call_args.kwargs["profile_snapshot_binding"],
            expected_profile_snapshot,
        )
        self.assertEqual(
            restored["result"]["profile_snapshot"], expected_profile_snapshot
        )
        self.assertEqual(restored["result"]["renderer"], "HyperFrames")

    def test_worker_revalidates_hyperframes_checkpoint_before_reuse(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            jobs = root / "jobs"
            render_dir = jobs / "oneclick-abcdef1234"
            render_dir.mkdir(parents=True)
            (render_dir / "digital-human-raw.mp4").write_bytes(b"unbound-video")
            package = {
                "title": "冻结标题",
                "hook": "冻结钩子",
                "short_script": "冻结稿",
                "shootable_script": "冻结稿",
                "automation_summary": {},
                "visual_cards": [],
                "platform_packages": {},
            }
            review = {
                "script_fingerprint": "review-123",
                "rewrite": {"primary": {"script": "冻结稿"}},
            }
            selection = {
                "style_id": "dense_ip_talk",
                "style_version": "1.0.0",
                "content_fingerprint": "review-123",
            }
            with ExitStack() as stack:
                stack.enter_context(patch("app.one_click_jobs.ONE_CLICK_DIR", root / "one-click"))
                stack.enter_context(patch("app.one_click_jobs.JOBS_DIR", jobs))
                stack.enter_context(
                    patch(
                        "app.one_click_jobs._prepare_frozen_copy",
                        return_value=(
                            package,
                            {"asset_id": "benchmark", "title": "对标"},
                            {"summary": {}, "timeline": []},
                            {"account": {}, "assets": []},
                        ),
                    )
                )
                def create_render_dir(render_job_id: str) -> Path:
                    target = jobs / render_job_id
                    target.mkdir(parents=True, exist_ok=True)
                    return target

                stack.enter_context(
                    patch(
                        "app.one_click_jobs.create_job_dir",
                        side_effect=create_render_dir,
                    )
                )
                stack.enter_context(patch("app.one_click_jobs.load_engine_settings", return_value={}))
                stack.enter_context(patch("app.one_click_jobs.load_production_rules", return_value={"rules": []}))
                stack.enter_context(patch("app.one_click_jobs.probe_media", return_value={}))
                stack.enter_context(patch("app.one_click_jobs.media_duration", return_value=2.0))
                stack.enter_context(
                    patch(
                        "app.one_click_jobs.build_production_plan",
                        return_value={
                            "visual_cards": [],
                            "summary": {
                                "batches": 1,
                                "semantic_tasks": 1,
                                "visual_beats": 1,
                                "visual_beat_interval": 3,
                            },
                        },
                    )
                )
                stack.enter_context(patch("app.one_click_jobs._select_bgm", return_value=None))
                stack.enter_context(patch("app.one_click_jobs.JobSpec"))
                hyperframes = stack.enter_context(
                    patch(
                        "app.one_click_jobs.render_hyperframes_primary",
                        return_value={"state": "repair_required"},
                    )
                )
                job = prepare_legacy_one_click_job("https://v.douyin.com/example/")
                work_dir = root / "one-click" / job["job_id"]
                (work_dir / "content_review.json").write_text(
                    json.dumps(review), encoding="utf-8"
                )
                (work_dir / "style_selection.json").write_text(
                    json.dumps(selection), encoding="utf-8"
                )
                one_click_jobs.update_one_click_job(
                    job["job_id"],
                    state="queued",
                    resume_stage="hyperframes_plan",
                    render_job_id=render_dir.name,
                    approved_script="冻结稿",
                    script_fingerprint=hashlib.sha256("冻结稿".encode("utf-8")).hexdigest(),
                    copy=package,
                    content_review=review,
                    style_selection=selection,
                    aligned_segments=[{"start": 0.0, "end": 2.0, "text": "冻结稿"}],
                )
                run_one_click_job(job["job_id"])
                restored = load_one_click_job(job["job_id"], include_render=False)

        hyperframes.assert_not_called()
        self.assertEqual(restored["state"], "ip_context_input_required")
        self.assertEqual(restored["stage"], "IP_CONTEXT_INPUT_REQUIRED")

    def test_web_mode_stops_at_manual_handoff_without_api_render(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            jobs = root / "jobs"
            render_dir = jobs / "oneclick-abcdef1234"
            render_dir.mkdir(parents=True)
            benchmark = root / "benchmark.mp4"
            benchmark.write_bytes(b"benchmark")
            package = {
                "title": "网页模式冻结标题",
                "hook": "网页模式新钩子",
                "short_script": "这是交给 HeyGen 网页人工确认生成的冻结稿。",
                "shootable_script": "这是交给 HeyGen 网页人工确认生成的冻结稿。",
                "automation_summary": {},
                "visual_cards": [],
                "platform_packages": {},
            }
            with ExitStack() as stack:
                stack.enter_context(patch("app.one_click_jobs.ONE_CLICK_DIR", root / "one-click"))
                stack.enter_context(patch("app.one_click_jobs.JOBS_DIR", jobs))
                stack.enter_context(patch(
                    "app.one_click_jobs.prepare_import_job",
                    return_value=(
                        {
                            "job_id": "import-1",
                            "state": "succeeded",
                            "asset": {
                                "asset_id": "benchmark",
                                "path": str(benchmark),
                                "title": "临时对标",
                            },
                        },
                        False,
                    ),
                ))
                stack.enter_context(patch(
                    "app.one_click_jobs._transcribe_benchmark",
                    return_value=[Segment(0, 3, "对标逐字稿")],
                ))
                stack.enter_context(patch(
                    "app.one_click_jobs.analyze_benchmark_video",
                    return_value={
                        "duration_seconds": 3.0,
                        "summary": {},
                        "timeline": [],
                        "transcript": {
                            "text": "对标逐字稿",
                            "segments": [{"start": 0, "end": 3, "text": "对标逐字稿"}],
                        },
                    },
                ))
                stack.enter_context(patch("app.one_click_jobs.generate_content_package", return_value=package))
                stack.enter_context(patch("app.one_click_jobs.automate_content_package", return_value=package))
                stack.enter_context(patch("app.one_click_jobs.load_state", return_value={"account": {}, "assets": []}))
                stack.enter_context(patch("app.one_click_jobs.load_brand_profile", return_value={"education": {"tags": []}, "guardrails": []}))
                stack.enter_context(patch(
                    "app.one_click_jobs.load_engine_settings",
                    return_value={
                        "heygen": {"avatar_id": "avatar-web", "voice_id": "voice-web"}
                    },
                ))
                def create_render_dir(render_job_id: str) -> Path:
                    target = jobs / render_job_id
                    target.mkdir(parents=True, exist_ok=True)
                    return target

                stack.enter_context(
                    patch(
                        "app.one_click_jobs.create_job_dir",
                        side_effect=create_render_dir,
                    )
                )
                api_render = stack.enter_context(patch("app.one_click_jobs.render_digital_human"))
                process = stack.enter_context(patch("app.one_click_jobs.process_video"))
                job, ip_memory_service = _prepare_confirmed_ip_job(
                    root,
                    "https://v.douyin.com/example/",
                    digital_human_mode="heygen_web_manual",
                )
                stack.enter_context(
                    patch(
                        "app.one_click_jobs._ip_memory_service",
                        return_value=ip_memory_service,
                    )
                )
                run_one_click_job(job["job_id"])
                one_click_jobs.update_one_click_job(
                    job["job_id"], **_digital_human_form_authorization_updates()
                )
                waiting = _confirm_current_content(job["job_id"])
                self.assertEqual(waiting["state"], "awaiting_form_selection")
                waiting = one_click_jobs.select_form(
                    job["job_id"], _valid_form_selection_payload(waiting)
                )
                select_one_click_style(
                    job["job_id"],
                    {
                        "style_id": waiting["style_candidates"][0]["style_id"],
                        "parameters": {},
                    },
                )
                run_one_click_job(job["job_id"])
                restored = load_one_click_job(job["job_id"])

        api_render.assert_not_called()
        process.assert_not_called()
        self.assertEqual(restored["state"], "awaiting_manual")
        self.assertEqual(restored["stage"], "heygen_web_manual")
        self.assertEqual(restored["manual_handoff"]["approved_script"], package["short_script"])
        self.assertIn("待在 HeyGen 网页人工生成并导入", restored["message"])

    def test_verify_speech_resume_skips_benchmark_and_copy_work(self) -> None:
        fixture = _content_gate_fixture("冻结稿")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            jobs = root / "jobs"
            render_dir = jobs / "oneclick-abcdef1234"
            render_dir.mkdir(parents=True)
            (render_dir / "digital-human-raw.mp4").write_bytes(b"web-video")
            with ExitStack() as stack:
                stack.enter_context(patch("app.one_click_jobs.ONE_CLICK_DIR", root / "one-click"))
                stack.enter_context(patch("app.one_click_jobs.JOBS_DIR", jobs))
                job = prepare_legacy_one_click_job(
                    "https://v.douyin.com/example/",
                    digital_human_mode="heygen_web_manual",
                )
                one_click_jobs.update_one_click_job(
                    job["job_id"],
                    state="queued",
                    stage="queued",
                    resume_stage="verify_speech",
                    render_job_id=render_dir.name,
                    benchmark={"asset_id": "benchmark", "title": "已分析对标"},
                    benchmark_asset_id="benchmark",
                    copy={
                        **fixture["package"],
                        "benchmark_deep_analysis": {"summary": {}, "timeline": []},
                    },
                    approved_script=fixture["approved_script"],
                    script_fingerprint=fixture["script_fingerprint"],
                    content_review=fixture["review"],
                    content_confirmed_at="2026-07-23T00:00:00+08:00",
                    content_confirmed_fingerprint=fixture["review"]["script_fingerprint"],
                    manual_handoff={"state": "imported"},
                )
                import_mock = stack.enter_context(patch("app.one_click_jobs.prepare_import_job"))
                transcript_mock = stack.enter_context(patch("app.one_click_jobs._transcribe_benchmark"))
                analysis_mock = stack.enter_context(patch("app.one_click_jobs.analyze_benchmark_video"))
                copy_mock = stack.enter_context(patch("app.one_click_jobs.generate_content_package"))
                stack.enter_context(patch("app.one_click_jobs.load_state", return_value={"account": {}, "assets": []}))
                stack.enter_context(patch("app.one_click_jobs.load_engine_settings", return_value={"heygen": {}}))
                stack.enter_context(
                    patch("app.one_click_jobs.create_job_dir", return_value=render_dir)
                )
                primary = stack.enter_context(patch(
                    "app.one_click_jobs._prepare_digital_human_primary_source",
                    side_effect=RuntimeError("stop after resume boundary"),
                ))
                run_one_click_job(job["job_id"])

        import_mock.assert_not_called()
        transcript_mock.assert_not_called()
        analysis_mock.assert_not_called()
        copy_mock.assert_not_called()
        primary.assert_not_called()

    def test_prepare_avatar_job_requests_digital_human_backup(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            with patch("app.one_click_jobs.ONE_CLICK_DIR", Path(temp)):
                job = prepare_one_click_job(
                    "分享 https://v.douyin.com/QRI0yhLDfeg/",
                    digital_human=True,
                    initiated_by="viral_avatar",
                )

        self.assertTrue(job["digital_human_requested"])
        self.assertEqual(job["initiated_by"], "viral_avatar")

    def test_running_import_progress_is_visible_in_parent_job(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with (
                patch("app.one_click_jobs.ONE_CLICK_DIR", root / "one-click"),
                patch("app.one_click_jobs.load_import_job") as load_import,
            ):
                job = prepare_one_click_job("分享 https://v.douyin.com/QRI0yhLDfeg/")
                one_click_jobs.update_one_click_job(
                    job["job_id"],
                    state="running",
                    stage="import",
                    import_job_id="abc123def456",
                )
                load_import.return_value = {"state": "running", "percent": 40, "message": "正在后台下载：40%"}
                restored = load_one_click_job(job["job_id"])

        self.assertEqual(restored["progress"], 11)
        self.assertEqual(restored["message"], "正在后台下载：40%")

    def test_best_hook_prefers_real_question_over_greeting(self) -> None:
        chosen = _best_source_hook(
            [
                Segment(0, 3, "大家好今天跟大家聊一下AI"),
                Segment(4, 10, "未来老板要找的是会用AI的人才还是不会用AI的人才？"),
            ]
        )
        self.assertEqual(chosen.start, 4)

    def test_best_hook_can_join_adjacent_sentences_into_complete_claim(self) -> None:
        chosen = _best_source_hook(
            [
                Segment(22.6, 26.0, "所以家长不要只问这个模型强不强"),
                Segment(26.0, 28.2, "孩子要不要选哪个工具"),
                Segment(28.2, 31.4, "真正要问的是孩子在AI面前"),
                Segment(31.4, 35.4, "会不会判断会不会表达会不会把想法做出来"),
                Segment(65.6, 69.0, "想先弄清楚AI到底会影响什么"),
            ]
        )
        self.assertEqual((chosen.start, chosen.end), (28.2, 35.4))
        self.assertIn("会不会判断", chosen.text)

    def test_a2_scenes_are_built_from_current_task_semantics(self) -> None:
        scenes = build_dynamic_cinematic_scenes(
            {
                "title": "家长别再只追AI工具",
                "hook": "孩子真正要练的是判断",
                "result": "完成一个能说明思路的作品",
                "keywords": ["判断", "表达", "作品"],
                "production_plan": {
                    "visual_beat_plan": {
                        "beats": [
                            {
                                "start": 0,
                                "end": 3,
                                "spoken_text": "孩子真正要练的是判断",
                                "title": "从追工具转向练判断",
                                "points": ["追工具", "练判断"],
                            }
                        ]
                    }
                },
            },
            3,
        )

        self.assertEqual(scenes[0]["spoken"], "孩子真正要练的是判断")
        self.assertIn("练判断", scenes[0]["title"])

    def test_transient_failure_recovers_once_with_same_job(self) -> None:
        """The public worker retries the exact job only after safe preparation."""

        attempts: list[str] = []
        sleeps: list[float] = []
        events: list[str] = []
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job = prepare_legacy_one_click_job("https://v.douyin.com/example/")

            def attempt(job_id: str) -> None:
                attempts.append(job_id)
                events.append("attempt")
                if len(attempts) == 1:
                    raise RuntimeError("download interrupted: unexpected EOF")
                _persist_legacy_completed_job(job_id)

            def diagnose(job_id: str, error: Exception, **ownership: object) -> dict:
                events.append("diagnose")
                return _persist_test_recovery_diagnosis(
                    job_id, error, **ownership
                )

            def prepare(job_id: str, **expected: object) -> dict:
                events.append("prepare")
                return _prepare_test_recovery(job_id, **expected)

            with (
                patch("app.one_click_jobs._run_one_click_attempt", side_effect=attempt),
                patch("app.one_click_jobs.record_failure_diagnosis", side_effect=diagnose),
                patch("app.one_click_jobs.prepare_automatic_recovery", side_effect=prepare),
            ):
                run_one_click_job(job["job_id"], sleep_fn=sleeps.append)
                restored = load_one_click_job(job["job_id"], include_render=False)

        self.assertEqual(attempts, [])
        self.assertEqual(sleeps, [])
        self.assertEqual(events, [])
        _assert_ip_context_input_required(restored)

    def test_initial_invocation_preserves_persisted_stop_states_and_gates(self) -> None:
        cases = [
            ("paused", "hyperframes_plan"),
            ("awaiting_manual", "heygen_web_manual"),
            ("awaiting_style_selection", "STYLE_SELECTION_REQUIRED"),
            ("render_repair_required", "render_repair_required"),
            ("failed_needs_action", "failed"),
            ("succeeded", "complete"),
            ("queued", "STYLE_SELECTION_REQUIRED"),
            ("queued", "heygen_web_manual"),
            ("queued", "hyperframes_qa"),
        ]
        for state, stage in cases:
            with self.subTest(state=state, stage=stage), tempfile.TemporaryDirectory() as temp, patch(
                "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
            ):
                job = prepare_one_click_job("https://v.douyin.com/example/")
                if state == "succeeded" and stage == "complete":
                    before = _persist_legacy_completed_job(job["job_id"])
                else:
                    before = one_click_jobs.update_one_click_job(
                        job["job_id"], state=state, stage=stage
                    )
                with patch("app.one_click_jobs._run_one_click_attempt") as attempt:
                    run_one_click_job(job["job_id"], sleep_fn=lambda _: None)
                after = load_one_click_job(job["job_id"], include_render=False)

            attempt.assert_not_called()
            self.assertEqual(after["state"], before["state"])
            self.assertEqual(after["stage"], before["stage"])

    def test_persisted_recovery_wait_honors_remaining_delay_before_prepare(self) -> None:
        sleeps: list[float] = []
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job = prepare_legacy_one_click_job("https://v.douyin.com/example/")
            next_recovery_at = (
                datetime.now().astimezone() + timedelta(seconds=6)
            ).isoformat()
            one_click_jobs.update_one_click_job(
                job["job_id"],
                state="auto_repair_waiting",
                stage="hyperframes_plan",
                auto_recovery_attempts=1,
                recovery_generation=7,
                recovery_attempt_token="recovery-token-7",
                next_recovery_at=next_recovery_at,
                failure_summary={"recoverable": True},
            )

            def prepare(job_id: str, **expected: object) -> dict:
                self.assertEqual(expected["expected_generation"], 7)
                self.assertEqual(expected["expected_attempts"], 1)
                self.assertEqual(expected["expected_recovery_token"], "recovery-token-7")
                return one_click_jobs.update_one_click_job(
                    job_id,
                    state="auto_repairing",
                    prepared_recovery_generation=7,
                    prepared_auto_recovery_attempts=1,
                    prepared_recovery_attempt_token="recovery-token-7",
                )

            def attempt(job_id: str) -> None:
                _persist_legacy_completed_job(job_id)

            with (
                patch("app.one_click_jobs.prepare_automatic_recovery", side_effect=prepare) as prepare_mock,
                patch("app.one_click_jobs._run_one_click_attempt", side_effect=attempt) as attempt_mock,
            ):
                run_one_click_job(job["job_id"], sleep_fn=sleeps.append)

        self.assertEqual(sleeps, [])
        prepare_mock.assert_not_called()
        attempt_mock.assert_not_called()

    def test_concurrent_success_during_recovery_wait_wins_cas(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job = prepare_one_click_job("https://v.douyin.com/example/")
            _migrate_legacy_job_fixture(job["job_id"])
            one_click_jobs.update_one_click_job(
                job["job_id"],
                state="auto_repair_waiting",
                stage="hyperframes_plan",
                auto_recovery_attempts=1,
                recovery_generation=4,
                recovery_attempt_token="recovery-token-4",
                next_recovery_at=(
                    datetime.now().astimezone() + timedelta(seconds=3)
                ).isoformat(),
                failure_summary={"recoverable": True},
            )

            def complete(_: float) -> None:
                one_click_jobs.finalize_completed_form_render(
                    job["job_id"],
                    director_plan={},
                    render_artifacts={},
                    context={},
                    completion_updates={"recovery_generation": 5},
                )

            with (
                patch("app.one_click_jobs.prepare_automatic_recovery") as prepare,
                patch("app.one_click_jobs._run_one_click_attempt") as attempt,
            ):
                run_one_click_job(job["job_id"], sleep_fn=complete)
                restored = load_one_click_job(job["job_id"], include_render=False)

        prepare.assert_not_called()
        attempt.assert_not_called()
        self.assertEqual(restored["state"], "ip_context_input_required")
        self.assertEqual(restored["stage"], "IP_CONTEXT_INPUT_REQUIRED")

    def test_concurrent_recovery_generation_change_during_wait_wins_cas(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job = prepare_one_click_job("https://v.douyin.com/example/")
            one_click_jobs.update_one_click_job(
                job["job_id"],
                state="auto_repair_waiting",
                auto_recovery_attempts=1,
                recovery_generation=3,
                recovery_attempt_token="old-token",
                next_recovery_at=(
                    datetime.now().astimezone() + timedelta(seconds=3)
                ).isoformat(),
                failure_summary={"recoverable": True},
            )

            def replace_generation(_: float) -> None:
                one_click_jobs.update_one_click_job(
                    job["job_id"],
                    recovery_generation=4,
                    recovery_attempt_token="new-token",
                )

            with (
                patch("app.one_click_jobs.prepare_automatic_recovery") as prepare,
                patch("app.one_click_jobs._run_one_click_attempt") as attempt,
            ):
                run_one_click_job(job["job_id"], sleep_fn=replace_generation)

        prepare.assert_not_called()
        attempt.assert_not_called()

    def test_concurrent_pause_before_diagnosis_wins_attempt_cas(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job = prepare_legacy_one_click_job("https://v.douyin.com/example/")

            def fail_after_pause(job_id: str) -> None:
                one_click_jobs.update_one_click_job(job_id, state="paused")
                raise RuntimeError("temporary timeout")

            with patch(
                "app.one_click_jobs._run_one_click_attempt", side_effect=fail_after_pause
            ) as attempt:
                run_one_click_job(job["job_id"], sleep_fn=lambda _: None)
                restored = load_one_click_job(job["job_id"], include_render=False)

        attempt.assert_not_called()
        _assert_ip_context_input_required(restored)

    def test_credit_failure_calls_attempt_only_once(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job = prepare_legacy_one_click_job("https://v.douyin.com/example/")
            attempt = Mock(side_effect=RuntimeError("HeyGen insufficient_credit"))
            with patch("app.one_click_jobs._run_one_click_attempt", attempt):
                run_one_click_job(job["job_id"], sleep_fn=lambda _: None)
            restored = load_one_click_job(job["job_id"], include_render=False)

        attempt.assert_not_called()
        _assert_ip_context_input_required(restored)

    def test_manual_handoff_failure_is_not_automatically_retried(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job = prepare_one_click_job(
                "https://v.douyin.com/example/",
                digital_human_mode="heygen_web_manual",
            )
            one_click_jobs.update_one_click_job(
                job["job_id"], state="awaiting_manual", stage="heygen_web_manual"
            )
            attempt = Mock(side_effect=RuntimeError("connection reset"))
            with patch("app.one_click_jobs._run_one_click_attempt", attempt):
                run_one_click_job(job["job_id"], sleep_fn=lambda _: None)
            restored = load_one_click_job(job["job_id"], include_render=False)

        self.assertEqual(attempt.call_count, 0)
        self.assertEqual(restored["state"], "awaiting_manual")
        self.assertEqual(restored["stage"], "heygen_web_manual")

    def test_recovery_preparation_failure_stops_without_escaping(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job = prepare_legacy_one_click_job("https://v.douyin.com/example/")

            def diagnose(job_id: str, error: Exception, **ownership: object) -> dict:
                return _persist_test_recovery_diagnosis(
                    job_id, error, **ownership
                )

            with (
                patch(
                    "app.one_click_jobs._run_one_click_attempt",
                    side_effect=RuntimeError("temporary timeout"),
                ) as attempt,
                patch("app.one_click_jobs.record_failure_diagnosis", side_effect=diagnose),
                patch(
                    "app.one_click_jobs.prepare_automatic_recovery",
                    side_effect=ValueError("checkpoint validation failed"),
                ),
            ):
                run_one_click_job(job["job_id"], sleep_fn=lambda _: None)
                restored = load_one_click_job(job["job_id"], include_render=False)

        attempt.assert_not_called()
        _assert_ip_context_input_required(restored)
        self.assertNotIn(job["job_id"], one_click_jobs.ACTIVE_JOBS)

    def test_diagnosis_failure_preserves_original_attempt_error(self) -> None:
        for diagnosis_error in ("STATUS_READ_FAILED", "STATUS_WRITE_FAILED"):
            with self.subTest(diagnosis_error=diagnosis_error), tempfile.TemporaryDirectory() as temp, patch(
                "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
            ):
                job = prepare_legacy_one_click_job("https://v.douyin.com/example/")
                with (
                    patch(
                        "app.one_click_jobs._run_one_click_attempt",
                        side_effect=RuntimeError("ORIGINAL_PROVIDER_FAILURE"),
                    ),
                    patch(
                        "app.one_click_jobs.record_failure_diagnosis",
                        side_effect=RuntimeError(diagnosis_error),
                    ),
                ):
                    run_one_click_job(job["job_id"], sleep_fn=lambda _: None)
                restored = load_one_click_job(job["job_id"], include_render=False)

            _assert_ip_context_input_required(restored)

    def test_terminal_write_failure_does_not_escape_or_leak_active_lock(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job = prepare_one_click_job("https://v.douyin.com/example/")
            with (
                patch(
                    "app.one_click_jobs._run_one_click_attempt",
                    side_effect=RuntimeError("ORIGINAL_FAILURE"),
                ),
                patch(
                    "app.one_click_jobs.record_failure_diagnosis",
                    side_effect=RuntimeError("DIAGNOSIS_FAILURE"),
                ),
                patch(
                    "app.one_click_jobs._mark_auto_recovery_terminal",
                    side_effect=OSError("TERMINAL_WRITE_FAILURE"),
                ),
            ):
                run_one_click_job(job["job_id"], sleep_fn=lambda _: None)

        self.assertNotIn(job["job_id"], one_click_jobs.ACTIVE_JOBS)

    def test_success_history_write_failure_does_not_escape_worker(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job = prepare_one_click_job("https://v.douyin.com/example/")

            def succeed(job_id: str) -> None:
                _persist_legacy_completed_job(job_id)

            with (
                patch("app.one_click_jobs._run_one_click_attempt", side_effect=succeed),
                patch(
                    "app.one_click_jobs._record_auto_recovery_success",
                    side_effect=OSError("SUCCESS_HISTORY_WRITE_FAILURE"),
                ),
            ):
                run_one_click_job(job["job_id"], sleep_fn=lambda _: None)

        self.assertNotIn(job["job_id"], one_click_jobs.ACTIVE_JOBS)

    def test_claim_read_failure_records_actionable_local_state_error(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job = prepare_legacy_one_click_job("https://v.douyin.com/example/")
            original_load = one_click_jobs.load_one_click_job
            claim_reads = 0

            def fail_claim_read(job_id: str, *, include_render: bool = True) -> dict:
                nonlocal claim_reads
                claim_reads += 1
                if claim_reads == 2:
                    raise OSError("CLAIM_STATUS_READ_FAILED")
                return original_load(job_id, include_render=include_render)

            with patch(
                "app.one_click_jobs.load_one_click_job", side_effect=fail_claim_read
            ):
                run_one_click_job(job["job_id"], sleep_fn=lambda _: None)
            restored = load_one_click_job(job["job_id"], include_render=False)

        _assert_ip_context_input_required(restored)
        self.assertNotIn(job["job_id"], one_click_jobs.ACTIVE_JOBS)

    def test_claim_write_failure_records_error_when_storage_recovers(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job = prepare_legacy_one_click_job("https://v.douyin.com/example/")
            original_save = one_click_jobs.save_one_click_job
            writes = 0

            def fail_first_write(payload: dict) -> dict:
                nonlocal writes
                writes += 1
                if writes == 1:
                    raise OSError("CLAIM_STATUS_WRITE_FAILED")
                return original_save(payload)

            with patch(
                "app.one_click_jobs.save_one_click_job", side_effect=fail_first_write
            ):
                run_one_click_job(job["job_id"], sleep_fn=lambda _: None)
            restored = load_one_click_job(job["job_id"], include_render=False)

        _assert_ip_context_input_required(restored)
        self.assertNotIn(job["job_id"], one_click_jobs.ACTIVE_JOBS)

    def test_claim_failure_with_unwritable_storage_returns_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job = prepare_one_click_job("https://v.douyin.com/example/")
            before = load_one_click_job(job["job_id"], include_render=False)
            with (
                patch(
                    "app.one_click_jobs._claim_one_click_attempt",
                    side_effect=OSError("CLAIM_STORAGE_UNAVAILABLE"),
                ),
                patch(
                    "app.one_click_jobs._mark_auto_recovery_terminal",
                    side_effect=OSError("TERMINAL_STORAGE_UNAVAILABLE"),
                ),
            ):
                run_one_click_job(job["job_id"], sleep_fn=lambda _: None)
            after = load_one_click_job(job["job_id"], include_render=False)

        self.assertEqual(before["stage"], "IP_SNAPSHOT_FROZEN")
        self.assertEqual(after["state"], "queued")
        self.assertEqual(after["stage"], "queued")
        self.assertNotIn(job["job_id"], one_click_jobs.ACTIVE_JOBS)

    def test_production_shaped_hyperframes_transient_vocabulary(self) -> None:
        for error in ("page crashed", "chromium exited", "unexpected EOF"):
            with self.subTest(error=error):
                result = {
                    "state": "render_repair_required",
                    "failed_stage": "lint_inspect_or_render",
                    "error": error,
                    "shortest_repair_action": "查看项目内报告",
                }
                self.assertEqual(
                    one_click_jobs._hyperframes_transient_failure(result), error
                )

    def test_hyperframes_deterministic_tokens_precede_transient_tokens(self) -> None:
        for error in (
            "page crashed after lint failure",
            "chromium exited during compile",
            "unexpected EOF while validating safe area QA",
        ):
            with self.subTest(error=error):
                result = {
                    "state": "render_repair_required",
                    "failed_stage": "lint_inspect_or_render",
                    "error": error,
                }
                self.assertEqual(
                    one_click_jobs._hyperframes_transient_failure(result), ""
                )

    def test_active_job_lock_prevents_recursive_duplicate_worker(self) -> None:
        calls: list[str] = []
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job = prepare_legacy_one_click_job("https://v.douyin.com/example/")

            def attempt(job_id: str) -> None:
                calls.append(job_id)
                run_one_click_job(job_id, sleep_fn=lambda _: None)
                _persist_legacy_completed_job(job_id)

            with patch("app.one_click_jobs._run_one_click_attempt", side_effect=attempt):
                run_one_click_job(job["job_id"], sleep_fn=lambda _: None)

        self.assertEqual(calls, [])
        self.assertNotIn(job["job_id"], one_click_jobs.ACTIVE_JOBS)

    def test_user_pause_during_recovery_prevents_prepare_and_resume(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job = prepare_legacy_one_click_job("https://v.douyin.com/example/")

            def diagnose(job_id: str, error: Exception, **ownership: object) -> dict:
                return _persist_test_recovery_diagnosis(
                    job_id, error, **ownership
                )

            def pause(_: float) -> None:
                one_click_jobs.update_one_click_job(job["job_id"], state="paused")

            with (
                patch(
                    "app.one_click_jobs._run_one_click_attempt",
                    side_effect=RuntimeError("temporary timeout"),
                ) as attempt,
                patch("app.one_click_jobs.record_failure_diagnosis", side_effect=diagnose),
                patch("app.one_click_jobs.prepare_automatic_recovery") as prepare,
            ):
                run_one_click_job(job["job_id"], sleep_fn=pause)
                restored = load_one_click_job(job["job_id"], include_render=False)

        attempt.assert_not_called()
        prepare.assert_not_called()
        _assert_ip_context_input_required(restored)

    def test_recovery_budget_stops_after_two_automatic_retries(self) -> None:
        sleeps: list[float] = []
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job = prepare_legacy_one_click_job("https://v.douyin.com/example/")
            attempt = Mock(side_effect=RuntimeError("temporary timeout"))
            def diagnose(job_id: str, error: Exception, **ownership: object) -> dict:
                return _persist_test_recovery_diagnosis(
                    job_id, error, **ownership
                )
            with (
                patch("app.one_click_jobs._run_one_click_attempt", attempt),
                patch("app.one_click_jobs.record_failure_diagnosis", side_effect=diagnose),
                patch(
                    "app.one_click_jobs.prepare_automatic_recovery",
                    side_effect=_prepare_test_recovery,
                ),
            ):
                run_one_click_job(job["job_id"], sleep_fn=sleeps.append)
                restored = load_one_click_job(job["job_id"], include_render=False)

        attempt.assert_not_called()
        self.assertEqual(sleeps, [])
        _assert_ip_context_input_required(restored)

    def test_hyperframes_recovery_does_not_render_digital_human_again(self) -> None:
        """A verified HyperFrames checkpoint only re-enters local packaging."""

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            jobs = root / "jobs"
            render_dir = jobs / "oneclick-abcdef1234"
            render_dir.mkdir(parents=True)
            script = "这是已经冻结并完成语音核验的数字人口播。"
            checkpoint = _seed_test_hyperframes_checkpoint(
                work_dir=root / "one-click" / "placeholder",
                render_dir=render_dir,
                script=script,
            )
            with (
                patch("app.one_click_jobs.ONE_CLICK_DIR", root / "one-click"),
                patch("app.one_click_jobs.JOBS_DIR", jobs),
            ):
                job = prepare_legacy_one_click_job("https://v.douyin.com/example/")
                work_dir = root / "one-click" / job["job_id"]
                _seed_test_hyperframes_checkpoint(
                    work_dir=work_dir, render_dir=render_dir, script=script
                )
                one_click_jobs.update_one_click_job(
                    job["job_id"],
                    state="queued",
                    stage="hyperframes_plan",
                    resume_stage="hyperframes_plan",
                    render_job_id=render_dir.name,
                    **checkpoint,
                )
                with (
                    patch(
                        "app.one_click_jobs._prepare_frozen_copy",
                        return_value=(
                            checkpoint["copy"],
                            {"asset_id": "benchmark", "title": "对标"},
                            {"summary": {}, "timeline": []},
                            {"account": {}, "assets": []},
                        ),
                    ),
                    patch("app.one_click_jobs.create_job_dir", return_value=render_dir),
                    patch("app.one_click_jobs.load_engine_settings", return_value={}),
                    patch("app.one_click_jobs.load_production_rules", return_value={"rules": []}),
                    patch(
                        "app.one_click_jobs.build_production_plan",
                        return_value={
                            "visual_cards": [],
                            "summary": {
                                "batches": 1,
                                "semantic_tasks": 1,
                                "visual_beats": 1,
                                "visual_beat_interval": 3,
                            },
                        },
                    ),
                    patch("app.one_click_jobs.probe_media", return_value={}),
                    patch("app.one_click_jobs.media_duration", return_value=2.0),
                    patch("app.one_click_jobs._select_bgm", return_value=None),
                    patch("app.one_click_jobs.JobSpec"),
                    patch("app.one_click_jobs.render_digital_human") as digital_provider,
                    patch(
                        "app.one_click_jobs.render_hyperframes_primary",
                        side_effect=[
                            {
                                "state": "render_repair_required",
                                "failed_stage": "lint_inspect_or_render",
                                "error": "browser process interrupted",
                                "shortest_repair_action": "查看项目内报告",
                            },
                            {
                                "state": "render_repair_required",
                                "failed_stage": "lint_inspect_or_render",
                                "error": "layout safe area violation",
                                "shortest_repair_action": "检查本地 HyperFrames 运行时",
                            },
                        ],
                    ) as hyperframes,
                ):
                    run_one_click_job(job["job_id"], sleep_fn=lambda _: None)
                    restored = load_one_click_job(job["job_id"], include_render=False)

        digital_provider.assert_not_called()
        hyperframes.assert_not_called()
        self.assertEqual(restored["state"], "ip_context_input_required")
        self.assertEqual(restored["stage"], "IP_CONTEXT_INPUT_REQUIRED")


    def test_analysis_rejects_unknown_client_target_fields(self) -> None:
        forms, styles = _server_rerender_candidates()
        job = {
            "form_selection": {
                "form_type": "solo_talk",
                "form_version": "1.0.0",
                "presentation_mode": "human",
            },
            "content_fingerprint": "content-123",
            "segment_fingerprint": "segments-123",
            "timing_fingerprint": "timing-123",
            "generated_assets": [],
            "form_candidates": forms,
            "style_candidates": styles,
        }

        with self.assertRaisesRegex(ValueError, "未知|目标选择"):
            analyze_form_asset_compatibility(
                job,
                {
                    "form_type": "solo_talk",
                    "form_version": "1.0.0",
                    "presentation_mode": "digital_human",
                    "unexpected_paid_override": "ignored-before",
                },
            )

    def test_analysis_rejects_arbitrary_style_version_instead_of_new_provider_key(
        self,
    ) -> None:
        forms, _ = _server_rerender_candidates()
        job = {
            "job_id": "job-style-version",
            "form_selection": {
                "form_type": "solo_talk",
                "form_version": "1.0.0",
                "presentation_mode": "human",
            },
            "content_fingerprint": "content-123",
            "segment_fingerprint": "segments-123",
            "timing_fingerprint": "timing-123",
            "generated_assets": [],
            "form_candidates": forms,
            "style_candidates": [
                {
                    "style_id": "server-style",
                    "style_version": "1.0.0",
                    "paid_capabilities": [],
                }
            ],
        }
        selection = {
            "form_type": "solo_talk",
            "form_version": "1.0.0",
            "presentation_mode": "digital_human",
            "style_id": "server-style",
            "style_version": "1.0.0",
        }
        baseline = analyze_form_asset_compatibility(job, selection)

        self.assertTrue(
            all(call["provider_idempotency_key"] for call in baseline["new_paid_calls"])
        )
        with self.assertRaisesRegex(ValueError, "风格|候选"):
            analyze_form_asset_compatibility(
                job,
                {**selection, "style_version": "999.0.0"},
            )

    def test_analysis_rejects_extraneous_fingerprint_instead_of_new_provider_key(
        self,
    ) -> None:
        forms, styles = _server_rerender_candidates()
        job = {
            "job_id": "job-extraneous-fingerprint",
            "form_selection": {
                "form_type": "solo_talk",
                "form_version": "1.0.0",
                "presentation_mode": "human",
            },
            "content_fingerprint": "content-123",
            "segment_fingerprint": "segments-123",
            "timing_fingerprint": "timing-123",
            "generated_assets": [],
            "form_candidates": forms,
            "style_candidates": styles,
        }
        selection = {
            "form_type": "solo_talk",
            "form_version": "1.0.0",
            "presentation_mode": "digital_human",
        }
        baseline = analyze_form_asset_compatibility(job, selection)

        self.assertTrue(
            all(call["provider_idempotency_key"] for call in baseline["new_paid_calls"])
        )
        with self.assertRaisesRegex(ValueError, "资产.*ID|指纹"):
            analyze_form_asset_compatibility(
                job,
                {
                    **selection,
                    "expected_asset_fingerprints": {
                        "nonexistent-asset": "unrelated-sha"
                    },
                },
            )

    def test_new_analysis_with_same_ceiling_creates_new_outbox(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job = prepare_one_click_job("https://v.douyin.com/example/")
            forms, styles = _server_rerender_candidates()
            _persist_legacy_completed_job(
                job["job_id"],
                form_selection={
                    "form_type": "solo_talk",
                    "form_version": "1.0.0",
                    "presentation_mode": "human",
                },
                content_fingerprint="content-123",
                segment_fingerprint="segments-123",
                timing_fingerprint="timing-123",
                generated_assets=[],
                form_candidates=forms,
                style_candidates=styles,
            )
            selection = {
                "form_type": "solo_talk",
                "form_version": "1.0.0",
                "presentation_mode": "digital_human",
            }
            first_analysis = rerender_with_form(job["job_id"], selection)
            ceiling = first_analysis["asset_compatibility"][
                "estimated_incremental_cost"
            ]["amount"]
            with patch(
                "app.one_click_jobs._dispatch_incremental_paid_call",
                return_value={
                    "state": "submitted",
                    "provider_receipt_id": "receipt-first",
                },
            ):
                rerender_with_form(
                    job["job_id"],
                    {
                        **selection,
                        "analysis_id": first_analysis["form_rerender_analysis_id"],
                        "confirm_incremental_cost": True,
                        "accepted_incremental_cost_ceiling": ceiling,
                    },
                )

            second_analysis = rerender_with_form(job["job_id"], selection)
            with patch(
                "app.one_click_jobs._dispatch_incremental_paid_call",
                return_value={
                    "state": "submitted",
                    "provider_receipt_id": "receipt-second",
                },
            ) as second_dispatch:
                rerender_with_form(
                    job["job_id"],
                    {
                        **selection,
                        "analysis_id": second_analysis["form_rerender_analysis_id"],
                        "confirm_incremental_cost": True,
                        "accepted_incremental_cost_ceiling": ceiling,
                    },
                )
            second_outbox = list(
                one_click_jobs._outbox_dir(
                    job["job_id"], second_analysis["form_rerender_analysis_id"]
                ).glob("*.json")
            )

        self.assertNotEqual(
            first_analysis["form_rerender_analysis_id"],
            second_analysis["form_rerender_analysis_id"],
        )
        self.assertIsNone(second_analysis.get("rerender_idempotency_key"))
        self.assertIsNone(second_analysis.get("accepted_incremental_cost_ceiling"))
        self.assertEqual(second_analysis.get("incremental_paid_calls"), [])
        self.assertTrue(second_outbox)
        self.assertGreater(second_dispatch.call_count, 0)

    def test_submitted_zero_paid_analysis_enters_ready_and_clears_confirmation_state(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job = prepare_one_click_job("https://v.douyin.com/example/")
            one_click_jobs.update_one_click_job(
                job["job_id"],
                state="queued",
                stage="FORM_RERENDER_SUBMITTED",
                form_selection={
                    "form_type": "solo_talk",
                    "form_version": "1.0.0",
                    "presentation_mode": "digital_human",
                },
                content_fingerprint="content-123",
                segment_fingerprint="segments-123",
                timing_fingerprint="timing-123",
                generated_assets=_rerender_asset_fixture(),
                form_candidates=[
                    {
                        "form_type": "solo_talk",
                        "form_version": "1.0.0",
                        "presentation_modes": [
                            {"mode": "digital_human", "available": True}
                        ],
                        "paid_asset_requirements": [
                            {"asset_type": "speech", "count": 1},
                            {"asset_type": "digital_human_presenter", "count": 1},
                        ],
                    }
                ],
                style_candidates=[
                    {"style_id": "minimal_business", "paid_capabilities": []}
                ],
                rerender_idempotency_key="stale-key",
                accepted_incremental_cost_ceiling="120.00",
                incremental_paid_calls=[{"call_id": "stale-call"}],
            )
            ready = rerender_with_form(
                job["job_id"],
                {
                    "form_type": "solo_talk",
                    "form_version": "1.0.0",
                    "presentation_mode": "digital_human",
                    "style_id": "minimal_business",
                    "expected_asset_fingerprints": {
                        item["asset_id"]: item["asset_fingerprint"]
                        for item in _rerender_asset_fixture()
                    },
                },
            )

        self.assertEqual(ready["state"], "queued")
        self.assertEqual(ready["stage"], "FORM_RERENDER_READY")
        self.assertFalse(ready["confirmation_required"])
        self.assertIsNone(ready.get("rerender_idempotency_key"))
        self.assertIsNone(ready.get("accepted_incremental_cost_ceiling"))
        self.assertEqual(ready.get("incremental_paid_calls"), [])

    def test_confirmation_rejects_source_snapshot_change_before_outbox_write(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job = prepare_one_click_job("https://v.douyin.com/example/")
            forms, styles = _server_rerender_candidates()
            _persist_legacy_completed_job(
                job["job_id"],
                form_selection={
                    "form_type": "solo_talk",
                    "form_version": "1.0.0",
                    "presentation_mode": "human",
                },
                content_fingerprint="content-123",
                segment_fingerprint="segments-123",
                timing_fingerprint="timing-123",
                generated_assets=[],
                form_candidates=forms,
                style_candidates=styles,
            )
            selection = {
                "form_type": "solo_talk",
                "form_version": "1.0.0",
                "presentation_mode": "digital_human",
            }
            waiting = rerender_with_form(job["job_id"], selection)
            one_click_jobs.update_one_click_job(
                job["job_id"], content_fingerprint="content-replaced"
            )

            with self.assertRaisesRegex(ValueError, "源快照|分析锚点"):
                rerender_with_form(
                    job["job_id"],
                    {
                        **selection,
                        "analysis_id": waiting["form_rerender_analysis_id"],
                        "confirm_incremental_cost": True,
                        "accepted_incremental_cost_ceiling": waiting[
                            "asset_compatibility"
                        ]["estimated_incremental_cost"]["amount"],
                    },
                )

        self.assertFalse(
            (Path(temp) / job["job_id"] / "incremental_paid_outbox").exists()
        )

    def test_outbox_claim_has_single_winner(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "call.json"
            path.write_text("{}", encoding="utf-8")

            first = one_click_jobs._claim_outbox_call(path, "owner-one")
            second = one_click_jobs._claim_outbox_call(path, "owner-two")

        self.assertTrue(first)
        self.assertFalse(second)

    def test_recovery_scopes_outbox_to_current_analysis(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job = prepare_one_click_job("https://v.douyin.com/example/")
            one_click_jobs.update_one_click_job(
                job["job_id"],
                state="form_rerender_dispatching",
                stage="FORM_RERENDER_DISPATCHING",
                form_rerender_analysis_id="analysis-current",
                accepted_incremental_cost_ceiling="20.00",
            )
            current = one_click_jobs._outbox_dir(job["job_id"], "analysis-current")
            historical = one_click_jobs._outbox_dir(job["job_id"], "analysis-old")
            (current / "call-current.json").write_text(
                json.dumps(
                    {
                        "state": "pending",
                        "analysis_id": "analysis-current",
                        "call": {
                            "call_id": "call-current",
                            "type": "speech_generation",
                            "count": 1,
                            "max_cost": "20.00",
                            "provider_idempotency_key": "provider-current",
                        },
                    }
                ),
                encoding="utf-8",
            )
            (historical / "call-old.json").write_text(
                json.dumps(
                    {
                        "state": "submitted",
                        "analysis_id": "analysis-old",
                        "call": {
                            "call_id": "call-old",
                            "type": "speech_generation",
                            "count": 1,
                            "max_cost": "100.00",
                            "provider_idempotency_key": "provider-old",
                        },
                    }
                ),
                encoding="utf-8",
            )

            submitted = one_click_jobs.recover_pending_form_rerender_calls(job["job_id"])

        self.assertEqual(submitted, [])

    def test_paid_plan_uses_persisted_candidates_not_client_requirements(self) -> None:
        job = {
            "form_selection": {
                "form_type": "solo_talk",
                "form_version": "1.0.0",
                "presentation_mode": "human",
            },
            "content_fingerprint": "content-123",
            "segment_fingerprint": "segments-123",
            "timing_fingerprint": "timing-123",
            "generated_assets": [],
            "form_candidates": [
                {
                    "form_type": "solo_talk",
                    "form_version": "1.0.0",
                    "presentation_modes": [{"mode": "digital_human", "available": True}],
                    "paid_asset_requirements": [
                        {"asset_type": "speech", "count": 2},
                        {"asset_type": "digital_human_presenter", "count": 1},
                        {"asset_type": "scene", "count": 3},
                    ],
                }
            ],
            "form_candidates": [
                {
                    "form_type": "solo_talk",
                    "form_version": "1.0.0",
                    "presentation_modes": [{"mode": "digital_human", "available": True}],
                    "paid_asset_requirements": [
                        {"asset_type": "speech", "count": 2},
                        {"asset_type": "digital_human_presenter", "count": 1},
                    ],
                }
            ],
            "style_candidates": [
                {
                    "style_id": "server-style",
                    "paid_capabilities": [{"asset_type": "scene", "count": 2}],
                }
            ],
        }

        result = analyze_form_asset_compatibility(
            job,
            {
                "form_type": "solo_talk",
                "form_version": "1.0.0",
                "presentation_mode": "digital_human",
                "style_id": "server-style",
            },
        )

        self.assertEqual(len(result["new_paid_calls"]), 5)
        self.assertEqual(
            {item["type"] for item in result["new_paid_calls"]},
            {"speech_generation", "digital_human_render", "scene_generation"},
        )
        self.assertEqual(len({item["call_id"] for item in result["new_paid_calls"]}), 5)

    def test_zero_paid_analysis_enters_ready_without_confirmation(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job = prepare_one_click_job("https://v.douyin.com/example/")
            _persist_legacy_completed_job(
                job["job_id"],
                form_selection={
                    "form_type": "solo_talk",
                    "form_version": "1.0.0",
                    "presentation_mode": "digital_human",
                },
                content_fingerprint="content-123",
                segment_fingerprint="segments-123",
                timing_fingerprint="timing-123",
                generated_assets=_rerender_asset_fixture(),
                form_candidates=[
                    {
                        "form_type": "solo_talk",
                        "form_version": "1.0.0",
                        "presentation_modes": [{"mode": "digital_human", "available": True}],
                        "paid_asset_requirements": [
                            {"asset_type": "speech", "count": 1},
                            {"asset_type": "digital_human_presenter", "count": 1},
                        ],
                    }
                ],
                style_candidates=[{"style_id": "minimal_business", "paid_capabilities": []}],
            )
            ready = rerender_with_form(
                job["job_id"],
                {
                    "form_type": "solo_talk",
                    "form_version": "1.0.0",
                    "presentation_mode": "digital_human",
                    "style_id": "minimal_business",
                    "expected_asset_fingerprints": {
                        item["asset_id"]: item["asset_fingerprint"]
                        for item in _rerender_asset_fixture()
                    },
                },
            )

        self.assertEqual(ready["stage"], "FORM_RERENDER_READY")
        self.assertFalse(ready["confirmation_required"])

    def test_form_rerender_first_request_always_persists_immutable_analysis(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job = prepare_one_click_job("https://v.douyin.com/example/")
            _persist_legacy_completed_job(
                job["job_id"],
                form_selection={
                    "form_type": "solo_talk",
                    "form_version": "1.0.0",
                    "presentation_mode": "human",
                },
                content_fingerprint="content-123",
                segment_fingerprint="segments-123",
                timing_fingerprint="timing-123",
                generated_assets=_rerender_asset_fixture(),
                form_candidates=_server_rerender_candidates()[0],
                style_candidates=_server_rerender_candidates()[1],
            )
            selection = {
                "form_type": "solo_talk",
                "form_version": "1.0.0",
                "presentation_mode": "digital_human",
            }
            with patch(
                "app.one_click_jobs._execute_confirmed_incremental_paid_calls"
            ) as executor:
                waiting = rerender_with_form(
                    job["job_id"],
                    {**selection, "confirm_incremental_cost": True},
                )

        self.assertEqual(waiting["state"], "awaiting_form_rerender_confirmation")
        self.assertTrue(waiting["form_rerender_analysis_id"])
        self.assertTrue(waiting["form_rerender_analysis_digest"])
        executor.assert_not_called()

    def test_target_asset_plan_estimates_each_missing_paid_call_by_count(self) -> None:
        job = {
            "form_selection": {
                "form_type": "solo_talk",
                "form_version": "1.0.0",
                "presentation_mode": "human",
            },
            "content_fingerprint": "content-123",
            "segment_fingerprint": "segments-123",
            "timing_fingerprint": "timing-123",
            "generated_assets": [],
            "form_candidates": [
                {
                    "form_type": "solo_talk",
                    "form_version": "1.0.0",
                    "presentation_modes": [{"mode": "digital_human", "available": True}],
                    "paid_asset_requirements": [
                        {"asset_type": "speech", "count": 2},
                        {"asset_type": "digital_human_presenter", "count": 1},
                        {"asset_type": "scene", "count": 3},
                    ],
                }
            ],
        }

        result = analyze_form_asset_compatibility(
            job,
            {
                "form_type": "solo_talk",
                "form_version": "1.0.0",
                "presentation_mode": "digital_human",
            },
        )

        self.assertEqual(len(result["new_paid_calls"]), 6)
        self.assertEqual(
            {item["type"] for item in result["new_paid_calls"]},
            {"speech_generation", "digital_human_render", "scene_generation"},
        )
        self.assertTrue(
            all(
                item["call_id"]
                and item["count"] == 1
                and float(item["max_cost"]) > 0
                and item["provider_idempotency_key"]
                for item in result["new_paid_calls"]
            )
        )
        self.assertEqual(result["estimated_incremental_cost"]["amount"], "230.00")
        self.assertTrue(result["confirmation_required"])

    def test_style_only_requires_expected_asset_fingerprints_and_valid_independent_assets(
        self,
    ) -> None:
        job = {
            "form_selection": {
                "form_type": "solo_talk",
                "form_version": "1.0.0",
                "presentation_mode": "digital_human",
            },
            "content_fingerprint": "content-123",
            "segment_fingerprint": "segments-123",
            "timing_fingerprint": "timing-123",
            "generated_assets": [
                {
                    **_rerender_asset_fixture()[0],
                    "asset_fingerprint": "wrong-frozen",
                },
                _rerender_asset_fixture()[1],
                {
                    "asset_id": "render-1",
                    "asset_type": "render",
                    "asset_fingerprint": "render-sha",
                    "content_fingerprint": "content-123",
                    "segment_fingerprint": "segments-123",
                    "timing_fingerprint": "timing-123",
                },
                {
                    "asset_id": "fact-invalid",
                    "asset_type": "fact",
                    "asset_fingerprint": "fact-invalid-sha",
                    "valid": "false",
                    "authorized": True,
                },
                {
                    "asset_id": "source-unauthorized",
                    "asset_type": "source_media",
                    "asset_fingerprint": "source-unauthorized-sha",
                    "valid": True,
                    "authorized": False,
                },
                {
                    "asset_id": "auth-valid",
                    "asset_type": "authorization",
                    "asset_fingerprint": "auth-valid-sha",
                    "valid": True,
                    "authorized": True,
                },
            ],
            "form_candidates": _server_rerender_candidates()[0],
            "style_candidates": _server_rerender_candidates()[1],
        }

        result = analyze_form_asset_compatibility(
            job,
            {
                **job["form_selection"],
                "style_id": "minimal_business",
                "expected_asset_fingerprints": {
                    "frozen-1": "frozen-sha",
                    "speech-1": "speech-sha",
                    "render-1": "render-sha",
                },
            },
        )

        self.assertEqual(set(result["reusable_asset_ids"]), {"speech-1", "auth-valid"})
        self.assertTrue(
            {"frozen-1", "render-1", "fact-invalid", "source-unauthorized"}.issubset(
                set(result["invalidated_asset_ids"])
            )
        )

    def test_same_form_version_change_uses_conservative_migration(self) -> None:
        job = {
            "form_selection": {
                "form_type": "solo_talk",
                "form_version": "1.0.0",
                "presentation_mode": "digital_human",
            },
            "content_fingerprint": "content-123",
            "segment_fingerprint": "segments-123",
            "timing_fingerprint": "timing-123",
            "generated_assets": _rerender_asset_fixture(),
            "form_candidates": _server_rerender_candidates()[0],
            "style_candidates": _server_rerender_candidates()[1],
        }
        job["form_candidates"].append(
            {
                "form_type": "solo_talk",
                "form_version": "2.0.0",
                "presentation_modes": [{"mode": "digital_human", "available": True}],
                "paid_asset_requirements": [
                    {"asset_type": "speech", "count": 1},
                    {"asset_type": "digital_human_presenter", "count": 1},
                    {"asset_type": "scene", "count": 1},
                ],
            }
        )

        result = analyze_form_asset_compatibility(
            job,
            {
                "form_type": "solo_talk",
                "form_version": "2.0.0",
                "presentation_mode": "digital_human",
                "expected_asset_fingerprints": {
                    item["asset_id"]: item["asset_fingerprint"]
                    for item in _rerender_asset_fixture()
                },
            },
        )

        self.assertEqual(
            set(result["reusable_asset_ids"]), {"fact-1", "auth-1", "source-1"}
        )
        self.assertTrue(result["confirmation_required"])

    def test_cross_form_human_to_digital_human_uses_conservative_migration(
        self,
    ) -> None:
        job = {
            "form_selection": {
                "form_type": "ip_qa",
                "form_version": "1.0.0",
                "presentation_mode": "human",
            },
            "content_fingerprint": "content-123",
            "segment_fingerprint": "segments-123",
            "timing_fingerprint": "timing-123",
            "generated_assets": _rerender_asset_fixture(),
            "form_candidates": _server_rerender_candidates()[0],
            "style_candidates": _server_rerender_candidates()[1],
        }

        result = analyze_form_asset_compatibility(
            job,
            {
                "form_type": "vlog_process",
                "form_version": "1.0.0",
                "presentation_mode": "digital_human",
            },
        )

        self.assertEqual(
            set(result["reusable_asset_ids"]), {"fact-1", "auth-1", "source-1"}
        )
        self.assertEqual(
            set(result["invalidated_asset_ids"]),
            {"frozen-1", "speech-1", "presenter-1", "scene-1"},
        )
        self.assertEqual(
            {item["type"] for item in result["new_paid_calls"]},
            {"speech_generation", "digital_human_render", "scene_generation"},
        )
        self.assertEqual(result["estimated_incremental_cost"]["amount"], "150.00")
        self.assertTrue(result["confirmation_required"])

    def test_cross_form_digital_human_to_hybrid_uses_conservative_migration(
        self,
    ) -> None:
        job = {
            "form_selection": {
                "form_type": "ip_qa",
                "form_version": "1.0.0",
                "presentation_mode": "digital_human",
            },
            "content_fingerprint": "content-123",
            "segment_fingerprint": "segments-123",
            "timing_fingerprint": "timing-123",
            "generated_assets": _rerender_asset_fixture(),
            "form_candidates": _server_rerender_candidates()[0],
            "style_candidates": _server_rerender_candidates()[1],
        }

        result = analyze_form_asset_compatibility(
            job,
            {
                "form_type": "vlog_process",
                "form_version": "1.0.0",
                "presentation_mode": "hybrid",
            },
        )

        self.assertEqual(
            set(result["reusable_asset_ids"]), {"fact-1", "auth-1", "source-1"}
        )
        self.assertEqual(
            set(result["invalidated_asset_ids"]),
            {"frozen-1", "speech-1", "presenter-1", "scene-1"},
        )
        self.assertEqual(
            {item["type"] for item in result["new_paid_calls"]},
            {"speech_generation", "digital_human_render", "scene_generation"},
        )
        self.assertEqual(result["estimated_incremental_cost"]["amount"], "150.00")
        self.assertTrue(result["confirmation_required"])

    def test_style_only_asset_compatibility_reuses_frozen_speech_presenter_and_scene(
        self,
    ) -> None:
        job = {
            "form_selection": {
                "form_type": "solo_talk",
                "form_version": "1.0.0",
                "presentation_mode": "digital_human",
            },
            "content_fingerprint": "content-123",
            "segment_fingerprint": "segments-123",
            "timing_fingerprint": "timing-123",
            "generated_assets": _rerender_asset_fixture(),
            "form_candidates": _server_rerender_candidates()[0],
            "style_candidates": _server_rerender_candidates()[1],
        }

        result = analyze_form_asset_compatibility(
            job,
            {
                **job["form_selection"],
                "style_id": "minimal_business",
                "expected_asset_fingerprints": {
                    item["asset_id"]: item["asset_fingerprint"]
                    for item in _rerender_asset_fixture()
                },
            },
        )

        self.assertEqual(
            set(result),
            {
                "reusable_asset_ids",
                "invalidated_asset_ids",
                "new_paid_calls",
                "estimated_incremental_cost",
                "confirmation_required",
            },
        )
        self.assertEqual(
            result["reusable_asset_ids"],
            ["frozen-1", "speech-1", "presenter-1", "scene-1", "fact-1", "auth-1", "source-1"],
        )
        self.assertEqual(result["invalidated_asset_ids"], [])
        self.assertEqual(result["new_paid_calls"], [])
        self.assertFalse(result["confirmation_required"])

    def test_solo_talk_to_ip_qa_invalidates_generated_speech_and_presenter_without_calling_provider(
        self,
    ) -> None:
        job = {
            "form_selection": {
                "form_type": "solo_talk",
                "form_version": "1.0.0",
                "presentation_mode": "digital_human",
            },
            "content_fingerprint": "content-123",
            "segment_fingerprint": "segments-123",
            "timing_fingerprint": "timing-123",
            "generated_assets": _rerender_asset_fixture(),
            "form_candidates": _server_rerender_candidates()[0],
            "style_candidates": _server_rerender_candidates()[1],
        }

        with patch("app.one_click_jobs.render_digital_human") as paid_provider:
            result = analyze_form_asset_compatibility(
                job,
                {
                    "form_type": "ip_qa",
                    "form_version": "1.0.0",
                    "presentation_mode": "digital_human",
                    "content_fingerprint": "content-123",
                    "segment_fingerprint": "segments-changed",
                    "timing_fingerprint": "timing-changed",
                    "expected_asset_fingerprints": {
                        item["asset_id"]: item["asset_fingerprint"]
                        for item in _rerender_asset_fixture()
                    },
                },
            )

        self.assertTrue(result["confirmation_required"])
        self.assertTrue(result["new_paid_calls"])
        self.assertTrue(
            {"speech-1", "presenter-1"}.issubset(
                set(result["invalidated_asset_ids"])
            )
        )
        self.assertEqual(
            set(result["reusable_asset_ids"]), {"frozen-1", "fact-1", "auth-1", "source-1"}
        )
        paid_provider.assert_not_called()

    def test_form_rerender_persists_analysis_and_requires_accepted_cost_ceiling(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job = prepare_one_click_job("https://v.douyin.com/example/")
            _persist_legacy_completed_job(
                job["job_id"],
                form_selection={
                    "form_type": "solo_talk",
                    "form_version": "1.0.0",
                    "presentation_mode": "digital_human",
                },
                content_fingerprint="content-123",
                segment_fingerprint="segments-123",
                timing_fingerprint="timing-123",
                generated_assets=_rerender_asset_fixture(),
                form_candidates=_server_rerender_candidates()[0],
                style_candidates=_server_rerender_candidates()[1],
            )
            change = {
                "form_type": "ip_qa",
                "form_version": "1.0.0",
                "presentation_mode": "digital_human",
                "content_fingerprint": "content-123",
                "segment_fingerprint": "segments-changed",
                "timing_fingerprint": "timing-changed",
                "expected_asset_fingerprints": {
                    item["asset_id"]: item["asset_fingerprint"]
                    for item in _rerender_asset_fixture()
                },
            }
            waiting = rerender_with_form(job["job_id"], change)
            stored = json.loads(
                (Path(temp) / job["job_id"] / "asset_compatibility.json").read_text(
                    encoding="utf-8"
                )
            )
            with self.assertRaisesRegex(ValueError, "费用上限"):
                rerender_with_form(
                    job["job_id"],
                    {
                        **change,
                        "analysis_id": waiting["form_rerender_analysis_id"],
                        "confirm_incremental_cost": True,
                        "accepted_incremental_cost_ceiling": 0,
                    },
                )

        self.assertEqual(waiting["state"], "awaiting_form_rerender_confirmation")
        self.assertEqual(stored["analysis"], waiting["asset_compatibility"])
        self.assertTrue(waiting["confirmation_required"])

    def test_confirmed_form_rerender_paid_execution_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job = prepare_one_click_job("https://v.douyin.com/example/")
            _persist_legacy_completed_job(
                job["job_id"],
                form_selection={
                    "form_type": "solo_talk",
                    "form_version": "1.0.0",
                    "presentation_mode": "human",
                },
                content_fingerprint="content-123",
                segment_fingerprint="segments-123",
                timing_fingerprint="timing-123",
                generated_assets=_rerender_asset_fixture(),
                form_candidates=_server_rerender_candidates()[0],
                style_candidates=_server_rerender_candidates()[1],
            )
            change = {
                "form_type": "solo_talk",
                "form_version": "1.0.0",
                "presentation_mode": "digital_human",
                "content_fingerprint": "content-123",
                "segment_fingerprint": "segments-123",
                "timing_fingerprint": "timing-123",
                "expected_asset_fingerprints": {
                    item["asset_id"]: item["asset_fingerprint"]
                    for item in _rerender_asset_fixture()
                },
            }
            waiting = rerender_with_form(job["job_id"], change)
            confirmation = {
                **change,
                "analysis_id": waiting["form_rerender_analysis_id"],
                "confirm_incremental_cost": True,
                "accepted_incremental_cost_ceiling": waiting[
                    "asset_compatibility"
                ]["estimated_incremental_cost"]["amount"],
            }
            with patch(
                "app.one_click_jobs._dispatch_incremental_paid_call",
                return_value={
                    "state": "submitted",
                    "provider_receipt_id": "receipt-existing",
                },
            ) as paid_execution:
                first = rerender_with_form(job["job_id"], confirmation)
                first_submission_count = paid_execution.call_count
                second = rerender_with_form(job["job_id"], confirmation)

        self.assertEqual(first["rerender_idempotency_key"], second["rerender_idempotency_key"])
        self.assertGreater(first_submission_count, 0)
        self.assertEqual(paid_execution.call_count, first_submission_count)

    def test_form_rerender_exact_dispatching_replay_recovers_current_analysis_outbox(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job = prepare_one_click_job("https://v.douyin.com/example/")
            _persist_legacy_completed_job(
                job["job_id"],
                form_selection={
                    "form_type": "solo_talk",
                    "form_version": "1.0.0",
                    "presentation_mode": "human",
                },
                content_fingerprint="content-123",
                segment_fingerprint="segments-123",
                timing_fingerprint="timing-123",
                generated_assets=_rerender_asset_fixture(),
                form_candidates=_server_rerender_candidates()[0],
                style_candidates=_server_rerender_candidates()[1],
            )
            change = {
                "form_type": "solo_talk",
                "form_version": "1.0.0",
                "presentation_mode": "digital_human",
                "content_fingerprint": "content-123",
                "segment_fingerprint": "segments-123",
                "timing_fingerprint": "timing-123",
                "expected_asset_fingerprints": {
                    item["asset_id"]: item["asset_fingerprint"]
                    for item in _rerender_asset_fixture()
                },
            }
            waiting = rerender_with_form(job["job_id"], change)
            confirmation = {
                **change,
                "analysis_id": waiting["form_rerender_analysis_id"],
                "confirm_incremental_cost": True,
                "accepted_incremental_cost_ceiling": waiting[
                    "asset_compatibility"
                ]["estimated_incremental_cost"]["amount"],
            }
            with patch.dict(one_click_jobs.PAID_CALL_ADAPTERS, {}, clear=True):
                dispatching = rerender_with_form(job["job_id"], confirmation)

            analysis_id = waiting["form_rerender_analysis_id"]
            current_outbox = one_click_jobs._outbox_dir(job["job_id"], analysis_id)
            current_entries = [
                json.loads(path.read_text(encoding="utf-8"))
                for path in current_outbox.glob("*.json")
            ]
            self.assertTrue(current_entries)
            self.assertTrue(
                all(
                    entry.get("state") == "pending"
                    and entry.get("adapter_required") is True
                    for entry in current_entries
                )
            )

            current_calls = list(dispatching["incremental_paid_calls"])
            historical_outbox = one_click_jobs._outbox_dir(
                job["job_id"], "analysis-historical"
            )
            (historical_outbox / "call-historical.json").write_text(
                json.dumps(
                    {
                        "state": "pending",
                        "analysis_id": "analysis-historical",
                        "call": {
                            "call_id": "call-historical",
                            "type": current_calls[0]["type"],
                            "count": 1,
                            "max_cost": "0.01",
                            "provider_idempotency_key": "provider-historical",
                        },
                    }
                ),
                encoding="utf-8",
            )
            provider_keys: list[str] = []

            def adapter(call: dict[str, object], provider_key: str) -> dict[str, str]:
                provider_keys.append(provider_key)
                return {"provider_receipt_id": f"receipt-{call['call_id']}"}

            adapters = {call["type"]: adapter for call in current_calls}
            with patch.dict(one_click_jobs.PAID_CALL_ADAPTERS, adapters, clear=True):
                recovered = rerender_with_form(job["job_id"], confirmation)
            reloaded = one_click_jobs.load_one_click_job(
                job["job_id"], include_render=False
            )

        self.assertEqual(recovered["stage"], "FORM_RERENDER_SUBMITTED")
        self.assertEqual(recovered["stage"], reloaded["stage"])
        self.assertEqual(recovered["state"], reloaded["state"])
        self.assertCountEqual(
            provider_keys,
            [call["provider_idempotency_key"] for call in current_calls],
        )
        self.assertNotIn("provider-historical", provider_keys)


def _form_qa_fixture(
    profile: str = "solo_talk_v1",
    *,
    presentation_mode: str = "human",
) -> tuple[dict, dict, dict]:
    form_type = profile.removesuffix("_v1")
    content_fingerprint = "content-fingerprint-v1"
    confirmed_selection = {
        "form_id": profile,
        "form_type": form_type,
        "form_version": "1.0.0",
        "presentation_mode": presentation_mode,
        "selection_id": f"selection-{profile}",
        "idempotency_key": f"idempotency-{profile}",
    }
    director_plan = {
        "form_id": profile,
        "form_type": form_type,
        "form_version": "1.0.0",
        "presentation_mode": presentation_mode,
        "qa_profile": profile,
        "style_id": "dense_ip_talk",
        "style_version": "1.0.0",
        "human_presenter_subject": "human-presenter-001",
        "shots": [
            {
                "shot_id": "shot-001",
                "source_segment_ids": ["line-001"],
                "fact_asset_ids": ["fact-001"],
            }
        ],
        "media_bindings": [
            {
                "asset_id": "evidence-001",
                "source_type": "real",
                "usage_role": "real_evidence",
                "authorization_refs": ["auth-source-001"],
            }
        ],
    }
    render_artifacts = {
        "evidence_assets": [
            {
                "asset_id": "evidence-001",
                "generated_by_ai": False,
                "used_as_real_evidence": True,
            }
        ],
        "paid_calls": [],
        "artifact_fingerprint": "render-artifact-v1",
    }
    profile_evidence = {
        "schema_version": "form-qa-profile-evidence-v1",
        "hook_timing_confirmed": True,
        "approved_subtitles": True,
        "semantic_overlays_confirmed": True,
        "presenter_quality_confirmed": True,
        "presenter_rights_confirmed": True,
        "question_sources_confirmed": True,
        "one_to_one_answer_mapping": True,
        "no_fabricated_identity_chat_feedback": True,
        "chronological_process_confirmed": True,
        "key_nodes_covered": True,
        "ai_site_representation_present": False,
        "privacy_reviewed": True,
        "comparable_conditions_confirmed": True,
        "fact_traceability_confirmed": True,
        "outcome_guarantee_present": False,
        "anonymization_complete": True,
        "case_ai_evidence_present": False,
    }
    context = {
        "confirmed_form_selection": confirmed_selection,
        "content_fingerprint": content_fingerprint,
        "digital_human_subject": "presenter-001",
        "human_presenter_subject": "human-presenter-001",
        "audit_evidence": {
            "schema_version": "form-qa-audit-v1",
            "approved_source_segment_ids": ["line-001"],
            "approved_fact_source_refs": ["source-001"],
            "required_fact_asset_ids": ["fact-001"],
            "fact_assets": [
                {
                    "fact_asset_id": "fact-001",
                    "confirmed": True,
                    "source_refs": ["source-001"],
                }
            ],
            "required_authorizations": [
                {
                    "authorization_type": "source_media",
                    "subject_id": "evidence-001",
                    "scope": "single_video",
                }
            ],
            "authorization_records": [
                {
                    "authorization_ref": "auth-source-001",
                    "authorization_type": "source_media",
                    "subject_id": "evidence-001",
                    "scope": "single_video",
                    "valid": True,
                },
                {
                    "authorization_ref": "auth-portrait-001",
                    "authorization_type": "portrait",
                    "subject_id": "presenter-001",
                    "scope": "digital_human",
                    "valid": True,
                },
                {
                    "authorization_ref": "auth-voice-001",
                    "authorization_type": "voice",
                    "subject_id": "presenter-001",
                    "scope": "digital_human",
                    "valid": True,
                },
                {
                    "authorization_ref": "auth-human-portrait-001",
                    "authorization_type": "portrait",
                    "subject_id": "human-presenter-001",
                    "scope": "single_video",
                    "valid": True,
                },
            ],
            "media_bindings": [
                {
                    "asset_id": "evidence-001",
                    "source_type": "real",
                    "usage_role": "real_evidence",
                    "authorization_refs": ["auth-source-001"],
                }
            ],
            "paid_call_ledger": [],
            "subtitle_alignment": {
                "confirmed": True,
                "content_fingerprint": content_fingerprint,
            },
            "profile_evidence": profile_evidence,
        },
        # Legacy booleans remain intentionally safe so tests prove the new
        # authoritative evidence is used instead of these caller assertions.
        "facts_confirmed": True,
        "authorizations_complete": True,
        "digital_human_authorization_confirmed": True,
        "subtitle_alignment_confirmed": True,
        "expected_form_id": profile,
        "expected_form_version": "1.0.0",
        "paid_calls_confirmed": True,
        "hook_timing_confirmed": True,
        "approved_subtitles": True,
        "semantic_overlays_confirmed": True,
        "presenter_quality_confirmed": True,
        "presenter_rights_confirmed": True,
        "question_sources_confirmed": True,
        "one_to_one_answer_mapping": True,
        "no_fabricated_identity_chat_feedback": True,
        "chronological_process_confirmed": True,
        "key_nodes_covered": True,
        "ai_site_representation_present": False,
        "privacy_reviewed": True,
        "comparable_conditions_confirmed": True,
        "fact_traceability_confirmed": True,
        "outcome_guarantee_present": False,
        "anonymization_complete": True,
        "case_ai_evidence_present": False,
    }
    return director_plan, render_artifacts, context


_TASK8_4_FROZEN_SCRIPT = "已冻结且完成对齐的脚本片段。"
_TASK8_4_ALIGNED_SEGMENTS = [
    {
        "segment_id": "line-001",
        "approved_text": _TASK8_4_FROZEN_SCRIPT,
        "approved": True,
        "aligned": True,
        "content_fingerprint": "content-fingerprint-v1",
    }
]
_TASK8_4_FACT_ASSETS = [
    {
        "fact_asset_id": "fact-001",
        "confirmed": True,
        "source_refs": ["source-001"],
        "source_fingerprint": "sha256:fact-source-001",
        "version": "fact-v1",
        "content_fingerprint": "content-fingerprint-v1",
    }
]


def _persist_task8_4_upstream_sources(job_id: str) -> None:
    review_ref, fact_refs, _, _ = _write_task8_5_authoritative_store(job_id)
    one_click_jobs.persist_form_qa_source_authority(
        job_id,
        content_review_ref=review_ref,
        fact_asset_refs=fact_refs,
    )


def _bind_form_qa_fixture_to_current_generation(
    job_id: str,
    director_plan: dict,
    render_artifacts: dict,
) -> str:
    from app.form_contracts import AuthorityManifest

    store = one_click_jobs._form_state_store(job_id)
    generation = store.register_authority_manifest(
        job_id,
        AuthorityManifest("ip-v1", ("fact-v1",), (), ("script-v1",)),
    )
    director_plan["generation_id"] = generation.generation_id
    render_artifacts["generation_id"] = generation.generation_id
    return generation.generation_id


def _seed_form_qa_job(
    profile: str = "solo_talk_v1",
    *,
    presentation_mode: str = "human",
) -> tuple[dict, dict, dict, dict]:
    director_plan, render_artifacts, context = _form_qa_fixture(
        profile, presentation_mode=presentation_mode
    )
    job = prepare_one_click_job("https://v.douyin.com/example/")
    selection = dict(context["confirmed_form_selection"])
    authorization_records = list(
        context["audit_evidence"]["authorization_records"]
    )
    one_click_jobs.update_one_click_job(
        job["job_id"],
        state="running",
        stage="hyperframes_qa",
        form_selection=selection,
        style_selection={"style_id": "dense_ip_talk", "style_version": "1.0.0"},
        content_confirmed_fingerprint=context["content_fingerprint"],
        script_fingerprint=context["content_fingerprint"],
        content_revision=1,
        fact_asset_ids=["fact-001"],
        authorization_refs=[
            item["authorization_ref"] for item in authorization_records
        ],
        available_assets=authorization_records,
        evidence_assets=list(render_artifacts["evidence_assets"]),
        incremental_paid_calls=list(render_artifacts["paid_calls"]),
        digital_human_subject=context["digital_human_subject"],
        human_presenter_subject=context["human_presenter_subject"],
        form_qa_context=json.loads(json.dumps(context)),
    )
    _persist_task8_4_upstream_sources(job["job_id"])
    _bind_form_qa_fixture_to_current_generation(
        job["job_id"], director_plan, render_artifacts
    )
    return job, director_plan, render_artifacts, context


def _seed_task8_2b_job(
    *,
    profile: str = "solo_talk_v1",
    presentation_mode: str = "hybrid",
) -> tuple[dict, dict, dict, dict]:
    job, director_plan, render_artifacts, caller_context = _seed_form_qa_job(
        profile, presentation_mode=presentation_mode
    )
    director_plan["style_version"] = "1.0.0"
    director_plan["human_presenter_subject"] = "human-presenter-001"
    director_plan["media_bindings"] = [
        {
            "asset_id": "evidence-001",
            "source_type": "real",
            "usage_role": "real_evidence",
            "subject_id": "evidence-001",
            "authorization_refs": ["auth-source-001"],
        },
        {
            "asset_id": "human-presenter-video-001",
            "source_type": "real",
            "usage_role": "presenter",
            "subject_id": "human-presenter-001",
            "authorization_refs": ["auth-human-portrait-001"],
        },
    ]
    render_artifacts["evidence_assets"] = [
        {
            "asset_id": binding["asset_id"],
            "generated_by_ai": False,
            "used_as_real_evidence": binding["usage_role"] == "real_evidence",
        }
        for binding in director_plan["media_bindings"]
    ]
    caller_audit = caller_context["audit_evidence"]
    caller_audit["media_bindings"] = json.loads(
        json.dumps(director_plan["media_bindings"])
    )
    caller_audit["required_authorizations"].append(
        {
            "authorization_type": "portrait",
            "subject_id": "human-presenter-001",
            "scope": "single_video",
        }
    )
    caller_audit["authorization_records"].append(
        {
            "authorization_ref": "auth-human-portrait-001",
            "authorization_type": "portrait",
            "subject_id": "human-presenter-001",
            "scope": "single_video",
            "valid": True,
        }
    )
    persisted_context = json.loads(json.dumps(caller_context))
    persisted_context["human_presenter_subject"] = "human-presenter-001"
    authorization_assets = [
        {
            "asset_id": "authorization-source-001",
            "authorization_ref": "auth-source-001",
            "authorization_type": "source_media",
            "subject_id": "evidence-001",
            "scope": "single_video",
            "valid": True,
        },
        {
            "asset_id": "authorization-human-portrait-001",
            "authorization_ref": "auth-human-portrait-001",
            "authorization_type": "portrait",
            "subject_id": "human-presenter-001",
            "scope": "single_video",
            "valid": True,
        },
        {
            "asset_id": "authorization-digital-portrait-001",
            "authorization_ref": "auth-portrait-001",
            "authorization_type": "portrait",
            "subject_id": "presenter-001",
            "scope": "digital_human",
            "valid": True,
        },
        {
            "asset_id": "authorization-digital-voice-001",
            "authorization_ref": "auth-voice-001",
            "authorization_type": "voice",
            "subject_id": "presenter-001",
            "scope": "digital_human",
            "valid": True,
        },
    ]
    one_click_jobs.update_one_click_job(
        job["job_id"],
        digital_human_subject="presenter-001",
        human_presenter_subject="human-presenter-001",
        available_assets=authorization_assets,
        authorization_refs=[
            "auth-source-001",
            "auth-human-portrait-001",
            "auth-portrait-001",
            "auth-voice-001",
        ],
        form_qa_context=persisted_context,
        evidence_assets=list(render_artifacts["evidence_assets"]),
    )
    return job, director_plan, render_artifacts, caller_context


def _persist_task8_3c_paid_authority(
    job_id: str,
    *,
    analysis_id: str,
    calls: list[dict],
    confirmations: list[dict] | None = None,
    provider_updates: dict | None = None,
) -> dict:
    current = load_one_click_job(job_id, include_render=False)
    target_selection = {
        **dict(current["form_selection"]),
        **dict(current["style_selection"]),
    }
    analysis_digest = "sha256:task8-3c-current-analysis"
    scope = {
        "analysis_id": analysis_id,
        "analysis_digest": analysis_digest,
        "selection_digest": one_click_jobs._form_qa_digest(target_selection),
    }
    scoped_confirmations = []
    for index, item in enumerate(confirmations or []):
        record = json.loads(json.dumps(item))
        record.setdefault("analysis_id", scope["analysis_id"])
        record.setdefault("analysis_digest", scope["analysis_digest"])
        record.setdefault("selection_digest", scope["selection_digest"])
        record.setdefault("revision", index + 1)
        record.setdefault(
            "confirmed_at", f"2026-08-02T00:00:{index:02d}+08:00"
        )
        scoped_confirmations.append(record)
    one_click_jobs.update_one_click_job(
        job_id,
        form_rerender_analysis_id=analysis_id,
        form_rerender_analysis_digest=analysis_digest,
        form_rerender_target_selection=target_selection,
        incremental_paid_calls=json.loads(json.dumps(calls)),
        paid_call_confirmation_ledger=scoped_confirmations,
        **dict(provider_updates or {}),
    )
    return scope


def _persist_task8_3b_source_authority(job_id: str) -> dict:
    return one_click_jobs.persist_form_qa_source_authority(
        job_id,
        content_review_ref="content-review-task8-5",
        fact_asset_refs=["fact-001"],
    )


def _review_task8_4_paid_confirmations(confirmations: list[dict]) -> dict:
    job, director_plan, render_artifacts, caller_context = _seed_task8_2b_job()
    analysis_id = "analysis-task8-4-current"
    call = {
        "call_id": "call-task8-4",
        "type": "scene_generation",
        "provider_idempotency_key": "provider-task8-4",
    }
    scope = _persist_task8_3c_paid_authority(
        job["job_id"],
        analysis_id=analysis_id,
        calls=[call],
        confirmations=confirmations,
    )
    outbox = one_click_jobs._outbox_dir(job["job_id"], analysis_id)
    (outbox / "call-task8-4.json").write_text(
        json.dumps(
            {
                "state": "submitted",
                "analysis_id": analysis_id,
                "analysis_scope": scope,
                "call": call,
                "receipt": {"provider_receipt_id": "receipt-task8-4"},
            }
        ),
        encoding="utf-8",
    )
    return one_click_jobs.persist_form_qa_review(
        job["job_id"], director_plan, render_artifacts, caller_context
    )


def _write_task8_5_authoritative_store(
    job_id: str,
    *,
    content_review_ref: str = "content-review-task8-5",
    content_review_version: str = "content-review-v1",
    content_review_source_fingerprint: str = "sha256:content-review-source-v1",
    fact_version: str = "fact-v1",
    fact_source_fingerprint: str = "sha256:fact-source-001",
) -> tuple[str, list[str], Path, Path]:
    root = one_click_jobs.status_path(job_id).parent
    content_review_dir = root / "content_review"
    fact_asset_dir = root / "fact_assets"
    content_review_dir.mkdir(parents=True, exist_ok=True)
    fact_asset_dir.mkdir(parents=True, exist_ok=True)

    content_review = {
        "content_review_ref": content_review_ref,
        "version": content_review_version,
        "source_fingerprint": content_review_source_fingerprint,
        "content_fingerprint": "content-fingerprint-v1",
        "approved_script": _TASK8_4_FROZEN_SCRIPT,
        "aligned_script_segments": json.loads(
            json.dumps(_TASK8_4_ALIGNED_SEGMENTS)
        ),
    }
    content_review["record_digest"] = one_click_jobs._form_qa_digest(content_review)
    content_review_path = content_review_dir / f"{content_review_ref}.json"
    content_review_path.write_text(
        json.dumps(content_review, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    fact_asset = json.loads(json.dumps(_TASK8_4_FACT_ASSETS[0]))
    fact_asset.update(
        {
            "version": fact_version,
            "source_fingerprint": fact_source_fingerprint,
        }
    )
    fact_asset["record_digest"] = one_click_jobs._form_qa_digest(fact_asset)
    fact_asset_path = fact_asset_dir / "fact-001.json"
    fact_asset_path.write_text(
        json.dumps(fact_asset, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return content_review_ref, ["fact-001"], content_review_path, fact_asset_path


def _seed_task8_5_authoritative_job() -> tuple[dict, dict, dict, dict, Path, Path]:
    director_plan, render_artifacts, context = _form_qa_fixture()
    job = prepare_one_click_job("https://v.douyin.com/example/")
    authorization_records = list(context["audit_evidence"]["authorization_records"])
    one_click_jobs.update_one_click_job(
        job["job_id"],
        state="running",
        stage="hyperframes_qa",
        form_selection=dict(context["confirmed_form_selection"]),
        style_selection={"style_id": "dense_ip_talk", "style_version": "1.0.0"},
        content_confirmed_fingerprint=context["content_fingerprint"],
        script_fingerprint=context["content_fingerprint"],
        content_revision=1,
        fact_asset_ids=["fact-001"],
        authorization_refs=[
            item["authorization_ref"] for item in authorization_records
        ],
        available_assets=authorization_records,
        evidence_assets=list(render_artifacts["evidence_assets"]),
        incremental_paid_calls=list(render_artifacts["paid_calls"]),
        digital_human_subject=context["digital_human_subject"],
        human_presenter_subject=context["human_presenter_subject"],
        form_qa_context=json.loads(json.dumps(context)),
    )
    review_ref, fact_refs, review_path, fact_path = (
        _write_task8_5_authoritative_store(job["job_id"])
    )
    one_click_jobs.persist_form_qa_source_authority(
        job["job_id"],
        content_review_ref=review_ref,
        fact_asset_refs=fact_refs,
    )
    _bind_form_qa_fixture_to_current_generation(
        job["job_id"], director_plan, render_artifacts
    )
    return job, director_plan, render_artifacts, context, review_path, fact_path


class FormSpecificQATests(unittest.TestCase):
    def test_task8_5_common_save_cannot_first_inject_self_consistent_authority(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job = prepare_one_click_job("https://v.douyin.com/example/")
            forged = load_one_click_job(job["job_id"], include_render=False)
            forged["approved_script"] = _TASK8_4_FROZEN_SCRIPT
            forged["form_qa_aligned_script_source"] = {
                "content_fingerprint": "content-fingerprint-v1",
                "aligned_script_segments": json.loads(
                    json.dumps(_TASK8_4_ALIGNED_SEGMENTS)
                ),
            }
            forged["form_qa_fact_asset_source"] = {
                "content_fingerprint": "content-fingerprint-v1",
                "fact_assets": json.loads(json.dumps(_TASK8_4_FACT_ASSETS)),
            }
            forged["form_qa_source_authority"] = {
                "schema_version": "form-qa-source-authority-v1",
                "content_fingerprint": "content-fingerprint-v1",
                "approved_script_segments": json.loads(
                    json.dumps(_TASK8_4_ALIGNED_SEGMENTS)
                ),
                "fact_assets": json.loads(json.dumps(_TASK8_4_FACT_ASSETS)),
            }

            with self.assertRaisesRegex(ValueError, "来源|权威|只读|受保护"):
                one_click_jobs.save_one_click_job(forged)

    def test_task8_5_authority_entry_rejects_missing_or_forged_store_refs(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job = prepare_one_click_job("https://v.douyin.com/example/")
            one_click_jobs.update_one_click_job(
                job["job_id"],
                content_confirmed_fingerprint="content-fingerprint-v1",
                script_fingerprint="content-fingerprint-v1",
                fact_asset_ids=["fact-001"],
            )

            with self.assertRaisesRegex(ValueError, "存储|引用|权威|不存在"):
                one_click_jobs.persist_form_qa_source_authority(
                    job["job_id"],
                    content_review_ref="forged-review",
                    fact_asset_refs=["fact-001"],
                )

    def test_task8_5_persisted_upstream_records_establish_authority_and_pass_qa(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job, plan, artifacts, context, _, _ = _seed_task8_5_authoritative_job()

            reviewed = one_click_jobs.persist_form_qa_review(
                job["job_id"], plan, artifacts, context
            )

        self.assertTrue(reviewed["form_qa"]["passed"])
        self.assertNotIn("unconfirmed_fact", reviewed["blocking_issues"])

    def test_task8_5_upstream_change_invalidates_qa_and_stale_completion(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job, plan, artifacts, context, review_path, _ = (
                _seed_task8_5_authoritative_job()
            )
            initial = one_click_jobs.persist_form_qa_review(
                job["job_id"], plan, artifacts, context
            )
            self.assertTrue(initial["form_qa"]["passed"])

            changed = json.loads(review_path.read_text(encoding="utf-8"))
            changed["version"] = "content-review-v2"
            changed["source_fingerprint"] = "sha256:content-review-source-v2"
            changed.pop("record_digest")
            changed["record_digest"] = one_click_jobs._form_qa_digest(changed)
            review_path.write_text(
                json.dumps(changed, ensure_ascii=False, indent=2), encoding="utf-8"
            )

            with self.assertRaisesRegex(ValueError, "QA|来源|失效|摘要|变化"):
                one_click_jobs.complete_after_form_review(
                    job["job_id"], approved_by="reviewer-task8-5"
                )
            rerun = one_click_jobs.persist_form_qa_review(
                job["job_id"], plan, artifacts, context
            )

        self.assertFalse(rerun["form_qa"]["passed"])
        self.assertIn("unconfirmed_fact", rerun["blocking_issues"])

    def test_task8_5_cross_timezone_latest_revocation_blocks_paid_call(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            reviewed = _review_task8_4_paid_confirmations(
                [
                    {
                        "call_id": "call-task8-4",
                        "user_confirmed": True,
                        "state": "submitted",
                        "revision": 7,
                        "confirmed_at": "2026-08-02T10:00:00+08:00",
                    },
                    {
                        "call_id": "call-task8-4",
                        "user_confirmed": False,
                        "state": "revoked",
                        "revision": 7,
                        "confirmed_at": "2026-08-02T03:00:00+00:00",
                    },
                ]
            )

        self.assertIn("unconfirmed_paid_call", reviewed["blocking_issues"])

    def test_task8_5_naive_paid_confirmation_timestamp_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            reviewed = _review_task8_4_paid_confirmations(
                [
                    {
                        "call_id": "call-task8-4",
                        "user_confirmed": True,
                        "state": "submitted",
                        "revision": 1,
                        "confirmed_at": "2026-08-02T03:00:00",
                    }
                ]
            )

        self.assertIn("unconfirmed_paid_call", reviewed["blocking_issues"])

    def test_task8_5_same_utc_instant_conflict_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            reviewed = _review_task8_4_paid_confirmations(
                [
                    {
                        "call_id": "call-task8-4",
                        "user_confirmed": True,
                        "state": "submitted",
                        "revision": 4,
                        "confirmed_at": "2026-08-02T10:00:00+08:00",
                    },
                    {
                        "call_id": "call-task8-4",
                        "user_confirmed": False,
                        "state": "revoked",
                        "revision": 4,
                        "confirmed_at": "2026-08-02T02:00:00+00:00",
                    },
                ]
            )

        self.assertIn("unconfirmed_paid_call", reviewed["blocking_issues"])

    def test_task8_4_rejects_synchronized_forged_script_source(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job, _, _, _ = _seed_form_qa_job()
            forged_segments = json.loads(json.dumps(_TASK8_4_ALIGNED_SEGMENTS))
            forged_segments[0]["approved_text"] = "同步伪造的脚本片段。"

            with self.assertRaisesRegex(ValueError, "脚本|来源|权威"):
                one_click_jobs.persist_form_qa_source_authority(
                    job["job_id"],
                    content_fingerprint="content-fingerprint-v1",
                    aligned_script_segments=forged_segments,
                    fact_assets=json.loads(json.dumps(_TASK8_4_FACT_ASSETS)),
                )

    def test_task8_4_rejects_synchronized_forged_fact_source(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job, _, _, _ = _seed_form_qa_job()
            forged_facts = json.loads(json.dumps(_TASK8_4_FACT_ASSETS))
            forged_facts[0].update(
                {
                    "source_refs": ["source-forged"],
                    "source_fingerprint": "sha256:forged",
                }
            )

            with self.assertRaisesRegex(ValueError, "事实|来源|权威"):
                one_click_jobs.persist_form_qa_source_authority(
                    job["job_id"],
                    content_fingerprint="content-fingerprint-v1",
                    aligned_script_segments=json.loads(
                        json.dumps(_TASK8_4_ALIGNED_SEGMENTS)
                    ),
                    fact_assets=forged_facts,
                )

    def test_task8_4_blocks_ai_artifact_claimed_as_real_without_binding(self) -> None:
        plan, artifacts, context = _form_qa_fixture()
        plan["media_bindings"] = []
        context["audit_evidence"]["media_bindings"] = []
        artifacts["evidence_assets"] = [
            {
                "asset_id": "ai-evidence-without-binding",
                "generated_by_ai": True,
                "used_as_real_evidence": True,
            }
        ]

        report = one_click_jobs.run_form_qa(plan, artifacts, context)

        self.assertIn("ai_used_as_real_evidence", report["blocking_issues"])

    def test_task8_4_allows_video_with_no_fact_requirements(self) -> None:
        plan, artifacts, context = _form_qa_fixture()
        plan["shots"][0]["fact_asset_ids"] = []
        audit = context["audit_evidence"]
        audit["required_fact_asset_ids"] = []
        audit["approved_fact_source_refs"] = []
        audit["fact_assets"] = []
        context["_current_fact_asset_ids"] = []

        report = one_click_jobs.run_form_qa(plan, artifacts, context)

        self.assertNotIn("unconfirmed_fact", report["blocking_issues"])

    def test_task8_4_old_analysis_confirmation_cannot_authorize_current_call(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            reviewed = _review_task8_4_paid_confirmations(
                [
                    {
                        "call_id": "call-task8-4",
                        "user_confirmed": True,
                        "state": "submitted",
                        "analysis_id": "analysis-old",
                        "analysis_digest": "sha256:old-analysis",
                        "selection_digest": "sha256:old-selection",
                        "revision": 99,
                        "confirmed_at": "2026-08-02T23:59:59+08:00",
                    }
                ]
            )

        self.assertIn("unconfirmed_paid_call", reviewed["blocking_issues"])

    def test_task8_4_newer_revocation_overrides_current_confirmation(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            reviewed = _review_task8_4_paid_confirmations(
                [
                    {
                        "call_id": "call-task8-4",
                        "user_confirmed": True,
                        "state": "submitted",
                        "revision": 1,
                        "confirmed_at": "2026-08-02T00:00:00+08:00",
                    },
                    {
                        "call_id": "call-task8-4",
                        "user_confirmed": False,
                        "state": "revoked",
                        "revision": 2,
                        "confirmed_at": "2026-08-02T00:01:00+08:00",
                    },
                ]
            )

        self.assertIn("unconfirmed_paid_call", reviewed["blocking_issues"])

    def test_task8_4_same_revision_timestamp_conflict_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            reviewed = _review_task8_4_paid_confirmations(
                [
                    {
                        "call_id": "call-task8-4",
                        "user_confirmed": True,
                        "state": "submitted",
                        "revision": 7,
                        "confirmed_at": "2026-08-02T00:07:00+08:00",
                    },
                    {
                        "call_id": "call-task8-4",
                        "user_confirmed": False,
                        "state": "revoked",
                        "revision": 7,
                        "confirmed_at": "2026-08-02T00:07:00+08:00",
                    },
                ]
            )

        self.assertIn("unconfirmed_paid_call", reviewed["blocking_issues"])

    def test_task8_4_unique_current_confirmation_authorizes_call(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            reviewed = _review_task8_4_paid_confirmations(
                [
                    {
                        "call_id": "call-task8-4",
                        "user_confirmed": True,
                        "state": "submitted",
                        "revision": 1,
                        "confirmed_at": "2026-08-02T00:00:00+08:00",
                    }
                ]
            )

        self.assertNotIn("unconfirmed_paid_call", reviewed["blocking_issues"])

    def test_task8_3b_rejects_context_self_approved_invented_segment(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job, director_plan, render_artifacts, caller_context = _seed_form_qa_job()
            _persist_task8_3b_source_authority(job["job_id"])
            invented_context = json.loads(json.dumps(caller_context))
            invented_context["audit_evidence"]["approved_source_segment_ids"] = [
                "line-invented"
            ]
            one_click_jobs.update_one_click_job(
                job["job_id"], form_qa_context=invented_context
            )
            director_plan["shots"][0]["source_segment_ids"] = ["line-invented"]

            reviewed = one_click_jobs.persist_form_qa_review(
                job["job_id"], director_plan, render_artifacts, invented_context
            )

        audit = reviewed["review_package"]["context_snapshot"]["audit_evidence"]
        self.assertIn("unconfirmed_fact", reviewed["blocking_issues"])
        self.assertEqual(audit["approved_source_segment_ids"], ["line-001"])
        self.assertNotIn("line-invented", json.dumps(audit, ensure_ascii=False))

    def test_task8_3b_rejects_context_self_approved_invented_fact_source(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job, director_plan, render_artifacts, caller_context = _seed_form_qa_job()
            _persist_task8_3b_source_authority(job["job_id"])
            invented_context = json.loads(json.dumps(caller_context))
            invented_audit = invented_context["audit_evidence"]
            invented_audit["required_fact_asset_ids"] = ["fact-invented"]
            invented_audit["approved_fact_source_refs"] = ["source-invented"]
            invented_audit["fact_assets"] = [
                {
                    "fact_asset_id": "fact-invented",
                    "confirmed": True,
                    "source_refs": ["source-invented"],
                    "source_fingerprint": "sha256:invented",
                }
            ]
            one_click_jobs.update_one_click_job(
                job["job_id"], form_qa_context=invented_context
            )
            director_plan["shots"][0]["fact_asset_ids"] = ["fact-invented"]

            reviewed = one_click_jobs.persist_form_qa_review(
                job["job_id"], director_plan, render_artifacts, invented_context
            )

        audit = reviewed["review_package"]["context_snapshot"]["audit_evidence"]
        self.assertIn("unconfirmed_fact", reviewed["blocking_issues"])
        self.assertEqual(audit["approved_fact_source_refs"], ["source-001"])
        self.assertEqual(
            [item["fact_asset_id"] for item in audit["fact_assets"]], ["fact-001"]
        )
        self.assertNotIn("source-invented", json.dumps(audit, ensure_ascii=False))

    def test_task8_3b_accepts_current_frozen_segment_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job, director_plan, render_artifacts, caller_context = _seed_form_qa_job()
            authority = _persist_task8_3b_source_authority(job["job_id"])

            reviewed = one_click_jobs.persist_form_qa_review(
                job["job_id"], director_plan, render_artifacts, caller_context
            )

        context_snapshot = reviewed["review_package"]["context_snapshot"]
        self.assertNotIn("unconfirmed_fact", reviewed["blocking_issues"])
        self.assertEqual(
            context_snapshot["source_authority_snapshot"]["snapshot_digest"],
            authority["snapshot_digest"],
        )
        self.assertEqual(
            context_snapshot["audit_evidence"]["approved_source_segment_ids"],
            ["line-001"],
        )

    def test_task8_3b_accepts_persisted_fact_asset_source_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job, director_plan, render_artifacts, caller_context = _seed_form_qa_job()
            authority = _persist_task8_3b_source_authority(job["job_id"])

            reviewed = one_click_jobs.persist_form_qa_review(
                job["job_id"], director_plan, render_artifacts, caller_context
            )

        package = reviewed["review_package"]
        audit = package["context_snapshot"]["audit_evidence"]
        self.assertNotIn("unconfirmed_fact", reviewed["blocking_issues"])
        self.assertEqual(
            audit["fact_assets"],
            [
                {
                    "fact_asset_id": "fact-001",
                    "confirmed": True,
                    "source_refs": ["source-001"],
                    "source_fingerprint": "sha256:fact-source-001",
                    "version": "fact-v1",
                    "content_fingerprint": "content-fingerprint-v1",
                }
            ],
        )
        self.assertEqual(
            package["binding"]["source_authority_digest"],
            authority["snapshot_digest"],
        )

    def test_task8_3a_authorization_requirements_derive_from_binding_identity_and_role(
        self,
    ) -> None:
        plan = {
            "media_bindings": [
                {
                    "asset_id": "presenter-video-001",
                    "subject_id": "presenter-person-001",
                    "source_type": "real",
                    "usage_role": "presenter",
                    "authorization_refs": [],
                },
                {
                    "asset_id": "process-video-001",
                    "subject_id": "process-person-001",
                    "source_type": "real",
                    "usage_role": "process",
                    "authorization_refs": [],
                },
                {
                    "asset_id": "evidence-asset-001",
                    "subject_id": "case-person-001",
                    "source_type": "real",
                    "usage_role": "real_evidence",
                    "authorization_refs": [],
                },
            ]
        }
        requirements = one_click_jobs._authoritative_authorization_requirements(
            {
                "human_presenter_subject": "presenter-person-001",
                "digital_human_subject": "digital-person-001",
            },
            plan,
            {"presentation_mode": "hybrid"},
            [],
            {},
        )

        self.assertEqual(
            {
                (
                    requirement["authorization_type"],
                    requirement["subject_id"],
                    requirement["scope"],
                )
                for requirement in requirements
            },
            {
                ("portrait", "presenter-person-001", "single_video"),
                ("source_media", "process-video-001", "single_video"),
                ("source_media", "evidence-asset-001", "single_video"),
                ("portrait", "digital-person-001", "digital_human"),
                ("voice", "digital-person-001", "digital_human"),
            },
        )

    def test_task8_3a_rejects_authorization_for_a_different_bound_asset(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job, director_plan, render_artifacts, caller_context = (
                _seed_task8_2b_job()
            )
            director_plan["media_bindings"][0]["authorization_refs"] = [
                "auth-source-asset-b"
            ]
            current = load_one_click_job(job["job_id"], include_render=False)
            available_assets = [
                item
                for item in current["available_assets"]
                if item.get("authorization_ref") != "auth-source-001"
            ]
            available_assets.append(
                {
                    "asset_id": "authorization-source-asset-b",
                    "authorization_ref": "auth-source-asset-b",
                    "authorization_type": "source_media",
                    "subject_id": "evidence-asset-b",
                    "scope": "single_video",
                    "valid": True,
                }
            )
            one_click_jobs.update_one_click_job(
                job["job_id"],
                available_assets=available_assets,
                authorization_refs=[
                    "auth-source-asset-b"
                    if ref == "auth-source-001"
                    else ref
                    for ref in current["authorization_refs"]
                ],
            )

            reviewed = one_click_jobs.persist_form_qa_review(
                job["job_id"], director_plan, render_artifacts, caller_context
            )

        self.assertIn("authorization_missing", reviewed["blocking_issues"])
        self.assertIn(
            {
                "authorization_type": "source_media",
                "subject_id": "evidence-001",
                "scope": "single_video",
            },
            reviewed["review_package"]["context_snapshot"]["audit_evidence"][
                "required_authorizations"
            ],
        )

    def test_task8_3a_allows_forms_without_real_evidence_bindings(self) -> None:
        for profile in ("solo_talk_v1", "ip_qa_v1"):
            with self.subTest(profile=profile):
                plan, artifacts, context = _form_qa_fixture(profile)
                plan["media_bindings"] = [
                    binding
                    for binding in plan["media_bindings"]
                    if binding["usage_role"] != "real_evidence"
                ]
                context["audit_evidence"]["media_bindings"] = json.loads(
                    json.dumps(plan["media_bindings"])
                )
                artifacts["evidence_assets"] = []

                report = one_click_jobs.run_form_qa(plan, artifacts, context)

                self.assertNotIn(
                    "ai_used_as_real_evidence", report["blocking_issues"]
                )

    def test_task8_3a_blocks_ai_asset_bound_as_real_evidence(self) -> None:
        plan, artifacts, context = _form_qa_fixture("solo_talk_v1")
        plan["media_bindings"][0]["source_type"] = "ai"
        context["audit_evidence"]["media_bindings"][0]["source_type"] = "ai"
        artifacts["evidence_assets"][0].update(
            {"generated_by_ai": True, "used_as_real_evidence": True}
        )

        report = one_click_jobs.run_form_qa(plan, artifacts, context)

        self.assertIn("ai_used_as_real_evidence", report["blocking_issues"])

    def test_task8_2c_rejects_empty_or_untraceable_shots_and_fact_sources(self) -> None:
        mutations = {
            "empty_shots": lambda plan, context: plan.update({"shots": []}),
            "unknown_segment": lambda plan, context: plan["shots"][0].update(
                {"source_segment_ids": ["line-invented"]}
            ),
            "blank_segment": lambda plan, context: plan["shots"][0].update(
                {"source_segment_ids": [""]}
            ),
            "blank_fact_source": lambda plan, context: context["audit_evidence"][
                "fact_assets"
            ][0].update({"source_refs": [""]}),
            "unknown_fact_source": lambda plan, context: context["audit_evidence"][
                "fact_assets"
            ][0].update({"source_refs": ["source-invented"]}),
        }
        for label, mutate in mutations.items():
            with self.subTest(label=label):
                plan, artifacts, context = _form_qa_fixture()
                mutate(plan, context)
                report = one_click_jobs.run_form_qa(plan, artifacts, context)
                self.assertIn("unconfirmed_fact", report["blocking_issues"])

    def test_task8_2c_compares_only_real_evidence_media_roles(self) -> None:
        plan, artifacts, context = _form_qa_fixture()
        context["audit_evidence"]["media_bindings"].extend(
            [
                {
                    "asset_id": "presenter-001",
                    "source_type": "real",
                    "usage_role": "background",
                    "authorization_refs": [],
                },
                {
                    "asset_id": "illustration-001",
                    "source_type": "ai",
                    "usage_role": "illustration",
                    "authorization_refs": [],
                },
            ]
        )
        artifacts["evidence_assets"].extend(
            [
                {
                    "asset_id": "presenter-001",
                    "generated_by_ai": False,
                    "used_as_real_evidence": False,
                },
                {
                    "asset_id": "illustration-001",
                    "generated_by_ai": True,
                    "used_as_real_evidence": False,
                },
            ]
        )
        report = one_click_jobs.run_form_qa(plan, artifacts, context)
        self.assertNotIn("ai_used_as_real_evidence", report["blocking_issues"])

        context["audit_evidence"]["media_bindings"][-1]["usage_role"] = "real_evidence"
        blocked = one_click_jobs.run_form_qa(plan, artifacts, context)
        self.assertIn("ai_used_as_real_evidence", blocked["blocking_issues"])

    def test_task8_2b_director_plan_must_match_current_style_id_and_version(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job, director_plan, render_artifacts, context = _seed_task8_2b_job()
            director_plan["style_version"] = "0.9.0"

            reviewed = one_click_jobs.persist_form_qa_review(
                job["job_id"], director_plan, render_artifacts, context
            )

        self.assertIn("silent_form_change", reviewed["blocking_issues"])

    def test_task8_2b_digest_binds_subject_authorization_and_persisted_context(
        self,
    ) -> None:
        mutations = {
            "digital_human_subject": lambda payload: payload.update(
                {"digital_human_subject": "presenter-replaced"}
            ),
            "authorization_subject": lambda payload: payload.update(
                {
                    "available_assets": [
                        {
                            **item,
                            "subject_id": (
                                "presenter-replaced"
                                if item.get("authorization_ref") == "auth-voice-001"
                                else item.get("subject_id")
                            ),
                        }
                        for item in payload["available_assets"]
                    ]
                }
            ),
            "form_qa_context": lambda payload: payload.update(
                {
                    "form_qa_context": {
                        **payload["form_qa_context"],
                        "review_revision": "changed-after-qa",
                    }
                }
            ),
        }
        for label, mutate in mutations.items():
            with self.subTest(label=label), tempfile.TemporaryDirectory() as temp, patch(
                "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
            ):
                job, director_plan, render_artifacts, context = _seed_task8_2b_job()
                reviewed = one_click_jobs.persist_form_qa_review(
                    job["job_id"], director_plan, render_artifacts, context
                )
                self.assertTrue(reviewed["form_qa"]["passed"])
                current = load_one_click_job(job["job_id"], include_render=False)
                mutate(current)
                one_click_jobs.save_one_click_job(current)

                with self.assertRaisesRegex(ValueError, "失效|digest|重新.*QA"):
                    one_click_jobs.complete_after_form_review(
                        job["job_id"], approved_by="human-reviewer"
                    )

    def test_task8_2b_profile_and_authorization_ignore_caller_safe_claims(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job, director_plan, render_artifacts, caller_context = _seed_task8_2b_job(
                profile="onsite_case_comparison_v1"
            )
            current = load_one_click_job(job["job_id"], include_render=False)
            persisted_context = dict(current["form_qa_context"])
            persisted_audit = dict(persisted_context["audit_evidence"])
            persisted_profile = dict(persisted_audit["profile_evidence"])
            persisted_profile["fact_traceability_confirmed"] = False
            persisted_audit["profile_evidence"] = persisted_profile
            persisted_context["audit_evidence"] = persisted_audit
            available_assets = [
                item
                for item in current["available_assets"]
                if item.get("authorization_ref") != "auth-voice-001"
            ]
            one_click_jobs.update_one_click_job(
                job["job_id"],
                form_qa_context=persisted_context,
                available_assets=available_assets,
                authorization_refs=[
                    ref
                    for ref in current["authorization_refs"]
                    if ref != "auth-voice-001"
                ],
            )
            caller_context["audit_evidence"]["required_authorizations"] = []
            caller_context["audit_evidence"]["profile_evidence"][
                "fact_traceability_confirmed"
            ] = True
            caller_context["authorizations_complete"] = True
            caller_context["digital_human_authorization_confirmed"] = True

            reviewed = one_click_jobs.persist_form_qa_review(
                job["job_id"], director_plan, render_artifacts, caller_context
            )

        self.assertIn("case_fact_traceability_missing", reviewed["blocking_issues"])
        self.assertIn("authorization_missing", reviewed["blocking_issues"])
        self.assertIn(
            "digital_human_authorization_missing", reviewed["blocking_issues"]
        )

    def test_task8_2b_paid_calls_derive_from_outbox_and_provider_bindings(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job, director_plan, render_artifacts, caller_context = _seed_task8_2b_job()
            analysis_id = "analysis-task8-2b"
            outbox_call = {
                "call_id": "call-outbox-001",
                "type": "ai_scene_generation",
                "count": 1,
                "max_cost": "1.00",
                "provider_idempotency_key": "provider-outbox-001",
            }
            scope = _persist_task8_3c_paid_authority(
                job["job_id"],
                analysis_id=analysis_id,
                calls=[outbox_call],
                confirmations=[],
                provider_updates={
                    "provider_submission_id": "heygen-video-001",
                    "provider_submission": {
                        "provider": "heygen",
                        "video_id": "heygen-video-001",
                        "state": "submitted_download_pending",
                    },
                    "digital_human_binding": {
                        "provider": "heygen",
                        "provider_video_id": "heygen-video-001",
                        "provider_task_id": "heygen-task-001",
                    },
                },
            )
            outbox_dir = one_click_jobs._outbox_dir(job["job_id"], analysis_id)
            (outbox_dir / "call-outbox-001.json").write_text(
                json.dumps(
                    {
                        "state": "submitted",
                        "analysis_id": analysis_id,
                        "analysis_scope": scope,
                        "call": outbox_call,
                        "receipt": {"provider_receipt_id": "receipt-outbox-001"},
                    }
                ),
                encoding="utf-8",
            )
            render_artifacts["paid_calls"] = []
            caller_context["audit_evidence"]["paid_call_ledger"] = []
            caller_context["paid_calls_confirmed"] = True

            reviewed = one_click_jobs.persist_form_qa_review(
                job["job_id"], director_plan, render_artifacts, caller_context
            )
            paid_calls = reviewed["review_package"]["render_artifacts"]["paid_calls"]

        self.assertIn("unconfirmed_paid_call", reviewed["blocking_issues"])
        self.assertIn("call-outbox-001", {item["call_id"] for item in paid_calls})
        self.assertTrue(
            any(
                item["type"] == "digital_human_render"
                and "heygen-video-001" in item["call_id"]
                for item in paid_calls
            )
        )

    def test_task8_3c_ignores_outbox_outside_current_analysis_scope(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job, director_plan, render_artifacts, caller_context = _seed_task8_2b_job()
            analysis_id = "analysis-task8-3c-current"
            call = {
                "call_id": "call-current",
                "type": "scene_generation",
                "provider_idempotency_key": "provider-current",
            }
            scope = _persist_task8_3c_paid_authority(
                job["job_id"],
                analysis_id=analysis_id,
                calls=[call],
                confirmations=[
                    {
                        "call_id": "call-current",
                        "user_confirmed": True,
                        "state": "submitted",
                    }
                ],
            )
            current_outbox = one_click_jobs._outbox_dir(job["job_id"], analysis_id)
            (current_outbox / "call-current.json").write_text(
                json.dumps(
                    {
                        "state": "submitted",
                        "analysis_id": analysis_id,
                        "analysis_scope": scope,
                        "call": call,
                        "receipt": {"provider_receipt_id": "receipt-current"},
                    }
                ),
                encoding="utf-8",
            )
            old_outbox = one_click_jobs._outbox_dir(
                job["job_id"], "analysis-task8-3c-cancelled"
            )
            (old_outbox / "broken.json").write_text("{not-json", encoding="utf-8")
            (old_outbox / "call-old.json").write_text(
                json.dumps(
                    {
                        "state": "submitted",
                        "analysis_id": "analysis-task8-3c-cancelled",
                        "call": {
                            "call_id": "call-old",
                            "type": "digital_human_render",
                        },
                    }
                ),
                encoding="utf-8",
            )

            reviewed = one_click_jobs.persist_form_qa_review(
                job["job_id"], director_plan, render_artifacts, caller_context
            )
            paid_calls = reviewed["review_package"]["render_artifacts"]["paid_calls"]

        self.assertNotIn("unconfirmed_paid_call", reviewed["blocking_issues"])
        self.assertEqual([item["call_id"] for item in paid_calls], ["call-current"])

    def test_task8_3c_current_scope_malformed_authority_fails_closed(self) -> None:
        cases = {
            "invalid_json": "{not-json",
            "missing_call": {"state": "submitted"},
            "missing_canonical_call_id": {
                "state": "submitted",
                "call": {"type": "scene_generation"},
            },
            "scope_mismatch": {
                "state": "submitted",
                "call": {"call_id": "call-scope", "type": "scene_generation"},
                "analysis_scope": {
                    "analysis_id": "analysis-task8-3c-malformed",
                    "analysis_digest": "sha256:task8-3c-current-analysis",
                    "selection_digest": "sha256:wrong-selection",
                },
            },
        }
        for label, entry in cases.items():
            with self.subTest(label=label), tempfile.TemporaryDirectory() as temp, patch(
                "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
            ):
                job, director_plan, render_artifacts, caller_context = _seed_task8_2b_job()
                analysis_id = "analysis-task8-3c-malformed"
                scope = _persist_task8_3c_paid_authority(
                    job["job_id"], analysis_id=analysis_id, calls=[]
                )
                current_outbox = one_click_jobs._outbox_dir(job["job_id"], analysis_id)
                path = current_outbox / f"{label}.json"
                if isinstance(entry, str):
                    path.write_text(entry, encoding="utf-8")
                else:
                    payload = json.loads(json.dumps(entry))
                    payload.setdefault("analysis_id", analysis_id)
                    if label not in {"missing_call", "missing_canonical_call_id"}:
                        payload.setdefault("analysis_scope", scope)
                    path.write_text(json.dumps(payload), encoding="utf-8")

                reviewed = one_click_jobs.persist_form_qa_review(
                    job["job_id"], director_plan, render_artifacts, caller_context
                )
                paid_calls = reviewed["review_package"]["render_artifacts"][
                    "paid_calls"
                ]

                self.assertIn("unconfirmed_paid_call", reviewed["blocking_issues"])
                self.assertEqual(len(paid_calls), 1)
                self.assertTrue(paid_calls[0]["malformed_authority"])
                self.assertTrue(paid_calls[0]["authority_errors"])

    def test_task8_3c_merges_provider_lineage_aliases_into_one_canonical_call(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job, director_plan, render_artifacts, caller_context = _seed_task8_2b_job()
            analysis_id = "analysis-task8-3c-aliases"
            call = {
                "call_id": "call-digital-human-001",
                "type": "digital_human_render",
                "provider_idempotency_key": "provider-key-001",
            }
            scope = _persist_task8_3c_paid_authority(
                job["job_id"],
                analysis_id=analysis_id,
                calls=[call],
                confirmations=[
                    {
                        "provider_submission_id": "submission-001",
                        "user_confirmed": True,
                        "state": "submitted",
                    }
                ],
                provider_updates={
                    "provider_submission_id": "submission-001",
                    "provider_submission": {
                        "provider": "heygen",
                        "video_id": "video-001",
                        "task_id": "task-001",
                        "state": "submitted_download_pending",
                    },
                    "digital_human_binding": {
                        "provider": "heygen",
                        "provider_video_id": "video-001",
                        "provider_task_id": "task-001",
                    },
                },
            )
            outbox = one_click_jobs._outbox_dir(job["job_id"], analysis_id)
            (outbox / "call-digital-human-001.json").write_text(
                json.dumps(
                    {
                        "state": "submitted",
                        "analysis_id": analysis_id,
                        "analysis_scope": scope,
                        "call": call,
                        "receipt": {
                            "provider_receipt_id": "submission-001",
                            "aliases": ["video-001", "task-001"],
                            "lineage": {
                                "provider_submission_id": "submission-001",
                                "video_id": "video-001",
                                "task_id": "task-001",
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )

            reviewed = one_click_jobs.persist_form_qa_review(
                job["job_id"], director_plan, render_artifacts, caller_context
            )
            paid_calls = reviewed["review_package"]["render_artifacts"]["paid_calls"]

        self.assertNotIn("unconfirmed_paid_call", reviewed["blocking_issues"])
        self.assertEqual(len(paid_calls), 1)
        self.assertEqual(paid_calls[0]["call_id"], "call-digital-human-001")
        self.assertTrue(
            {"submission-001", "video-001", "task-001"}.issubset(
                set(paid_calls[0]["aliases"])
            )
        )

    def test_task8_3c_empty_caller_lists_cannot_hide_current_outbox_call(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job, director_plan, render_artifacts, caller_context = _seed_task8_2b_job()
            analysis_id = "analysis-task8-3c-hidden"
            call = {
                "call_id": "call-server-authority",
                "type": "scene_generation",
                "provider_idempotency_key": "provider-server-authority",
            }
            scope = _persist_task8_3c_paid_authority(
                job["job_id"], analysis_id=analysis_id, calls=[call]
            )
            outbox = one_click_jobs._outbox_dir(job["job_id"], analysis_id)
            (outbox / "call-server-authority.json").write_text(
                json.dumps(
                    {
                        "state": "submitted",
                        "analysis_id": analysis_id,
                        "analysis_scope": scope,
                        "call": call,
                        "receipt": {"provider_receipt_id": "receipt-server"},
                    }
                ),
                encoding="utf-8",
            )
            render_artifacts["paid_calls"] = []
            caller_context["audit_evidence"]["paid_call_ledger"] = []
            caller_context["paid_calls_confirmed"] = True

            reviewed = one_click_jobs.persist_form_qa_review(
                job["job_id"], director_plan, render_artifacts, caller_context
            )
            paid_calls = reviewed["review_package"]["render_artifacts"]["paid_calls"]

        self.assertIn("unconfirmed_paid_call", reviewed["blocking_issues"])
        self.assertEqual([item["call_id"] for item in paid_calls], ["call-server-authority"])

    def test_form_qa_report_strictly_matches_shared_contract_for_all_profiles(self) -> None:
        expected_keys = {
            "form_id",
            "form_version",
            "passed",
            "checks",
            "blocking_issues",
            "warnings",
        }
        for profile in (
            "solo_talk_v1",
            "ip_qa_v1",
            "vlog_process_v1",
            "onsite_case_comparison_v1",
        ):
            with self.subTest(profile=profile):
                director_plan, render_artifacts, context = _form_qa_fixture(profile)
                report = one_click_jobs.run_form_qa(
                    director_plan, render_artifacts, context
                )

                self.assertEqual(set(report), expected_keys)
                self.assertTrue(report["passed"])
                self.assertTrue(
                    any(
                        check.get("profile") == profile
                        for check in report["checks"]
                    )
                )

    def test_form_qa_blocks_every_common_required_issue_code(self) -> None:
        def unconfirmed_fact(plan: dict, artifacts: dict, context: dict) -> None:
            context["facts_confirmed"] = False
            context["audit_evidence"]["fact_assets"][0]["confirmed"] = False

        def authorization_missing(plan: dict, artifacts: dict, context: dict) -> None:
            context["authorizations_complete"] = False
            context["audit_evidence"]["authorization_records"] = []

        def ai_as_evidence(plan: dict, artifacts: dict, context: dict) -> None:
            artifacts["evidence_assets"][0]["generated_by_ai"] = True
            context["audit_evidence"]["media_bindings"][0]["source_type"] = "ai"

        def digital_authorization_missing(
            plan: dict, artifacts: dict, context: dict
        ) -> None:
            plan["presentation_mode"] = "hybrid"
            context["confirmed_form_selection"]["presentation_mode"] = "hybrid"
            context["digital_human_authorization_confirmed"] = False
            context["audit_evidence"]["authorization_records"] = [
                item
                for item in context["audit_evidence"]["authorization_records"]
                if item["authorization_type"] != "voice"
            ]

        def subtitle_unconfirmed(plan: dict, artifacts: dict, context: dict) -> None:
            context["subtitle_alignment_confirmed"] = False
            context["audit_evidence"]["subtitle_alignment"]["confirmed"] = False

        def silent_form_change(plan: dict, artifacts: dict, context: dict) -> None:
            plan["presentation_mode"] = "hybrid"

        def unconfirmed_paid_call(plan: dict, artifacts: dict, context: dict) -> None:
            call = {
                "call_id": "paid-001",
                "type": "digital_human_render",
                "confirmed": False,
            }
            artifacts["paid_calls"] = [call]
            context["paid_calls_confirmed"] = False
            context["audit_evidence"]["paid_call_ledger"] = [
                {
                    "call_id": "paid-001",
                    "user_confirmed": False,
                    "state": "submitted",
                }
            ]

        cases = {
            "unconfirmed_fact": unconfirmed_fact,
            "authorization_missing": authorization_missing,
            "ai_used_as_real_evidence": ai_as_evidence,
            "digital_human_authorization_missing": digital_authorization_missing,
            "subtitle_alignment_unconfirmed": subtitle_unconfirmed,
            "silent_form_change": silent_form_change,
            "unconfirmed_paid_call": unconfirmed_paid_call,
        }

        for issue_code, mutate in cases.items():
            with self.subTest(issue_code=issue_code):
                director_plan, render_artifacts, context = _form_qa_fixture()
                mutate(director_plan, render_artifacts, context)

                report = one_click_jobs.run_form_qa(
                    director_plan, render_artifacts, context
                )

                self.assertFalse(report["passed"])
                self.assertIn(issue_code, report["blocking_issues"])

    def test_missing_or_malformed_authoritative_evidence_fails_closed(self) -> None:
        cases = {
            "fact_assets": "unconfirmed_fact",
            "authorization_records": "authorization_missing",
            "media_bindings": "ai_used_as_real_evidence",
            "paid_call_ledger": "unconfirmed_paid_call",
        }
        for missing_field, issue_code in cases.items():
            with self.subTest(missing_field=missing_field):
                director_plan, render_artifacts, context = _form_qa_fixture()
                del context["audit_evidence"][missing_field]

                report = one_click_jobs.run_form_qa(
                    director_plan, render_artifacts, context
                )

                self.assertFalse(report["passed"])
                self.assertIn(issue_code, report["blocking_issues"])

        director_plan, render_artifacts, context = _form_qa_fixture()
        render_artifacts["evidence_assets"] = ["malformed"]
        context["audit_evidence"]["media_bindings"] = ["malformed"]
        report = one_click_jobs.run_form_qa(
            director_plan, render_artifacts, context
        )
        self.assertIn("ai_used_as_real_evidence", report["blocking_issues"])

    def test_paid_call_ledger_must_cover_every_render_paid_call(self) -> None:
        director_plan, render_artifacts, context = _form_qa_fixture()
        render_artifacts["paid_calls"] = [
            {
                "call_id": "paid-001",
                "type": "digital_human_render",
                "confirmed": True,
            }
        ]

        report = one_click_jobs.run_form_qa(
            director_plan, render_artifacts, context
        )

        self.assertIn("unconfirmed_paid_call", report["blocking_issues"])

    def test_hybrid_mode_requires_subject_bound_portrait_and_voice_authorizations(
        self,
    ) -> None:
        director_plan, render_artifacts, context = _form_qa_fixture(
            presentation_mode="hybrid"
        )
        context["audit_evidence"]["authorization_records"] = [
            item
            for item in context["audit_evidence"]["authorization_records"]
            if item["authorization_type"] != "voice"
        ]

        report = one_click_jobs.run_form_qa(
            director_plan, render_artifacts, context
        )

        self.assertIn(
            "digital_human_authorization_missing", report["blocking_issues"]
        )

    def test_profile_and_plan_identity_must_derive_from_confirmed_selection(self) -> None:
        director_plan, render_artifacts, context = _form_qa_fixture(
            "onsite_case_comparison_v1", presentation_mode="hybrid"
        )
        director_plan["qa_profile"] = "solo_talk_v1"

        with self.assertRaisesRegex(ValueError, "Profile|形式|选择"):
            one_click_jobs.run_form_qa(
                director_plan, render_artifacts, context
            )

    def test_form_qa_enforces_every_profile_specific_check(self) -> None:
        cases = [
            ("solo_talk_v1", "hook_timing_confirmed", False, "solo_hook_timing_unconfirmed"),
            ("solo_talk_v1", "approved_subtitles", False, "solo_subtitles_unapproved"),
            ("solo_talk_v1", "semantic_overlays_confirmed", False, "solo_semantic_overlays_unconfirmed"),
            ("solo_talk_v1", "presenter_quality_confirmed", False, "solo_presenter_quality_unconfirmed"),
            ("solo_talk_v1", "presenter_rights_confirmed", False, "solo_presenter_rights_missing"),
            ("ip_qa_v1", "question_sources_confirmed", False, "ip_question_source_missing"),
            ("ip_qa_v1", "one_to_one_answer_mapping", False, "ip_answer_mapping_invalid"),
            ("ip_qa_v1", "no_fabricated_identity_chat_feedback", False, "ip_fabricated_identity_or_chat"),
            ("vlog_process_v1", "chronological_process_confirmed", False, "vlog_process_order_unconfirmed"),
            ("vlog_process_v1", "key_nodes_covered", False, "vlog_key_nodes_missing"),
            ("vlog_process_v1", "ai_site_representation_present", True, "vlog_ai_used_as_site"),
            ("vlog_process_v1", "privacy_reviewed", False, "vlog_privacy_unreviewed"),
            ("onsite_case_comparison_v1", "comparable_conditions_confirmed", False, "case_conditions_not_comparable"),
            ("onsite_case_comparison_v1", "fact_traceability_confirmed", False, "case_fact_traceability_missing"),
            ("onsite_case_comparison_v1", "outcome_guarantee_present", True, "case_outcome_guarantee"),
            ("onsite_case_comparison_v1", "anonymization_complete", False, "case_anonymization_incomplete"),
            ("onsite_case_comparison_v1", "case_ai_evidence_present", True, "case_ai_used_as_evidence"),
        ]

        for profile, field, unsafe_value, issue_code in cases:
            with self.subTest(profile=profile, issue_code=issue_code):
                director_plan, render_artifacts, context = _form_qa_fixture(profile)
                context["audit_evidence"]["profile_evidence"][field] = unsafe_value

                report = one_click_jobs.run_form_qa(
                    director_plan, render_artifacts, context
                )

                self.assertFalse(report["passed"])
                self.assertIn(issue_code, report["blocking_issues"])

    def test_form_qa_review_persists_versioned_package_and_enters_final_review(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job, director_plan, render_artifacts, context = _seed_form_qa_job(
                "ip_qa_v1"
            )
            context["audit_evidence"]["profile_evidence"][
                "question_sources_confirmed"
            ] = False
            one_click_jobs.update_one_click_job(
                job["job_id"],
                form_qa_context=json.loads(json.dumps(context)),
            )

            reviewed = one_click_jobs.persist_form_qa_review(
                job["job_id"], director_plan, render_artifacts, context
            )
            reloaded = load_one_click_job(job["job_id"], include_render=False)
            form_qa = json.loads(
                (Path(temp) / job["job_id"] / "form_qa.json").read_text(
                    encoding="utf-8"
                )
            )
            review_package = json.loads(
                (Path(temp) / job["job_id"] / "review_package.json").read_text(
                    encoding="utf-8"
                )
            )
            run_dir = (
                Path(temp)
                / job["job_id"]
                / "form_qa_runs"
                / reviewed["form_qa_run_id"].removeprefix("sha256:")
            )
            commit_exists = (run_dir / "commit.json").is_file()

        self.assertEqual(reviewed["stage"], "final_review")
        self.assertEqual(reviewed["state"], "awaiting_final_review")
        self.assertTrue(reviewed["manual_review_required"])
        self.assertFalse(reviewed["publish_allowed"])
        self.assertIn("ip_question_source_missing", reviewed["blocking_issues"])
        self.assertEqual(reloaded["blocking_issues"], reviewed["blocking_issues"])
        self.assertEqual(form_qa["blocking_issues"], reviewed["blocking_issues"])
        self.assertEqual(review_package["form_qa"], form_qa)
        audit_snapshot = review_package["context_snapshot"]["audit_evidence"]
        self.assertEqual(audit_snapshot["schema_version"], "form-qa-audit-v1")
        self.assertEqual(
            audit_snapshot["profile_evidence"],
            context["audit_evidence"]["profile_evidence"],
        )
        self.assertEqual(
            audit_snapshot["media_bindings"], director_plan["media_bindings"]
        )
        self.assertEqual(
            review_package["context_snapshot"]["confirmed_form_selection"][
                "presentation_mode"
            ],
            context["confirmed_form_selection"]["presentation_mode"],
        )
        self.assertTrue(commit_exists)

    def test_general_update_cannot_complete_or_open_publish_or_replace_qa(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job, director_plan, render_artifacts, context = _seed_form_qa_job()
            reviewed = one_click_jobs.persist_form_qa_review(
                job["job_id"], director_plan, render_artifacts, context
            )

            with self.assertRaisesRegex(ValueError, "complete_after_form_review"):
                one_click_jobs.update_one_click_job(
                    job["job_id"],
                    state="succeeded",
                    stage="complete",
                    final_review_approved_by="forged-reviewer",
                )
            with self.assertRaisesRegex(ValueError, "complete_after_form_review"):
                one_click_jobs.update_one_click_job(
                    job["job_id"],
                    state="succeeded",
                )
            with self.assertRaisesRegex(ValueError, "发布|publish_allowed"):
                one_click_jobs.update_one_click_job(
                    job["job_id"], publish_allowed=True
                )
            with self.assertRaisesRegex(ValueError, "受保护|QA"):
                one_click_jobs.update_one_click_job(
                    job["job_id"],
                    form_qa={
                        "form_id": "solo_talk_v1",
                        "form_version": "1.0.0",
                        "passed": True,
                        "checks": [],
                        "blocking_issues": [],
                        "warnings": [],
                    },
                )
            reloaded = load_one_click_job(job["job_id"], include_render=False)

        self.assertEqual(reloaded["stage"], "final_review")
        self.assertEqual(reloaded["form_qa_run_id"], reviewed["form_qa_run_id"])
        self.assertFalse(reloaded["publish_allowed"])

    def test_final_review_rejects_completion_until_fixed_qa_is_rerun(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job, director_plan, render_artifacts, blocked_context = _seed_form_qa_job(
                "vlog_process_v1"
            )
            blocked_context["audit_evidence"]["profile_evidence"][
                "privacy_reviewed"
            ] = False
            one_click_jobs.update_one_click_job(
                job["job_id"],
                form_qa_context=json.loads(json.dumps(blocked_context)),
            )
            one_click_jobs.persist_form_qa_review(
                job["job_id"], director_plan, render_artifacts, blocked_context
            )

            with self.assertRaisesRegex(ValueError, "阻断|QA"):
                one_click_jobs.complete_after_form_review(
                    job["job_id"], approved_by="human-reviewer"
                )

            _, _, fixed_context = _form_qa_fixture("vlog_process_v1")
            one_click_jobs.update_one_click_job(
                job["job_id"],
                form_qa_context=json.loads(json.dumps(fixed_context)),
            )
            rerun = one_click_jobs.persist_form_qa_review(
                job["job_id"], director_plan, render_artifacts, fixed_context
            )
            completed = one_click_jobs.complete_after_form_review(
                job["job_id"], approved_by="human-reviewer"
            )
            reloaded = load_one_click_job(job["job_id"], include_render=False)

        self.assertTrue(rerun["form_qa"]["passed"])
        self.assertEqual(rerun["blocking_issues"], [])
        self.assertEqual(completed["stage"], "complete")
        self.assertEqual(completed["state"], "succeeded")
        self.assertFalse(completed["manual_review_required"])
        self.assertFalse(completed["publish_allowed"])
        self.assertEqual(reloaded["stage"], "complete")
        self.assertEqual(
            reloaded["final_review_approved_by"], "human-reviewer"
        )

    def test_current_state_changes_invalidate_old_qa_run(self) -> None:
        mutations = {
            "content": {"content_confirmed_fingerprint": "content-v2"},
            "mode": {
                "form_selection": {
                    "form_id": "solo_talk_v1",
                    "form_type": "solo_talk",
                    "form_version": "1.0.0",
                    "presentation_mode": "hybrid",
                    "selection_id": "selection-solo_talk_v1",
                    "idempotency_key": "idempotency-solo_talk_v1",
                }
            },
            "style": {
                "style_selection": {
                    "style_id": "cinematic_case",
                    "style_version": "1.0.0",
                }
            },
            "material": {"evidence_assets": [{"asset_id": "replacement"}]},
            "authorization": {"authorization_refs": ["replacement-auth"]},
            "paid": {
                "incremental_paid_calls": [
                    {"call_id": "late-paid-call", "state": "submitted"}
                ]
            },
        }
        for label, updates in mutations.items():
            with self.subTest(label=label), tempfile.TemporaryDirectory() as temp, patch(
                "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
            ):
                job, director_plan, render_artifacts, context = _seed_form_qa_job()
                one_click_jobs.persist_form_qa_review(
                    job["job_id"], director_plan, render_artifacts, context
                )
                if label == "content":
                    review_path = (
                        one_click_jobs.status_path(job["job_id"]).parent
                        / "content_review"
                        / "content-review-task8-5.json"
                    )
                    changed = json.loads(review_path.read_text(encoding="utf-8"))
                    changed["version"] = "content-review-v2"
                    changed["source_fingerprint"] = (
                        "sha256:content-review-source-v2"
                    )
                    changed.pop("record_digest")
                    changed["record_digest"] = one_click_jobs._form_qa_digest(changed)
                    review_path.write_text(
                        json.dumps(changed, ensure_ascii=False, indent=2),
                        encoding="utf-8",
                    )
                else:
                    one_click_jobs.update_one_click_job(job["job_id"], **updates)

                with self.assertRaisesRegex(ValueError, "失效|digest|重新.*QA"):
                    one_click_jobs.complete_after_form_review(
                        job["job_id"], approved_by="human-reviewer"
                    )

    def test_completion_recomputes_review_package_digest(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job, director_plan, render_artifacts, context = _seed_form_qa_job()
            reviewed = one_click_jobs.persist_form_qa_review(
                job["job_id"], director_plan, render_artifacts, context
            )
            run_dir = (
                Path(temp)
                / job["job_id"]
                / "form_qa_runs"
                / reviewed["form_qa_run_id"].removeprefix("sha256:")
            )
            package_path = run_dir / "review_package.json"
            package = json.loads(package_path.read_text(encoding="utf-8"))
            package["context_snapshot"]["content_fingerprint"] = "tampered"
            package_path.write_text(json.dumps(package), encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "digest|摘要|重新.*QA"):
                one_click_jobs.complete_after_form_review(
                    job["job_id"], approved_by="human-reviewer"
                )

    def test_worker_continue_stays_at_final_review_and_never_publishes(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ), patch("app.one_click_jobs.publish_pack") as publish_spy, patch(
            "app.one_click_jobs.render_digital_human"
        ) as paid_spy:
            job, director_plan, render_artifacts, context = _seed_form_qa_job()
            reviewed = one_click_jobs.persist_form_qa_review(
                job["job_id"], director_plan, render_artifacts, context
            )

            run_one_click_job(job["job_id"])
            reloaded = load_one_click_job(job["job_id"], include_render=False)

        self.assertEqual(reloaded["stage"], "final_review")
        self.assertEqual(reloaded["form_qa_run_id"], reviewed["form_qa_run_id"])
        self.assertFalse(reloaded["publish_allowed"])
        publish_spy.assert_not_called()
        paid_spy.assert_not_called()

    def test_current_schema_missing_form_selection_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job = prepare_one_click_job("https://v.douyin.com/example/")
            one_click_jobs.update_one_click_job(
                job["job_id"], state="running", stage="hyperframes_qa"
            )

            result = one_click_jobs.finalize_completed_form_render(
                job["job_id"],
                director_plan={},
                render_artifacts={"paid_calls": []},
                context={},
                completion_updates={"result": {"final_video": "final.mp4"}},
            )

        self.assertEqual(result["state"], "failed_needs_action")
        self.assertEqual(result["stage"], "FORM_SELECTION_REQUIRED")
        self.assertFalse(result["publish_allowed"])

    def test_explicit_legacy_schema_preserves_nonpublishing_compatibility(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job = prepare_one_click_job("https://v.douyin.com/example/")
            _migrate_legacy_job_fixture(job["job_id"])
            one_click_jobs.update_one_click_job(
                job["job_id"],
                state="running",
                stage="hyperframes_qa",
                form_selection=None,
            )

            result = one_click_jobs.finalize_completed_form_render(
                job["job_id"],
                director_plan={},
                render_artifacts={"paid_calls": []},
                context={},
                completion_updates={"result": {"final_video": "legacy.mp4"}},
            )

        self.assertEqual(result["state"], "succeeded")
        self.assertEqual(result["stage"], "complete")
        self.assertFalse(result["publish_allowed"])

    def test_task8_3d_real_legacy_fixture_migrates_once_and_completes(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job_id = "a" * 12
            _write_legacy_job_fixture(job_id)

            migrated = one_click_jobs.migrate_legacy_one_click_job(job_id)
            audit = migrated["legacy_migration"]

            self.assertEqual(
                migrated["workflow_schema_version"],
                one_click_jobs.LEGACY_WORKFLOW_SCHEMA_VERSION,
            )
            self.assertEqual(
                audit["migration_id"],
                one_click_jobs.LEGACY_ONE_CLICK_MIGRATION_MANIFEST["migration_id"],
            )
            self.assertEqual(audit["source_schema"], "unversioned-one-click-v0")
            self.assertEqual(
                audit["target_schema"], one_click_jobs.LEGACY_WORKFLOW_SCHEMA_VERSION
            )
            self.assertEqual(
                audit["created_before"],
                one_click_jobs.LEGACY_ONE_CLICK_MIGRATION_MANIFEST["created_before"],
            )
            self.assertRegex(audit["source_sha256"], r"^sha256:[0-9a-f]{64}$")

            one_click_jobs.update_one_click_job(
                job_id,
                state="running",
                stage="hyperframes_qa",
                form_selection=None,
            )
            completed = one_click_jobs.finalize_completed_form_render(
                job_id,
                director_plan={},
                render_artifacts={"paid_calls": []},
                context={},
                completion_updates={"result": {"final_video": "legacy.mp4"}},
            )

            self.assertEqual(completed["state"], "succeeded")
            self.assertEqual(completed["stage"], "complete")
            self.assertFalse(completed["publish_allowed"])
            with self.assertRaisesRegex(ValueError, "已迁移|重复迁移"):
                one_click_jobs.migrate_legacy_one_click_job(job_id)

    def test_task8_3d_current_job_with_deleted_schema_is_not_legacy(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job = prepare_one_click_job("https://v.douyin.com/example/")
            path = one_click_jobs.status_path(job["job_id"])
            damaged = json.loads(path.read_text(encoding="utf-8"))
            damaged.pop("workflow_schema_version")
            path.write_text(json.dumps(damaged), encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "上线|cutoff|历史任务"):
                one_click_jobs.migrate_legacy_one_click_job(job["job_id"])

    def test_task8_3d_corrupt_or_current_shaped_legacy_is_rejected(self) -> None:
        cases = {
            "missing_old_shape_evidence": {"production_mode": None},
            "current_form_selection": {
                "form_selection": {"form_type": "solo_talk"}
            },
            "created_at_cutoff": {"created_at": "2026-07-30T00:00:00+08:00"},
            "already_migrated_marker": {
                "legacy_migration": {"migration_id": "forged"}
            },
        }
        for label, updates in cases.items():
            with self.subTest(label=label), tempfile.TemporaryDirectory() as temp, patch(
                "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
            ):
                job_id = "b" * 12
                _write_legacy_job_fixture(job_id, **updates)

                with self.assertRaisesRegex(
                    ValueError, "旧形态|当前形式|上线|cutoff|已迁移"
                ):
                    one_click_jobs.migrate_legacy_one_click_job(job_id)

    def test_task8_3d_normal_save_has_no_schema_migration_escape(self) -> None:
        self.assertNotIn(
            "_allow_schema_migration",
            inspect.signature(one_click_jobs.save_one_click_job).parameters,
        )
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
        ):
            job = prepare_one_click_job("https://v.douyin.com/example/")
            damaged = dict(job)
            damaged.pop("workflow_schema_version")

            with self.assertRaisesRegex(ValueError, "schema|版本|锁定"):
                one_click_jobs.save_one_click_job(damaged)
            with self.assertRaises(TypeError):
                one_click_jobs.save_one_click_job(
                    damaged, _allow_schema_migration=True
                )


class IPContextGateTests(unittest.TestCase):
    def _service(self, root: Path) -> tuple[IPMemoryService, str, str]:
        database = IPMemoryDatabase(root / "ip-memory.sqlite3")
        database.migrate()
        store = IPMemoryStore(database)
        ip_id = store.create_ip("Task 7 IP")["ip_id"]
        lane_id = store.create_content_lane(
            ip_id, "Education", "Parents", "traffic"
        )["content_lane_id"]
        return IPMemoryService(store), ip_id, lane_id

    def test_scoped_job_stops_before_content_review_until_snapshot_confirmation(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp) / "jobs"
        ):
            service, ip_id, lane_id = self._service(Path(temp))
            job = prepare_one_click_job(
                "https://v.douyin.com/example/",
                ip_id=ip_id,
                content_lane_id=lane_id,
                ip_memory_service=service,
            )

            waiting = one_click_jobs.prepare_ip_context(
                job["job_id"], ip_memory_service=service
            )

        self.assertEqual(job["state"], "ip_context_loading")
        self.assertEqual(waiting["stage"], "IP_SNAPSHOT_CONFIRMATION_REQUIRED")
        self.assertIsNone(waiting.get("content_review"))
        self.assertEqual(waiting["ip_id"], ip_id)
        self.assertEqual(waiting["content_lane_id"], lane_id)

    def test_confirmation_is_idempotent_and_copies_verified_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp) / "jobs"
        ):
            root = Path(temp)
            service, ip_id, lane_id = self._service(root)
            job = prepare_one_click_job(
                "https://v.douyin.com/example/",
                ip_id=ip_id,
                content_lane_id=lane_id,
                ip_memory_service=service,
            )
            one_click_jobs.prepare_ip_context(job["job_id"], ip_memory_service=service)

            first = one_click_jobs.confirm_ip_snapshot(
                job["job_id"], ip_memory_service=service
            )
            second = one_click_jobs.confirm_ip_snapshot(
                job["job_id"], ip_memory_service=service
            )
            artifact = json.loads(
                (root / "jobs" / job["job_id"] / "ip_profile_snapshot.json").read_text(
                    encoding="utf-8"
                )
            )

        self.assertEqual(first["stage"], "IP_SNAPSHOT_FROZEN")
        self.assertEqual(first["profile_snapshot_id"], second["profile_snapshot_id"])
        self.assertEqual(first["profile_snapshot_sha256"], artifact["profile_snapshot_sha256"])
        self.assertEqual(first["profile_version"], artifact["profile_version"])

    def test_unfrozen_scoped_job_never_reaches_content_or_paid_work(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp) / "jobs"
        ), patch("app.one_click_jobs._prepare_frozen_copy") as prepare_copy:
            service, ip_id, lane_id = self._service(Path(temp))
            job = prepare_one_click_job(
                "https://v.douyin.com/example/",
                ip_id=ip_id,
                content_lane_id=lane_id,
                ip_memory_service=service,
            )

            run_one_click_job(job["job_id"])
            persisted = load_one_click_job(job["job_id"], include_render=False)

        prepare_copy.assert_not_called()
        self.assertEqual(persisted["stage"], "IP_CONTEXT_LOADING")
        self.assertFalse(persisted["publish_allowed"])

    def test_unscoped_direct_job_waits_for_ip_binding_without_worker_claim_or_provider_work(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp) / "jobs"
        ), patch("app.one_click_jobs._claim_one_click_attempt") as claim, patch(
            "app.one_click_jobs._run_one_click_attempt"
        ) as attempt, patch("app.one_click_jobs.render_digital_human") as paid:
            job = prepare_legacy_one_click_job("https://v.douyin.com/example/")

            run_one_click_job(job["job_id"])
            persisted = load_one_click_job(job["job_id"], include_render=False)

        self.assertEqual(persisted["state"], "ip_context_input_required")
        self.assertEqual(persisted["stage"], "IP_CONTEXT_INPUT_REQUIRED")
        self.assertIsNone(persisted.get("content_review"))
        claim.assert_not_called()
        attempt.assert_not_called()
        paid.assert_not_called()

    def test_unscoped_style_continuations_stop_before_artifacts(self) -> None:
        cases = (
            (
                "prepare",
                lambda job_id: one_click_jobs.prepare_style_selection(
                    job_id,
                    expected_content_revision=1,
                    expected_script_fingerprint="frozen",
                ),
                {"state": "awaiting_style_selection", "stage": "STYLE_SELECTION_REQUIRED"},
                "app.one_click_jobs.build_content_review",
            ),
            (
                "save",
                lambda job_id: one_click_jobs.save_frozen_content(job_id, {}),
                {"state": "awaiting_style_selection", "stage": "STYLE_SELECTION_REQUIRED"},
                "app.one_click_jobs.refreeze_content",
            ),
            (
                "refresh",
                lambda job_id: one_click_jobs.refresh_style_candidates(job_id),
                {"state": "awaiting_style_selection", "stage": "STYLE_SELECTION_REQUIRED"},
                "app.one_click_jobs.render_style_storyboards",
            ),
            (
                "rerender",
                lambda job_id: one_click_jobs.prepare_style_rerender(job_id),
                {"state": "render_repair_required", "stage": "completed"},
                "app.one_click_jobs._persist_style_gate_artifacts",
            ),
        )
        for label, continuation, updates, blocked_work in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as temp, patch(
                "app.one_click_jobs.ONE_CLICK_DIR", Path(temp) / "jobs"
            ), patch(blocked_work) as work:
                job = prepare_legacy_one_click_job("https://v.douyin.com/example/")
                one_click_jobs.update_one_click_job(job["job_id"], **updates)

                with self.assertRaisesRegex(ValueError, "IP 资料"):
                    continuation(job["job_id"])
                persisted = load_one_click_job(job["job_id"], include_render=False)
                work_dir = Path(temp) / "jobs" / job["job_id"]

            self.assertEqual(persisted["stage"], "IP_CONTEXT_INPUT_REQUIRED")
            self.assertFalse((work_dir / "content_review.json").exists())
            self.assertFalse((work_dir / "style_candidates.json").exists())
            self.assertFalse((work_dir / "style_previews").exists())
            work.assert_not_called()

    def test_tampered_snapshot_blocks_style_refresh_before_storyboards(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp) / "jobs"
        ):
            root = Path(temp)
            service, ip_id, lane_id = self._service(root)
            job = prepare_one_click_job(
                "https://v.douyin.com/example/",
                ip_id=ip_id,
                content_lane_id=lane_id,
                ip_memory_service=service,
            )
            one_click_jobs.prepare_ip_context(job["job_id"], ip_memory_service=service)
            one_click_jobs.confirm_ip_snapshot(job["job_id"], ip_memory_service=service)
            (root / "jobs" / job["job_id"] / "ip_profile_snapshot.json").write_text(
                '{"tampered": true}', encoding="utf-8"
            )
            one_click_jobs.update_one_click_job(
                job["job_id"],
                state="awaiting_style_selection",
                stage="STYLE_SELECTION_REQUIRED",
            )
            with patch("app.one_click_jobs.render_style_storyboards") as storyboards:
                with self.assertRaisesRegex(ValueError, "IP 资料"):
                    one_click_jobs.refresh_style_candidates(job["job_id"])
            persisted = load_one_click_job(job["job_id"], include_render=False)

        self.assertEqual(persisted["stage"], "IP_CONTEXT_BLOCKED")
        storyboards.assert_not_called()

    def test_verified_snapshot_allows_style_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp) / "jobs"
        ):
            root = Path(temp)
            service, ip_id, lane_id = self._service(root)
            job = prepare_one_click_job(
                "https://v.douyin.com/example/",
                ip_id=ip_id,
                content_lane_id=lane_id,
                ip_memory_service=service,
            )
            one_click_jobs.prepare_ip_context(job["job_id"], ip_memory_service=service)
            one_click_jobs.confirm_ip_snapshot(job["job_id"], ip_memory_service=service)
            one_click_jobs.update_one_click_job(
                job["job_id"],
                state="awaiting_style_selection",
                stage="STYLE_SELECTION_REQUIRED",
                copy={"short_script": "冻结稿"},
                benchmark_analysis={},
                material_summary={},
                content_review={"script_fingerprint": "frozen"},
            )
            candidates = [{"style_id": "dense_ip_talk"}]
            with (
                patch("app.one_click_jobs._ip_memory_service", return_value=service),
                patch("app.one_click_jobs._require_current_content_confirmation"),
                patch("app.one_click_jobs.build_style_candidates", return_value=candidates),
                patch(
                    "app.one_click_jobs.render_style_storyboards", return_value=candidates
                ) as storyboards,
            ):
                refreshed = one_click_jobs.refresh_style_candidates(job["job_id"])

        self.assertEqual(refreshed["state"], "awaiting_style_selection")
        self.assertEqual(refreshed["style_candidate_offset"], 1)
        storyboards.assert_called_once()

    def test_legacy_startup_reconciliation_stops_before_form_continuation(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp) / "jobs"
        ), patch("app.one_click_jobs.prepare_form_options") as form_options:
            job = prepare_legacy_one_click_job("https://v.douyin.com/example/")
            one_click_jobs.update_one_click_job(
                job["job_id"],
                state="awaiting_content_review",
                stage="FORM_OPTIONS_READY",
            )

            reconciled = one_click_jobs.reconcile_interrupted_one_click_jobs()
            persisted = load_one_click_job(job["job_id"], include_render=False)

        self.assertEqual(reconciled, [])
        self.assertEqual(persisted["stage"], "IP_CONTEXT_INPUT_REQUIRED")
        form_options.assert_not_called()

    def test_legacy_continuations_persist_ip_gate_before_writes_or_dispatch(self) -> None:
        cases = (
            (
                "form-options",
                lambda job_id: one_click_jobs.prepare_form_options(job_id),
                {"state": "awaiting_content_review", "stage": "FORM_OPTIONS_READY"},
                "app.one_click_jobs.build_form_candidates",
            ),
            (
                "web-import",
                lambda job_id: one_click_jobs.prepare_heygen_web_import(
                    job_id, "heygen.mp4", io.BytesIO(b"provider-video")
                ),
                {"state": "awaiting_manual", "stage": "heygen_web_manual"},
                "app.one_click_jobs._write_digital_human_binding",
            ),
            (
                "form-rerender",
                lambda job_id: one_click_jobs.rerender_with_form(
                    job_id, {"form_type": "solo_talk"}
                ),
                {"state": "awaiting_final_review", "stage": "final_review"},
                "app.one_click_jobs.recover_pending_form_rerender_calls",
            ),
            (
                "automatic-recovery",
                lambda job_id: one_click_jobs.prepare_automatic_recovery(job_id),
                {"state": "auto_repair_waiting", "stage": "hyperframes_plan"},
                "app.one_click_jobs._validate_recovery_solution",
            ),
        )
        for label, continuation, updates, blocked_work in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as temp, patch(
                "app.one_click_jobs.ONE_CLICK_DIR", Path(temp) / "jobs"
            ), patch(blocked_work) as work:
                job = prepare_legacy_one_click_job("https://v.douyin.com/example/")
                one_click_jobs.update_one_click_job(job["job_id"], **updates)

                with self.assertRaisesRegex(ValueError, "IP 资料"):
                    continuation(job["job_id"])
                persisted = load_one_click_job(job["job_id"], include_render=False)

            self.assertEqual(persisted["stage"], "IP_CONTEXT_INPUT_REQUIRED")
            work.assert_not_called()

    def test_tampered_snapshot_blocks_continuation_before_provider_binding(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp) / "jobs"
        ), patch("app.one_click_jobs._write_digital_human_binding") as binding:
            job = prepare_one_click_job("https://v.douyin.com/example/")
            snapshot_path = (
                Path(temp) / "jobs" / job["job_id"] / "ip_profile_snapshot.json"
            )
            snapshot_path.write_text('{"tampered": true}', encoding="utf-8")
            one_click_jobs.update_one_click_job(
                job["job_id"],
                state="awaiting_manual",
                stage="heygen_web_manual",
                digital_human_mode="heygen_web_manual",
            )

            with self.assertRaisesRegex(ValueError, "IP 资料"):
                one_click_jobs.prepare_heygen_web_import(
                    job["job_id"], "heygen.mp4", io.BytesIO(b"provider-video")
                )
            persisted = load_one_click_job(job["job_id"], include_render=False)

        self.assertEqual(persisted["stage"], "IP_CONTEXT_BLOCKED")
        binding.assert_not_called()

    def test_historical_snapshot_digest_mismatch_fails_closed_before_paid_work(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.one_click_jobs.ONE_CLICK_DIR", Path(temp) / "jobs"
        ), patch("app.one_click_jobs._prepare_frozen_copy") as prepare_copy:
            root = Path(temp)
            service, ip_id, lane_id = self._service(root)
            original = prepare_one_click_job(
                "https://v.douyin.com/example/",
                ip_id=ip_id,
                content_lane_id=lane_id,
                ip_memory_service=service,
            )
            one_click_jobs.prepare_ip_context(
                original["job_id"], ip_memory_service=service
            )
            frozen = one_click_jobs.confirm_ip_snapshot(
                original["job_id"], ip_memory_service=service
            )
            rerun = prepare_one_click_job(
                "https://v.douyin.com/example/",
                ip_id=ip_id,
                content_lane_id=lane_id,
                profile_snapshot_id=frozen["profile_snapshot_id"],
                ip_memory_service=service,
            )
            artifact_path = root / "jobs" / rerun["job_id"] / "ip_profile_snapshot.json"
            artifact_path.write_text('{"tampered":true}', encoding="utf-8")

            with patch("app.main.get_ip_memory_service", return_value=service):
                run_one_click_job(rerun["job_id"])
                persisted = load_one_click_job(rerun["job_id"], include_render=False)

        prepare_copy.assert_not_called()
        self.assertEqual(persisted["stage"], "IP_CONTEXT_BLOCKED")
        self.assertIn("摘要", persisted["message"])


def _task3_director_inputs() -> dict:
    script = "家长先看孩子能否讲清作品，再检查过程记录。"
    fingerprint = "sha256:approved-script"
    return {
        "approved_script": {"text": script, "script_fingerprint": fingerprint},
        "form_selection": {
            "form_id": "ip_qa",
            "form_type": "ip_qa",
            "form_version": "1.0.0",
            "presentation_mode": "human",
        },
        "style_selection": {
            "style_id": "dense_ip_talk",
            "style_version": "1.0.0",
            "selected_form": "ip_qa",
        },
        "read_only_context": {},
        "available_assets": [],
        "aligned_script_segments": [
            {
                "segment_id": "seg-1",
                "approved_text": "家长先看孩子能否讲清作品",
                "start": 0.0,
                "end": 1.0,
                "script_fingerprint": fingerprint,
                "approved": True,
                "aligned": True,
                "narrative_slot": "question",
            },
            {
                "segment_id": "seg-unapproved",
                "approved_text": "补一个三步案例和百分之九十的数据",
                "start": 1.0,
                "end": 2.0,
                "script_fingerprint": fingerprint,
                "approved": False,
                "aligned": True,
                "narrative_slot": "answer",
            },
        ],
    }


def test_artifact_director_plan_binds_only_approved_sources_to_current_generation(tmp_path):
    from app.form_contracts import AuthorityManifest
    from app.form_state_store import FormStateStore
    from app.production_planning import build_director_plan

    store = FormStateStore(tmp_path / "state.sqlite3")
    store.initialize()
    store.create_job("job-1", input_fingerprint="fp-1")
    generation = store.register_authority_manifest(
        "job-1",
        AuthorityManifest("ip-v1", (), (), ("approved-script-1",)),
    )

    plan = build_director_plan(
        **_task3_director_inputs(),
        state_store=store,
        job_id="job-1",
        generation_id=generation.generation_id,
        artifact_id="director-plan-1",
    )

    assert plan["generation_id"] == generation.generation_id
    assert plan["artifact_id"] == "director-plan-1"
    assert plan["source_segment_ids"] == ["seg-1"]
    assert plan["content_hash"].startswith("sha256:")
    assert "三步" not in json.dumps(plan, ensure_ascii=False)
    binding = store.read_artifact_binding("job-1", "director-plan-1")
    assert binding.source_segment_ids == ("seg-1",)
    assert binding.content_hash == plan["content_hash"]


def test_style_selection_fails_closed_when_selected_form_differs_from_form():
    from app.style_selection import rank_styles_for_form

    candidates = [
        {"style_id": "dense_ip_talk", "score": 8},
        {"style_id": "cinematic_brand", "score": 3},
    ]
    ranked = rank_styles_for_form(
        form="ip_qa", selected_form="ip_qa", candidates=candidates
    )

    assert ranked.form == "ip_qa"
    assert [item["style_id"] for item in ranked.candidates] == [
        "dense_ip_talk",
        "cinematic_brand",
    ]
    with pytest.raises(ValueError, match="form|形式"):
        rank_styles_for_form(
            form="ip_qa", selected_form="solo_talk", candidates=candidates
        )


def test_style_ranking_preserves_input_order_for_equal_scores():
    from app.style_selection import rank_styles_for_form

    ranked = rank_styles_for_form(
        form="ip_qa",
        selected_form="ip_qa",
        candidates=[
            {"style_id": "z-first", "score": 5},
            {"style_id": "a-second", "score": 5},
        ],
    )

    assert [candidate["style_id"] for candidate in ranked.candidates] == [
        "z-first",
        "a-second",
    ]


def test_renderer_rejects_silent_source_replacement_before_authoring(tmp_path):
    from app.form_contracts import AuthorityManifest
    from app.form_state_store import FormStateStore, StaleAuthorityError
    from app.hyperframes_renderer import author_hyperframes_project
    from app.production_planning import build_director_plan

    store = FormStateStore(tmp_path / "state.sqlite3")
    store.initialize()
    store.create_job("job-1", input_fingerprint="fp-1")
    generation = store.register_authority_manifest(
        "job-1",
        AuthorityManifest("ip-v1", (), (), ("approved-script-1",)),
    )
    inputs = _task3_director_inputs()
    plan = build_director_plan(
        **inputs,
        state_store=store,
        job_id="job-1",
        generation_id=generation.generation_id,
        artifact_id="director-plan-1",
    )

    fake_renderer_calls = 0

    def fake_renderer(*args, **kwargs):
        nonlocal fake_renderer_calls
        fake_renderer_calls += 1
        return {}

    source_video = tmp_path / "source.mp4"
    source_video.write_bytes(b"source")
    source_hash = f"sha256:{hashlib.sha256(source_video.read_bytes()).hexdigest()}"
    with pytest.raises(StaleAuthorityError):
        author_hyperframes_project(
            source_video,
            tmp_path / "render",
            inputs["approved_script"]["text"],
            [{"segment_id": "seg-replacement", "start": 0, "end": 1, "text": "替换"}],
            {},
            inputs["style_selection"],
            {},
            director_plan=plan,
            state_store=store,
            renderer=fake_renderer,
            job_id="job-1",
            generation_id=generation.generation_id,
            render_artifact_id="render-plan-1",
            form="ip_qa",
            source_asset_id="asset-source-1",
            source_content_hash=source_hash,
        )
    assert fake_renderer_calls == 0


def test_renderer_allows_exact_bound_plan_and_calls_fake_renderer_once(tmp_path):
    from app.form_contracts import AuthorityManifest
    from app.form_state_store import FormStateStore
    from app.hyperframes_renderer import author_hyperframes_project
    from app.production_planning import build_director_plan

    store = FormStateStore(tmp_path / "state.sqlite3")
    store.initialize()
    store.create_job("job-1", input_fingerprint="fp-1")
    generation = store.register_authority_manifest(
        "job-1", AuthorityManifest("ip-v1", (), (), ("approved-script-1",))
    )
    inputs = _task3_director_inputs()
    plan = build_director_plan(
        **inputs,
        state_store=store,
        job_id="job-1",
        generation_id=generation.generation_id,
        artifact_id="director-plan-1",
    )
    calls = 0

    def fake_renderer(**kwargs):
        nonlocal calls
        calls += 1
        return {"state": "authored"}

    source_video = tmp_path / "source.mp4"
    source_video.write_bytes(b"source")
    source_hash = f"sha256:{hashlib.sha256(source_video.read_bytes()).hexdigest()}"
    result = author_hyperframes_project(
        source_video,
        tmp_path / "render",
        inputs["approved_script"]["text"],
        [
            {
                "segment_id": "seg-1",
                "start": 0,
                "end": 1,
                "text": "家长先看孩子能否讲清作品",
            }
        ],
        {},
        inputs["style_selection"],
        {},
        director_plan=plan,
        state_store=store,
        renderer=fake_renderer,
        job_id="job-1",
        generation_id=generation.generation_id,
        render_artifact_id="render-plan-1",
        form="ip_qa",
        source_asset_id="asset-source-1",
        source_content_hash=source_hash,
    )

    assert result == {"state": "authored"}
    assert calls == 1
    binding = store.read_artifact_binding("job-1", "render-plan-1")
    assert binding.artifact_type == "render_plan"
    assert binding.generation_id == generation.generation_id
    assert binding.source_segment_ids == ("seg-1",)


def test_renderer_rejects_stale_generation_before_fake_renderer(tmp_path):
    from app.form_contracts import AuthorityManifest
    from app.form_state_store import FormStateStore, StaleAuthorityError
    from app.hyperframes_renderer import author_hyperframes_project
    from app.production_planning import build_director_plan

    store = FormStateStore(tmp_path / "state.sqlite3")
    store.initialize()
    store.create_job("job-1", input_fingerprint="fp-1")
    generation = store.register_authority_manifest(
        "job-1", AuthorityManifest("ip-v1", (), (), ("approved-script-1",))
    )
    inputs = _task3_director_inputs()
    plan = build_director_plan(
        **inputs,
        state_store=store,
        job_id="job-1",
        generation_id=generation.generation_id,
        artifact_id="director-plan-1",
    )
    snapshot = store.read_job("job-1")
    store.rotate_authority(
        "job-1",
        expected_revision=snapshot.status_revision,
        change_kind="content",
        manifest=AuthorityManifest("ip-v2", (), (), ("approved-script-2",)),
        reason="test stale director plan",
    )
    calls = 0

    def fake_renderer(**kwargs):
        nonlocal calls
        calls += 1
        return {"state": "authored"}

    source_video = tmp_path / "source.mp4"
    source_video.write_bytes(b"source")
    source_hash = f"sha256:{hashlib.sha256(source_video.read_bytes()).hexdigest()}"
    with pytest.raises(StaleAuthorityError):
        author_hyperframes_project(
            source_video,
            tmp_path / "render",
            inputs["approved_script"]["text"],
            [
                {
                    "segment_id": "seg-1",
                    "start": 0,
                    "end": 1,
                    "text": "家长先看孩子能否讲清作品",
                }
            ],
            {},
            inputs["style_selection"],
            {},
            director_plan=plan,
            state_store=store,
            renderer=fake_renderer,
            job_id="job-1",
            generation_id=generation.generation_id,
            render_artifact_id="render-plan-1",
            form="ip_qa",
            source_asset_id="asset-source-1",
            source_content_hash=source_hash,
        )
    assert calls == 0


@pytest.mark.parametrize("partial", ("store",))
def test_renderer_rejects_partial_authoritative_adapter_before_fake_renderer(tmp_path, partial):
    from app.form_contracts import AuthorityManifest
    from app.form_state_store import FormStateStore
    from app.hyperframes_renderer import author_hyperframes_project

    store = FormStateStore(tmp_path / "state.sqlite3")
    store.initialize()
    store.create_job("job-1", input_fingerprint="fp-1")
    generation = store.register_authority_manifest(
        "job-1", AuthorityManifest("ip-v1", (), (), ("approved-script-1",))
    )
    inputs = _task3_director_inputs()
    calls = 0

    def fake_renderer(**kwargs):
        nonlocal calls
        calls += 1
        return {"state": "authored"}

    kwargs = {"state_store": store} if partial == "store" else {"renderer": fake_renderer}
    with pytest.raises(ValueError, match="authoritative"):
        author_hyperframes_project(
            tmp_path / "source.mp4", tmp_path / "render", inputs["approved_script"]["text"],
            [], {}, inputs["style_selection"], {}, **kwargs
        )
    assert calls == 0


@pytest.mark.parametrize(
    "change",
    (
        "source_video_alias",
        "source_asset_id",
        "source_content_hash",
        "text",
        "time",
        "scene",
        "style",
        "brand",
    ),
)
def test_renderer_rejects_same_id_render_request_replacement_before_fake_renderer(tmp_path, change):
    from app.form_contracts import AuthorityManifest
    from app.form_state_store import (
        FormStateStore,
        StateConflictError,
        StaleAuthorityError,
    )
    from app.hyperframes_renderer import author_hyperframes_project
    from app.production_planning import build_director_plan

    store = FormStateStore(tmp_path / "state.sqlite3")
    store.initialize()
    store.create_job("job-1", input_fingerprint="fp-1")
    generation = store.register_authority_manifest(
        "job-1", AuthorityManifest("ip-v1", (), (), ("approved-script-1",))
    )
    inputs = _task3_director_inputs()
    plan = build_director_plan(
        **inputs, state_store=store, job_id="job-1",
        generation_id=generation.generation_id, artifact_id="director-plan-1",
    )
    source_bytes = b"same-authoritative-source"
    (tmp_path / "source-a.mp4").write_bytes(source_bytes)
    (tmp_path / "source-b.mp4").write_bytes(source_bytes)
    source_hash = f"sha256:{hashlib.sha256(source_bytes).hexdigest()}"
    request = {
        "source_video": str(tmp_path / "nested" / ".." / "source-a.mp4"),
        "source_asset_id": "asset-source-a",
        "source_content_hash": source_hash,
        "approved_script": inputs["approved_script"]["text"],
        "segments": [{"segment_id": "seg-1", "start": 0, "end": 1, "text": "家长先看孩子能否讲清作品"}],
        "scene": {"route": "one"},
        "style": inputs["style_selection"],
        "brand": {"colors": {"accent": "#111111"}},
    }
    calls = 0

    def fake_renderer(**kwargs):
        nonlocal calls
        calls += 1
        return {"state": "authored"}

    def render(payload):
        return author_hyperframes_project(
            payload["source_video"], tmp_path / "render", payload["approved_script"],
            payload["segments"], payload["scene"], payload["style"], payload["brand"],
            director_plan=plan, state_store=store, renderer=fake_renderer,
            job_id="job-1", generation_id=generation.generation_id,
            render_artifact_id="render-plan-1", form="ip_qa",
            source_asset_id=payload["source_asset_id"],
            source_content_hash=payload["source_content_hash"],
        )

    render(request)
    original_binding = store.read_artifact_binding("job-1", "render-plan-1")
    replacement = json.loads(json.dumps(request))
    if change == "source_video_alias":
        replacement["source_video"] = str(tmp_path / "source-b.mp4")
    elif change == "source_asset_id":
        replacement["source_asset_id"] = "asset-source-b"
    elif change == "source_content_hash":
        replacement["source_content_hash"] = "sha256:source-b"
    elif change == "text":
        replacement["segments"][0]["text"] = "同 ID 替换文案"
    elif change == "time":
        replacement["segments"][0]["end"] = 2
    elif change == "scene":
        replacement["scene"] = {"route": "replacement"}
    elif change == "style":
        replacement["style"]["parameters"] = {"pace": "slow"}
    else:
        replacement["brand"]["colors"]["accent"] = "#222222"
    expected_error = {
        "source_content_hash": ValueError,
        "text": StaleAuthorityError,
        "time": StaleAuthorityError,
        "style": StaleAuthorityError,
    }.get(change, StateConflictError)
    with pytest.raises(expected_error):
        render(replacement)
    assert calls == 1
    binding = store.read_artifact_binding("job-1", "render-plan-1")
    assert binding == original_binding


def test_renderer_normalizes_equivalent_source_video_alias_for_exact_replay(tmp_path):
    from app.form_contracts import AuthorityManifest
    from app.form_state_store import FormStateStore
    from app.hyperframes_renderer import author_hyperframes_project
    from app.production_planning import build_director_plan

    store = FormStateStore(tmp_path / "state.sqlite3")
    store.initialize()
    store.create_job("job-1", input_fingerprint="fp-1")
    generation = store.register_authority_manifest(
        "job-1", AuthorityManifest("ip-v1", (), (), ("approved-script-1",))
    )
    inputs = _task3_director_inputs()
    plan = build_director_plan(
        **inputs, state_store=store, job_id="job-1",
        generation_id=generation.generation_id, artifact_id="director-plan-1",
    )
    source_bytes = b"equivalent-source-alias"
    (tmp_path / "source-a.mp4").write_bytes(source_bytes)
    source_hash = f"sha256:{hashlib.sha256(source_bytes).hexdigest()}"
    calls = 0

    def fake_renderer(**kwargs):
        nonlocal calls
        calls += 1
        return {"state": "authored"}

    common = {
        "output_dir": tmp_path / "render",
        "approved_script": inputs["approved_script"]["text"],
        "aligned_segments": [{"segment_id": "seg-1", "start": 0, "end": 1, "text": "家长先看孩子能否讲清作品"}],
        "scene_plan": {},
        "style_selection": inputs["style_selection"],
        "brand_profile": {"colors": {"accent": "#111111"}},
        "director_plan": plan,
        "state_store": store,
        "renderer": fake_renderer,
        "job_id": "job-1",
        "generation_id": generation.generation_id,
        "render_artifact_id": "render-plan-1",
        "form": "ip_qa",
        "source_asset_id": "asset-source-a",
        "source_content_hash": source_hash,
    }
    author_hyperframes_project(
        source_video=tmp_path / "nested" / ".." / "source-a.mp4", **common
    )
    author_hyperframes_project(source_video=tmp_path / "source-a.mp4", **common)
    assert calls == 2


@pytest.mark.parametrize("source_video", (None, True, 7, 1.5))
def test_renderer_rejects_invalid_authoritative_source_video_before_fake_renderer(
    tmp_path, source_video
):
    from app.form_contracts import AuthorityManifest
    from app.form_state_store import FormStateStore
    from app.hyperframes_renderer import author_hyperframes_project
    from app.production_planning import build_director_plan

    store = FormStateStore(tmp_path / "state.sqlite3")
    store.initialize()
    store.create_job("job-1", input_fingerprint="fp-1")
    generation = store.register_authority_manifest(
        "job-1", AuthorityManifest("ip-v1", (), (), ("approved-script-1",))
    )
    inputs = _task3_director_inputs()
    plan = build_director_plan(
        **inputs, state_store=store, job_id="job-1",
        generation_id=generation.generation_id, artifact_id="director-plan-1",
    )
    calls = 0

    def fake_renderer(**kwargs):
        nonlocal calls
        calls += 1
        return {"state": "authored"}

    before_staging = set(
        Path(tempfile.gettempdir()).glob("hyperframes-source-*")
    )
    with pytest.raises(ValueError, match="source_video"):
        author_hyperframes_project(
            source_video=source_video,
            output_dir=tmp_path / "render",
            approved_script=inputs["approved_script"]["text"],
            aligned_segments=[{"segment_id": "seg-1", "start": 0, "end": 1, "text": "家长先看孩子能否讲清作品"}],
            scene_plan={},
            style_selection=inputs["style_selection"],
            brand_profile={},
            director_plan=plan,
            state_store=store,
            renderer=fake_renderer,
            job_id="job-1",
            generation_id=generation.generation_id,
            render_artifact_id="render-plan-1",
            form="ip_qa",
            source_asset_id="asset-source-a",
            source_content_hash="sha256:source-a",
        )
    assert calls == 0
    with pytest.raises(KeyError):
        store.read_artifact_binding("job-1", "render-plan-1")
    assert not (tmp_path / "render").exists()
    assert set(Path(tempfile.gettempdir()).glob("hyperframes-source-*")) == before_staging


@pytest.mark.parametrize("change", ("missing_form", "form_mismatch", "style_missing", "style_mismatch", "fake_type"))
def test_renderer_rejects_invalid_authoritative_director_envelope_before_fake_renderer(tmp_path, change):
    from app.form_contracts import AuthorityManifest
    from app.form_state_store import FormStateStore, StaleAuthorityError
    from app.hyperframes_renderer import author_hyperframes_project
    from app.production_planning import build_director_plan

    store = FormStateStore(tmp_path / "state.sqlite3")
    store.initialize()
    store.create_job("job-1", input_fingerprint="fp-1")
    generation = store.register_authority_manifest(
        "job-1", AuthorityManifest("ip-v1", (), (), ("approved-script-1",))
    )
    inputs = _task3_director_inputs()
    plan = build_director_plan(
        **inputs, state_store=store, job_id="job-1",
        generation_id=generation.generation_id, artifact_id="director-plan-1",
    )
    style = dict(inputs["style_selection"])
    if change == "missing_form":
        form = ""
    else:
        form = "solo_talk" if change == "form_mismatch" else "ip_qa"
    if change == "style_missing":
        style.pop("style_id")
    if change == "style_mismatch":
        style["style_id"] = "minimal_business"
    if change == "fake_type":
        plan["artifact_type"] = "render_plan"
    calls = 0

    def fake_renderer(**kwargs):
        nonlocal calls
        calls += 1
        return {"state": "authored"}

    source_video = tmp_path / "source.mp4"
    source_video.write_bytes(b"source")
    source_hash = f"sha256:{hashlib.sha256(source_video.read_bytes()).hexdigest()}"
    error = StaleAuthorityError if change == "fake_type" else ValueError
    with pytest.raises(error):
        author_hyperframes_project(
            source_video, tmp_path / "render", inputs["approved_script"]["text"],
            [{"segment_id": "seg-1", "start": 0, "end": 1, "text": "家长先看孩子能否讲清作品"}],
            {}, style, {}, director_plan=plan, state_store=store, renderer=fake_renderer,
            job_id="job-1", generation_id=generation.generation_id,
            render_artifact_id="render-plan-1", form=form,
            source_asset_id="asset-source-1",
            source_content_hash=source_hash,
        )
    assert calls == 0


def test_authoritative_director_plan_rejects_source_missing_explicit_approval_or_alignment(tmp_path):
    from app.form_contracts import AuthorityManifest
    from app.form_state_store import FormStateStore
    from app.production_planning import build_director_plan

    store = FormStateStore(tmp_path / "state.sqlite3")
    store.initialize()
    store.create_job("job-1", input_fingerprint="fp-1")
    generation = store.register_authority_manifest(
        "job-1", AuthorityManifest("ip-v1", (), (), ("approved-script-1",))
    )
    inputs = _task3_director_inputs()
    inputs["aligned_script_segments"] = [
        {"segment_id": "seg-1", "approved_text": "家长先看孩子能否讲清作品", "narrative_slot": "question"}
    ]
    with pytest.raises(ValueError, match="approved source segments"):
        build_director_plan(
            **inputs, state_store=store, job_id="job-1",
            generation_id=generation.generation_id, artifact_id="director-plan-1",
        )


def _task3_review_fixture(tmp_path):
    from app.form_contracts import AuthorityManifest
    from app.form_state_store import FormStateStore
    from app.production_planning import build_director_plan

    source_video = tmp_path / "source.mp4"
    source_video.write_bytes(b"task-3b-authoritative-source")
    source_content_hash = (
        f"sha256:{hashlib.sha256(source_video.read_bytes()).hexdigest()}"
    )
    store = FormStateStore(tmp_path / "state.sqlite3")
    store.initialize()
    store.create_job("job-1", input_fingerprint="fp-1")
    generation = store.register_authority_manifest(
        "job-1", AuthorityManifest("ip-v1", (), (), ("approved-script-1",))
    )
    inputs = _task3_director_inputs()
    plan = build_director_plan(
        **inputs,
        state_store=store,
        job_id="job-1",
        generation_id=generation.generation_id,
        artifact_id="director-plan-1",
    )
    return {
        "store": store,
        "generation": generation,
        "inputs": inputs,
        "plan": plan,
        "source_video": source_video,
        "source_content_hash": source_content_hash,
        "output_dir": tmp_path / "render",
        "segments": [
            {
                "segment_id": "seg-1",
                "start": 0.0,
                "end": 1.0,
                "text": "家长先看孩子能否讲清作品",
            }
        ],
    }


def _task3_authoritative_kwargs(fixture, *, renderer=None):
    kwargs = {
        "source_video": fixture["source_video"],
        "output_dir": fixture["output_dir"],
        "approved_script": fixture["inputs"]["approved_script"]["text"],
        "aligned_segments": json.loads(json.dumps(fixture["segments"])),
        "scene_plan": {"route": "authoritative"},
        "style_selection": json.loads(
            json.dumps(fixture["inputs"]["style_selection"])
        ),
        "brand_profile": {"colors": {"accent": "#111111"}},
        "director_plan": fixture["plan"],
        "state_store": fixture["store"],
        "job_id": "job-1",
        "generation_id": fixture["generation"].generation_id,
        "render_artifact_id": "render-plan-review-1",
        "form": "ip_qa",
        "source_asset_id": "asset-source-1",
        "source_content_hash": fixture["source_content_hash"],
    }
    if renderer is not None:
        kwargs["renderer"] = renderer
    return kwargs


def _task3_round3_profile_binding(*, snapshot_id="snapshot-1"):
    return {
        "ip_id": " ip-1 ",
        "content_lane_id": " lane-1 ",
        "profile_version": "2",
        "profile_snapshot_id": f" {snapshot_id} ",
        "profile_snapshot_sha256": " sha256:profile-1 ",
        "ignored": "not-authoritative",
    }


def _task3_round3_fallback_event(*, event_id="fallback-1"):
    return {
        "event_id": event_id,
        "trigger": "authorization_missing",
        "original_plan": "digital-human",
        "fallback_plan": "source-video",
        "source_segment_ids": ["seg-1"],
        "status": "recorded",
        "stage": "render",
        "original_route": "digital-human",
        "fallback_route": "source-video",
        "reason_code": "AUTHORIZATION_MISSING",
        "explicit_fallback": True,
        "affected_segment_ids": ["seg-1"],
        "requires_user_review": False,
    }


def _task3_round3_staging_dirs():
    import tempfile

    return set(Path(tempfile.gettempdir()).glob("hyperframes-source-*"))


def _assert_task3_render_unbound(fixture):
    with pytest.raises(KeyError):
        fixture["store"].read_artifact_binding(
            "job-1", "render-plan-review-1"
        )
    assert not fixture["output_dir"].exists()


def test_task3_round3_direct_author_exact_metadata_replay_uses_normalized_values(
    tmp_path,
):
    from app.hyperframes_renderer import author_hyperframes_project

    fixture = _task3_review_fixture(tmp_path)
    calls = []

    def fake_renderer(**kwargs):
        calls.append(kwargs)
        return {"state": "authored"}

    expected_profile = {
        "ip_id": "ip-1",
        "content_lane_id": "lane-1",
        "profile_version": 2,
        "profile_snapshot_id": "snapshot-1",
        "profile_snapshot_sha256": "sha256:profile-1",
    }
    expected_fallback = _task3_round3_fallback_event()
    for _ in range(2):
        kwargs = _task3_authoritative_kwargs(fixture, renderer=fake_renderer)
        kwargs.update(
            compatibility_mode=True,
            fallback_event=_task3_round3_fallback_event(),
            profile_snapshot_binding=_task3_round3_profile_binding(),
        )
        assert author_hyperframes_project(**kwargs) == {"state": "authored"}

    assert len(calls) == 2
    for call in calls:
        assert call["compatibility_mode"] is True
        assert call["fallback_event"] == expected_fallback
        assert call["profile_snapshot_binding"] == expected_profile


@pytest.mark.parametrize("change", ("profile", "fallback", "mode"))
def test_task3_round3_direct_author_changed_metadata_replay_conflicts_before_callback(
    tmp_path, change
):
    from app.form_state_store import StateConflictError
    from app.hyperframes_renderer import author_hyperframes_project

    fixture = _task3_review_fixture(tmp_path)
    calls = 0

    def fake_renderer(**kwargs):
        nonlocal calls
        calls += 1
        return {"state": "authored"}

    first = _task3_authoritative_kwargs(fixture, renderer=fake_renderer)
    first.update(
        compatibility_mode=True,
        fallback_event=_task3_round3_fallback_event(),
        profile_snapshot_binding=_task3_round3_profile_binding(),
    )
    author_hyperframes_project(**first)
    second = _task3_authoritative_kwargs(fixture, renderer=fake_renderer)
    second.update(
        compatibility_mode=True,
        fallback_event=_task3_round3_fallback_event(),
        profile_snapshot_binding=_task3_round3_profile_binding(),
    )
    if change == "profile":
        second["profile_snapshot_binding"] = _task3_round3_profile_binding(
            snapshot_id="snapshot-2"
        )
    elif change == "fallback":
        second["fallback_event"] = _task3_round3_fallback_event(
            event_id="fallback-2"
        )
    else:
        second["compatibility_mode"] = False
        second["fallback_event"] = None

    with pytest.raises(StateConflictError):
        author_hyperframes_project(**second)
    assert calls == 1
    assert not fixture["output_dir"].exists()


@pytest.mark.parametrize("malformed", ("profile", "fallback", "mode"))
def test_task3_round3_direct_author_rejects_malformed_metadata_without_side_effects(
    tmp_path, malformed
):
    from app.form_contracts import MissingFallbackRecordError
    from app.hyperframes_renderer import author_hyperframes_project

    fixture = _task3_review_fixture(tmp_path)
    before_staging = _task3_round3_staging_dirs()
    calls = 0

    def fake_renderer(**kwargs):
        nonlocal calls
        calls += 1
        return {"state": "authored"}

    kwargs = _task3_authoritative_kwargs(fixture, renderer=fake_renderer)
    if malformed == "profile":
        kwargs["profile_snapshot_binding"] = {"ip_id": "ip-1"}
    elif malformed == "fallback":
        kwargs.update(compatibility_mode=True, fallback_event={"event_id": "bad"})
    else:
        kwargs["compatibility_mode"] = 1

    expected_error = MissingFallbackRecordError if malformed == "fallback" else ValueError
    with pytest.raises(expected_error):
        author_hyperframes_project(**kwargs)
    assert calls == 0
    _assert_task3_render_unbound(fixture)
    assert _task3_round3_staging_dirs() == before_staging


def test_task3_round3_false_compatibility_rejects_fallback_without_side_effects(
    tmp_path,
):
    from app.hyperframes_renderer import author_hyperframes_project

    fixture = _task3_review_fixture(tmp_path)
    before_staging = _task3_round3_staging_dirs()
    calls = 0

    def fake_renderer(**kwargs):
        nonlocal calls
        calls += 1
        return {"state": "authored"}

    kwargs = _task3_authoritative_kwargs(fixture, renderer=fake_renderer)
    kwargs["fallback_event"] = _task3_round3_fallback_event()
    with pytest.raises(ValueError, match="fallback|compatibility"):
        author_hyperframes_project(**kwargs)
    assert calls == 0
    _assert_task3_render_unbound(fixture)
    assert _task3_round3_staging_dirs() == before_staging


@pytest.mark.parametrize("malformed", ("profile", "fallback", "mode"))
def test_task3_round3_primary_rejects_malformed_metadata_without_side_effects(
    tmp_path, malformed
):
    from app.form_contracts import MissingFallbackRecordError
    from app.hyperframes_renderer import render_hyperframes_primary

    fixture = _task3_review_fixture(tmp_path)
    before_staging = _task3_round3_staging_dirs()
    calls = 0

    def fake_renderer(**kwargs):
        nonlocal calls
        calls += 1
        return {"state": "authored"}

    kwargs = _task3_authoritative_kwargs(fixture, renderer=fake_renderer)
    if malformed == "profile":
        kwargs["profile_snapshot_binding"] = {"ip_id": "ip-1"}
    elif malformed == "fallback":
        kwargs.update(compatibility_mode=True, fallback_event={"event_id": "bad"})
    else:
        kwargs["compatibility_mode"] = "true"

    expected_error = MissingFallbackRecordError if malformed == "fallback" else ValueError
    with pytest.raises(expected_error):
        render_hyperframes_primary(**kwargs)
    assert calls == 0
    _assert_task3_render_unbound(fixture)
    assert _task3_round3_staging_dirs() == before_staging


@pytest.mark.parametrize("change", ("profile", "fallback", "mode"))
def test_task3_round3_primary_changed_metadata_replay_conflicts_before_output(
    tmp_path, change
):
    from app.form_state_store import StateConflictError
    from app.hyperframes_renderer import render_hyperframes_primary

    fixture = _task3_review_fixture(tmp_path)
    calls = 0

    def fake_renderer(**kwargs):
        nonlocal calls
        calls += 1
        return {"state": "authored"}

    first = _task3_authoritative_kwargs(fixture, renderer=fake_renderer)
    first.update(
        compatibility_mode=True,
        fallback_event=_task3_round3_fallback_event(),
        profile_snapshot_binding=_task3_round3_profile_binding(),
    )
    render_hyperframes_primary(**first)
    second = _task3_authoritative_kwargs(fixture, renderer=fake_renderer)
    second.update(
        compatibility_mode=True,
        fallback_event=_task3_round3_fallback_event(),
        profile_snapshot_binding=_task3_round3_profile_binding(),
    )
    if change == "profile":
        second["profile_snapshot_binding"] = _task3_round3_profile_binding(
            snapshot_id="snapshot-2"
        )
    elif change == "fallback":
        second["fallback_event"] = _task3_round3_fallback_event(
            event_id="fallback-2"
        )
    else:
        second["compatibility_mode"] = False
        second["fallback_event"] = None

    with pytest.raises(StateConflictError):
        render_hyperframes_primary(**second)
    assert calls == 1
    assert not (fixture["output_dir"] / "hyperframes-project").exists()


def test_task3_round3_caller_metadata_mutation_cannot_change_callback_or_manifest(
    tmp_path, monkeypatch
):
    import app.hyperframes_renderer as hyperframes

    fixture = _task3_review_fixture(tmp_path)
    profile = _task3_round3_profile_binding()
    fallback = _task3_round3_fallback_event()
    observed = []

    def fake_renderer(**kwargs):
        profile["profile_snapshot_id"] = "mutated"
        fallback["affected_segment_ids"].append("seg-mutated")
        observed.append(kwargs)
        return {"state": "authored"}

    kwargs = _task3_authoritative_kwargs(fixture, renderer=fake_renderer)
    kwargs.update(
        compatibility_mode=True,
        fallback_event=fallback,
        profile_snapshot_binding=profile,
    )
    hyperframes.author_hyperframes_project(**kwargs)
    assert observed[0]["profile_snapshot_binding"]["profile_snapshot_id"] == "snapshot-1"
    assert observed[0]["fallback_event"]["affected_segment_ids"] == ["seg-1"]

    manifest_root = tmp_path / "manifest-case"
    manifest_root.mkdir()
    fixture2 = _task3_review_fixture(manifest_root)
    profile2 = _task3_round3_profile_binding()
    fallback2 = _task3_round3_fallback_event()
    kwargs2 = _task3_authoritative_kwargs(fixture2)
    kwargs2.update(
        compatibility_mode=True,
        fallback_event=fallback2,
        profile_snapshot_binding=profile2,
    )
    original_bind = hyperframes._bind_authoritative_render_plan

    def mutate_caller_metadata_after_prepare(**bind_kwargs):
        profile2["profile_snapshot_id"] = "mutated"
        fallback2["affected_segment_ids"].append("seg-mutated")
        original_bind(**bind_kwargs)

    monkeypatch.setattr(
        hyperframes,
        "_bind_authoritative_render_plan",
        mutate_caller_metadata_after_prepare,
    )
    hyperframes.author_hyperframes_project(**kwargs2)
    manifest = json.loads(
        (fixture2["output_dir"] / "input-manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["profile_snapshot"]["profile_snapshot_id"] == "snapshot-1"
    assert manifest["fallback_event"]["affected_segment_ids"] == ["seg-1"]


@pytest.mark.parametrize(
    "partial",
    (
        "state_store",
        "director_plan",
        "job_id",
        "generation_id",
        "render_artifact_id",
        "form",
        "source_asset_id",
        "source_content_hash",
    ),
)
def test_task3_renderer_rejects_partial_authority_intent_without_side_effects(
    tmp_path, partial
):
    from app.hyperframes_renderer import author_hyperframes_project

    fixture = _task3_review_fixture(tmp_path)
    partial_values = {
        "state_store": fixture["store"],
        "director_plan": fixture["plan"],
        "job_id": "job-1",
        "generation_id": fixture["generation"].generation_id,
        "render_artifact_id": "render-plan-review-1",
        "form": "ip_qa",
        "source_asset_id": "asset-source-1",
        "source_content_hash": fixture["source_content_hash"],
    }
    with pytest.raises(ValueError, match="authoritative"):
        author_hyperframes_project(
            fixture["source_video"],
            fixture["output_dir"],
            fixture["inputs"]["approved_script"]["text"],
            fixture["segments"],
            {},
            fixture["inputs"]["style_selection"],
            {},
            **{partial: partial_values[partial]},
        )
    _assert_task3_render_unbound(fixture)


def test_task3_public_author_has_no_binding_deferral_bypass(tmp_path):
    from app.hyperframes_renderer import author_hyperframes_project

    fixture = _task3_review_fixture(tmp_path)
    calls = 0

    def fake_renderer(**kwargs):
        nonlocal calls
        calls += 1
        return {"state": "should-not-run"}

    with pytest.raises(TypeError, match="bind_authoritative_render"):
        author_hyperframes_project(
            **_task3_authoritative_kwargs(fixture, renderer=fake_renderer),
            bind_authoritative_render=False,
        )
    assert calls == 0
    _assert_task3_render_unbound(fixture)


def test_task3_renderer_only_remains_legacy_execution_substitute(tmp_path):
    from app.hyperframes_renderer import author_hyperframes_project

    fixture = _task3_review_fixture(tmp_path)
    calls = []

    def fake_renderer(**kwargs):
        calls.append(kwargs)
        return {"state": "legacy-substitute"}

    result = author_hyperframes_project(
        fixture["source_video"],
        fixture["output_dir"],
        fixture["inputs"]["approved_script"]["text"],
        fixture["segments"],
        {},
        fixture["inputs"]["style_selection"],
        {},
        renderer=fake_renderer,
    )

    assert result == {"state": "legacy-substitute"}
    assert len(calls) == 1
    assert not fixture["output_dir"].exists()
    with pytest.raises(KeyError):
        fixture["store"].read_artifact_binding(
            "job-1", "render-plan-review-1"
        )


@pytest.mark.parametrize(
    "forgery",
    ("approved_script", "segment_text", "segment_time", "full_style"),
)
def test_task3_renderer_rejects_first_forged_director_request_before_side_effects(
    tmp_path, forgery
):
    from app.form_state_store import StaleAuthorityError
    from app.hyperframes_renderer import author_hyperframes_project

    fixture = _task3_review_fixture(tmp_path)
    calls = 0

    def fake_renderer(**kwargs):
        nonlocal calls
        calls += 1
        return {"state": "authored"}

    kwargs = _task3_authoritative_kwargs(fixture, renderer=fake_renderer)
    if forgery == "approved_script":
        kwargs["approved_script"] += "伪造追加"
    elif forgery == "segment_text":
        kwargs["aligned_segments"][0]["text"] = "伪造替换文案"
    elif forgery == "segment_time":
        kwargs["aligned_segments"][0]["end"] = 2.0
    else:
        kwargs["style_selection"]["parameters"] = {"pace": "slow"}

    with pytest.raises((ValueError, StaleAuthorityError)):
        author_hyperframes_project(**kwargs)
    assert calls == 0
    _assert_task3_render_unbound(fixture)


def test_task3_renderer_rejects_unbound_source_timing_before_side_effects(
    tmp_path
):
    from app.form_contracts import AuthorityManifest
    from app.form_state_store import FormStateStore, StaleAuthorityError
    from app.hyperframes_renderer import author_hyperframes_project
    from app.production_planning import build_director_plan

    fixture = _task3_review_fixture(tmp_path)
    inputs = _task3_director_inputs()
    inputs["aligned_script_segments"][0].pop("start")
    inputs["aligned_script_segments"][0].pop("end")
    store = FormStateStore(tmp_path / "untimed-state.sqlite3")
    store.initialize()
    store.create_job("job-untimed", input_fingerprint="fp-untimed")
    generation = store.register_authority_manifest(
        "job-untimed",
        AuthorityManifest("ip-v1", (), (), ("approved-script-1",)),
    )
    plan = build_director_plan(
        **inputs,
        state_store=store,
        job_id="job-untimed",
        generation_id=generation.generation_id,
        artifact_id="director-plan-untimed",
    )
    calls = 0

    def fake_renderer(**kwargs):
        nonlocal calls
        calls += 1
        return {"state": "authored"}

    kwargs = _task3_authoritative_kwargs(fixture, renderer=fake_renderer)
    kwargs.update(
        state_store=store,
        job_id="job-untimed",
        generation_id=generation.generation_id,
        director_plan=plan,
        render_artifact_id="render-plan-untimed",
        output_dir=tmp_path / "untimed-render",
    )
    with pytest.raises((ValueError, StaleAuthorityError)):
        author_hyperframes_project(**kwargs)
    assert calls == 0
    with pytest.raises(KeyError):
        store.read_artifact_binding("job-untimed", "render-plan-untimed")
    assert not (tmp_path / "untimed-render").exists()


def test_task3_renderer_rejects_replaced_source_bytes_with_old_hash(tmp_path):
    from app.hyperframes_renderer import author_hyperframes_project

    fixture = _task3_review_fixture(tmp_path)
    fixture["source_video"].write_bytes(b"replaced-source-bytes")
    calls = 0

    def fake_renderer(**kwargs):
        nonlocal calls
        calls += 1
        return {"state": "authored"}

    with pytest.raises(ValueError, match="hash|SHA-256|sha256"):
        author_hyperframes_project(
            **_task3_authoritative_kwargs(fixture, renderer=fake_renderer)
        )
    assert calls == 0
    _assert_task3_render_unbound(fixture)


def test_task3_renderer_exact_request_passes_bound_source_and_style_to_substitute(
    tmp_path
):
    from app.hyperframes_renderer import author_hyperframes_project

    fixture = _task3_review_fixture(tmp_path)
    calls = []

    def fake_renderer(**kwargs):
        calls.append(
            {
                **kwargs,
                "source_exists_during_call": Path(kwargs["source_video"]).is_file(),
                "source_bytes": Path(kwargs["source_video"]).open("rb").read(),
            }
        )
        return {"state": "authored"}

    result = author_hyperframes_project(
        **_task3_authoritative_kwargs(fixture, renderer=fake_renderer)
    )

    assert result == {"state": "authored"}
    assert len(calls) == 1
    assert calls[0]["source_video"] != fixture["source_video"]
    assert calls[0]["source_exists_during_call"] is True
    assert calls[0]["source_bytes"] == b"task-3b-authoritative-source"
    assert not Path(calls[0]["source_video"]).exists()
    assert calls[0]["output_dir"] == fixture["output_dir"]
    assert calls[0]["approved_script"] == fixture["inputs"]["approved_script"]["text"]
    assert calls[0]["aligned_segments"] == fixture["segments"]
    assert calls[0]["scene_plan"] == {"route": "authoritative"}
    assert calls[0]["style_selection"] == fixture["inputs"]["style_selection"]
    assert calls[0]["brand_profile"] == {"colors": {"accent": "#111111"}}
    assert calls[0]["director_plan"] == fixture["plan"]
    assert calls[0]["compatibility_mode"] is False
    assert calls[0]["fallback_event"] is None
    assert calls[0]["profile_snapshot_binding"] is None
    binding = fixture["store"].read_artifact_binding(
        "job-1", "render-plan-review-1"
    )
    assert binding.artifact_type == "render_plan"
    assert binding.source_segment_ids == ("seg-1",)


def test_task3_authoritative_primary_substitute_binds_staged_source_and_cleans_up(
    tmp_path
):
    import app.hyperframes_renderer as hyperframes

    fixture = _task3_review_fixture(tmp_path)
    calls = []

    def fake_renderer(**kwargs):
        staged = Path(kwargs["source_video"])
        fixture["source_video"].replace(tmp_path / "replaced-original.mp4")
        fixture["source_video"].write_bytes(b"replacement-after-staging")
        calls.append((staged, staged.open("rb").read(), dict(kwargs)))
        return {"state": "substitute"}

    result = hyperframes.render_hyperframes_primary(
        **_task3_authoritative_kwargs(fixture, renderer=fake_renderer)
    )

    assert result == {"state": "substitute"}
    assert len(calls) == 1
    staged, staged_bytes, kwargs = calls[0]
    assert staged != fixture["source_video"]
    assert staged_bytes == b"task-3b-authoritative-source"
    assert kwargs["approved_script"] == fixture["inputs"]["approved_script"]["text"]
    assert kwargs["aligned_segments"] == fixture["segments"]
    assert kwargs["style_selection"] == fixture["inputs"]["style_selection"]
    assert kwargs["director_plan"] == fixture["plan"]
    assert not staged.exists()
    assert fixture["store"].read_artifact_binding(
        "job-1", "render-plan-review-1"
    ).artifact_type == "render_plan"


def test_task3_authoritative_staging_streams_without_path_read_bytes(
    tmp_path, monkeypatch
):
    from app.hyperframes_renderer import author_hyperframes_project

    fixture = _task3_review_fixture(tmp_path)
    large_bytes = b"large-video-block" * 131072
    fixture["source_video"].write_bytes(large_bytes)
    fixture["source_content_hash"] = (
        f"sha256:{hashlib.sha256(large_bytes).hexdigest()}"
    )
    observed = []

    def forbidden_read_bytes(self):
        raise AssertionError("authoritative staging must stream")

    def fake_renderer(**kwargs):
        with Path(kwargs["source_video"]).open("rb") as source:
            observed.append(hashlib.sha256(source.read()).hexdigest())
        return {"state": "authored"}

    monkeypatch.setattr(Path, "read_bytes", forbidden_read_bytes)
    author_hyperframes_project(
        **_task3_authoritative_kwargs(fixture, renderer=fake_renderer)
    )

    assert observed == [hashlib.sha256(large_bytes).hexdigest()]


@pytest.mark.parametrize("change", ("scene", "brand"))
def test_task3_authoritative_primary_replay_conflict_precedes_output(
    tmp_path, monkeypatch, change
):
    import app.hyperframes_renderer as hyperframes
    from app.form_state_store import StateConflictError

    fixture = _task3_review_fixture(tmp_path)
    first = _task3_authoritative_kwargs(
        fixture, renderer=lambda **kwargs: {"state": "bound"}
    )
    hyperframes.render_hyperframes_primary(**first)
    fixture["output_dir"].mkdir(parents=True, exist_ok=True)
    fixture["output_dir"].rmdir()

    second = _task3_authoritative_kwargs(fixture)
    if change == "scene":
        second["scene_plan"] = {"route": "changed"}
    else:
        second["brand_profile"] = {"colors": {"accent": "#222222"}}
    cli_calls = 0

    def fake_cli(*args, **kwargs):
        nonlocal cli_calls
        cli_calls += 1
        return {}

    monkeypatch.setattr(
        hyperframes, "hyperframes_preflight", lambda runtime_dir: {"ready": True}
    )
    monkeypatch.setattr(hyperframes, "render_hyperframes_project", fake_cli)
    with pytest.raises(StateConflictError):
        hyperframes.render_hyperframes_primary(**second)
    assert cli_calls == 0
    assert not fixture["output_dir"].exists()


def test_task3_authoritative_primary_without_renderer_reaches_builtin_path(
    tmp_path, monkeypatch
):
    import app.hyperframes_renderer as hyperframes

    fixture = _task3_review_fixture(tmp_path)
    preflight_calls = []
    cli_calls = []

    def fake_preflight(runtime_dir):
        project_dir = fixture["output_dir"] / "hyperframes-project"
        assert not project_dir.exists()
        preflight_calls.append(runtime_dir)
        return {"ready": True}

    def fake_cli(project_dir, *, runtime_dir, quality):
        assert (project_dir / "index.html").is_file()
        with (project_dir / "media" / "source.mp4").open("rb") as source:
            assert source.read() == b"task-3b-authoritative-source"
        cli_calls.append((project_dir, runtime_dir, quality))
        return {
            "state": "rendered",
            "renderer": "HyperFrames",
            "project_dir": str(project_dir),
            "final_video": str(project_dir / "final.mp4"),
            "reports": {},
            "fallback_used": False,
        }

    monkeypatch.setattr(hyperframes, "hyperframes_preflight", fake_preflight)
    monkeypatch.setattr(hyperframes, "render_hyperframes_project", fake_cli)
    kwargs = _task3_authoritative_kwargs(fixture)
    kwargs["output_dir"] = fixture["output_dir"]
    kwargs["runtime_dir"] = tmp_path / "runtime"
    result = hyperframes.render_hyperframes_primary(**kwargs)

    assert result["state"] == "rendered"
    assert len(preflight_calls) == 1
    assert len(cli_calls) == 1
    assert fixture["store"].read_artifact_binding(
        "job-1", "render-plan-review-1"
    ).artifact_type == "render_plan"


def test_task3_authoritative_primary_preflight_failure_leaves_no_render_binding(
    tmp_path, monkeypatch
):
    import app.hyperframes_renderer as hyperframes

    fixture = _task3_review_fixture(tmp_path)
    cli_calls = 0

    def fake_cli(*args, **kwargs):
        nonlocal cli_calls
        cli_calls += 1
        return {}

    monkeypatch.setattr(
        hyperframes, "hyperframes_preflight", lambda runtime_dir: {"ready": False}
    )
    monkeypatch.setattr(hyperframes, "render_hyperframes_project", fake_cli)
    kwargs = _task3_authoritative_kwargs(fixture)
    kwargs["runtime_dir"] = tmp_path / "runtime"
    result = hyperframes.render_hyperframes_primary(**kwargs)

    assert result["state"] == "render_repair_required"
    assert cli_calls == 0
    assert not fixture["output_dir"].exists()
    with pytest.raises(KeyError):
        fixture["store"].read_artifact_binding(
            "job-1", "render-plan-review-1"
        )


def test_task3_legacy_question_slot_alias_remains_compatible():
    from app.production_planning import build_director_plan

    plan = build_director_plan(**_task3_director_inputs())

    assert plan["shot_plan"][0]["narrative_slot"] == "question_hook"


def test_paid_outbox_boundary_uses_sqlite_and_only_injected_provider(tmp_path):
    from app.form_contracts import AuthorityManifest
    from app.form_state_store import FormStateStore

    store = FormStateStore(tmp_path / "paid-boundary.sqlite3")
    store.initialize()
    created = store.create_job("job-boundary", input_fingerprint="fp")
    generation = store.register_authority_manifest(
        created.job_id,
        AuthorityManifest("ip-v1", (), (), ("script-1",)),
    )
    artifact = store.bind_artifact(
        created.job_id,
        artifact_id="render-boundary",
        artifact_type="render_plan",
        generation_id=generation.generation_id,
        content_hash="sha256:render-boundary",
        source_segment_ids=("segment-1",),
    )
    confirmed = store.transition(
        created.job_id,
        expected_revision=created.status_revision,
        status="FORM_CONFIRMED",
        payload={"form_selection": {"form_type": "solo_talk"}},
    )
    payload = {"prompt": "provider payload"}
    payload_hash = "sha256:" + hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    intent, pending = store.create_paid_intent(
        job_id=created.job_id,
        generation_id=generation.generation_id,
        operation="digital_human.render",
        provider="injected-only",
        idempotency_key="boundary-key",
        payload=payload,
        payload_hash=payload_hash,
        artifact_id=artifact.artifact_id,
        artifact_hash=artifact.artifact_hash,
        expected_revision=confirmed.status_revision,
    )
    observed = []

    completed = one_click_jobs.execute_paid_outbox_intent(
        state_store=store,
        intent_id=intent.intent_id,
        lease_owner="worker-a",
        expected_revision=pending.status_revision,
        provider_call=lambda claimed: (
            observed.append((claimed.idempotency_key, dict(claimed.payload)))
            or {"provider_receipt_ref": "receipt-boundary"}
        ),
    )

    assert observed == [("boundary-key", payload)]
    assert completed is not None
    assert completed[0].provider_receipt_ref == "receipt-boundary"


def test_candidate_media_route_never_calls_paid_provider():
    from app.media_engines import route_form_media

    result = route_form_media(
        {"shot_id": "candidate-shot", "semantic_role": "illustration"},
        "solo_talk",
        [],
        [],
        [],
    )

    assert result["paid_call"] is None


def test_one_click_authority_rotation_updates_sqlite_and_compatibility_read():
    from app.form_contracts import AuthorityManifest

    with tempfile.TemporaryDirectory() as temp, patch(
        "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
    ):
        job_id = "b" * 12
        store = one_click_jobs._form_state_store(job_id)
        created = store.create_job(job_id, input_fingerprint="fp-wrapper")
        old_generation = store.register_authority_manifest(
            job_id,
            AuthorityManifest("ip-v1", (), (), ("script-1",)),
        )
        confirmed = store.transition(
            job_id,
            expected_revision=created.status_revision,
            status="FORM_CONFIRMED",
            payload={
                "job_id": job_id,
                "workflow_schema_version": one_click_jobs.CURRENT_WORKFLOW_SCHEMA_VERSION,
                "state": "awaiting_final_review",
                "stage": "FORM_CONFIRMED",
                "form_selection": {"form_type": "solo_talk"},
            },
        )
        store.write_compatibility_mirror(job_id)

        rotated = one_click_jobs.rotate_one_click_authority(
            job_id,
            expected_revision=confirmed.status_revision,
            change_kind="content",
            manifest=AuthorityManifest("ip-v2", (), (), ("script-2",)),
            reason="content changed",
        )
        persisted = load_one_click_job(job_id, include_render=False)
        mirror = json.loads(one_click_jobs.status_path(job_id).read_text(encoding="utf-8"))

    assert rotated["stage"] == "FORM_SELECTION_REQUIRED"
    assert rotated["publish_allowed"] is False
    assert rotated["committed"] is True
    assert rotated["mirror_sync"] == "synced"
    assert rotated["rotation_id"] == rotated["rotation_result"]["rotation_id"]
    assert rotated["rotation_result"]["new_generation_id"] == persisted["authority_rotation"]["new_generation_id"]
    assert persisted["stage"] == "FORM_SELECTION_REQUIRED"
    assert persisted["status_revision"] == confirmed.status_revision + 1
    assert persisted["authority_rotation"]["from_generation_id"] == old_generation.generation_id
    assert mirror["authority_rotation"] == persisted["authority_rotation"]


def test_one_click_rotation_mirror_failure_reports_committed_result():
    from app.form_contracts import AuthorityManifest
    from app.form_state_store import FormStateStore

    with tempfile.TemporaryDirectory() as temp, patch(
        "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
    ):
        job_id = "c" * 12
        store = one_click_jobs._form_state_store(job_id)
        created = store.create_job(job_id, input_fingerprint="fp-mirror-failure")
        old_generation = store.register_authority_manifest(
            job_id,
            AuthorityManifest("ip-v1", (), (), ("script-1",)),
        )
        confirmed = store.transition(
            job_id,
            expected_revision=created.status_revision,
            status="FORM_CONFIRMED",
            payload={
                "job_id": job_id,
                "workflow_schema_version": one_click_jobs.CURRENT_WORKFLOW_SCHEMA_VERSION,
                "state": "awaiting_final_review",
                "stage": "FORM_CONFIRMED",
                "form_selection": {"form_type": "solo_talk"},
            },
        )

        with patch.object(
            FormStateStore,
            "write_compatibility_mirror",
            side_effect=OSError("mirror disk failure"),
        ), pytest.raises(one_click_jobs.PostCommitMirrorSyncError) as captured:
            one_click_jobs.rotate_one_click_authority(
                job_id,
                expected_revision=confirmed.status_revision,
                change_kind="content",
                manifest=AuthorityManifest("ip-v2", (), (), ("script-2",)),
                reason="content changed",
            )

        error = captured.value
        persisted = store.read_job(job_id)
        current_generation = store.current_authority_generation(job_id)

    assert error.committed is True
    assert error.mirror_sync == "failed"
    assert error.rotation_id == persisted.payload["authority_rotation"]["rotation_id"]
    assert error.new_generation_id == current_generation.generation_id
    assert error.new_generation_id != old_generation.generation_id
    assert error.status == "FORM_SELECTION_REQUIRED"
    assert isinstance(error.original_error, OSError)
    assert persisted.status_revision == confirmed.status_revision + 1


def test_task6_public_save_rejects_stale_sqlite_revision():
    from app.form_state_store import StateConflictError

    with tempfile.TemporaryDirectory() as temp, patch(
        "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
    ):
        job = prepare_one_click_job("https://v.douyin.com/task6-cas/")
        stale = load_one_click_job(job["job_id"], include_render=False)
        one_click_jobs.update_one_click_job(job["job_id"], message="newer sqlite state")

        stale["message"] = "stale compatibility writer"
        with pytest.raises(StateConflictError):
            one_click_jobs.save_one_click_job(stale)

        current = load_one_click_job(job["job_id"], include_render=False)

    assert current["message"] == "newer sqlite state"


def test_task6_confirmed_form_uses_one_current_generation_without_paid_calls():
    with tempfile.TemporaryDirectory() as temp, patch(
        "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
    ), patch(
        "app.one_click_jobs.render_style_storyboards",
        side_effect=lambda candidates, *_args: candidates,
    ), patch("app.one_click_jobs.render_digital_human") as digital_human, patch(
        "app.one_click_jobs.generate_visual_materials"
    ) as visual_materials:
        waiting = _prepare_form_waiting_job(Path(temp))
        selection = _valid_form_selection_payload(waiting)

        confirmed = one_click_jobs.select_form(waiting["job_id"], selection)
        continued = load_one_click_job(waiting["job_id"], include_render=False)
        generation = one_click_jobs._form_state_store(
            waiting["job_id"]
        ).current_authority_generation(waiting["job_id"])

    assert confirmed["authority_generation_id"] == generation.generation_id
    assert continued["authority_generation_id"] == generation.generation_id
    assert confirmed["paid_calls"] == []
    digital_human.assert_not_called()
    visual_materials.assert_not_called()


def test_task6_cross_process_mirror_never_replaces_newer_revision(tmp_path):
    from app.form_state_store import FormStateStore

    db_path = tmp_path / "form-state.sqlite3"
    mirror_path = tmp_path / "status.json"
    store = FormStateStore(db_path, mirror_path=mirror_path)
    store.initialize()
    created = store.create_job("job-mirror", input_fingerprint="fp")
    store.write_compatibility_mirror(created.job_id)
    revision_one = store.transition(
        created.job_id,
        expected_revision=created.status_revision,
        status="FORM_OPTIONS_READY",
        payload={"job_id": created.job_id, "stage": "FORM_OPTIONS_READY"},
    )
    revision_two = store.transition(
        created.job_id,
        expected_revision=revision_one.status_revision,
        status="FORM_CONFIRMED",
        payload={"job_id": created.job_id, "stage": "FORM_CONFIRMED"},
    )
    context = multiprocessing.get_context("fork")
    stale_reader_ready = context.Event()
    fresh_writer_done = context.Event()
    stale_writer = context.Process(
        target=_task6_write_compatibility_mirror,
        args=(
            str(db_path),
            str(mirror_path),
            created.job_id,
            revision_one,
            stale_reader_ready,
            fresh_writer_done,
        ),
    )
    fresh_writer = context.Process(
        target=_task6_write_compatibility_mirror,
        args=(
            str(db_path),
            str(mirror_path),
            created.job_id,
            revision_two,
            None,
            fresh_writer_done,
        ),
    )

    stale_writer.start()
    assert stale_reader_ready.wait(2)
    fresh_writer.start()
    stale_writer.join(3)
    fresh_writer.join(3)

    assert stale_writer.exitcode == 0
    assert fresh_writer.exitcode == 0
    mirror = json.loads(mirror_path.read_text(encoding="utf-8"))
    assert mirror["status_revision"] == revision_two.status_revision
    assert mirror["stage"] == "FORM_CONFIRMED"


def test_task6_qa_and_review_package_fail_closed_for_old_generation(tmp_path):
    from app.form_contracts import AuthorityManifest
    from app.form_state_store import FormStateStore

    store = FormStateStore(tmp_path / "form-state.sqlite3")
    store.initialize()
    created = store.create_job("job-task6-qa", input_fingerprint="fp")
    old_generation = store.register_authority_manifest(
        created.job_id,
        AuthorityManifest("ip-v1", (), (), ("script-v1",)),
    )
    director_plan, render_artifacts, context = _form_qa_fixture()
    director_plan["generation_id"] = old_generation.generation_id
    render_artifacts["generation_id"] = old_generation.generation_id
    store.rotate_authority(
        created.job_id,
        expected_revision=created.status_revision,
        change_kind="content",
        manifest=AuthorityManifest("ip-v2", (), (), ("script-v2",)),
        reason="confirmed content changed",
    )

    report = one_click_jobs.run_form_qa(
        director_plan,
        render_artifacts,
        context,
        state_store=store,
        job_id=created.job_id,
        generation_id=old_generation.generation_id,
    )
    package = one_click_jobs.build_review_package(
        created.job_id,
        director_plan,
        render_artifacts,
        context,
        state_store=store,
        generation_id=old_generation.generation_id,
    )

    assert "stale_authority_binding" in report["blocking_issues"]
    assert report["publish_allowed"] is False
    assert "stale_authority_binding" in package["form_qa"]["blocking_issues"]
    assert package["publish_allowed"] is False


def test_task6_final_review_rejects_rotated_authority_binding():
    from app.form_contracts import AuthorityManifest

    with tempfile.TemporaryDirectory() as temp, patch(
        "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
    ):
        job, director_plan, render_artifacts, context = _seed_form_qa_job()
        store = one_click_jobs._form_state_store(job["job_id"])
        generation = store.current_authority_generation(job["job_id"])
        director_plan["generation_id"] = generation.generation_id
        render_artifacts["generation_id"] = generation.generation_id
        reviewed = one_click_jobs.persist_form_qa_review(
            job["job_id"], director_plan, render_artifacts, context
        )
        one_click_jobs.rotate_one_click_authority(
            job["job_id"],
            expected_revision=reviewed["status_revision"],
            change_kind="content",
            manifest=AuthorityManifest(
                "ip-v2", ("fact-v1",), (), ("script-v2",)
            ),
            reason="content changed after QA",
        )

        with pytest.raises(ValueError, match="stale_authority_binding"):
            one_click_jobs.complete_after_form_review(
                job["job_id"], approved_by="reviewer-task6"
            )
        current = load_one_click_job(job["job_id"], include_render=False)

    assert current["publish_allowed"] is False


def test_task6_regular_mutation_mirror_failure_reports_committed_contract():
    from app.form_state_store import FormStateStore, PostCommitMirrorSyncError

    with tempfile.TemporaryDirectory() as temp, patch(
        "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
    ):
        job = prepare_one_click_job("https://v.douyin.com/task6-postcommit/")
        before = load_one_click_job(job["job_id"], include_render=False)
        with patch.object(
            FormStateStore,
            "write_compatibility_mirror",
            side_effect=OSError("mirror failed"),
        ), pytest.raises(PostCommitMirrorSyncError) as captured:
            one_click_jobs.update_one_click_job(
                job["job_id"], message="committed despite mirror failure"
            )
        persisted = one_click_jobs._form_state_store(job["job_id"]).read_job(
            job["job_id"]
        )

    error = captured.value
    assert error.committed is True
    assert error.job_id == job["job_id"]
    assert error.intent_id is None
    assert error.status_revision == before["status_revision"] + 1
    assert error.status_revision == persisted.status_revision
    assert error.status == persisted.status
    assert error.receipt is None
    assert error.reconciliation_required is True
    assert error.reconciliation_action == "retry_compatibility_mirror_from_sqlite"
    assert persisted.payload["message"] == "committed despite mirror failure"


def test_task6_qa_and_review_fail_closed_without_current_generation(tmp_path):
    from app.form_state_store import FormStateStore

    store = FormStateStore(tmp_path / "form-state.sqlite3")
    store.initialize()
    created = store.create_job("job-no-authority", input_fingerprint="fp")
    director_plan, render_artifacts, context = _form_qa_fixture()

    report = one_click_jobs.run_form_qa(
        director_plan,
        render_artifacts,
        context,
        state_store=store,
        job_id=created.job_id,
    )
    package = one_click_jobs.build_review_package(
        created.job_id,
        director_plan,
        render_artifacts,
        context,
        state_store=store,
    )

    assert "stale_authority_binding" in report["blocking_issues"]
    assert report["publish_allowed"] is False
    assert "stale_authority_binding" in package["form_qa"]["blocking_issues"]
    assert package["publish_allowed"] is False


def test_task6_form_confirmation_failure_leaves_no_partial_confirmed_state():
    from app.form_state_store import FormStateStore

    with tempfile.TemporaryDirectory() as temp, patch(
        "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
    ):
        with patch(
            "app.one_click_jobs.render_style_storyboards",
            side_effect=lambda candidates, *_args: candidates,
        ), patch.object(
            FormStateStore,
            "confirm_form_with_initial_authority",
            side_effect=RuntimeError("atomic confirmation failed"),
            create=True,
        ), pytest.raises(RuntimeError, match="atomic confirmation failed"):
            waiting = _prepare_form_waiting_job(Path(temp))
            one_click_jobs.select_form(
                waiting["job_id"], _valid_form_selection_payload(waiting)
            )

        current = load_one_click_job(waiting["job_id"], include_render=False)
        assert current["state"] == waiting["state"]
        assert current["stage"] == waiting["stage"]
        assert current["status_revision"] == waiting["status_revision"]
        assert current.get("form_selection") is None
        with pytest.raises(KeyError):
            one_click_jobs._form_state_store(
                waiting["job_id"]
            ).current_authority_generation(waiting["job_id"])


def test_task6_new_generation_review_can_complete_after_historical_rotation():
    from app.form_contracts import AuthorityManifest

    with tempfile.TemporaryDirectory() as temp, patch(
        "app.one_click_jobs.ONE_CLICK_DIR", Path(temp)
    ):
        job, director_plan, render_artifacts, context = _seed_form_qa_job()
        store = one_click_jobs._form_state_store(job["job_id"])
        first_generation = store.current_authority_generation(job["job_id"])
        before_rotation = load_one_click_job(job["job_id"], include_render=False)
        rotated = one_click_jobs.rotate_one_click_authority(
            job["job_id"],
            expected_revision=before_rotation["status_revision"],
            change_kind="authorization",
            manifest=AuthorityManifest(
                "ip-v1", ("fact-v1",), ("auth-v1",), ("script-v1",)
            ),
            reason="authorization refreshed",
        )
        current_generation_id = rotated["new_generation_id"]
        assert current_generation_id != first_generation.generation_id
        one_click_jobs.update_one_click_job(
            job["job_id"],
            state="running",
            stage="hyperframes_qa",
            generation_id=current_generation_id,
            authority_generation_id=current_generation_id,
        )
        director_plan["generation_id"] = current_generation_id
        render_artifacts["generation_id"] = current_generation_id
        reviewed = one_click_jobs.persist_form_qa_review(
            job["job_id"], director_plan, render_artifacts, context
        )

        assert reviewed["form_qa"]["passed"] is True
        assert reviewed["blocking_issues"] == []
        completed = one_click_jobs.complete_after_form_review(
            job["job_id"], approved_by="reviewer-round1"
        )

    assert completed["state"] == "succeeded"
    assert completed["stage"] == "complete"
    assert completed["publish_allowed"] is False


if __name__ == "__main__":
    unittest.main()
