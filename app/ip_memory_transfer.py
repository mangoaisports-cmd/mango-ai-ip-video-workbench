from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
from threading import RLock
from typing import Any, Literal
from uuid import uuid4

from app.ip_memory_db import IPMemoryDatabase
from app.ip_memory_hashing import UNORDERED_ID_KEYS, canonical_json, profile_snapshot_sha256


PACKAGE_FORMAT = "mango-ip-memory"
PACKAGE_VERSION = 1
REQUIRED_PACKAGE_FILES = frozenset(
    {"entities.json", "snapshot_index.json", "asset_inventory.json"}
)

ENTITY_TABLES = (
    "ip_profiles",
    "content_lanes",
    "assets",
    "asset_authorizations",
    "fact_candidates",
    "confirmed_facts",
    "confirmed_fact_sources",
    "preference_candidates",
    "preference_candidate_examples",
    "confirmed_preferences",
    "performance_memories",
    "profile_versions",
    "task_profile_snapshots",
    "audit_events",
)

JSON_COLUMNS = {
    "asset_authorizations": {"allowed_accounts", "allowed_platforms", "allowed_purposes"},
    "confirmed_facts": {"allowed_uses", "prohibited_uses"},
    "preference_candidates": {"examples"},
    "preference_candidate_examples": {"detector_evidence"},
    "confirmed_preferences": {"source_refs"},
    "performance_memories": {"evidence"},
    "profile_versions": {"fact_ids", "preference_ids", "authorization_ids"},
    "task_profile_snapshots": {
        "fact_ids", "preference_ids", "authorization_refs", "performance_memory_ids"
    },
    "audit_events": {"payload"},
}

ID_COLUMNS = {
    "ip_profiles": "ip_id",
    "content_lanes": "content_lane_id",
    "assets": "asset_id",
    "asset_authorizations": "authorization_id",
    "fact_candidates": "candidate_id",
    "confirmed_facts": "fact_id",
    "preference_candidates": "preference_candidate_id",
    "preference_candidate_examples": "example_id",
    "confirmed_preferences": "preference_id",
    "performance_memories": "memory_id",
    "profile_versions": "version_id",
    "task_profile_snapshots": "profile_snapshot_id",
    "audit_events": "event_id",
}

ID_PREFIXES = {
    "ip_profiles": "ip",
    "content_lanes": "lane",
    "assets": "asset",
    "asset_authorizations": "auth",
    "fact_candidates": "candidate",
    "confirmed_facts": "fact",
    "preference_candidates": "pref-candidate",
    "preference_candidate_examples": "example",
    "confirmed_preferences": "preference",
    "performance_memories": "memory",
    "profile_versions": "version",
    "task_profile_snapshots": "snapshot",
    "audit_events": "event",
}

SECRET_KEY_PARTS = ("api_key", "cookie", "session", "access_token", "refresh_token", "password", "secret")
SECRET_VALUE_PATTERNS = (
    re.compile(
        r"(?i)(\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|session(?:[_-]?token)?|password|secret)\b\s*[=:]\s*)([^&\s,;]+)"
    ),
    re.compile(r"(?i)(\bauthorization\s*:\s*bearer\s+)([^\s,;]+)"),
    re.compile(r"(?i)(\bbearer\s+)([A-Za-z0-9._~+/=-]{8,})"),
    re.compile(r"(?i)(\bcookie\s*:\s*)([^\r\n]+)"),
)


class TransferValidationError(ValueError):
    code = "ip_memory_transfer_invalid"


