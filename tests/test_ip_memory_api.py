from __future__ import annotations

import io
from pathlib import Path
import zipfile

import pytest
from fastapi.testclient import TestClient

from app.ip_memory_db import IPMemoryDatabase
from app.ip_memory_service import IPMemoryService
from app.ip_memory_store import IPMemoryStore
from app.ip_memory_transfer import IPMemoryTransfer
from app.main import app


@pytest.fixture
def service(tmp_path: Path) -> IPMemoryService:
    database = IPMemoryDatabase(tmp_path / "ip-memory.sqlite3")
    database.migrate()
    return IPMemoryService(IPMemoryStore(database))


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, service: IPMemoryService, tmp_path: Path) -> TestClient:
    monkeypatch.setattr("app.main.get_ip_memory_service", lambda: service)
    transfer = IPMemoryTransfer(
        service.store._database,
        snapshot_dir=service.snapshot_dir,
        work_dir=tmp_path / "transfer",
    )
    monkeypatch.setattr("app.main.get_ip_memory_transfer", lambda: transfer)
    return TestClient(app)


def _create_ip_and_lane(client: TestClient) -> tuple[str, str]:
    ip_response = client.post("/api/ip-memory/ips", json={"display_name": "IP A"})
    assert ip_response.status_code == 200
    ip_id = ip_response.json()["ip_id"]
    lane_response = client.post(
        f"/api/ip-memory/ips/{ip_id}/lanes",
        json={"name": "Education", "audience": "Parents", "objective": "traffic"},
    )
    assert lane_response.status_code == 200
    return ip_id, lane_response.json()["content_lane_id"]


def test_confirm_fact_requires_explicit_candidate_ids(client: TestClient) -> None:
    response = client.post(
        "/api/ip-memory/ips/ip-a/facts/confirm",
        json={"statement": "未经来源的事实"},
    )

    assert response.status_code == 422


def test_snapshot_request_rejects_version_and_snapshot_together(client: TestClient) -> None:
    response = client.post(
        "/api/ip-memory/snapshots",
        json={
            "job_id": "job-a",
            "ip_id": "ip-a",
            "content_lane_id": "lane-a",
            "requested_profile_version": "current",
            "profile_snapshot_id": "snapshot-old",
        },
    )

    assert response.status_code == 422


def test_routes_expose_scoped_memory_governance_contracts(client: TestClient) -> None:
    routes = {
        (route.path, method)
        for route in app.routes
        for method in getattr(route, "methods", set())
    }

    expected = {
        ("/api/ip-memory/ips", "POST"),
        ("/api/ip-memory/ips/{ip_id}", "GET"),
        ("/api/ip-memory/ips/{ip_id}/first-six", "POST"),
        ("/api/ip-memory/ips/{ip_id}/first-six", "GET"),
        ("/api/ip-memory/ips/{ip_id}/candidates", "POST"),
        ("/api/ip-memory/ips/{ip_id}/candidates", "GET"),
        ("/api/ip-memory/ips/{ip_id}/candidates/{candidate_id}/conflicts", "GET"),
        ("/api/ip-memory/ips/{ip_id}/facts/confirm", "POST"),
        ("/api/ip-memory/ips/{ip_id}/facts", "GET"),
        ("/api/ip-memory/ips/{ip_id}/facts/{fact_id}", "GET"),
        ("/api/ip-memory/ips/{ip_id}/facts/{fact_id}/retire", "POST"),
        ("/api/ip-memory/ips/{ip_id}/lanes", "POST"),
        ("/api/ip-memory/ips/{ip_id}/assets", "POST"),
        ("/api/ip-memory/ips/{ip_id}/authorizations", "POST"),
        ("/api/ip-memory/ips/{ip_id}/authorizations/{authorization_id}/revoke", "POST"),
        ("/api/ip-memory/ips/{ip_id}/versions", "POST"),
        ("/api/ip-memory/ips/{ip_id}/versions/{version_id}/restore", "POST"),
        ("/api/ip-memory/snapshots", "POST"),
        ("/api/ip-memory/snapshots/{profile_snapshot_id}", "GET"),
        ("/api/ip-memory/bootstrap/preview", "POST"),
        ("/api/ip-memory/bootstrap/{preview_id}/apply", "POST"),
        ("/api/ip-memory/ips/{ip_id}/export", "POST"),
        ("/api/ip-memory/import/preview", "POST"),
        ("/api/ip-memory/import/{preview_id}/apply", "POST"),
        ("/api/ip-memory/ips/{ip_id}/backups", "GET"),
        ("/api/ip-memory/ips/{ip_id}/learning/records", "GET"),
    }

    assert expected <= routes
    assert ("/api/ip-memory/ips/{ip_id}/learning/edit-patterns", "POST") not in routes


