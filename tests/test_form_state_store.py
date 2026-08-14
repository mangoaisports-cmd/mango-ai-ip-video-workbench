import json
import hashlib
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.form_state_store as form_state_store
from app.form_state_store import FormStateStore, MigrationError, StateConflictError
from app.form_state_store import (
    AuthorityIntegrityError,
    InvalidTransitionError,
    SchemaMigrationError,
    StaleAuthorityError,
)
from app.form_contracts import AuthorityManifest


def make_store(tmp_path):
    store = FormStateStore(tmp_path / "form-state.sqlite3")
    store.initialize()
    return store


def replace_artifact_table_with_legacy_schema(store, *, rows=()):
    with sqlite3.connect(store.db_path) as conn:
        conn.execute("DROP TRIGGER IF EXISTS artifact_bindings_no_update")
        conn.execute("DROP TRIGGER IF EXISTS artifact_bindings_no_delete")
        conn.execute("DROP TABLE artifact_bindings")
        conn.execute(
            """
            CREATE TABLE artifact_bindings (
                artifact_id TEXT PRIMARY KEY,
                job_id TEXT NOT NULL REFERENCES jobs(job_id),
                generation_id TEXT NOT NULL REFERENCES authority_generations(generation_id),
                artifact_type TEXT NOT NULL,
                artifact_hash TEXT NOT NULL,
                metadata_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL
            )
            """
        )
        conn.executemany(
            """
            INSERT INTO artifact_bindings (
                artifact_id, job_id, generation_id, artifact_type,
                artifact_hash, metadata_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )


def authority_manifest(*, reversed_ids=False):
    facts = ("fact-2", "fact-1") if reversed_ids else ("fact-1", "fact-2")
    auth = ("auth-2", "auth-1") if reversed_ids else ("auth-1", "auth-2")
    upstream = ("script-2", "brief-1") if reversed_ids else ("brief-1", "script-2")
    return AuthorityManifest(
        ip_profile_version="ip-v3",
        fact_asset_ids=facts,
        authorization_refs=auth,
        upstream_refs=upstream,
    )


def _paid_payload_hash(payload):
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _confirmed_paid_fixture(tmp_path, *, job_id="job-paid"):
    store = make_store(tmp_path)
    job = store.create_job(job_id, input_fingerprint="fp-paid")
    generation = store.register_authority_manifest(job_id, authority_manifest())
    artifact = store.bind_artifact(
        job_id,
        artifact_id="render-plan-paid",
        artifact_type="render_plan",
        generation_id=generation.generation_id,
        content_hash="sha256:artifact-paid",
        source_segment_ids=("segment-1",),
    )
    confirmed = store.transition(
        job_id,
        expected_revision=job.status_revision,
        status="FORM_CONFIRMED",
        payload={
            "form_selection": {
                "form_id": "solo_talk_v1",
                "form_type": "solo_talk",
                "form_version": "1.0.0",
                "selected_by": "user",
            },
            "resume_stage": "FORM_CONFIRMED",
        },
    )
    return store, generation, artifact, confirmed


def _create_paid_intent(store, generation, artifact, snapshot, **overrides):
    payload = overrides.pop("payload", {"prompt": "bound paid render"})
    values = {
        "job_id": snapshot.job_id,
        "generation_id": generation.generation_id,
        "operation": "digital_human.render",
        "provider": "fake-provider",
        "idempotency_key": "paid-key-1",
        "payload": payload,
        "payload_hash": _paid_payload_hash(payload),
        "artifact_id": artifact.artifact_id,
        "artifact_hash": artifact.artifact_hash,
        "expected_revision": snapshot.status_revision,
    }
    values.update(overrides)
    return store.create_paid_intent(**values)


def test_form_confirmation_without_rendering_has_no_paid_intents(tmp_path):
    store, _generation, _artifact, confirmed = _confirmed_paid_fixture(tmp_path)

    assert confirmed.status == "FORM_CONFIRMED"
    assert store.list_paid_intents(confirmed.job_id) == []


def test_paid_intent_requires_confirmed_current_exact_artifact_and_is_idempotent(
    tmp_path,
):
    store, generation, artifact, confirmed = _confirmed_paid_fixture(tmp_path)

    intent, created = _create_paid_intent(
        store, generation, artifact, confirmed
    )
    replay, replayed = _create_paid_intent(
        store,
        generation,
        artifact,
        created,
    )

    assert replay == intent
    assert replayed.status_revision == created.status_revision
    assert store.list_paid_intents(confirmed.job_id) == [intent]
    with pytest.raises(StateConflictError):
        _create_paid_intent(
            store,
            generation,
            artifact,
            created,
            provider="different-provider",
        )
    assert store.list_paid_intents(confirmed.job_id) == [intent]


def test_paid_intent_rejects_unconfirmed_and_stale_revision_without_writes(tmp_path):
    store = make_store(tmp_path)
    job = store.create_job("job-unconfirmed", input_fingerprint="fp")
    generation = store.register_authority_manifest(
        job.job_id, authority_manifest()
    )
    artifact = store.bind_artifact(
        job.job_id,
        artifact_id="artifact-unconfirmed",
        artifact_type="render_plan",
        generation_id=generation.generation_id,
        content_hash="sha256:artifact-unconfirmed",
        source_segment_ids=("segment-1",),
    )
    payload = {"prompt": "must not run"}
    arguments = {
        "job_id": job.job_id,
        "generation_id": generation.generation_id,
        "operation": "digital_human.render",
        "provider": "fake-provider",
        "idempotency_key": "unconfirmed-key",
        "payload": payload,
        "payload_hash": _paid_payload_hash(payload),
        "artifact_id": artifact.artifact_id,
        "artifact_hash": artifact.artifact_hash,
        "expected_revision": job.status_revision,
    }

    with pytest.raises(InvalidTransitionError):
        store.create_paid_intent(**arguments)
    assert store.list_paid_intents(job.job_id) == []

    confirmed = store.transition(
        job.job_id,
        expected_revision=job.status_revision,
        status="FORM_CONFIRMED",
        payload={"form_selection": {"form_type": "solo_talk"}},
    )
    with pytest.raises(StateConflictError):
        store.create_paid_intent(**arguments)
    assert store.read_job(job.job_id) == confirmed
    assert store.list_paid_intents(job.job_id) == []


def test_same_paid_intent_claims_once_and_expired_lease_can_be_reclaimed(tmp_path):
    store, generation, artifact, confirmed = _confirmed_paid_fixture(tmp_path)
    intent, created = _create_paid_intent(store, generation, artifact, confirmed)

    first = store.claim_paid_intent(
        intent.intent_id,
        lease_owner="owner-a",
        expected_revision=created.status_revision,
    )
    assert first is not None
    claimed, claimed_job = first
    assert claimed.lease_owner == "owner-a"
    assert (
        store.claim_paid_intent(
            intent.intent_id,
            lease_owner="owner-b",
            expected_revision=claimed_job.status_revision,
        )
        is None
    )

    with sqlite3.connect(store.db_path) as conn:
        conn.execute(
            "UPDATE paid_outbox SET lease_expires_at = ? WHERE intent_id = ?",
            ("2000-01-01T00:00:00+00:00", intent.intent_id),
        )
    reclaimed = store.claim_paid_intent(
        intent.intent_id,
        lease_owner="owner-b",
        expected_revision=claimed_job.status_revision,
    )
    assert reclaimed is not None
    assert reclaimed[0].lease_owner == "owner-b"


@pytest.mark.parametrize(
    "stale_kind", ("generation", "artifact", "artifact_hash", "payload", "hash")
)
def test_stale_paid_intent_is_quarantined_before_provider_call(tmp_path, stale_kind):
    from app.media_engines import execute_paid_intent

    store, generation, artifact, confirmed = _confirmed_paid_fixture(tmp_path)
    intent, created = _create_paid_intent(store, generation, artifact, confirmed)
    execution_revision = created.status_revision
    if stale_kind == "generation":
        rotation = store.rotate_authority(
            confirmed.job_id,
            expected_revision=created.status_revision,
            change_kind="authorization",
            manifest=AuthorityManifest(
                ip_profile_version="ip-v4",
                fact_asset_ids=("fact-3",),
                authorization_refs=("auth-3",),
                upstream_refs=("brief-2", "script-3"),
            ),
            reason="test generation invalidation",
        )
        execution_revision = rotation.status_revision
    elif stale_kind in {"artifact", "artifact_hash"}:
        with sqlite3.connect(store.db_path) as conn:
            if stale_kind == "artifact":
                conn.execute("DROP TRIGGER artifact_bindings_no_delete")
                conn.execute(
                    "DELETE FROM artifact_bindings WHERE job_id = ? AND artifact_id = ?",
                    (confirmed.job_id, artifact.artifact_id),
                )
            else:
                conn.execute("DROP TRIGGER artifact_bindings_no_update")
                conn.execute(
                    "UPDATE artifact_bindings SET artifact_hash = ? "
                    "WHERE job_id = ? AND artifact_id = ?",
                    ("sha256:changed-artifact", confirmed.job_id, artifact.artifact_id),
                )
    else:
        with sqlite3.connect(store.db_path) as conn:
            conn.execute("DROP TRIGGER paid_outbox_identity_immutable")
            if stale_kind == "payload":
                conn.execute(
                    "UPDATE paid_outbox SET payload_json = ? WHERE intent_id = ?",
                    ('{"prompt":"tampered"}', intent.intent_id),
                )
            else:
                conn.execute(
                    "UPDATE paid_outbox SET request_hash = ?, payload_hash = ? "
                    "WHERE intent_id = ?",
                    ("sha256:tampered", "sha256:tampered", intent.intent_id),
                )

    provider_calls = []
    result = execute_paid_intent(
        state_store=store,
        intent_id=intent.intent_id,
        lease_owner="worker-a",
        expected_revision=execution_revision,
        provider_call=lambda claimed: provider_calls.append(claimed),
    )

    assert result is None
    assert provider_calls == []
    quarantined = store.read_paid_intent(intent.intent_id)
    assert quarantined.status == "QUARANTINED"
    assert quarantined.quarantine_reason


def test_lost_paid_lease_is_quarantined_without_provider_call(tmp_path):
    from app.media_engines import execute_claimed_paid_intent

    store, generation, artifact, confirmed = _confirmed_paid_fixture(tmp_path)
    intent, created = _create_paid_intent(store, generation, artifact, confirmed)
    claimed, claimed_job = store.claim_paid_intent(
        intent.intent_id,
        lease_owner="owner-a",
        expected_revision=created.status_revision,
    )
    with sqlite3.connect(store.db_path) as conn:
        conn.execute(
            "UPDATE paid_outbox SET lease_owner = ? WHERE intent_id = ?",
            ("owner-b", intent.intent_id),
        )
    calls = []

    result = execute_claimed_paid_intent(
        state_store=store,
        claimed_intent=claimed,
        expected_revision=claimed_job.status_revision,
        provider_call=lambda paid: calls.append(paid),
    )

    assert result is None
    assert calls == []
    assert store.read_paid_intent(intent.intent_id).status == "QUARANTINED"


def test_paid_provider_runs_outside_sqlite_with_unchanged_claim_and_receipt(tmp_path):
    from app.media_engines import execute_paid_intent

    store, generation, artifact, confirmed = _confirmed_paid_fixture(tmp_path)
    payload = {"prompt": "exact claimed payload", "quality": "high"}
    intent, created = _create_paid_intent(
        store, generation, artifact, confirmed, payload=payload
    )
    observed = []

    def provider_call(claimed):
        assert claimed.status == "DISPATCHING"
        with sqlite3.connect(store.db_path, timeout=0) as independent:
            independent.execute("BEGIN IMMEDIATE")
            independent.execute(
                "UPDATE paid_outbox SET lease_expires_at = ? WHERE intent_id = ?",
                ("2000-01-01T00:00:00+00:00", claimed.intent_id),
            )
            independent.commit()
        observed.append(claimed)
        return {"provider_receipt_ref": "provider-receipt-1"}

    completed = execute_paid_intent(
        state_store=store,
        intent_id=intent.intent_id,
        lease_owner="worker-a",
        expected_revision=created.status_revision,
        provider_call=provider_call,
    )

    assert completed is not None
    receipted, completed_job = completed
    assert len(observed) == 1
    assert observed[0].idempotency_key == intent.idempotency_key
    assert observed[0].payload == payload
    assert observed[0].payload_hash == intent.payload_hash
    assert receipted.provider_receipt_ref == "provider-receipt-1"
    assert receipted.status == "RECEIPTED"
    assert completed_job.status_revision == created.status_revision + 3


def test_paid_receipt_is_immutable_and_same_ref_is_idempotent(tmp_path):
    from app.form_state_store import ImmutableReceiptError

    store, generation, artifact, confirmed = _confirmed_paid_fixture(tmp_path)
    intent, created = _create_paid_intent(store, generation, artifact, confirmed)
    claimed, claimed_job = store.claim_paid_intent(
        intent.intent_id,
        lease_owner="owner-a",
        expected_revision=created.status_revision,
    )
    dispatched, dispatched_job = store.recheck_paid_intent(
        claimed.intent_id,
        lease_owner="owner-a",
        expected_revision=claimed_job.status_revision,
    )
    receipted_job = store.record_paid_receipt(
        dispatched.intent_id,
        provider_receipt_ref="receipt-1",
        lease_owner="owner-a",
        expected_revision=dispatched_job.status_revision,
    )
    replayed_job = store.record_paid_receipt(
        claimed.intent_id,
        provider_receipt_ref="receipt-1",
        lease_owner="owner-a",
        expected_revision=receipted_job.status_revision,
    )
    assert replayed_job.status_revision == receipted_job.status_revision

    with pytest.raises(InvalidTransitionError):
        store.record_paid_receipt(
            claimed.intent_id,
            provider_receipt_ref="receipt-1",
            lease_owner="owner-b",
            expected_revision=receipted_job.status_revision,
        )

    with pytest.raises(ImmutableReceiptError):
        store.record_paid_receipt(
            claimed.intent_id,
            provider_receipt_ref="receipt-2",
            lease_owner="owner-a",
            expected_revision=receipted_job.status_revision,
        )
    with sqlite3.connect(store.db_path) as conn:
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute(
                "UPDATE paid_outbox SET provider_receipt_ref = ? WHERE intent_id = ?",
                ("receipt-sql-rewrite", claimed.intent_id),
            )


def test_paid_receipt_requires_exact_dispatch_owner(tmp_path):
    store, generation, artifact, confirmed = _confirmed_paid_fixture(tmp_path)
    intent, created = _create_paid_intent(store, generation, artifact, confirmed)
    claimed, claimed_job = store.claim_paid_intent(
        intent.intent_id,
        lease_owner="owner-a",
        expected_revision=created.status_revision,
    )
    dispatched, dispatched_job = store.recheck_paid_intent(
        claimed.intent_id,
        lease_owner="owner-a",
        expected_revision=claimed_job.status_revision,
    )

    with pytest.raises(TypeError):
        store.record_paid_receipt(
            dispatched.intent_id,
            provider_receipt_ref="receipt-owner",
            expected_revision=dispatched_job.status_revision,
        )
    with pytest.raises(InvalidTransitionError):
        store.record_paid_receipt(
            dispatched.intent_id,
            provider_receipt_ref="receipt-owner",
            lease_owner="owner-b",
            expected_revision=dispatched_job.status_revision,
        )
    with pytest.raises(ValueError, match="lease_owner"):
        store.record_paid_receipt(
            dispatched.intent_id,
            provider_receipt_ref="receipt-owner",
            lease_owner="",
            expected_revision=dispatched_job.status_revision,
        )
    assert store.read_paid_intent(intent.intent_id).status == "DISPATCHING"
    assert store.read_job(confirmed.job_id) == dispatched_job


def test_paid_receipt_revision_race_retries_without_recalling_provider(tmp_path):
    from app.media_engines import execute_paid_intent

    store, generation, artifact, confirmed = _confirmed_paid_fixture(tmp_path)
    intent, created = _create_paid_intent(store, generation, artifact, confirmed)
    calls = []

    def provider_call(dispatched):
        calls.append(dispatched.idempotency_key)
        current = store.read_job(dispatched.job_id)
        store.transition(
            dispatched.job_id,
            expected_revision=current.status_revision,
            status=current.status,
            payload=current.payload,
        )
        return {"provider_receipt_ref": "receipt-after-race"}

    completed = execute_paid_intent(
        state_store=store,
        intent_id=intent.intent_id,
        lease_owner="owner-a",
        expected_revision=created.status_revision,
        provider_call=provider_call,
    )

    assert calls == [intent.idempotency_key]
    assert completed is not None
    assert completed[0].status == "RECEIPTED"
    assert completed[0].provider_receipt_ref == "receipt-after-race"


def test_paid_receipt_continuous_revision_race_requires_reconciliation(
    tmp_path, monkeypatch
):
    from app.media_engines import (
        PaidReceiptReconciliationRequired,
        execute_paid_intent,
    )

    store, generation, artifact, confirmed = _confirmed_paid_fixture(tmp_path)
    intent, created = _create_paid_intent(store, generation, artifact, confirmed)
    original_record = store.record_paid_receipt

    def always_race(intent_id, **kwargs):
        current = store.read_job(confirmed.job_id)
        store.transition(
            confirmed.job_id,
            expected_revision=current.status_revision,
            status=current.status,
            payload=current.payload,
        )
        return original_record(intent_id, **kwargs)

    monkeypatch.setattr(store, "record_paid_receipt", always_race)
    with pytest.raises(PaidReceiptReconciliationRequired) as captured:
        execute_paid_intent(
            state_store=store,
            intent_id=intent.intent_id,
            lease_owner="owner-a",
            expected_revision=created.status_revision,
            provider_call=lambda _intent: {
                "provider_receipt_ref": "receipt-needs-reconciliation"
            },
        )

    error = captured.value
    assert error.intent_id == intent.intent_id
    assert error.idempotency_key == intent.idempotency_key
    assert error.provider_receipt_ref == "receipt-needs-reconciliation"
    pending = store.read_paid_intent(intent.intent_id)
    assert pending.status == "DISPATCHING"
    assert pending.provider_receipt_ref is None


def test_paid_callback_error_leaves_dispatching_for_idempotent_reconciliation(tmp_path):
    from app.media_engines import execute_paid_intent

    store, generation, artifact, confirmed = _confirmed_paid_fixture(tmp_path)
    intent, created = _create_paid_intent(store, generation, artifact, confirmed)

    with pytest.raises(RuntimeError, match="provider unavailable"):
        execute_paid_intent(
            state_store=store,
            intent_id=intent.intent_id,
            lease_owner="owner-a",
            expected_revision=created.status_revision,
            provider_call=lambda _intent: (_ for _ in ()).throw(
                RuntimeError("provider unavailable")
            ),
        )

    dispatching = store.read_paid_intent(intent.intent_id)
    assert dispatching.status == "DISPATCHING"
    assert dispatching.provider_receipt_ref is None


@pytest.mark.parametrize(
    "invalid_payload",
    (
        {"value": float("nan")},
        {"value": float("inf")},
        {"value": float("-inf")},
        {"nested": {1: "non-string-key"}},
        {"nested": ("tuple", "is-not-json-list")},
    ),
)
def test_paid_payload_rejects_non_strict_json_before_transaction(
    tmp_path, invalid_payload
):
    store, generation, artifact, confirmed = _confirmed_paid_fixture(tmp_path)

    with pytest.raises(ValueError, match="strict JSON"):
        store.create_paid_intent(
            job_id=confirmed.job_id,
            generation_id=generation.generation_id,
            operation="digital_human.render",
            provider="fake-provider",
            idempotency_key="strict-json-key",
            payload=invalid_payload,
            payload_hash="sha256:invalid",
            artifact_id=artifact.artifact_id,
            artifact_hash=artifact.artifact_hash,
            expected_revision=confirmed.status_revision,
        )

    assert store.read_job(confirmed.job_id) == confirmed
    assert store.list_paid_intents(confirmed.job_id) == []


def test_dispatching_paid_intent_is_excluded_from_stale_quarantine(tmp_path):
    store, generation, artifact, confirmed = _confirmed_paid_fixture(tmp_path)
    intent, created = _create_paid_intent(store, generation, artifact, confirmed)
    claimed, claimed_job = store.claim_paid_intent(
        intent.intent_id,
        lease_owner="owner-a",
        expected_revision=created.status_revision,
    )
    dispatched, dispatched_job = store.recheck_paid_intent(
        claimed.intent_id,
        lease_owner="owner-a",
        expected_revision=claimed_job.status_revision,
    )
    rotation = store.rotate_authority(
        confirmed.job_id,
        expected_revision=dispatched_job.status_revision,
        change_kind="authorization",
        manifest=AuthorityManifest(
            ip_profile_version="ip-v4",
            fact_asset_ids=("fact-3",),
            authorization_refs=("auth-3",),
            upstream_refs=("brief-2", "script-3"),
        ),
        reason="test dispatch reconciliation",
    )

    count, unchanged = store.quarantine_stale_intents(
        confirmed.job_id,
        expected_revision=rotation.status_revision,
    )

    assert count == 0
    assert unchanged.status_revision == rotation.status_revision
    assert unchanged.status == rotation.status
    assert store.read_paid_intent(intent.intent_id).status == "RECONCILIATION_REQUIRED"


def test_paid_writes_cas_job_revision_and_audit_in_same_transaction(tmp_path):
    store, generation, artifact, confirmed = _confirmed_paid_fixture(tmp_path)

    with pytest.raises(StateConflictError):
        _create_paid_intent(
            store,
            generation,
            artifact,
            confirmed,
            expected_revision=confirmed.status_revision - 1,
        )
    assert store.list_paid_intents(confirmed.job_id) == []
    assert store.read_job(confirmed.job_id) == confirmed

    intent, created = _create_paid_intent(store, generation, artifact, confirmed)
    with sqlite3.connect(store.db_path) as conn:
        audit = conn.execute(
            "SELECT event_type, from_revision, to_revision FROM audit_events "
            "WHERE job_id = ? ORDER BY event_id DESC LIMIT 1",
            (confirmed.job_id,),
        ).fetchone()
    assert audit == ("PAID_INTENT_CREATED", confirmed.status_revision, created.status_revision)
    assert created.status_revision == confirmed.status_revision + 1

    before = store.read_paid_intent(intent.intent_id)
    with pytest.raises(StateConflictError):
        store.claim_paid_intent(
            intent.intent_id,
            lease_owner="worker-a",
            expected_revision=confirmed.status_revision,
        )
    assert store.read_paid_intent(intent.intent_id) == before
    assert store.read_job(confirmed.job_id) == created


def test_quarantine_stale_paid_intents_updates_job_and_audit_once(tmp_path):
    store, generation, artifact, confirmed = _confirmed_paid_fixture(tmp_path)
    intent, created = _create_paid_intent(store, generation, artifact, confirmed)
    invalidated = store.transition(
        confirmed.job_id,
        expected_revision=created.status_revision,
        status="FORM_SELECTION_REQUIRED",
        payload={},
    )

    count, quarantined_job = store.quarantine_stale_intents(
        confirmed.job_id,
        expected_revision=invalidated.status_revision,
    )

    assert count == 1
    assert quarantined_job.status_revision == invalidated.status_revision + 1
    assert store.read_paid_intent(intent.intent_id).status == "QUARANTINED"
    with sqlite3.connect(store.db_path) as conn:
        audit = conn.execute(
            "SELECT event_type, from_revision, to_revision FROM audit_events "
            "WHERE job_id = ? ORDER BY event_id DESC LIMIT 1",
            (confirmed.job_id,),
        ).fetchone()
    assert audit == (
        "PAID_INTENTS_QUARANTINED",
        invalidated.status_revision,
        quarantined_job.status_revision,
    )


def test_nonempty_legacy_paid_outbox_migrates_quarantined_and_accepts_new_intent(
    tmp_path,
):
    store, generation, artifact, confirmed = _confirmed_paid_fixture(tmp_path)
    with sqlite3.connect(store.db_path) as conn:
        conn.execute("DROP TRIGGER paid_outbox_identity_immutable")
        conn.execute("DROP TRIGGER paid_outbox_receipt_immutable")
        conn.execute("DROP TRIGGER paid_outbox_no_delete")
        conn.execute("DROP TABLE paid_outbox")
        conn.execute(
            """
            CREATE TABLE paid_outbox (
                intent_id TEXT PRIMARY KEY,
                job_id TEXT NOT NULL REFERENCES jobs(job_id),
                generation_id TEXT NOT NULL REFERENCES authority_generations(generation_id),
                idempotency_key TEXT NOT NULL UNIQUE,
                request_hash TEXT NOT NULL,
                status TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            INSERT INTO paid_outbox (
                intent_id, job_id, generation_id, idempotency_key,
                request_hash, status, payload_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "legacy-intent",
                confirmed.job_id,
                generation.generation_id,
                "legacy-key",
                "sha256:legacy-request",
                "PENDING",
                '{"prompt":"legacy"}',
                "2026-08-01T00:00:00+00:00",
                "2026-08-01T00:00:00+00:00",
            ),
        )

    store.initialize()
    legacy = store.read_paid_intent("legacy-intent")
    assert legacy.status == "QUARANTINED"
    assert legacy.request_hash == legacy.payload_hash == "sha256:legacy-request"
    assert legacy.quarantine_reason

    current = store.read_job(confirmed.job_id)
    fresh, updated = _create_paid_intent(
        store,
        generation,
        artifact,
        current,
        idempotency_key="fresh-after-migration",
    )
    with sqlite3.connect(store.db_path) as conn:
        stored_hashes = conn.execute(
            "SELECT request_hash, payload_hash FROM paid_outbox WHERE intent_id = ?",
            (fresh.intent_id,),
        ).fetchone()
    assert stored_hashes == (fresh.payload_hash, fresh.payload_hash)
    assert updated.status_revision == current.status_revision + 1
    assert {item.intent_id for item in store.list_paid_intents(confirmed.job_id)} == {
        "legacy-intent",
        fresh.intent_id,
    }


def test_paid_call_intent_legacy_constructor_mirrors_request_hash():
    from app.form_contracts import PaidCallIntent

    legacy = PaidCallIntent(
        "intent-legacy",
        "job-legacy",
        "generation-legacy",
        "key-legacy",
        "sha256:legacy",
        "PENDING",
        {"prompt": "legacy"},
        "created-at",
        "updated-at",
    )

    assert legacy.request_hash == "sha256:legacy"
    assert legacy.payload_hash == "sha256:legacy"
    assert legacy.operation == ""
    assert legacy.provider == ""


def create_task_01_database(db_path, *, with_authority_row=False):
    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE jobs (
                job_id TEXT PRIMARY KEY,
                input_fingerprint TEXT NOT NULL,
                status TEXT NOT NULL,
                status_revision INTEGER NOT NULL DEFAULT 0,
                publish_allowed INTEGER NOT NULL DEFAULT 0,
                payload_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE authority_generations (
                generation_id TEXT PRIMARY KEY,
                job_id TEXT NOT NULL REFERENCES jobs(job_id),
                form_id TEXT NOT NULL,
                form_version TEXT NOT NULL,
                ip_profile_version TEXT NOT NULL,
                authority_hash TEXT NOT NULL,
                manifest_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE artifact_bindings (
                artifact_id TEXT PRIMARY KEY,
                job_id TEXT NOT NULL REFERENCES jobs(job_id),
                generation_id TEXT NOT NULL REFERENCES authority_generations(generation_id),
                artifact_type TEXT NOT NULL,
                artifact_hash TEXT NOT NULL,
                metadata_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL
            );
            CREATE TABLE paid_outbox (
                intent_id TEXT PRIMARY KEY,
                job_id TEXT NOT NULL REFERENCES jobs(job_id),
                generation_id TEXT NOT NULL REFERENCES authority_generations(generation_id),
                idempotency_key TEXT NOT NULL UNIQUE,
                request_hash TEXT NOT NULL,
                status TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE rotation_transactions (
                rotation_id TEXT PRIMARY KEY,
                job_id TEXT NOT NULL REFERENCES jobs(job_id),
                from_generation_id TEXT REFERENCES authority_generations(generation_id),
                to_generation_id TEXT NOT NULL REFERENCES authority_generations(generation_id),
                idempotency_key TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL,
                status_revision INTEGER NOT NULL DEFAULT 0,
                payload_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE audit_events (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL REFERENCES jobs(job_id),
                event_type TEXT NOT NULL,
                from_status TEXT NOT NULL,
                to_status TEXT NOT NULL,
                from_revision INTEGER NOT NULL,
                to_revision INTEGER NOT NULL,
                payload_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL
            );
            """
        )
        conn.execute(
            """
            INSERT INTO jobs VALUES (
                'job-1', 'fp-1', 'CREATED', 0, 0, '{}', 'then', 'then'
            )
            """
        )
        if with_authority_row:
            conn.execute(
                """
                INSERT INTO authority_generations VALUES (
                    'legacy-generation', 'job-1', 'solo_talk', 'v1', 'ip-v1',
                    'legacy-hash', '{}', 'then'
                )
                """
            )


def test_initialize_migrates_empty_task_01_authority_schema_in_place(tmp_path):
    db_path = tmp_path / "form-state.sqlite3"
    create_task_01_database(db_path)
    store = FormStateStore(db_path)

    store.initialize()
    generation = store.register_authority_manifest("job-1", authority_manifest())
    store.initialize()

    assert store.current_authority_generation("job-1") == generation
    with sqlite3.connect(db_path) as conn:
        job_columns = {row[1] for row in conn.execute("PRAGMA table_info(jobs)")}
        generation_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(authority_generations)")
        }
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
        assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
        assert conn.execute(
            "SELECT COUNT(*) FROM authority_generations"
        ).fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert {
            row[2]
            for row in conn.execute("PRAGMA foreign_key_list(artifact_bindings)")
        } == {"authority_generations", "jobs"}
    assert {
        "authority_generation_high_watermark",
        "current_authority_generation_id",
    } <= job_columns
    assert {"sequence", "manifest_hash", "manifest_json"} <= generation_columns
    assert "form_id" not in generation_columns


def test_initialize_rejects_nonempty_lossy_task_01_authority_migration(tmp_path):
    db_path = tmp_path / "form-state.sqlite3"
    create_task_01_database(db_path, with_authority_row=True)

    with pytest.raises(SchemaMigrationError, match="cannot migrate"):
        FormStateStore(db_path).initialize()

    with sqlite3.connect(db_path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
        assert conn.execute(
            "SELECT form_id, manifest_json FROM authority_generations"
        ).fetchone() == ("solo_talk", "{}")
        assert "authority_generation_high_watermark" not in {
            row[1] for row in conn.execute("PRAGMA table_info(jobs)")
        }


def test_authority_manifest_is_canonical_immutable_and_hashed(tmp_path):
    store = make_store(tmp_path)
    store.create_job("job-1", input_fingerprint="fp-1")

    generation = store.register_authority_manifest(
        "job-1", authority_manifest(reversed_ids=True)
    )

    canonical = (
        '{"authorization_refs":["auth-1","auth-2"],'
        '"fact_asset_ids":["fact-1","fact-2"],'
        '"ip_profile_version":"ip-v3",'
        '"upstream_refs":["brief-1","script-2"]}'
    )
    assert generation.manifest.fact_asset_ids == ("fact-1", "fact-2")
    assert generation.manifest.authorization_refs == ("auth-1", "auth-2")
    assert generation.manifest.upstream_refs == ("brief-1", "script-2")
    assert generation.manifest_hash == hashlib.sha256(canonical.encode()).hexdigest()
    assert not hasattr(store, "update_authority_manifest")

    with sqlite3.connect(store.db_path) as conn:
        stored = conn.execute(
            "SELECT manifest_json FROM authority_generations"
        ).fetchone()[0]
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute(
                "UPDATE authority_generations SET manifest_json = '{}'"
            )
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute("DELETE FROM authority_generations")
    assert stored == canonical


def test_authority_manifest_hash_is_independent_of_set_input_order(tmp_path):
    first_store = make_store(tmp_path / "first")
    second_store = make_store(tmp_path / "second")
    first_store.create_job("job-1", input_fingerprint="fp-1")
    second_store.create_job("job-1", input_fingerprint="fp-1")

    first = first_store.register_authority_manifest("job-1", authority_manifest())
    second = second_store.register_authority_manifest(
        "job-1", authority_manifest(reversed_ids=True)
    )

    assert first.manifest_hash == second.manifest_hash


def test_new_generation_becomes_current_and_old_generation_is_stale(tmp_path):
    store = make_store(tmp_path)
    store.create_job("job-1", input_fingerprint="fp-1")
    old = store.register_authority_manifest("job-1", authority_manifest())
    new = store.register_authority_manifest(
        "job-1",
        AuthorityManifest(
            ip_profile_version="ip-v4",
            fact_asset_ids=("fact-3",),
            authorization_refs=("auth-3",),
            upstream_refs=("brief-2", "script-3"),
        ),
    )

    assert store.current_authority_generation("job-1") == new
    assert store.read_authority_generation("job-1", old.generation_id) == old
    assert store.assert_current_generation("job-1", new.generation_id) == new
    with pytest.raises(StaleAuthorityError):
        store.assert_current_generation("job-1", old.generation_id)
    assert new.sequence == old.sequence + 1
    assert store.generation_high_watermark("job-1") == new.generation_id


def test_authority_generation_operations_are_isolated_by_job(tmp_path):
    store = make_store(tmp_path)
    store.create_job("job-a", input_fingerprint="fp-a")
    store.create_job("job-b", input_fingerprint="fp-b")
    generation_a = store.register_authority_manifest("job-a", authority_manifest())
    generation_b = store.register_authority_manifest("job-b", authority_manifest())

    assert generation_a.sequence == generation_b.sequence == 1
    with pytest.raises(KeyError):
        store.read_authority_generation("job-b", generation_a.generation_id)
    with pytest.raises(StaleAuthorityError):
        store.assert_current_generation("job-b", generation_a.generation_id)


def test_concurrent_generation_registration_allocates_unique_monotonic_sequences(
    tmp_path,
):
    store = make_store(tmp_path)
    store.create_job("job-1", input_fingerprint="fp-1")

    def register(index):
        return store.register_authority_manifest(
            "job-1",
            AuthorityManifest(
                ip_profile_version="ip-v1",
                fact_asset_ids=(f"fact-{index}",),
                authorization_refs=(f"auth-{index}",),
                upstream_refs=("source-1",),
            ),
        )

    with ThreadPoolExecutor(max_workers=8) as executor:
        generations = list(executor.map(register, range(1, 9)))

    assert sorted(item.sequence for item in generations) == list(range(1, 9))
    assert len({item.generation_id for item in generations}) == 8
    assert store.current_authority_generation("job-1").sequence == 8
    assert store.generation_high_watermark("job-1") == next(
        item.generation_id for item in generations if item.sequence == 8
    )


def test_duplicate_manifest_cannot_be_registered_as_a_new_generation(tmp_path):
    store = make_store(tmp_path)
    store.create_job("job-1", input_fingerprint="fp-1")
    first = store.register_authority_manifest("job-1", authority_manifest())

    with pytest.raises(StateConflictError, match="already registered"):
        store.register_authority_manifest(
            "job-1", authority_manifest(reversed_ids=True)
        )

    assert store.generation_high_watermark("job-1") == first.generation_id


def test_unknown_job_and_missing_generation_fail_closed(tmp_path):
    store = make_store(tmp_path)

    with pytest.raises(KeyError):
        store.register_authority_manifest("missing", authority_manifest())
    with pytest.raises(KeyError):
        store.current_authority_generation("missing")
    with pytest.raises(KeyError):
        store.generation_high_watermark("missing")

    store.create_job("job-1", input_fingerprint="fp-1")
    with pytest.raises(KeyError):
        store.current_authority_generation("job-1")
    with pytest.raises(KeyError):
        store.read_authority_generation("job-1", "missing-generation")


@pytest.mark.parametrize("upstream_refs", [(), ("",), (" source-1",), ("source-1 ",)])
def test_authority_manifest_rejects_empty_or_invalid_upstream_refs(
    tmp_path, upstream_refs
):
    store = make_store(tmp_path)
    store.create_job("job-1", input_fingerprint="fp-1")
    manifest = AuthorityManifest(
        ip_profile_version="ip-v3",
        fact_asset_ids=("fact-1",),
        authorization_refs=("auth-1",),
        upstream_refs=upstream_refs,
    )

    with pytest.raises(ValueError, match="upstream_refs"):
        store.register_authority_manifest("job-1", manifest)


@pytest.mark.parametrize("tamper", ["hash", "manifest", "row_job"])
def test_authority_generation_read_detects_tampering_and_row_mismatch(
    tmp_path, tamper
):
    store = make_store(tmp_path)
    store.create_job("job-1", input_fingerprint="fp-1")
    store.create_job("job-2", input_fingerprint="fp-2")
    generation = store.register_authority_manifest("job-1", authority_manifest())

    with sqlite3.connect(store.db_path) as conn:
        conn.execute("DROP TRIGGER authority_generations_no_update")
        if tamper == "hash":
            conn.execute(
                "UPDATE authority_generations SET manifest_hash = ? WHERE generation_id = ?",
                ("0" * 64, generation.generation_id),
            )
        elif tamper == "manifest":
            conn.execute(
                "UPDATE authority_generations SET manifest_json = '{}' WHERE generation_id = ?",
                (generation.generation_id,),
            )
        else:
            conn.execute(
                "UPDATE authority_generations SET job_id = 'job-2' WHERE generation_id = ?",
                (generation.generation_id,),
            )

    with pytest.raises(AuthorityIntegrityError):
        store.read_authority_generation("job-1", generation.generation_id)


def test_jobs_authority_state_trigger_rejects_pointer_and_watermark_regression(
    tmp_path,
):
    store = make_store(tmp_path)
    store.create_job("job-1", input_fingerprint="fp-1")
    old = store.register_authority_manifest("job-1", authority_manifest())
    current = store.register_authority_manifest(
        "job-1",
        AuthorityManifest(
            ip_profile_version="ip-v4",
            fact_asset_ids=("fact-4",),
            authorization_refs=("auth-4",),
            upstream_refs=("brief-4", "script-4"),
        ),
    )

    with sqlite3.connect(store.db_path) as conn:
        with pytest.raises(sqlite3.IntegrityError, match="authority state"):
            conn.execute(
                """
                UPDATE jobs
                SET authority_generation_high_watermark = 1,
                    current_authority_generation_id = ?
                WHERE job_id = 'job-1'
                """,
                (old.generation_id,),
            )
        with pytest.raises(sqlite3.IntegrityError, match="authority state"):
            conn.execute(
                """
                UPDATE jobs SET current_authority_generation_id = 'missing'
                WHERE job_id = 'job-1'
                """
            )
    assert store.current_authority_generation("job-1") == current


def test_authority_reads_detect_tampered_job_pointer_or_watermark(tmp_path):
    store = make_store(tmp_path)
    store.create_job("job-1", input_fingerprint="fp-1")
    generation = store.register_authority_manifest("job-1", authority_manifest())

    with sqlite3.connect(store.db_path) as conn:
        conn.execute("DROP TRIGGER jobs_authority_state_no_regression")
        conn.execute(
            """
            UPDATE jobs SET authority_generation_high_watermark = 0,
                current_authority_generation_id = NULL
            WHERE job_id = 'job-1'
            """
        )

    with pytest.raises(AuthorityIntegrityError):
        store.current_authority_generation("job-1")
    with pytest.raises(AuthorityIntegrityError):
        store.generation_high_watermark("job-1")
    with pytest.raises(AuthorityIntegrityError):
        store.read_authority_generation("job-1", generation.generation_id)
    with pytest.raises(AuthorityIntegrityError):
        store.assert_current_generation("job-1", generation.generation_id)


def test_authority_registration_rejects_rolled_back_current_pointer(tmp_path):
    store = make_store(tmp_path)
    store.create_job("job-1", input_fingerprint="fp-1")
    old = store.register_authority_manifest(
        "job-1",
        AuthorityManifest(
            ip_profile_version="ip-v4",
            fact_asset_ids=("fact-4",),
            authorization_refs=("auth-4",),
            upstream_refs=("source-4",),
        ),
    )
    current = store.register_authority_manifest(
        "job-1",
        AuthorityManifest(
            ip_profile_version="ip-v6",
            fact_asset_ids=("fact-6",),
            authorization_refs=("auth-6",),
            upstream_refs=("source-6",),
        ),
    )

    with sqlite3.connect(store.db_path) as conn:
        conn.execute("DROP TRIGGER jobs_authority_state_no_regression")
        conn.execute(
            """
            UPDATE jobs SET current_authority_generation_id = ?
            WHERE job_id = 'job-1'
            """,
            (old.generation_id,),
        )

    with pytest.raises(AuthorityIntegrityError):
        store.register_authority_manifest(
            "job-1",
            AuthorityManifest(
                ip_profile_version="ip-v5",
                fact_asset_ids=("fact-5",),
                authorization_refs=("auth-5",),
                upstream_refs=("source-5",),
            ),
        )

    with sqlite3.connect(store.db_path) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM authority_generations WHERE job_id = 'job-1'"
        ).fetchone()[0] == 2
        assert conn.execute(
            """
            SELECT authority_generation_high_watermark,
                   current_authority_generation_id
            FROM jobs WHERE job_id = 'job-1'
            """
        ).fetchone() == (2, old.generation_id)
    assert current.sequence == 2


@pytest.mark.parametrize(
    ("ip_version", "upstream_refs"),
    [
        ("ip-v3", ("source-5",)),
        ("ip-v5", ("source-3",)),
        ("ip-v5", ("renamed-3",)),
    ],
)
def test_authority_registration_rejects_upstream_version_or_namespace_rollback(
    tmp_path, ip_version, upstream_refs
):
    store = make_store(tmp_path)
    store.create_job("job-1", input_fingerprint="fp-1")
    current = store.register_authority_manifest(
        "job-1",
        AuthorityManifest(
            ip_profile_version="ip-v4",
            fact_asset_ids=("fact-4",),
            authorization_refs=("auth-4",),
            upstream_refs=("source-4",),
        ),
    )

    with pytest.raises(ValueError, match="rollback|namespace"):
        store.register_authority_manifest(
            "job-1",
            AuthorityManifest(
                ip_profile_version=ip_version,
                fact_asset_ids=("fact-next",),
                authorization_refs=("auth-next",),
                upstream_refs=upstream_refs,
            ),
        )
    assert store.current_authority_generation("job-1") == current


@pytest.mark.parametrize(
    ("ip_version", "upstream_refs"),
    [("latest", ("source-1",)), ("ip-v1", ("source-latest",))],
)
def test_authority_registration_rejects_unordered_version_tokens(
    tmp_path, ip_version, upstream_refs
):
    store = make_store(tmp_path)
    store.create_job("job-1", input_fingerprint="fp-1")

    with pytest.raises(ValueError, match="version token"):
        store.register_authority_manifest(
            "job-1",
            AuthorityManifest(
                ip_profile_version=ip_version,
                fact_asset_ids=("fact-1",),
                authorization_refs=("auth-1",),
                upstream_refs=upstream_refs,
            ),
        )


def test_transactional_authority_assertion_rejects_stale_generation(tmp_path):
    store = make_store(tmp_path)
    store.create_job("job-1", input_fingerprint="fp-1")
    old = store.register_authority_manifest("job-1", authority_manifest())
    current = store.register_authority_manifest(
        "job-1",
        AuthorityManifest(
            ip_profile_version="ip-v4",
            fact_asset_ids=("fact-4",),
            authorization_refs=("auth-4",),
            upstream_refs=("brief-4", "script-4"),
        ),
    )

    with store._connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        with pytest.raises(StaleAuthorityError):
            store._assert_current_generation_in_transaction(
                conn, "job-1", old.generation_id
            )
        assert store._assert_current_generation_in_transaction(
            conn, "job-1", current.generation_id
        ) == current


def test_initialize_creates_authoritative_tables(tmp_path):
    store = FormStateStore(tmp_path / "form-state.sqlite3")
    store.initialize()

    with sqlite3.connect(tmp_path / "form-state.sqlite3") as conn:
        table_names = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }

    assert {
        "jobs",
        "authority_generations",
        "artifact_bindings",
        "paid_outbox",
        "rotation_transactions",
        "audit_events",
    } <= table_names


def test_transition_uses_status_revision_cas(tmp_path):
    store = make_store(tmp_path)
    store.create_job("job-1", input_fingerprint="fp-1")
    store.transition(
        "job-1", expected_revision=0, status="FORM_OPTIONS_READY"
    )

    with pytest.raises(StateConflictError):
        store.transition(
            "job-1", expected_revision=0, status="FORM_CONFIRMED"
        )


def test_new_jobs_default_to_non_publishable(tmp_path):
    snapshot = make_store(tmp_path).create_job(
        "job-1", input_fingerprint="fp-1"
    )

    assert snapshot.status_revision == 0
    assert snapshot.publish_allowed is False


def test_transition_updates_state_and_appends_audit_in_one_commit(tmp_path):
    db_path = tmp_path / "form-state.sqlite3"
    store = make_store(tmp_path)
    store.create_job("job-1", input_fingerprint="fp-1")

    snapshot = store.transition(
        "job-1",
        expected_revision=0,
        status="FORM_OPTIONS_READY",
        payload={"form_ids": ["solo_talk", "ip_qa"]},
    )

    assert snapshot.status == "FORM_OPTIONS_READY"
    assert snapshot.status_revision == 1
    assert snapshot.payload == {"form_ids": ["solo_talk", "ip_qa"]}
    with sqlite3.connect(db_path) as conn:
        audit = conn.execute(
            """
            SELECT job_id, event_type, from_revision, to_revision
            FROM audit_events
            WHERE job_id = ?
            """,
            ("job-1",),
        ).fetchone()
    assert audit == ("job-1", "STATUS_TRANSITION", 0, 1)


def test_transition_rolls_back_status_payload_and_revision_when_audit_insert_fails(
    tmp_path,
):
    db_path = tmp_path / "form-state.sqlite3"
    store = make_store(tmp_path)
    store.create_job("job-1", input_fingerprint="fp-1")
    store.transition(
        "job-1",
        expected_revision=0,
        status="FORM_OPTIONS_READY",
        payload={"form_ids": ["solo_talk"]},
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TRIGGER reject_audit
            BEFORE INSERT ON audit_events
            BEGIN
                SELECT RAISE(ABORT, 'audit rejected');
            END
            """
        )

    with pytest.raises(sqlite3.IntegrityError, match="audit rejected"):
        store.transition(
            "job-1",
            expected_revision=1,
            status="FORM_CONFIRMED",
            payload={"form_id": "ip_qa"},
        )

    snapshot = store.read_job("job-1")
    assert snapshot.status == "FORM_OPTIONS_READY"
    assert snapshot.payload == {"form_ids": ["solo_talk"]}
    assert snapshot.status_revision == 1


def test_first_read_migrates_legacy_json_once(tmp_path):
    legacy = tmp_path / "job.json"
    legacy.write_text(
        json.dumps({"job_id": "job-1", "status": "FORM_OPTIONS_READY"}),
        encoding="utf-8",
    )
    store = FormStateStore(tmp_path / "form-state.sqlite3", mirror_path=legacy)
    store.initialize()

    snapshot = store.load_or_migrate_job("job-1", legacy)
    second = store.load_or_migrate_job("job-1", legacy)

    assert snapshot.status == "FORM_OPTIONS_READY"
    assert second == snapshot
    with sqlite3.connect(store.db_path) as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM audit_events WHERE job_id = ? AND event_type = ?",
            ("job-1", "legacy_migrated"),
        ).fetchone()[0]
    assert count == 1


def test_concurrent_first_reads_import_and_audit_once(tmp_path):
    legacy = tmp_path / "job.json"
    legacy.write_text(
        json.dumps({"job_id": "job-1", "status": "FORM_OPTIONS_READY"}),
        encoding="utf-8",
    )
    store = FormStateStore(tmp_path / "form-state.sqlite3", mirror_path=legacy)
    store.initialize()

    with ThreadPoolExecutor(max_workers=8) as executor:
        snapshots = list(
            executor.map(
                lambda _: store.load_or_migrate_job("job-1", legacy), range(8)
            )
        )

    assert {snapshot.status for snapshot in snapshots} == {"FORM_OPTIONS_READY"}
    with sqlite3.connect(store.db_path) as conn:
        jobs = conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE job_id = ?", ("job-1",)
        ).fetchone()[0]
        audits = conn.execute(
            "SELECT COUNT(*) FROM audit_events WHERE job_id = ? AND event_type = ?",
            ("job-1", "legacy_migrated"),
        ).fetchone()[0]
    assert (jobs, audits) == (1, 1)


@pytest.mark.parametrize(
    "legacy_text",
    [
        "{not-json",
        json.dumps({"job_id": "job-1"}),
        json.dumps({"job_id": "another-job", "status": "CREATED"}),
    ],
)
def test_invalid_legacy_payload_fails_closed_without_partial_job(
    tmp_path, legacy_text
):
    legacy = tmp_path / "job.json"
    legacy.write_text(legacy_text, encoding="utf-8")
    store = FormStateStore(tmp_path / "form-state.sqlite3", mirror_path=legacy)
    store.initialize()

    with pytest.raises(MigrationError):
        store.load_or_migrate_job("job-1", legacy)

    with sqlite3.connect(store.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0] == 0


def test_json_mirror_cannot_overwrite_sqlite_state(tmp_path):
    mirror = tmp_path / "job.json"
    store = FormStateStore(tmp_path / "form-state.sqlite3", mirror_path=mirror)
    store.initialize()
    store.create_job("job-1", input_fingerprint="fp-1")
    authoritative = store.transition(
        "job-1", expected_revision=0, status="FORM_OPTIONS_READY"
    )
    store.write_compatibility_mirror("job-1")
    mirror.write_text(
        json.dumps({"job_id": "job-1", "status": "FORM_CONFIRMED"}),
        encoding="utf-8",
    )

    loaded = store.load_or_migrate_job("job-1", mirror)

    assert loaded == authoritative
    assert store.read_job("job-1").status == "FORM_OPTIONS_READY"


def test_late_old_snapshot_writer_cannot_regress_mirror_revision(
    tmp_path, monkeypatch
):
    mirror = tmp_path / "job.json"
    db_path = tmp_path / "form-state.sqlite3"
    old_store = FormStateStore(db_path, mirror_path=mirror)
    new_store = FormStateStore(db_path, mirror_path=mirror)
    old_store.initialize()
    old_store.create_job("job-1", input_fingerprint="fp-1")
    old_store.transition("job-1", expected_revision=0, status="REVISION_ONE")

    old_snapshot_ready = Event()
    release_old_snapshot = Event()
    new_writer_finished = Event()
    original_old_read = old_store.read_job

    def delayed_old_read(job_id):
        snapshot = original_old_read(job_id)
        old_snapshot_ready.set()
        assert release_old_snapshot.wait(timeout=2)
        return snapshot

    def write_new_mirror():
        try:
            return new_store.write_compatibility_mirror("job-1")
        finally:
            new_writer_finished.set()

    monkeypatch.setattr(old_store, "read_job", delayed_old_read)
    with ThreadPoolExecutor(max_workers=2) as executor:
        old_writer = executor.submit(old_store.write_compatibility_mirror, "job-1")
        assert old_snapshot_ready.wait(timeout=2)
        new_store.transition("job-1", expected_revision=1, status="REVISION_TWO")
        new_writer = executor.submit(write_new_mirror)
        new_finished_before_old_release = new_writer_finished.wait(timeout=0.5)
        release_old_snapshot.set()
        assert old_writer.result(timeout=2) == mirror
        assert new_writer.result(timeout=2) == mirror

    assert new_finished_before_old_release is True
    assert old_writer.done()
    assert new_writer.done()

    persisted = json.loads(mirror.read_text(encoding="utf-8"))
    assert persisted["status_revision"] == 2
    assert persisted["status"] == "REVISION_TWO"


def test_mirror_path_rejects_a_different_job_owner(tmp_path):
    mirror = tmp_path / "shared.json"
    store = FormStateStore(tmp_path / "form-state.sqlite3", mirror_path=mirror)
    store.initialize()
    store.create_job("job-a", input_fingerprint="fp-a")
    store.create_job("job-b", input_fingerprint="fp-b")
    store.transition("job-a", expected_revision=0, status="JOB_A_READY")
    store.write_compatibility_mirror("job-a")

    with pytest.raises(
        form_state_store.MirrorConflictError, match="job-a|job-b|owner"
    ):
        store.write_compatibility_mirror("job-b")

    persisted = json.loads(mirror.read_text(encoding="utf-8"))
    assert persisted["job_id"] == "job-a"
    assert persisted["status"] == "JOB_A_READY"


def test_mirror_lock_registry_releases_sequential_dynamic_paths(tmp_path):
    initial_entries = len(form_state_store._MIRROR_LOCKS)

    for index in range(32):
        root = tmp_path / str(index)
        store = FormStateStore(
            root / "form-state.sqlite3", mirror_path=root / "job.json"
        )
        store.initialize()
        store.create_job(f"job-{index}", input_fingerprint=f"fp-{index}")
        store.write_compatibility_mirror(f"job-{index}")

    assert len(form_state_store._MIRROR_LOCKS) == initial_entries


def test_artifact_binding_rejects_a_stale_authority_generation(tmp_path):
    store = make_store(tmp_path)
    store.create_job("job-1", input_fingerprint="fp-1")
    old = store.register_authority_manifest("job-1", authority_manifest())
    store.register_authority_manifest(
        "job-1",
        AuthorityManifest(
            ip_profile_version="ip-v4",
            fact_asset_ids=("fact-1", "fact-2"),
            authorization_refs=("auth-1", "auth-2"),
            upstream_refs=("brief-1", "script-2"),
        ),
    )

    with pytest.raises(StaleAuthorityError):
        store.bind_artifact(
            "job-1",
            artifact_id="plan-1",
            artifact_type="director_plan",
            generation_id=old.generation_id,
            content_hash="sha256:plan-1",
            source_segment_ids=(),
        )


def test_artifact_binding_is_append_only_and_exactly_idempotent(tmp_path):
    store = make_store(tmp_path)
    store.create_job("job-1", input_fingerprint="fp-1")
    generation = store.register_authority_manifest("job-1", authority_manifest())

    first = store.bind_artifact(
        "job-1",
        artifact_id="plan-1",
        artifact_type="director_plan",
        generation_id=generation.generation_id,
        content_hash="sha256:plan-1",
        source_segment_ids=("seg-2", "seg-1", "seg-1"),
    )
    repeated = store.bind_artifact(
        "job-1",
        artifact_id="plan-1",
        artifact_type="director_plan",
        generation_id=generation.generation_id,
        content_hash="sha256:plan-1",
        source_segment_ids=("seg-1", "seg-2"),
    )

    assert repeated == first
    assert first.content_hash == "sha256:plan-1"
    assert first.source_segment_ids == ("seg-1", "seg-2")
    assert first.usable is True
    assert first.tombstoned is False
    with pytest.raises(StateConflictError):
        store.bind_artifact(
            "job-1",
            artifact_id="plan-1",
            artifact_type="director_plan",
            generation_id=generation.generation_id,
            content_hash="sha256:replacement",
            source_segment_ids=("seg-1", "seg-2"),
        )


def test_artifact_usability_rejects_source_hash_generation_and_job_replacement(tmp_path):
    store = make_store(tmp_path)
    store.create_job("job-1", input_fingerprint="fp-1")
    store.create_job("job-2", input_fingerprint="fp-2")
    generation = store.register_authority_manifest("job-1", authority_manifest())
    store.bind_artifact(
        "job-1",
        artifact_id="render-1",
        artifact_type="render_plan",
        generation_id=generation.generation_id,
        content_hash="sha256:render-1",
        source_segment_ids=("seg-1",),
    )

    store.assert_artifact_usable(
        "job-1",
        "render-1",
        generation_id=generation.generation_id,
        content_hash="sha256:render-1",
        source_segment_ids=("seg-1",),
    )
    for changes in (
        {"content_hash": "sha256:replacement"},
        {"source_segment_ids": ("seg-2",)},
    ):
        with pytest.raises(StaleAuthorityError):
            store.assert_artifact_usable(
                "job-1",
                "render-1",
                generation_id=generation.generation_id,
                content_hash=changes.get("content_hash", "sha256:render-1"),
                source_segment_ids=changes.get("source_segment_ids", ("seg-1",)),
            )
    with pytest.raises(StaleAuthorityError):
        store.assert_artifact_usable(
            "job-2",
            "render-1",
            generation_id=generation.generation_id,
            content_hash="sha256:render-1",
            source_segment_ids=("seg-1",),
        )


def test_nonempty_legacy_artifact_migration_fails_closed_and_preserves_data(tmp_path):
    store = make_store(tmp_path)
    store.create_job("job-1", input_fingerprint="fp-1")
    generation = store.register_authority_manifest("job-1", authority_manifest())
    replace_artifact_table_with_legacy_schema(
        store,
        rows=(
            (
                "legacy-1",
                "job-1",
                generation.generation_id,
                "render_plan",
                "sha256:legacy",
                "{}",
                "then",
            ),
        ),
    )

    with pytest.raises(SchemaMigrationError, match="artifact"):
        store.initialize()

    with sqlite3.connect(store.db_path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(artifact_bindings)")}
        row = conn.execute(
            "SELECT artifact_id, metadata_json FROM artifact_bindings"
        ).fetchone()
    assert "integrity_hash" not in columns
    assert row == ("legacy-1", "{}")


def test_empty_legacy_artifact_table_upgrades_and_reinitialize_is_idempotent(tmp_path):
    store = make_store(tmp_path)
    store.create_job("job-1", input_fingerprint="fp-1")
    replace_artifact_table_with_legacy_schema(store)

    store.initialize()
    store.initialize()

    with sqlite3.connect(store.db_path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(artifact_bindings)")}
        primary_key = [row[1] for row in conn.execute("PRAGMA table_info(artifact_bindings)") if row[5]]
    assert {"source_segment_ids_json", "usable", "tombstoned", "integrity_hash"} <= columns
    assert primary_key == ["job_id", "artifact_id"]


def test_different_jobs_may_bind_the_same_artifact_id(tmp_path):
    store = make_store(tmp_path)
    store.create_job("job-1", input_fingerprint="fp-1")
    store.create_job("job-2", input_fingerprint="fp-2")
    generation_1 = store.register_authority_manifest("job-1", authority_manifest())
    generation_2 = store.register_authority_manifest("job-2", authority_manifest())

    first = store.bind_artifact(
        "job-1", artifact_id="shared", artifact_type="asset",
        generation_id=generation_1.generation_id, content_hash="sha256:one",
        source_segment_ids=(),
    )
    second = store.bind_artifact(
        "job-2", artifact_id="shared", artifact_type="asset",
        generation_id=generation_2.generation_id, content_hash="sha256:two",
        source_segment_ids=(),
    )

    assert first.artifact_id == second.artifact_id == "shared"
    assert first.job_id == "job-1"
    assert second.job_id == "job-2"


@pytest.mark.parametrize("artifact_type", ["director_plan", "render_plan"])
def test_plan_and_render_bindings_reject_empty_sources_for_current_generation(
    tmp_path, artifact_type
):
    store = make_store(tmp_path)
    store.create_job("job-1", input_fingerprint="fp-1")
    generation = store.register_authority_manifest("job-1", authority_manifest())

    with pytest.raises(ValueError, match="source_segment_ids"):
        store.bind_artifact(
            "job-1", artifact_id=artifact_type, artifact_type=artifact_type,
            generation_id=generation.generation_id, content_hash="sha256:plan",
            source_segment_ids=(),
        )


@pytest.mark.parametrize(
    ("field", "value", "error"),
    [
        ("artifact_type", "other_type", StateConflictError),
        ("generation_id", "job-1:authority:00000000000000000001", StaleAuthorityError),
        ("source_segment_ids", ("seg-2",), StateConflictError),
    ],
)
def test_artifact_replay_conflicts_on_type_generation_or_sources(
    tmp_path, field, value, error
):
    store = make_store(tmp_path)
    store.create_job("job-1", input_fingerprint="fp-1")
    generation = store.register_authority_manifest("job-1", authority_manifest())
    store.bind_artifact(
        "job-1", artifact_id="asset-1", artifact_type="asset",
        generation_id=generation.generation_id, content_hash="sha256:asset",
        source_segment_ids=("seg-1",),
    )
    if field == "generation_id":
        snapshot = store.read_job("job-1")
        store.rotate_authority(
            "job-1",
            expected_revision=snapshot.status_revision,
            change_kind="content",
            manifest=AuthorityManifest(
                ip_profile_version="ip-v4",
                fact_asset_ids=("fact-3",),
                authorization_refs=("auth-3",),
                upstream_refs=("brief-2", "script-3"),
            ),
            reason="test stale artifact replay",
        )
    arguments = {
        "artifact_type": "asset",
        "generation_id": generation.generation_id,
        "content_hash": "sha256:asset",
        "source_segment_ids": ("seg-1",),
    }
    arguments[field] = value

    with pytest.raises(error):
        store.bind_artifact("job-1", artifact_id="asset-1", **arguments)


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("artifact_type", "tampered_type"),
        ("created_at", "tampered-time"),
        ("metadata_json", '{"unexpected":true}'),
        ("source_segment_ids_json", '["tampered"]'),
        ("artifact_hash", "sha256:tampered"),
    ],
)
def test_artifact_read_detects_binding_row_tampering(tmp_path, column, value):
    store = make_store(tmp_path)
    store.create_job("job-1", input_fingerprint="fp-1")
    generation = store.register_authority_manifest("job-1", authority_manifest())
    store.bind_artifact(
        "job-1", artifact_id="asset-1", artifact_type="asset",
        generation_id=generation.generation_id, content_hash="sha256:asset",
        source_segment_ids=("seg-1",),
    )

    with sqlite3.connect(store.db_path) as conn:
        conn.execute("DROP TRIGGER artifact_bindings_no_update")
        conn.execute(
            f"UPDATE artifact_bindings SET {column} = ? WHERE job_id = ? AND artifact_id = ?",
            (value, "job-1", "asset-1"),
        )

    with pytest.raises(AuthorityIntegrityError):
        store.read_artifact_binding("job-1", "asset-1")


def test_artifact_read_rejects_malformed_persisted_row(tmp_path):
    store = make_store(tmp_path)
    store.create_job("job-1", input_fingerprint="fp-1")
    generation = store.register_authority_manifest("job-1", authority_manifest())
    store.bind_artifact(
        "job-1", artifact_id="asset-1", artifact_type="asset",
        generation_id=generation.generation_id, content_hash="sha256:asset",
        source_segment_ids=(),
    )

    with sqlite3.connect(store.db_path) as conn:
        conn.execute("DROP TRIGGER artifact_bindings_no_update")
        conn.execute(
            "UPDATE artifact_bindings SET metadata_json = '{malformed' "
            "WHERE job_id = 'job-1' AND artifact_id = 'asset-1'"
        )

    with pytest.raises(AuthorityIntegrityError):
        store.assert_artifact_usable(
            "job-1", "asset-1", generation_id=generation.generation_id,
            content_hash="sha256:asset", source_segment_ids=(),
        )


def test_artifact_bindings_are_protected_from_update_and_delete(tmp_path):
    store = make_store(tmp_path)
    store.create_job("job-1", input_fingerprint="fp-1")
    generation = store.register_authority_manifest("job-1", authority_manifest())
    store.bind_artifact(
        "job-1", artifact_id="asset-1", artifact_type="asset",
        generation_id=generation.generation_id, content_hash="sha256:asset",
        source_segment_ids=(),
    )

    with sqlite3.connect(store.db_path) as conn:
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute(
                "UPDATE artifact_bindings SET artifact_hash = 'sha256:other' "
                "WHERE job_id = 'job-1' AND artifact_id = 'asset-1'"
            )
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute(
                "DELETE FROM artifact_bindings WHERE job_id = 'job-1' AND artifact_id = 'asset-1'"
            )


def _rotation_manifest(version=4):
    return AuthorityManifest(
        ip_profile_version=f"ip-v{version}",
        fact_asset_ids=(f"fact-{version}",),
        authorization_refs=(f"auth-{version}",),
        upstream_refs=(f"brief-{version - 2}", f"script-{version - 1}"),
    )


def _rotation_fixture(tmp_path, *, job_id="job-rotation"):
    store = make_store(tmp_path)
    created = store.create_job(job_id, input_fingerprint="fp-rotation")
    generation = store.register_authority_manifest(job_id, authority_manifest())
    artifacts = [
        store.bind_artifact(
            job_id,
            artifact_id="director-old",
            artifact_type="director_plan",
            generation_id=generation.generation_id,
            content_hash="sha256:director-old",
            source_segment_ids=("segment-1",),
        ),
        store.bind_artifact(
            job_id,
            artifact_id="render-old",
            artifact_type="render_plan",
            generation_id=generation.generation_id,
            content_hash="sha256:render-old",
            source_segment_ids=("segment-1",),
        ),
        store.bind_artifact(
            job_id,
            artifact_id="qa-old",
            artifact_type="form_qa",
            generation_id=generation.generation_id,
            content_hash="sha256:qa-old",
            source_segment_ids=("segment-1",),
        ),
    ]
    confirmed = store.transition(
        job_id,
        expected_revision=created.status_revision,
        status="FORM_CONFIRMED",
        payload={
            "state": "awaiting_final_review",
            "stage": "FORM_CONFIRMED",
            "content_review": {"content_revision": 7},
            "form_selection": {
                "form_id": "vlog-process-v1",
                "form_type": "vlog_process",
                "form_version": "1.0.0",
            },
            "director_plan": {"artifact_id": "director-old"},
            "render_plan": {"artifact_id": "render-old"},
            "form_qa": {"artifact_id": "qa-old", "passed": True},
        },
    )
    return store, generation, artifacts, confirmed


def test_content_rotation_invalidates_form_plan_and_artifacts_atomically(tmp_path):
    store, old_generation, artifacts, confirmed = _rotation_fixture(tmp_path)
    with sqlite3.connect(store.db_path) as conn:
        conn.execute(
            "UPDATE jobs SET publish_allowed = 1 WHERE job_id = ?",
            (confirmed.job_id,),
        )

    result = store.rotate_authority(
        confirmed.job_id,
        expected_revision=confirmed.status_revision,
        change_kind="content",
        manifest=_rotation_manifest(),
        reason="approved content update",
    )

    current = store.read_job(confirmed.job_id)
    assert result.status == "FORM_SELECTION_REQUIRED"
    assert result.old_generation_id == old_generation.generation_id
    assert result.new_generation_id != old_generation.generation_id
    assert result.status_revision == confirmed.status_revision + 1
    assert current.status == result.status
    assert current.status_revision == result.status_revision
    assert current.publish_allowed is False
    assert current.payload["stage"] == "FORM_SELECTION_REQUIRED"
    assert current.payload["state"] == "awaiting_form_selection"
    assert current.payload["content_review"] == {"content_revision": 7}
    assert "form_selection" not in current.payload
    assert "director_plan" not in current.payload
    assert "render_plan" not in current.payload
    assert "form_qa" not in current.payload
    assert store.list_usable_artifacts(confirmed.job_id) == []
    assert store.current_authority_generation(confirmed.job_id).generation_id == result.new_generation_id
    assert store.read_authority_generation(
        confirmed.job_id, old_generation.generation_id
    ) == old_generation
    for artifact in artifacts:
        tombstone = store.read_artifact_binding(confirmed.job_id, artifact.artifact_id)
        assert tombstone.usable is False
        assert tombstone.tombstoned is True
        assert tombstone.integrity_hash != artifact.integrity_hash
        with pytest.raises(StaleAuthorityError):
            store.assert_artifact_usable(
                confirmed.job_id,
                artifact.artifact_id,
                generation_id=old_generation.generation_id,
                content_hash=artifact.artifact_hash,
                source_segment_ids=artifact.source_segment_ids,
            )
    with sqlite3.connect(store.db_path) as conn:
        rotation = conn.execute(
            "SELECT * FROM rotation_transactions WHERE rotation_id = ?",
            (result.rotation_id,),
        ).fetchone()
        audit = conn.execute(
            "SELECT event_type, from_revision, to_revision FROM audit_events "
            "WHERE job_id = ? ORDER BY event_id DESC LIMIT 1",
            (confirmed.job_id,),
        ).fetchone()
    assert rotation is not None
    assert rotation[1] == confirmed.job_id
    assert rotation[2] == old_generation.generation_id
    assert rotation[3] == result.new_generation_id
    assert rotation[5] == "COMMITTED"
    assert audit == (
        "AUTHORITY_ROTATED",
        confirmed.status_revision,
        result.status_revision,
    )


@pytest.mark.parametrize("change_kind", ("fact_asset", "authorization"))
def test_non_content_rotation_preserves_form_and_requires_asset_revalidation(
    tmp_path, change_kind
):
    store, old_generation, _artifacts, confirmed = _rotation_fixture(tmp_path)

    result = store.rotate_authority(
        confirmed.job_id,
        expected_revision=confirmed.status_revision,
        change_kind=change_kind,
        manifest=_rotation_manifest(),
        reason=f"{change_kind} authority changed",
    )

    current = store.read_job(confirmed.job_id)
    assert result.status == "FORM_ASSET_REVALIDATION_REQUIRED"
    assert current.payload["stage"] == "FORM_ASSET_REVALIDATION_REQUIRED"
    assert current.payload["state"] == "awaiting_form_asset_revalidation"
    assert current.payload["form_selection"] == confirmed.payload["form_selection"]
    assert current.payload["content_review"] == confirmed.payload["content_review"]
    contract = current.payload["form_asset_revalidation"]
    assert contract["required"] is True
    assert contract["change_kind"] == change_kind
    assert contract["from_generation_id"] == old_generation.generation_id
    assert contract["to_generation_id"] == result.new_generation_id
    assert "director_plan" not in current.payload
    assert "render_plan" not in current.payload
    assert current.publish_allowed is False


def test_stale_rotation_writer_cannot_create_generation_or_invalidate(tmp_path):
    store, old_generation, artifacts, confirmed = _rotation_fixture(tmp_path)

    with pytest.raises(StateConflictError):
        store.rotate_authority(
            confirmed.job_id,
            expected_revision=confirmed.status_revision - 1,
            change_kind="content",
            manifest=_rotation_manifest(),
            reason="stale writer",
        )

    assert store.read_job(confirmed.job_id) == confirmed
    assert store.current_authority_generation(confirmed.job_id) == old_generation
    assert [item.artifact_id for item in store.list_usable_artifacts(confirmed.job_id)] == [
        item.artifact_id for item in artifacts
    ]
    with sqlite3.connect(store.db_path) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM authority_generations WHERE job_id = ?",
            (confirmed.job_id,),
        ).fetchone()[0] == 1
        assert conn.execute(
            "SELECT COUNT(*) FROM rotation_transactions WHERE job_id = ?",
            (confirmed.job_id,),
        ).fetchone()[0] == 0


@pytest.mark.parametrize(
    ("change_kind", "manifest", "error"),
    (
        ("unknown", _rotation_manifest(), ValueError),
        (
            "content",
            AuthorityManifest(
                "ip-v2", ("fact-4",), ("auth-4",), ("brief-2", "script-3")
            ),
            ValueError,
        ),
        ("content", authority_manifest(), StateConflictError),
    ),
)
def test_invalid_or_duplicate_rotation_fails_closed(
    tmp_path, change_kind, manifest, error
):
    store, old_generation, artifacts, confirmed = _rotation_fixture(tmp_path)

    with pytest.raises(error):
        store.rotate_authority(
            confirmed.job_id,
            expected_revision=confirmed.status_revision,
            change_kind=change_kind,
            manifest=manifest,
            reason="invalid rotation",
        )

    assert store.read_job(confirmed.job_id) == confirmed
    assert store.current_authority_generation(confirmed.job_id) == old_generation
    assert len(store.list_usable_artifacts(confirmed.job_id)) == len(artifacts)
    with sqlite3.connect(store.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM rotation_transactions").fetchone()[0] == 0


def test_repeated_rotation_request_is_not_replayed_or_duplicated(tmp_path):
    store, _old_generation, _artifacts, confirmed = _rotation_fixture(tmp_path)
    first = store.rotate_authority(
        confirmed.job_id,
        expected_revision=confirmed.status_revision,
        change_kind="content",
        manifest=_rotation_manifest(),
        reason="same request",
    )

    with pytest.raises(StateConflictError):
        store.rotate_authority(
            confirmed.job_id,
            expected_revision=confirmed.status_revision,
            change_kind="content",
            manifest=_rotation_manifest(),
            reason="same request",
        )

    assert store.current_authority_generation(confirmed.job_id).generation_id == first.new_generation_id
    with sqlite3.connect(store.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM rotation_transactions").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM authority_generations").fetchone()[0] == 2


def test_rotation_quarantines_undispatched_paid_work_and_marks_dispatching_for_reconciliation(
    tmp_path,
):
    store, generation, artifact, confirmed = _confirmed_paid_fixture(tmp_path)
    pending, current = _create_paid_intent(
        store, generation, artifact, confirmed, idempotency_key="rotation-pending"
    )
    claimed_intent, current = _create_paid_intent(
        store, generation, artifact, current, idempotency_key="rotation-claimed"
    )
    claimed, current = store.claim_paid_intent(
        claimed_intent.intent_id,
        lease_owner="claimed-owner",
        expected_revision=current.status_revision,
    )
    dispatch_intent, current = _create_paid_intent(
        store, generation, artifact, current, idempotency_key="rotation-dispatch"
    )
    dispatch_claimed, current = store.claim_paid_intent(
        dispatch_intent.intent_id,
        lease_owner="dispatch-owner",
        expected_revision=current.status_revision,
    )
    dispatching, current = store.recheck_paid_intent(
        dispatch_claimed.intent_id,
        lease_owner="dispatch-owner",
        expected_revision=current.status_revision,
    )

    result = store.rotate_authority(
        confirmed.job_id,
        expected_revision=current.status_revision,
        change_kind="authorization",
        manifest=_rotation_manifest(),
        reason="authorization revoked",
    )

    rotated_pending = store.read_paid_intent(pending.intent_id)
    rotated_claimed = store.read_paid_intent(claimed.intent_id)
    rotated_dispatching = store.read_paid_intent(dispatching.intent_id)
    assert rotated_pending.status == "QUARANTINED"
    assert rotated_claimed.status == "QUARANTINED"
    assert rotated_claimed.lease_owner is None
    assert "authority rotation" in rotated_pending.quarantine_reason
    assert rotated_dispatching.status == "RECONCILIATION_REQUIRED"
    assert rotated_dispatching.lease_owner == "dispatch-owner"
    assert rotated_dispatching.provider_receipt_ref is None
    assert "receipt reconciliation" in rotated_dispatching.quarantine_reason

    from app.one_click_jobs import execute_paid_outbox_intent

    provider_calls = []
    for intent in (rotated_pending, rotated_claimed, rotated_dispatching):
        assert execute_paid_outbox_intent(
            state_store=store,
            intent_id=intent.intent_id,
            lease_owner="new-worker",
            expected_revision=result.status_revision,
            provider_call=lambda paid: provider_calls.append(paid),
        ) is None
    assert provider_calls == []


def test_rotation_rolls_back_every_write_when_audit_insert_fails(tmp_path):
    store, old_generation, artifacts, confirmed = _rotation_fixture(tmp_path)
    with sqlite3.connect(store.db_path) as conn:
        conn.execute(
            """
            CREATE TRIGGER reject_rotation_audit
            BEFORE INSERT ON audit_events
            WHEN NEW.event_type = 'AUTHORITY_ROTATED'
            BEGIN
                SELECT RAISE(ABORT, 'rotation audit rejected');
            END
            """
        )

    with pytest.raises(sqlite3.IntegrityError, match="rotation audit rejected"):
        store.rotate_authority(
            confirmed.job_id,
            expected_revision=confirmed.status_revision,
            change_kind="content",
            manifest=_rotation_manifest(),
            reason="must roll back",
        )

    assert store.read_job(confirmed.job_id) == confirmed
    assert store.current_authority_generation(confirmed.job_id) == old_generation
    assert len(store.list_usable_artifacts(confirmed.job_id)) == len(artifacts)
    with sqlite3.connect(store.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM authority_generations").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM rotation_transactions").fetchone()[0] == 0


def test_concurrent_rotation_writers_allow_exactly_one_commit(tmp_path):
    store, _old_generation, _artifacts, confirmed = _rotation_fixture(tmp_path)
    start = Event()

    def rotate(manifest):
        start.wait()
        try:
            return store.rotate_authority(
                confirmed.job_id,
                expected_revision=confirmed.status_revision,
                change_kind="content",
                manifest=manifest,
                reason="concurrent writer",
            )
        except Exception as error:
            return error

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(rotate, _rotation_manifest(4)),
            executor.submit(rotate, _rotation_manifest(5)),
        ]
        start.set()
        outcomes = [future.result() for future in futures]

    assert sum(not isinstance(outcome, Exception) for outcome in outcomes) == 1
    assert sum(isinstance(outcome, StateConflictError) for outcome in outcomes) == 1
    with sqlite3.connect(store.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM rotation_transactions").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM authority_generations").fetchone()[0] == 2


def test_repeated_initialize_keeps_identity_immutable_and_allows_rotation_tombstones(
    tmp_path,
):
    store, _old_generation, artifacts, confirmed = _rotation_fixture(tmp_path)
    store.initialize()
    store.initialize()

    store.rotate_authority(
        confirmed.job_id,
        expected_revision=confirmed.status_revision,
        change_kind="content",
        manifest=_rotation_manifest(),
        reason="trigger migration",
    )

    binding = store.read_artifact_binding(confirmed.job_id, artifacts[0].artifact_id)
    assert binding.tombstoned is True
    with sqlite3.connect(store.db_path) as conn:
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute(
                "UPDATE artifact_bindings SET artifact_hash = 'sha256:replacement' "
                "WHERE job_id = ? AND artifact_id = ?",
                (confirmed.job_id, artifacts[0].artifact_id),
            )
        with pytest.raises(sqlite3.IntegrityError, match="tombstone"):
            conn.execute(
                "UPDATE artifact_bindings SET usable = 1, tombstoned = 0 "
                "WHERE job_id = ? AND artifact_id = ?",
                (confirmed.job_id, artifacts[0].artifact_id),
            )


def test_direct_manifest_registration_rejects_confirmed_payload_without_writes(
    tmp_path,
):
    store = make_store(tmp_path)
    created = store.create_job("job-register-confirmed", input_fingerprint="fp")
    current = store.register_authority_manifest(
        created.job_id, AuthorityManifest("ip-v1", (), (), ("script-1",))
    )
    confirmed = store.transition(
        created.job_id,
        expected_revision=created.status_revision,
        status="FORM_CONFIRMED",
        payload={
            "form_selection": {"form_type": "solo_talk"},
            "style_selection": {"style_id": "dense_ip_talk"},
        },
    )

    with pytest.raises(InvalidTransitionError, match="rotate_authority"):
        store.register_authority_manifest(
            created.job_id,
            AuthorityManifest("ip-v2", (), (), ("script-2",)),
        )

    assert store.read_job(created.job_id) == confirmed
    assert store.current_authority_generation(created.job_id) == current
    with sqlite3.connect(store.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM authority_generations").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM rotation_transactions").fetchone()[0] == 0


def test_direct_manifest_registration_rejects_artifact_evidence_without_writes(
    tmp_path,
):
    store = make_store(tmp_path)
    created = store.create_job("job-register-artifact", input_fingerprint="fp")
    current = store.register_authority_manifest(
        created.job_id, AuthorityManifest("ip-v1", (), (), ("script-1",))
    )
    artifact = store.bind_artifact(
        created.job_id,
        artifact_id="director-existing",
        artifact_type="director_plan",
        generation_id=current.generation_id,
        content_hash="sha256:director-existing",
        source_segment_ids=("segment-1",),
    )
    before_rejected_registration = store.read_job(created.job_id)

    with pytest.raises(InvalidTransitionError, match="rotate_authority"):
        store.register_authority_manifest(
            created.job_id,
            AuthorityManifest("ip-v2", (), (), ("script-2",)),
        )

    assert store.read_job(created.job_id) == before_rejected_registration
    assert store.current_authority_generation(created.job_id) == current
    assert store.read_artifact_binding(created.job_id, artifact.artifact_id) == artifact
    assert store.list_usable_artifacts(created.job_id) == [artifact]


def test_direct_manifest_registration_still_allows_generation_only_setup(tmp_path):
    store = make_store(tmp_path)
    created = store.create_job("job-register-setup", input_fingerprint="fp")
    first = store.register_authority_manifest(
        created.job_id, AuthorityManifest("ip-v1", (), (), ("script-1",))
    )

    second = store.register_authority_manifest(
        created.job_id, AuthorityManifest("ip-v2", (), (), ("script-2",))
    )

    assert first.sequence == 1
    assert second.sequence == 2
    assert store.current_authority_generation(created.job_id) == second
    unchanged = store.read_job(created.job_id)
    assert unchanged.status == created.status
    assert unchanged.status_revision == created.status_revision
    assert unchanged.publish_allowed == created.publish_allowed
    assert unchanged.payload == created.payload


@pytest.mark.parametrize(
    "downstream_payload",
    (
        {"QA": {"passed": True}},
        {"paid_confirmation": {"confirmed": True}},
        {"review_package": {"package_id": "review-1"}},
    ),
)
def test_direct_manifest_registration_rejects_qa_and_paid_payload_evidence(
    tmp_path, downstream_payload
):
    store = make_store(tmp_path)
    created = store.create_job("job-register-payload", input_fingerprint="fp")
    current = store.register_authority_manifest(
        created.job_id, AuthorityManifest("ip-v1", (), (), ("script-1",))
    )
    with_evidence = store.transition(
        created.job_id,
        expected_revision=created.status_revision,
        status="CREATED",
        payload=downstream_payload,
    )

    with pytest.raises(InvalidTransitionError, match="rotate_authority"):
        store.register_authority_manifest(
            created.job_id,
            AuthorityManifest("ip-v2", (), (), ("script-2",)),
        )

    assert store.read_job(created.job_id) == with_evidence
    assert store.current_authority_generation(created.job_id) == current


def test_direct_manifest_registration_rejects_publish_permission_evidence(tmp_path):
    store = make_store(tmp_path)
    created = store.create_job("job-register-publish", input_fingerprint="fp")
    current = store.register_authority_manifest(
        created.job_id, AuthorityManifest("ip-v1", (), (), ("script-1",))
    )
    with sqlite3.connect(store.db_path) as conn:
        conn.execute(
            "UPDATE jobs SET publish_allowed = 1 WHERE job_id = ?", (created.job_id,)
        )
    before_rejected_registration = store.read_job(created.job_id)

    with pytest.raises(InvalidTransitionError, match="rotate_authority"):
        store.register_authority_manifest(
            created.job_id,
            AuthorityManifest("ip-v2", (), (), ("script-2",)),
        )

    assert store.read_job(created.job_id) == before_rejected_registration
    assert store.current_authority_generation(created.job_id) == current


@pytest.mark.parametrize(
    ("status", "payload"),
    (
        ("FINAL_REVIEW", {}),
        ("FORM_ASSET_REVALIDATION_REQUIRED", {}),
        ("CREATED", {"stage": "FINAL_REVIEW"}),
        ("CREATED", {"render": {"artifact_id": "render-1"}}),
        ("CREATED", {"manual_review_required": True}),
        ("CREATED", {"blocking_issues": ["qa-blocked"]}),
        ("CREATED", {"form_candidates": [{"form_id": "solo-talk"}]}),
        ("CREATED", {"future_evidence_field": {"value": "unknown"}}),
    ),
)
def test_existing_generation_requires_strict_empty_created_registration_state(
    tmp_path, status, payload
):
    store = make_store(tmp_path)
    job_id = "job-register-strict"
    created = store.create_job(job_id, input_fingerprint="fp")
    current = store.register_authority_manifest(
        job_id, AuthorityManifest("ip-v1", (), (), ("script-1",))
    )
    before_rejected_registration = store.transition(
        job_id,
        expected_revision=created.status_revision,
        status=status,
        payload=payload,
    )

    with pytest.raises(InvalidTransitionError, match="rotate_authority"):
        store.register_authority_manifest(
            job_id,
            AuthorityManifest("ip-v2", (), (), ("script-2",)),
        )

    assert store.read_job(job_id) == before_rejected_registration
    assert store.current_authority_generation(job_id) == current
    with sqlite3.connect(store.db_path) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM authority_generations WHERE job_id = ?", (job_id,)
        ).fetchone()[0] == 1


