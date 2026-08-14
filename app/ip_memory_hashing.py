from __future__ import annotations

import hashlib
import json
from typing import Any


UNORDERED_ID_KEYS = frozenset(
    {
        "fact_ids",
        "preference_ids",
        "authorization_ids",
        "performance_memory_ids",
    }
)


def _canonicalize(value: object, *, unordered_keys: frozenset[str], key: str | None = None) -> object:
    if isinstance(value, dict):
        return {
            child_key: _canonicalize(child_value, unordered_keys=unordered_keys, key=child_key)
            for child_key, child_value in value.items()
        }
    if isinstance(value, (list, tuple)):
        values = [
            _canonicalize(item, unordered_keys=unordered_keys)
            for item in value
        ]
        if key in unordered_keys:
            values.sort(key=lambda item: json.dumps(
                item,
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
                allow_nan=False,
            ))
        return values
    return value


def canonical_json(value: object, *, unordered_keys: frozenset[str]) -> str:
    canonical = _canonicalize(value, unordered_keys=unordered_keys)
    return json.dumps(
        canonical,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
        allow_nan=False,
    )


def profile_snapshot_sha256(snapshot: dict[str, Any]) -> str:
    body = canonical_json(snapshot, unordered_keys=UNORDERED_ID_KEYS)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()
