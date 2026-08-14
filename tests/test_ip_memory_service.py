from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3

import pytest

from app.ip_memory_db import IPMemoryDatabase
from app.ip_memory_store import IPMemoryStore


@pytest.fixture
def service(tmp_path: Path):
    from app.ip_memory_service import IPMemoryService

    db = IPMemoryDatabase(tmp_path / "data" / "ip_memory" / "ip_memory.sqlite3")
    assert db.migrate() == 2
    with db.connect() as conn:
        conn.executemany(
            """
            INSERT INTO ip_profiles (ip_id, display_name, created_at, updated_at)
            VALUES (?, ?, '2026-08-02T00:00:00+00:00',
                    '2026-08-02T00:00:00+00:00')
            """,
            [("ip-a", "IP A"), ("ip-b", "IP B")],
        )
    store = IPMemoryStore(db)
    store.create_content_lane("ip-a", "Education", "Parents", "traffic")
    store.create_content_lane("ip-b", "Other", "Buyers", "conversion")
    return IPMemoryService(store)


def _lane_id(service, ip_id: str) -> str:
    return service.store.list_content_lanes(ip_id)[0]["content_lane_id"]


def _confirm(
    service,
    statement: str,
    *,
    sensitivity: str = "normal",
    ip_id: str = "ip-a",
    scope: str = "global",
    content_lane_id: str | None = None,
    **fields,
):
    candidate = service.create_fact_candidate(
        ip_id,
        statement,
        source_type="manual",
        confidence=1.0,
        content_lane_id=content_lane_id,
    )
    return service.confirm_fact(
        ip_id,
        [candidate["candidate_id"]],
        statement,
        category="identity",
        scope=scope,
        content_lane_id=content_lane_id,
        sensitivity=sensitivity,
        confirmed_by="user",
        **fields,
    )


def test_confirmed_fact_keeps_all_candidate_sources(service) -> None:
    first = service.create_fact_candidate(
        "ip-a", "本人经营教育项目", source_type="manual", confidence=1.0
    )
    second = service.create_fact_candidate(
        "ip-a", "本人经营教育项目", source_type="document", confidence=0.8,
        source_ref="/tmp/profile.md",
    )

    fact = service.confirm_fact(
        "ip-a",
        [first["candidate_id"], second["candidate_id"]],
        "本人经营教育项目",
        category="identity",
        scope="global",
        confirmed_by="user",
    )

    assert {item["candidate_id"] for item in fact["sources"]} == {
        first["candidate_id"],
        second["candidate_id"],
    }
    assert {item["status"] for item in fact["sources"]} == {"confirmed"}


def test_first_six_readback_reuses_global_answers_and_isolates_lane_answers(service) -> None:
    first_lane = _lane_id(service, "ip-a")
    second_lane = service.store.create_content_lane(
        "ip-a", "Second", "Teachers", "persona"
    )["content_lane_id"]
    service.save_first_six(
        "ip-a",
        first_lane,
        {"1": "长期记录真实实践", "2": "关注孩子AI学习的家长"},
    )
    service.save_first_six(
        "ip-a",
        second_lane,
        {"2": "关注课堂应用的老师"},
    )

    first = service.get_first_six("ip-a", first_lane)
    second = service.get_first_six("ip-a", second_lane)

    assert first["answers"] == {
        "1": "长期记录真实实践",
        "2": "关注孩子AI学习的家长",
    }
    assert second["answers"] == {
        "1": "长期记录真实实践",
        "2": "关注课堂应用的老师",
    }


def test_first_six_readback_uses_the_last_edit_even_when_reverting_to_an_older_answer(
    service,
) -> None:
    lane_id = _lane_id(service, "ip-a")

    service.save_first_six("ip-a", lane_id, {"2": "第一版受众"})
    service.save_first_six("ip-a", lane_id, {"2": "第二版受众"})
    latest = service.save_first_six("ip-a", lane_id, {"2": "第一版受众"})

    restored = service.get_first_six("ip-a", lane_id)
    q2 = [item for item in latest["candidates"] if item["question_number"] == 2]

    assert restored["answers"]["2"] == "第一版受众"
    assert q2 and q2[0]["statement"] == "第2问是第一版受众"


