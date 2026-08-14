from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import sqlite3

import pytest

from app.ip_memory_db import IPMemoryDatabase


REQUIRED_TABLES = {
    "schema_migrations",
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
}


def migrated_db(tmp_path: Path) -> IPMemoryDatabase:
    db = IPMemoryDatabase(tmp_path / "ip_memory.sqlite3")
    assert db.migrate() == 2
    return db


def insert_ip(db: IPMemoryDatabase, ip_id: str) -> None:
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO ip_profiles
                (ip_id, display_name, status, current_profile_version, created_at, updated_at)
            VALUES (?, ?, 'active', 0, '2026-08-02T00:00:00Z', '2026-08-02T00:00:00Z')
            """,
            (ip_id, ip_id),
        )


def insert_lane(db: IPMemoryDatabase, ip_id: str, content_lane_id: str) -> None:
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO content_lanes
                (content_lane_id, ip_id, name, audience, objective, status, created_at, updated_at)
            VALUES (?, ?, 'Lane', 'Audience', 'traffic', 'active',
                    '2026-08-02T00:00:00Z', '2026-08-02T00:00:00Z')
            """,
            (content_lane_id, ip_id),
        )


def insert_fact_candidate(
    db: IPMemoryDatabase, *, ip_id: str, candidate_id: str
) -> None:
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO fact_candidates
                (candidate_id, ip_id, statement, source_type, confidence,
                 created_at, updated_at)
            VALUES (?, ?, 'Candidate', 'manual', 1.0,
                    '2026-08-02T00:00:00Z', '2026-08-02T00:00:00Z')
            """,
            (candidate_id, ip_id),
        )


def insert_confirmed_fact(
    db: IPMemoryDatabase,
    *,
    ip_id: str,
    scope: str,
    content_lane_id: str | None,
) -> None:
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO confirmed_facts
                (fact_id, ip_id, content_lane_id, statement, category, scope,
                 allowed_uses, prohibited_uses, sensitivity, valid_from,
                 confirmed_by, confirmed_at, created_at, updated_at)
            VALUES ('fact-1', ?, ?, 'Statement', 'identity', ?, '[]', '[]',
                    'normal', '2026-08-02T00:00:00Z', 'user',
                    '2026-08-02T00:00:00Z', '2026-08-02T00:00:00Z',
                    '2026-08-02T00:00:00Z')
            """,
            (ip_id, content_lane_id, scope),
        )


def test_migrate_creates_current_schema_with_wal_and_foreign_keys(tmp_path: Path) -> None:
    db = IPMemoryDatabase(tmp_path / "ip_memory.sqlite3")

    assert db.migrate() == 2
    with db.connect() as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert tables == REQUIRED_TABLES


def test_migrate_is_idempotent_and_records_current_ledger_rows(tmp_path: Path) -> None:
    db = IPMemoryDatabase(tmp_path / "ip_memory.sqlite3")

    assert db.migrate() == 2
    assert db.migrate() == 2
    with db.connect() as conn:
        assert [row[0] for row in conn.execute("SELECT version FROM schema_migrations")] == [1, 2]


def test_migration_v2_adds_preference_scope_uniqueness_and_detector_evidence(
    tmp_path: Path,
) -> None:
    db = IPMemoryDatabase(tmp_path / "ip_memory.sqlite3")

    assert db.migrate() == 2
    with db.connect() as conn:
        indexes = {
            row[1] for row in conn.execute("PRAGMA index_list(preference_candidates)")
        }
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(preference_candidate_examples)")
        }

    assert "preference_candidates_scope_pattern_unique" in indexes
    assert "detector_evidence" in columns


def test_content_lane_scope_requires_matching_lane(tmp_path: Path) -> None:
    db = migrated_db(tmp_path)
    insert_ip(db, "ip-a")

    with pytest.raises(sqlite3.IntegrityError):
        insert_confirmed_fact(
            db, ip_id="ip-a", scope="content_lane", content_lane_id=None
        )


def test_global_scope_rejects_a_content_lane(tmp_path: Path) -> None:
    db = migrated_db(tmp_path)
    insert_ip(db, "ip-a")
    insert_lane(db, "ip-a", "lane-a")

    with pytest.raises(sqlite3.IntegrityError):
        insert_confirmed_fact(
            db, ip_id="ip-a", scope="global", content_lane_id="lane-a"
        )


def test_content_lane_reference_cannot_cross_ips(tmp_path: Path) -> None:
    db = migrated_db(tmp_path)
    insert_ip(db, "ip-a")
    insert_ip(db, "ip-b")
    insert_lane(db, "ip-a", "lane-a")

    with pytest.raises(sqlite3.IntegrityError):
        insert_confirmed_fact(
            db, ip_id="ip-b", scope="content_lane", content_lane_id="lane-a"
        )


