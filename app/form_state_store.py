"""SQLite-backed shared state for one-video form production jobs."""

from __future__ import annotations

import json
import hashlib
import fcntl
import math
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal, Mapping

from .form_contracts import (
    ArtifactBinding,
    AuthorityGeneration,
    AuthorityManifest,
    JobSnapshot,
    PaidCallIntent,
    RotationResult,
)

__all__ = [
    "ArtifactBinding",
    "AuthorityGeneration",
    "AuthorityManifest",
    "AuthorityIntegrityError",
    "FormStateStore",
    "InvalidTransitionError",
    "ImmutableReceiptError",
    "JobSnapshot",
    "MigrationError",
    "MirrorConflictError",
    "PostCommitMirrorSyncError",
    "PaidCallIntent",
    "RotationResult",
    "SchemaMigrationError",
    "StaleAuthorityError",
    "StateConflictError",
]


class StateConflictError(RuntimeError):
    """Raised when a compare-and-swap state update loses a race."""


class StaleAuthorityError(RuntimeError):
    """Raised when work refers to an authority generation that is no longer current."""


class AuthorityIntegrityError(RuntimeError):
    """Raised when a persisted authority generation fails integrity checks."""


class InvalidTransitionError(RuntimeError):
    """Raised when a requested status transition is not permitted."""


class ImmutableReceiptError(RuntimeError):
    """Raised when a paid provider receipt would be changed or removed."""


class MigrationError(RuntimeError):
    """Raised when legacy state cannot be imported without ambiguity."""


class SchemaMigrationError(RuntimeError):
    """Raised when a database schema cannot be migrated without data loss."""


class MirrorConflictError(RuntimeError):
    """Raised when a compatibility mirror belongs to another job."""


class PostCommitMirrorSyncError(RuntimeError):
    """A SQLite mutation committed, but its compatibility mirror did not sync."""

    def __init__(
        self,
        snapshot: JobSnapshot,
        original_error: Exception,
        *,
        operation: str,
        reconciliation_action: str,
        intent: PaidCallIntent | None = None,
        status: str | None = None,
        receipt: str | None = None,
        provider_call_started: bool = False,
        metadata: Mapping[str, Any] | None = None,
    ) -> None:
        self.committed = True
        self.mirror_sync = "failed"
        self.job_id = snapshot.job_id
        self.intent_id = intent.intent_id if intent is not None else None
        self.status_revision = snapshot.status_revision
        self.job_status = snapshot.status
        self.intent_status = intent.status if intent is not None else None
        self.status = status or self.intent_status or snapshot.status
        self.receipt = receipt
        self.provider_receipt_ref = receipt
        self.operation = operation
        self.reconciliation_required = True
        self.reconciliation_action = reconciliation_action
        self.provider_call_started = provider_call_started
        self.original_error = original_error
        for key, value in dict(metadata or {}).items():
            setattr(self, key, value)
        super().__init__(
            "SQLite commit succeeded but compatibility mirror sync failed: "
            f"operation={operation!r} job_id={self.job_id!r} "
            f"intent_id={self.intent_id!r} revision={self.status_revision} "
            f"status={self.status!r} reconciliation={reconciliation_action!r}"
        )


_PAID_RECOVERY_EXECUTION_REASON = (
    "provider execution right acquired after dispatch mirror failure"
)


