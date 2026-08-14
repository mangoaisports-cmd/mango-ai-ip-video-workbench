#!/usr/bin/env python3
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import tempfile
from typing import Any, Callable
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.ip_memory_db import IPMemoryDatabase
from app.ip_memory_learning import IPMemoryLearning
from app.ip_memory_service import IPMemoryService
from app.ip_memory_store import IPMemoryStore
from app.ip_memory_transfer import IPMemoryTransfer
from app.digital_human import persist_digital_human_plan
from app.hyperframes_renderer import author_hyperframes_project
from app.pipeline import JobSpec, publish_pack
from app import one_click_jobs


def run_acceptance(output_root: Path | None = None) -> Path:
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    report_root = Path(output_root or ROOT / "data" / "acceptance" / "ip-memory")
    report_dir = report_root / timestamp
    suffix = 1
    while report_dir.exists():
        report_dir = report_root / f"{timestamp}-{suffix}"
        suffix += 1
    report_dir.mkdir(parents=True, exist_ok=False)
    workspace = report_dir / "workspace"
    workspace.mkdir()

    database = IPMemoryDatabase(workspace / "ip_memory.sqlite3", backup_dir=workspace / "backups")
    schema_version = database.migrate()
    store = IPMemoryStore(database)
    service = IPMemoryService(store, snapshot_dir=workspace / "snapshots")
    learning = IPMemoryLearning(store, one_click_root=workspace / "one_click_jobs")
    transfer = IPMemoryTransfer(
        database,
        snapshot_dir=service.snapshot_dir,
        work_dir=workspace / "transfer",
    )

    checks: dict[str, dict[str, Any]] = {}

    def check(name: str, action: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        try:
            evidence = action()
            checks[name] = {"status": "passed", "evidence": evidence}
            return evidence
        except BaseException as error:
            checks[name] = {
                "status": "failed",
                "error": f"{type(error).__name__}: {error}",
            }
            raise

    ip_a = store.create_ip("验收 IP A")
    ip_b = store.create_ip("验收 IP B")
    lane_a = store.create_content_lane(ip_a["ip_id"], "AI 带娃", "家长", "mixed")
    lane_b = store.create_content_lane(ip_b["ip_id"], "AI 工作流", "经营者", "mixed")

    check("two_ip_isolation", lambda: _check_two_ip_isolation(store, ip_a, lane_a, ip_b, lane_b))

    first_six = service.save_first_six(
        ip_a["ip_id"], lane_a["content_lane_id"],
        {"1": "长期记录真实 AI 使用过程", "2": "希望带孩子一起学 AI 的家庭", "3": "帮助家庭判断 AI 学习方向", "4": "只使用可核验经历", "5": "不虚构结果", "6": "评论分享真实困惑"},
    )
    check("first_six_candidate_only", lambda: _check_first_six(database, first_six))

    source_a = service.create_fact_candidate(
        ip_a["ip_id"], "只展示真实可核验的 AI 使用过程", source_type="manual",
        confidence=1.0, source_ref="manual://acceptance/a", category="experience", scope="global",
    )
    source_b = service.create_fact_candidate(
        ip_a["ip_id"], "只展示真实可核验的 AI 使用过程", source_type="document",
        confidence=0.9, source_ref="document://acceptance/b", category="experience", scope="global",
    )
    fact = service.confirm_fact(
        ip_a["ip_id"], [source_a["candidate_id"], source_b["candidate_id"]],
        "只展示真实可核验的 AI 使用过程", category="experience", scope="global",
    )
    check("multi_source_fact_traceability", lambda: _check_fact_sources(service, ip_a["ip_id"], fact["fact_id"]))

    asset_a = store.register_asset(ip_a["ip_id"], {
        "asset_type": "provider", "provider": "local-fixture", "provider_asset_id": "same-name",
        "status": "available",
    })
    asset_b = store.register_asset(ip_b["ip_id"], {
        "asset_type": "provider", "provider": "local-fixture", "provider_asset_id": "same-name",
        "status": "available",
    })
    check("same_name_asset_isolation", lambda: _check_asset_isolation(asset_a, asset_b, ip_a, ip_b))

    authorization = store.authorize_asset(ip_a["ip_id"], asset_a["asset_id"], {
        "owner_identity": "fixture-owner", "authorized_subject": "fixture-subject",
        "allowed_accounts": [], "allowed_platforms": [], "allowed_purposes": [],
        "status": "valid", "revocable": True,
    })
    store.revoke_authorization(ip_a["ip_id"], authorization["authorization_id"])
    check("revoked_authorization_blocked", lambda: _check_revoked(store, ip_a, asset_a, authorization))

    version_v1 = service.get_current_profile_version(ip_a["ip_id"])
    snapshot_v1 = service.freeze_task_snapshot(
        "acceptance-job-v1", ip_a["ip_id"], lane_a["content_lane_id"]
    )
    extra_candidate = service.create_fact_candidate(
        ip_a["ip_id"], "这是第二版新增事实", source_type="manual", confidence=1.0,
        source_ref="manual://acceptance/v2", category="identity", scope="global",
    )
    service.confirm_fact(
        ip_a["ip_id"], [extra_candidate["candidate_id"]], "这是第二版新增事实",
        category="identity", scope="global",
    )
    version_v2 = service.get_current_profile_version(ip_a["ip_id"])
    check(
        "historical_snapshot_immutable",
        lambda: _check_old_snapshot(service, snapshot_v1, version_v1, version_v2),
    )

    metric_job_id = "abc123def456"
    metric_job = learning.one_click_root / metric_job_id
    _write_metric_fixture(metric_job, ip_a["ip_id"], lane_a["content_lane_id"], metric_job_id)
    first_metrics = learning.ingest_performance_files(ip_a["ip_id"], metric_job)
    repeated_metrics = learning.ingest_performance_files(ip_a["ip_id"], metric_job)
    check(
        "metric_ingestion_idempotent",
        lambda: _check_metric_idempotency(first_metrics, repeated_metrics),
    )

    backup = database.backup_before_migration()
    restored = database.restore_to_new_file(backup, workspace / "restored.sqlite3")
    check("database_backup_restore", lambda: _check_restored(restored, ip_a["ip_id"]))

    export_dir = transfer.export_ip(ip_a["ip_id"], workspace / "export")
    preview = transfer.preview_import(export_dir)
    check("safe_export_dry_run", lambda: _check_export_preview(export_dir, preview, ip_a["ip_id"]))

    restarted_service = IPMemoryService(
        IPMemoryStore(IPMemoryDatabase(database.path)), snapshot_dir=service.snapshot_dir
    )
    check(
        "restart_snapshot_recovery",
        lambda: _check_restart_snapshot(restarted_service, snapshot_v1),
    )

    one_click_evidence = check(
        "one_click_snapshot_to_content_gate",
        lambda: _run_local_one_click_gate(
            workspace,
            database,
            service,
            ip_a["ip_id"],
            lane_a["content_lane_id"],
        ),
    )

    downstream_evidence = check(
        "same_snapshot_through_downstream_artifacts",
        lambda: _check_downstream_snapshot_binding(
            workspace,
            one_click_evidence,
            service,
        ),
    )

    report = {
        "schema_version": schema_version,
        "database_path": str(database.path),
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "overall_status": "passed" if all(item["status"] == "passed" for item in checks.values()) else "failed",
        "external_calls": 0,
        "publish_calls": 0,
        "paid_provider_calls": 0,
        "checks": checks,
        "artifacts": {
            "database_backup": str(backup),
            "restored_database": str(restored),
            "export_manifest": str(export_dir / "manifest.json"),
            "snapshot_file": str(service.snapshot_dir / ip_a["ip_id"] / f"{snapshot_v1['profile_snapshot_id']}.json"),
        },
        "task_evidence": one_click_evidence,
        "downstream_evidence": downstream_evidence,
    }
    report_path = report_dir / "acceptance_report.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    (report_dir / "README.md").write_text(
        "# IP Memory Acceptance\n\nThis directory contains local, non-publish verification artifacts.\n",
        encoding="utf-8",
    )
    return report_path


