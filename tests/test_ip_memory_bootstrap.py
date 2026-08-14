from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

import pytest

from app import content_foundation
from app.ip_memory_db import IPMemoryDatabase
from app.ip_memory_service import IPMemoryService, IPMemoryValidationError
from app.ip_memory_store import IPMemoryStore


ANSWERS = {
    "1": "我是一名教育创业者",
    "2": "12至15岁孩子家长",
    "3": "帮助家长判断孩子如何开始AI实践",
    "4": "有真实课程设计和交付复盘",
    "5": "重视可验证的真实体验",
    "6": "私信领取AI实践清单",
}


@pytest.fixture
def service(tmp_path: Path) -> IPMemoryService:
    database = IPMemoryDatabase(tmp_path / "ip_memory.sqlite3")
    assert database.migrate() == 2
    store = IPMemoryStore(database)
    store.create_ip("IP A")
    return IPMemoryService(store)


def _ip_id(service: IPMemoryService) -> str:
    with service.store._database.connect() as conn:
        return conn.execute("SELECT ip_id FROM ip_profiles").fetchone()[0]


def _lane_id(service: IPMemoryService, ip_id: str) -> str:
    return service.store.create_content_lane(ip_id, "教育线", "家长", "traffic")[
        "content_lane_id"
    ]


def _counts(service: IPMemoryService) -> tuple[int, int, int]:
    with service.store._database.connect() as conn:
        return tuple(
            conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("fact_candidates", "confirmed_facts", "profile_versions")
        )


def test_legacy_preview_is_non_persistent_and_apply_creates_only_candidates(
    service: IPMemoryService,
) -> None:
    workspace = content_foundation.empty_state()
    workspace["ip_id"] = _ip_id(service)

    before = _counts(service)
    preview = service.preview_legacy_bootstrap(workspace)

    assert _counts(service) == before
    assert preview["answers"]
    assert preview["preview_id"]

    result = service.apply_legacy_bootstrap(preview["preview_id"])

    assert result["confirmed_fact_count"] == 0
    assert result["profile_version_count"] == 0
    assert result["candidate_count"] > 0
    assert {item["source_type"] for item in result["candidates"]} == {"import"}
    assert all(item["source_ref"].startswith("legacy://workspace/") for item in result["candidates"])
    assert all(item["source_timestamp"] for item in result["candidates"])
    assert all(item["status"] == "pending" for item in result["candidates"])


def test_legacy_apply_uses_the_stored_preview_once(service: IPMemoryService) -> None:
    workspace = content_foundation.empty_state()
    workspace["ip_id"] = _ip_id(service)
    preview = service.preview_legacy_bootstrap(workspace)

    first = service.apply_legacy_bootstrap(preview["preview_id"])
    second = service.apply_legacy_bootstrap(preview["preview_id"])

    assert second == first
    assert _counts(service) == (first["candidate_count"], 0, 0)


def test_legacy_apply_returns_defensive_copies_of_its_cached_result(
    service: IPMemoryService,
) -> None:
    workspace = content_foundation.empty_state()
    workspace["ip_id"] = _ip_id(service)
    preview = service.preview_legacy_bootstrap(workspace)

    first = service.apply_legacy_bootstrap(preview["preview_id"])
    expected_statement = first["candidates"][0]["statement"]
    first["candidates"][0]["statement"] = "客户端篡改的结果"
    repeated = service.apply_legacy_bootstrap(preview["preview_id"])

    assert repeated["candidates"][0]["statement"] == expected_statement


def test_legacy_apply_uses_its_stored_preview_not_a_mutated_response(
    service: IPMemoryService,
) -> None:
    workspace = content_foundation.empty_state()
    workspace["ip_id"] = _ip_id(service)
    preview = service.preview_legacy_bootstrap(workspace)
    expected_statement = preview["candidate_previews"][0]["statement"]
    preview["candidate_previews"][0]["statement"] = "客户端篡改的预览"

    result = service.apply_legacy_bootstrap(preview["preview_id"])

    assert result["candidates"][0]["statement"] == expected_statement


def test_legacy_preview_rejects_a_lane_without_an_explicit_ip(
    service: IPMemoryService,
) -> None:
    lane_id = _lane_id(service, _ip_id(service))

    with pytest.raises(IPMemoryValidationError) as error:
        service.preview_legacy_bootstrap({"content_lane_id": lane_id})

    assert error.value.code == "ip_scope_mismatch"


def test_legacy_preview_validates_its_explicit_target_binding(
    service: IPMemoryService,
) -> None:
    ip_id = _ip_id(service)
    other_ip = service.store.create_ip("IP B")["ip_id"]
    other_lane = _lane_id(service, other_ip)

    with pytest.raises(LookupError):
        service.preview_legacy_bootstrap(
            {"ip_id": ip_id, "content_lane_id": other_lane}
        )