def test_candidate_and_fact_lists_are_scoped_and_include_all_sources(service) -> None:
    lane_id = _lane_id(service, "ip-a")
    other_lane = service.store.create_content_lane(
        "ip-a", "Other lane", "Other audience", "mixed"
    )["content_lane_id"]
    global_candidate = service.create_fact_candidate(
        "ip-a",
        "全局待确认",
        source_type="manual",
        confidence=1.0,
        category="identity",
        scope="global",
    )
    lane_candidate = service.create_fact_candidate(
        "ip-a",
        "当前线待确认",
        source_type="manual",
        confidence=1.0,
        category="product",
        scope="content_lane",
        content_lane_id=lane_id,
    )
    service.create_fact_candidate(
        "ip-a",
        "其他线待确认",
        source_type="manual",
        confidence=1.0,
        category="product",
        scope="content_lane",
        content_lane_id=other_lane,
    )
    corroborating = service.create_fact_candidate(
        "ip-a",
        "已确认事实的第二来源",
        source_type="document",
        confidence=0.8,
        category="identity",
        scope="global",
    )
    confirmed = service.confirm_fact(
        "ip-a",
        [global_candidate["candidate_id"], corroborating["candidate_id"]],
        "这是已确认事实",
        category="identity",
        scope="global",
    )

    candidates = service.list_fact_candidates(
        "ip-a", content_lane_id=lane_id, status="pending"
    )
    facts = service.list_confirmed_facts("ip-a", content_lane_id=lane_id)

    assert [item["candidate_id"] for item in candidates] == [
        lane_candidate["candidate_id"]
    ]
    listed = next(item for item in facts if item["fact_id"] == confirmed["fact_id"])
    assert {item["candidate_id"] for item in listed["sources"]} == {
        global_candidate["candidate_id"],
        corroborating["candidate_id"],
    }
    assert service.list_fact_candidates("ip-b", status="pending") == []


def test_conflicting_candidates_are_grouped_pending_without_auto_resolution(service) -> None:
    earlier = service.create_fact_candidate(
        "ip-a", "产品价格是99元", source_type="manual", confidence=1.0
    )
    later = service.create_fact_candidate(
        "ip-a", "产品价格是199元", source_type="document", confidence=0.8
    )

    conflicts = service.detect_fact_conflicts("ip-a", later["candidate_id"])

    assert [item["candidate_id"] for item in conflicts] == [earlier["candidate_id"]]
    assert conflicts[0]["conflict_group_id"]
    assert conflicts[0]["conflict_group_id"] == later["conflict_group_id"]
    assert conflicts[0]["status"] == "pending"
    assert later["status"] == "pending"


def test_conflicts_require_matching_validated_category_scope_and_lane(service) -> None:
    lane_id = _lane_id(service, "ip-a")
    product_global = service.create_fact_candidate(
        "ip-a",
        "产品价格是99元",
        source_type="manual",
        confidence=1.0,
        category="product",
        scope="global",
    )
    identity_global = service.create_fact_candidate(
        "ip-a",
        "产品价格是199元",
        source_type="manual",
        confidence=1.0,
        category="identity",
        scope="global",
    )
    product_lane = service.create_fact_candidate(
        "ip-a",
        "产品价格是299元",
        source_type="manual",
        confidence=1.0,
        category="product",
        scope="content_lane",
        content_lane_id=lane_id,
    )
    product_global_conflict = service.create_fact_candidate(
        "ip-a",
        "产品价格是399元",
        source_type="document",
        confidence=0.8,
        category="product",
        scope="global",
    )

    conflicts = service.detect_fact_conflicts(
        "ip-a", product_global_conflict["candidate_id"]
    )

    assert product_global["metadata_json"] == '{"category":"product","scope":"global"}'
    with service.store._database.connect() as conn:
        stored_metadata = conn.execute(
            """
            SELECT payload FROM audit_events
            WHERE ip_id=? AND event_type='candidate_metadata' AND entity_id=?
            """,
            ("ip-a", product_global["candidate_id"]),
        ).fetchone()[0]
    assert stored_metadata == product_global["metadata_json"]
    assert {item["candidate_id"] for item in conflicts} == {
        product_global["candidate_id"]
    }
    assert identity_global["conflict_group_id"] is None
    assert product_lane["conflict_group_id"] is None
    assert product_global["status"] == product_global_conflict["status"] == "pending"


