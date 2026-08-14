from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from app.ip_memory_db import IPMemoryDatabase
from app.ip_memory_service import IPMemoryService
from app.ip_memory_store import IPMemoryStore
from app.ip_memory_transfer import IPMemoryTransfer, TransferValidationError


def database_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture()
def transfer_fixture(tmp_path: Path):
    database = IPMemoryDatabase(tmp_path / "source.sqlite3")
    database.migrate()
    store = IPMemoryStore(database)
    service = IPMemoryService(store, snapshot_dir=tmp_path / "snapshots")
    profile = store.create_ip("芒果 AI")
    lane = store.create_content_lane(profile["ip_id"], "家长 AI", "关注孩子 AI 学习的家庭", "mixed")
    candidate_a = service.create_fact_candidate(
        profile["ip_id"], "长期记录真实带孩子使用 AI 的过程", source_type="manual",
        confidence=1.0, source_ref="manual:a", category="experience", scope="global",
    )
    candidate_b = service.create_fact_candidate(
        profile["ip_id"], "长期记录真实带孩子使用 AI 的过程", source_type="document",
        confidence=0.9, source_ref="document:b", category="experience", scope="global",
    )
    fact = service.confirm_fact(
        profile["ip_id"], [candidate_a["candidate_id"], candidate_b["candidate_id"]],
        "长期记录真实带孩子使用 AI 的过程", category="experience", scope="global",
    )
    asset = store.register_asset(profile["ip_id"], {
        "asset_type": "provider", "provider": "heygen", "provider_asset_id": "avatar-1",
        "status": "provider_unavailable",
    })
    authorization = store.authorize_asset(profile["ip_id"], asset["asset_id"], {
        "owner_identity": "本人", "authorized_subject": "本人数字人",
        "allowed_accounts": [], "allowed_platforms": [], "allowed_purposes": ["video"],
        "status": "valid", "revocable": True,
    })
    store.revoke_authorization(profile["ip_id"], authorization["authorization_id"])
    version = service.create_profile_version(profile["ip_id"], "初始正式档案")
    snapshot = service.freeze_task_snapshot("job-export", profile["ip_id"], lane["content_lane_id"])
    transfer = IPMemoryTransfer(database)
    package = transfer.export_ip(profile["ip_id"], tmp_path / "export")
    return transfer, package, profile, lane, fact, version, snapshot


def test_export_contains_manifest_hashes_inventory_and_no_credentials(transfer_fixture) -> None:
    _, package, *_ = transfer_fixture
    manifest = (package / "manifest.json").read_text(encoding="utf-8")
    assert '"schema_version"' in manifest
    assert '"files"' in manifest
    assert '"cloud_only"' in (package / "asset_inventory.json").read_text(encoding="utf-8")
    combined = "".join(path.read_text(encoding="utf-8") for path in package.glob("*.json"))
    for forbidden in ("api_key", "cookie", "session_token", "access_token"):
        assert forbidden not in combined.lower()


def test_import_preview_is_zero_write_and_builds_complete_id_map(transfer_fixture) -> None:
    transfer, package, profile, lane, fact, version, snapshot = transfer_fixture
    before = database_digest(transfer.db.path)
    preview = transfer.preview_import(package)
    assert database_digest(transfer.db.path) == before
    assert preview["mode_default"] == "new_ip"
    assert preview["conflicts"]
    for source_id in (
        profile["ip_id"], lane["content_lane_id"], fact["fact_id"],
        version["version_id"], snapshot["profile_snapshot_id"],
    ):
        assert source_id in preview["id_map"]


