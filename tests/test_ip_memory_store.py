from __future__ import annotations

from datetime import datetime, timezone
import inspect
from pathlib import Path

import pytest

from app.ip_memory_db import IPMemoryDatabase
from app.ip_memory_store import IPMemoryStore


@pytest.fixture
def store(tmp_path: Path) -> IPMemoryStore:
    db = IPMemoryDatabase(tmp_path / "ip-memory.sqlite3")
    assert db.migrate() == 2
    with db.connect() as conn:
        conn.executemany(
            """
            INSERT INTO ip_profiles
                (ip_id, display_name, created_at, updated_at)
            VALUES (?, ?, '2026-08-02T00:00:00+00:00',
                    '2026-08-02T00:00:00+00:00')
            """,
            [("ip-a", "IP A"), ("ip-b", "IP B")],
        )
    return IPMemoryStore(db)


def test_same_filename_in_two_ips_produces_distinct_assets(
    store: IPMemoryStore,
) -> None:
    first = store.register_asset(
        "ip-a", {"local_path": "/tmp/person.mp4", "file_sha256": "a" * 64}
    )
    second = store.register_asset(
        "ip-b", {"local_path": "/tmp/person.mp4", "file_sha256": "a" * 64}
    )

    assert first["asset_id"] != second["asset_id"]
    assert store.get_asset("ip-a", second["asset_id"]) is None
    assert store.get_asset("ip-b", first["asset_id"]) is None


def test_revoked_authorization_is_not_returned_as_usable(
    store: IPMemoryStore,
) -> None:
    asset = store.register_asset("ip-a", {"asset_type": "video"})
    authorization = store.authorize_asset(
        "ip-a",
        asset["asset_id"],
        {
            "owner_identity": "owner",
            "authorized_subject": "subject",
            "allowed_accounts": ["account-a"],
            "allowed_platforms": ["douyin"],
            "allowed_purposes": ["organic"],
        },
    )

    assert store.list_usable_authorizations(
        "ip-a",
        asset["asset_id"],
        account_id="account-a",
        platform="douyin",
        purpose="organic",
    )
    store.revoke_authorization("ip-a", authorization["authorization_id"])

    assert store.list_usable_authorizations("ip-a", asset["asset_id"]) == []


def test_create_ip_returns_an_isolated_profile(store: IPMemoryStore) -> None:
    created = store.create_ip("New IP")

    assert created["display_name"] == "New IP"
    assert created["status"] == "active"
    assert store.get_ip(created["ip_id"]) == created


def test_content_lane_requires_existing_ip_and_is_scoped(
    store: IPMemoryStore,
) -> None:
    lane = store.create_content_lane("ip-a", "Education", "Parents", "traffic")

    assert store.get_content_lane("ip-a", lane["content_lane_id"]) == lane
    assert store.get_content_lane("ip-b", lane["content_lane_id"]) is None
    with pytest.raises(LookupError):
        store.create_content_lane("missing", "Name", "Audience", "traffic")


def test_asset_can_be_listed_only_through_an_explicit_ip(
    store: IPMemoryStore,
) -> None:
    first = store.register_asset("ip-a", {"asset_type": "image"})
    second = store.register_asset("ip-b", {"asset_type": "image"})

    assert [asset["asset_id"] for asset in store.list_assets("ip-a")] == [
        first["asset_id"]
    ]
    assert [asset["asset_id"] for asset in store.list_assets("ip-b")] == [
        second["asset_id"]
    ]


def test_authorization_cannot_reference_an_asset_from_another_ip(
    store: IPMemoryStore,
) -> None:
    asset = store.register_asset("ip-a", {"asset_type": "video"})

    with pytest.raises(LookupError):
        store.authorize_asset(
            "ip-b",
            asset["asset_id"],
            {
                "owner_identity": "owner",
                "authorized_subject": "subject",
                "allowed_accounts": [],
                "allowed_platforms": [],
                "allowed_purposes": [],
            },
        )


def test_usable_authorization_requires_available_asset_and_matching_scope(
    store: IPMemoryStore,
) -> None:
    asset = store.register_asset("ip-a", {"asset_type": "video"})
    store.authorize_asset(
        "ip-a",
        asset["asset_id"],
        {
            "owner_identity": "owner",
            "authorized_subject": "subject",
            "allowed_accounts": ["account-a"],
            "allowed_platforms": ["douyin"],
            "allowed_purposes": ["organic"],
            "valid_until": "2026-08-03T00:00:00+00:00",
        },
    )

    assert store.list_usable_authorizations(
        "ip-a",
        asset["asset_id"],
        account_id="account-a",
        platform="douyin",
        purpose="organic",
        now=datetime(2026, 8, 2, tzinfo=timezone.utc),
    )
    assert (
        store.list_usable_authorizations(
            "ip-a",
            asset["asset_id"],
            account_id="account-b",
            platform="douyin",
            purpose="organic",
        )
        == []
    )

    with store._database.connect() as conn:
        conn.execute(
            "UPDATE assets SET status = 'missing_file' WHERE ip_id=? AND asset_id=?",
            ("ip-a", asset["asset_id"]),
        )
    assert store.list_usable_authorizations("ip-a", asset["asset_id"]) == []