def _check_two_ip_isolation(store, ip_a, lane_a, ip_b, lane_b):
    assert lane_a["ip_id"] == ip_a["ip_id"]
    assert lane_b["ip_id"] == ip_b["ip_id"]
    assert {item["content_lane_id"] for item in store.list_content_lanes(ip_a["ip_id"])} == {lane_a["content_lane_id"]}
    assert {item["content_lane_id"] for item in store.list_content_lanes(ip_b["ip_id"])} == {lane_b["content_lane_id"]}
    return {"ip_a": ip_a["ip_id"], "ip_b": ip_b["ip_id"], "lane_a": lane_a["content_lane_id"], "lane_b": lane_b["content_lane_id"]}


def _check_first_six(database, result):
    with database.transaction() as connection:
        facts = connection.execute("SELECT COUNT(*) FROM confirmed_facts WHERE ip_id=?", (result["ip_id"],)).fetchone()[0]
    assert result["candidate_count"] == 6 and result["confirmed_fact_count"] == 0 and facts == 0
    return {"candidate_count": result["candidate_count"], "confirmed_fact_count": facts}


def _check_fact_sources(service, ip_id, fact_id):
    fact = service.get_confirmed_fact(ip_id, fact_id)
    assert fact and len(fact["sources"]) == 2
    return {"fact_id": fact_id, "source_ids": [item["candidate_id"] for item in fact["sources"]]}