def test_tampered_package_is_rejected_before_preview(transfer_fixture) -> None:
    transfer, package, *_ = transfer_fixture
    entities = package / "entities.json"
    entities.write_text(entities.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    with pytest.raises(TransferValidationError, match="hash"):
        transfer.preview_import(package)


def test_new_ip_import_remaps_ids_and_never_reactivates_revoked_authorization(transfer_fixture) -> None:
    transfer, package, profile, *_ = transfer_fixture
    preview = transfer.preview_import(package)
    result = transfer.apply_import(preview["preview_id"], mode="new_ip")
    assert result["ip_id"] != profile["ip_id"]
    assert result["revoked_authorizations_reactivated"] == 0
    with transfer.db.transaction() as connection:
        rows = connection.execute(
            "SELECT status FROM asset_authorizations WHERE ip_id=?", (result["ip_id"],)
        ).fetchall()
        assert [row["status"] for row in rows] == ["revoked"]
        audit = connection.execute(
            "SELECT event_type FROM audit_events WHERE ip_id=? AND event_type='ip_import_applied'",
            (result["ip_id"],),
        ).fetchone()
        assert audit is not None


def test_imported_historical_snapshot_can_be_loaded_with_remapped_membership(transfer_fixture) -> None:
    transfer, package, _, _, _, _, source_snapshot = transfer_fixture
    preview = transfer.preview_import(package)
    result = transfer.apply_import(preview["preview_id"], mode="new_ip")
    imported_snapshot_id = result["id_map"][source_snapshot["profile_snapshot_id"]]
    service = IPMemoryService(
        IPMemoryStore(transfer.db), snapshot_dir=transfer.snapshot_dir
    )
    snapshot = service.load_snapshot(imported_snapshot_id)
    assert snapshot["ip_id"] == result["ip_id"]
    assert snapshot["profile_snapshot_id"] == imported_snapshot_id
    assert snapshot["profile_snapshot_sha256"]


def test_snapshot_write_failure_rolls_back_database_import(transfer_fixture, monkeypatch) -> None:
    transfer, package, *_ = transfer_fixture
    preview = transfer.preview_import(package)
    before_count = _ip_count(transfer.db)

    def fail_snapshot_write(**_kwargs):
        raise OSError("simulated snapshot disk failure")

    monkeypatch.setattr(transfer, "_write_imported_snapshot_files", fail_snapshot_write)
    with pytest.raises(OSError, match="snapshot disk failure"):
        transfer.apply_import(preview["preview_id"], mode="new_ip")
    assert _ip_count(transfer.db) == before_count


def test_merge_requires_explicit_fact_conflict_resolutions(transfer_fixture) -> None:
    transfer, package, *_ = transfer_fixture
    preview = transfer.preview_import(package)
    with pytest.raises(TransferValidationError, match="conflict"):
        transfer.apply_import(preview["preview_id"], mode="merge")


def test_merge_preserves_target_current_membership(transfer_fixture) -> None:
    transfer, package, _, _, source_fact, *_ = transfer_fixture
    store = IPMemoryStore(transfer.db)
    service = IPMemoryService(store, snapshot_dir=transfer.snapshot_dir)
    target = store.create_ip("目标 IP")
    store.create_content_lane(target["ip_id"], "目标内容线", "目标受众", "mixed")
    existing = service.create_fact_candidate(
        target["ip_id"], "目标 IP 原有且必须保留的事实", source_type="manual",
        confidence=1.0, category="identity", scope="global",
    )
    existing_fact = service.confirm_fact(
        target["ip_id"], [existing["candidate_id"]], "目标 IP 原有且必须保留的事实",
        category="identity", scope="global",
    )
    same = service.create_fact_candidate(
        target["ip_id"], source_fact["statement"], source_type="manual",
        confidence=1.0, category="experience", scope="global",
    )
    same_fact = service.confirm_fact(
        target["ip_id"], [same["candidate_id"]], source_fact["statement"],
        category="experience", scope="global",
    )

    preview = transfer.preview_import(package, target_ip_id=target["ip_id"])
    result = transfer.apply_import(
        preview["preview_id"], mode="merge", target_ip_id=target["ip_id"],
        conflict_resolutions={source_fact["fact_id"]: "keep_existing"},
    )
    current = service.get_current_profile_version(target["ip_id"])

    assert result["ip_id"] == target["ip_id"]
    assert existing_fact["fact_id"] in current["fact_ids"]
    assert same_fact["fact_id"] in current["fact_ids"]


def test_merge_skip_removes_fact_from_imported_versions_and_snapshots(
    transfer_fixture,
) -> None:
    transfer, package, _, _, source_fact, _, source_snapshot = transfer_fixture
    store = IPMemoryStore(transfer.db)
    service = IPMemoryService(store, snapshot_dir=transfer.snapshot_dir)
    target = store.create_ip("跳过冲突目标 IP")
    store.create_content_lane(target["ip_id"], "目标内容线", "目标受众", "mixed")
    same = service.create_fact_candidate(
        target["ip_id"], source_fact["statement"], source_type="manual",
        confidence=1.0, category="experience", scope="global",
    )
    service.confirm_fact(
        target["ip_id"], [same["candidate_id"]], source_fact["statement"],
        category="experience", scope="global",
    )

    preview = transfer.preview_import(package, target_ip_id=target["ip_id"])
    result = transfer.apply_import(
        preview["preview_id"], mode="merge", target_ip_id=target["ip_id"],
        conflict_resolutions={source_fact["fact_id"]: "skip"},
    )
    skipped_target_id = result["id_map"][source_fact["fact_id"]]
    imported_snapshot_id = result["id_map"][source_snapshot["profile_snapshot_id"]]

    with transfer.db.transaction() as connection:
        versions = connection.execute(
            "SELECT fact_ids FROM profile_versions WHERE ip_id=?", (target["ip_id"],)
        ).fetchall()
        snapshots = connection.execute(
            "SELECT fact_ids FROM task_profile_snapshots WHERE ip_id=?", (target["ip_id"],)
        ).fetchall()
    assert all(skipped_target_id not in row["fact_ids"] for row in versions)
    assert all(skipped_target_id not in row["fact_ids"] for row in snapshots)
    imported_snapshot = service.load_snapshot(imported_snapshot_id)
    assert skipped_target_id not in imported_snapshot["fact_ids"]


def test_changed_local_asset_hash_blocks_asset_and_authorization(transfer_fixture) -> None:
    transfer, package, profile, *_ = transfer_fixture
    local_asset = package.parent / "owned-avatar.mp4"
    local_asset.write_bytes(b"original-owner-video")
    expected_sha = hashlib.sha256(local_asset.read_bytes()).hexdigest()
    store = IPMemoryStore(transfer.db)
    asset = store.register_asset(profile["ip_id"], {
        "asset_type": "video", "local_path": str(local_asset),
        "file_sha256": expected_sha, "status": "available",
    })
    auth = store.authorize_asset(profile["ip_id"], asset["asset_id"], {
        "owner_identity": "本人", "authorized_subject": "本人形象",
        "allowed_accounts": [], "allowed_platforms": [], "allowed_purposes": ["video"],
        "status": "valid", "revocable": True,
    })
    package_with_asset = transfer.export_ip(profile["ip_id"], package.parent / "export-with-asset")
    local_asset.write_bytes(b"different-file-at-the-same-path")

    preview = transfer.preview_import(package_with_asset)

    assert asset["asset_id"] in preview["missing_assets"]
    assert auth["authorization_id"] in preview["unusable_authorizations"]
    result = transfer.apply_import(preview["preview_id"], mode="new_ip")
    with transfer.db.transaction() as connection:
        imported_asset = connection.execute(
            "SELECT status FROM assets WHERE asset_id=?",
            (result["id_map"][asset["asset_id"]],),
        ).fetchone()
        imported_auth = connection.execute(
            "SELECT status FROM asset_authorizations WHERE authorization_id=?",
            (result["id_map"][auth["authorization_id"]],),
        ).fetchone()
    assert imported_asset["status"] == "missing_file"
    assert imported_auth["status"] != "valid"


def test_import_preserves_personal_blocked_and_excluded_snapshot_semantics(
    transfer_fixture,
) -> None:
    transfer, package, profile, lane, *_ = transfer_fixture
    service = IPMemoryService(IPMemoryStore(transfer.db), snapshot_dir=transfer.snapshot_dir)
    personal_candidate = service.create_fact_candidate(
        profile["ip_id"], "本人可在本任务使用的个人经历", source_type="manual",
        confidence=1.0, category="experience", scope="global",
    )
    personal = service.confirm_fact(
        profile["ip_id"], [personal_candidate["candidate_id"]],
        "本人可在本任务使用的个人经历", category="experience", scope="global",
        sensitivity="personal",
    )
    sensitive_candidate = service.create_fact_candidate(
        profile["ip_id"], "只能用于阻断的敏感信息", source_type="manual",
        confidence=1.0, category="boundary", scope="global",
    )
    sensitive = service.confirm_fact(
        profile["ip_id"], [sensitive_candidate["candidate_id"]],
        "只能用于阻断的敏感信息", category="boundary", scope="global",
        sensitivity="sensitive",
    )
    service.create_profile_version(profile["ip_id"], "增加敏感性边界")
    source_snapshot = service.freeze_task_snapshot(
        "job-sensitive-export", profile["ip_id"], lane["content_lane_id"],
        personal_fact_ids=[personal["fact_id"]],
    )
    semantic_package = transfer.export_ip(
        profile["ip_id"], package.parent / "export-with-sensitive-snapshot"
    )

    preview = transfer.preview_import(semantic_package)
    result = transfer.apply_import(preview["preview_id"], mode="new_ip")
    imported = IPMemoryService(
        IPMemoryStore(transfer.db), snapshot_dir=transfer.snapshot_dir
    ).load_snapshot(result["id_map"][source_snapshot["profile_snapshot_id"]])

    assert result["id_map"][personal["fact_id"]] in imported["personal_fact_ids"]
    assert result["id_map"][personal["fact_id"]] in imported["prompt_fact_ids"]
    assert result["id_map"][sensitive["fact_id"]] in imported["blocked_fact_ids"]
    assert result["id_map"][sensitive["fact_id"]] in imported["excluded_fact_ids"]


def test_second_snapshot_write_failure_removes_first_file_and_rolls_back(
    transfer_fixture, monkeypatch
) -> None:
    transfer, package, profile, lane, *_ = transfer_fixture
    service = IPMemoryService(IPMemoryStore(transfer.db), snapshot_dir=transfer.snapshot_dir)
    service.freeze_task_snapshot("job-export-second", profile["ip_id"], lane["content_lane_id"])
    two_snapshot_package = transfer.export_ip(
        profile["ip_id"], package.parent / "export-two-snapshots"
    )
    preview = transfer.preview_import(two_snapshot_package)
    imported_ip_id = preview["id_map"][profile["ip_id"]]
    before_count = _ip_count(transfer.db)
    original_write = transfer._write_snapshot_file
    calls = 0

    def fail_second(path, body):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("simulated second snapshot failure")
        return original_write(path, body)

    monkeypatch.setattr(transfer, "_write_snapshot_file", fail_second)
    with pytest.raises(OSError, match="second snapshot failure"):
        transfer.apply_import(preview["preview_id"], mode="new_ip")

    assert _ip_count(transfer.db) == before_count
    imported_dir = transfer.snapshot_dir / imported_ip_id
    assert not imported_dir.exists() or not list(imported_dir.glob("*.json"))


def test_manifest_requires_exact_fixed_file_set(transfer_fixture) -> None:
    transfer, package, *_ = transfer_fixture
    manifest_path = package / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["files"].pop("snapshot_index.json")
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(TransferValidationError, match="files are incomplete"):
        transfer.preview_import(package)


def test_import_apply_cannot_change_previewed_merge_target(transfer_fixture) -> None:
    transfer, package, *_ = transfer_fixture
    store = IPMemoryStore(transfer.db)
    target_a = store.create_ip("目标 A")
    target_b = store.create_ip("目标 B")
    preview = transfer.preview_import(package, target_ip_id=target_a["ip_id"])

    with pytest.raises(TransferValidationError, match="previewed merge target"):
        transfer.apply_import(
            preview["preview_id"], mode="merge", target_ip_id=target_b["ip_id"],
            conflict_resolutions={},
        )


def test_preview_id_map_covers_secondary_internal_references(transfer_fixture) -> None:
    transfer, package, *_ = transfer_fixture
    entities_path = package / "entities.json"
    document = json.loads(entities_path.read_text(encoding="utf-8"))
    document["entities"]["fact_candidates"][0]["conflict_group_id"] = "conflict-group-source"
    document["entities"]["audit_events"][0]["entity_id"] = "external-entity-source"
    document["entities"]["confirmed_preferences"].append({
        "preference_id": "preference-source", "ip_id": document["entities"]["ip_profiles"][0]["ip_id"],
        "content_lane_id": None, "platform": None, "type": "positive",
        "rule": "测试规则", "scope": "ip", "source_refs": ["source-task-reference"],
        "confirmed_at": "2026-08-12T00:00:00+00:00",
        "created_at": "2026-08-12T00:00:00+00:00", "updated_at": "2026-08-12T00:00:00+00:00",
    })
    _rewrite_manifest_file(package, "entities.json", document)

    preview = transfer.preview_import(package)

    for source_id in (
        "conflict-group-source", "external-entity-source", "source-task-reference"
    ):
        assert source_id in preview["id_map"]


def test_export_redacts_credentials_hidden_in_string_values(transfer_fixture) -> None:
    transfer, package, profile, *_ = transfer_fixture
    service = IPMemoryService(IPMemoryStore(transfer.db), snapshot_dir=transfer.snapshot_dir)
    service.create_fact_candidate(
        profile["ip_id"], "只验证导出脱敏", source_type="document", confidence=0.5,
        source_ref="https://example.test/doc?access_token=top-secret-token&ok=1",
        category="boundary", scope="global",
    )
    with transfer.db.transaction() as connection:
        connection.execute(
            """INSERT INTO audit_events
               (event_id, ip_id, event_type, entity_type, payload, created_at)
               VALUES ('event-secret-test', ?, 'test', 'test', ?, '2026-08-12T00:00:00+00:00')""",
            (profile["ip_id"], json.dumps({"note": "Authorization: Bearer hidden.jwt.token"})),
        )
    redacted_package = transfer.export_ip(
        profile["ip_id"], package.parent / "export-redacted"
    )
    combined = "".join(
        path.read_text(encoding="utf-8") for path in redacted_package.glob("*.json")
    )

    assert "top-secret-token" not in combined
    assert "hidden.jwt.token" not in combined
    assert "[REDACTED]" in combined


def test_preview_marks_same_slot_different_fact_as_potential_conflict(
    transfer_fixture,
) -> None:
    transfer, package, _, _, source_fact, *_ = transfer_fixture
    store = IPMemoryStore(transfer.db)
    service = IPMemoryService(store, snapshot_dir=transfer.snapshot_dir)
    target = store.create_ip("潜在冲突目标")
    candidate = service.create_fact_candidate(
        target["ip_id"], "与导入经历不同的另一条说法", source_type="manual",
        confidence=1.0, category=source_fact["category"], scope="global",
    )
    service.confirm_fact(
        target["ip_id"], [candidate["candidate_id"]], "与导入经历不同的另一条说法",
        category=source_fact["category"], scope="global",
    )

    preview = transfer.preview_import(package, target_ip_id=target["ip_id"])
    conflict = next(
        item for item in preview["conflicts"]
        if item.get("source_fact_id") == source_fact["fact_id"]
    )

    assert conflict["conflict_kind"] == "potential_contradiction"
    assert conflict["target_statements"]


def _ip_count(database: IPMemoryDatabase) -> int:
    with database.transaction() as connection:
        return int(connection.execute("SELECT COUNT(*) FROM ip_profiles").fetchone()[0])


def _rewrite_manifest_file(package: Path, name: str, payload: dict) -> None:
    encoded = (json.dumps(
        payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    ) + "\n").encode("utf-8")
    (package / name).write_bytes(encoded)
    manifest_path = package / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["files"][name] = {
        "sha256": hashlib.sha256(encoded).hexdigest(), "size": len(encoded)
    }
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, separators=(",", ":"), sort_keys=True) + "\n",
        encoding="utf-8",
    )
