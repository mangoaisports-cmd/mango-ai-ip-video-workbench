from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
from typing import Callable, Iterator


Migration = Callable[[sqlite3.Connection], None]


def _canonical_json_array(value: object) -> str | None:
    if isinstance(value, bytes):
        try:
            value = value.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if not isinstance(value, str):
        return None
    try:
        parsed = json.loads(value)
        if not isinstance(parsed, list):
            return None
        canonical = json.dumps(
            parsed,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
            allow_nan=False,
        )
        canonical.encode("utf-8")
    except (TypeError, ValueError, UnicodeError):
        return None
    return canonical


def _migration_v1(conn: sqlite3.Connection) -> None:
    for statement in _V1_STATEMENTS:
        conn.execute(statement)


def _migration_v2(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        ALTER TABLE preference_candidate_examples
        ADD COLUMN detector_evidence TEXT NOT NULL DEFAULT '{}'
        """
    )
    duplicate_scopes = conn.execute(
        """
        SELECT ip_id, content_lane_id, platform, pattern
        FROM preference_candidates
        GROUP BY ip_id, COALESCE(content_lane_id, ''), COALESCE(platform, ''), pattern
        HAVING COUNT(*) > 1
        """
    ).fetchall()
    for scope in duplicate_scopes:
        rows = conn.execute(
            """
            SELECT preference_candidate_id
            FROM preference_candidates
            WHERE ip_id=? AND content_lane_id IS ? AND platform IS ? AND pattern=?
            ORDER BY created_at, preference_candidate_id
            """,
            (scope["ip_id"], scope["content_lane_id"], scope["platform"], scope["pattern"]),
        ).fetchall()
        keeper_id = rows[0]["preference_candidate_id"]
        for duplicate in rows[1:]:
            conn.execute(
                """
                DELETE FROM preference_candidate_examples
                WHERE preference_candidate_id=?
                  AND task_id IN (
                      SELECT task_id FROM preference_candidate_examples
                      WHERE preference_candidate_id=?
                  )
                """,
                (duplicate["preference_candidate_id"], keeper_id),
            )
            conn.execute(
                """
                UPDATE OR IGNORE preference_candidate_examples
                SET preference_candidate_id=?
                WHERE preference_candidate_id=?
                """,
                (keeper_id, duplicate["preference_candidate_id"]),
            )
            conn.execute(
                "DELETE FROM preference_candidates WHERE preference_candidate_id=?",
                (duplicate["preference_candidate_id"],),
            )
        examples = conn.execute(
            """
            SELECT task_id, before_text, after_text, detector_evidence
            FROM preference_candidate_examples
            WHERE preference_candidate_id=?
            ORDER BY created_at, example_id
            """,
            (keeper_id,),
        ).fetchall()
        payload = [
            {
                "job_id": item["task_id"],
                "before": item["before_text"],
                "after": item["after_text"],
                "detector_evidence": json.loads(item["detector_evidence"]),
            }
            for item in examples
        ]
        count = len(payload)
        conn.execute(
            """
            UPDATE preference_candidates
            SET examples=?, occurrence_count=?, confidence=?,
                status=CASE WHEN status='confirmed' THEN status
                            WHEN ? >= 3 THEN 'proposed' ELSE 'observing' END
            WHERE preference_candidate_id=?
            """,
            (
                json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True),
                count,
                min(1.0, count / 3),
                count,
                keeper_id,
            ),
        )
    conn.execute(
        """
        CREATE UNIQUE INDEX preference_candidates_scope_pattern_unique
        ON preference_candidates (
            ip_id,
            COALESCE(content_lane_id, ''),
            COALESCE(platform, ''),
            pattern
        )
        """
    )


_V1_STATEMENTS = (
    """
    CREATE TABLE ip_profiles (
        ip_id TEXT PRIMARY KEY,
        display_name TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'active'
            CHECK (status IN ('active', 'paused', 'archived')),
        current_profile_version INTEGER NOT NULL DEFAULT 0
            CHECK (current_profile_version >= 0),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE content_lanes (
        content_lane_id TEXT PRIMARY KEY,
        ip_id TEXT NOT NULL,
        name TEXT NOT NULL,
        audience TEXT NOT NULL,
        objective TEXT NOT NULL
            CHECK (objective IN ('traffic', 'persona', 'conversion', 'mixed')),
        status TEXT NOT NULL DEFAULT 'active'
            CHECK (status IN ('active', 'paused', 'archived')),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        FOREIGN KEY (ip_id) REFERENCES ip_profiles (ip_id),
        UNIQUE (content_lane_id, ip_id)
    )
    """,
    """
    CREATE TABLE assets (
        asset_id TEXT PRIMARY KEY,
        ip_id TEXT NOT NULL,
        content_lane_id TEXT,
        asset_type TEXT NOT NULL
            CHECK (asset_type IN ('image', 'audio', 'video', 'document', 'provider')),
        local_path TEXT,
        provider TEXT,
        provider_asset_id TEXT,
        file_sha256 TEXT,
        mime_type TEXT,
        status TEXT NOT NULL DEFAULT 'available'
            CHECK (status IN ('available', 'missing_file', 'provider_unavailable', 'deleted')),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        FOREIGN KEY (ip_id) REFERENCES ip_profiles (ip_id),
        FOREIGN KEY (content_lane_id, ip_id)
            REFERENCES content_lanes (content_lane_id, ip_id),
        UNIQUE (asset_id, ip_id)
    )
    """,
    """
    CREATE TABLE asset_authorizations (
        authorization_id TEXT PRIMARY KEY,
        ip_id TEXT NOT NULL,
        content_lane_id TEXT,
        asset_id TEXT NOT NULL,
        owner_identity TEXT NOT NULL,
        authorized_subject TEXT NOT NULL,
        allowed_accounts TEXT NOT NULL
            CHECK (COALESCE(canonical_json_array(allowed_accounts) = allowed_accounts, 0)),
        allowed_platforms TEXT NOT NULL
            CHECK (COALESCE(canonical_json_array(allowed_platforms) = allowed_platforms, 0)),
        allowed_purposes TEXT NOT NULL
            CHECK (COALESCE(canonical_json_array(allowed_purposes) = allowed_purposes, 0)),
        valid_until TEXT,
        revocable INTEGER NOT NULL DEFAULT 1 CHECK (revocable IN (0, 1)),
        status TEXT NOT NULL DEFAULT 'valid'
            CHECK (status IN ('valid', 'expiring', 'revoked', 'deleted')),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        FOREIGN KEY (ip_id) REFERENCES ip_profiles (ip_id),
        FOREIGN KEY (content_lane_id, ip_id)
            REFERENCES content_lanes (content_lane_id, ip_id),
        FOREIGN KEY (asset_id, ip_id) REFERENCES assets (asset_id, ip_id)
    )
    """,
    """
    CREATE TABLE fact_candidates (
        candidate_id TEXT PRIMARY KEY,
        ip_id TEXT NOT NULL,
        content_lane_id TEXT,
        statement TEXT NOT NULL,
        source_type TEXT NOT NULL
            CHECK (source_type IN ('task', 'document', 'manual', 'import')),
        source_ref TEXT,
        source_timestamp TEXT,
        confidence REAL NOT NULL CHECK (confidence BETWEEN 0.0 AND 1.0),
        conflict_group_id TEXT,
        status TEXT NOT NULL DEFAULT 'pending'
            CHECK (status IN ('pending', 'confirmed', 'rejected', 'superseded')),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        FOREIGN KEY (ip_id) REFERENCES ip_profiles (ip_id),
        FOREIGN KEY (content_lane_id, ip_id)
            REFERENCES content_lanes (content_lane_id, ip_id)
    )
    """,
    """
    CREATE TABLE confirmed_facts (
        fact_id TEXT PRIMARY KEY,
        ip_id TEXT NOT NULL,
        content_lane_id TEXT,
        statement TEXT NOT NULL,
        category TEXT NOT NULL
            CHECK (category IN ('identity', 'experience', 'product', 'case', 'boundary')),
        scope TEXT NOT NULL
            CHECK (scope IN ('global', 'content_lane')),
        allowed_uses TEXT NOT NULL
            CHECK (COALESCE(canonical_json_array(allowed_uses) = allowed_uses, 0)),
        prohibited_uses TEXT NOT NULL
            CHECK (COALESCE(canonical_json_array(prohibited_uses) = prohibited_uses, 0)),
        sensitivity TEXT NOT NULL
            CHECK (sensitivity IN ('normal', 'personal', 'sensitive')),
        valid_from TEXT NOT NULL,
        valid_until TEXT,
        confirmed_by TEXT NOT NULL,
        confirmed_at TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        FOREIGN KEY (ip_id) REFERENCES ip_profiles (ip_id),
        FOREIGN KEY (content_lane_id, ip_id)
            REFERENCES content_lanes (content_lane_id, ip_id),
        CHECK (
            (scope = 'global' AND content_lane_id IS NULL)
            OR (scope = 'content_lane' AND content_lane_id IS NOT NULL)
        )
    )
    """,
    """
    CREATE TABLE confirmed_fact_sources (
        confirmed_fact_id TEXT NOT NULL,
        candidate_id TEXT NOT NULL,
        relation_type TEXT NOT NULL
            CHECK (relation_type IN ('primary', 'corroborating', 'superseding')),
        created_at TEXT NOT NULL,
        PRIMARY KEY (confirmed_fact_id, candidate_id),
        FOREIGN KEY (confirmed_fact_id) REFERENCES confirmed_facts (fact_id),
        FOREIGN KEY (candidate_id) REFERENCES fact_candidates (candidate_id)
    )
    """,
    """
    CREATE TABLE preference_candidates (
        preference_candidate_id TEXT PRIMARY KEY,
        ip_id TEXT NOT NULL,
        content_lane_id TEXT,
        platform TEXT,
        pattern TEXT NOT NULL,
        examples TEXT NOT NULL
            CHECK (COALESCE(canonical_json_array(examples) = examples, 0)),
        occurrence_count INTEGER NOT NULL DEFAULT 0 CHECK (occurrence_count >= 0),
        confidence REAL NOT NULL CHECK (confidence BETWEEN 0.0 AND 1.0),
        status TEXT NOT NULL DEFAULT 'observing'
            CHECK (status IN ('observing', 'proposed', 'confirmed', 'rejected')),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        FOREIGN KEY (ip_id) REFERENCES ip_profiles (ip_id),
        FOREIGN KEY (content_lane_id, ip_id)
            REFERENCES content_lanes (content_lane_id, ip_id)
    )
    """,
    """
    CREATE TABLE preference_candidate_examples (
        example_id TEXT PRIMARY KEY,
        preference_candidate_id TEXT NOT NULL,
        task_id TEXT NOT NULL,
        before_text TEXT NOT NULL,
        after_text TEXT NOT NULL,
        created_at TEXT NOT NULL,
        FOREIGN KEY (preference_candidate_id)
            REFERENCES preference_candidates (preference_candidate_id),
        UNIQUE (preference_candidate_id, task_id)
    )
    """,
    """
    CREATE TABLE confirmed_preferences (
        preference_id TEXT PRIMARY KEY,
        ip_id TEXT NOT NULL,
        content_lane_id TEXT,
        platform TEXT,
        type TEXT NOT NULL CHECK (type IN ('positive', 'negative')),
        rule TEXT NOT NULL,
        scope TEXT NOT NULL CHECK (scope IN ('ip', 'content_lane', 'platform')),
        source_refs TEXT NOT NULL
            CHECK (COALESCE(canonical_json_array(source_refs) = source_refs, 0)),
        confirmed_at TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        FOREIGN KEY (ip_id) REFERENCES ip_profiles (ip_id),
        FOREIGN KEY (content_lane_id, ip_id)
            REFERENCES content_lanes (content_lane_id, ip_id),
        CHECK (
            (scope = 'ip' AND content_lane_id IS NULL AND platform IS NULL)
            OR (scope = 'content_lane' AND content_lane_id IS NOT NULL)
            OR (scope = 'platform' AND platform IS NOT NULL)
        )
    )
    """,
    """
    CREATE TABLE performance_memories (
        memory_id TEXT PRIMARY KEY,
        ip_id TEXT NOT NULL,
        platform TEXT NOT NULL,
        account_id TEXT NOT NULL,
        content_lane_id TEXT NOT NULL,
        video_format_id TEXT NOT NULL,
        sample_size INTEGER NOT NULL CHECK (sample_size >= 0),
        time_window TEXT NOT NULL,
        confidence_level TEXT NOT NULL
            CHECK (confidence_level IN ('observing', 'low', 'medium', 'high')),
        evidence TEXT NOT NULL,
        recommendation TEXT NOT NULL,
        expires_at TEXT,
        source_analysis_sha256 TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        FOREIGN KEY (ip_id) REFERENCES ip_profiles (ip_id),
        FOREIGN KEY (content_lane_id, ip_id)
            REFERENCES content_lanes (content_lane_id, ip_id),
        UNIQUE (ip_id, source_analysis_sha256)
    )
    """,
    """
    CREATE TABLE profile_versions (
        version_id TEXT PRIMARY KEY,
        ip_id TEXT NOT NULL,
        version_number INTEGER NOT NULL CHECK (version_number > 0),
        change_summary TEXT NOT NULL,
        fact_ids TEXT NOT NULL
            CHECK (COALESCE(canonical_json_array(fact_ids) = fact_ids, 0)),
        preference_ids TEXT NOT NULL
            CHECK (COALESCE(canonical_json_array(preference_ids) = preference_ids, 0)),
        authorization_ids TEXT NOT NULL
            CHECK (COALESCE(canonical_json_array(authorization_ids) = authorization_ids, 0)),
        schema_version INTEGER NOT NULL CHECK (schema_version > 0),
        created_at TEXT NOT NULL,
        FOREIGN KEY (ip_id) REFERENCES ip_profiles (ip_id),
        UNIQUE (ip_id, version_number)
    )
    """,
    """
    CREATE TABLE task_profile_snapshots (
        profile_snapshot_id TEXT PRIMARY KEY,
        job_id TEXT NOT NULL,
        ip_id TEXT NOT NULL,
        content_lane_id TEXT NOT NULL,
        profile_version INTEGER NOT NULL CHECK (profile_version > 0),
        fact_ids TEXT NOT NULL
            CHECK (COALESCE(canonical_json_array(fact_ids) = fact_ids, 0)),
        preference_ids TEXT NOT NULL
            CHECK (COALESCE(canonical_json_array(preference_ids) = preference_ids, 0)),
        authorization_refs TEXT NOT NULL
            CHECK (COALESCE(canonical_json_array(authorization_refs) = authorization_refs, 0)),
        performance_memory_ids TEXT NOT NULL
            CHECK (COALESCE(canonical_json_array(performance_memory_ids) = performance_memory_ids, 0)),
        profile_snapshot_sha256 TEXT NOT NULL,
        schema_version INTEGER NOT NULL CHECK (schema_version > 0),
        created_at TEXT NOT NULL,
        FOREIGN KEY (ip_id) REFERENCES ip_profiles (ip_id),
        FOREIGN KEY (content_lane_id, ip_id)
            REFERENCES content_lanes (content_lane_id, ip_id),
        UNIQUE (job_id),
        UNIQUE (profile_snapshot_sha256)
    )
    """,
    """
    CREATE TABLE audit_events (
        event_id TEXT PRIMARY KEY,
        ip_id TEXT NOT NULL,
        event_type TEXT NOT NULL,
        entity_type TEXT NOT NULL,
        entity_id TEXT,
        payload TEXT NOT NULL,
        created_at TEXT NOT NULL,
        FOREIGN KEY (ip_id) REFERENCES ip_profiles (ip_id)
    )
    """,
    """
    CREATE TRIGGER confirmed_fact_sources_same_ip
    BEFORE INSERT ON confirmed_fact_sources
    FOR EACH ROW
    WHEN (
        COALESCE(
            (SELECT ip_id FROM confirmed_facts WHERE fact_id = NEW.confirmed_fact_id)
            = (SELECT ip_id FROM fact_candidates WHERE candidate_id = NEW.candidate_id),
            0
        ) = 0
    )
    BEGIN
        SELECT RAISE(ABORT, 'confirmed fact source IP mismatch');
    END
    """,
    """
    CREATE TRIGGER confirmed_fact_sources_same_ip_update
    BEFORE UPDATE OF confirmed_fact_id, candidate_id ON confirmed_fact_sources
    FOR EACH ROW
    WHEN (
        COALESCE(
            (SELECT ip_id FROM confirmed_facts WHERE fact_id = NEW.confirmed_fact_id)
            = (SELECT ip_id FROM fact_candidates WHERE candidate_id = NEW.candidate_id),
            0
        ) = 0
    )
    BEGIN
        SELECT RAISE(ABORT, 'confirmed fact source IP mismatch');
    END
    """,
    """
    CREATE TRIGGER ip_profiles_ip_id_immutable
    BEFORE UPDATE OF ip_id ON ip_profiles
    FOR EACH ROW
    WHEN OLD.ip_id IS NOT NEW.ip_id
    BEGIN
        SELECT RAISE(ABORT, 'ip_id is immutable');
    END
    """,
    """
    CREATE TRIGGER content_lanes_ip_id_immutable
    BEFORE UPDATE OF ip_id ON content_lanes
    FOR EACH ROW
    WHEN OLD.ip_id IS NOT NEW.ip_id
    BEGIN
        SELECT RAISE(ABORT, 'ip_id is immutable');
    END
    """,
    """
    CREATE TRIGGER assets_ip_id_immutable
    BEFORE UPDATE OF ip_id ON assets
    FOR EACH ROW
    WHEN OLD.ip_id IS NOT NEW.ip_id
    BEGIN
        SELECT RAISE(ABORT, 'ip_id is immutable');
    END
    """,
    """
    CREATE TRIGGER asset_authorizations_ip_id_immutable
    BEFORE UPDATE OF ip_id ON asset_authorizations
    FOR EACH ROW
    WHEN OLD.ip_id IS NOT NEW.ip_id
    BEGIN
        SELECT RAISE(ABORT, 'ip_id is immutable');
    END
    """,
    """
    CREATE TRIGGER fact_candidates_ip_id_immutable
    BEFORE UPDATE OF ip_id ON fact_candidates
    FOR EACH ROW
    WHEN OLD.ip_id IS NOT NEW.ip_id
    BEGIN
        SELECT RAISE(ABORT, 'ip_id is immutable');
    END
    """,
    """
    CREATE TRIGGER confirmed_facts_ip_id_immutable
    BEFORE UPDATE OF ip_id ON confirmed_facts
    FOR EACH ROW
    WHEN OLD.ip_id IS NOT NEW.ip_id
    BEGIN
        SELECT RAISE(ABORT, 'ip_id is immutable');
    END
    """,
    """
    CREATE TRIGGER preference_candidates_ip_id_immutable
    BEFORE UPDATE OF ip_id ON preference_candidates
    FOR EACH ROW
    WHEN OLD.ip_id IS NOT NEW.ip_id
    BEGIN
        SELECT RAISE(ABORT, 'ip_id is immutable');
    END
    """,
    """
    CREATE TRIGGER confirmed_preferences_ip_id_immutable
    BEFORE UPDATE OF ip_id ON confirmed_preferences
    FOR EACH ROW
    WHEN OLD.ip_id IS NOT NEW.ip_id
    BEGIN
        SELECT RAISE(ABORT, 'ip_id is immutable');
    END
    """,
    """
    CREATE TRIGGER performance_memories_ip_id_immutable
    BEFORE UPDATE OF ip_id ON performance_memories
    FOR EACH ROW
    WHEN OLD.ip_id IS NOT NEW.ip_id
    BEGIN
        SELECT RAISE(ABORT, 'ip_id is immutable');
    END
    """,
    """
    CREATE TRIGGER profile_versions_ip_id_immutable
    BEFORE UPDATE OF ip_id ON profile_versions
    FOR EACH ROW
    WHEN OLD.ip_id IS NOT NEW.ip_id
    BEGIN
        SELECT RAISE(ABORT, 'ip_id is immutable');
    END
    """,
    """
    CREATE TRIGGER task_profile_snapshots_ip_id_immutable
    BEFORE UPDATE OF ip_id ON task_profile_snapshots
    FOR EACH ROW
    WHEN OLD.ip_id IS NOT NEW.ip_id
    BEGIN
        SELECT RAISE(ABORT, 'ip_id is immutable');
    END
    """,
    """
    CREATE TRIGGER audit_events_ip_id_immutable
    BEFORE UPDATE OF ip_id ON audit_events
    FOR EACH ROW
    WHEN OLD.ip_id IS NOT NEW.ip_id
    BEGIN
        SELECT RAISE(ABORT, 'ip_id is immutable');
    END
    """,
)


MIGRATIONS: tuple[tuple[int, Migration], ...] = (
    (1, _migration_v1),
    (2, _migration_v2),
)


class IPMemoryDatabase:
    def __init__(self, path: Path, backup_dir: Path | None = None) -> None:
        self.path = Path(path)
        self.backup_dir = Path(backup_dir) if backup_dir else self.path.parent / "backups"
        self._migrations = MIGRATIONS

    def connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.create_function(
            "canonical_json_array", 1, _canonical_json_array, deterministic=True
        )
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    def migrate(self) -> int:
        conn = self.connect()
        try:
            ledger_exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations'"
            ).fetchone() is not None
            applied = (
                {
                    row[0]
                    for row in conn.execute(
                        "SELECT version FROM schema_migrations"
                    ).fetchall()
                }
                if ledger_exists
                else set()
            )
            pending = [
                (version, migration)
                for version, migration in sorted(self._migrations, key=lambda item: item[0])
                if version not in applied
            ]
            if not ledger_exists or pending:
                self.backup_before_migration()

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at TEXT NOT NULL
                )
                """
            )
            applied = {
                row[0]
                for row in conn.execute(
                    "SELECT version FROM schema_migrations"
                ).fetchall()
            }
            for version, migration in pending:
                conn.execute("BEGIN")
                try:
                    migration(conn)
                    conn.execute(
                        "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                        (version, _utc_now()),
                    )
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise
            return max(applied | {version for version, _ in self._migrations}, default=0)
        finally:
            conn.close()

    def backup_if_due(self, now: datetime) -> Path | None:
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        destination = self.backup_dir / f"ip_memory-{now.date().isoformat()}.sqlite3"
        if destination.exists():
            self._retain_daily_backups()
            return None
        try:
            self._backup_to_new_file(destination)
        except FileExistsError:
            return None
        self._retain_daily_backups()
        return destination

    def backup_before_migration(self) -> Path | None:
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        destination = self.backup_dir / f"pre-migration-{timestamp}.sqlite3"
        self._backup_to_new_file(destination)
        return destination

    def backup_status(self) -> dict[str, object]:
        """Expose read-only backup health for the local governance UI."""
        with self.connect() as conn:
            journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        daily = sorted(
            (
                path
                for path in self.backup_dir.glob("ip_memory-*.sqlite3")
                if re.fullmatch(r"ip_memory-\d{4}-\d{2}-\d{2}\.sqlite3", path.name)
            ),
            key=lambda path: path.name,
            reverse=True,
        ) if self.backup_dir.is_dir() else []
        pre_migration = sorted(
            self.backup_dir.glob("pre-migration-*.sqlite3"),
            key=lambda path: path.name,
            reverse=True,
        ) if self.backup_dir.is_dir() else []
        latest = daily[0] if daily else None
        return {
            "database_path": str(self.path),
            "backup_dir": str(self.backup_dir),
            "journal_mode": journal_mode,
            "daily_retention": 7,
            "daily_count": len(daily),
            "daily_backups": [path.name for path in daily],
            "latest_backup": (
                {
                    "name": latest.name,
                    "size_bytes": latest.stat().st_size,
                    "modified_at": datetime.fromtimestamp(
                        latest.stat().st_mtime, timezone.utc
                    ).isoformat(timespec="seconds"),
                }
                if latest is not None
                else None
            ),
            "pre_migration_count": len(pre_migration),
        }

    def restore_to_new_file(self, backup: Path, destination: Path) -> Path:
        backup = Path(backup)
        destination = Path(destination)
        if not backup.exists():
            raise FileNotFoundError(backup)
        destination.parent.mkdir(parents=True, exist_ok=True)
        self._backup_to_new_file(destination, source=backup)
        return destination

    def _backup_to_new_file(self, destination: Path, *, source: Path | None = None) -> None:
        destination = Path(destination)
        fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        source_path = Path(source) if source is not None else self.path
        source_conn: sqlite3.Connection | None = None
        destination_conn: sqlite3.Connection | None = None
        try:
            source_conn = sqlite3.connect(source_path, timeout=30, isolation_level=None)
            source_conn.create_function(
                "canonical_json_array", 1, _canonical_json_array, deterministic=True
            )
            destination_conn = sqlite3.connect(destination, timeout=30, isolation_level=None)
            destination_conn.create_function(
                "canonical_json_array", 1, _canonical_json_array, deterministic=True
            )
            source_conn.backup(destination_conn)
            _assert_integrity(destination_conn)
        except BaseException:
            destination.unlink(missing_ok=True)
            raise
        finally:
            if destination_conn is not None:
                destination_conn.close()
            if source_conn is not None:
                source_conn.close()

    def _retain_daily_backups(self) -> None:
        daily_backups = sorted(
            (
                path
                for path in self.backup_dir.glob("ip_memory-*.sqlite3")
                if re.fullmatch(r"ip_memory-\d{4}-\d{2}-\d{2}\.sqlite3", path.name)
            ),
            key=lambda path: path.name,
        )
        for path in daily_backups[:-7]:
            path.unlink()

    @contextmanager
    def transaction(self, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            try:
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
        finally:
            conn.close()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _assert_integrity(conn: sqlite3.Connection) -> None:
    result = conn.execute("PRAGMA integrity_check").fetchone()
    if result is None or result[0] != "ok":
        detail = "unknown result" if result is None else str(result[0])
        raise sqlite3.DatabaseError(f"SQLite integrity check failed: {detail}")