def test_first_generation_registration_remains_allowed_without_current_generation(
    tmp_path,
):
    store = make_store(tmp_path)
    job = store.create_job("job-register-first", input_fingerprint="fp")
    staged = store.transition(
        job.job_id,
        expected_revision=job.status_revision,
        status="FINAL_REVIEW",
        payload={"future_evidence_field": {"value": "staged-before-authority"}},
    )

    first = store.register_authority_manifest(
        staged.job_id, AuthorityManifest("ip-v1", (), (), ("script-1",))
    )

    assert first.sequence == 1
    assert store.current_authority_generation(staged.job_id) == first
    unchanged = store.read_job(staged.job_id)
    assert unchanged.status == staged.status
    assert unchanged.status_revision == staged.status_revision
    assert unchanged.publish_allowed == staged.publish_allowed
    assert unchanged.payload == staged.payload


def test_reconciliation_receipt_requires_exact_old_intent_identity_and_is_immutable(
    tmp_path,
):
    from app.form_state_store import ImmutableReceiptError

    store, generation, artifact, confirmed = _confirmed_paid_fixture(tmp_path)
    intent, current = _create_paid_intent(store, generation, artifact, confirmed)
    claimed, current = store.claim_paid_intent(
        intent.intent_id,
        lease_owner="reconcile-owner",
        expected_revision=current.status_revision,
    )
    dispatching, current = store.recheck_paid_intent(
        claimed.intent_id,
        lease_owner="reconcile-owner",
        expected_revision=current.status_revision,
    )
    rotation = store.rotate_authority(
        confirmed.job_id,
        expected_revision=current.status_revision,
        change_kind="authorization",
        manifest=_rotation_manifest(),
        reason="authorization changed during provider call",
    )

    for changes in (
        {"lease_owner": "wrong-owner"},
        {"expected_generation_id": rotation.new_generation_id},
        {"expected_provider": "wrong-provider"},
        {"expected_idempotency_key": "wrong-idempotency-key"},
    ):
        arguments = {
            "lease_owner": dispatching.lease_owner,
            "provider_receipt_ref": "receipt-reconciled",
            "expected_revision": rotation.status_revision,
            "expected_generation_id": generation.generation_id,
            "expected_provider": dispatching.provider,
            "expected_idempotency_key": dispatching.idempotency_key,
        }
        arguments.update(changes)
        with pytest.raises(StateConflictError):
            store.record_paid_reconciliation_receipt(intent.intent_id, **arguments)

    reconciled_job = store.record_paid_reconciliation_receipt(
        intent.intent_id,
        lease_owner=dispatching.lease_owner,
        provider_receipt_ref="receipt-reconciled",
        expected_revision=rotation.status_revision,
        expected_generation_id=generation.generation_id,
        expected_provider=dispatching.provider,
        expected_idempotency_key=dispatching.idempotency_key,
    )
    reconciled = store.read_paid_intent(intent.intent_id)
    assert reconciled.status == "RECONCILIATION_RECEIPTED"
    assert reconciled.provider_receipt_ref == "receipt-reconciled"
    assert reconciled.generation_id == generation.generation_id
    assert store.current_authority_generation(confirmed.job_id).generation_id == rotation.new_generation_id
    assert store.read_job(confirmed.job_id).status == rotation.status

    repeated = store.record_paid_reconciliation_receipt(
        intent.intent_id,
        lease_owner=dispatching.lease_owner,
        provider_receipt_ref="receipt-reconciled",
        expected_revision=reconciled_job.status_revision,
        expected_generation_id=generation.generation_id,
        expected_provider=dispatching.provider,
        expected_idempotency_key=dispatching.idempotency_key,
    )
    assert repeated == reconciled_job
    with pytest.raises(ImmutableReceiptError):
        store.record_paid_reconciliation_receipt(
            intent.intent_id,
            lease_owner=dispatching.lease_owner,
            provider_receipt_ref="receipt-different",
            expected_revision=reconciled_job.status_revision,
            expected_generation_id=generation.generation_id,
            expected_provider=dispatching.provider,
            expected_idempotency_key=dispatching.idempotency_key,
        )