def test_asset_authorization_cannot_cross_ips(tmp_path: Path) -> None:
    db = migrated_db(tmp_path)
    insert_ip(db, "ip-a")
    insert_ip(db, "ip-b")
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO assets
                (asset_id, ip_id, asset_type, status, mime_type, created_at, updated_at)
            VALUES ('asset-a', 'ip-a', 'image', 'available', 'image/png',
                    '2026-08-02T00:00:00Z', '2026-08-02T00:00:00Z')
            """
        )

    with pytest.raises(sqlite3.IntegrityError):
        with db.connect() as conn:
            conn.execute(
                """
                INSERT INTO asset_authorizations
                    (authorization_id, ip_id, asset_id, owner_identity,
                     authorized_subject, allowed_accounts, allowed_platforms,
                     allowed_purposes, revocable, status, created_at, updated_at)
                VALUES ('auth-a', 'ip-b', 'asset-a', 'owner', 'subject',
                        '[]', '[]', '[]', 1, 'valid',
                        '2026-08-02T00:00:00Z', '2026-08-02T00:00:00Z')
                """
            )


def test_transaction_rolls_back_on_error(tmp_path: Path) -> None:
    db = migrated_db(tmp_path)
    insert_ip(db, "ip-a")

    with pytest.raises(RuntimeError):
        with db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO content_lanes
                    (content_lane_id, ip_id, name, audience, objective, status,
                     created_at, updated_at)
                VALUES ('lane-a', 'ip-a', 'Lane', 'Audience', 'traffic', 'active',
                        '2026-08-02T00:00:00Z', '2026-08-02T00:00:00Z')
                """
            )
            raise RuntimeError("rollback")

    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM content_lanes").fetchone()[0] == 0


def test_failed_migration_leaves_schema_migrations_unchanged(tmp_path: Path) -> None:
    db = migrated_db(tmp_path)
    with db.connect() as conn:
        before = conn.execute(
            "SELECT version, applied_at FROM schema_migrations ORDER BY version"
        ).fetchall()

    db._migrations = (*db._migrations, (3, lambda conn: conn.execute("INVALID SQL")))
    with pytest.raises(sqlite3.OperationalError):
        db.migrate()

    with db.connect() as conn:
        after = conn.execute(
            "SELECT version, applied_at FROM schema_migrations ORDER BY version"
        ).fetchall()
    assert after == before


