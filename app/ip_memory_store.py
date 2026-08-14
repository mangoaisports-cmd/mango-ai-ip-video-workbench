from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any, Iterable, Mapping
from uuid import uuid4

from app.ip_memory_db import IPMemoryDatabase


_ASSET_TYPES = {"image", "audio", "video", "document", "provider"}
_ASSET_STATUSES = {"available", "missing_file", "provider_unavailable", "deleted"}
_AUTH_STATUSES = {"valid", "expiring", "revoked", "deleted"}
_OBJECTIVES = {"traffic", "persona", "conversion", "mixed"}


class IPMemoryStore:
    def __init__(self, database: IPMemoryDatabase) -> None:
        self._database = database

    def create_ip(self, display_name: str) -> dict[str, Any]:
        display_name = _required_text(display_name, "display_name")
        ip_id = _new_id("ip")
        now = _utc_now()
        with self._database.transaction() as conn:
            conn.execute(
                """
                INSERT INTO ip_profiles
                    (ip_id, display_name, created_at, updated_at)
                VALUES (?, ?, ?, ?)
                """,
                (ip_id, display_name, now, now),
            )
            return _row_dict(_one(conn, "SELECT * FROM ip_profiles WHERE ip_id=?", (ip_id,)))

    def get_ip(self, ip_id: str) -> dict[str, Any] | None:
        with self._database.transaction() as conn:
            return _row_dict_or_none(
                _one(conn, "SELECT * FROM ip_profiles WHERE ip_id=?", (ip_id,))
            )

    def create_content_lane(
        self, ip_id: str, name: str, audience: str, objective: str
    ) -> dict[str, Any]:
        name = _required_text(name, "name")
        audience = _required_text(audience, "audience")
        if objective not in _OBJECTIVES:
            raise ValueError(f"unsupported content lane objective: {objective}")

        content_lane_id = _new_id("lane")
        now = _utc_now()
        with self._database.transaction() as conn:
            _require_ip(conn, ip_id)
            conn.execute(
                """
                INSERT INTO content_lanes
                    (content_lane_id, ip_id, name, audience, objective,
                     created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (content_lane_id, ip_id, name, audience, objective, now, now),
            )
            return _row_dict(
                _one(
                    conn,
                    """
                    SELECT * FROM content_lanes
                    WHERE ip_id=? AND content_lane_id=?
                    """,
                    (ip_id, content_lane_id),
                )
            )

    def get_content_lane(
        self, ip_id: str, content_lane_id: str
    ) -> dict[str, Any] | None:
        with self._database.transaction() as conn:
            return _row_dict_or_none(
                _one(
                    conn,
                    """
                    SELECT * FROM content_lanes
                    WHERE ip_id=? AND content_lane_id=?
                    """,
                    (ip_id, content_lane_id),
                )
            )

    def list_content_lanes(self, ip_id: str) -> list[dict[str, Any]]:
        with self._database.transaction() as conn:
            rows = conn.execute(
                """
                SELECT * FROM content_lanes
                WHERE ip_id=?
                ORDER BY created_at, content_lane_id
                """,
                (ip_id,),
            ).fetchall()
            return [dict(row) for row in rows]

    def register_asset(
        self, ip_id: str, record: dict[str, Any]
    ) -> dict[str, Any]:
        if not isinstance(record, dict):
            raise TypeError("record must be a dict")
        content_lane_id = record.get("content_lane_id")
        asset_type = _asset_type(record)
        status = record.get("status", "available")
        if status not in _ASSET_STATUSES:
            raise ValueError(f"unsupported asset status: {status}")

        asset_id = _new_id("asset")
        now = _utc_now()
        with self._database.transaction() as conn:
            _require_ip(conn, ip_id)
            if content_lane_id is not None:
                _require_lane(conn, ip_id, content_lane_id)
            conn.execute(
                """
                INSERT INTO assets
                    (asset_id, ip_id, content_lane_id, asset_type, local_path,
                     provider, provider_asset_id, file_sha256, mime_type,
                     status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    asset_id,
                    ip_id,
                    content_lane_id,
                    asset_type,
                    record.get("local_path"),
                    record.get("provider"),
                    record.get("provider_asset_id"),
                    record.get("file_sha256"),
                    record.get("mime_type"),
                    status,
                    now,
                    now,
                ),
            )
            return _row_dict(
                _one(
                    conn,
                    "SELECT * FROM assets WHERE ip_id=? AND asset_id=?",
                    (ip_id, asset_id),
                )
            )

    def get_asset(self, ip_id: str, asset_id: str) -> dict[str, Any] | None:
        with self._database.transaction() as conn:
            return _row_dict_or_none(
                _one(
                    conn,
                    "SELECT * FROM assets WHERE ip_id=? AND asset_id=?",
                    (ip_id, asset_id),
                )
            )

    def list_assets(self, ip_id: str) -> list[dict[str, Any]]:
        with self._database.transaction() as conn:
            rows = conn.execute(
                """
                SELECT * FROM assets
                WHERE ip_id=?
                ORDER BY created_at, asset_id
                """,
                (ip_id,),
            ).fetchall()
            return [dict(row) for row in rows]

    def authorize_asset(
        self, ip_id: str, asset_id: str, record: dict[str, Any]
    ) -> dict[str, Any]:
        if not isinstance(record, dict):
            raise TypeError("record must be a dict")
        owner_identity = _required_text(record.get("owner_identity"), "owner_identity")
        authorized_subject = _required_text(
            record.get("authorized_subject"), "authorized_subject"
        )
        allowed_accounts = _canonical_array(record.get("allowed_accounts", []))
        allowed_platforms = _canonical_array(record.get("allowed_platforms", []))
        allowed_purposes = _canonical_array(record.get("allowed_purposes", []))
        content_lane_id = record.get("content_lane_id")
        raw_revocable = record.get("revocable", True)
        if not isinstance(raw_revocable, bool):
            raise ValueError("revocable must be a boolean")
        revocable = raw_revocable
        status = record.get("status", "valid")
        if status not in _AUTH_STATUSES:
            raise ValueError(f"unsupported authorization status: {status}")

        authorization_id = _new_id("auth")
        now = _utc_now()
        with self._database.transaction() as conn:
            _require_ip(conn, ip_id)
            _require_asset(conn, ip_id, asset_id)
            if content_lane_id is not None:
                _require_lane(conn, ip_id, content_lane_id)
            conn.execute(
                """
                INSERT INTO asset_authorizations
                    (authorization_id, ip_id, content_lane_id, asset_id,
                     owner_identity, authorized_subject, allowed_accounts,
                     allowed_platforms, allowed_purposes, valid_until,
                     revocable, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    authorization_id,
                    ip_id,
                    content_lane_id,
                    asset_id,
                    owner_identity,
                    authorized_subject,
                    allowed_accounts,
                    allowed_platforms,
                    allowed_purposes,
                    record.get("valid_until"),
                    int(revocable),
                    status,
                    now,
                    now,
                ),
            )
            return _authorization_dict(
                _one(
                    conn,
                    """
                    SELECT * FROM asset_authorizations
                    WHERE ip_id=? AND authorization_id=?
                    """,
                    (ip_id, authorization_id),
                )
            )

    def get_authorization(
        self, ip_id: str, authorization_id: str
    ) -> dict[str, Any] | None:
        with self._database.transaction() as conn:
            return _authorization_dict_or_none(
                _one(
                    conn,
                    """
                    SELECT * FROM asset_authorizations
                    WHERE ip_id=? AND authorization_id=?
                    """,
                    (ip_id, authorization_id),
                )
            )

    def list_authorizations(
        self, ip_id: str, asset_id: str | None = None
    ) -> list[dict[str, Any]]:
        with self._database.transaction() as conn:
            if asset_id is None:
                rows = conn.execute(
                    """
                    SELECT * FROM asset_authorizations
                    WHERE ip_id=?
                    ORDER BY created_at, authorization_id
                    """,
                    (ip_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM asset_authorizations
                    WHERE ip_id=? AND asset_id=?
                    ORDER BY created_at, authorization_id
                    """,
                    (ip_id, asset_id),
                ).fetchall()
            return [_authorization_dict(row) for row in rows]

    def list_usable_authorizations(
        self,
        ip_id: str,
        asset_id: str,
        *,
        platform: str | None = None,
        account_id: str | None = None,
        purpose: str | None = None,
        content_lane_id: str | None = None,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        at = _as_aware_datetime(now or datetime.now(timezone.utc))
        with self._database.transaction() as conn:
            rows = conn.execute(
                """
                SELECT auth.*
                FROM asset_authorizations AS auth
                JOIN assets AS asset
                  ON asset.ip_id=auth.ip_id AND asset.asset_id=auth.asset_id
                WHERE auth.ip_id=?
                  AND auth.asset_id=?
                  AND asset.status='available'
                  AND auth.status='valid'
                ORDER BY auth.created_at, auth.authorization_id
                """,
                (ip_id, asset_id),
            ).fetchall()

            usable: list[dict[str, Any]] = []
            for row in rows:
                valid_until = _parse_timestamp(row["valid_until"])
                if row["valid_until"] is not None and (
                    valid_until is None or valid_until <= at
                ):
                    continue
                if row["content_lane_id"] is not None and row[
                    "content_lane_id"
                ] != content_lane_id:
                    continue
                if not _scope_matches(row["allowed_platforms"], platform):
                    continue
                if not _scope_matches(row["allowed_accounts"], account_id):
                    continue
                if not _scope_matches(row["allowed_purposes"], purpose):
                    continue
                usable.append(_authorization_dict(row))
            return usable

    def revoke_authorization(
        self, ip_id: str, authorization_id: str
    ) -> dict[str, Any]:
        now = _utc_now()
        with self._database.transaction() as conn:
            row = _one(
                conn,
                """
                SELECT * FROM asset_authorizations
                WHERE ip_id=? AND authorization_id=?
                """,
                (ip_id, authorization_id),
            )
            if row is None:
                raise LookupError("authorization does not belong to ip")
            if not row["revocable"]:
                raise ValueError("authorization is not revocable")
            conn.execute(
                """
                UPDATE asset_authorizations
                SET status='revoked', updated_at=?
                WHERE ip_id=? AND authorization_id=?
                """,
                (now, ip_id, authorization_id),
            )
            return _authorization_dict(
                _one(
                    conn,
                    """
                    SELECT * FROM asset_authorizations
                    WHERE ip_id=? AND authorization_id=?
                    """,
                    (ip_id, authorization_id),
                )
            )


def _one(conn: Any, query: str, parameters: Iterable[Any]) -> Any:
    return conn.execute(query, tuple(parameters)).fetchone()


def _row_dict(row: Any) -> dict[str, Any]:
    if row is None:
        raise LookupError("expected row was not found")
    return dict(row)


def _row_dict_or_none(row: Any) -> dict[str, Any] | None:
    return None if row is None else dict(row)


def _authorization_dict(row: Any) -> dict[str, Any]:
    result = _row_dict(row)
    for field in ("allowed_accounts", "allowed_platforms", "allowed_purposes"):
        result[field] = json.loads(result[field])
    return result


def _authorization_dict_or_none(row: Any) -> dict[str, Any] | None:
    return None if row is None else _authorization_dict(row)


def _require_ip(conn: Any, ip_id: str) -> None:
    if _one(conn, "SELECT ip_id FROM ip_profiles WHERE ip_id=?", (ip_id,)) is None:
        raise LookupError("ip does not exist")


def _require_lane(conn: Any, ip_id: str, content_lane_id: str) -> None:
    if (
        _one(
            conn,
            """
            SELECT content_lane_id FROM content_lanes
            WHERE ip_id=? AND content_lane_id=?
            """,
            (ip_id, content_lane_id),
        )
        is None
    ):
        raise LookupError("content lane does not belong to ip")


def _require_asset(conn: Any, ip_id: str, asset_id: str) -> None:
    if (
        _one(
            conn,
            "SELECT asset_id FROM assets WHERE ip_id=? AND asset_id=?",
            (ip_id, asset_id),
        )
        is None
    ):
        raise LookupError("asset does not belong to ip")


def _required_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    return value


def _canonical_array(value: Any) -> str:
    if not isinstance(value, list):
        raise ValueError("authorization scope fields must be lists")
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise ValueError("authorization scope fields must be JSON arrays") from exc


def _asset_type(record: Mapping[str, Any]) -> str:
    asset_type = record.get("asset_type")
    if asset_type is None:
        path = str(record.get("local_path", "")).lower()
        suffix = Path(path).suffix
        asset_type = {
            ".jpg": "image",
            ".jpeg": "image",
            ".png": "image",
            ".gif": "image",
            ".mp3": "audio",
            ".wav": "audio",
            ".mp4": "video",
            ".mov": "video",
            ".m4a": "audio",
            ".pdf": "document",
        }.get(suffix, "provider" if record.get("provider") else "document")
    if asset_type not in _ASSET_TYPES:
        raise ValueError(f"unsupported asset type: {asset_type}")
    return asset_type


def _scope_matches(encoded: str, requested: str | None) -> bool:
    allowed = json.loads(encoded)
    if requested is None:
        return not allowed
    return not allowed or requested in allowed


def _parse_timestamp(value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        return _as_aware_datetime(datetime.fromisoformat(value.replace("Z", "+00:00")))
    except ValueError:
        return None


def _as_aware_datetime(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex}"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