def test_legacy_preview_expires_and_a_newer_preview_supersedes_it(
    service: IPMemoryService,
) -> None:
    current = [datetime(2026, 8, 2, tzinfo=timezone.utc)]
    clocked = IPMemoryService(
        service.store,
        clock=lambda: current[0],
        preview_ttl_seconds=60,
    )
    workspace = content_foundation.empty_state()
    workspace["ip_id"] = _ip_id(service)

    expired = clocked.preview_legacy_bootstrap(workspace)
    current[0] += timedelta(seconds=61)
    with pytest.raises(IPMemoryValidationError) as error:
        clocked.apply_legacy_bootstrap(expired["preview_id"])
    assert error.value.code == "legacy_bootstrap_preview_expired"

    current[0] += timedelta(seconds=1)
    older = clocked.preview_legacy_bootstrap(workspace)
    newer = clocked.preview_legacy_bootstrap(workspace)
    with pytest.raises(IPMemoryValidationError) as error:
        clocked.apply_legacy_bootstrap(older["preview_id"])
    assert error.value.code == "legacy_bootstrap_preview_superseded"
    assert clocked.apply_legacy_bootstrap(newer["preview_id"])["candidate_count"] > 0


def test_concurrent_legacy_apply_creates_one_target_and_candidate_set(
    service: IPMemoryService,
) -> None:
    initial_ip = _ip_id(service)
    second_ip = service.store.create_ip("IP B")["ip_id"]
    preview = service.preview_legacy_bootstrap(content_foundation.empty_state())

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(
            executor.map(
                lambda _: service.apply_legacy_bootstrap(preview["preview_id"]), range(2)
            )
    )

    assert results[0] == results[1]
    assert results[0]["ip_id"] not in {initial_ip, second_ip}
    with service.store._database.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM ip_profiles").fetchone()[0] == 3
        assert conn.execute("SELECT COUNT(*) FROM content_lanes").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM fact_candidates").fetchone()[0] == results[0]["candidate_count"]


def test_first_six_assigns_questions_two_three_six_to_lane(
    service: IPMemoryService,
) -> None:
    ip_id = _ip_id(service)
    lane_id = _lane_id(service, ip_id)

    result = service.save_first_six(ip_id, lane_id, ANSWERS)

    assert set(result["lane_question_numbers"]) == {2, 3, 6}
    assert set(result["global_question_numbers"]) == {1, 4, 5}
    assert result["confirmed_fact_count"] == 0
    assert result["profile_version_count"] == 0
    for candidate in result["candidates"]:
        assert candidate["source_type"] == "manual"
        assert candidate["status"] == "pending"
        if candidate["question_number"] in {2, 3, 6}:
            assert candidate["content_lane_id"] == lane_id
            assert candidate["scope"] == "content_lane"
        else:
            assert candidate["content_lane_id"] is None
            assert candidate["scope"] == "global"


def test_first_six_does_not_cross_ip_or_duplicate_manual_candidates(
    service: IPMemoryService,
) -> None:
    ip_id = _ip_id(service)
    lane_id = _lane_id(service, ip_id)
    other_ip = service.store.create_ip("IP B")["ip_id"]
    other_lane = _lane_id(service, other_ip)

    first = service.save_first_six(ip_id, lane_id, ANSWERS)
    repeated = service.save_first_six(ip_id, lane_id, ANSWERS)

    assert [item["candidate_id"] for item in repeated["candidates"]] == [
        item["candidate_id"] for item in first["candidates"]
    ]
    with pytest.raises(LookupError):
        service.save_first_six(ip_id, other_lane, ANSWERS)


def test_historical_scan_reads_only_named_artifacts_and_explicit_text_documents(
    service: IPMemoryService, tmp_path: Path
) -> None:
    ip_id = _ip_id(service)
    job_dir = tmp_path / "job-a"
    job_dir.mkdir()
    status_path = job_dir / "status.json"
    status_path.write_text(
        json.dumps({"account": {"positioning": "真实教育经营"}}, ensure_ascii=False),
        encoding="utf-8",
    )
    ignored_path = job_dir / "workspace.json"
    ignored_path.write_text('{"account_name":"不得读取"}', encoding="utf-8")
    document_path = tmp_path / "profile.md"
    document_path.write_text("本人持续复盘课程交付。\n", encoding="utf-8")
    source_bytes = {path: path.read_bytes() for path in (status_path, ignored_path, document_path)}

    result = service.scan_historical_candidates(ip_id, [job_dir], [document_path])

    assert result["confirmed_fact_count"] == 0
    assert result["profile_version_count"] == 0
    assert {item["source_type"] for item in result["candidates"]} == {"task", "document"}
    assert all(Path(item["source_ref"]).is_absolute() for item in result["candidates"])
    assert all(item["source_timestamp"] for item in result["candidates"])
    assert all(0.0 <= item["confidence"] <= 1.0 for item in result["candidates"])
    assert all("conflict_group_id" in item for item in result["candidates"])
    assert {path: path.read_bytes() for path in source_bytes} == source_bytes
    assert all("不得读取" not in item["statement"] for item in result["candidates"])


def test_historical_scan_is_idempotent_and_requires_ip_ownership(
    service: IPMemoryService, tmp_path: Path
) -> None:
    ip_id = _ip_id(service)
    job_dir = tmp_path / "job-a"
    job_dir.mkdir()
    (job_dir / "content_review.json").write_text(
        '{"evidence":"已完成真实交付"}', encoding="utf-8"
    )
    document_path = tmp_path / "proof.txt"
    document_path.write_text("客户确认了交付结果", encoding="utf-8")

    first = service.scan_historical_candidates(ip_id, [job_dir], [document_path])
    repeated = service.scan_historical_candidates(ip_id, [job_dir], [document_path])

    assert [item["candidate_id"] for item in repeated["candidates"]] == [
        item["candidate_id"] for item in first["candidates"]
    ]
    with pytest.raises(LookupError):
        service.scan_historical_candidates("missing-ip", [job_dir], [document_path])