def test_ip_id_is_immutable_on_every_business_table(tmp_path: Path) -> None:
    db = migrated_db(tmp_path)
    insert_ip(db, "ip-a")
    insert_ip(db, "ip-b")
    insert_lane(db, "ip-a", "lane-a")
    insert_fact_candidate(db, ip_id="ip-a", candidate_id="candidate-a")
    insert_confirmed_fact(db, ip_id="ip-a", scope="global", content_lane_id=None)
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO assets
                (asset_id, ip_id, asset_type, status, mime_type, created_at, updated_at)
            VALUES ('asset-a', 'ip-a', 'image', 'available', 'image/png',
                    '2026-08-02T00:00:00Z', '2026-08-02T00:00:00Z')
            """
        )
        conn.execute(
            """
            INSERT INTO asset_authorizations
                (authorization_id, ip_id, asset_id, owner_identity,
                 authorized_subject, allowed_accounts, allowed_platforms,
                 allowed_purposes, revocable, status, created_at, updated_at)
            VALUES ('auth-a', 'ip-a', 'asset-a', 'owner', 'subject',
                    '[]', '[]', '[]', 1, 'valid',
                    '2026-08-02T00:00:00Z', '2026-08-02T00:00:00Z')
            """
        )
        conn.execute(
            """
            INSERT INTO preference_candidates
                (preference_candidate_id, ip_id, pattern, examples,
                 confidence, created_at, updated_at)
            VALUES ('pref-candidate-a', 'ip-a', 'Pattern', '[]', 1.0,
                    '2026-08-02T00:00:00Z', '2026-08-02T00:00:00Z')
            """
        )
        conn.execute(
            """
            INSERT INTO confirmed_preferences
                (preference_id, ip_id, type, rule, scope, source_refs,
                 confirmed_at, created_at, updated_at)
            VALUES ('preference-a', 'ip-a', 'positive', 'Rule', 'ip', '[]',
                    '2026-08-02T00:00:00Z', '2026-08-02T00:00:00Z',
                    '2026-08-02T00:00:00Z')
            """
        )
        conn.execute(
            """
            INSERT INTO performance_memories
                (memory_id, ip_id, platform, account_id, content_lane_id,
                 video_format_id, sample_size, time_window, confidence_level,
                 evidence, recommendation, source_analysis_sha256,
                 created_at, updated_at)
            VALUES ('memory-a', 'ip-a', 'platform', 'account-a', 'lane-a',
                    'format-a', 1, '2026-08-02', 'low', '{}', 'Recommendation',
                    'sha-a', '2026-08-02T00:00:00Z', '2026-08-02T00:00:00Z')
            """
        )
        conn.execute(
            """
            INSERT INTO profile_versions
                (version_id, ip_id, version_number, change_summary, fact_ids,
                 preference_ids, authorization_ids, schema_version, created_at)
            VALUES ('version-a', 'ip-a', 1, 'Initial', '[]', '[]', '[]', 1,
                    '2026-08-02T00:00:00Z')
            """
        )
        conn.execute(
            """
            INSERT INTO task_profile_snapshots
                (profile_snapshot_id, job_id, ip_id, content_lane_id,
                 profile_version, fact_ids, preference_ids, authorization_refs,
                 performance_memory_ids, profile_snapshot_sha256, schema_version,
                 created_at)
            VALUES ('snapshot-a', 'job-a', 'ip-a', 'lane-a', 1, '[]', '[]',
                    '[]', '[]', 'snapshot-sha-a', 1,
                    '2026-08-02T00:00:00Z')
            """
        )
        conn.execute(
            """
            INSERT INTO audit_events
                (event_id, ip_id, event_type, entity_type, payload, created_at)
            VALUES ('event-a', 'ip-a', 'created', 'ip_profile', '{}',
                    '2026-08-02T00:00:00Z')
            """
        )

    rows = (
        ("ip_profiles", "ip_id", "ip-a"),
        ("content_lanes", "content_lane_id", "lane-a"),
        ("assets", "asset_id", "asset-a"),
        ("asset_authorizations", "authorization_id", "auth-a"),
        ("fact_candidates", "candidate_id", "candidate-a"),
        ("confirmed_facts", "fact_id", "fact-1"),
        ("preference_candidates", "preference_candidate_id", "pref-candidate-a"),
        ("confirmed_preferences", "preference_id", "preference-a"),
        ("performance_memories", "memory_id", "memory-a"),
        ("profile_versions", "version_id", "version-a"),
        ("task_profile_snapshots", "profile_snapshot_id", "snapshot-a"),
        ("audit_events", "event_id", "event-a"),
    )
    for table, key_column, key_value in rows:
        with pytest.raises(sqlite3.IntegrityError):
            with db.connect() as conn:
                conn.execute(
                    f"UPDATE {table} SET ip_id = 'ip-b' WHERE {key_column} = ?",
                    (key_value,),
                )


def test_confirmed_fact_source_cannot_be_relinked_across_ips(tmp_path: Path) -> None:
    db = migrated_db(tmp_path)
    insert_ip(db, "ip-a")
    insert_ip(db, "ip-b")
    insert_fact_candidate(db, ip_id="ip-a", candidate_id="candidate-a")
    insert_fact_candidate(db, ip_id="ip-b", candidate_id="candidate-b")
    insert_confirmed_fact(db, ip_id="ip-a", scope="global", content_lane_id=None)
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO confirmed_fact_sources
                (confirmed_fact_id, candidate_id, relation_type, created_at)
            VALUES ('fact-1', 'candidate-a', 'primary', '2026-08-02T00:00:00Z')
            """
        )

    with pytest.raises(sqlite3.IntegrityError):
        with db.connect() as conn:
            conn.execute(
                """
                UPDATE confirmed_fact_sources
                SET candidate_id = 'candidate-b'
                WHERE confirmed_fact_id = 'fact-1' AND candidate_id = 'candidate-a'
                """
            )


def test_list_columns_reject_invalid_json_arrays(tmp_path: Path) -> None:
    db = migrated_db(tmp_path)
    insert_ip(db, "ip-a")
    insert_confirmed_fact(db, ip_id="ip-a", scope="global", content_lane_id=None)

    with pytest.raises(sqlite3.IntegrityError):
        with db.connect() as conn:
            conn.execute(
                "UPDATE confirmed_facts SET allowed_uses = ? WHERE fact_id = 'fact-1'",
                ("not-json",),
            )


def test_list_columns_reject_non_canonical_json_arrays(tmp_path: Path) -> None:
    db = migrated_db(tmp_path)
    insert_ip(db, "ip-a")
    insert_confirmed_fact(db, ip_id="ip-a", scope="global", content_lane_id=None)

    with pytest.raises(sqlite3.IntegrityError):
        with db.connect() as conn:
            conn.execute(
                "UPDATE confirmed_facts SET allowed_uses = ? WHERE fact_id = 'fact-1'",
                ('["use", "other"]',),
            )