def test_retiring_a_fact_creates_a_new_version_without_mutating_history(service) -> None:
    first = _confirm(service, "我是教育创业者")
    original = service.create_profile_version("ip-a", "记录当前资料")

    retired = service.retire_fact("ip-a", first["fact_id"], "不再适用")

    assert retired["version_number"] == original["version_number"] + 1
    assert first["fact_id"] in original["fact_ids"]
    assert first["fact_id"] not in retired["fact_ids"]
    assert service.get_profile_version("ip-a", original["version_id"])["fact_ids"] == original[
        "fact_ids"
    ]


def test_restoring_a_historical_membership_creates_a_new_version_and_keeps_old_task(service) -> None:
    first = _confirm(service, "我是教育创业者")
    v1 = service.get_current_profile_version("ip-a")
    lane_id = _lane_id(service, "ip-a")
    old_snapshot = service.freeze_task_snapshot("job-v1", "ip-a", lane_id)
    second = _confirm(service, "我服务家长群体")
    v2 = service.get_current_profile_version("ip-a")

    v3 = service.restore_profile_version("ip-a", v1["version_id"])

    assert v2["version_number"] == v1["version_number"] + 1
    assert v3["version_number"] == v2["version_number"] + 1
    assert v3["fact_ids"] == v1["fact_ids"] == [first["fact_id"]]
    assert second["fact_id"] not in v3["fact_ids"]
    assert service.load_snapshot(old_snapshot["profile_snapshot_id"])["fact_ids"] == [
        first["fact_id"]
    ]


def test_snapshot_admits_normal_facts_and_only_explicit_personal_facts(service) -> None:
    normal = _confirm(service, "我提供教育咨询")
    personal = _confirm(service, "我的私人联系方式是123", sensitivity="personal")
    sensitive = _confirm(service, "身份证号码是秘密", sensitivity="sensitive")
    lane_id = _lane_id(service, "ip-a")

    default_snapshot = service.freeze_task_snapshot("job-default", "ip-a", lane_id)
    consented_snapshot = service.freeze_task_snapshot(
        "job-consented", "ip-a", lane_id, personal_fact_ids=[personal["fact_id"]]
    )

    assert default_snapshot["prompt_fact_ids"] == [normal["fact_id"]]
    assert personal["fact_id"] not in default_snapshot["prompt_fact_ids"]
    assert sensitive["fact_id"] in default_snapshot["blocked_fact_ids"]
    assert sensitive["fact_id"] not in default_snapshot["prompt_fact_ids"]
    assert set(consented_snapshot["prompt_fact_ids"]) == {
        normal["fact_id"],
        personal["fact_id"],
    }
    assert sensitive["fact_id"] not in consented_snapshot["prompt_fact_ids"]


def test_snapshot_is_frozen_once_with_matching_database_membership_hash_and_file(service) -> None:
    fact = _confirm(service, "我提供教育咨询")
    lane_id = _lane_id(service, "ip-a")

    snapshot = service.freeze_task_snapshot("job-frozen", "ip-a", lane_id)
    repeated = service.freeze_task_snapshot("job-frozen", "ip-a", lane_id)
    snapshot_path = service.snapshot_dir / "ip-a" / f"{snapshot['profile_snapshot_id']}.json"
    with service.store._database.connect() as conn:
        row = conn.execute(
            "SELECT fact_ids, profile_snapshot_sha256 FROM task_profile_snapshots WHERE profile_snapshot_id=?",
            (snapshot["profile_snapshot_id"],),
        ).fetchone()

    assert repeated == snapshot
    assert json.loads(row["fact_ids"]) == [fact["fact_id"]]
    assert row["profile_snapshot_sha256"] == snapshot["profile_snapshot_sha256"]
    assert snapshot_path.exists()
    assert json.loads(snapshot_path.read_text(encoding="utf-8")) == snapshot


