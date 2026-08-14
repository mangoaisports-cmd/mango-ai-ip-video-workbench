from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from fastapi.testclient import TestClient

import app.main as main
import app.one_click_jobs as one_click_jobs
from app.form_selection import build_form_candidates
from app.ip_memory_hashing import profile_snapshot_sha256


JOB_ID = "abcdef123456"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    one_click_root = tmp_path / "one_click_jobs"
    monkeypatch.setattr(one_click_jobs, "ONE_CLICK_DIR", one_click_root)
    monkeypatch.setattr(main, "ONE_CLICK_DIR", one_click_root)
    one_click_jobs.ACTIVE_JOBS.clear()
    monkeypatch.setattr(one_click_jobs, "_validate_profile_snapshot", lambda payload, service=None: dict(payload))
    return TestClient(main.app)


def _review(primary_script: str, *, revision: int = 1) -> dict:
    title = "家长先看孩子做出的结果"
    fingerprint = hashlib.sha256(
        json.dumps(
            {
                "primary_script": primary_script,
                "title": title,
                "revision": revision,
            },
            ensure_ascii=False,
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()
    return {
        "benchmark": {
            "transcript": "对标原稿",
            "segments": [{"start": 0.0, "end": 2.0, "text": "对标原句"}],
            "transcript_completeness": {
                "all_segments_included": True,
                "source": "all_timestamp_segments",
                "video_duration": 2.0,
                "timeline_coverage_ratio": 1.0,
            },
        },
        "rewrite": {
            "primary": {"script": primary_script},
            "alternate": {"script": "人工备选稿"},
        },
        "autofill": {
            "title": title,
            "primary_script": primary_script,
            "alternate_script": "人工备选稿",
        },
        "account_context": {
            "content_lane": "少儿体适能",
            "audience": "家长",
            "video_direction": "解释课程判断方法",
        },
        "delivery_profile": {"speed": 1.1, "pitch": 0},
        "fact_ledger": [],
        "content_revision": revision,
        "script_fingerprint": fingerprint,
    }


def _profile_snapshot() -> dict:
    body = {
        "profile_snapshot_id": "snapshot-1",
        "ip_id": "ip-1",
        "content_lane_id": "lane-1",
        "profile_version": 1,
    }
    return {**body, "profile_snapshot_sha256": profile_snapshot_sha256(body)}


def _seed_content_ready_job() -> dict:
    one_click_jobs.ONE_CLICK_DIR.mkdir(parents=True, exist_ok=True)
    snapshot = _profile_snapshot()
    work_dir = one_click_jobs.ONE_CLICK_DIR / JOB_ID
    work_dir.mkdir(parents=True, exist_ok=True)
    (work_dir / "ip_profile_snapshot.json").write_text(
        json.dumps(snapshot, ensure_ascii=False), encoding="utf-8"
    )
    script = "家长先看结果。再用四问判断。"
    review = _review(script)
    payload = {
        "job_id": JOB_ID,
        "workflow_schema_version": one_click_jobs.CURRENT_WORKFLOW_SCHEMA_VERSION,
        "created_at": one_click_jobs.now_iso(),
        "state": "awaiting_content_review",
        "stage": "CONTENT_REVIEW_REQUIRED",
        "progress": 57,
        "message": "等待确认内容",
        "text": "https://v.douyin.com/example/",
        "digital_human_requested": True,
        "digital_human_mode": "heygen_web_manual",
        "production_mode": "digital_human_primary",
        "initiated_by": "one_click",
        "ip_id": snapshot["ip_id"],
        "content_lane_id": snapshot["content_lane_id"],
        "profile_version": snapshot["profile_version"],
        "profile_snapshot_id": snapshot["profile_snapshot_id"],
        "profile_snapshot_sha256": snapshot["profile_snapshot_sha256"],
        "content_review": review,
        "copy": {
            "title": "家长先看孩子做出的结果",
            "short_script": script,
            "shootable_script": script,
        },
        "approved_script": script,
        "script_fingerprint": hashlib.sha256(script.encode("utf-8")).hexdigest(),
        "available_assets": [
            {
                "kind": "digital_human_authorization",
                "authorized": True,
                "authorization_ref": "auth-1",
                "authorization_subject": "narrator",
                "authorization_use_scope": "digital_human",
            }
        ],
        "authorization_refs": ["auth-1"],
        "digital_human_subject": "narrator",
        "publish_allowed": False,
    }
    return one_click_jobs.save_one_click_job(payload)


def _seed_form_waiting_job() -> dict:
    job = _seed_content_ready_job()
    context = one_click_jobs._form_context(job)
    candidates = build_form_candidates(context)
    job.update(
        {
            "state": "awaiting_form_selection",
            "stage": "FORM_SELECTION_REQUIRED",
            "resume_stage": "FORM_CONFIRMED",
            "content_confirmed_at": one_click_jobs.now_iso(),
            "content_confirmed_fingerprint": job["content_review"]["script_fingerprint"],
            "form_candidates": candidates,
            "form_selection": None,
            "publish_allowed": False,
        }
    )
    return one_click_jobs.save_one_click_job(job)


def _confirm_payload(job: dict) -> dict:
    candidate = next(item for item in job["form_candidates"] if not item["blocked"])
    mode = next(
        item["mode"] for item in candidate["presentation_modes"] if item["available"]
    )
    return {
        "status_revision": job["status_revision"],
        "form": candidate["form_type"],
        "presentation_mode": mode,
    }


def _assert_review_contract(body: dict) -> None:
    assert {
        "status_revision",
        "current_generation_id",
        "current_form",
        "current_presentation_mode",
        "options",
        "blocking",
        "revalidation",
        "confirmation_required",
    } <= body.keys()
    assert isinstance(body["options"], list)
    assert isinstance(body["blocking"], dict)
    assert isinstance(body["revalidation"], dict)


def test_form_options_response_exposes_required_review_fields(client):
    _seed_form_waiting_job()

    response = client.get(f"/api/one-click/{JOB_ID}/form-options")

    assert response.status_code == 200
    body = response.json()
    _assert_review_contract(body)
    assert body["publish_allowed"] is False
    option = body["options"][0]
    assert {
        "form",
        "presentation_mode",
        "conditions",
        "applicable_conditions",
        "required_assets",
        "missing_assets",
        "authenticity_requirements",
        "authorization_requirements",
        "estimated_cost",
        "preview_plan",
        "fallback_event",
        "qa_profile",
    } <= option.keys()


def test_form_status_reads_only_existing_authoritative_sqlite(client):
    waiting = _seed_form_waiting_job()
    database = one_click_jobs.form_state_db_path()
    mirror = one_click_jobs.status_path(JOB_ID)
    database_before = database.read_bytes()
    mirror_before = mirror.read_bytes()

    response = client.get(f"/api/one-click/{JOB_ID}/form-status")

    assert response.status_code == 200
    _assert_review_contract(response.json())
    assert database.read_bytes() == database_before
    assert mirror.read_bytes() == mirror_before
    assert response.json()["status_revision"] == waiting["status_revision"]


@pytest.mark.parametrize("endpoint", ["form-options", "form-status"])
def test_form_reads_do_not_initialize_or_migrate_legacy_jobs(client, endpoint):
    legacy_path = one_click_jobs.status_path(JOB_ID)
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_path.write_text(
        json.dumps({"job_id": JOB_ID, "state": "awaiting_form_selection"}),
        encoding="utf-8",
    )
    legacy_before = legacy_path.read_bytes()
    database = one_click_jobs.form_state_db_path()

    response = client.get(f"/api/one-click/{JOB_ID}/{endpoint}")

    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "authoritative_job_not_found"
    assert not database.exists()
    assert legacy_path.read_bytes() == legacy_before


def test_missing_form_status_does_not_create_sqlite(client):
    database = one_click_jobs.form_state_db_path()

    response = client.get(f"/api/one-click/{JOB_ID}/form-status")

    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "authoritative_job_not_found"
    assert not database.exists()


def test_confirm_endpoint_is_idempotent_and_does_not_publish(client):
    waiting = _seed_form_waiting_job()
    payload = _confirm_payload(waiting)

    first = client.post(f"/api/one-click/{JOB_ID}/form-confirm", json=payload)
    second = client.post(f"/api/one-click/{JOB_ID}/form-confirm", json=payload)

    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json() == second.json()
    assert second.json()["publish_allowed"] is False
    assert second.json()["form_selection"]["form_type"] == payload["form"]


def test_form_confirm_race_uses_requested_revision_before_preview_or_writes(
    client, monkeypatch
):
    waiting = _seed_form_waiting_job()
    payload = _confirm_payload(waiting)
    side_effects = []
    original_select_form = one_click_jobs.select_form

    def race_then_select(job_id, selection, *, expected_revision):
        one_click_jobs.update_one_click_job(job_id, message="concurrent update")
        return original_select_form(
            job_id, selection, expected_revision=expected_revision
        )

    monkeypatch.setattr(main, "select_form", race_then_select)
    monkeypatch.setattr(
        one_click_jobs,
        "build_style_candidates",
        lambda *_args, **_kwargs: side_effects.append("build") or [],
    )
    monkeypatch.setattr(
        one_click_jobs,
        "render_style_storyboards",
        lambda *_args, **_kwargs: side_effects.append("render") or [],
    )
    monkeypatch.setattr(
        one_click_jobs,
        "_atomic_write_json",
        lambda *_args, **_kwargs: side_effects.append("write"),
    )
    monkeypatch.setattr(
        one_click_jobs,
        "_persist_style_gate_artifacts",
        lambda *_args, **_kwargs: side_effects.append("persist"),
    )

    response = client.post(f"/api/one-click/{JOB_ID}/form-confirm", json=payload)

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "stale_status_revision"
    assert side_effects == []
    current = one_click_jobs.load_one_click_job(JOB_ID, include_render=False)
    assert current.get("form_selection") is None


def test_stale_revision_returns_conflict_without_provider_call(client, monkeypatch):
    waiting = _seed_form_waiting_job()
    confirmed = client.post(
        f"/api/one-click/{JOB_ID}/form-confirm", json=_confirm_payload(waiting)
    ).json()
    provider_calls = []
    monkeypatch.setattr(
        main,
        "run_one_click_job",
        lambda job_id: provider_calls.append(job_id),
    )

    response = client.post(
        f"/api/one-click/{JOB_ID}/continue-production",
        json={"status_revision": confirmed["status_revision"] - 1},
    )

    assert response.status_code == 409
    assert provider_calls == []


def test_continue_rejects_style_gate_without_scheduling_worker(client, monkeypatch):
    waiting = _seed_form_waiting_job()
    confirmed = client.post(
        f"/api/one-click/{JOB_ID}/form-confirm", json=_confirm_payload(waiting)
    ).json()
    worker_calls = []
    monkeypatch.setattr(main, "run_one_click_job", worker_calls.append)

    response = client.post(
        f"/api/one-click/{JOB_ID}/continue-production",
        json={"status_revision": confirmed["status_revision"]},
    )

    assert response.status_code == 409
    assert response.json()["detail"]["next_gate"] == "style_selection"
    assert worker_calls == []


def test_continue_accepts_current_queued_generation_and_schedules_worker(
    client, monkeypatch
):
    waiting = _seed_form_waiting_job()
    client.post(f"/api/one-click/{JOB_ID}/form-confirm", json=_confirm_payload(waiting))
    queued = one_click_jobs.update_one_click_job(
        JOB_ID, state="queued", stage="queued"
    )
    worker_calls = []
    monkeypatch.setattr(main, "run_one_click_job", worker_calls.append)

    response = client.post(
        f"/api/one-click/{JOB_ID}/continue-production",
        json={"status_revision": queued["status_revision"]},
    )

    assert response.status_code == 200
    assert response.json()["continue_accepted"] is True
    assert response.json()["consumed_generation_id"] == queued["generation_id"]
    assert worker_calls == [JOB_ID]


def test_no_form_publish_route_is_registered(client):
    routes = {
        (route.path, method)
        for route in main.app.routes
        for method in getattr(route, "methods", set())
    }

    assert ("/api/one-click/{job_id}/form-publish", "POST") not in routes
    assert ("/api/one-click/{job_id}/publish-form", "POST") not in routes


def test_authority_rotation_review_forces_reconfirmation(client):
    waiting = _seed_form_waiting_job()
    confirmed = client.post(
        f"/api/one-click/{JOB_ID}/form-confirm", json=_confirm_payload(waiting)
    ).json()

    response = client.post(
        f"/api/one-click/{JOB_ID}/authority-rotation/review",
        json={
            "status_revision": confirmed["status_revision"],
            "change_kind": "authorization",
            "reason": "authorization refreshed",
            "manifest": {
                "ip_profile_version": "ip-v2",
                "fact_asset_ids": [],
                "authorization_refs": ["auth-2"],
                "upstream_refs": ["script-v1"],
            },
        },
    )

    assert response.status_code == 200
    body = response.json()
    _assert_review_contract(body)
    assert body["committed"] is True
    assert body["publish_allowed"] is False
    assert body["confirmation_required"] is True
    assert body["current_generation_id"] == body["rotation"]["new_generation_id"]
    assert body["revalidation"]["required"] is True
    assert body["blocking"]["status"] in {
        "FORM_ASSET_REVALIDATION_REQUIRED",
        "FORM_SELECTION_REQUIRED",
    }

    current = one_click_jobs.load_one_click_job(JOB_ID, include_render=False)
    reconfirm_payload = _confirm_payload(current)
    reconfirm_payload.update(
        {
            "status_revision": body["status_revision"],
            "generation_id": body["current_generation_id"],
        }
    )
    reconfirmed = client.post(
        f"/api/one-click/{JOB_ID}/form-confirm", json=reconfirm_payload
    )

    assert reconfirmed.status_code == 200
    reconfirmed_body = reconfirmed.json()
    _assert_review_contract(reconfirmed_body)
    assert reconfirmed_body["confirmation_required"] is False
    assert reconfirmed_body["revalidation"]["required"] is False
    assert reconfirmed_body["form_selection"]["generation_id"] == body["current_generation_id"]
    assert reconfirmed_body["current_generation_id"] == body["current_generation_id"]