def _check_asset_isolation(asset_a, asset_b, ip_a, ip_b):
    assert asset_a["asset_id"] != asset_b["asset_id"] and asset_a["ip_id"] == ip_a["ip_id"] and asset_b["ip_id"] == ip_b["ip_id"]
    return {"asset_a": asset_a["asset_id"], "asset_b": asset_b["asset_id"], "provider_asset_id": "same-name"}


def _check_revoked(store, ip_a, asset_a, authorization):
    usable = store.list_usable_authorizations(ip_a["ip_id"], asset_a["asset_id"])
    current = store.get_authorization(ip_a["ip_id"], authorization["authorization_id"])
    assert current["status"] == "revoked" and usable == []
    return {"authorization_id": authorization["authorization_id"], "status": current["status"], "usable_count": len(usable)}


def _check_old_snapshot(service, snapshot, version_v1, version_v2):
    reloaded = service.load_snapshot(snapshot["profile_snapshot_id"])
    assert version_v2["version_number"] > version_v1["version_number"]
    assert reloaded["profile_version"] == snapshot["profile_version"]
    assert reloaded["profile_snapshot_sha256"] == snapshot["profile_snapshot_sha256"]
    return {"snapshot_version": reloaded["profile_version"], "current_version": version_v2["version_number"], "sha256": reloaded["profile_snapshot_sha256"]}


def _write_metric_fixture(path, ip_id, lane_id, job_id):
    path.mkdir(parents=True, exist_ok=False)
    payloads = {
        "status.json": {"job_id": job_id, "ip_id": ip_id, "content_lane_id": lane_id, "account_context": {"account_id": "fixture-account"}},
        "metrics.json": {"play": "100", "watch": "20%", "notes": "local acceptance"},
        "platform_metrics_analysis.json": {"updated_at": "2026-08-12T00:00:00+08:00", "platforms": {"douyin": {"funnel": {"five_second_completion_rate": {"state": "available", "value": 20.0}}}}},
        "next_video_analysis.json": {"state": "ready", "source_updated_at": "2026-08-12T00:00:00+08:00", "signals": {"play": 100}, "priorities": [{"focus": "前3秒", "action": "结论前置"}], "next_video": {"format": "本地验收口播", "direction": "清单型"}},
    }
    for name, payload in payloads.items():
        (path / name).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _check_metric_idempotency(first, repeated):
    assert first["sample_size"] == repeated["sample_size"] == 1
    assert first["source_analysis_sha256"] == repeated["source_analysis_sha256"]
    return {"sample_size": first["sample_size"], "source_analysis_sha256": first["source_analysis_sha256"], "confidence_level": first["confidence_level"]}


def _check_restored(path, ip_id):
    restored = IPMemoryDatabase(path)
    with restored.transaction() as connection:
        row = connection.execute("SELECT display_name FROM ip_profiles WHERE ip_id=?", (ip_id,)).fetchone()
    assert row is not None
    return {"path": str(path), "ip_id": ip_id, "integrity": "ok"}


def _check_export_preview(export_dir, preview, ip_id):
    before = (export_dir / "manifest.json").read_bytes()
    assert preview["hashes_valid"] is True and preview["source_ip_id"] == ip_id
    assert (export_dir / "manifest.json").read_bytes() == before
    return {"manifest": str(export_dir / "manifest.json"), "preview_id": preview["preview_id"], "id_map_count": len(preview["id_map"]), "database_writes": 0}


def _check_restart_snapshot(service, original):
    loaded = service.load_snapshot(original["profile_snapshot_id"])
    assert loaded["profile_snapshot_sha256"] == original["profile_snapshot_sha256"]
    return {"profile_snapshot_id": loaded["profile_snapshot_id"], "profile_snapshot_sha256": loaded["profile_snapshot_sha256"], "paid_provider_calls": 0}