def test_memory_read_apis_restore_first_six_candidates_and_fact_sources(
    client: TestClient,
) -> None:
    ip_id, lane_id = _create_ip_and_lane(client)
    saved = client.post(
        f"/api/ip-memory/ips/{ip_id}/first-six",
        json={
            "content_lane_id": lane_id,
            "answers": {"1": "真实AI实践", "2": "带孩子学AI的家庭"},
        },
    )
    assert saved.status_code == 200
    manual = client.post(
        f"/api/ip-memory/ips/{ip_id}/candidates",
        json={
            "statement": "待确认资料",
            "source_type": "manual",
            "confidence": 1.0,
            "category": "identity",
            "scope": "global",
        },
    ).json()
    confirmed = client.post(
        f"/api/ip-memory/ips/{ip_id}/facts/confirm",
        json={
            "candidate_ids": [saved.json()["candidates"][0]["candidate_id"]],
            "statement": "真实AI实践",
            "category": "identity",
            "scope": "global",
        },
    )
    assert confirmed.status_code == 200

    first_six = client.get(
        f"/api/ip-memory/ips/{ip_id}/first-six",
        params={"content_lane_id": lane_id},
    )
    candidates = client.get(
        f"/api/ip-memory/ips/{ip_id}/candidates",
        params={"content_lane_id": lane_id, "status": "pending"},
    )
    facts = client.get(
        f"/api/ip-memory/ips/{ip_id}/facts",
        params={"content_lane_id": lane_id},
    )

    assert first_six.status_code == candidates.status_code == facts.status_code == 200
    assert first_six.json()["answers"]["2"] == "带孩子学AI的家庭"
    listed_candidate_ids = {
        item["candidate_id"] for item in candidates.json()["candidates"]
    }
    assert manual["candidate_id"] in listed_candidate_ids
    assert saved.json()["candidates"][1]["candidate_id"] in listed_candidate_ids
    assert facts.json()["facts"][0]["sources"][0]["candidate_id"] == saved.json()[
        "candidates"
    ][0]["candidate_id"]


def test_memory_learning_and_backup_read_apis_return_scoped_records(client: TestClient) -> None:
    ip_id, lane_id = _create_ip_and_lane(client)

    backup = client.get(f"/api/ip-memory/ips/{ip_id}/backups")
    records = client.get(
        f"/api/ip-memory/ips/{ip_id}/learning/records",
        params={"content_lane_id": lane_id, "platform": "douyin"},
    )

    assert backup.status_code == records.status_code == 200
    assert backup.json()["journal_mode"] == "wal"
    assert backup.json()["daily_retention"] == 7
    assert records.json()["ip_id"] == ip_id
    assert records.json()["content_lane_id"] == lane_id
    assert records.json()["platform"] == "douyin"
    assert set(records.json()) >= {
        "preference_candidates",
        "confirmed_preferences",
        "performance_memories",
    }


def test_transfer_api_requires_preview_before_apply_and_returns_downloadable_zip(
    client: TestClient,
) -> None:
    ip_id, _ = _create_ip_and_lane(client)
    exported = client.post(f"/api/ip-memory/ips/{ip_id}/export")
    assert exported.status_code == 200
    assert exported.headers["content-type"] == "application/zip"
    assert exported.content.startswith(b"PK")

    preview = client.post(
        "/api/ip-memory/import/preview",
        files={"package": ("ip-memory.zip", exported.content, "application/zip")},
    )
    assert preview.status_code == 200
    assert preview.json()["hashes_valid"] is True
    assert preview.json()["source_ip_id"] == ip_id

    missing = client.post(
        "/api/ip-memory/import/not-a-preview/apply", json={"mode": "new_ip"}
    )
    assert missing.status_code == 422
    assert missing.json()["detail"]["code"] == "ip_memory_transfer_invalid"

    applied = client.post(
        f"/api/ip-memory/import/{preview.json()['preview_id']}/apply",
        json={"mode": "new_ip"},
    )
    assert applied.status_code == 200
    assert applied.json()["ip_id"] != ip_id