def test_slow_paid_provider_rotation_persists_old_generation_receipt_once(tmp_path):
    from app.media_engines import execute_paid_intent

    store, generation, artifact, confirmed = _confirmed_paid_fixture(tmp_path)
    intent, current = _create_paid_intent(store, generation, artifact, confirmed)
    provider_calls = []
    rotations = []

    def slow_provider(dispatched):
        provider_calls.append(dispatched.idempotency_key)
        snapshot = store.read_job(confirmed.job_id)
        rotations.append(
            store.rotate_authority(
                confirmed.job_id,
                expected_revision=snapshot.status_revision,
                change_kind="authorization",
                manifest=_rotation_manifest(),
                reason="provider returned after authority changed",
            )
        )
        return {"provider_receipt_ref": "receipt-after-rotation"}

    completed = execute_paid_intent(
        state_store=store,
        intent_id=intent.intent_id,
        lease_owner="slow-provider-owner",
        expected_revision=current.status_revision,
        provider_call=slow_provider,
    )

    assert provider_calls == [intent.idempotency_key]
    assert len(rotations) == 1
    persisted_intent, persisted_job = completed
    assert persisted_intent.status == "RECONCILIATION_RECEIPTED"
    assert persisted_intent.provider_receipt_ref == "receipt-after-rotation"
    assert persisted_intent.generation_id == generation.generation_id
    assert persisted_job.status_revision == rotations[0].status_revision + 1
    assert persisted_job.status == rotations[0].status
    with sqlite3.connect(store.db_path) as conn:
        audit = conn.execute(
            "SELECT event_type FROM audit_events WHERE job_id = ? ORDER BY event_id DESC LIMIT 1",
            (confirmed.job_id,),
        ).fetchone()
    assert audit == ("PAID_RECONCILIATION_RECEIPT_RECORDED",)
