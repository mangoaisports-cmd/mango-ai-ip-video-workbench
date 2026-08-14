from __future__ import annotations

import json
from pathlib import Path
import threading

import pytest
from fastapi.testclient import TestClient

from app.ip_memory_db import IPMemoryDatabase
from app.ip_memory_store import IPMemoryStore


@pytest.fixture
def learning(tmp_path: Path):
    from app.ip_memory_learning import IPMemoryLearning

    database = IPMemoryDatabase(tmp_path / "ip-memory.sqlite3")
    database.migrate()
    store = IPMemoryStore(database)
    ip_id = store.create_ip("Learning IP")["ip_id"]
    lane_id = store.create_content_lane(ip_id, "Education", "Parents", "traffic")[
        "content_lane_id"
    ]
    other_ip_id = store.create_ip("Other IP")["ip_id"]
    other_lane_id = store.create_content_lane(
        other_ip_id, "Other", "Parents", "traffic"
    )["content_lane_id"]
    return (
        IPMemoryLearning(store, one_click_root=tmp_path / "one_click_jobs"),
        ip_id,
        lane_id,
        other_ip_id,
        other_lane_id,
    )


def _job_id(index: int) -> str:
    return f"{index:012x}"


def _write_owned_job(
    service, ip_id: str, lane_id: str, job_id: str, *, account_id: str | None = None
) -> Path:
    job_dir = service.one_click_root / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    account = {"account_id": account_id} if account_id else {}
    (job_dir / "status.json").write_text(
        json.dumps(
            {
                "job_id": job_id,
                "ip_id": ip_id,
                "content_lane_id": lane_id,
                "workspace_summary": {"account": account},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return job_dir


@pytest.mark.parametrize(
    ("before", "after", "pattern"),
    [
        ("别再为孩子学AI焦虑了", "先看孩子能否完成一个作品", "remove_anxiety_hook"),
        ("现在就私信我领取完整资料", "评论区告诉我你最想解决哪一步", "replace_hard_cta"),
        (
            "大家好今天想和大家分享一个很多家长都会遇到的问题",
            "孩子学AI，先看能不能交付作品",
            "shorten_opening",
        ),
        ("让孩子真正学会AI", "让孩子交付一份能核对的作品", "prefer_concrete_result"),
    ],
)
def test_catalog_records_only_its_exact_explainable_edit_patterns(
    learning, before: str, after: str, pattern: str
) -> None:
    service, ip_id, lane_id, _, _ = learning

    job_id = _job_id(1)
    _write_owned_job(service, ip_id, lane_id, job_id)
    result = service.record_edit_pattern(ip_id, lane_id, job_id, before, after)

    assert result["pattern"] == pattern
    assert result["occurrence_count"] == 1
    assert result["status"] == "observing"
    assert result["examples"][0]["job_id"] == job_id
    assert result["examples"][0]["before"] == before
    assert result["examples"][0]["after"] == after
    assert result["examples"][0]["detector_evidence"]["removed_spans"]


def test_repeated_edit_for_same_job_does_not_count_twice_or_confirm(
    learning,
) -> None:
    service, ip_id, lane_id, _, _ = learning
    before = "现在就私信我领取完整资料"
    after = "评论区告诉我你最想解决哪一步"

    for index in range(1, 4):
        _write_owned_job(service, ip_id, lane_id, _job_id(index))
    first = service.record_edit_pattern(ip_id, lane_id, _job_id(1), before, after)
    repeated = service.record_edit_pattern(ip_id, lane_id, _job_id(1), before, after)
    third = service.record_edit_pattern(ip_id, lane_id, _job_id(2), before, after)
    proposed = service.record_edit_pattern(ip_id, lane_id, _job_id(3), before, after)

    assert first["occurrence_count"] == repeated["occurrence_count"] == 1
    assert third["occurrence_count"] == 2
    assert proposed["occurrence_count"] == 3
    assert proposed["status"] == "proposed"
    assert proposed["status"] != "confirmed"


def test_edit_evidence_and_recommendations_are_strictly_isolated_by_ip_and_lane(
    learning,
) -> None:
    service, ip_id, lane_id, other_ip_id, other_lane_id = learning
    for index in range(1, 4):
        job_id = _job_id(index)
        _write_owned_job(service, ip_id, lane_id, job_id)
        service.record_edit_pattern(
            ip_id,
            lane_id,
            job_id,
            "别再为孩子学AI焦虑了",
            "先看孩子能否完成一个作品",
        )

    assert service.list_applicable_recommendations(ip_id, lane_id, "douyin")
    with pytest.raises(LookupError, match="content lane does not belong to ip"):
        service.list_applicable_recommendations(ip_id, other_lane_id, "douyin")
    assert service.list_applicable_recommendations(other_ip_id, other_lane_id, "douyin") == []


def _write_metric_files(
    job_dir: Path, *, format_name: str = "真人口播", source_note: str = ""
) -> None:
    job_dir.mkdir(parents=True, exist_ok=True)
    payloads = {
        "metrics.json": {
            "play": "1000",
            "watch": "31%",
            "likes": "30",
            "comments": "9",
            "saves": "12",
            "shares": "4",
            "messages": "3",
            "qualified_parent_leads": "1",
            "p0_intent": "0",
            "notes": source_note,
        },
        "platform_metrics_analysis.json": {
            "updated_at": "2026-08-02T10:00:00+08:00",
            "platforms": {
                "douyin": {
                    "funnel": {
                        "five_second_completion_rate": {
                            "state": "available",
                            "value": 22.0,
                        }
                    }
                }
            },
        },
        "next_video_analysis.json": {
            "state": "ready",
            "source_updated_at": "2026-08-02T10:00:00+08:00",
            "signals": {"play": 1000, "engagement_rate": 5.5},
            "priorities": [{"focus": "重做前3秒", "action": "结论前置"}],
            "next_video": {"format": format_name, "direction": "清单型续篇"},
        },
    }
    for filename, payload in payloads.items():
        (job_dir / filename).write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )


def _write_owned_metric_job(
    service, ip_id: str, lane_id: str, index: int, *, source_note: str = ""
) -> tuple[str, Path]:
    job_id = _job_id(index)
    job_dir = _write_owned_job(service, ip_id, lane_id, job_id, account_id="account-a")
    _write_metric_files(job_dir, source_note=source_note)
    return job_id, job_dir


def test_metrics_ingestion_is_digest_idempotent_and_exposes_non_causal_confidence(
    learning, tmp_path: Path
) -> None:
    service, ip_id, lane_id, _, _ = learning
    _, job_dir = _write_owned_metric_job(service, ip_id, lane_id, 1)

    first = service.ingest_performance_files(ip_id, job_dir)
    repeated = service.ingest_performance_files(ip_id, job_dir)

    assert first["sample_size"] == repeated["sample_size"] == 1
    assert first["confidence_level"] == "observing"
    recommendation = service.list_applicable_recommendations(ip_id, lane_id, "douyin")[0]
    assert recommendation["sample_size"] == 1
    assert recommendation["confidence_level"] == "observing"
    assert recommendation["non_causal"] is True
    assert recommendation["explanation"]


def test_metric_recommendations_aggregate_multiple_digests_per_full_scope(
    learning, tmp_path: Path
) -> None:
    service, ip_id, lane_id, _, _ = learning
    for index in range(3):
        _, job_dir = _write_owned_metric_job(
            service, ip_id, lane_id, index + 1, source_note=f"sample-{index}"
        )
        service.ingest_performance_files(ip_id, job_dir)

    recommendations = service.list_applicable_recommendations(ip_id, lane_id, "douyin")

    assert len(recommendations) == 1
    assert recommendations[0]["sample_size"] == 3
    assert recommendations[0]["confidence_level"] == "low"


@pytest.mark.parametrize(
    ("distinct_jobs", "expected_confidence"),
    [(2, "observing"), (3, "low"), (6, "medium"), (12, "high")],
)
def test_metric_confidence_uses_the_3_6_12_distinct_digest_thresholds(
    learning, tmp_path: Path, distinct_jobs: int, expected_confidence: str
) -> None:
    service, ip_id, lane_id, _, _ = learning
    latest = None
    for index in range(distinct_jobs):
        _, job_dir = _write_owned_metric_job(
            service, ip_id, lane_id, index + 1, source_note=f"sample-{index}"
        )
        latest = service.ingest_performance_files(ip_id, job_dir)

    assert latest is not None
    assert latest["sample_size"] == distinct_jobs
    assert latest["confidence_level"] == expected_confidence


def test_metrics_reject_unready_analysis_without_writing_evidence(learning, tmp_path: Path) -> None:
    service, ip_id, lane_id, _, _ = learning
    _, job_dir = _write_owned_metric_job(service, ip_id, lane_id, 1)
    (job_dir / "next_video_analysis.json").write_text(
        json.dumps({"state": "collecting"}), encoding="utf-8"
    )

    with pytest.raises(ValueError, match="analysis state"):
        service.ingest_performance_files(ip_id, job_dir)

    assert service.list_applicable_recommendations(ip_id, lane_id, "douyin") == []


def test_ingestion_reads_only_the_three_allowed_metric_artifacts(learning, tmp_path: Path) -> None:
    service, ip_id, lane_id, _, _ = learning
    _, job_dir = _write_owned_metric_job(service, ip_id, lane_id, 1)
    (job_dir / "untrusted.json").write_text(
        json.dumps({"next_video": {"format": "poisoned"}}), encoding="utf-8"
    )

    result = service.ingest_performance_files(ip_id, job_dir)

    assert result["video_format_id"] == "真人口播"


def test_ingestion_rejects_symlinked_metric_artifacts(learning) -> None:
    service, ip_id, lane_id, _, _ = learning
    _, job_dir = _write_owned_metric_job(service, ip_id, lane_id, 1)

    outside = job_dir.parent / "outside-metrics.json"
    outside.write_text("{}", encoding="utf-8")
    metric = job_dir / "metrics.json"
    metric.unlink()
    metric.symlink_to(outside)
    with pytest.raises(ValueError, match="regular file"):
        service.ingest_performance_files(ip_id, job_dir)


def test_edit_recording_requires_a_real_owned_job(learning) -> None:
    service, ip_id, lane_id, other_ip_id, _ = learning
    job_id = _job_id(1)
    before = "现在就私信我领取资料"
    after = "评论告诉我想看什么"

    with pytest.raises(ValueError, match="unsafe"):
        service.record_edit_pattern(ip_id, lane_id, job_id, before, after)

    _write_owned_job(service, other_ip_id, "other-lane", job_id)
    with pytest.raises(ValueError, match="does not belong"):
        service.record_edit_pattern(ip_id, lane_id, job_id, before, after)


def test_one_click_recording_hook_uses_the_job_ip_and_lane(
    learning, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.one_click_jobs import prepare_one_click_job, record_content_edit_pattern

    service, ip_id, lane_id, _, _ = learning
    monkeypatch.setattr("app.one_click_jobs.ONE_CLICK_DIR", service.one_click_root)
    job = prepare_one_click_job(
        "https://v.douyin.com/example/", ip_id=ip_id, content_lane_id=lane_id
    )

    result = record_content_edit_pattern(
        job["job_id"],
        "现在就私信我领取完整资料",
        "评论区告诉我你最想解决哪一步",
        ip_memory_learning=service,
    )

    assert result["learning_status"] == "recorded"
    assert result["learning_candidate"]["pattern"] == "replace_hard_cta"
    assert result["learning_candidate"]["content_lane_id"] == lane_id


def test_one_click_recording_hook_retains_retryable_outbox_on_learning_failure(
    learning, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.one_click_jobs import prepare_one_click_job, record_content_edit_pattern

    service, ip_id, lane_id, _, _ = learning
    monkeypatch.setattr("app.one_click_jobs.ONE_CLICK_DIR", service.one_click_root)
    job = prepare_one_click_job(
        "https://v.douyin.com/example/", ip_id=ip_id, content_lane_id=lane_id
    )

    class FailingLearner:
        def record_edit_pattern(self, *_args, **_kwargs):
            raise RuntimeError("database temporarily unavailable")

    result = record_content_edit_pattern(
        job["job_id"],
        "现在就私信我领取完整资料",
        "评论区告诉我你最想解决哪一步",
        ip_memory_learning=FailingLearner(),
    )

    outbox = service.one_click_root / job["job_id"] / "ip_memory_learning_outbox.json"
    assert result["learning_status"] == "pending"
    assert outbox.is_file()
    assert json.loads(outbox.read_text(encoding="utf-8"))["before"] == "现在就私信我领取完整资料"


def test_learning_outbox_replays_once_after_an_initial_recording_failure(
    learning, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.one_click_jobs import (
        drain_ip_memory_learning_outbox,
        prepare_one_click_job,
        reconcile_ip_memory_learning_outboxes,
        record_content_edit_pattern,
    )

    service, ip_id, lane_id, _, _ = learning
    monkeypatch.setattr("app.one_click_jobs.ONE_CLICK_DIR", service.one_click_root)
    job = prepare_one_click_job(
        "https://v.douyin.com/example/", ip_id=ip_id, content_lane_id=lane_id
    )

    class FailOnceLearner:
        def __init__(self) -> None:
            self.failed = False

        def record_edit_pattern(self, *args, **kwargs):
            if not self.failed:
                self.failed = True
                raise RuntimeError("database temporarily unavailable")
            return service.record_edit_pattern(*args, **kwargs)

    learner = FailOnceLearner()
    saved = record_content_edit_pattern(
        job["job_id"],
        "现在就私信我领取完整资料",
        "评论区告诉我你最想解决哪一步",
        ip_memory_learning=learner,
    )
    outbox = service.one_click_root / job["job_id"] / "ip_memory_learning_outbox.json"

    assert saved["learning_status"] == "pending"
    assert outbox.is_file()

    reconciled = reconcile_ip_memory_learning_outboxes(ip_memory_learning=learner)
    repeated = drain_ip_memory_learning_outbox(
        job["job_id"], ip_memory_learning=learner
    )

    assert reconciled == [{"job_id": job["job_id"], "learning_status": "recorded"}]
    assert not outbox.exists()
    assert repeated["learning_status"] == "not_pending"
    with service.store._database.connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM preference_candidate_examples"
        ).fetchone()[0] == 1


def test_api_records_edits_ingests_metrics_and_lists_scoped_recommendations(
    learning, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.main import app

    service, ip_id, lane_id, _, _ = learning
    job_id, _ = _write_owned_metric_job(service, ip_id, lane_id, 1)
    monkeypatch.setattr("app.main.get_ip_memory_learning", lambda: service)
    client = TestClient(app)

    ingested = client.post(
        f"/api/ip-memory/ips/{ip_id}/learning/performance/ingest",
        json={"job_id": job_id},
    )
    listed = client.get(
        f"/api/ip-memory/ips/{ip_id}/learning/recommendations",
        params={"content_lane_id": lane_id, "platform": "douyin"},
    )

    assert ingested.status_code == 200
    assert listed.status_code == 200
    assert {item["kind"] for item in listed.json()["recommendations"]} == {"performance"}


def test_public_metric_ingest_rejects_caller_selected_account(
    learning, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.main import app

    service, ip_id, lane_id, _, _ = learning
    job_id, _ = _write_owned_metric_job(service, ip_id, lane_id, 1)
    monkeypatch.setattr("app.main.get_ip_memory_learning", lambda: service)
    response = TestClient(app).post(
        f"/api/ip-memory/ips/{ip_id}/learning/performance/ingest",
        json={"job_id": job_id, "account_id": "account-b"},
    )

    assert response.status_code == 422
    assert "account_id" in str(response.json()["detail"])


def test_public_metric_ingest_derives_the_persisted_account_and_rejects_a_mismatch(
    learning, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.main import app

    service, ip_id, lane_id, _, _ = learning
    job_id, _ = _write_owned_metric_job(service, ip_id, lane_id, 1)
    monkeypatch.setattr("app.main.get_ip_memory_learning", lambda: service)
    client = TestClient(app)

    ingested = client.post(
        f"/api/ip-memory/ips/{ip_id}/learning/performance/ingest",
        json={"job_id": job_id},
    )
    mismatch = client.post(
        f"/api/ip-memory/ips/{ip_id}/learning/performance/ingest",
        json={"job_id": job_id, "account_id": "account-b"},
    )

    assert ingested.status_code == 200
    assert ingested.json()["account_id"] == "account-a"
    assert mismatch.status_code == 422
    assert "account_id" in str(mismatch.json()["detail"])


def test_metric_ingestion_fails_closed_without_a_persisted_account_binding(
    learning,
) -> None:
    service, ip_id, lane_id, _, _ = learning
    job_id = _job_id(1)
    job_dir = _write_owned_job(service, ip_id, lane_id, job_id)
    _write_metric_files(job_dir)

    with pytest.raises(ValueError, match="immutable account binding"):
        service.ingest_performance_job(ip_id, job_id)

    assert service.list_applicable_recommendations(ip_id, lane_id, "douyin") == []


def test_metric_ingestion_rejects_a_directory_outside_the_configured_job_root(
    learning, tmp_path: Path
) -> None:
    service, ip_id, lane_id, _, _ = learning
    outside = tmp_path / _job_id(99)
    _write_metric_files(outside)

    with pytest.raises(ValueError, match="canonical one-click"):
        service.ingest_performance_files(ip_id, outside)


@pytest.mark.parametrize("unsafe_name", ["../escape", _job_id(98)])
def test_metric_ingestion_rejects_traversal_and_symlinked_job_directories(
    learning, tmp_path: Path, unsafe_name: str
) -> None:
    service, ip_id, lane_id, _, _ = learning
    root = service.one_click_root
    target = tmp_path / "outside"
    _write_metric_files(target)
    if unsafe_name == "../escape":
        candidate = root / unsafe_name
    else:
        root.mkdir(parents=True)
        candidate = root / unsafe_name
        candidate.symlink_to(target, target_is_directory=True)

    with pytest.raises(ValueError, match="job"):
        service.ingest_performance_files(ip_id, candidate)


def test_number_removal_requires_explicit_unverified_ledger_evidence(learning) -> None:
    service, ip_id, lane_id, _, _ = learning
    job_id = _job_id(1)
    _write_owned_job(service, ip_id, lane_id, job_id)

    with pytest.raises(ValueError, match="deterministic preference catalog"):
        service.record_edit_pattern(
            ip_id,
            lane_id,
            job_id,
            "90%的孩子都需要这套方法",
            "这套方法先从一个作品开始",
        )

    result = service.record_edit_pattern(
        ip_id,
        lane_id,
        job_id,
        "90%的孩子都需要这套方法",
        "这套方法先从一个作品开始",
        detector_context={
            "unverified_number_evidence": [
                {"text": "90%", "status": "unverified", "approved": True}
            ]
        },
    )
    assert result["pattern"] == "remove_unverified_number"


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("现在就私信我领取资料，评论告诉我想看什么", "现在就私信我领取资料，评论告诉我想看什么"),
        ("让孩子学会AI，也能交付作品", "让孩子学会AI，也能交付作品"),
        (
            "大家好，今天和大家聊孩子学AI。后面是很长的补充说明。",
            "大家好，今天和大家聊孩子学AI。",
        ),
    ],
)
def test_detectors_do_not_record_overlapping_but_unchanged_target_spans(
    learning, before: str, after: str
) -> None:
    service, ip_id, lane_id, _, _ = learning

    with pytest.raises(ValueError, match="deterministic preference catalog"):
        _write_owned_job(service, ip_id, lane_id, _job_id(10))
        service.record_edit_pattern(ip_id, lane_id, _job_id(10), before, after)


def test_overlapping_legitimate_changes_record_every_matching_pattern(learning) -> None:
    service, ip_id, lane_id, _, _ = learning
    _write_owned_job(service, ip_id, lane_id, _job_id(11))

    result = service.record_edit_pattern(
        ip_id,
        lane_id,
        _job_id(11),
        "现在就私信我领取资料，让孩子学会AI",
        "评论告诉我想看什么，让孩子交付一份作品",
    )

    assert result["patterns"] == ["replace_hard_cta", "prefer_concrete_result"]


def test_concurrent_first_observations_share_one_candidate(learning) -> None:
    service, ip_id, lane_id, _, _ = learning
    barrier = threading.Barrier(2)
    errors: list[Exception] = []

    def record(job_id: str) -> None:
        try:
            barrier.wait()
            service.record_edit_pattern(
                ip_id,
                lane_id,
                job_id,
                "现在就私信我领取资料",
                "评论告诉我想看什么",
            )
        except Exception as error:  # pragma: no cover - asserted below
            errors.append(error)

    job_ids = [_job_id(20), _job_id(21)]
    for job_id in job_ids:
        _write_owned_job(service, ip_id, lane_id, job_id)
    threads = [threading.Thread(target=record, args=(job_id,)) for job_id in job_ids]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    with service.store._database.connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM preference_candidates WHERE ip_id=? AND content_lane_id=? AND pattern=?",
            (ip_id, lane_id, "replace_hard_cta"),
        ).fetchone()[0] == 1