@pytest.mark.parametrize(
    ("restricted_field", "record", "context"),
    [
        (
            "platform",
            {"allowed_platforms": ["douyin"]},
            {"account_id": "account-a", "purpose": "organic"},
        ),
        (
            "account",
            {"allowed_accounts": ["account-a"]},
            {"platform": "douyin", "purpose": "organic"},
        ),
        (
            "purpose",
            {"allowed_purposes": ["organic"]},
            {"platform": "douyin", "account_id": "account-a"},
        ),
    ],
)
def test_omitted_restricted_execution_context_is_not_usable(
    store: IPMemoryStore,
    restricted_field: str,
    record: dict[str, object],
    context: dict[str, str],
) -> None:
    asset = store.register_asset("ip-a", {"asset_type": "video"})
    authorization_record = {
        "owner_identity": "owner",
        "authorized_subject": "subject",
        "allowed_accounts": [],
        "allowed_platforms": [],
        "allowed_purposes": [],
        **record,
    }
    store.authorize_asset("ip-a", asset["asset_id"], authorization_record)

    assert (
        store.list_usable_authorizations(
            "ip-a", asset["asset_id"], **context
        )
        == []
    ), restricted_field


def test_omitted_restricted_content_lane_is_not_usable(store: IPMemoryStore) -> None:
    lane = store.create_content_lane("ip-a", "Education", "Parents", "traffic")
    asset = store.register_asset(
        "ip-a", {"asset_type": "video", "content_lane_id": lane["content_lane_id"]}
    )
    store.authorize_asset(
        "ip-a",
        asset["asset_id"],
        {
            "content_lane_id": lane["content_lane_id"],
            "owner_identity": "owner",
            "authorized_subject": "subject",
            "allowed_accounts": [],
            "allowed_platforms": [],
            "allowed_purposes": [],
        },
    )

    assert store.list_usable_authorizations("ip-a", asset["asset_id"]) == []


@pytest.mark.parametrize("revocable", [0, 1, 0.0, 1.0, "0", "1"])
def test_authorization_rejects_non_boolean_revocable_values(
    store: IPMemoryStore, revocable: object
) -> None:
    asset = store.register_asset("ip-a", {"asset_type": "video"})

    with pytest.raises(ValueError, match="revocable must be a boolean"):
        store.authorize_asset(
            "ip-a",
            asset["asset_id"],
            {
                "owner_identity": "owner",
                "authorized_subject": "subject",
                "allowed_accounts": [],
                "allowed_platforms": [],
                "allowed_purposes": [],
                "revocable": revocable,
            },
        )


def test_non_revocable_authorization_cannot_be_revoked(store: IPMemoryStore) -> None:
    asset = store.register_asset("ip-a", {"asset_type": "video"})
    authorization = store.authorize_asset(
        "ip-a",
        asset["asset_id"],
        {
            "owner_identity": "owner",
            "authorized_subject": "subject",
            "allowed_accounts": [],
            "allowed_platforms": [],
            "allowed_purposes": [],
            "revocable": False,
        },
    )

    with pytest.raises(ValueError, match="authorization is not revocable"):
        store.revoke_authorization("ip-a", authorization["authorization_id"])


def test_malformed_authorization_expiry_is_not_usable(store: IPMemoryStore) -> None:
    asset = store.register_asset("ip-a", {"asset_type": "video"})
    store.authorize_asset(
        "ip-a",
        asset["asset_id"],
        {
            "owner_identity": "owner",
            "authorized_subject": "subject",
            "allowed_accounts": [],
            "allowed_platforms": [],
            "allowed_purposes": [],
            "valid_until": "not-a-timestamp",
        },
    )

    assert store.list_usable_authorizations("ip-a", asset["asset_id"]) == []


def test_public_repository_reads_require_ip_id() -> None:
    public_reads = [
        name
        for name, member in inspect.getmembers(IPMemoryStore, inspect.isfunction)
        if not name.startswith("_") and name.startswith(("get_", "list_"))
    ]

    assert public_reads
    for name in public_reads:
        parameters = list(inspect.signature(getattr(IPMemoryStore, name)).parameters)
        assert parameters[1] == "ip_id", name