def test_list_columns_accept_compact_utf8_canonical_arrays(tmp_path: Path) -> None:
    db = migrated_db(tmp_path)
    insert_ip(db, "ip-a")
    insert_confirmed_fact(db, ip_id="ip-a", scope="global", content_lane_id=None)

    with db.connect() as conn:
        conn.execute(
            "UPDATE confirmed_facts SET allowed_uses = ? WHERE fact_id = 'fact-1'",
            ('["可以"]',),
        )
        assert conn.execute(
            "SELECT allowed_uses FROM confirmed_facts WHERE fact_id = 'fact-1'"
        ).fetchone()[0] == '["可以"]'


def test_backup_if_due_creates_one_integrity_checked_daily_snapshot(tmp_path: Path) -> None:
    db = migrated_db(tmp_path)
    insert_ip(db, "ip-a")
    now = datetime(2026, 8, 2, 12, tzinfo=timezone.utc)

    backup = db.backup_if_due(now)

    assert backup == tmp_path / "backups" / "ip_memory-2026-08-02.sqlite3"
    assert backup.exists()
    with IPMemoryDatabase(backup).connect() as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT display_name FROM ip_profiles").fetchone()[0] == "ip-a"
    assert db.backup_if_due(now) is None


def test_backup_status_reports_wal_retention_and_latest_backup(tmp_path: Path) -> None:
    db = migrated_db(tmp_path)
    db.backup_if_due(datetime(2026, 8, 2, tzinfo=timezone.utc))

    status = db.backup_status()

    assert status["journal_mode"] == "wal"
    assert status["daily_retention"] == 7
    assert status["daily_count"] == 1
    assert status["latest_backup"]["name"] == "ip_memory-2026-08-02.sqlite3"


def test_backup_if_due_keeps_only_newest_seven_daily_files(tmp_path: Path) -> None:
    db = migrated_db(tmp_path)

    for day in range(1, 9):
        assert db.backup_if_due(datetime(2026, 8, day, tzinfo=timezone.utc)) is not None

    assert sorted(path.name for path in db.backup_dir.glob("ip_memory-*.sqlite3")) == [
        f"ip_memory-2026-08-{day:02d}.sqlite3" for day in range(2, 9)
    ]


def test_migrate_creates_integrity_checked_pre_migration_backup(tmp_path: Path) -> None:
    db = migrated_db(tmp_path)
    before = set(db.backup_dir.glob("pre-migration-*.sqlite3"))
    db._migrations = (
        *db._migrations,
        (3, lambda conn: conn.execute("CREATE TABLE migration_probe (value TEXT)")),
    )

    assert db.migrate() == 3

    backups = set(db.backup_dir.glob("pre-migration-*.sqlite3")) - before
    assert len(backups) == 1
    with IPMemoryDatabase(next(iter(backups))).connect() as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'migration_probe'"
        ).fetchone() is None


def test_initial_migration_backup_precedes_schema_migrations_creation(tmp_path: Path) -> None:
    db = IPMemoryDatabase(tmp_path / "ip_memory.sqlite3")

    assert db.migrate() == 2

    backups = list(db.backup_dir.glob("pre-migration-*.sqlite3"))
    assert len(backups) == 1
    with IPMemoryDatabase(backups[0]).connect() as conn:
        assert conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations'"
        ).fetchone() is None


def test_backup_before_migration_returns_a_timestamped_integrity_checked_file(
    tmp_path: Path,
) -> None:
    db = migrated_db(tmp_path)

    backup = db.backup_before_migration()

    assert backup is not None
    assert backup.name.startswith("pre-migration-")
    assert backup.suffix == ".sqlite3"
    with IPMemoryDatabase(backup).connect() as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_restore_to_new_file_copies_database_and_checks_integrity(tmp_path: Path) -> None:
    db = migrated_db(tmp_path)
    insert_ip(db, "ip-a")
    backup = db.backup_if_due(datetime(2026, 8, 2, tzinfo=timezone.utc))
    assert backup is not None
    destination = tmp_path / "restored.sqlite3"

    restored = db.restore_to_new_file(backup, destination)

    assert restored == destination
    with IPMemoryDatabase(destination).connect() as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT display_name FROM ip_profiles").fetchone()[0] == "ip-a"


def test_restore_never_overwrites_existing_database(tmp_path: Path) -> None:
    db = migrated_db(tmp_path)
    backup = db.backup_if_due(datetime(2026, 8, 2, tzinfo=timezone.utc))
    assert backup is not None

    with pytest.raises(FileExistsError):
        db.restore_to_new_file(backup, db.path)