def test_confirm_form_and_initial_authority_commit_atomically(tmp_path):
    from app.form_contracts import AuthorityManifest
    from app.form_state_store import FormStateStore

    store = FormStateStore(tmp_path / "form-state.sqlite3")
    store.initialize()
    created = store.create_job("job-confirm", input_fingerprint="fp-confirm")

    confirmed, generation = store.confirm_form_with_initial_authority(
        created.job_id,
        expected_revision=created.status_revision,
        payload={
            "job_id": created.job_id,
            "state": "awaiting_form_selection",
            "stage": "FORM_CONFIRMED",
            "form_selection": {"form_type": "solo_talk"},
        },
        manifest=AuthorityManifest("ip-v1", (), (), ("script-v1",)),
    )

    assert confirmed.status == "FORM_CONFIRMED"
    assert confirmed.status_revision == created.status_revision + 1
    assert confirmed.payload["authority_generation_id"] == generation.generation_id
    assert confirmed.payload["generation_id"] == generation.generation_id
    assert confirmed.payload["form_selection"]["generation_id"] == generation.generation_id
    assert store.current_authority_generation(created.job_id) == generation


def test_confirm_form_initial_authority_exact_replay_is_revision_idempotent(tmp_path):
    store = make_store(tmp_path)
    created = store.create_job("job-confirm-replay", input_fingerprint="fp-confirm")
    payload = {
        "job_id": created.job_id,
        "state": "awaiting_form_selection",
        "stage": "FORM_CONFIRMED",
        "form_selection": {
            "form_type": "solo_talk",
            "idempotency_key": "selection-a",
        },
    }
    manifest = AuthorityManifest("ip-v1", (), (), ("script-v1",))

    confirmed, generation = store.confirm_form_with_initial_authority(
        created.job_id,
        expected_revision=created.status_revision,
        payload=payload,
        manifest=manifest,
    )
    stale_replay, stale_generation = store.confirm_form_with_initial_authority(
        created.job_id,
        expected_revision=created.status_revision,
        payload=payload,
        manifest=manifest,
    )
    fresh_replay, fresh_generation = store.confirm_form_with_initial_authority(
        created.job_id,
        expected_revision=confirmed.status_revision,
        payload=payload,
        manifest=manifest,
    )

    assert stale_replay == confirmed
    assert fresh_replay == confirmed
    assert stale_generation == generation
    assert fresh_generation == generation
    assert store.read_job(created.job_id).status_revision == confirmed.status_revision