class IPMemoryTransfer:
    """Export and import one IP without carrying credentials or reactivating rights."""

    def __init__(
        self,
        database: IPMemoryDatabase,
        *,
        snapshot_dir: Path | None = None,
        work_dir: Path | None = None,
    ) -> None:
        self.db = database
        self.snapshot_dir = Path(snapshot_dir or database.path.parent / "snapshots")
        self.work_dir = Path(work_dir or database.path.parent / "transfer")
        self._previews: dict[str, dict[str, Any]] = {}
        self._lock = RLock()

    def export_ip(self, ip_id: str, destination: Path) -> Path:
        destination = Path(destination)
        if destination.exists() and any(destination.iterdir()):
            raise FileExistsError(f"export destination is not empty: {destination}")
        destination.mkdir(parents=True, exist_ok=True)
        entities = self._read_entities(ip_id)
        snapshot_payloads = self._read_snapshot_payloads(ip_id, entities["task_profile_snapshots"])
        asset_inventory = self._build_asset_inventory(entities["assets"])
        files = {
            "entities.json": {"schema_version": self._schema_version(), "entities": entities},
            "snapshot_index.json": {
                "snapshots": entities["task_profile_snapshots"],
                "snapshot_payloads": snapshot_payloads,
            },
            "asset_inventory.json": {"assets": asset_inventory},
        }
        file_manifest: dict[str, dict[str, Any]] = {}
        for name, payload in files.items():
            path = destination / name
            encoded = _json_bytes(payload)
            path.write_bytes(encoded)
            file_manifest[name] = {"sha256": _sha256(encoded), "size": len(encoded)}
        manifest = {
            "package_format": PACKAGE_FORMAT,
            "package_version": PACKAGE_VERSION,
            "schema_version": self._schema_version(),
            "source_ip_id": ip_id,
            "exported_at": _utc_now(),
            "files": file_manifest,
            "omitted": ["application credentials", "platform authentication state", "provider credentials"],
        }
        (destination / "manifest.json").write_bytes(_json_bytes(manifest))
        return destination

    def preview_import(
        self, package: Path, *, target_ip_id: str | None = None
    ) -> dict[str, Any]:
        package = Path(package).resolve()
        manifest, entities = self._validate_package(package)
        id_map = self._build_id_map(entities)
        source_ip = _single(entities["ip_profiles"], "export must contain one IP")
        conflicts = self._find_conflicts(entities, target_ip_id)
        asset_inventory = self._build_asset_inventory(entities["assets"])
        runtime_assets = {
            item["asset_id"]: {
                "status": item["effective_status"],
                "fingerprint_matches": item["fingerprint_matches"],
            }
            for item in asset_inventory
        }
        preview_id = _new_id("import-preview")
        preview = {
            "preview_id": preview_id,
            "package": str(package),
            "manifest_sha256": _sha256((package / "manifest.json").read_bytes()),
            "schema_version": manifest["schema_version"],
            "source_ip_id": source_ip["ip_id"],
            "source_display_name": source_ip["display_name"],
            "target_ip_id": target_ip_id,
            "mode_default": "new_ip",
            "hashes_valid": True,
            "id_map": id_map,
            "counts": {table: len(rows) for table, rows in entities.items()},
            "conflicts": conflicts,
            "missing_assets": [
                item["asset_id"] for item in asset_inventory
                if item["missing"]
            ],
            "cloud_only_assets": [
                item["asset_id"] for item in asset_inventory
                if item["cloud_only"]
            ],
            "unusable_authorizations": [
                item["authorization_id"] for item in entities["asset_authorizations"]
                if not _authorization_can_remain_valid(item, runtime_assets)
            ],
            "excluded_security_material": manifest.get("omitted", []),
            "created_at": _utc_now(),
        }
        with self._lock:
            self._previews[preview_id] = deepcopy(preview)
        return deepcopy(preview)

    def apply_import(
        self,
        preview_id: str,
        *,
        mode: Literal["new_ip", "merge"],
        target_ip_id: str | None = None,
        conflict_resolutions: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        if mode not in {"new_ip", "merge"}:
            raise TransferValidationError("unsupported import mode")
        with self._lock:
            preview = deepcopy(self._previews.get(preview_id))
        if preview is None:
            raise TransferValidationError("import preview is missing or expired")
        package = Path(preview["package"])
        manifest, entities = self._validate_package(package)
        if _sha256((package / "manifest.json").read_bytes()) != preview["manifest_sha256"]:
            raise TransferValidationError("manifest hash changed after preview")
        resolutions = dict(conflict_resolutions or {})
        if mode == "merge":
            target_ip_id = target_ip_id or preview.get("target_ip_id")
            if not target_ip_id:
                raise TransferValidationError("merge conflict target and resolutions are required")
            if target_ip_id != preview.get("target_ip_id"):
                raise TransferValidationError(
                    "merge target differs from the previewed merge target"
                )
            fact_conflicts = self._find_fact_conflicts(entities, target_ip_id)
            unresolved = [item for item in fact_conflicts if resolutions.get(item["source_fact_id"]) not in {"keep_existing", "import_as_new", "skip"}]
            if unresolved:
                raise TransferValidationError("merge conflict resolutions are required for every confirmed fact")
        result = self._apply_validated(
            entities,
            manifest,
            preview,
            mode=mode,
            target_ip_id=target_ip_id,
            conflict_resolutions=resolutions,
        )
        with self._lock:
            self._previews.pop(preview_id, None)
        return result

    def _read_entities(self, ip_id: str) -> dict[str, list[dict[str, Any]]]:
        with self.db.transaction() as connection:
            profile = connection.execute("SELECT * FROM ip_profiles WHERE ip_id=?", (ip_id,)).fetchall()
            if not profile:
                raise LookupError("ip profile does not exist")
            entities: dict[str, list[dict[str, Any]]] = {"ip_profiles": [dict(profile[0])]}
            for table in ENTITY_TABLES[1:]:
                if table == "confirmed_fact_sources":
                    rows = connection.execute(
                        """SELECT links.* FROM confirmed_fact_sources AS links
                           JOIN confirmed_facts AS facts ON facts.fact_id=links.confirmed_fact_id
                           WHERE facts.ip_id=? ORDER BY links.confirmed_fact_id, links.candidate_id""",
                        (ip_id,),
                    ).fetchall()
                elif table == "preference_candidate_examples":
                    rows = connection.execute(
                        """SELECT examples.* FROM preference_candidate_examples AS examples
                           JOIN preference_candidates AS candidates
                             ON candidates.preference_candidate_id=examples.preference_candidate_id
                           WHERE candidates.ip_id=? ORDER BY examples.created_at, examples.example_id""",
                        (ip_id,),
                    ).fetchall()
                else:
                    order = ID_COLUMNS.get(table, "created_at")
                    rows = connection.execute(
                        f"SELECT * FROM {table} WHERE ip_id=? ORDER BY created_at, {order}",
                        (ip_id,),
                    ).fetchall()
                entities[table] = [_export_row(table, dict(row)) for row in rows]
        return _scrub_secrets(entities)

    def _read_snapshot_payloads(
        self, ip_id: str, snapshots: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        payloads = []
        for row in snapshots:
            path = self.snapshot_dir / ip_id / f"{row['profile_snapshot_id']}.json"
            if not path.is_file():
                raise TransferValidationError(
                    f"snapshot file is missing: {row['profile_snapshot_id']}"
                )
            payload = json.loads(path.read_text(encoding="utf-8"))
            expected = payload.pop("profile_snapshot_sha256", None)
            if expected != row["profile_snapshot_sha256"] or expected != profile_snapshot_sha256(payload):
                raise TransferValidationError(f"snapshot hash mismatch: {row['profile_snapshot_id']}")
            payload["profile_snapshot_sha256"] = expected
            payloads.append(_scrub_secrets(payload))
        return payloads

    def _build_asset_inventory(self, assets: list[dict[str, Any]]) -> list[dict[str, Any]]:
        inventory = []
        for asset in assets:
            local_path = asset.get("local_path")
            exists = bool(local_path and Path(local_path).is_file())
            expected_sha = str(asset.get("file_sha256") or "").strip().lower()
            actual_sha = _file_sha256(Path(local_path)) if exists and expected_sha else ""
            fingerprint_matches = bool(
                exists and expected_sha and actual_sha == expected_sha
            ) if local_path else None
            cloud_only = bool(asset.get("provider") and not local_path)
            missing = (
                bool(local_path and (not exists or fingerprint_matches is False))
                or asset.get("status") in {"missing_file", "provider_unavailable", "deleted"}
            )
            effective_status = str(asset.get("status") or "missing_file")
            if local_path and (not exists or fingerprint_matches is False):
                effective_status = "missing_file"
            elif cloud_only and effective_status == "available":
                effective_status = "provider_unavailable"
            inventory.append({
                "asset_id": asset["asset_id"],
                "asset_type": asset["asset_type"],
                "file_sha256": asset.get("file_sha256"),
                "local_path": local_path,
                "local_file_exists": exists,
                "local_file_sha256": actual_sha or None,
                "fingerprint_matches": fingerprint_matches,
                "local_file_included": False,
                "cloud_only": cloud_only,
                "missing": missing,
                "provider": asset.get("provider"),
                "provider_asset_id": asset.get("provider_asset_id"),
                "status": asset.get("status"),
                "effective_status": effective_status,
            })
        return inventory

    def _validate_package(self, package: Path) -> tuple[dict[str, Any], dict[str, list[dict[str, Any]]]]:
        if not package.is_dir():
            raise TransferValidationError("import package directory does not exist")
        manifest_path = package / "manifest.json"
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise TransferValidationError("manifest is missing or invalid") from error
        if manifest.get("package_format") != PACKAGE_FORMAT or manifest.get("package_version") != PACKAGE_VERSION:
            raise TransferValidationError("unsupported manifest package format")
        current_schema = self._schema_version()
        schema_version = manifest.get("schema_version")
        if not isinstance(schema_version, int) or schema_version < 1 or schema_version > current_schema:
            raise TransferValidationError("unsupported manifest schema version")
        files = manifest.get("files")
        if not isinstance(files, dict) or set(files) != REQUIRED_PACKAGE_FILES:
            raise TransferValidationError("manifest files are incomplete")
        package_files = {
            path.name for path in package.iterdir()
            if path.is_file() and path.name != "manifest.json"
        }
        if package_files != REQUIRED_PACKAGE_FILES:
            raise TransferValidationError("package files do not match the manifest")
        for name, expected in files.items():
            if Path(name).name != name:
                raise TransferValidationError("manifest contains an unsafe path")
            path = package / name
            try:
                encoded = path.read_bytes()
            except OSError as error:
                raise TransferValidationError(f"manifest file is missing: {name}") from error
            if not isinstance(expected, dict) or expected.get("sha256") != _sha256(encoded) or expected.get("size") != len(encoded):
                raise TransferValidationError(f"file hash or size mismatch: {name}")
        try:
            document = json.loads((package / "entities.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise TransferValidationError("entities file is invalid") from error
        entities = document.get("entities")
        if not isinstance(entities, dict) or any(not isinstance(entities.get(table), list) for table in ENTITY_TABLES):
            raise TransferValidationError("entities file is incomplete")
        _validate_single_ip_scope(entities)
        try:
            snapshot_index = json.loads(
                (package / "snapshot_index.json").read_text(encoding="utf-8")
            )
        except (OSError, json.JSONDecodeError) as error:
            raise TransferValidationError("snapshot index is invalid") from error
        payload_ids = {
            item.get("profile_snapshot_id")
            for item in snapshot_index.get("snapshot_payloads", [])
            if isinstance(item, dict)
        }
        entity_ids = {
            item["profile_snapshot_id"]
            for item in entities["task_profile_snapshots"]
        }
        if payload_ids != entity_ids:
            raise TransferValidationError(
                "snapshot index does not match snapshot entities"
            )
        return manifest, entities

    def _build_id_map(self, entities: dict[str, list[dict[str, Any]]]) -> dict[str, str]:
        mapping: dict[str, str] = {}
        for table, id_column in ID_COLUMNS.items():
            for row in entities[table]:
                source_id = row[id_column]
                mapping[source_id] = _new_id(ID_PREFIXES[table])
        for snapshot in entities["task_profile_snapshots"]:
            mapping[snapshot["job_id"]] = _new_id("imported-job")
        for candidate in entities["fact_candidates"]:
            _register_reference(mapping, candidate.get("conflict_group_id"), "conflict-group")
        for example in entities["preference_candidate_examples"]:
            _register_reference(mapping, example.get("task_id"), "imported-job")
        for preference in entities["confirmed_preferences"]:
            for source_ref in preference.get("source_refs", []):
                _register_reference(mapping, source_ref, "source-ref")
        for event in entities["audit_events"]:
            _register_reference(mapping, event.get("entity_id"), "entity-ref")
            _register_payload_references(mapping, event.get("payload"))
        return mapping

    def _find_conflicts(
        self, entities: dict[str, list[dict[str, Any]]], target_ip_id: str | None
    ) -> list[dict[str, Any]]:
        source = _single(entities["ip_profiles"], "export must contain one IP")
        conflicts: list[dict[str, Any]] = []
        with self.db.transaction() as connection:
            if connection.execute("SELECT 1 FROM ip_profiles WHERE ip_id=?", (source["ip_id"],)).fetchone():
                conflicts.append({"type": "ip_id", "source_id": source["ip_id"], "resolution": "remap"})
            if target_ip_id:
                if not connection.execute("SELECT 1 FROM ip_profiles WHERE ip_id=?", (target_ip_id,)).fetchone():
                    raise TransferValidationError("merge target IP does not exist")
        conflicts.extend(self._find_fact_conflicts(entities, target_ip_id) if target_ip_id else [])
        return conflicts

    def _find_fact_conflicts(
        self, entities: dict[str, list[dict[str, Any]]], target_ip_id: str | None
    ) -> list[dict[str, Any]]:
        if not target_ip_id:
            return []
        conflicts = []
        with self.db.transaction() as connection:
            for fact in entities["confirmed_facts"]:
                rows = connection.execute(
                    """SELECT fact_id, statement, category, scope, content_lane_id,
                              confirmed_at
                       FROM confirmed_facts
                       WHERE ip_id=? AND category=? AND scope=?
                         AND content_lane_id IS ?
                       ORDER BY confirmed_at, fact_id""",
                    (
                        target_ip_id, fact["category"], fact["scope"],
                        fact.get("content_lane_id"),
                    ),
                ).fetchall()
                if rows:
                    exact = next(
                        (row for row in rows if row["statement"] == fact["statement"]),
                        None,
                    )
                    preferred = exact or rows[0]
                    conflicts.append({
                        "type": "confirmed_fact",
                        "source_fact_id": fact["fact_id"],
                        "target_fact_id": preferred["fact_id"],
                        "statement": fact["statement"],
                        "source_confirmed_at": fact.get("confirmed_at"),
                        "conflict_kind": (
                            "duplicate" if exact else "potential_contradiction"
                        ),
                        "target_statements": [
                            {
                                "fact_id": row["fact_id"],
                                "statement": row["statement"],
                                "confirmed_at": row["confirmed_at"],
                            }
                            for row in rows
                        ],
                        "allowed_resolutions": ["keep_existing", "import_as_new", "skip"],
                    })
        return conflicts

    def _apply_validated(
        self,
        entities: dict[str, list[dict[str, Any]]],
        manifest: dict[str, Any],
        preview: dict[str, Any],
        *,
        mode: str,
        target_ip_id: str | None,
        conflict_resolutions: dict[str, str],
    ) -> dict[str, Any]:
        id_map = dict(preview["id_map"])
        source_ip = _single(entities["ip_profiles"], "export must contain one IP")
        if mode == "merge":
            assert target_ip_id is not None
            id_map[source_ip["ip_id"]] = target_ip_id
        new_ip_id = id_map[source_ip["ip_id"]]
        fact_conflicts = {
            item["source_fact_id"]: item
            for item in self._find_fact_conflicts(entities, target_ip_id) if target_ip_id
        }
        skipped_fact_ids: set[str] = set()
        for source_fact_id, conflict in fact_conflicts.items():
            resolution = conflict_resolutions[source_fact_id]
            if resolution == "keep_existing":
                id_map[source_fact_id] = conflict["target_fact_id"]
            elif resolution == "skip":
                skipped_fact_ids.add(source_fact_id)

        now = _utc_now()
        current_before = 0
        imported_version_numbers: dict[int, int] = {}
        snapshot_files: list[Path] = []
        snapshot_target_dir = self.snapshot_dir / new_ip_id
        report_id = _new_id("import-report")
        try:
            with self.db.transaction(immediate=True) as connection:
                if mode == "new_ip":
                    connection.execute(
                        """INSERT INTO ip_profiles
                           (ip_id, display_name, status, current_profile_version, created_at, updated_at)
                           VALUES (?, ?, ?, 0, ?, ?)""",
                        (new_ip_id, source_ip["display_name"], source_ip.get("status", "active"), now, now),
                    )
                else:
                    target = connection.execute(
                        "SELECT current_profile_version FROM ip_profiles WHERE ip_id=?", (new_ip_id,)
                    ).fetchone()
                    if target is None:
                        raise TransferValidationError("merge target IP does not exist")
                    current_before = target["current_profile_version"]

                self._insert_lanes_assets_and_authorizations(connection, entities, id_map, new_ip_id, now)
                self._insert_candidates_and_facts(
                    connection, entities, id_map, new_ip_id, now,
                    skipped_fact_ids=skipped_fact_ids,
                    existing_fact_ids={value for key, value in id_map.items() if key in fact_conflicts and value == fact_conflicts[key]["target_fact_id"]},
                )
                self._insert_learning(connection, entities, id_map, new_ip_id, now)
                imported_version_numbers = self._insert_versions(
                    connection, entities, id_map, new_ip_id, start_number=current_before,
                    skipped_fact_ids=skipped_fact_ids,
                )
                self._insert_snapshots(
                    connection, entities, id_map, new_ip_id, imported_version_numbers, now,
                    skipped_fact_ids=skipped_fact_ids,
                    package=Path(preview["package"]),
                )
                self._insert_audit_history(connection, entities, id_map, new_ip_id, now)
                final_version = self._create_import_version(
                    connection, entities, id_map, new_ip_id,
                    next_number=current_before + len(entities["profile_versions"]) + 1,
                    now=now,
                    preserve_current=mode == "merge",
                    skipped_fact_ids=skipped_fact_ids,
                )
                audit_payload = {
                    "report_id": report_id,
                    "mode": mode,
                    "source_ip_id": source_ip["ip_id"],
                    "manifest_sha256": preview["manifest_sha256"],
                    "id_map": id_map,
                    "final_version_id": final_version["version_id"],
                }
                connection.execute(
                    """INSERT INTO audit_events
                       (event_id, ip_id, event_type, entity_type, entity_id, payload, created_at)
                       VALUES (?, ?, 'ip_import_applied', 'ip_profile', ?, ?, ?)""",
                    (_new_id("event"), new_ip_id, new_ip_id, _json_text(audit_payload), now),
                )
                snapshot_files = self._write_imported_snapshot_files(
                    package=Path(preview["package"]),
                    entities=entities,
                    id_map=id_map,
                    new_ip_id=new_ip_id,
                    connection=connection,
                    skipped_fact_ids=skipped_fact_ids,
                    written=snapshot_files,
                )
        except BaseException:
            for path in snapshot_files:
                path.unlink(missing_ok=True)
            if snapshot_target_dir.is_dir():
                try:
                    snapshot_target_dir.rmdir()
                except OSError:
                    pass
            raise
        report = {
            "report_id": report_id,
            "ip_id": new_ip_id,
            "mode": mode,
            "source_ip_id": source_ip["ip_id"],
            "schema_version": manifest["schema_version"],
            "id_map": id_map,
            "counts": preview["counts"],
            "revoked_authorizations_reactivated": 0,
            "unusable_authorizations": preview["unusable_authorizations"],
            "final_profile_version": final_version["version_number"],
            "created_at": now,
        }
        report_dir = self.work_dir / "reports"
        report_dir.mkdir(parents=True, exist_ok=True)
        report_path = report_dir / f"{report_id}.json"
        report_path.write_bytes(_json_bytes(report))
        return {**report, "report_path": str(report_path)}

    def _insert_lanes_assets_and_authorizations(self, connection, entities, id_map, ip_id, now):
        for row in entities["content_lanes"]:
            connection.execute(
                """INSERT INTO content_lanes
                   (content_lane_id, ip_id, name, audience, objective, status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (id_map[row["content_lane_id"]], ip_id, row["name"], row["audience"], row["objective"], row["status"], now, now),
            )
        inventory = {
            item["asset_id"]: item
            for item in self._build_asset_inventory(entities["assets"])
        }
        for row in entities["assets"]:
            status = inventory[row["asset_id"]]["effective_status"]
            connection.execute(
                """INSERT INTO assets
                   (asset_id, ip_id, content_lane_id, asset_type, local_path, provider,
                    provider_asset_id, file_sha256, mime_type, status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (id_map[row["asset_id"]], ip_id, _mapped(id_map, row.get("content_lane_id")), row["asset_type"], row.get("local_path"), row.get("provider"), row.get("provider_asset_id"), row.get("file_sha256"), row.get("mime_type"), status, now, now),
            )
        assets = {
            row["asset_id"]: {
                **row,
                "status": inventory[row["asset_id"]]["effective_status"],
                "fingerprint_matches": inventory[row["asset_id"]]["fingerprint_matches"],
            }
            for row in entities["assets"]
        }
        for row in entities["asset_authorizations"]:
            status = row["status"]
            if not _authorization_can_remain_valid(row, assets) and status == "valid":
                status = "expiring"
            connection.execute(
                """INSERT INTO asset_authorizations
                   (authorization_id, ip_id, content_lane_id, asset_id, owner_identity,
                    authorized_subject, allowed_accounts, allowed_platforms, allowed_purposes,
                    valid_until, revocable, status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (id_map[row["authorization_id"]], ip_id, _mapped(id_map, row.get("content_lane_id")), id_map[row["asset_id"]], row["owner_identity"], row["authorized_subject"], _json_text(row["allowed_accounts"]), _json_text(row["allowed_platforms"]), _json_text(row["allowed_purposes"]), row.get("valid_until"), int(bool(row["revocable"])), status, now, now),
            )

    def _insert_candidates_and_facts(self, connection, entities, id_map, ip_id, now, *, skipped_fact_ids, existing_fact_ids):
        for row in entities["fact_candidates"]:
            connection.execute(
                """INSERT INTO fact_candidates
                   (candidate_id, ip_id, content_lane_id, statement, source_type, source_ref,
                    source_timestamp, confidence, conflict_group_id, status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (id_map[row["candidate_id"]], ip_id, _mapped(id_map, row.get("content_lane_id")), row["statement"], row["source_type"], row.get("source_ref"), row.get("source_timestamp"), row["confidence"], _mapped(id_map, row.get("conflict_group_id"), create_unknown=True), row["status"], now, now),
            )
        for row in entities["confirmed_facts"]:
            if row["fact_id"] in skipped_fact_ids or id_map[row["fact_id"]] in existing_fact_ids:
                continue
            connection.execute(
                """INSERT INTO confirmed_facts
                   (fact_id, ip_id, content_lane_id, statement, category, scope, allowed_uses,
                    prohibited_uses, sensitivity, valid_from, valid_until, confirmed_by,
                    confirmed_at, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (id_map[row["fact_id"]], ip_id, _mapped(id_map, row.get("content_lane_id")), row["statement"], row["category"], row["scope"], _json_text(row["allowed_uses"]), _json_text(row["prohibited_uses"]), row["sensitivity"], row["valid_from"], row.get("valid_until"), row["confirmed_by"], row["confirmed_at"], now, now),
            )
        for row in entities["confirmed_fact_sources"]:
            if row["confirmed_fact_id"] in skipped_fact_ids:
                continue
            connection.execute(
                """INSERT OR IGNORE INTO confirmed_fact_sources
                   (confirmed_fact_id, candidate_id, relation_type, created_at)
                   VALUES (?, ?, ?, ?)""",
                (id_map[row["confirmed_fact_id"]], id_map[row["candidate_id"]], row["relation_type"], now),
            )

    def _insert_learning(self, connection, entities, id_map, ip_id, now):
        for row in entities["preference_candidates"]:
            connection.execute(
                """INSERT INTO preference_candidates
                   (preference_candidate_id, ip_id, content_lane_id, platform, pattern,
                    examples, occurrence_count, confidence, status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (id_map[row["preference_candidate_id"]], ip_id, _mapped(id_map, row.get("content_lane_id")), row.get("platform"), row["pattern"], _json_text(row["examples"]), row["occurrence_count"], row["confidence"], row["status"], now, now),
            )
        for row in entities["preference_candidate_examples"]:
            connection.execute(
                """INSERT INTO preference_candidate_examples
                   (example_id, preference_candidate_id, task_id, before_text, after_text,
                    created_at, detector_evidence) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (id_map[row["example_id"]], id_map[row["preference_candidate_id"]], _mapped(id_map, row["task_id"], create_unknown=True), row["before_text"], row["after_text"], now, _json_text(row.get("detector_evidence", {}))),
            )
        for row in entities["confirmed_preferences"]:
            connection.execute(
                """INSERT INTO confirmed_preferences
                   (preference_id, ip_id, content_lane_id, platform, type, rule, scope,
                    source_refs, confirmed_at, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (id_map[row["preference_id"]], ip_id, _mapped(id_map, row.get("content_lane_id")), row.get("platform"), row["type"], row["rule"], row["scope"], _json_text([_mapped(id_map, item) for item in row["source_refs"]]), row["confirmed_at"], now, now),
            )
        for row in entities["performance_memories"]:
            connection.execute(
                """INSERT INTO performance_memories
                   (memory_id, ip_id, platform, account_id, content_lane_id, video_format_id,
                    sample_size, time_window, confidence_level, evidence, recommendation,
                    expires_at, source_analysis_sha256, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (id_map[row["memory_id"]], ip_id, row["platform"], row["account_id"], id_map[row["content_lane_id"]], row["video_format_id"], row["sample_size"], row["time_window"], row["confidence_level"], _json_text(row["evidence"]), row["recommendation"], row.get("expires_at"), _sha256(f"{ip_id}:{row['source_analysis_sha256']}".encode()), now, now),
            )

    def _insert_versions(
        self, connection, entities, id_map, ip_id, *, start_number, skipped_fact_ids
    ):
        number_map = {}
        for index, row in enumerate(sorted(entities["profile_versions"], key=lambda item: item["version_number"]), start=1):
            number = start_number + index
            number_map[row["version_number"]] = number
            connection.execute(
                """INSERT INTO profile_versions
                   (version_id, ip_id, version_number, change_summary, fact_ids,
                    preference_ids, authorization_ids, schema_version, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    id_map[row["version_id"]], ip_id, number,
                    f"导入历史 v{row['version_number']}：{row['change_summary']}",
                    _json_text(sorted(_mapped_ids(
                        id_map,
                        [item for item in row["fact_ids"] if item not in skipped_fact_ids],
                    ))),
                    _json_text(sorted(_mapped_ids(id_map, row["preference_ids"]))),
                    _json_text(sorted(_mapped_ids(id_map, row["authorization_ids"]))),
                    row["schema_version"], row["created_at"],
                ),
            )
        return number_map

    def _insert_snapshots(
        self, connection, entities, id_map, ip_id, version_numbers, now, *,
        skipped_fact_ids, package
    ):
        payload_by_id = _snapshot_payloads_by_id(Path(package))
        paths = []
        for row in entities["task_profile_snapshots"]:
            original = payload_by_id[row["profile_snapshot_id"]]
            remapped = _remap_snapshot_payload(
                original,
                id_map=id_map,
                new_ip_id=ip_id,
                profile_version=version_numbers[row["profile_version"]],
                skipped_fact_ids=skipped_fact_ids,
            )
            body = {
                key: value for key, value in remapped.items()
                if key != "profile_snapshot_sha256"
            }
            digest = profile_snapshot_sha256(body)
            connection.execute(
                """INSERT INTO task_profile_snapshots
                   (profile_snapshot_id, job_id, ip_id, content_lane_id, profile_version,
                    fact_ids, preference_ids, authorization_refs, performance_memory_ids,
                    profile_snapshot_sha256, schema_version, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (body["profile_snapshot_id"], body["job_id"], ip_id, body["content_lane_id"], body["profile_version"], _json_text(body["fact_ids"]), _json_text(body["preference_ids"]), _json_text(body["authorization_refs"]), _json_text(body["performance_memory_ids"]), digest, body["schema_version"], body["created_at"]),
            )
            paths.append(self.snapshot_dir / ip_id / f"{body['profile_snapshot_id']}.json")
        return paths

    def _insert_audit_history(self, connection, entities, id_map, ip_id, now):
        for row in entities["audit_events"]:
            payload = _remap_payload(row["payload"], id_map)
            connection.execute(
                """INSERT INTO audit_events
                   (event_id, ip_id, event_type, entity_type, entity_id, payload, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (id_map[row["event_id"]], ip_id, row["event_type"], row["entity_type"], _mapped(id_map, row.get("entity_id")), _json_text(payload), row["created_at"] or now),
            )

    def _create_import_version(
        self, connection, entities, id_map, ip_id, *, next_number, now,
        preserve_current=False, skipped_fact_ids=frozenset()
    ):
        source_ip = _single(entities["ip_profiles"], "export must contain one IP")
        current_number = source_ip["current_profile_version"]
        current = next((row for row in entities["profile_versions"] if row["version_number"] == current_number), None)
        facts = set(_mapped_ids(id_map, [item for item in (current["fact_ids"] if current else []) if item not in skipped_fact_ids]))
        preferences = set(_mapped_ids(id_map, current["preference_ids"] if current else []))
        authorizations = set(_mapped_ids(id_map, current["authorization_ids"] if current else []))
        if preserve_current:
            previous = connection.execute(
                "SELECT fact_ids, preference_ids, authorization_ids FROM profile_versions WHERE ip_id=? AND version_number=?",
                (ip_id, next_number - len(entities["profile_versions"]) - 1),
            ).fetchone()
            if previous is not None:
                facts.update(json.loads(previous["fact_ids"]))
                preferences.update(json.loads(previous["preference_ids"]))
                authorizations.update(json.loads(previous["authorization_ids"]))
        version = {"version_id": _new_id("version"), "version_number": next_number}
        connection.execute(
            """INSERT INTO profile_versions
               (version_id, ip_id, version_number, change_summary, fact_ids,
                preference_ids, authorization_ids, schema_version, created_at)
               VALUES (?, ?, ?, '完成安全导入并建立当前版本', ?, ?, ?, ?, ?)""",
            (version["version_id"], ip_id, next_number, _json_text(sorted(facts)), _json_text(sorted(preferences)), _json_text(sorted(authorizations)), manifest_schema(entities), now),
        )
        connection.execute(
            "UPDATE ip_profiles SET current_profile_version=?, updated_at=? WHERE ip_id=?",
            (next_number, now, ip_id),
        )
        return version

    def _write_imported_snapshot_files(
        self, *, package, entities, id_map, new_ip_id, connection,
        skipped_fact_ids, written
    ) -> list[Path]:
        payload_by_id = _snapshot_payloads_by_id(Path(package))
        target_dir = self.snapshot_dir / new_ip_id
        target_dir.mkdir(parents=True, exist_ok=True)
        rows = connection.execute(
            "SELECT * FROM task_profile_snapshots WHERE ip_id=?", (new_ip_id,)
        ).fetchall()
        for source in entities["task_profile_snapshots"]:
            target_id = id_map[source["profile_snapshot_id"]]
            row = next(item for item in rows if item["profile_snapshot_id"] == target_id)
            body = _remap_snapshot_payload(
                payload_by_id[source["profile_snapshot_id"]],
                id_map=id_map,
                new_ip_id=new_ip_id,
                profile_version=row["profile_version"],
                skipped_fact_ids=skipped_fact_ids,
            )
            if body["profile_snapshot_sha256"] != row["profile_snapshot_sha256"]:
                raise TransferValidationError(
                    f"remapped snapshot digest mismatch: {target_id}"
                )
            path = target_dir / f"{target_id}.json"
            if path.exists():
                raise FileExistsError(path)
            self._write_snapshot_file(path, body)
            written.append(path)
        return written

    def _write_snapshot_file(self, path: Path, body: dict[str, Any]) -> None:
        temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
        try:
            with temporary.open("xb") as output:
                output.write(_json_bytes(body))
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, path)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise

    def _schema_version(self) -> int:
        with self.db.transaction() as connection:
            row = connection.execute("SELECT MAX(version) AS version FROM schema_migrations").fetchone()
            return int(row["version"] or 0)


def _export_row(table: str, row: dict[str, Any]) -> dict[str, Any]:
    for column in JSON_COLUMNS.get(table, set()):
        if column in row and isinstance(row[column], str):
            try:
                row[column] = json.loads(row[column])
            except json.JSONDecodeError as error:
                raise TransferValidationError(f"invalid JSON in {table}.{column}") from error
    if "revocable" in row:
        row["revocable"] = bool(row["revocable"])
    return row


def _validate_single_ip_scope(entities: dict[str, list[dict[str, Any]]]) -> None:
    profile = _single(entities["ip_profiles"], "export must contain one IP")
    ip_id = profile.get("ip_id")
    for table, rows in entities.items():
        if table in {"confirmed_fact_sources", "preference_candidate_examples"}:
            continue
        for row in rows:
            if row.get("ip_id") != ip_id:
                raise TransferValidationError(f"cross-IP row in {table}")


def _authorization_can_remain_valid(auth: dict[str, Any], assets: list[dict[str, Any]] | dict[str, dict[str, Any]]) -> bool:
    if auth.get("status") != "valid":
        return False
    valid_until = auth.get("valid_until")
    if valid_until:
        try:
            if datetime.fromisoformat(valid_until.replace("Z", "+00:00")) <= datetime.now(timezone.utc):
                return False
        except ValueError:
            return False
    lookup = assets if isinstance(assets, dict) else {item["asset_id"]: item for item in assets}
    asset = lookup.get(auth.get("asset_id"))
    return bool(
        asset
        and asset.get("status") == "available"
        and asset.get("fingerprint_matches") is not False
    )


def _mapped(mapping: dict[str, str], value: Any, *, create_unknown: bool = False):
    if value is None:
        return None
    if value in mapping:
        return mapping[value]
    if create_unknown:
        mapping[value] = _new_id("ref")
        return mapping[value]
    return value


def _mapped_ids(mapping: dict[str, str], values: list[str]) -> list[str]:
    return [mapping[value] for value in values if value in mapping]


def _remap_payload(value: Any, mapping: dict[str, str]) -> Any:
    if isinstance(value, dict):
        return {key: _remap_payload(item, mapping) for key, item in value.items()}
    if isinstance(value, list):
        return [_remap_payload(item, mapping) for item in value]
    return mapping.get(value, value) if isinstance(value, str) else value


def _scrub_secrets(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _scrub_secrets(item)
            for key, item in value.items()
            if not any(part in key.lower() for part in SECRET_KEY_PARTS)
        }
    if isinstance(value, list):
        return [_scrub_secrets(item) for item in value]
    if isinstance(value, str):
        scrubbed = value
        for pattern in SECRET_VALUE_PATTERNS:
            scrubbed = pattern.sub(r"\1[REDACTED]", scrubbed)
        return scrubbed
    return value


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _register_reference(
    mapping: dict[str, str], value: Any, prefix: str
) -> None:
    if isinstance(value, str) and value.strip() and value not in mapping:
        mapping[value] = _new_id(prefix)


def _register_payload_references(mapping: dict[str, str], value: Any) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "ip_id":
                continue
            if key.endswith("_id") and isinstance(item, str):
                _register_reference(mapping, item, "payload-ref")
            elif key.endswith("_ids") and isinstance(item, list):
                for reference in item:
                    _register_reference(mapping, reference, "payload-ref")
            else:
                _register_payload_references(mapping, item)
    elif isinstance(value, list):
        for item in value:
            _register_payload_references(mapping, item)


def _snapshot_payloads_by_id(package: Path) -> dict[str, dict[str, Any]]:
    try:
        index = json.loads(
            (Path(package) / "snapshot_index.json").read_text(encoding="utf-8")
        )
    except (OSError, json.JSONDecodeError) as error:
        raise TransferValidationError("snapshot index is invalid") from error
    return {
        item["profile_snapshot_id"]: item
        for item in index.get("snapshot_payloads", [])
    }


def _remap_snapshot_payload(
    original: dict[str, Any], *, id_map: dict[str, str], new_ip_id: str,
    profile_version: int, skipped_fact_ids: set[str]
) -> dict[str, Any]:
    body = {
        "profile_snapshot_id": id_map[original["profile_snapshot_id"]],
        "job_id": id_map[original["job_id"]],
        "ip_id": new_ip_id,
        "content_lane_id": id_map[original["content_lane_id"]],
        "profile_version": profile_version,
        "fact_ids": sorted(_mapped_ids(
            id_map,
            [item for item in original.get("fact_ids", [])
             if item not in skipped_fact_ids],
        )),
        "prompt_fact_ids": sorted(_mapped_ids(
            id_map,
            [item for item in original.get("prompt_fact_ids", [])
             if item not in skipped_fact_ids],
        )),
        "blocked_fact_ids": sorted(_mapped_ids(
            id_map,
            [item for item in original.get("blocked_fact_ids", [])
             if item not in skipped_fact_ids],
        )),
        "excluded_fact_ids": sorted(_mapped_ids(
            id_map,
            [item for item in original.get("excluded_fact_ids", [])
             if item not in skipped_fact_ids],
        )),
        "personal_fact_ids": sorted(_mapped_ids(
            id_map,
            [item for item in original.get("personal_fact_ids", [])
             if item not in skipped_fact_ids],
        )),
        "preference_ids": sorted(_mapped_ids(
            id_map, original.get("preference_ids", [])
        )),
        "authorization_refs": sorted(_mapped_ids(
            id_map, original.get("authorization_refs", [])
        )),
        "performance_memory_ids": sorted(_mapped_ids(
            id_map, original.get("performance_memory_ids", [])
        )),
        "schema_version": original["schema_version"],
        "created_at": original["created_at"],
    }
    return {
        **body,
        "profile_snapshot_sha256": profile_snapshot_sha256(body),
    }


def _single(values: list[Any], message: str):
    if len(values) != 1:
        raise TransferValidationError(message)
    return values[0]


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex}"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False)


def _json_bytes(value: Any) -> bytes:
    return (_json_text(value) + "\n").encode("utf-8")


def _sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def manifest_schema(entities: dict[str, list[dict[str, Any]]]) -> int:
    versions = [int(row.get("schema_version", 1)) for row in entities["profile_versions"]]
    return max(versions, default=1)