def test_commit_failure_removes_snapshot_file_and_compensates_snapshot_row(
    service, monkeypatch
) -> None:
    _confirm(service, "我提供教育咨询")
    lane_id = _lane_id(service, "ip-a")
    database = service.store._database
    original_transaction = database.transaction
    transaction_calls = 0

    @contextmanager
    def fail_commit_transaction():
        nonlocal transaction_calls
        if transaction_calls:
            with original_transaction() as conn:
                yield conn
            return
        transaction_calls += 1
        conn = database.connect()
        conn.execute("BEGIN")
        try:
            yield conn
        except BaseException:
            conn.rollback()
            raise
        else:
            conn.commit()
            raise sqlite3.OperationalError("simulated commit failure")
        finally:
            conn.close()

    monkeypatch.setattr(database, "transaction", fail_commit_transaction)

    with pytest.raises(sqlite3.OperationalError, match="simulated commit failure"):
        service.freeze_task_snapshot("job-commit-failure", "ip-a", lane_id)

    assert list((service.snapshot_dir / "ip-a").glob("*.json")) == []
    with database.connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM task_profile_snapshots WHERE job_id=?",
            ("job-commit-failure",),
        ).fetchone()[0] == 0


def test_freeze_excludes_expired_and_future_facts_from_a_restored_old_version(service) -> None:
    expired = _confirm(service, "曾经有效的事实", valid_until="2999-01-01T00:00:00+00:00")
    future = _confirm(service, "目前有效的另一事实", valid_from="2000-01-01T00:00:00+00:00")
    historical_version = service.get_current_profile_version("ip-a")
    with service.store._database.connect() as conn:
        conn.execute(
            "UPDATE confirmed_facts SET valid_until='2000-01-01T00:00:00+00:00' WHERE fact_id=?",
            (expired["fact_id"],),
        )
        conn.execute(
            "UPDATE confirmed_facts SET valid_from='2999-01-01T00:00:00+00:00', valid_until=NULL WHERE fact_id=?",
            (future["fact_id"],),
        )
    restored = service.restore_profile_version("ip-a", historical_version["version_id"])
    lane_id = _lane_id(service, "ip-a")

    snapshot = service.freeze_task_snapshot("job-expired-restore", "ip-a", lane_id)

    assert {expired["fact_id"], future["fact_id"]} <= set(restored["fact_ids"])
    assert snapshot["prompt_fact_ids"] == []
    assert {expired["fact_id"], future["fact_id"]} <= set(snapshot["excluded_fact_ids"])


def test_snapshot_rejects_requested_version_and_snapshot_id_together(service) -> None:
    from app.ip_memory_service import ProfileSnapshotSelectionError

    _confirm(service, "我提供教育咨询")
    lane_id = _lane_id(service, "ip-a")
    snapshot = service.freeze_task_snapshot("job-original", "ip-a", lane_id)

    with pytest.raises(ProfileSnapshotSelectionError) as error:
        service.freeze_task_snapshot(
            "job-conflict",
            "ip-a",
            lane_id,
            requested_profile_version="current",
            profile_snapshot_id=snapshot["profile_snapshot_id"],
        )

    assert error.value.code == "profile_snapshot_selection_conflict"


def test_snapshot_accepts_an_explicit_numeric_profile_version_string(service) -> None:
    _confirm(service, "我提供教育咨询")
    version = service.get_current_profile_version("ip-a")
    lane_id = _lane_id(service, "ip-a")

    snapshot = service.freeze_task_snapshot(
        "job-explicit-version",
        "ip-a",
        lane_id,
        requested_profile_version=str(version["version_number"]),
    )

    assert snapshot["profile_version"] == version["version_number"]


def test_historical_snapshot_can_be_reused_without_requesting_a_new_version(service) -> None:
    _confirm(service, "我提供教育咨询")
    lane_id = _lane_id(service, "ip-a")
    original = service.freeze_task_snapshot("job-original", "ip-a", lane_id)

    reused = service.freeze_task_snapshot(
        "job-rerun",
        "ip-a",
        lane_id,
        profile_snapshot_id=original["profile_snapshot_id"],
    )

    assert reused == original


def test_service_rejects_cross_ip_candidates_versions_and_snapshots(service) -> None:
    candidate = service.create_fact_candidate(
        "ip-a", "我提供教育咨询", source_type="manual", confidence=1.0
    )
    lane_b = _lane_id(service, "ip-b")

    with pytest.raises(LookupError):
        service.confirm_fact(
            "ip-b",
            [candidate["candidate_id"]],
            "我提供教育咨询",
            category="identity",
            scope="global",
            confirmed_by="user",
        )
    with pytest.raises(LookupError):
        service.freeze_task_snapshot("job-cross-ip", "ip-a", lane_b)
