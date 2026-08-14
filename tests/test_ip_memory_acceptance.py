from __future__ import annotations

import json
from pathlib import Path

from scripts.verify_ip_memory_acceptance import run_acceptance


def test_acceptance_script_proves_all_local_non_publish_checks(tmp_path: Path) -> None:
    report_path = run_acceptance(tmp_path / "reports")
    report = json.loads(report_path.read_text(encoding="utf-8"))

    assert report["overall_status"] == "passed"
    assert report["external_calls"] == 0
    assert report["publish_calls"] == 0
    assert report["paid_provider_calls"] == 0
    expected = {
        "two_ip_isolation",
        "first_six_candidate_only",
        "multi_source_fact_traceability",
        "same_name_asset_isolation",
        "revoked_authorization_blocked",
        "historical_snapshot_immutable",
        "metric_ingestion_idempotent",
        "database_backup_restore",
        "safe_export_dry_run",
        "restart_snapshot_recovery",
        "one_click_snapshot_to_content_gate",
        "same_snapshot_through_downstream_artifacts",
    }
    assert expected <= set(report["checks"])
    assert all(item["status"] == "passed" for item in report["checks"].values())
    assert Path(report["artifacts"]["database_backup"]).is_file()
    assert Path(report["artifacts"]["export_manifest"]).is_file()
    assert report["task_evidence"]["stage"] == "CONTENT_REVIEW_REQUIRED"
    assert report["task_evidence"]["publish_allowed"] is False