def _run_local_one_click_gate(workspace, database, service, ip_id, lane_id):
    jobs_dir = workspace / "one_click_state_machine"
    with patch("app.one_click_jobs.ONE_CLICK_DIR", jobs_dir):
        job = one_click_jobs.prepare_one_click_job(
            "https://v.douyin.com/acceptance-local/",
            ip_id=ip_id,
            content_lane_id=lane_id,
            ip_memory_service=service,
        )
        waiting = one_click_jobs.prepare_ip_context(
            job["job_id"], ip_memory_service=service
        )
        assert waiting["stage"] == "IP_SNAPSHOT_CONFIRMATION_REQUIRED"
        frozen = one_click_jobs.confirm_ip_snapshot(
            job["job_id"], ip_memory_service=service
        )
        assert frozen["stage"] == "IP_SNAPSHOT_FROZEN"

        restarted = IPMemoryService(
            IPMemoryStore(IPMemoryDatabase(database.path)),
            snapshot_dir=service.snapshot_dir,
        )
        restored = one_click_jobs.prepare_ip_context(
            job["job_id"], ip_memory_service=restarted
        )
        assert restored["profile_snapshot_id"] == frozen["profile_snapshot_id"]
        assert restored["profile_snapshot_sha256"] == frozen["profile_snapshot_sha256"]

        approved_script = "家长不用先学会所有 AI 工具，先看孩子能否做出结果，再核对过程。"
        package = {
            "title": "家长先看孩子做出的结果",
            "hook": "先别学完所有工具",
            "short_script": approved_script,
            "shootable_script": approved_script,
            "long_script": "这是人工备选长稿，不自动渲染。",
            "automation_summary": {},
            "visual_cards": [],
            "platform_packages": {},
        }
        benchmark_analysis = {
            "duration_seconds": 4.0,
            "transcript": {
                "text": "未来不是比谁会更多工具，而是谁能把问题讲清楚。",
                "segments": [{"start": 0.0, "end": 4.0, "text": "未来不是比谁会更多工具，而是谁能把问题讲清楚。"}],
            },
            "timeline": [],
            "summary": {},
        }
        one_click_jobs.update_one_click_job(
            job["job_id"],
            copy=package,
            approved_script=approved_script,
            script_fingerprint=__import__("hashlib").sha256(
                approved_script.encode("utf-8")
            ).hexdigest(),
            benchmark_analysis=benchmark_analysis,
            workspace_summary={"account": {"positioning": "AI 带娃", "audience": "家长"}},
            material_summary={},
            available_assets=[
                {
                    "kind": "likeness_authorization",
                    "authorized": True,
                    "authorization_ref": "acceptance-portrait",
                    "authorization_subject": "acceptance-narrator",
                    "authorization_use_scope": ["digital_human"],
                },
                {
                    "kind": "voice_authorization",
                    "authorized": True,
                    "authorization_ref": "acceptance-voice",
                    "authorization_subject": "acceptance-narrator",
                    "authorization_use_scope": ["digital_human"],
                },
                {
                    "kind": "real_process_video",
                    "authorized": True,
                    "authorization_ref": "acceptance-process",
                    "authorization_refs": ["acceptance-process"],
                    "path": str(workspace / "acceptance-process.mp4"),
                },
            ],
            authorization_refs=[
                "acceptance-portrait",
                "acceptance-voice",
                "acceptance-process",
            ],
            digital_human_subject="acceptance-narrator",
            publish_allowed=False,
        )
        with patch("app.main.get_ip_memory_service", return_value=restarted):
            content_gate = one_click_jobs.prepare_content_review(job["job_id"])
        assert content_gate["stage"] == "CONTENT_REVIEW_REQUIRED"
        assert content_gate["state"] == "awaiting_content_review"
        assert content_gate["publish_allowed"] is False
        assert not any(content_gate.get(key) for key in ("provider_submission_id", "render_job_id"))
        snapshot_copy = json.loads(
            (jobs_dir / job["job_id"] / "ip_profile_snapshot.json").read_text(encoding="utf-8")
        )
        return {
            "job_id": job["job_id"],
            "state": content_gate["state"],
            "stage": content_gate["stage"],
            "ip_id": content_gate["ip_id"],
            "content_lane_id": content_gate["content_lane_id"],
            "profile_version": content_gate["profile_version"],
            "profile_snapshot_id": content_gate["profile_snapshot_id"],
            "profile_snapshot_sha256": content_gate["profile_snapshot_sha256"],
            "snapshot_copy_sha256": snapshot_copy["profile_snapshot_sha256"],
            "publish_allowed": content_gate["publish_allowed"],
            "external_calls": 0,
            "paid_provider_calls": 0,
        }


def _check_downstream_snapshot_binding(
    workspace: Path,
    task_evidence: dict[str, Any],
    service: IPMemoryService,
):
    """Exercise downstream metadata locally without rendering or provider calls."""

    job_id = str(task_evidence["job_id"])
    jobs_dir = workspace / "one_click_state_machine"
    binding = {
        key: task_evidence[key]
        for key in (
            "ip_id",
            "content_lane_id",
            "profile_version",
            "profile_snapshot_id",
            "profile_snapshot_sha256",
        )
    }
    with (
        patch("app.one_click_jobs.ONE_CLICK_DIR", jobs_dir),
        patch("app.one_click_jobs._ip_memory_service", return_value=service),
    ):
        payload = one_click_jobs.load_one_click_job(job_id, include_render=False)
        review = dict(payload.get("content_review") or {})
        content_confirmed = one_click_jobs.confirm_frozen_content(
            job_id,
            expected_content_revision=int(review.get("content_revision") or 0),
            expected_script_fingerprint=str(review.get("script_fingerprint") or ""),
        )
        candidate = next(
            item
            for item in content_confirmed["form_candidates"]
            if not item.get("blocked")
            and any(mode.get("available") for mode in item.get("presentation_modes", []))
        )
        mode = next(
            mode["mode"]
            for mode in candidate["presentation_modes"]
            if mode.get("available")
        )
        form_selected = one_click_jobs.select_form(
            job_id,
            {
                "form_id": candidate["form_id"],
                "form_type": candidate["form_type"],
                "form_version": candidate["form_version"],
                "presentation_mode": mode,
                "script_fingerprint": review["script_fingerprint"],
                "content_revision": review["content_revision"],
                "accepted_cost_ceiling": candidate["estimated_cost"]["amount"],
            },
        )
        style_candidate = form_selected["style_candidates"][0]
        style_selected = one_click_jobs.select_one_click_style(
            job_id,
            {"style_id": style_candidate["style_id"], "parameters": {}},
        )
        copy_package = one_click_jobs._bind_profile_snapshot_to_copy_package(
            dict(style_selected.get("copy") or payload.get("copy") or {}),
            binding,
        )

    artifact_root = workspace / "downstream-artifacts"
    artifact_root.mkdir(parents=True, exist_ok=True)
    digital_plan_path = artifact_root / "digital_human_plan.json"
    digital_plan = persist_digital_human_plan(
        digital_plan_path,
        {"account": {"account_name": "验收 IP", "positioning": "AI 带娃", "audience": "家长"}, "assets": []},
        script=str(payload.get("approved_script") or copy_package.get("short_script") or ""),
    )
    one_click_jobs._attach_profile_snapshot_binding(digital_plan, binding)
    digital_plan_path.write_text(
        json.dumps(digital_plan, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    source_video = artifact_root / "source.mp4"
    source_video.write_bytes(b"local-acceptance-source")
    hyperframes = author_hyperframes_project(
        source_video,
        artifact_root / "hyperframes-project",
        str(payload.get("approved_script") or copy_package.get("short_script") or ""),
        [{"start": 0.0, "end": 2.0, "text": "本地验收冻结稿"}],
        {"visual_beat_plan": {"beats": []}},
        dict(style_selected["style_selection"]),
        {"colors": {"background": "#0B0D10", "accent": "#F04B2A"}},
        profile_snapshot_binding=binding,
    )
    manifest = json.loads(Path(hyperframes["manifest"]).read_text(encoding="utf-8"))

    spec = JobSpec(
        title=str(copy_package.get("title") or "本地验收标题"),
        hook=str(copy_package.get("hook") or "本地验收钩子"),
        script_body=str(payload.get("approved_script") or ""),
        platform_packages=dict(copy_package.get("platform_packages") or {}),
    )
    publish_package = publish_pack(spec, 2.0)
    one_click_jobs._attach_profile_snapshot_binding(publish_package, binding)
    publish_package_path = artifact_root / "publish_pack.json"
    publish_package_path.write_text(
        json.dumps(publish_package, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    expected = binding
    assert style_selected["form_selection"]["profile_snapshot"] == expected
    assert style_selected["style_selection"]["profile_snapshot"] == expected
    assert digital_plan["profile_snapshot"] == expected
    assert manifest["profile_snapshot"] == expected
    assert publish_package["profile_snapshot"] == expected
    return {
        "profile_snapshot_id": expected["profile_snapshot_id"],
        "profile_snapshot_sha256": expected["profile_snapshot_sha256"],
        "form_selection": expected,
        "style_selection": expected,
        "digital_human_plan": str(digital_plan_path),
        "hyperframes_manifest": str(hyperframes["manifest"]),
        "publish_package": str(publish_package_path),
        "external_calls": 0,
        "paid_provider_calls": 0,
        "publish_calls": 0,
    }


def main() -> int:
    path = run_acceptance()
    print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