def test_confirm_form_initial_authority_rejects_changed_selection_without_rotation(tmp_path):
    store = make_store(tmp_path)
    created = store.create_job("job-confirm-change", input_fingerprint="fp-confirm")
    payload = {
        "job_id": created.job_id,
        "state": "awaiting_form_selection",
        "stage": "FORM_CONFIRMED",
        "form_selection": {
            "form_type": "solo_talk",
            "idempotency_key": "selection-a",
        },
    }
    manifest = AuthorityManifest("ip-v1", (), (), ("script-v1",))
    confirmed, generation = store.confirm_form_with_initial_authority(
        created.job_id,
        expected_revision=created.status_revision,
        payload=payload,
        manifest=manifest,
    )
    changed_payload = dict(payload)
    changed_payload["form_selection"] = {
        "form_type": "ip_qa",
        "idempotency_key": "selection-b",
    }

    with pytest.raises(InvalidTransitionError, match="rotate_authority"):
        store.confirm_form_with_initial_authority(
            created.job_id,
            expected_revision=confirmed.status_revision,
            payload=changed_payload,
            manifest=manifest,
        )

    persisted = store.read_job(created.job_id)
    assert persisted == confirmed
    assert store.current_authority_generation(created.job_id) == generation


def test_confirm_form_initial_authority_concurrent_exact_requests_share_one_commit(tmp_path):
    store = make_store(tmp_path)
    created = store.create_job("job-confirm-concurrent", input_fingerprint="fp-confirm")
    payload = {
        "job_id": created.job_id,
        "state": "awaiting_form_selection",
        "stage": "FORM_CONFIRMED",
        "form_selection": {
            "form_type": "solo_talk",
            "idempotency_key": "selection-a",
        },
    }
    manifest = AuthorityManifest("ip-v1", (), (), ("script-v1",))

    def confirm():
        return store.confirm_form_with_initial_authority(
            created.job_id,
            expected_revision=created.status_revision,
            payload=payload,
            manifest=manifest,
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = [future.result() for future in [executor.submit(confirm), executor.submit(confirm)]]

    snapshots = [result[0] for result in results]
    generations = [result[1] for result in results]
    assert snapshots[0] == snapshots[1]
    assert generations[0] == generations[1]
    assert snapshots[0].status_revision == created.status_revision + 1