_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS jobs (
        job_id TEXT PRIMARY KEY,
        input_fingerprint TEXT NOT NULL,
        status TEXT NOT NULL,
        status_revision INTEGER NOT NULL DEFAULT 0 CHECK (status_revision >= 0),
        publish_allowed INTEGER NOT NULL DEFAULT 0 CHECK (publish_allowed IN (0, 1)),
        payload_json TEXT NOT NULL DEFAULT '{}',
        authority_generation_high_watermark INTEGER NOT NULL DEFAULT 0
            CHECK (authority_generation_high_watermark >= 0),
        current_authority_generation_id TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS authority_generations (
        generation_id TEXT PRIMARY KEY,
        job_id TEXT NOT NULL REFERENCES jobs(job_id),
        sequence INTEGER NOT NULL CHECK (sequence > 0),
        manifest_hash TEXT NOT NULL,
        manifest_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE (job_id, sequence),
        UNIQUE (job_id, manifest_hash)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS artifact_bindings (
        job_id TEXT NOT NULL REFERENCES jobs(job_id),
        artifact_id TEXT NOT NULL,
        generation_id TEXT NOT NULL REFERENCES authority_generations(generation_id),
        artifact_type TEXT NOT NULL,
        artifact_hash TEXT NOT NULL,
        metadata_json TEXT NOT NULL DEFAULT '{}',
        source_segment_ids_json TEXT NOT NULL DEFAULT '[]',
        usable INTEGER NOT NULL DEFAULT 1 CHECK (usable IN (0, 1)),
        tombstoned INTEGER NOT NULL DEFAULT 0 CHECK (tombstoned IN (0, 1)),
        created_at TEXT NOT NULL,
        integrity_hash TEXT NOT NULL,
        PRIMARY KEY (job_id, artifact_id)
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS artifact_bindings_no_update
    BEFORE UPDATE OF job_id, artifact_id, generation_id, artifact_type,
        artifact_hash, metadata_json, source_segment_ids_json, created_at
    ON artifact_bindings
    WHEN NEW.job_id IS NOT OLD.job_id
      OR NEW.artifact_id IS NOT OLD.artifact_id
      OR NEW.generation_id IS NOT OLD.generation_id
      OR NEW.artifact_type IS NOT OLD.artifact_type
      OR NEW.artifact_hash IS NOT OLD.artifact_hash
      OR NEW.metadata_json IS NOT OLD.metadata_json
      OR NEW.source_segment_ids_json IS NOT OLD.source_segment_ids_json
      OR NEW.created_at IS NOT OLD.created_at
    BEGIN
        SELECT RAISE(ABORT, 'artifact binding identity is immutable');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS artifact_bindings_status_update
    BEFORE UPDATE OF usable, tombstoned, integrity_hash ON artifact_bindings
    WHEN NOT (
        (
            NEW.usable = OLD.usable
            AND NEW.tombstoned = OLD.tombstoned
            AND NEW.integrity_hash IS OLD.integrity_hash
        )
        OR (
            OLD.usable = 1
            AND OLD.tombstoned = 0
            AND NEW.usable = 0
            AND NEW.tombstoned = 1
            AND NEW.integrity_hash IS NOT OLD.integrity_hash
        )
    )
    BEGIN
        SELECT RAISE(ABORT, 'artifact tombstone transition is invalid');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS artifact_bindings_no_delete
    BEFORE DELETE ON artifact_bindings
    BEGIN
        SELECT RAISE(ABORT, 'artifact binding is immutable');
    END
    """,
    """
    CREATE TABLE IF NOT EXISTS paid_outbox (
        intent_id TEXT PRIMARY KEY,
        job_id TEXT NOT NULL REFERENCES jobs(job_id),
        generation_id TEXT NOT NULL REFERENCES authority_generations(generation_id),
        operation TEXT NOT NULL,
        provider TEXT NOT NULL,
        idempotency_key TEXT NOT NULL UNIQUE,
        request_hash TEXT NOT NULL,
        payload_hash TEXT NOT NULL,
        artifact_id TEXT,
        artifact_hash TEXT,
        status TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        lease_owner TEXT,
        lease_expires_at TEXT,
        claimed_at TEXT,
        provider_receipt_ref TEXT,
        receipt_recorded_at TEXT,
        quarantined_at TEXT,
        quarantine_reason TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        CHECK (request_hash = payload_hash)
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS paid_outbox_identity_immutable
    BEFORE UPDATE OF job_id, generation_id, operation, provider,
        idempotency_key, request_hash, payload_hash, artifact_id,
        artifact_hash, payload_json
    ON paid_outbox
    WHEN NEW.job_id IS NOT OLD.job_id
      OR NEW.generation_id IS NOT OLD.generation_id
      OR NEW.operation IS NOT OLD.operation
      OR NEW.provider IS NOT OLD.provider
      OR NEW.idempotency_key IS NOT OLD.idempotency_key
      OR NEW.request_hash IS NOT OLD.request_hash
      OR NEW.payload_hash IS NOT OLD.payload_hash
      OR NEW.artifact_id IS NOT OLD.artifact_id
      OR NEW.artifact_hash IS NOT OLD.artifact_hash
      OR NEW.payload_json IS NOT OLD.payload_json
    BEGIN
        SELECT RAISE(ABORT, 'paid intent identity is immutable');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS paid_outbox_hash_mirror_insert
    BEFORE INSERT ON paid_outbox
    WHEN NEW.request_hash IS NULL
      OR NEW.payload_hash IS NULL
      OR NEW.request_hash != NEW.payload_hash
    BEGIN
        SELECT RAISE(ABORT, 'paid request hash mirror mismatch');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS paid_outbox_receipt_immutable
    BEFORE UPDATE OF provider_receipt_ref, receipt_recorded_at ON paid_outbox
    WHEN OLD.provider_receipt_ref IS NOT NULL
      AND (
        NEW.provider_receipt_ref IS NOT OLD.provider_receipt_ref
        OR NEW.receipt_recorded_at IS NOT OLD.receipt_recorded_at
      )
    BEGIN
        SELECT RAISE(ABORT, 'paid provider receipt is immutable');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS paid_outbox_no_delete
    BEFORE DELETE ON paid_outbox
    BEGIN
        SELECT RAISE(ABORT, 'paid intent is immutable');
    END
    """,
    """
    CREATE TABLE IF NOT EXISTS rotation_transactions (
        rotation_id TEXT PRIMARY KEY,
        job_id TEXT NOT NULL REFERENCES jobs(job_id),
        from_generation_id TEXT REFERENCES authority_generations(generation_id),
        to_generation_id TEXT NOT NULL REFERENCES authority_generations(generation_id),
        idempotency_key TEXT NOT NULL UNIQUE,
        status TEXT NOT NULL,
        status_revision INTEGER NOT NULL DEFAULT 0 CHECK (status_revision >= 0),
        payload_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS rotation_transactions_no_update
    BEFORE UPDATE ON rotation_transactions
    BEGIN
        SELECT RAISE(ABORT, 'rotation transaction is immutable');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS rotation_transactions_no_delete
    BEFORE DELETE ON rotation_transactions
    BEGIN
        SELECT RAISE(ABORT, 'rotation transaction is immutable');
    END
    """,
    """
    CREATE TABLE IF NOT EXISTS audit_events (
        event_id INTEGER PRIMARY KEY AUTOINCREMENT,
        job_id TEXT NOT NULL REFERENCES jobs(job_id),
        event_type TEXT NOT NULL,
        from_status TEXT NOT NULL,
        to_status TEXT NOT NULL,
        from_revision INTEGER NOT NULL,
        to_revision INTEGER NOT NULL,
        payload_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS authority_generations_no_update
    BEFORE UPDATE ON authority_generations
    BEGIN
        SELECT RAISE(ABORT, 'authority generation is immutable');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS authority_generations_no_delete
    BEFORE DELETE ON authority_generations
    BEGIN
        SELECT RAISE(ABORT, 'authority generation is immutable');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS jobs_authority_state_no_regression
    BEFORE UPDATE OF authority_generation_high_watermark,
        current_authority_generation_id ON jobs
    WHEN NEW.authority_generation_high_watermark != OLD.authority_generation_high_watermark
      OR NEW.current_authority_generation_id IS NOT OLD.current_authority_generation_id
    BEGIN
        SELECT CASE WHEN
            NEW.authority_generation_high_watermark <= OLD.authority_generation_high_watermark
            OR NEW.authority_generation_high_watermark != COALESCE((
                SELECT MAX(sequence) FROM authority_generations
                WHERE job_id = NEW.job_id
            ), 0)
            OR NEW.current_authority_generation_id IS NULL
            OR NOT EXISTS (
                SELECT 1 FROM authority_generations
                WHERE generation_id = NEW.current_authority_generation_id
                  AND job_id = NEW.job_id
                  AND sequence = NEW.authority_generation_high_watermark
            )
        THEN RAISE(ABORT, 'invalid authority state transition') END;
    END
    """,
)

class _MirrorLockEntry:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.refcount = 0


_MIRROR_LOCKS: dict[Path, _MirrorLockEntry] = {}
_MIRROR_LOCKS_GUARD = threading.Lock()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def _mirror_lock(path: Path):
    normalized = path.resolve()
    with _MIRROR_LOCKS_GUARD:
        entry = _MIRROR_LOCKS.get(normalized)
        if entry is None:
            entry = _MirrorLockEntry()
            _MIRROR_LOCKS[normalized] = entry
        entry.refcount += 1
    try:
        with entry.lock:
            lock_path = normalized.with_name(f".{normalized.name}.lock")
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            with lock_path.open("a+") as lock_handle:
                deadline = time.monotonic() + 2.0
                while True:
                    try:
                        fcntl.flock(
                            lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB
                        )
                        break
                    except BlockingIOError as error:
                        if time.monotonic() >= deadline:
                            raise MirrorConflictError(
                                f"timed out coordinating mirror {normalized}"
                            ) from error
                        time.sleep(0.01)
                try:
                    yield
                finally:
                    fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
    finally:
        with _MIRROR_LOCKS_GUARD:
            entry.refcount -= 1
            if entry.refcount == 0 and _MIRROR_LOCKS.get(normalized) is entry:
                del _MIRROR_LOCKS[normalized]


class FormStateStore:
    def __init__(
        self,
        db_path: str | Path,
        mirror_path: str | Path | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.mirror_path = Path(mirror_path) if mirror_path is not None else None

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def initialize(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._migrate_schema(conn)
            for statement in _SCHEMA:
                conn.execute(statement)
            conn.execute("PRAGMA user_version = 3")
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def _migrate_schema(conn: sqlite3.Connection) -> None:
        tables = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        if "authority_generations" in tables:
            generation_columns = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(authority_generations)")
            }
            if "sequence" not in generation_columns:
                count = conn.execute(
                    "SELECT COUNT(*) FROM authority_generations"
                ).fetchone()[0]
                if count:
                    raise SchemaMigrationError(
                        "cannot migrate non-empty legacy authority_generations "
                        "without inventing manifest authority fields"
                    )
                conn.execute(
                    """
                    CREATE TABLE authority_generations_new (
                        generation_id TEXT PRIMARY KEY,
                        job_id TEXT NOT NULL REFERENCES jobs(job_id),
                        sequence INTEGER NOT NULL CHECK (sequence > 0),
                        manifest_hash TEXT NOT NULL,
                        manifest_json TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        UNIQUE (job_id, sequence),
                        UNIQUE (job_id, manifest_hash)
                    )
                    """
                )
                conn.execute("DROP TABLE authority_generations")
                conn.execute(
                    "ALTER TABLE authority_generations_new RENAME TO authority_generations"
                )

        if "jobs" in tables:
            job_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(jobs)")
            }
            if "authority_generation_high_watermark" not in job_columns:
                conn.execute(
                    """
                    ALTER TABLE jobs ADD COLUMN authority_generation_high_watermark
                    INTEGER NOT NULL DEFAULT 0 CHECK (
                        authority_generation_high_watermark >= 0
                    )
                    """
                )
            if "current_authority_generation_id" not in job_columns:
                conn.execute(
                    "ALTER TABLE jobs ADD COLUMN current_authority_generation_id TEXT"
                )

        if "artifact_bindings" in tables:
            for trigger in (
                "artifact_bindings_no_update",
                "artifact_bindings_status_update",
            ):
                conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
            artifact_info = list(
                conn.execute("PRAGMA table_info(artifact_bindings)")
            )
            artifact_columns = {row["name"] for row in artifact_info}
            expected_columns = {
                "job_id",
                "artifact_id",
                "generation_id",
                "artifact_type",
                "artifact_hash",
                "metadata_json",
                "source_segment_ids_json",
                "usable",
                "tombstoned",
                "created_at",
                "integrity_hash",
            }
            primary_key = {
                row["name"]: row["pk"]
                for row in artifact_info
                if row["pk"]
            }
            is_current = expected_columns <= artifact_columns and primary_key == {
                "job_id": 1,
                "artifact_id": 2,
            }
            if not is_current:
                count = conn.execute(
                    "SELECT COUNT(*) FROM artifact_bindings"
                ).fetchone()[0]
                if count:
                    raise SchemaMigrationError(
                        "cannot migrate non-empty artifact_bindings without "
                        "provenance for source and binding integrity fields"
                    )
                conn.execute("DROP TABLE artifact_bindings")

        if "paid_outbox" in tables:
            for trigger in (
                "paid_outbox_identity_immutable",
                "paid_outbox_hash_mirror_insert",
                "paid_outbox_receipt_immutable",
                "paid_outbox_no_delete",
            ):
                conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
            paid_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(paid_outbox)")
            }
            task4_columns = {
                "operation",
                "provider",
                "request_hash",
                "payload_hash",
                "artifact_id",
                "artifact_hash",
                "lease_owner",
                "lease_expires_at",
                "claimed_at",
                "provider_receipt_ref",
                "receipt_recorded_at",
                "quarantined_at",
                "quarantine_reason",
            }
            legacy = not task4_columns <= paid_columns
            additions = {
                "operation": "TEXT NOT NULL DEFAULT 'legacy_unknown'",
                "provider": "TEXT NOT NULL DEFAULT 'legacy_unknown'",
                "request_hash": "TEXT",
                "payload_hash": "TEXT",
                "artifact_id": "TEXT",
                "artifact_hash": "TEXT",
                "lease_owner": "TEXT",
                "lease_expires_at": "TEXT",
                "claimed_at": "TEXT",
                "provider_receipt_ref": "TEXT",
                "receipt_recorded_at": "TEXT",
                "quarantined_at": "TEXT",
                "quarantine_reason": "TEXT",
            }
            for name, declaration in additions.items():
                if name not in paid_columns:
                    conn.execute(
                        f"ALTER TABLE paid_outbox ADD COLUMN {name} {declaration}"
                    )
            if legacy:
                if "request_hash" in paid_columns:
                    conn.execute(
                        "UPDATE paid_outbox SET payload_hash = request_hash "
                        "WHERE payload_hash IS NULL"
                    )
                else:
                    conn.execute(
                        "UPDATE paid_outbox SET request_hash = payload_hash "
                        "WHERE request_hash IS NULL"
                    )
                conn.execute(
                    """
                    UPDATE paid_outbox
                    SET status = 'QUARANTINED',
                        quarantined_at = COALESCE(quarantined_at, updated_at),
                        quarantine_reason = COALESCE(
                            quarantine_reason,
                            'legacy intent lacks exact Task 4 artifact binding'
                        )
                    """
                )
            else:
                conn.execute(
                    """
                    UPDATE paid_outbox
                    SET status = 'QUARANTINED',
                        quarantined_at = COALESCE(quarantined_at, updated_at),
                        quarantine_reason = COALESCE(
                            quarantine_reason,
                            'request_hash and payload_hash mirror mismatch'
                        )
                    WHERE request_hash IS NULL
                       OR payload_hash IS NULL
                       OR request_hash != payload_hash
                    """
                )

    def register_authority_manifest(
        self, job_id: str, manifest: AuthorityManifest
    ) -> AuthorityGeneration:
        canonical_manifest, manifest_json, manifest_hash = self._canonical_manifest(
            manifest
        )
        now = _utc_now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            job = conn.execute(
                """
                SELECT *
                FROM jobs WHERE job_id = ?
                """,
                (job_id,),
            ).fetchone()
            if job is None:
                raise KeyError(job_id)
            if (
                job["authority_generation_high_watermark"] > 0
                and not self._direct_manifest_registration_is_safe(conn, job)
            ):
                raise InvalidTransitionError(
                    "authority changes with downstream evidence require rotate_authority"
                )
            if job["authority_generation_high_watermark"] == 0:
                current_id = None
                try:
                    self._authority_state(conn, job_id)
                except KeyError:
                    pass
            else:
                state = self._authority_state(conn, job_id)
                current_id = state["current_authority_generation_id"]
            if current_id is not None:
                current_row = conn.execute(
                    "SELECT * FROM authority_generations WHERE generation_id = ?",
                    (current_id,),
                ).fetchone()
                if current_row is None:
                    raise AuthorityIntegrityError(
                        f"job {job_id!r} current authority row is missing"
                    )
                current = self._authority_generation(current_row)
                self._assert_upstream_not_regressed(
                    current.manifest, canonical_manifest
                )
            duplicate = conn.execute(
                """
                SELECT generation_id FROM authority_generations
                WHERE job_id = ? AND manifest_hash = ?
                """,
                (job_id, manifest_hash),
            ).fetchone()
            if duplicate is not None:
                raise StateConflictError(
                    f"authority manifest already registered as {duplicate['generation_id']!r}"
                )

            sequence = job["authority_generation_high_watermark"] + 1
            generation_id = f"{job_id}:authority:{sequence:020d}"
            conn.execute(
                """
                INSERT INTO authority_generations (
                    generation_id, job_id, sequence, manifest_hash,
                    manifest_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    generation_id,
                    job_id,
                    sequence,
                    manifest_hash,
                    manifest_json,
                    now,
                ),
            )
            cursor = conn.execute(
                """
                UPDATE jobs
                SET authority_generation_high_watermark = ?,
                    current_authority_generation_id = ?, updated_at = ?
                WHERE job_id = ?
                  AND authority_generation_high_watermark = ?
                """,
                (sequence, generation_id, now, job_id, sequence - 1),
            )
            if cursor.rowcount != 1:
                raise StateConflictError(
                    f"authority generation allocation raced for job {job_id!r}"
                )
        return AuthorityGeneration(
            generation_id=generation_id,
            job_id=job_id,
            sequence=sequence,
            manifest=canonical_manifest,
            manifest_hash=manifest_hash,
            created_at=now,
        )

    def confirm_form_with_initial_authority(
        self,
        job_id: str,
        *,
        expected_revision: int,
        payload: Mapping[str, Any],
        manifest: AuthorityManifest,
    ) -> tuple[JobSnapshot, AuthorityGeneration]:
        """Atomically confirm a form and establish/reuse its initial authority."""

        canonical_manifest, manifest_json, manifest_hash = self._canonical_manifest(
            manifest
        )
        if (
            isinstance(expected_revision, bool)
            or not isinstance(expected_revision, int)
            or expected_revision < 0
        ):
            raise ValueError("expected_revision must be a non-negative integer")
        now = _utc_now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            job = conn.execute(
                "SELECT * FROM jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            if job is None:
                raise KeyError(job_id)
            watermark = job["authority_generation_high_watermark"]
            current_generation_id = job["current_authority_generation_id"]
            if watermark == 0 and current_generation_id is None:
                if job["status_revision"] != expected_revision:
                    raise StateConflictError(
                        f"job {job_id!r} is not at revision {expected_revision}"
                    )
                if self._has_form_confirmation_downstream_evidence(conn, job):
                    raise InvalidTransitionError(
                        "initial form confirmation has downstream evidence; "
                        "use rotate_authority"
                    )
                sequence = 1
                generation_id = f"{job_id}:authority:{sequence:020d}"
                conn.execute(
                    """
                    INSERT INTO authority_generations (
                        generation_id, job_id, sequence, manifest_hash,
                        manifest_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        generation_id,
                        job_id,
                        sequence,
                        manifest_hash,
                        manifest_json,
                        now,
                    ),
                )
            else:
                if watermark <= 0 or not isinstance(current_generation_id, str):
                    raise AuthorityIntegrityError(
                        f"job {job_id!r} authority state is invalid"
                    )
                sequence = watermark
                generation_id = current_generation_id
                current = self._read_authority_generation_in_transaction(
                    conn, job_id, generation_id
                )

            canonical_payload = dict(payload)
            canonical_payload.pop("status_revision", None)
            canonical_payload.pop("updated_at", None)
            selection = canonical_payload.get("form_selection")
            if not isinstance(selection, dict):
                raise ValueError("confirmed form payload requires form_selection")
            selection = dict(selection)
            selection["generation_id"] = generation_id
            canonical_payload.update(
                {
                    "authority_generation_id": generation_id,
                    "form_selection": selection,
                    "generation_id": generation_id,
                    "publish_allowed": False,
                    "stage": "FORM_CONFIRMED",
                }
            )
            _strict_payload, payload_json = self._strict_json_object(
                canonical_payload, label="confirmed form job payload"
            )
            if watermark > 0:
                try:
                    persisted_payload = json.loads(job["payload_json"])
                except (TypeError, json.JSONDecodeError) as error:
                    raise AuthorityIntegrityError(
                        f"job {job_id!r} confirmed form payload is invalid"
                    ) from error
                if (
                    current.manifest_hash != manifest_hash
                    or job["status"] != "FORM_CONFIRMED"
                    or persisted_payload != _strict_payload
                ):
                    raise InvalidTransitionError(
                        "confirmed form or authority changed; use rotate_authority"
                    )
                if expected_revision not in {
                    job["status_revision"],
                    job["status_revision"] - 1,
                }:
                    raise StateConflictError(
                        f"job {job_id!r} is not at revision {expected_revision}"
                    )
                generation_row = conn.execute(
                    "SELECT * FROM authority_generations WHERE generation_id = ?",
                    (generation_id,),
                ).fetchone()
                return self._snapshot(job), self._authority_generation(generation_row)
            new_revision = expected_revision + 1
            cursor = conn.execute(
                """
                UPDATE jobs
                SET status = 'FORM_CONFIRMED', status_revision = ?,
                    publish_allowed = 0, payload_json = ?,
                    authority_generation_high_watermark = ?,
                    current_authority_generation_id = ?, updated_at = ?
                WHERE job_id = ? AND status_revision = ?
                  AND authority_generation_high_watermark = ?
                  AND current_authority_generation_id IS ?
                """,
                (
                    new_revision,
                    payload_json,
                    sequence,
                    generation_id,
                    now,
                    job_id,
                    expected_revision,
                    watermark,
                    current_generation_id,
                ),
            )
            if cursor.rowcount != 1:
                raise StateConflictError(
                    f"job {job_id!r} changed during form confirmation"
                )
            conn.execute(
                """
                INSERT INTO audit_events (
                    job_id, event_type, from_status, to_status,
                    from_revision, to_revision, payload_json, created_at
                ) VALUES (?, 'FORM_CONFIRMED_WITH_AUTHORITY', ?,
                          'FORM_CONFIRMED', ?, ?, ?, ?)
                """,
                (
                    job_id,
                    job["status"],
                    expected_revision,
                    new_revision,
                    payload_json,
                    now,
                ),
            )
            job_row = conn.execute(
                "SELECT * FROM jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            generation_row = conn.execute(
                "SELECT * FROM authority_generations WHERE generation_id = ?",
                (generation_id,),
            ).fetchone()
        return self._snapshot(job_row), self._authority_generation(generation_row)

    @staticmethod
    def _has_form_confirmation_downstream_evidence(
        conn: sqlite3.Connection, job: sqlite3.Row
    ) -> bool:
        for table in ("artifact_bindings", "paid_outbox", "rotation_transactions"):
            if conn.execute(
                f"SELECT 1 FROM {table} WHERE job_id = ? LIMIT 1", (job["job_id"],)
            ).fetchone() is not None:
                return True
        try:
            payload = json.loads(job["payload_json"])
        except (TypeError, json.JSONDecodeError):
            return True
        if not isinstance(payload, dict):
            return True
        downstream_fields = {
            "authority_rotation",
            "director_plan",
            "form_qa",
            "form_qa_binding",
            "manual_review_required",
            "paid_calls",
            "production_plan",
            "provider_outbox",
            "render_artifacts",
            "review_package",
            "style_selection",
        }
        return any(payload.get(field) not in (None, False, "", [], {}) for field in downstream_fields)

    def rotate_authority(
        self,
        job_id: str,
        *,
        expected_revision: int,
        change_kind: Literal["content", "fact_asset", "authorization"],
        manifest: AuthorityManifest,
        reason: str,
    ) -> RotationResult:
        if change_kind not in {"content", "fact_asset", "authorization"}:
            raise ValueError("change_kind must be content, fact_asset, or authorization")
        if (
            isinstance(expected_revision, bool)
            or not isinstance(expected_revision, int)
            or expected_revision < 0
        ):
            raise ValueError("expected_revision must be a non-negative integer")
        if not isinstance(reason, str) or not reason or reason.strip() != reason:
            raise ValueError("reason must be a non-empty trimmed string")
        canonical_manifest, manifest_json, manifest_hash = self._canonical_manifest(
            manifest
        )
        now = _utc_now()

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            job = self._job_at_revision(conn, job_id, expected_revision)
            authority_state = self._authority_state(conn, job_id)
            old_generation_id = authority_state[
                "current_authority_generation_id"
            ]
            old_generation = self._read_authority_generation_in_transaction(
                conn, job_id, old_generation_id
            )
            self._assert_upstream_not_regressed(
                old_generation.manifest, canonical_manifest
            )
            duplicate = conn.execute(
                """
                SELECT generation_id FROM authority_generations
                WHERE job_id = ? AND manifest_hash = ?
                """,
                (job_id, manifest_hash),
            ).fetchone()
            if duplicate is not None:
                raise StateConflictError(
                    f"authority manifest already registered as {duplicate['generation_id']!r}"
                )

            sequence = authority_state["authority_generation_high_watermark"] + 1
            new_generation_id = f"{job_id}:authority:{sequence:020d}"
            request_json = json.dumps(
                {
                    "change_kind": change_kind,
                    "expected_revision": expected_revision,
                    "from_generation_id": old_generation_id,
                    "job_id": job_id,
                    "manifest_hash": manifest_hash,
                    "reason": reason,
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            request_digest = hashlib.sha256(request_json.encode("utf-8")).hexdigest()
            rotation_id = f"rotation-{request_digest[:32]}"
            idempotency_key = f"authority-rotation:{request_digest}"
            if conn.execute(
                "SELECT 1 FROM rotation_transactions WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone() is not None:
                raise StateConflictError("authority rotation request was already committed")

            conn.execute(
                """
                INSERT INTO authority_generations (
                    generation_id, job_id, sequence, manifest_hash,
                    manifest_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    new_generation_id,
                    job_id,
                    sequence,
                    manifest_hash,
                    manifest_json,
                    now,
                ),
            )

            invalidated_artifact_ids: list[str] = []
            artifact_rows = conn.execute(
                """
                SELECT * FROM artifact_bindings
                WHERE job_id = ? ORDER BY created_at, artifact_id
                """,
                (job_id,),
            ).fetchall()
            for artifact_row in artifact_rows:
                binding = self._artifact_binding(artifact_row)
                if (binding.usable, binding.tombstoned) == (False, True):
                    continue
                if (binding.usable, binding.tombstoned) != (True, False):
                    raise AuthorityIntegrityError(
                        f"artifact binding {binding.artifact_id!r} has an invalid status"
                    )
                tombstone_hash = self._artifact_integrity_hash(
                    job_id=binding.job_id,
                    artifact_id=binding.artifact_id,
                    artifact_type=binding.artifact_type,
                    generation_id=binding.generation_id,
                    content_hash=binding.artifact_hash,
                    source_segment_ids=binding.source_segment_ids,
                    metadata_json=artifact_row["metadata_json"],
                    created_at=binding.created_at,
                    usable=False,
                    tombstoned=True,
                )
                cursor = conn.execute(
                    """
                    UPDATE artifact_bindings
                    SET usable = 0, tombstoned = 1, integrity_hash = ?
                    WHERE job_id = ? AND artifact_id = ?
                      AND usable = 1 AND tombstoned = 0 AND integrity_hash = ?
                    """,
                    (
                        tombstone_hash,
                        job_id,
                        binding.artifact_id,
                        binding.integrity_hash,
                    ),
                )
                if cursor.rowcount != 1:
                    raise StateConflictError(
                        f"artifact {binding.artifact_id!r} changed during rotation"
                    )
                invalidated_artifact_ids.append(binding.artifact_id)

            rotation_reason = (
                f"authority rotation {rotation_id}: {change_kind}: {reason}"
            )
            paid_rows = conn.execute(
                """
                SELECT * FROM paid_outbox
                WHERE job_id = ?
                  AND status IN ('PENDING', 'CLAIMED', 'DISPATCHING')
                ORDER BY created_at, intent_id
                """,
                (job_id,),
            ).fetchall()
            quarantined_intent_ids: list[str] = []
            reconciliation_intent_ids: list[str] = []
            for paid_row in paid_rows:
                if paid_row["status"] in {"PENDING", "CLAIMED"}:
                    if paid_row["provider_receipt_ref"] is not None:
                        raise AuthorityIntegrityError(
                            f"undispatched paid intent {paid_row['intent_id']!r} has a receipt"
                        )
                    cursor = conn.execute(
                        """
                        UPDATE paid_outbox
                        SET status = 'QUARANTINED', quarantine_reason = ?,
                            quarantined_at = ?, lease_owner = NULL,
                            lease_expires_at = NULL, updated_at = ?
                        WHERE intent_id = ? AND status IN ('PENDING', 'CLAIMED')
                          AND provider_receipt_ref IS NULL
                        """,
                        (rotation_reason, now, now, paid_row["intent_id"]),
                    )
                    if cursor.rowcount != 1:
                        raise StateConflictError(
                            f"paid intent {paid_row['intent_id']!r} changed during rotation"
                        )
                    quarantined_intent_ids.append(paid_row["intent_id"])
                    continue
                reconciliation_reason = (
                    f"{rotation_reason}; provider receipt reconciliation required"
                )
                cursor = conn.execute(
                    """
                    UPDATE paid_outbox
                    SET status = 'RECONCILIATION_REQUIRED',
                        quarantine_reason = ?, updated_at = ?
                    WHERE intent_id = ? AND status = 'DISPATCHING'
                    """,
                    (reconciliation_reason, now, paid_row["intent_id"]),
                )
                if cursor.rowcount != 1:
                    raise StateConflictError(
                        f"paid intent {paid_row['intent_id']!r} changed during rotation"
                    )
                reconciliation_intent_ids.append(paid_row["intent_id"])

            try:
                job_payload = json.loads(job["payload_json"])
            except (TypeError, json.JSONDecodeError) as error:
                raise AuthorityIntegrityError(
                    f"job {job_id!r} payload is invalid"
                ) from error
            if not isinstance(job_payload, dict):
                raise AuthorityIntegrityError(f"job {job_id!r} payload is invalid")

            for field in (
                "blocking_issues",
                "director_plan",
                "final_review_approved_at",
                "final_review_approved_by",
                "final_review_note",
                "form_qa",
                "form_qa_binding",
                "form_qa_run_id",
                "manual_review_required",
                "paid_call_confirmation",
                "paid_call_confirmation_ledger",
                "production_plan",
                "provider_outbox",
                "render",
                "render_plan",
                "review_package",
            ):
                job_payload.pop(field, None)
            if change_kind == "content":
                status = "FORM_SELECTION_REQUIRED"
                state = "awaiting_form_selection"
                for field in (
                    "form_asset_revalidation",
                    "form_candidates",
                    "form_preview",
                    "form_selection",
                    "style_candidates",
                    "style_preview",
                    "style_selection",
                ):
                    job_payload.pop(field, None)
            else:
                status = "FORM_ASSET_REVALIDATION_REQUIRED"
                state = "awaiting_form_asset_revalidation"
                job_payload["form_asset_revalidation"] = {
                    "change_kind": change_kind,
                    "from_generation_id": old_generation_id,
                    "required": True,
                    "to_generation_id": new_generation_id,
                }
            new_revision = expected_revision + 1
            job_payload.update(
                {
                    "authority_generation_id": new_generation_id,
                    "authority_rotation": {
                        "change_kind": change_kind,
                        "from_generation_id": old_generation_id,
                        "new_generation_id": new_generation_id,
                        "reason": reason,
                        "rotated_at": now,
                        "rotation_id": rotation_id,
                        "to_generation_id": new_generation_id,
                    },
                    "publish_allowed": False,
                    "resume_stage": status,
                    "stage": status,
                    "state": state,
                    "status_revision": new_revision,
                }
            )
            _canonical_job_payload, job_payload_json = self._strict_json_object(
                job_payload, label="rotation job payload"
            )
            rotation_payload = {
                "change_kind": change_kind,
                "from_generation_id": old_generation_id,
                "invalidated_artifact_ids": invalidated_artifact_ids,
                "manifest_hash": manifest_hash,
                "quarantined_intent_ids": quarantined_intent_ids,
                "reason": reason,
                "reconciliation_intent_ids": reconciliation_intent_ids,
                "status": status,
                "to_generation_id": new_generation_id,
            }
            _canonical_rotation_payload, rotation_payload_json = (
                self._strict_json_object(
                    rotation_payload, label="rotation transaction payload"
                )
            )

            cursor = conn.execute(
                """
                UPDATE jobs
                SET status = ?, status_revision = ?, publish_allowed = 0,
                    payload_json = ?, authority_generation_high_watermark = ?,
                    current_authority_generation_id = ?, updated_at = ?
                WHERE job_id = ? AND status_revision = ?
                  AND authority_generation_high_watermark = ?
                  AND current_authority_generation_id = ?
                """,
                (
                    status,
                    new_revision,
                    job_payload_json,
                    sequence,
                    new_generation_id,
                    now,
                    job_id,
                    expected_revision,
                    sequence - 1,
                    old_generation_id,
                ),
            )
            if cursor.rowcount != 1:
                raise StateConflictError(
                    f"job {job_id!r} changed during authority rotation"
                )
            conn.execute(
                """
                INSERT INTO rotation_transactions (
                    rotation_id, job_id, from_generation_id, to_generation_id,
                    idempotency_key, status, status_revision, payload_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'COMMITTED', ?, ?, ?, ?)
                """,
                (
                    rotation_id,
                    job_id,
                    old_generation_id,
                    new_generation_id,
                    idempotency_key,
                    new_revision,
                    rotation_payload_json,
                    now,
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO audit_events (
                    job_id, event_type, from_status, to_status,
                    from_revision, to_revision, payload_json, created_at
                ) VALUES (?, 'AUTHORITY_ROTATED', ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    job["status"],
                    status,
                    expected_revision,
                    new_revision,
                    rotation_payload_json,
                    now,
                ),
            )

        return RotationResult(
            rotation_id=rotation_id,
            job_id=job_id,
            old_generation_id=old_generation_id,
            new_generation_id=new_generation_id,
            change_kind=change_kind,
            status=status,
            status_revision=new_revision,
            reason=reason,
            manifest_hash=manifest_hash,
            invalidated_artifact_ids=tuple(invalidated_artifact_ids),
            quarantined_intent_ids=tuple(quarantined_intent_ids),
            reconciliation_intent_ids=tuple(reconciliation_intent_ids),
            created_at=now,
        )

    def read_authority_generation(
        self, job_id: str, generation_id: str
    ) -> AuthorityGeneration:
        if not generation_id.startswith(f"{job_id}:authority:"):
            raise KeyError(generation_id)
        with self._connect() as conn:
            self._authority_state(conn, job_id)
            return self._read_authority_generation_in_transaction(
                conn, job_id, generation_id
            )

    def _read_authority_generation_in_transaction(
        self, conn: sqlite3.Connection, job_id: str, generation_id: str
    ) -> AuthorityGeneration:
        row = conn.execute(
            "SELECT * FROM authority_generations WHERE generation_id = ?",
            (generation_id,),
        ).fetchone()
        if row is None:
            raise KeyError(generation_id)
        if row["job_id"] != job_id:
            raise AuthorityIntegrityError(
                f"generation {generation_id!r} does not belong to job {job_id!r}"
            )
        return self._authority_generation(row)

    def current_authority_generation(self, job_id: str) -> AuthorityGeneration:
        with self._connect() as conn:
            state = self._authority_state(conn, job_id)
            generation_id = state["current_authority_generation_id"]
            return self._read_authority_generation_in_transaction(
                conn, job_id, generation_id
            )

    def assert_current_generation(
        self, job_id: str, generation_id: str
    ) -> AuthorityGeneration:
        with self._connect() as conn:
            return self._assert_current_generation_in_transaction(
                conn, job_id, generation_id
            )

    def _assert_current_generation_in_transaction(
        self,
        conn: sqlite3.Connection,
        job_id: str,
        generation_id: str,
    ) -> AuthorityGeneration:
        try:
            state = self._authority_state(conn, job_id)
        except KeyError as error:
            raise StaleAuthorityError(
                f"job {job_id!r} has no current authority generation"
            ) from error
        current_id = state["current_authority_generation_id"]
        if current_id != generation_id:
            raise StaleAuthorityError(
                f"generation {generation_id!r} is not current for job {job_id!r}"
            )
        row = conn.execute(
            "SELECT * FROM authority_generations WHERE generation_id = ?",
            (generation_id,),
        ).fetchone()
        if row is None or row["job_id"] != job_id:
            raise AuthorityIntegrityError(
                f"job {job_id!r} current authority row is invalid"
            )
        return self._authority_generation(row)

    def bind_artifact(
        self,
        job_id: str,
        *,
        artifact_id: str,
        artifact_type: str,
        generation_id: str,
        content_hash: str,
        source_segment_ids: tuple[str, ...],
    ) -> ArtifactBinding:
        if not isinstance(artifact_id, str) or not artifact_id.strip():
            raise ValueError("artifact_id must be a non-empty string")
        if not isinstance(artifact_type, str) or not artifact_type.strip():
            raise ValueError("artifact_type must be a non-empty string")
        if not isinstance(content_hash, str) or not content_hash.strip():
            raise ValueError("content_hash must be a non-empty string")

        now = _utc_now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._assert_current_generation_in_transaction(
                conn, job_id, generation_id
            )
            source_ids = self._canonical_source_segment_ids(
                artifact_type, source_segment_ids
            )
            existing = conn.execute(
                """
                SELECT * FROM artifact_bindings
                WHERE job_id = ? AND artifact_id = ?
                """,
                (job_id, artifact_id),
            ).fetchone()
            if existing is not None:
                binding = self._read_artifact_binding_in_transaction(
                    conn, job_id, artifact_id
                )
                if (
                    binding.job_id != job_id
                    or binding.generation_id != generation_id
                    or binding.artifact_type != artifact_type
                    or binding.artifact_hash != content_hash
                    or binding.source_segment_ids != source_ids
                ):
                    raise StateConflictError(
                        f"artifact {artifact_id!r} is already bound immutably"
                    )
                return binding

            metadata_json = "{}"
            source_json = json.dumps(list(source_ids), separators=(",", ":"))
            integrity_hash = self._artifact_integrity_hash(
                job_id=job_id,
                artifact_id=artifact_id,
                artifact_type=artifact_type,
                generation_id=generation_id,
                content_hash=content_hash,
                source_segment_ids=source_ids,
                metadata_json=metadata_json,
                created_at=now,
                usable=True,
                tombstoned=False,
            )
            conn.execute(
                """
                INSERT INTO artifact_bindings (
                    artifact_id, job_id, generation_id, artifact_type,
                    artifact_hash, metadata_json, source_segment_ids_json,
                    usable, tombstoned, created_at, integrity_hash
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, 0, ?, ?)
                """,
                (
                    artifact_id,
                    job_id,
                    generation_id,
                    artifact_type,
                    content_hash,
                    metadata_json,
                    source_json,
                    now,
                    integrity_hash,
                ),
            )
            row = conn.execute(
                """
                SELECT * FROM artifact_bindings
                WHERE job_id = ? AND artifact_id = ?
                """,
                (job_id, artifact_id),
            ).fetchone()
            return self._artifact_binding(row)

    def read_artifact_binding(
        self, job_id: str, artifact_id: str
    ) -> ArtifactBinding:
        with self._connect() as conn:
            return self._read_artifact_binding_in_transaction(
                conn, job_id, artifact_id
            )

    def list_usable_artifacts(self, job_id: str) -> list[ArtifactBinding]:
        with self._connect() as conn:
            job = conn.execute(
                "SELECT current_authority_generation_id FROM jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if job is None:
                raise KeyError(job_id)
            generation_id = job["current_authority_generation_id"]
            if generation_id is None:
                return []
            self._assert_current_generation_in_transaction(
                conn, job_id, generation_id
            )
            rows = conn.execute(
                """
                SELECT artifact_id FROM artifact_bindings
                WHERE job_id = ? AND generation_id = ?
                  AND usable = 1 AND tombstoned = 0
                ORDER BY created_at, artifact_id
                """,
                (job_id, generation_id),
            ).fetchall()
            return [
                self._read_artifact_binding_in_transaction(
                    conn, job_id, row["artifact_id"]
                )
                for row in rows
            ]

    def assert_artifact_usable(
        self,
        job_id: str,
        artifact_id: str,
        *,
        generation_id: str,
        content_hash: str,
        source_segment_ids: tuple[str, ...],
        expected_artifact_type: str | None = None,
    ) -> None:
        source_ids = self._canonical_source_segment_ids(
            "artifact", source_segment_ids
        )
        with self._connect() as conn:
            binding = self._read_artifact_binding_in_transaction(
                conn, job_id, artifact_id
            )
            self._assert_current_generation_in_transaction(
                conn, job_id, generation_id
            )
            if (
                binding.generation_id != generation_id
                or binding.artifact_hash != content_hash
                or binding.source_segment_ids != source_ids
                or (
                    expected_artifact_type is not None
                    and binding.artifact_type != expected_artifact_type
                )
            ):
                raise StaleAuthorityError(
                    f"artifact {artifact_id!r} no longer matches its binding"
                )
            if not binding.usable or binding.tombstoned:
                raise StaleAuthorityError(
                    f"artifact {artifact_id!r} is not usable"
                )

    def _read_artifact_binding_in_transaction(
        self, conn: sqlite3.Connection, job_id: str, artifact_id: str
    ) -> ArtifactBinding:
        row = conn.execute(
            """
            SELECT * FROM artifact_bindings
            WHERE job_id = ? AND artifact_id = ?
            """,
            (job_id, artifact_id),
        ).fetchone()
        if row is None:
            other_job = conn.execute(
                "SELECT job_id FROM artifact_bindings WHERE artifact_id = ? LIMIT 1",
                (artifact_id,),
            ).fetchone()
            if other_job is not None:
                raise StaleAuthorityError(
                    f"artifact {artifact_id!r} does not belong to job {job_id!r}"
                )
            raise KeyError(artifact_id)
        binding = self._artifact_binding(row)
        generation = conn.execute(
            "SELECT * FROM authority_generations WHERE generation_id = ?",
            (binding.generation_id,),
        ).fetchone()
        if generation is None or generation["job_id"] != job_id:
            raise AuthorityIntegrityError(
                f"artifact binding {artifact_id!r} references an invalid generation"
            )
        self._authority_generation(generation)
        return binding

    @staticmethod
    def _canonical_source_segment_ids(
        artifact_type: str, source_segment_ids: tuple[str, ...]
    ) -> tuple[str, ...]:
        if not isinstance(source_segment_ids, tuple):
            raise ValueError("source_segment_ids must be a tuple of IDs")
        if artifact_type in {"director_plan", "render_plan"} and not source_segment_ids:
            raise ValueError(f"{artifact_type} source_segment_ids must not be empty")
        if any(
            not isinstance(value, str)
            or not value
            or value.strip() != value
            for value in source_segment_ids
        ):
            raise ValueError("source_segment_ids must contain valid non-empty IDs")
        return tuple(sorted(set(source_segment_ids)))

    @classmethod
    def _artifact_binding(cls, row: sqlite3.Row) -> ArtifactBinding:
        try:
            metadata = json.loads(row["metadata_json"])
            source_segment_ids = json.loads(row["source_segment_ids_json"])
            if not isinstance(metadata, dict) or not isinstance(
                source_segment_ids, list
            ):
                raise ValueError
            canonical_sources = cls._canonical_source_segment_ids(
                row["artifact_type"], tuple(source_segment_ids)
            )
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
            raise AuthorityIntegrityError(
                f"artifact binding {row['artifact_id']!r} is invalid"
            ) from error
        expected_integrity_hash = cls._artifact_integrity_hash(
            job_id=row["job_id"],
            artifact_id=row["artifact_id"],
            artifact_type=row["artifact_type"],
            generation_id=row["generation_id"],
            content_hash=row["artifact_hash"],
            source_segment_ids=canonical_sources,
            metadata_json=json.dumps(metadata, sort_keys=True, separators=(",", ":")),
            created_at=row["created_at"],
            usable=bool(row["usable"]),
            tombstoned=bool(row["tombstoned"]),
        )
        if (
            row["usable"] not in (0, 1)
            or row["tombstoned"] not in (0, 1)
            or json.dumps(list(canonical_sources), separators=(",", ":"))
            != row["source_segment_ids_json"]
            or json.dumps(metadata, sort_keys=True, separators=(",", ":"))
            != row["metadata_json"]
            or not isinstance(row["artifact_hash"], str)
            or not row["artifact_hash"].strip()
            or row["metadata_json"] != "{}"
            or row["integrity_hash"] != expected_integrity_hash
        ):
            raise AuthorityIntegrityError(
                f"artifact binding {row['artifact_id']!r} failed integrity checks"
            )
        return ArtifactBinding(
            artifact_id=row["artifact_id"],
            job_id=row["job_id"],
            generation_id=row["generation_id"],
            artifact_type=row["artifact_type"],
            artifact_hash=row["artifact_hash"],
            created_at=row["created_at"],
            metadata=metadata,
            source_segment_ids=canonical_sources,
            usable=bool(row["usable"]),
            tombstoned=bool(row["tombstoned"]),
            integrity_hash=row["integrity_hash"],
        )

    @staticmethod
    def _artifact_integrity_hash(
        *,
        job_id: str,
        artifact_id: str,
        artifact_type: str,
        generation_id: str,
        content_hash: str,
        source_segment_ids: tuple[str, ...],
        metadata_json: str,
        created_at: str,
        usable: bool,
        tombstoned: bool,
    ) -> str:
        payload = json.dumps(
            {
                "artifact_id": artifact_id,
                "artifact_type": artifact_type,
                "content_hash": content_hash,
                "created_at": created_at,
                "generation_id": generation_id,
                "job_id": job_id,
                "metadata": json.loads(metadata_json),
                "source_segment_ids": list(source_segment_ids),
                "tombstoned": tombstoned,
                "usable": usable,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def generation_high_watermark(self, job_id: str) -> str:
        with self._connect() as conn:
            state = self._authority_state(conn, job_id)
        sequence = state["authority_generation_high_watermark"]
        return f"{job_id}:authority:{sequence:020d}"

    @staticmethod
    def _authority_state(conn: sqlite3.Connection, job_id: str) -> sqlite3.Row:
        state = conn.execute(
            """
            SELECT j.authority_generation_high_watermark,
                   j.current_authority_generation_id,
                   COALESCE(MAX(g.sequence), 0) AS max_sequence,
                   current.sequence AS current_sequence
            FROM jobs AS j
            LEFT JOIN authority_generations AS g ON g.job_id = j.job_id
            LEFT JOIN authority_generations AS current
              ON current.generation_id = j.current_authority_generation_id
             AND current.job_id = j.job_id
            WHERE j.job_id = ?
            GROUP BY j.job_id
            """,
            (job_id,),
        ).fetchone()
        if state is None:
            raise KeyError(job_id)
        watermark = state["authority_generation_high_watermark"]
        if watermark == 0 and state["max_sequence"] == 0:
            if state["current_authority_generation_id"] is None:
                raise KeyError(f"job {job_id!r} has no authority generation")
            raise AuthorityIntegrityError(f"job {job_id!r} authority state is invalid")
        if (
            watermark != state["max_sequence"]
            or state["current_authority_generation_id"] is None
            or state["current_sequence"] != watermark
        ):
            raise AuthorityIntegrityError(f"job {job_id!r} authority state is invalid")
        return state

    @staticmethod
    def _canonical_manifest(
        manifest: AuthorityManifest,
    ) -> tuple[AuthorityManifest, str, str]:
        if not isinstance(manifest.ip_profile_version, str) or not manifest.ip_profile_version:
            raise ValueError("ip_profile_version must be a non-empty string")
        if manifest.ip_profile_version.strip() != manifest.ip_profile_version:
            raise ValueError("ip_profile_version must not contain outer whitespace")
        FormStateStore._version_token(
            manifest.ip_profile_version, "ip_profile_version"
        )

        normalized: dict[str, tuple[str, ...]] = {}
        for field in ("fact_asset_ids", "authorization_refs", "upstream_refs"):
            values = getattr(manifest, field)
            if not isinstance(values, tuple):
                raise ValueError(f"{field} must be a tuple of IDs")
            if field == "upstream_refs" and not values:
                raise ValueError("upstream_refs must not be empty")
            if any(
                not isinstance(value, str)
                or not value
                or value.strip() != value
                for value in values
            ):
                raise ValueError(f"{field} must contain valid non-empty IDs")
            normalized[field] = tuple(sorted(set(values)))

        FormStateStore._versioned_ref_map(
            normalized["upstream_refs"], "upstream_refs"
        )

        canonical = AuthorityManifest(
            ip_profile_version=manifest.ip_profile_version,
            fact_asset_ids=normalized["fact_asset_ids"],
            authorization_refs=normalized["authorization_refs"],
            upstream_refs=normalized["upstream_refs"],
        )
        payload = {
            "ip_profile_version": canonical.ip_profile_version,
            "fact_asset_ids": list(canonical.fact_asset_ids),
            "authorization_refs": list(canonical.authorization_refs),
            "upstream_refs": list(canonical.upstream_refs),
        }
        manifest_json = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        manifest_hash = hashlib.sha256(manifest_json.encode("utf-8")).hexdigest()
        return canonical, manifest_json, manifest_hash

    @staticmethod
    def _version_token(value: str, field: str) -> tuple[str, int]:
        match = re.fullmatch(r"(.+?)-(?:v)?([0-9]+)", value)
        if match is None:
            raise ValueError(
                f"{field} must use a stable namespace and numeric version token"
            )
        return match.group(1), int(match.group(2))

    @classmethod
    def _versioned_ref_map(
        cls, values: tuple[str, ...], field: str
    ) -> dict[str, int]:
        versions: dict[str, int] = {}
        for value in values:
            namespace, version = cls._version_token(value, field)
            if namespace in versions:
                raise ValueError(f"{field} contains duplicate namespace {namespace!r}")
            versions[namespace] = version
        return versions

    @classmethod
    def _assert_upstream_not_regressed(
        cls, current: AuthorityManifest, proposed: AuthorityManifest
    ) -> None:
        current_ip_namespace, current_ip_version = cls._version_token(
            current.ip_profile_version, "ip_profile_version"
        )
        proposed_ip_namespace, proposed_ip_version = cls._version_token(
            proposed.ip_profile_version, "ip_profile_version"
        )
        if proposed_ip_namespace != current_ip_namespace:
            raise ValueError("ip_profile_version namespace cannot change")
        if proposed_ip_version < current_ip_version:
            raise ValueError("ip_profile_version rollback is not allowed")

        current_refs = cls._versioned_ref_map(
            current.upstream_refs, "upstream_refs"
        )
        proposed_refs = cls._versioned_ref_map(
            proposed.upstream_refs, "upstream_refs"
        )
        if proposed_refs.keys() != current_refs.keys():
            raise ValueError("upstream_refs namespace set cannot change")
        if any(
            proposed_refs[namespace] < version
            for namespace, version in current_refs.items()
        ):
            raise ValueError("upstream_refs version rollback is not allowed")

    @classmethod
    def _authority_generation(cls, row: sqlite3.Row) -> AuthorityGeneration:
        try:
            payload = json.loads(row["manifest_json"])
            if not isinstance(payload, dict) or set(payload) != {
                "ip_profile_version",
                "fact_asset_ids",
                "authorization_refs",
                "upstream_refs",
            }:
                raise ValueError("manifest fields do not match contract")
            manifest = AuthorityManifest(
                ip_profile_version=payload["ip_profile_version"],
                fact_asset_ids=tuple(payload["fact_asset_ids"]),
                authorization_refs=tuple(payload["authorization_refs"]),
                upstream_refs=tuple(payload["upstream_refs"]),
            )
            canonical, manifest_json, manifest_hash = cls._canonical_manifest(manifest)
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
            raise AuthorityIntegrityError("stored authority manifest is invalid") from error
        expected_id = f"{row['job_id']}:authority:{row['sequence']:020d}"
        if (
            row["generation_id"] != expected_id
            or row["manifest_json"] != manifest_json
            or row["manifest_hash"] != manifest_hash
        ):
            raise AuthorityIntegrityError(
                f"authority generation {row['generation_id']!r} failed integrity checks"
            )
        return AuthorityGeneration(
            generation_id=row["generation_id"],
            job_id=row["job_id"],
            sequence=row["sequence"],
            manifest=canonical,
            manifest_hash=manifest_hash,
            created_at=row["created_at"],
        )

    @staticmethod
    def _validate_strict_json(value: Any) -> None:
        if value is None or isinstance(value, (str, bool, int)):
            return
        if isinstance(value, float):
            if not math.isfinite(value):
                raise ValueError("non-finite number")
            return
        if isinstance(value, list):
            for item in value:
                FormStateStore._validate_strict_json(item)
            return
        if isinstance(value, dict):
            if any(not isinstance(key, str) for key in value):
                raise ValueError("object keys must be strings")
            for item in value.values():
                FormStateStore._validate_strict_json(item)
            return
        raise ValueError("value is not JSON-like")

    @classmethod
    def _strict_json_object(
        cls, payload: Mapping[str, Any], *, label: str
    ) -> tuple[dict[str, Any], str]:
        if not isinstance(payload, dict):
            raise ValueError(f"{label} must be strict JSON")
        try:
            cls._validate_strict_json(payload)
            payload_json = json.dumps(
                payload,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            )
            canonical_payload = json.loads(payload_json)
        except (OverflowError, TypeError, ValueError, json.JSONDecodeError) as error:
            raise ValueError(f"{label} must be strict JSON") from error
        return canonical_payload, payload_json

    @classmethod
    def _canonical_paid_payload(
        cls, payload: Mapping[str, Any]
    ) -> tuple[dict[str, Any], str, str]:
        canonical_payload, payload_json = cls._strict_json_object(
            payload, label="paid payload"
        )
        payload_hash = "sha256:" + hashlib.sha256(
            payload_json.encode("utf-8")
        ).hexdigest()
        return canonical_payload, payload_json, payload_hash

    @staticmethod
    def _required_paid_text(value: str, field: str) -> str:
        if not isinstance(value, str) or not value or value.strip() != value:
            raise ValueError(f"{field} must be a non-empty trimmed string")
        return value

    @staticmethod
    def _job_at_revision(
        conn: sqlite3.Connection, job_id: str, expected_revision: int
    ) -> sqlite3.Row:
        row = conn.execute(
            "SELECT * FROM jobs WHERE job_id = ?", (job_id,)
        ).fetchone()
        if row is None:
            raise KeyError(job_id)
        if row["status_revision"] != expected_revision:
            raise StateConflictError(
                f"job {job_id!r} is not at revision {expected_revision}"
            )
        return row

    @staticmethod
    def _direct_manifest_registration_is_safe(
        conn: sqlite3.Connection, job: sqlite3.Row
    ) -> bool:
        if job["status"] != "CREATED" or job["publish_allowed"] != 0:
            return False
        for table in ("artifact_bindings", "paid_outbox"):
            if conn.execute(
                f"SELECT 1 FROM {table} WHERE job_id = ? LIMIT 1",
                (job["job_id"],),
            ).fetchone() is not None:
                return False
        try:
            payload = json.loads(job["payload_json"])
        except (TypeError, json.JSONDecodeError):
            return False
        return isinstance(payload, dict) and payload == {}

    @classmethod
    def _cas_paid_audit(
        cls,
        conn: sqlite3.Connection,
        job: sqlite3.Row,
        *,
        event_type: str,
        event_payload: Mapping[str, Any],
        now: str,
    ) -> JobSnapshot:
        _canonical_payload, payload_json = cls._strict_json_object(
            dict(event_payload), label="paid audit payload"
        )
        cursor = conn.execute(
            """
            UPDATE jobs
            SET status_revision = status_revision + 1, updated_at = ?
            WHERE job_id = ? AND status_revision = ?
            """,
            (now, job["job_id"], job["status_revision"]),
        )
        if cursor.rowcount != 1:
            raise StateConflictError(
                f"job {job['job_id']!r} is not at revision {job['status_revision']}"
            )
        conn.execute(
            """
            INSERT INTO audit_events (
                job_id, event_type, from_status, to_status,
                from_revision, to_revision, payload_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job["job_id"],
                event_type,
                job["status"],
                job["status"],
                job["status_revision"],
                job["status_revision"] + 1,
                payload_json,
                now,
            ),
        )
        updated = conn.execute(
            "SELECT * FROM jobs WHERE job_id = ?", (job["job_id"],)
        ).fetchone()
        return cls._snapshot(updated)

    @staticmethod
    def _form_is_confirmed(job: sqlite3.Row) -> bool:
        try:
            payload = json.loads(job["payload_json"])
        except (TypeError, json.JSONDecodeError):
            return False
        selection = payload.get("form_selection") if isinstance(payload, dict) else None
        if not isinstance(selection, dict) or not selection:
            return False
        return job["status"] == "FORM_CONFIRMED" or any(
            payload.get(field) == "FORM_CONFIRMED"
            for field in ("stage", "resume_stage")
        )

    @classmethod
    def _paid_intent(cls, row: sqlite3.Row) -> PaidCallIntent:
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, json.JSONDecodeError) as error:
            raise AuthorityIntegrityError(
                f"paid intent {row['intent_id']!r} payload is invalid"
            ) from error
        if not isinstance(payload, dict):
            raise AuthorityIntegrityError(
                f"paid intent {row['intent_id']!r} payload is invalid"
            )
        return PaidCallIntent(
            intent_id=row["intent_id"],
            job_id=row["job_id"],
            generation_id=row["generation_id"],
            operation=row["operation"],
            provider=row["provider"],
            idempotency_key=row["idempotency_key"],
            request_hash=row["request_hash"],
            payload_hash=row["payload_hash"],
            artifact_id=row["artifact_id"] or "",
            artifact_hash=row["artifact_hash"] or "",
            status=row["status"],
            payload=payload,
            lease_owner=row["lease_owner"],
            lease_expires_at=row["lease_expires_at"],
            provider_receipt_ref=row["provider_receipt_ref"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            claimed_at=row["claimed_at"],
            receipt_recorded_at=row["receipt_recorded_at"],
            quarantined_at=row["quarantined_at"],
            quarantine_reason=row["quarantine_reason"],
        )

    @classmethod
    def _paid_stale_reason(
        cls, conn: sqlite3.Connection, row: sqlite3.Row, job: sqlite3.Row
    ) -> str | None:
        if not cls._form_is_confirmed(job):
            return "form confirmation is no longer current"
        if row["request_hash"] != row["payload_hash"]:
            return "request hash compatibility mirror changed"
        if job["current_authority_generation_id"] != row["generation_id"]:
            return "authority generation is stale"
        artifact = conn.execute(
            "SELECT * FROM artifact_bindings WHERE job_id = ? AND artifact_id = ?",
            (row["job_id"], row["artifact_id"]),
        ).fetchone()
        if artifact is None:
            return "artifact binding is missing"
        try:
            binding = cls._artifact_binding(artifact)
        except AuthorityIntegrityError:
            return "artifact binding integrity changed"
        if (
            binding.generation_id != row["generation_id"]
            or binding.artifact_hash != row["artifact_hash"]
            or not binding.usable
            or binding.tombstoned
        ):
            return "artifact binding changed"
        try:
            _payload, _payload_json, computed_hash = cls._canonical_paid_payload(
                json.loads(row["payload_json"])
            )
        except (AuthorityIntegrityError, TypeError, ValueError, json.JSONDecodeError):
            return "paid payload is invalid"
        if computed_hash != row["payload_hash"]:
            return "paid payload hash is stale"
        return None

    @classmethod
    def _quarantine_paid_row(
        cls,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        job: sqlite3.Row,
        *,
        reason: str,
        now: str,
    ) -> JobSnapshot:
        conn.execute(
            """
            UPDATE paid_outbox
            SET status = 'QUARANTINED', quarantine_reason = ?,
                quarantined_at = ?, lease_owner = NULL,
                lease_expires_at = NULL, updated_at = ?
            WHERE intent_id = ? AND provider_receipt_ref IS NULL
            """,
            (reason, now, now, row["intent_id"]),
        )
        return cls._cas_paid_audit(
            conn,
            job,
            event_type="PAID_INTENT_QUARANTINED",
            event_payload={"intent_id": row["intent_id"], "reason": reason},
            now=now,
        )

    def create_paid_intent(
        self,
        *,
        job_id: str,
        generation_id: str,
        operation: str,
        provider: str,
        idempotency_key: str,
        payload_hash: str,
        artifact_id: str,
        artifact_hash: str,
        payload: Mapping[str, Any],
        expected_revision: int,
    ) -> tuple[PaidCallIntent, JobSnapshot]:
        operation = self._required_paid_text(operation, "operation")
        provider = self._required_paid_text(provider, "provider")
        idempotency_key = self._required_paid_text(
            idempotency_key, "idempotency_key"
        )
        artifact_id = self._required_paid_text(artifact_id, "artifact_id")
        artifact_hash = self._required_paid_text(artifact_hash, "artifact_hash")
        payload_hash = self._required_paid_text(payload_hash, "payload_hash")
        canonical_payload, payload_json, computed_hash = self._canonical_paid_payload(
            payload
        )
        if payload_hash != computed_hash:
            raise ValueError("payload_hash does not match the canonical paid payload")
        now = _utc_now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            job = self._job_at_revision(conn, job_id, expected_revision)
            if not self._form_is_confirmed(job):
                raise InvalidTransitionError(
                    "paid intent requires a currently confirmed form"
                )
            self._assert_current_generation_in_transaction(
                conn, job_id, generation_id
            )
            try:
                binding = self._read_artifact_binding_in_transaction(
                    conn, job_id, artifact_id
                )
            except KeyError as error:
                raise StaleAuthorityError(
                    f"artifact {artifact_id!r} is not bound"
                ) from error
            if (
                binding.generation_id != generation_id
                or binding.artifact_hash != artifact_hash
                or not binding.usable
                or binding.tombstoned
            ):
                raise StaleAuthorityError(
                    f"artifact {artifact_id!r} does not exactly match the current binding"
                )
            existing = conn.execute(
                "SELECT * FROM paid_outbox WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            identity = (
                job_id,
                generation_id,
                operation,
                provider,
                payload_hash,
                payload_hash,
                artifact_id,
                artifact_hash,
                payload_json,
            )
            if existing is not None:
                existing_identity = tuple(
                    existing[field]
                    for field in (
                        "job_id",
                        "generation_id",
                        "operation",
                        "provider",
                        "request_hash",
                        "payload_hash",
                        "artifact_id",
                        "artifact_hash",
                        "payload_json",
                    )
                )
                if existing_identity != identity:
                    raise StateConflictError(
                        f"idempotency key {idempotency_key!r} is bound to another paid intent"
                    )
                return self._paid_intent(existing), self._snapshot(job)
            intent_id = "paid-" + hashlib.sha256(
                idempotency_key.encode("utf-8")
            ).hexdigest()[:32]
            conn.execute(
                """
                INSERT INTO paid_outbox (
                    intent_id, job_id, generation_id, operation, provider,
                    idempotency_key, request_hash, payload_hash, artifact_id,
                    artifact_hash, status, payload_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?, ?)
                """,
                (
                    intent_id,
                    job_id,
                    generation_id,
                    operation,
                    provider,
                    idempotency_key,
                    payload_hash,
                    payload_hash,
                    artifact_id,
                    artifact_hash,
                    payload_json,
                    now,
                    now,
                ),
            )
            snapshot = self._cas_paid_audit(
                conn,
                job,
                event_type="PAID_INTENT_CREATED",
                event_payload={
                    "intent_id": intent_id,
                    "operation": operation,
                    "provider": provider,
                    "idempotency_key": idempotency_key,
                },
                now=now,
            )
            row = conn.execute(
                "SELECT * FROM paid_outbox WHERE intent_id = ?", (intent_id,)
            ).fetchone()
        return self._paid_intent(row), snapshot

    def read_paid_intent(self, intent_id: str) -> PaidCallIntent:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM paid_outbox WHERE intent_id = ?", (intent_id,)
            ).fetchone()
        if row is None:
            raise KeyError(intent_id)
        return self._paid_intent(row)

    def list_paid_intents(self, job_id: str) -> list[PaidCallIntent]:
        with self._connect() as conn:
            if conn.execute(
                "SELECT 1 FROM jobs WHERE job_id = ?", (job_id,)
            ).fetchone() is None:
                raise KeyError(job_id)
            rows = conn.execute(
                """
                SELECT * FROM paid_outbox
                WHERE job_id = ? ORDER BY created_at, intent_id
                """,
                (job_id,),
            ).fetchall()
        return [self._paid_intent(row) for row in rows]

    def claim_paid_intent(
        self,
        intent_id: str,
        *,
        lease_owner: str,
        expected_revision: int,
        lease_seconds: int = 300,
    ) -> tuple[PaidCallIntent, JobSnapshot] | None:
        lease_owner = self._required_paid_text(lease_owner, "lease_owner")
        if isinstance(lease_seconds, bool) or not isinstance(lease_seconds, int) or lease_seconds <= 0:
            raise ValueError("lease_seconds must be a positive integer")
        now_value = datetime.now(timezone.utc)
        now = now_value.isoformat()
        lease_expires_at = (now_value + timedelta(seconds=lease_seconds)).isoformat()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM paid_outbox WHERE intent_id = ?", (intent_id,)
            ).fetchone()
            if row is None:
                raise KeyError(intent_id)
            job = self._job_at_revision(
                conn, row["job_id"], expected_revision
            )
            if row["provider_receipt_ref"] is not None or row["status"] in {
                "RECEIPTED",
                "QUARANTINED",
            }:
                return None
            if row["status"] == "CLAIMED":
                try:
                    expires_at = datetime.fromisoformat(row["lease_expires_at"])
                except (TypeError, ValueError):
                    expires_at = datetime.min.replace(tzinfo=timezone.utc)
                if expires_at > now_value:
                    return None
            elif row["status"] != "PENDING":
                return None
            reason = self._paid_stale_reason(conn, row, job)
            if reason is not None:
                self._quarantine_paid_row(
                    conn, row, job, reason=reason, now=now
                )
                return None
            conn.execute(
                """
                UPDATE paid_outbox
                SET status = 'CLAIMED', lease_owner = ?, lease_expires_at = ?,
                    claimed_at = ?, updated_at = ?
                WHERE intent_id = ? AND provider_receipt_ref IS NULL
                """,
                (lease_owner, lease_expires_at, now, now, intent_id),
            )
            snapshot = self._cas_paid_audit(
                conn,
                job,
                event_type="PAID_INTENT_CLAIMED",
                event_payload={"intent_id": intent_id, "lease_owner": lease_owner},
                now=now,
            )
            claimed = conn.execute(
                "SELECT * FROM paid_outbox WHERE intent_id = ?", (intent_id,)
            ).fetchone()
        return self._paid_intent(claimed), snapshot

    def recheck_paid_intent(
        self,
        intent_id: str,
        *,
        lease_owner: str,
        expected_revision: int,
    ) -> tuple[PaidCallIntent, JobSnapshot] | None:
        lease_owner = self._required_paid_text(lease_owner, "lease_owner")
        now_value = datetime.now(timezone.utc)
        now = now_value.isoformat()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM paid_outbox WHERE intent_id = ?", (intent_id,)
            ).fetchone()
            if row is None:
                raise KeyError(intent_id)
            job = self._job_at_revision(
                conn, row["job_id"], expected_revision
            )
            if row["status"] in {"DISPATCHING", "RECEIPTED", "QUARANTINED"}:
                return None
            reason = self._paid_stale_reason(conn, row, job)
            try:
                expires_at = datetime.fromisoformat(row["lease_expires_at"])
            except (TypeError, ValueError):
                expires_at = datetime.min.replace(tzinfo=timezone.utc)
            if row["status"] != "CLAIMED":
                reason = reason or "paid intent is not claimed"
            elif row["lease_owner"] != lease_owner:
                reason = reason or "paid intent lease was lost"
            elif expires_at <= now_value:
                reason = reason or "paid intent lease expired before provider dispatch"
            if reason is not None:
                if row["provider_receipt_ref"] is None and row["status"] != "QUARANTINED":
                    self._quarantine_paid_row(
                        conn, row, job, reason=reason, now=now
                    )
                return None
            conn.execute(
                """
                UPDATE paid_outbox
                SET status = 'DISPATCHING', updated_at = ?
                WHERE intent_id = ? AND status = 'CLAIMED'
                  AND lease_owner = ? AND provider_receipt_ref IS NULL
                """,
                (now, intent_id, lease_owner),
            )
            snapshot = self._cas_paid_audit(
                conn,
                job,
                event_type="PAID_INTENT_DISPATCHING",
                event_payload={"intent_id": intent_id, "lease_owner": lease_owner},
                now=now,
            )
            dispatching = conn.execute(
                "SELECT * FROM paid_outbox WHERE intent_id = ?", (intent_id,)
            ).fetchone()
            return self._paid_intent(dispatching), snapshot

    def acquire_paid_recovery_execution(
        self,
        intent_id: str,
        *,
        lease_owner: str,
        expected_revision: int,
        expected_generation_id: str,
        expected_provider: str,
        expected_idempotency_key: str,
    ) -> tuple[PaidCallIntent, JobSnapshot]:
        """Atomically consume the one provider execution right after mirror failure."""

        lease_owner = self._required_paid_text(lease_owner, "lease_owner")
        expected_generation_id = self._required_paid_text(
            expected_generation_id, "expected_generation_id"
        )
        expected_provider = self._required_paid_text(
            expected_provider, "expected_provider"
        )
        expected_idempotency_key = self._required_paid_text(
            expected_idempotency_key, "expected_idempotency_key"
        )
        now = _utc_now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM paid_outbox WHERE intent_id = ?", (intent_id,)
            ).fetchone()
            if row is None:
                raise KeyError(intent_id)
            job = self._job_at_revision(conn, row["job_id"], expected_revision)
            expected_identity = (
                expected_generation_id,
                lease_owner,
                expected_provider,
                expected_idempotency_key,
            )
            persisted_identity = (
                row["generation_id"],
                row["lease_owner"],
                row["provider"],
                row["idempotency_key"],
            )
            if persisted_identity != expected_identity:
                raise StateConflictError(
                    f"paid recovery identity changed for intent {intent_id!r}"
                )
            if row["status"] != "DISPATCHING" or row["provider_receipt_ref"] is not None:
                raise StateConflictError(
                    f"paid recovery execution right is unavailable for intent {intent_id!r}"
                )
            reason = self._paid_stale_reason(conn, row, job)
            if reason is not None:
                raise StaleAuthorityError(reason)
            cursor = conn.execute(
                """
                UPDATE paid_outbox
                SET status = 'RECONCILIATION_REQUIRED', quarantine_reason = ?,
                    updated_at = ?
                WHERE intent_id = ? AND status = 'DISPATCHING'
                  AND generation_id = ? AND lease_owner = ? AND provider = ?
                  AND idempotency_key = ? AND provider_receipt_ref IS NULL
                """,
                (
                    _PAID_RECOVERY_EXECUTION_REASON,
                    now,
                    intent_id,
                    expected_generation_id,
                    lease_owner,
                    expected_provider,
                    expected_idempotency_key,
                ),
            )
            if cursor.rowcount != 1:
                raise StateConflictError(
                    f"paid recovery execution right raced for intent {intent_id!r}"
                )
            snapshot = self._cas_paid_audit(
                conn,
                job,
                event_type="PAID_RECOVERY_EXECUTION_ACQUIRED",
                event_payload={
                    "intent_id": intent_id,
                    "lease_owner": lease_owner,
                    "reconciliation_required": True,
                },
                now=now,
            )
            acquired = conn.execute(
                "SELECT * FROM paid_outbox WHERE intent_id = ?", (intent_id,)
            ).fetchone()
        return self._paid_intent(acquired), snapshot

    def record_paid_recovery_receipt(
        self,
        intent_id: str,
        *,
        lease_owner: str,
        provider_receipt_ref: str,
        expected_revision: int,
        expected_generation_id: str,
        expected_provider: str,
        expected_idempotency_key: str,
    ) -> JobSnapshot:
        """Record the immutable receipt for an acquired recovery execution right."""

        lease_owner = self._required_paid_text(lease_owner, "lease_owner")
        provider_receipt_ref = self._required_paid_text(
            provider_receipt_ref, "provider_receipt_ref"
        )
        expected_generation_id = self._required_paid_text(
            expected_generation_id, "expected_generation_id"
        )
        expected_provider = self._required_paid_text(
            expected_provider, "expected_provider"
        )
        expected_idempotency_key = self._required_paid_text(
            expected_idempotency_key, "expected_idempotency_key"
        )
        now = _utc_now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM paid_outbox WHERE intent_id = ?", (intent_id,)
            ).fetchone()
            if row is None:
                raise KeyError(intent_id)
            job = self._job_at_revision(conn, row["job_id"], expected_revision)
            expected_identity = (
                expected_generation_id,
                lease_owner,
                expected_provider,
                expected_idempotency_key,
            )
            persisted_identity = (
                row["generation_id"],
                row["lease_owner"],
                row["provider"],
                row["idempotency_key"],
            )
            if persisted_identity != expected_identity:
                raise StateConflictError(
                    f"paid recovery identity changed for intent {intent_id!r}"
                )
            if row["provider_receipt_ref"] is not None:
                if row["provider_receipt_ref"] != provider_receipt_ref:
                    raise ImmutableReceiptError(
                        f"paid intent {intent_id!r} already has an immutable receipt"
                    )
                return self._snapshot(job)
            if (
                row["status"] != "RECONCILIATION_REQUIRED"
                or row["quarantine_reason"] != _PAID_RECOVERY_EXECUTION_REASON
            ):
                raise InvalidTransitionError(
                    "paid recovery receipt requires an acquired execution right"
                )
            current_generation = job["current_authority_generation_id"]
            target_status = (
                "RECEIPTED"
                if current_generation == expected_generation_id
                else "RECONCILIATION_RECEIPTED"
            )
            cursor = conn.execute(
                """
                UPDATE paid_outbox
                SET status = ?, provider_receipt_ref = ?, receipt_recorded_at = ?,
                    updated_at = ?
                WHERE intent_id = ? AND status = 'RECONCILIATION_REQUIRED'
                  AND quarantine_reason = ? AND generation_id = ?
                  AND lease_owner = ? AND provider = ? AND idempotency_key = ?
                  AND provider_receipt_ref IS NULL
                """,
                (
                    target_status,
                    provider_receipt_ref,
                    now,
                    now,
                    intent_id,
                    _PAID_RECOVERY_EXECUTION_REASON,
                    expected_generation_id,
                    lease_owner,
                    expected_provider,
                    expected_idempotency_key,
                ),
            )
            if cursor.rowcount != 1:
                raise StateConflictError(
                    f"paid recovery receipt raced for intent {intent_id!r}"
                )
            return self._cas_paid_audit(
                conn,
                job,
                event_type="PAID_RECOVERY_RECEIPT_RECORDED",
                event_payload={
                    "intent_id": intent_id,
                    "provider_receipt_ref": provider_receipt_ref,
                    "status": target_status,
                },
                now=now,
            )

    def record_paid_receipt(
        self,
        intent_id: str,
        *,
        provider_receipt_ref: str,
        lease_owner: str,
        expected_revision: int,
    ) -> JobSnapshot:
        provider_receipt_ref = self._required_paid_text(
            provider_receipt_ref, "provider_receipt_ref"
        )
        lease_owner = self._required_paid_text(lease_owner, "lease_owner")
        now = _utc_now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM paid_outbox WHERE intent_id = ?", (intent_id,)
            ).fetchone()
            if row is None:
                raise KeyError(intent_id)
            if row["provider_receipt_ref"] is not None:
                if row["provider_receipt_ref"] != provider_receipt_ref:
                    raise ImmutableReceiptError(
                        f"paid intent {intent_id!r} already has an immutable receipt"
                    )
                if row["lease_owner"] != lease_owner:
                    raise InvalidTransitionError(
                        "provider receipt owner does not match the dispatch owner"
                    )
                job = self._job_at_revision(
                    conn, row["job_id"], expected_revision
                )
                return self._snapshot(job)
            job = self._job_at_revision(
                conn, row["job_id"], expected_revision
            )
            if row["status"] != "DISPATCHING":
                raise InvalidTransitionError(
                    "a provider receipt can only be recorded for a dispatching paid intent"
                )
            if row["lease_owner"] != lease_owner:
                raise InvalidTransitionError(
                    "provider receipt owner does not match the dispatch owner"
                )
            conn.execute(
                """
                UPDATE paid_outbox
                SET status = 'RECEIPTED', provider_receipt_ref = ?,
                    receipt_recorded_at = ?, updated_at = ?
                WHERE intent_id = ? AND provider_receipt_ref IS NULL
                """,
                (provider_receipt_ref, now, now, intent_id),
            )
            return self._cas_paid_audit(
                conn,
                job,
                event_type="PAID_RECEIPT_RECORDED",
                event_payload={
                    "intent_id": intent_id,
                    "provider_receipt_ref": provider_receipt_ref,
                },
                now=now,
            )

    def record_paid_reconciliation_receipt(
        self,
        intent_id: str,
        *,
        lease_owner: str,
        provider_receipt_ref: str,
        expected_revision: int,
        expected_generation_id: str,
        expected_provider: str,
        expected_idempotency_key: str,
    ) -> JobSnapshot:
        lease_owner = self._required_paid_text(lease_owner, "lease_owner")
        provider_receipt_ref = self._required_paid_text(
            provider_receipt_ref, "provider_receipt_ref"
        )
        expected_generation_id = self._required_paid_text(
            expected_generation_id, "expected_generation_id"
        )
        expected_provider = self._required_paid_text(
            expected_provider, "expected_provider"
        )
        expected_idempotency_key = self._required_paid_text(
            expected_idempotency_key, "expected_idempotency_key"
        )
        now = _utc_now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM paid_outbox WHERE intent_id = ?", (intent_id,)
            ).fetchone()
            if row is None:
                raise KeyError(intent_id)
            job = self._job_at_revision(
                conn, row["job_id"], expected_revision
            )
            expected_identity = (
                expected_generation_id,
                lease_owner,
                expected_provider,
                expected_idempotency_key,
            )
            persisted_identity = (
                row["generation_id"],
                row["lease_owner"],
                row["provider"],
                row["idempotency_key"],
            )
            if persisted_identity != expected_identity:
                raise StateConflictError(
                    f"paid reconciliation identity changed for intent {intent_id!r}"
                )
            if job["current_authority_generation_id"] == row["generation_id"]:
                raise InvalidTransitionError(
                    "reconciliation receipt must remain bound to an old generation"
                )
            if row["provider_receipt_ref"] is not None:
                if row["provider_receipt_ref"] != provider_receipt_ref:
                    raise ImmutableReceiptError(
                        f"paid intent {intent_id!r} already has an immutable receipt"
                    )
                if row["status"] != "RECONCILIATION_RECEIPTED":
                    raise InvalidTransitionError(
                        "reconciliation receipt has an invalid persisted status"
                    )
                return self._snapshot(job)
            if row["status"] != "RECONCILIATION_REQUIRED":
                raise InvalidTransitionError(
                    "a reconciliation receipt requires RECONCILIATION_REQUIRED"
                )
            cursor = conn.execute(
                """
                UPDATE paid_outbox
                SET status = 'RECONCILIATION_RECEIPTED',
                    provider_receipt_ref = ?, receipt_recorded_at = ?,
                    updated_at = ?
                WHERE intent_id = ? AND status = 'RECONCILIATION_REQUIRED'
                  AND generation_id = ? AND lease_owner = ? AND provider = ?
                  AND idempotency_key = ? AND provider_receipt_ref IS NULL
                """,
                (
                    provider_receipt_ref,
                    now,
                    now,
                    intent_id,
                    expected_generation_id,
                    lease_owner,
                    expected_provider,
                    expected_idempotency_key,
                ),
            )
            if cursor.rowcount != 1:
                raise StateConflictError(
                    f"paid reconciliation raced for intent {intent_id!r}"
                )
            return self._cas_paid_audit(
                conn,
                job,
                event_type="PAID_RECONCILIATION_RECEIPT_RECORDED",
                event_payload={
                    "current_generation_id": job[
                        "current_authority_generation_id"
                    ],
                    "intent_id": intent_id,
                    "old_generation_id": expected_generation_id,
                    "provider": expected_provider,
                    "provider_receipt_ref": provider_receipt_ref,
                },
                now=now,
            )

    def quarantine_stale_intents(
        self, job_id: str, *, expected_revision: int
    ) -> tuple[int, JobSnapshot]:
        now = _utc_now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            job = self._job_at_revision(conn, job_id, expected_revision)
            rows = conn.execute(
                """
                SELECT * FROM paid_outbox
                WHERE job_id = ? AND status IN ('PENDING', 'CLAIMED')
                  AND provider_receipt_ref IS NULL
                ORDER BY created_at, intent_id
                """,
                (job_id,),
            ).fetchall()
            stale = [
                (row, reason)
                for row in rows
                if (reason := self._paid_stale_reason(conn, row, job)) is not None
            ]
            if not stale:
                return 0, self._snapshot(job)
            for row, reason in stale:
                conn.execute(
                    """
                    UPDATE paid_outbox
                    SET status = 'QUARANTINED', quarantine_reason = ?,
                        quarantined_at = ?, lease_owner = NULL,
                        lease_expires_at = NULL, updated_at = ?
                    WHERE intent_id = ? AND provider_receipt_ref IS NULL
                    """,
                    (reason, now, now, row["intent_id"]),
                )
            snapshot = self._cas_paid_audit(
                conn,
                job,
                event_type="PAID_INTENTS_QUARANTINED",
                event_payload={
                    "intent_ids": [row["intent_id"] for row, _reason in stale]
                },
                now=now,
            )
            return len(stale), snapshot

    def create_job(self, job_id: str, *, input_fingerprint: str) -> JobSnapshot:
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO jobs (
                    job_id, input_fingerprint, status, status_revision,
                    publish_allowed, payload_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (job_id, input_fingerprint, "CREATED", 0, 0, "{}", now, now),
            )
            row = conn.execute(
                "SELECT * FROM jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
        return self._snapshot(row)

    def read_job(self, job_id: str) -> JobSnapshot:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
        if row is None:
            raise KeyError(job_id)
        return self._snapshot(row)

    def load_or_migrate_job(
        self, job_id: str, legacy_path: str | Path
    ) -> JobSnapshot:
        try:
            return self.read_job(job_id)
        except KeyError:
            pass

        legacy_path = Path(legacy_path)
        migrated = False
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            if row is None:
                payload = self._read_legacy_payload(job_id, legacy_path)
                canonical = json.dumps(
                    payload,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                )
                now = _utc_now()
                status = self._legacy_status(payload)
                fingerprint = payload.get("input_fingerprint")
                if not isinstance(fingerprint, str) or not fingerprint:
                    fingerprint = "legacy:sha256:" + hashlib.sha256(
                        canonical.encode("utf-8")
                    ).hexdigest()
                created_at = payload.get("created_at")
                if not isinstance(created_at, str) or not created_at:
                    created_at = now
                payload["publish_allowed"] = False
                payload_json = json.dumps(
                    payload,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                )
                conn.execute(
                    """
                    INSERT INTO jobs (
                        job_id, input_fingerprint, status, status_revision,
                        publish_allowed, payload_json, created_at, updated_at
                    ) VALUES (?, ?, ?, 0, 0, ?, ?, ?)
                    """,
                    (
                        job_id,
                        fingerprint,
                        status,
                        payload_json,
                        created_at,
                        now,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO audit_events (
                        job_id, event_type, from_status, to_status,
                        from_revision, to_revision, payload_json, created_at
                    ) VALUES (?, ?, ?, ?, 0, 0, ?, ?)
                    """,
                    (
                        job_id,
                        "legacy_migrated",
                        status,
                        status,
                        payload_json,
                        now,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM jobs WHERE job_id = ?", (job_id,)
                ).fetchone()
                migrated = True
            snapshot = self._snapshot(row)

        if migrated:
            self.sync_compatibility_mirror_after_commit(
                snapshot,
                operation="legacy_migration",
                reconciliation_action="retry_compatibility_mirror_from_sqlite",
            )
        return snapshot

    def write_compatibility_mirror(self, job_id: str) -> Path:
        if self.mirror_path is None:
            raise ValueError("compatibility mirror path is not configured")
        snapshot = self.read_job(job_id)
        payload = dict(snapshot.payload)
        payload["job_id"] = snapshot.job_id
        payload["status_revision"] = snapshot.status_revision
        payload["publish_allowed"] = snapshot.publish_allowed
        payload["updated_at"] = snapshot.updated_at
        if "status" in payload or not ({"state", "stage"} & payload.keys()):
            payload["status"] = snapshot.status

        with _mirror_lock(self.mirror_path):
            current_revision = -1
            try:
                current = json.loads(self.mirror_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError):
                current = None
            if isinstance(current, dict):
                current_job_id = current.get("job_id")
                if isinstance(current_job_id, str) and current_job_id:
                    if current_job_id != job_id:
                        raise MirrorConflictError(
                            f"mirror owner {current_job_id!r} conflicts with job {job_id!r}"
                        )
                    revision = current.get("status_revision")
                    if isinstance(revision, int) and not isinstance(revision, bool):
                        current_revision = revision
            if snapshot.status_revision < current_revision:
                return self.mirror_path

            self.mirror_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.mirror_path.with_name(
                f".{self.mirror_path.name}.{uuid.uuid4().hex}.tmp"
            )
            temporary.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            temporary.replace(self.mirror_path)
        return self.mirror_path

    def sync_compatibility_mirror_after_commit(
        self,
        snapshot: JobSnapshot,
        *,
        operation: str,
        reconciliation_action: str,
        intent: PaidCallIntent | None = None,
        status: str | None = None,
        receipt: str | None = None,
        provider_call_started: bool = False,
        metadata: Mapping[str, Any] | None = None,
    ) -> Path | None:
        if self.mirror_path is None:
            return None
        try:
            return self.write_compatibility_mirror(snapshot.job_id)
        except PostCommitMirrorSyncError:
            raise
        except Exception as error:
            raise PostCommitMirrorSyncError(
                snapshot,
                error,
                operation=operation,
                reconciliation_action=reconciliation_action,
                intent=intent,
                status=status,
                receipt=receipt,
                provider_call_started=provider_call_started,
                metadata=metadata,
            ) from error

    def transition(
        self,
        job_id: str,
        *,
        expected_revision: int,
        status: str,
        payload: Mapping[str, Any] | None = None,
    ) -> JobSnapshot:
        payload_json = json.dumps(
            dict(payload or {}), ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        now = _utc_now()
        with self._connect() as conn:
            current = conn.execute(
                "SELECT status FROM jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            cursor = conn.execute(
                """
                UPDATE jobs
                SET status = ?, status_revision = status_revision + 1,
                    payload_json = ?, updated_at = ?
                WHERE job_id = ? AND status_revision = ?
                """,
                (status, payload_json, now, job_id, expected_revision),
            )
            if cursor.rowcount != 1:
                raise StateConflictError(
                    f"job {job_id!r} is not at revision {expected_revision}"
                )
            conn.execute(
                """
                INSERT INTO audit_events (
                    job_id, event_type, from_status, to_status,
                    from_revision, to_revision, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    "STATUS_TRANSITION",
                    current["status"],
                    status,
                    expected_revision,
                    expected_revision + 1,
                    payload_json,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
        return self._snapshot(row)

    @staticmethod
    def _legacy_status(payload: Mapping[str, Any]) -> str:
        for field in ("status", "stage", "state"):
            value = payload.get(field)
            if isinstance(value, str) and value:
                return value
        raise MigrationError("legacy payload is missing status")

    @staticmethod
    def _read_legacy_payload(job_id: str, legacy_path: Path) -> dict[str, Any]:
        try:
            raw = legacy_path.read_text(encoding="utf-8")
            payload = json.loads(raw)
        except FileNotFoundError:
            raise
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            raise MigrationError("legacy payload is not valid JSON") from error
        if not isinstance(payload, dict):
            raise MigrationError("legacy payload must be a JSON object")
        if payload.get("job_id") != job_id:
            raise MigrationError("legacy payload job_id does not match")
        FormStateStore._legacy_status(payload)
        return dict(payload)

    @staticmethod
    def _snapshot(row: sqlite3.Row) -> JobSnapshot:
        return JobSnapshot(
            job_id=row["job_id"],
            input_fingerprint=row["input_fingerprint"],
            status=row["status"],
            status_revision=row["status_revision"],
            publish_allowed=bool(row["publish_allowed"]),
            payload=json.loads(row["payload_json"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )
