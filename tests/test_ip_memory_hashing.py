from __future__ import annotations

from typing import Any

import pytest


def test_canonical_json_sorts_object_keys_without_reordering_regular_lists() -> None:
    from app.ip_memory_hashing import canonical_json

    value: dict[str, Any] = {
        "profile": {"name": "本地创作者", "active": True},
        "ordered": ["b", "a"],
        "schema_version": 1,
    }

    assert canonical_json(value, unordered_keys=frozenset()) == (
        '{"ordered":["b","a"],"profile":{"active":true,"name":"本地创作者"},'
        '"schema_version":1}'
    )


def test_canonical_json_sorts_values_for_named_unordered_id_lists() -> None:
    from app.ip_memory_hashing import canonical_json

    left = {"fact_ids": ["b", "a"], "nested": {"fact_ids": ["d", "c"]}}
    right = {"nested": {"fact_ids": ["c", "d"]}, "fact_ids": ["a", "b"]}

    assert canonical_json(left, unordered_keys=frozenset({"fact_ids"})) == (
        canonical_json(right, unordered_keys=frozenset({"fact_ids"}))
    )


def test_profile_hash_is_stable_for_reordered_objects_and_set_like_ids() -> None:
    from app.ip_memory_hashing import profile_snapshot_sha256

    left = {"schema_version": 1, "fact_ids": ["b", "a"], "profile": {"name": "本地创作者"}}
    right = {"profile": {"name": "本地创作者"}, "fact_ids": ["a", "b"], "schema_version": 1}

    assert profile_snapshot_sha256(left) == profile_snapshot_sha256(right)


def test_canonical_json_rejects_non_json_values() -> None:
    from app.ip_memory_hashing import canonical_json

    with pytest.raises((TypeError, ValueError)):
        canonical_json({"value": float("nan")}, unordered_keys=frozenset())