def test_transfer_preview_rejects_archive_with_too_many_members(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.main.IP_MEMORY_IMPORT_MAX_MEMBERS", 1)
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        bundle.writestr("manifest.json", "{}")
        bundle.writestr("entities.json", "{}")

    response = client.post(
        "/api/ip-memory/import/preview",
        files={"package": ("oversized.zip", payload.getvalue(), "application/zip")},
    )

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "ip_memory_transfer_invalid"
    assert "too many files" in response.json()["detail"]["message"]


def test_api_creates_candidates_facts_and_snapshots_through_the_service(
    client: TestClient,
) -> None:
    ip_id, lane_id = _create_ip_and_lane(client)
    first_six = client.post(
        f"/api/ip-memory/ips/{ip_id}/first-six",
        json={"content_lane_id": lane_id, "answers": {"1": "教育创业者"}},
    )
    assert first_six.status_code == 200

    candidate = client.post(
        f"/api/ip-memory/ips/{ip_id}/candidates",
        json={
            "statement": "本人有真实课程交付经验",
            "source_type": "manual",
            "confidence": 1.0,
            "category": "experience",
            "scope": "global",
        },
    )
    assert candidate.status_code == 200
    candidate_id = candidate.json()["candidate_id"]

    fact = client.post(
        f"/api/ip-memory/ips/{ip_id}/facts/confirm",
        json={
            "candidate_ids": [candidate_id],
            "statement": "本人有真实课程交付经验",
            "category": "experience",
            "scope": "global",
        },
    )
    assert fact.status_code == 200
    assert fact.json()["sources"][0]["candidate_id"] == candidate_id

    snapshot = client.post(
        "/api/ip-memory/snapshots",
        json={"job_id": "job-a", "ip_id": ip_id, "content_lane_id": lane_id},
    )
    assert snapshot.status_code == 200
    assert snapshot.json()["ip_id"] == ip_id


def test_domain_validation_errors_have_stable_codes(client: TestClient) -> None:
    ip_id, lane_id = _create_ip_and_lane(client)
    candidate = client.post(
        f"/api/ip-memory/ips/{ip_id}/candidates",
        json={
            "statement": "内容线事实",
            "source_type": "manual",
            "confidence": 1.0,
            "content_lane_id": lane_id,
            "category": "identity",
            "scope": "content_lane",
        },
    )
    assert candidate.status_code == 200

    response = client.post(
        f"/api/ip-memory/ips/{ip_id}/facts/confirm",
        json={
            "candidate_ids": [candidate.json()["candidate_id"]],
            "statement": "内容线事实",
            "category": "identity",
            "scope": "global",
        },
    )

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "ip_scope_mismatch"


def test_missing_snapshot_file_maps_to_a_stable_stale_code(
    client: TestClient, service: IPMemoryService
) -> None:
    ip_id, lane_id = _create_ip_and_lane(client)
    frozen = client.post(
        "/api/ip-memory/snapshots",
        json={"job_id": "job-a", "ip_id": ip_id, "content_lane_id": lane_id},
    )
    assert frozen.status_code == 200
    snapshot_id = frozen.json()["profile_snapshot_id"]
    (service.snapshot_dir / ip_id / (snapshot_id + ".json")).unlink()

    response = client.get("/api/ip-memory/snapshots/" + snapshot_id)

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "profile_snapshot_stale"


def test_bootstrap_preview_and_apply_only_create_pending_candidates(
    client: TestClient,
) -> None:
    preview = client.post(
        "/api/ip-memory/bootstrap/preview",
        json={"workspace": {"account": {"account_name": "Legacy IP"}}},
    )
    assert preview.status_code == 200

    applied = client.post(
        f"/api/ip-memory/bootstrap/{preview.json()['preview_id']}/apply"
    )

    assert applied.status_code == 200
    assert applied.json()["candidate_count"] > 0
    assert applied.json()["confirmed_fact_count"] == 0
