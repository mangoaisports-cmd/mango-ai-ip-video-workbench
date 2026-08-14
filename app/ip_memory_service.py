from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import tempfile
from threading import RLock
import unicodedata
from typing import Any, Callable, Iterable
from uuid import uuid4

from app.ip_memory_hashing import (
    UNORDERED_ID_KEYS,
    canonical_json,
    profile_snapshot_sha256,
)
from app.ip_autofill import build_first_six_prefill
from app.ip_memory_store import IPMemoryStore


_CATEGORIES = {"identity", "experience", "product", "case", "boundary"}
_SCOPES = {"global", "content_lane"}
_SENSITIVITIES = {"normal", "personal", "sensitive"}
_SOURCE_TYPES = {"task", "document", "manual", "import"}
_RELATION_TYPES = {"primary", "corroborating", "superseding"}
_SNAPSHOT_SCHEMA_VERSION = 1
_UNSET = object()
_FIRST_SIX_QUESTIONS = {
    1: ("identity", "global"),
    2: ("identity", "content_lane"),
    3: ("product", "content_lane"),
    4: ("experience", "global"),
    5: ("boundary", "global"),
    6: ("product", "content_lane"),
}
_HISTORICAL_ARTIFACT_NAMES = (
    "status.json",
    "content_review.json",
    "publish_pack.json",
    "metrics.json",
    "platform_metrics_analysis.json",
    "next_video_analysis.json",
)
_HISTORICAL_DOCUMENT_SUFFIXES = {".md", ".markdown", ".txt", ".text"}
_LEGACY_PREVIEW_TTL_SECONDS = 300


class IPMemoryValidationError(ValueError):
    """A stable, domain-level validation error for the API layer."""

    code = "ip_memory_validation_error"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code


class ProfileSnapshotSelectionError(IPMemoryValidationError):
    code = "profile_snapshot_selection_conflict"


class IPMemoryService:
    def __init__(
        self,
        store: IPMemoryStore,
        *,
        snapshot_dir: Path | None = None,
        clock: Callable[[], datetime] | None = None,
        preview_ttl_seconds: int | float = _LEGACY_PREVIEW_TTL_SECONDS,
    ) -> None:
        if (
            not isinstance(preview_ttl_seconds, (int, float))
            or isinstance(preview_ttl_seconds, bool)
            or preview_ttl_seconds <= 0
        ):
            raise ValueError("preview_ttl_seconds must be positive")
        self.store = store
        self.snapshot_dir = (
            Path(snapshot_dir)
            if snapshot_dir is not None
            else store._database.path.parent / "snapshots"
        )
        self._legacy_previews: dict[str, dict[str, Any]] = {}
        self._legacy_preview_lock = RLock()
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._preview_ttl = timedelta(seconds=float(preview_ttl_seconds))

    def preview_legacy_bootstrap(self, workspace: dict[str, Any]) -> dict[str, Any]:
        """Build a candidate-only legacy migration preview without writing storage."""
        if not isinstance(workspace, dict):
            raise IPMemoryValidationError("workspace must be a dict")
        answers = build_first_six_prefill(workspace)
        candidate_previews = [
            self._first_six_candidate_preview(number, answer, source_type="import")
            for number, answer in _sorted_first_six_answers(answers)
            if answer
        ]
        requested_ip_id = workspace.get("ip_id")
        if requested_ip_id is not None and (
            not isinstance(requested_ip_id, str) or not requested_ip_id.strip()
        ):
            raise IPMemoryValidationError("workspace ip_id must be a non-empty string")
        ip_id = requested_ip_id.strip() if isinstance(requested_ip_id, str) else None
        requested_lane_id = workspace.get("content_lane_id")
        if requested_lane_id is not None and (
            not isinstance(requested_lane_id, str) or not requested_lane_id.strip()
        ):
            raise IPMemoryValidationError(
                "workspace content_lane_id must be a non-empty string"
            )
        if requested_lane_id is not None and ip_id is None:
            raise IPMemoryValidationError(
                "content lane requires an explicit workspace ip_id",
                code="ip_scope_mismatch",
            )
        if ip_id is None:
            with self.store._database.transaction() as conn:
                rows = conn.execute(
                    "SELECT ip_id FROM ip_profiles ORDER BY created_at, ip_id"
                ).fetchall()
            if len(rows) == 1:
                ip_id = rows[0]["ip_id"]
        if requested_lane_id is None and ip_id is not None:
            with self.store._database.transaction() as conn:
                lanes = conn.execute(
                    """
                    SELECT content_lane_id FROM content_lanes
                    WHERE ip_id=? ORDER BY created_at, content_lane_id
                    """,
                    (ip_id,),
                ).fetchall()
            if len(lanes) == 1:
                requested_lane_id = lanes[0]["content_lane_id"]
        if ip_id is not None:
            with self.store._database.transaction() as conn:
                _require_ip(conn, ip_id)
                if requested_lane_id is not None:
                    _require_lane(conn, ip_id, requested_lane_id)
        account = workspace.get("account")
        display_name = (
            str(account.get("account_name") or "").strip()
            if isinstance(account, dict)
            else ""
        ) or "Legacy IP"
        body = {
            "ip_id": ip_id,
            "content_lane_id": (
                requested_lane_id.strip()
                if isinstance(requested_lane_id, str)
                else None
            ),
            "new_ip_display_name": display_name if ip_id is None else None,
            "new_lane": {
                "name": "首次内容线",
                "audience": answers.get("2") or "待确认受众",
                "objective": "mixed",
            },
            "answers": answers,
            "candidate_previews": candidate_previews,
            "workspace_updated_at": _source_timestamp(workspace.get("updated_at")),
        }
        preview_id = _new_id("legacy-preview")
        stored_body = deepcopy(body)
        target_context = {
            "ip_id": stored_body["ip_id"],
            "content_lane_id": stored_body["content_lane_id"],
            "new_ip_display_name": stored_body["new_ip_display_name"],
            "new_lane": stored_body["new_lane"],
        }
        stored_body["target_context"] = target_context
        target_digest = canonical_json(target_context, unordered_keys=frozenset())
        now = self._preview_now()
        with self._legacy_preview_lock:
            for record in self._legacy_previews.values():
                if (
                    record["state"] == "pending"
                    and record["target_digest"] == target_digest
                ):
                    record["state"] = "superseded"
            self._legacy_previews[preview_id] = {
                "body": stored_body,
                "digest": canonical_json(stored_body, unordered_keys=frozenset()),
                "target_digest": target_digest,
                "created_at": now,
                "expires_at": now + self._preview_ttl,
                "state": "pending",
                "applied": None,
            }
        return {"preview_id": preview_id, **deepcopy(stored_body)}

    def apply_legacy_bootstrap(self, preview_id: str) -> dict[str, Any]:
        """Persist a previously previewed migration as pending candidates only."""
        preview_id = _required_text(preview_id, "preview_id")
        # The lock covers preview consumption and its one SQLite transaction.
        # This is intentionally single-process only: v1 has no durable preview
        # idempotency table, so a restart discards pending previews safely.
        with self._legacy_preview_lock:
            record = self._legacy_previews.get(preview_id)
            if record is None:
                raise IPMemoryValidationError("legacy bootstrap preview does not exist")
            if record["state"] == "applied":
                return deepcopy(record["applied"])
            if record["state"] == "superseded":
                raise IPMemoryValidationError(
                    "legacy bootstrap preview is superseded",
                    code="legacy_bootstrap_preview_superseded",
                )
            if self._preview_now() >= record["expires_at"]:
                record["state"] = "expired"
                raise IPMemoryValidationError(
                    "legacy bootstrap preview is expired",
                    code="legacy_bootstrap_preview_expired",
                )
            body = record["body"]
            if (
                record["digest"]
                != canonical_json(body, unordered_keys=frozenset())
                or record["target_digest"]
                != canonical_json(body.get("target_context"), unordered_keys=frozenset())
            ):
                raise IPMemoryValidationError("legacy bootstrap preview is invalid")

            with self.store._database.transaction() as conn:
                target = body["target_context"]
                ip_id = target["ip_id"]
                if ip_id is None:
                    ip_id = self._create_ip_in_transaction(
                        conn, target["new_ip_display_name"]
                    )
                else:
                    _require_ip(conn, ip_id)
                content_lane_id = target["content_lane_id"]
                if content_lane_id is None:
                    content_lane_id = self._create_content_lane_in_transaction(
                        conn, ip_id, target["new_lane"]
                    )
                else:
                    _require_lane(conn, ip_id, content_lane_id)

                candidates: list[dict[str, Any]] = []
                for preview in body["candidate_previews"]:
                    candidate = self._create_or_reuse_candidate_in_transaction(
                        conn,
                        ip_id,
                        preview["statement"],
                        source_type="import",
                        confidence=preview["confidence"],
                        source_ref=preview["source_ref"],
                        source_timestamp=body["workspace_updated_at"],
                        category=preview["category"],
                        scope=preview["scope"],
                        content_lane_id=(
                            content_lane_id
                            if preview["scope"] == "content_lane"
                            else None
                        ),
                    )
                    candidate["question_number"] = preview["question_number"]
                    candidates.append(candidate)
                result = self._candidate_result(ip_id, candidates)
                result["content_lane_id"] = content_lane_id
            record["applied"] = deepcopy(result)
            record["state"] = "applied"
            return deepcopy(record["applied"])

    def save_first_six(
        self, ip_id: str, content_lane_id: str, answers: dict[str, Any]
    ) -> dict[str, Any]:
        """Save edited first-six answers as manual pending candidates."""
        if not isinstance(answers, dict):
            raise IPMemoryValidationError("answers must be a dict")
        with self.store._database.transaction() as conn:
            _require_ip(conn, ip_id)
            _require_lane(conn, ip_id, content_lane_id)

        candidates: list[dict[str, Any]] = []
        for number, answer in _sorted_first_six_answers(answers):
            text = _first_six_answer_text(answer)
            if not text:
                continue
            preview = self._first_six_candidate_preview(number, text, source_type="manual")
            lane_id = content_lane_id if preview["scope"] == "content_lane" else None
            base_source_ref = _first_six_source_ref(
                ip_id, content_lane_id, number, lane_id is not None
            )
            source_ref = base_source_ref
            with self.store._database.transaction() as conn:
                latest = conn.execute(
                    """
                    SELECT * FROM fact_candidates
                    WHERE ip_id=? AND source_type='manual'
                      AND (source_ref=? OR source_ref LIKE ?)
                      AND status IN ('pending', 'confirmed')
                    ORDER BY source_timestamp DESC, updated_at DESC, candidate_id DESC
                    LIMIT 1
                    """,
                    (ip_id, base_source_ref, f"{base_source_ref}/r%"),
                ).fetchone()
                if latest is not None:
                    latest_answer = str(latest["statement"])
                    prefix = f"第{number}问是"
                    if latest_answer.startswith(prefix) and latest_answer[len(prefix):].strip() == text:
                        source_ref = str(latest["source_ref"])
                    elif latest["status"] == "confirmed":
                        source_ref = _new_first_six_revision_ref(base_source_ref)
                    else:
                        # Preserve the previous pending candidate as an audit trail;
                        # the new revision becomes the only answer restored by the UI.
                        source_ref = _new_first_six_revision_ref(base_source_ref)
            candidate = self._create_or_reuse_candidate(
                ip_id,
                preview["statement"],
                source_type="manual",
                confidence=1.0,
                content_lane_id=lane_id,
                source_ref=source_ref,
                source_timestamp=_utc_now_precise(),
                category=preview["category"],
                scope=preview["scope"],
            )
            candidate["question_number"] = number
            candidates.append(candidate)
        return self._candidate_result(ip_id, candidates)

    def get_backup_status(self, ip_id: str) -> dict[str, Any]:
        """Return operational backup metadata after validating the IP scope."""
        with self.store._database.transaction() as conn:
            _require_ip(conn, ip_id)
        return {"ip_id": ip_id, **self.store._database.backup_status()}

    def get_first_six(
        self, ip_id: str, content_lane_id: str
    ) -> dict[str, Any]:
        """Restore the latest saved first-six answers for one IP/lane scope."""
        with self.store._database.transaction() as conn:
            _require_ip(conn, ip_id)
            _require_lane(conn, ip_id, content_lane_id)
            answers: dict[str, str] = {}
            candidates: list[dict[str, Any]] = []
            for number, (_, scope) in _FIRST_SIX_QUESTIONS.items():
                source_ref = _first_six_source_ref(
                    ip_id, content_lane_id, number, scope == "content_lane"
                )
                row = conn.execute(
                    """
                    SELECT * FROM fact_candidates
                    WHERE ip_id=? AND source_type='manual'
                      AND (source_ref=? OR source_ref LIKE ?)
                      AND status IN ('pending', 'confirmed')
                    ORDER BY source_timestamp DESC, updated_at DESC, candidate_id DESC
                    LIMIT 1
                    """,
                    (ip_id, source_ref, f"{source_ref}/r%"),
                ).fetchone()
                if row is None:
                    continue
                prefix = f"第{number}问是"
                statement = str(row["statement"])
                if not statement.startswith(prefix):
                    continue
                answer = statement[len(prefix) :].strip()
                if not answer:
                    continue
                candidate = _candidate_dict(
                    row, _candidate_metadata(conn, ip_id, row)
                )
                candidate.update(
                    {"question_number": number, "answer": answer}
                )
                answers[str(number)] = answer
                candidates.append(candidate)
            return {
                "ip_id": ip_id,
                "content_lane_id": content_lane_id,
                "answers": answers,
                "candidates": candidates,
            }

    def scan_historical_candidates(
        self,
        ip_id: str,
        job_dirs: list[Path],
        document_paths: list[Path],
    ) -> dict[str, Any]:
        """Read a bounded set of historical text sources into pending candidates."""
        with self.store._database.transaction() as conn:
            _require_ip(conn, ip_id)

        candidates: list[dict[str, Any]] = []
        for job_dir in job_dirs:
            directory = _safe_directory(job_dir)
            if directory is None:
                continue
            for name in _HISTORICAL_ARTIFACT_NAMES:
                path = _safe_regular_file(directory / name)
                if path is None:
                    continue
                payload = _load_json_file(path)
                if payload is None:
                    continue
                for statement in _json_text_leaves(payload):
                    candidates.append(
                        self._create_or_reuse_candidate(
                            ip_id,
                            statement,
                            source_type="task",
                            confidence=0.45,
                            source_ref=str(path),
                            source_timestamp=_path_timestamp(path),
                            category="identity",
                            scope="global",
                        )
                    )
        for document_path in document_paths:
            path = _safe_regular_file(document_path)
            if path is None or path.suffix.lower() not in _HISTORICAL_DOCUMENT_SUFFIXES:
                continue
            for statement in _document_text_lines(path):
                candidates.append(
                    self._create_or_reuse_candidate(
                        ip_id,
                        statement,
                        source_type="document",
                        confidence=0.6,
                        source_ref=str(path),
                        source_timestamp=_path_timestamp(path),
                        category="identity",
                        scope="global",
                    )
                )
        return self._candidate_result(ip_id, candidates)

    def _first_six_candidate_preview(
        self, number: int, answer: str, *, source_type: str
    ) -> dict[str, Any]:
        category, scope = _FIRST_SIX_QUESTIONS[number]
        return {
            "question_number": number,
            "statement": f"第{number}问是{answer}",
            "category": category,
            "scope": scope,
            "source_type": source_type,
            "source_ref": f"legacy://workspace/autofill/q{number}",
            "confidence": 0.55,
        }

    def _preview_now(self) -> datetime:
        now = self._clock()
        if not isinstance(now, datetime):
            raise TypeError("clock must return a datetime")
        if now.tzinfo is None:
            return now.replace(tzinfo=timezone.utc)
        return now.astimezone(timezone.utc)

    def _create_ip_in_transaction(self, conn: Any, display_name: str) -> str:
        display_name = _required_text(display_name, "display_name")
        ip_id = _new_id("ip")
        now = _utc_now()
        conn.execute(
            """
            INSERT INTO ip_profiles (ip_id, display_name, created_at, updated_at)
            VALUES (?, ?, ?, ?)
            """,
            (ip_id, display_name, now, now),
        )
        return ip_id

    def _create_content_lane_in_transaction(
        self, conn: Any, ip_id: str, record: dict[str, Any]
    ) -> str:
        name = _required_text(record.get("name"), "name")
        audience = _required_text(record.get("audience"), "audience")
        objective = record.get("objective")
        if objective not in {"traffic", "persona", "conversion", "mixed"}:
            raise IPMemoryValidationError("unsupported content lane objective")
        _require_ip(conn, ip_id)
        content_lane_id = _new_id("lane")
        now = _utc_now()
        conn.execute(
            """
            INSERT INTO content_lanes
                (content_lane_id, ip_id, name, audience, objective, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (content_lane_id, ip_id, name, audience, objective, now, now),
        )
        return content_lane_id

    def _create_or_reuse_candidate(self, ip_id: str, statement: str, **fields: Any) -> dict[str, Any]:
        with self.store._database.transaction() as conn:
            return self._create_or_reuse_candidate_in_transaction(
                conn, ip_id, statement, **fields
            )

    def _create_or_reuse_candidate_in_transaction(
        self, conn: Any, ip_id: str, statement: str, **fields: Any
    ) -> dict[str, Any]:
        statement = _required_text(statement, "statement")
        source_type = fields.get("source_type")
        confidence = fields.get("confidence")
        content_lane_id = fields.get("content_lane_id")
        source_ref = fields.get("source_ref")
        source_timestamp = fields.get("source_timestamp")
        category = fields.get("category", "identity")
        scope = fields.get("scope")
        if source_type not in _SOURCE_TYPES:
            raise IPMemoryValidationError("unsupported source type")
        if category not in _CATEGORIES:
            raise IPMemoryValidationError("unsupported fact category")
        if scope is None:
            scope = "content_lane" if content_lane_id is not None else "global"
        _validate_scope_content_lane(scope, content_lane_id)
        if not isinstance(confidence, (int, float)) or isinstance(confidence, bool):
            raise IPMemoryValidationError("confidence must be a number")
        if not 0.0 <= float(confidence) <= 1.0:
            raise IPMemoryValidationError("confidence must be between zero and one")
        _require_ip(conn, ip_id)
        if content_lane_id is not None:
            _require_lane(conn, ip_id, content_lane_id)

        # Lookup and insert share the caller's transaction. Apply additionally
        # holds the service lock, which is the supported single-process guard.
        row = conn.execute(
            """
            SELECT * FROM fact_candidates
            WHERE ip_id=? AND content_lane_id IS ? AND statement=?
              AND source_type=? AND source_ref IS ?
            ORDER BY created_at, candidate_id LIMIT 1
            """,
            (ip_id, content_lane_id, statement, source_type, source_ref),
        ).fetchone()
        if row is not None:
            return _candidate_dict(row, _candidate_metadata(conn, ip_id, row))

        candidate_id = _new_id("candidate")
        now = _utc_now()
        metadata = {"category": category, "scope": scope}
        conn.execute(
            """
            INSERT INTO fact_candidates
                (candidate_id, ip_id, content_lane_id, statement, source_type,
                 source_ref, source_timestamp, confidence, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                candidate_id,
                ip_id,
                content_lane_id,
                statement,
                source_type,
                source_ref,
                source_timestamp,
                float(confidence),
                now,
                now,
            ),
        )
        conn.execute(
            """
            INSERT INTO audit_events
                (event_id, ip_id, event_type, entity_type, entity_id, payload, created_at)
            VALUES (?, ?, 'candidate_metadata', 'fact_candidate', ?, ?, ?)
            """,
            (
                _new_id("event"),
                ip_id,
                candidate_id,
                _canonical_metadata_json(metadata),
                now,
            ),
        )
        self._detect_fact_conflicts_in_transaction(conn, ip_id, candidate_id)
        return _candidate_dict(
            _require_row(
                conn.execute(
                    "SELECT * FROM fact_candidates WHERE ip_id=? AND candidate_id=?",
                    (ip_id, candidate_id),
                ).fetchone(),
                "candidate does not belong to ip",
            ),
            metadata,
        )

    def _candidate_result(
        self, ip_id: str, candidates: list[dict[str, Any]]
    ) -> dict[str, Any]:
        lane_questions = sorted(
            item["question_number"]
            for item in candidates
            if item.get("question_number") in {2, 3, 6}
        )
        global_questions = sorted(
            item["question_number"]
            for item in candidates
            if item.get("question_number") in {1, 4, 5}
        )
        return {
            "ip_id": ip_id,
            "candidates": candidates,
            "candidate_count": len(candidates),
            "confirmed_fact_count": 0,
            "profile_version_count": 0,
            "lane_question_numbers": lane_questions,
            "global_question_numbers": global_questions,
        }

    def create_fact_candidate(
        self,
        ip_id: str,
        statement: str,
        *,
        source_type: str,
        confidence: float,
        content_lane_id: str | None = None,
        source_ref: str | None = None,
        source_timestamp: str | None = None,
        category: str = "identity",
        scope: str | None = None,
    ) -> dict[str, Any]:
        statement = _required_text(statement, "statement")
        if source_type not in _SOURCE_TYPES:
            raise IPMemoryValidationError("unsupported source type")
        if category not in _CATEGORIES:
            raise IPMemoryValidationError("unsupported fact category")
        if scope is None:
            scope = "content_lane" if content_lane_id is not None else "global"
        _validate_scope_content_lane(scope, content_lane_id)
        if not isinstance(confidence, (int, float)) or isinstance(confidence, bool):
            raise IPMemoryValidationError("confidence must be a number")
        if not 0.0 <= float(confidence) <= 1.0:
            raise IPMemoryValidationError("confidence must be between zero and one")

        candidate_id = _new_id("candidate")
        now = _utc_now()
        with self.store._database.transaction() as conn:
            _require_ip(conn, ip_id)
            if content_lane_id is not None:
                _require_lane(conn, ip_id, content_lane_id)
            metadata = {"category": category, "scope": scope}
            conn.execute(
                """
                INSERT INTO fact_candidates
                    (candidate_id, ip_id, content_lane_id, statement, source_type,
                     source_ref, source_timestamp, confidence, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    candidate_id,
                    ip_id,
                    content_lane_id,
                    statement,
                    source_type,
                    source_ref,
                    source_timestamp,
                    float(confidence),
                    now,
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO audit_events
                    (event_id, ip_id, event_type, entity_type, entity_id, payload, created_at)
                VALUES (?, ?, 'candidate_metadata', 'fact_candidate', ?, ?, ?)
                """,
                (
                    _new_id("event"),
                    ip_id,
                    candidate_id,
                    _canonical_metadata_json(metadata),
                    now,
                ),
            )
            self._detect_fact_conflicts_in_transaction(conn, ip_id, candidate_id)
            return _candidate_dict(
                _require_row(
                    conn.execute(
                        "SELECT * FROM fact_candidates WHERE ip_id=? AND candidate_id=?",
                        (ip_id, candidate_id),
                    ).fetchone(),
                    "candidate does not belong to ip",
                ),
                metadata,
            )

    def list_fact_candidates(
        self,
        ip_id: str,
        *,
        content_lane_id: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        """List candidates in the requested IP and optional global/lane scope."""
        if status is not None and status not in {
            "pending",
            "confirmed",
            "rejected",
            "superseded",
        }:
            raise IPMemoryValidationError("unsupported candidate status")
        with self.store._database.transaction() as conn:
            _require_ip(conn, ip_id)
            if content_lane_id is not None:
                _require_lane(conn, ip_id, content_lane_id)
            clauses = ["ip_id=?"]
            parameters: list[Any] = [ip_id]
            if content_lane_id is not None:
                clauses.append("(content_lane_id IS NULL OR content_lane_id=?)")
                parameters.append(content_lane_id)
            if status is not None:
                clauses.append("status=?")
                parameters.append(status)
            rows = conn.execute(
                "SELECT * FROM fact_candidates WHERE "
                + " AND ".join(clauses)
                + " ORDER BY source_timestamp DESC, updated_at DESC, candidate_id DESC",
                tuple(parameters),
            ).fetchall()
            candidates: list[dict[str, Any]] = []
            seen_first_six_sources: set[str] = set()
            for row in rows:
                source_ref = str(row["source_ref"] or "")
                first_six_key = _first_six_source_key(source_ref)
                if first_six_key is not None:
                    if first_six_key in seen_first_six_sources:
                        continue
                    seen_first_six_sources.add(first_six_key)
                candidate = _candidate_dict(
                    row, _candidate_metadata(conn, ip_id, row)
                )
                match = re.search(r"/q([1-6])(?:/r[^/]*)?$", source_ref)
                if match:
                    candidate["question_number"] = int(match.group(1))
                candidates.append(candidate)
            return candidates

    def detect_fact_conflicts(
        self, ip_id: str, candidate_id: str
    ) -> list[dict[str, Any]]:
        with self.store._database.transaction() as conn:
            _require_ip(conn, ip_id)
            return self._detect_fact_conflicts_in_transaction(conn, ip_id, candidate_id)

    def confirm_fact(
        self,
        ip_id: str,
        candidate_ids: list[str],
        statement: str,
        **fields: Any,
    ) -> dict[str, Any]:
        candidate_ids = _required_ids(candidate_ids, "candidate_ids")
        statement = _required_text(statement, "statement")
        category = fields.get("category", "identity")
        scope = fields.get("scope")
        content_lane_id = fields.get("content_lane_id")
        sensitivity = fields.get("sensitivity", "normal")
        if category not in _CATEGORIES:
            raise IPMemoryValidationError("unsupported fact category")
        if sensitivity not in _SENSITIVITIES:
            raise IPMemoryValidationError("unsupported fact sensitivity")

        now = _utc_now()
        fact_id = _new_id("fact")
        with self.store._database.transaction() as conn:
            _require_ip(conn, ip_id)
            candidates = _require_candidates(conn, ip_id, candidate_ids)
            if any(candidate["status"] != "pending" for candidate in candidates):
                raise IPMemoryValidationError(
                    "only pending candidates can be confirmed",
                    code="fact_confirmation_required",
                )

            candidate_lanes = {candidate["content_lane_id"] for candidate in candidates}
            if len(candidate_lanes) > 1:
                raise IPMemoryValidationError(
                    "candidate content lanes do not match", code="ip_scope_mismatch"
                )
            inferred_lane = next(iter(candidate_lanes))
            if scope is None:
                scope = "content_lane" if inferred_lane is not None else "global"
            if content_lane_id is None:
                content_lane_id = inferred_lane
            _validate_scope_content_lane(scope, content_lane_id)
            if content_lane_id is not None:
                _require_lane(conn, ip_id, content_lane_id)
            for candidate in candidates:
                metadata = _candidate_metadata(conn, ip_id, candidate)
                if metadata is not None and (
                    metadata["category"] != category or metadata["scope"] != scope
                ):
                    raise IPMemoryValidationError(
                        "candidate category or scope does not match confirmation",
                        code="fact_confirmation_required",
                    )

            allowed_uses = _canonical_ids(fields.get("allowed_uses", []), "allowed_uses")
            prohibited_uses = _canonical_ids(
                fields.get("prohibited_uses", []), "prohibited_uses"
            )
            valid_from = fields.get("valid_from", now)
            valid_until = fields.get("valid_until")
            confirmed_by = _required_text(fields.get("confirmed_by", "user"), "confirmed_by")
            relation_types = fields.get("relation_types", {})
            if not isinstance(relation_types, dict):
                raise IPMemoryValidationError("relation_types must be a dict")

            conn.execute(
                """
                INSERT INTO confirmed_facts
                    (fact_id, ip_id, content_lane_id, statement, category, scope,
                     allowed_uses, prohibited_uses, sensitivity, valid_from,
                     valid_until, confirmed_by, confirmed_at, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    fact_id,
                    ip_id,
                    content_lane_id,
                    statement,
                    category,
                    scope,
                    _json_array(allowed_uses),
                    _json_array(prohibited_uses),
                    sensitivity,
                    valid_from,
                    valid_until,
                    confirmed_by,
                    now,
                    now,
                    now,
                ),
            )
            for index, candidate_id in enumerate(candidate_ids):
                relation_type = relation_types.get(
                    candidate_id, "primary" if index == 0 else "corroborating"
                )
                if relation_type not in _RELATION_TYPES:
                    raise IPMemoryValidationError("unsupported fact source relation")
                conn.execute(
                    """
                    INSERT INTO confirmed_fact_sources
                        (confirmed_fact_id, candidate_id, relation_type, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (fact_id, candidate_id, relation_type, now),
                )
            conn.execute(
                """
                UPDATE fact_candidates SET status='confirmed', updated_at=?
                WHERE ip_id=? AND candidate_id IN (%s)
                """ % _placeholders(candidate_ids),
                (now, ip_id, *candidate_ids),
            )

            membership = self._current_membership(conn, ip_id)
            fact_ids = membership["fact_ids"] if membership else []
            if _fact_is_eligible_at(_require_fact(conn, ip_id, fact_id), now):
                fact_ids = [*fact_ids, fact_id]
            self._create_profile_version_in_transaction(
                conn,
                ip_id,
                "确认正式事实",
                fact_ids=fact_ids,
                preference_ids=membership["preference_ids"] if membership else None,
                authorization_ids=membership["authorization_ids"] if membership else None,
            )
        return self.get_confirmed_fact(ip_id, fact_id)

    def get_confirmed_fact(self, ip_id: str, fact_id: str) -> dict[str, Any] | None:
        with self.store._database.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM confirmed_facts WHERE ip_id=? AND fact_id=?",
                (ip_id, fact_id),
            ).fetchone()
            if row is None:
                return None
            return self._fact_with_sources_in_transaction(conn, ip_id, row)

    def list_confirmed_facts(
        self, ip_id: str, *, content_lane_id: str | None = None
    ) -> list[dict[str, Any]]:
        """List facts in the current profile version, scoped to global/current lane."""
        with self.store._database.transaction() as conn:
            _require_ip(conn, ip_id)
            if content_lane_id is not None:
                _require_lane(conn, ip_id, content_lane_id)
            membership = self._current_membership(conn, ip_id)
            fact_ids = list(membership["fact_ids"]) if membership else []
            if not fact_ids:
                return []
            clauses = ["ip_id=?", f"fact_id IN ({_placeholders(fact_ids)})"]
            parameters: list[Any] = [ip_id, *fact_ids]
            if content_lane_id is not None:
                clauses.append("(content_lane_id IS NULL OR content_lane_id=?)")
                parameters.append(content_lane_id)
            rows = conn.execute(
                "SELECT * FROM confirmed_facts WHERE "
                + " AND ".join(clauses)
                + " ORDER BY confirmed_at DESC, fact_id DESC",
                tuple(parameters),
            ).fetchall()
            return [
                self._fact_with_sources_in_transaction(conn, ip_id, row)
                for row in rows
            ]

    def _fact_with_sources_in_transaction(
        self, conn: Any, ip_id: str, row: Any
    ) -> dict[str, Any]:
        fact = _fact_dict(row)
        sources = conn.execute(
            """
            SELECT candidate.*, sources.relation_type
            FROM confirmed_fact_sources AS sources
            JOIN fact_candidates AS candidate
              ON candidate.candidate_id=sources.candidate_id
            WHERE sources.confirmed_fact_id=? AND candidate.ip_id=?
            ORDER BY sources.created_at, candidate.candidate_id
            """,
            (fact["fact_id"], ip_id),
        ).fetchall()
        fact["sources"] = [
            {
                **_candidate_dict(
                    source, _candidate_metadata(conn, ip_id, source)
                ),
                "relation_type": source["relation_type"],
            }
            for source in sources
        ]
        return fact

    def get_profile_version(
        self, ip_id: str, version_id: str
    ) -> dict[str, Any] | None:
        with self.store._database.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM profile_versions WHERE ip_id=? AND version_id=?",
                (ip_id, version_id),
            ).fetchone()
            return _version_dict(row) if row is not None else None

    def get_current_profile_version(self, ip_id: str) -> dict[str, Any] | None:
        with self.store._database.transaction() as conn:
            return self._current_profile_version_in_transaction(conn, ip_id)

    def create_profile_version(self, ip_id: str, change_summary: str) -> dict[str, Any]:
        change_summary = _required_text(change_summary, "change_summary")
        with self.store._database.transaction() as conn:
            _require_ip(conn, ip_id)
            membership = self._current_membership(conn, ip_id)
            return self._create_profile_version_in_transaction(
                conn,
                ip_id,
                change_summary,
                fact_ids=membership["fact_ids"] if membership else None,
                preference_ids=membership["preference_ids"] if membership else None,
                authorization_ids=membership["authorization_ids"] if membership else None,
            )

    def retire_fact(self, ip_id: str, fact_id: str, reason: str) -> dict[str, Any]:
        reason = _required_text(reason, "reason")
        with self.store._database.transaction() as conn:
            _require_fact(conn, ip_id, fact_id)
            membership = self._current_membership(conn, ip_id)
            if membership is None or fact_id not in membership["fact_ids"]:
                raise IPMemoryValidationError("fact is not active in the current profile")
            version = self._create_profile_version_in_transaction(
                conn,
                ip_id,
                "撤回正式事实",
                fact_ids=[item for item in membership["fact_ids"] if item != fact_id],
                preference_ids=membership["preference_ids"],
                authorization_ids=membership["authorization_ids"],
            )
            conn.execute(
                """
                INSERT INTO audit_events
                    (event_id, ip_id, event_type, entity_type, entity_id, payload, created_at)
                VALUES (?, ?, 'fact_retired', 'confirmed_fact', ?, ?, ?)
                """,
                (_new_id("event"), ip_id, fact_id, _json_object({"reason": reason}), _utc_now()),
            )
            return version

    def restore_profile_version(self, ip_id: str, version_id: str) -> dict[str, Any]:
        with self.store._database.transaction() as conn:
            _require_ip(conn, ip_id)
            source = _require_row(
                conn.execute(
                    "SELECT * FROM profile_versions WHERE ip_id=? AND version_id=?",
                    (ip_id, version_id),
                ).fetchone(),
                "profile version does not belong to ip",
            )
            membership = _version_dict(source)
            return self._create_profile_version_in_transaction(
                conn,
                ip_id,
                f"恢复资料版本 {membership['version_number']}",
                fact_ids=membership["fact_ids"],
                preference_ids=membership["preference_ids"],
                authorization_ids=membership["authorization_ids"],
            )

    def freeze_task_snapshot(
        self,
        job_id: str,
        ip_id: str,
        content_lane_id: str,
        requested_profile_version: str | int | None | object = _UNSET,
        personal_fact_ids: list[str] | None = None,
        *,
        profile_snapshot_id: str | None = None,
    ) -> dict[str, Any]:
        job_id = _required_text(job_id, "job_id")
        if profile_snapshot_id is not None and requested_profile_version is not _UNSET:
            raise ProfileSnapshotSelectionError(
                "requested_profile_version and profile_snapshot_id are mutually exclusive"
            )
        if requested_profile_version is _UNSET:
            requested_profile_version = "current"

        snapshot_path: Path | None = None
        snapshot_id: str | None = None
        try:
            with self.store._database.transaction() as conn:
                _require_ip(conn, ip_id)
                _require_lane(conn, ip_id, content_lane_id)
                if profile_snapshot_id is not None:
                    existing = _require_row(
                        conn.execute(
                            """
                            SELECT * FROM task_profile_snapshots
                            WHERE profile_snapshot_id=? AND ip_id=? AND content_lane_id=?
                            """,
                            (profile_snapshot_id, ip_id, content_lane_id),
                        ).fetchone(),
                        "profile snapshot does not belong to ip and content lane",
                    )
                    return self.load_snapshot(existing["profile_snapshot_id"])

                existing = conn.execute(
                    "SELECT * FROM task_profile_snapshots WHERE job_id=?", (job_id,)
                ).fetchone()
                if existing is not None:
                    if existing["ip_id"] != ip_id or existing["content_lane_id"] != content_lane_id:
                        raise IPMemoryValidationError(
                            "job already has a snapshot for another ip or content lane",
                            code="ip_scope_mismatch",
                        )
                    return self.load_snapshot(existing["profile_snapshot_id"])

                version = self._resolve_version_in_transaction(
                    conn, ip_id, requested_profile_version
                )
                snapshot = self._build_snapshot_in_transaction(
                    conn,
                    job_id,
                    ip_id,
                    content_lane_id,
                    version,
                    personal_fact_ids or [],
                )
                snapshot_id = snapshot["profile_snapshot_id"]
                snapshot_path = self._snapshot_path(ip_id, snapshot_id)
                _write_snapshot_once(snapshot_path, snapshot)
                conn.execute(
                    """
                    INSERT INTO task_profile_snapshots
                        (profile_snapshot_id, job_id, ip_id, content_lane_id,
                         profile_version, fact_ids, preference_ids,
                         authorization_refs, performance_memory_ids,
                         profile_snapshot_sha256, schema_version, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        snapshot["profile_snapshot_id"],
                        snapshot["job_id"],
                        snapshot["ip_id"],
                        snapshot["content_lane_id"],
                        snapshot["profile_version"],
                        _json_array(snapshot["fact_ids"]),
                        _json_array(snapshot["preference_ids"]),
                        _json_array(snapshot["authorization_refs"]),
                        _json_array(snapshot["performance_memory_ids"]),
                        snapshot["profile_snapshot_sha256"],
                        snapshot["schema_version"],
                        snapshot["created_at"],
                    ),
                )
        except BaseException:
            if snapshot_path is not None:
                snapshot_path.unlink(missing_ok=True)
            if snapshot_id is not None:
                self._delete_snapshot_row_after_failed_commit(snapshot_id)
            raise
        return snapshot

    def load_snapshot(self, profile_snapshot_id: str) -> dict[str, Any]:
        with self.store._database.transaction() as conn:
            row = _require_row(
                conn.execute(
                    "SELECT * FROM task_profile_snapshots WHERE profile_snapshot_id=?",
                    (profile_snapshot_id,),
                ).fetchone(),
                "profile snapshot does not exist",
            )
            snapshot_path = self._snapshot_path(row["ip_id"], profile_snapshot_id)
            if not snapshot_path.is_file():
                raise FileNotFoundError(snapshot_path)
            snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
            digest = snapshot.pop("profile_snapshot_sha256", None)
            if digest != row["profile_snapshot_sha256"] or digest != profile_snapshot_sha256(snapshot):
                raise IPMemoryValidationError("profile snapshot hash does not match")
            snapshot["profile_snapshot_sha256"] = digest
            if (
                snapshot.get("ip_id") != row["ip_id"]
                or snapshot.get("content_lane_id") != row["content_lane_id"]
                or snapshot.get("job_id") != row["job_id"]
                or snapshot.get("fact_ids") != _decode_array(row["fact_ids"])
                or snapshot.get("preference_ids") != _decode_array(row["preference_ids"])
                or snapshot.get("authorization_refs") != _decode_array(row["authorization_refs"])
                or snapshot.get("performance_memory_ids")
                != _decode_array(row["performance_memory_ids"])
            ):
                raise IPMemoryValidationError("profile snapshot membership does not match")
            return snapshot

    def _detect_fact_conflicts_in_transaction(
        self, conn: Any, ip_id: str, candidate_id: str
    ) -> list[dict[str, Any]]:
        candidate = _require_row(
            conn.execute(
                "SELECT * FROM fact_candidates WHERE ip_id=? AND candidate_id=?",
                (ip_id, candidate_id),
            ).fetchone(),
            "candidate does not belong to ip",
        )
        if candidate["status"] != "pending":
            return []
        candidate_metadata = _candidate_metadata(conn, ip_id, candidate)
        if candidate_metadata is None:
            return []
        rows = conn.execute(
            """
            SELECT * FROM fact_candidates
            WHERE ip_id=? AND candidate_id<>? AND status='pending'
              AND content_lane_id IS ?
            ORDER BY created_at, candidate_id
            """,
            (ip_id, candidate_id, candidate["content_lane_id"]),
        ).fetchall()
        conflicts = [
            row
            for row in rows
            if _candidate_metadata(conn, ip_id, row) == candidate_metadata
            and _conflict_subject(row["statement"]) == _conflict_subject(candidate["statement"])
            and _normalized_statement(row["statement"])
            != _normalized_statement(candidate["statement"])
        ]
        if conflicts:
            group_id = candidate["conflict_group_id"] or next(
                (row["conflict_group_id"] for row in conflicts if row["conflict_group_id"]),
                _new_id("conflict"),
            )
            ids = [candidate_id, *(row["candidate_id"] for row in conflicts)]
            conn.execute(
                """
                UPDATE fact_candidates SET conflict_group_id=?, updated_at=?
                WHERE ip_id=? AND candidate_id IN (%s) AND conflict_group_id IS NULL
                """ % _placeholders(ids),
                (group_id, _utc_now(), ip_id, *ids),
            )
        return [
            _candidate_dict(row, _candidate_metadata(conn, ip_id, row))
            for row in conflicts
        ]

    def _current_profile_version_in_transaction(
        self, conn: Any, ip_id: str
    ) -> dict[str, Any] | None:
        ip = _require_ip(conn, ip_id)
        if ip["current_profile_version"] == 0:
            return None
        row = _require_row(
            conn.execute(
                "SELECT * FROM profile_versions WHERE ip_id=? AND version_number=?",
                (ip_id, ip["current_profile_version"]),
            ).fetchone(),
            "current profile version is missing",
        )
        return _version_dict(row)

    def _current_membership(self, conn: Any, ip_id: str) -> dict[str, list[str]] | None:
        current = self._current_profile_version_in_transaction(conn, ip_id)
        if current is None:
            return None
        return {
            "fact_ids": current["fact_ids"],
            "preference_ids": current["preference_ids"],
            "authorization_ids": current["authorization_ids"],
        }

    def _create_profile_version_in_transaction(
        self,
        conn: Any,
        ip_id: str,
        change_summary: str,
        *,
        fact_ids: Iterable[str] | None,
        preference_ids: Iterable[str] | None,
        authorization_ids: Iterable[str] | None,
    ) -> dict[str, Any]:
        _require_ip(conn, ip_id)
        if fact_ids is None:
            fact_ids = [
                row["fact_id"]
                for row in conn.execute(
                    "SELECT * FROM confirmed_facts WHERE ip_id=? ORDER BY fact_id", (ip_id,)
                ).fetchall()
                if _fact_is_eligible_at(row, _utc_now())
            ]
        if preference_ids is None:
            preference_ids = [
                row["preference_id"]
                for row in conn.execute(
                    "SELECT preference_id FROM confirmed_preferences WHERE ip_id=?",
                    (ip_id,),
                ).fetchall()
            ]
        if authorization_ids is None:
            authorization_ids = [
                row["authorization_id"]
                for row in conn.execute(
                    """
                    SELECT authorization_id FROM asset_authorizations
                    WHERE ip_id=? AND status='valid'
                    """,
                    (ip_id,),
                ).fetchall()
            ]
        fact_ids = _canonical_ids(fact_ids, "fact_ids")
        preference_ids = _canonical_ids(preference_ids, "preference_ids")
        authorization_ids = _canonical_ids(authorization_ids, "authorization_ids")
        next_number = conn.execute(
            "SELECT COALESCE(MAX(version_number), 0) + 1 FROM profile_versions WHERE ip_id=?",
            (ip_id,),
        ).fetchone()[0]
        now = _utc_now()
        version_id = _new_id("version")
        conn.execute(
            """
            INSERT INTO profile_versions
                (version_id, ip_id, version_number, change_summary, fact_ids,
                 preference_ids, authorization_ids, schema_version, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                version_id,
                ip_id,
                next_number,
                change_summary,
                _json_array(fact_ids),
                _json_array(preference_ids),
                _json_array(authorization_ids),
                _SNAPSHOT_SCHEMA_VERSION,
                now,
            ),
        )
        conn.execute(
            """
            UPDATE ip_profiles SET current_profile_version=?, updated_at=? WHERE ip_id=?
            """,
            (next_number, now, ip_id),
        )
        return _version_dict(
            _require_row(
                conn.execute(
                    "SELECT * FROM profile_versions WHERE ip_id=? AND version_id=?",
                    (ip_id, version_id),
                ).fetchone(),
                "profile version was not created",
            )
        )

    def _resolve_version_in_transaction(
        self, conn: Any, ip_id: str, requested: str | int | None
    ) -> dict[str, Any]:
        if requested is None or requested == "current":
            current = self._current_profile_version_in_transaction(conn, ip_id)
            return current or self._create_profile_version_in_transaction(
                conn,
                ip_id,
                "创建任务冻结",
                fact_ids=None,
                preference_ids=None,
                authorization_ids=None,
            )
        if isinstance(requested, bool):
            raise IPMemoryValidationError("invalid requested profile version")
        if isinstance(requested, int):
            row = conn.execute(
                "SELECT * FROM profile_versions WHERE ip_id=? AND version_number=?",
                (ip_id, requested),
            ).fetchone()
        elif isinstance(requested, str) and requested.isdecimal():
            row = conn.execute(
                "SELECT * FROM profile_versions WHERE ip_id=? AND version_number=?",
                (ip_id, int(requested)),
            ).fetchone()
        elif isinstance(requested, str):
            row = conn.execute(
                "SELECT * FROM profile_versions WHERE ip_id=? AND version_id=?",
                (ip_id, requested),
            ).fetchone()
        else:
            raise IPMemoryValidationError("invalid requested profile version")
        return _version_dict(_require_row(row, "profile version does not belong to ip"))

    def _build_snapshot_in_transaction(
        self,
        conn: Any,
        job_id: str,
        ip_id: str,
        content_lane_id: str,
        version: dict[str, Any],
        personal_fact_ids: list[str],
    ) -> dict[str, Any]:
        consented_ids = _canonical_ids(personal_fact_ids, "personal_fact_ids")
        facts = {
            row["fact_id"]: _fact_dict(row)
            for row in _rows_for_ids(
                conn,
                "confirmed_facts",
                "fact_id",
                ip_id,
                version["fact_ids"],
            )
        }
        prompt_fact_ids: list[str] = []
        blocked_fact_ids: list[str] = []
        excluded_fact_ids: list[str] = []
        eligibility_time = _utc_now()
        for fact_id in version["fact_ids"]:
            fact = facts.get(fact_id)
            if fact is None:
                raise IPMemoryValidationError("profile version references a missing fact")
            if not _fact_is_eligible_at(fact, eligibility_time):
                excluded_fact_ids.append(fact_id)
            elif fact["scope"] == "content_lane" and fact["content_lane_id"] != content_lane_id:
                excluded_fact_ids.append(fact_id)
            elif fact["sensitivity"] == "normal":
                prompt_fact_ids.append(fact_id)
            elif fact["sensitivity"] == "personal":
                if fact_id in consented_ids:
                    prompt_fact_ids.append(fact_id)
                else:
                    excluded_fact_ids.append(fact_id)
            else:
                blocked_fact_ids.append(fact_id)
                excluded_fact_ids.append(fact_id)
        invalid_consents = set(consented_ids) - {
            fact_id
            for fact_id, fact in facts.items()
            if fact["sensitivity"] == "personal"
            and (fact["scope"] == "global" or fact["content_lane_id"] == content_lane_id)
        }
        if invalid_consents:
            raise IPMemoryValidationError(
                "personal facts require explicit membership in this task",
                code="personal_consent_required",
            )

        preference_ids = self._membership_for_content_lane(
            conn,
            "confirmed_preferences",
            "preference_id",
            ip_id,
            content_lane_id,
            version["preference_ids"],
        )
        authorization_refs = self._membership_for_content_lane(
            conn,
            "asset_authorizations",
            "authorization_id",
            ip_id,
            content_lane_id,
            version["authorization_ids"],
        )
        body = {
            "profile_snapshot_id": _new_id("snapshot"),
            "job_id": job_id,
            "ip_id": ip_id,
            "content_lane_id": content_lane_id,
            "profile_version": version["version_number"],
            "fact_ids": _canonical_ids(prompt_fact_ids, "fact_ids"),
            "prompt_fact_ids": _canonical_ids(prompt_fact_ids, "prompt_fact_ids"),
            "blocked_fact_ids": _canonical_ids(blocked_fact_ids, "blocked_fact_ids"),
            "excluded_fact_ids": _canonical_ids(excluded_fact_ids, "excluded_fact_ids"),
            "personal_fact_ids": consented_ids,
            "preference_ids": preference_ids,
            "authorization_refs": authorization_refs,
            "performance_memory_ids": [],
            "schema_version": _SNAPSHOT_SCHEMA_VERSION,
            "created_at": _utc_now(),
        }
        return {**body, "profile_snapshot_sha256": profile_snapshot_sha256(body)}

    def _membership_for_content_lane(
        self,
        conn: Any,
        table: str,
        id_column: str,
        ip_id: str,
        content_lane_id: str,
        ids: list[str],
    ) -> list[str]:
        rows = _rows_for_ids(conn, table, id_column, ip_id, ids)
        return _canonical_ids(
            [
                row[id_column]
                for row in rows
                if row["content_lane_id"] is None
                or row["content_lane_id"] == content_lane_id
            ],
            id_column + "s",
        )

    def _delete_snapshot_row_after_failed_commit(
        self, profile_snapshot_id: str
    ) -> None:
        try:
            with self.store._database.transaction() as conn:
                conn.execute(
                    "DELETE FROM task_profile_snapshots WHERE profile_snapshot_id=?",
                    (profile_snapshot_id,),
                )
        except BaseException:
            # The original transaction error is authoritative; this only handles
            # indeterminate commit errors after SQLite may already have persisted.
            pass

    def _snapshot_path(self, ip_id: str, profile_snapshot_id: str) -> Path:
        return self.snapshot_dir / ip_id / f"{profile_snapshot_id}.json"


def _require_ip(conn: Any, ip_id: str) -> Any:
    return _require_row(
        conn.execute("SELECT * FROM ip_profiles WHERE ip_id=?", (ip_id,)).fetchone(),
        "ip does not exist",
    )


def _require_lane(conn: Any, ip_id: str, content_lane_id: str) -> Any:
    return _require_row(
        conn.execute(
            "SELECT * FROM content_lanes WHERE ip_id=? AND content_lane_id=?",
            (ip_id, content_lane_id),
        ).fetchone(),
        "content lane does not belong to ip",
    )


def _require_fact(conn: Any, ip_id: str, fact_id: str) -> Any:
    return _require_row(
        conn.execute(
            "SELECT * FROM confirmed_facts WHERE ip_id=? AND fact_id=?", (ip_id, fact_id)
        ).fetchone(),
        "fact does not belong to ip",
    )


def _require_candidates(conn: Any, ip_id: str, candidate_ids: list[str]) -> list[Any]:
    rows = {
        row["candidate_id"]: row
        for row in conn.execute(
            """
            SELECT * FROM fact_candidates WHERE ip_id=? AND candidate_id IN (%s)
            """ % _placeholders(candidate_ids),
            (ip_id, *candidate_ids),
        ).fetchall()
    }
    if set(rows) != set(candidate_ids):
        raise LookupError("candidate does not belong to ip")
    return [rows[candidate_id] for candidate_id in candidate_ids]


def _rows_for_ids(
    conn: Any, table: str, id_column: str, ip_id: str, ids: list[str]
) -> list[Any]:
    if not ids:
        return []
    return conn.execute(
        "SELECT * FROM %s WHERE ip_id=? AND %s IN (%s)" % (
            table,
            id_column,
            _placeholders(ids),
        ),
        (ip_id, *ids),
    ).fetchall()


def _fact_dict(row: Any) -> dict[str, Any]:
    fact = dict(row)
    fact["allowed_uses"] = _decode_array(fact["allowed_uses"])
    fact["prohibited_uses"] = _decode_array(fact["prohibited_uses"])
    return fact


def _candidate_dict(
    row: Any, metadata: dict[str, str] | None = None
) -> dict[str, Any]:
    candidate = dict(row)
    if metadata is not None:
        candidate.update(metadata)
        candidate["metadata_json"] = _canonical_metadata_json(metadata)
    return candidate


def _candidate_metadata(
    conn: Any, ip_id: str, candidate: Any
) -> dict[str, str] | None:
    row = conn.execute(
        """
        SELECT payload FROM audit_events
        WHERE ip_id=? AND event_type='candidate_metadata'
          AND entity_type='fact_candidate' AND entity_id=?
        ORDER BY created_at DESC, event_id DESC
        LIMIT 1
        """,
        (ip_id, candidate["candidate_id"]),
    ).fetchone()
    if row is None:
        return None
    try:
        metadata = json.loads(row["payload"])
    except (TypeError, ValueError):
        return None
    if not isinstance(metadata, dict):
        return None
    category = metadata.get("category")
    scope = metadata.get("scope")
    if category not in _CATEGORIES or scope not in _SCOPES:
        return None
    try:
        _validate_scope_content_lane(scope, candidate["content_lane_id"])
    except IPMemoryValidationError:
        return None
    return {"category": category, "scope": scope}


def _version_dict(row: Any) -> dict[str, Any]:
    version = dict(row)
    for field in ("fact_ids", "preference_ids", "authorization_ids"):
        version[field] = _decode_array(version[field])
    return version


def _decode_array(value: str) -> list[Any]:
    decoded = json.loads(value)
    if not isinstance(decoded, list):
        raise IPMemoryValidationError("database membership is not an array")
    return decoded


def _canonical_ids(value: Iterable[str], field: str) -> list[str]:
    if isinstance(value, (str, bytes)):
        raise IPMemoryValidationError(f"{field} must be a list")
    try:
        ids = list(value)
    except TypeError as error:
        raise IPMemoryValidationError(f"{field} must be a list") from error
    if any(not isinstance(item, str) or not item.strip() for item in ids):
        raise IPMemoryValidationError(f"{field} must contain non-empty strings")
    return sorted(set(ids))


def _required_ids(value: list[str], field: str) -> list[str]:
    ids = _canonical_ids(value, field)
    if not ids:
        raise IPMemoryValidationError(
            "at least one candidate is required", code="fact_confirmation_required"
        )
    return ids


def _json_array(value: Iterable[str]) -> str:
    return json.dumps(list(value), ensure_ascii=False, separators=(",", ":"))


def _json_object(value: dict[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _canonical_metadata_json(metadata: dict[str, str]) -> str:
    return canonical_json(metadata, unordered_keys=frozenset())


def _sorted_first_six_answers(answers: dict[str, Any]) -> list[tuple[int, Any]]:
    normalized: dict[int, Any] = {}
    for key, value in answers.items():
        if isinstance(key, bool):
            raise IPMemoryValidationError("first-six question number is invalid")
        raw_key = str(key).strip().lower()
        if raw_key.startswith("q"):
            raw_key = raw_key[1:]
        if not raw_key.isdecimal() or int(raw_key) not in _FIRST_SIX_QUESTIONS:
            raise IPMemoryValidationError("first-six question number is invalid")
        number = int(raw_key)
        if number in normalized:
            raise IPMemoryValidationError("first-six question is duplicated")
        normalized[number] = value
    return [(number, normalized[number]) for number in sorted(normalized)]


def _first_six_answer_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return re.sub(r"\s+", " ", value).strip()
    if isinstance(value, (list, tuple)) and all(isinstance(item, str) for item in value):
        return "、".join(item.strip() for item in value if item.strip())
    raise IPMemoryValidationError("first-six answer must be text")


def _source_timestamp(value: Any) -> str:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return _utc_now()


def _first_six_source_ref(
    ip_id: str, content_lane_id: str, number: int, lane_scoped: bool
) -> str:
    if lane_scoped:
        return f"manual://first-six/{ip_id}/{content_lane_id}/q{number}"
    return f"manual://first-six/{ip_id}/global/q{number}"


def _first_six_source_key(source_ref: str) -> str | None:
    if not source_ref.startswith("manual://first-six/"):
        return None
    match = re.match(r"^(.*?/q[1-6])(?:/r[^/]*)?$", source_ref)
    return match.group(1) if match else None


def _new_first_six_revision_ref(base_source_ref: str) -> str:
    revision = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    return f"{base_source_ref}/r{revision}-{uuid4().hex}"


def _safe_directory(value: Path) -> Path | None:
    path = Path(value)
    try:
        if path.is_symlink() or not path.is_dir():
            return None
        return path.resolve(strict=True)
    except OSError:
        return None


def _safe_regular_file(value: Path) -> Path | None:
    path = Path(value)
    try:
        if path.is_symlink() or not path.is_file():
            return None
        resolved = path.resolve(strict=True)
        if resolved.stat().st_size > 1024 * 1024:
            return None
        return resolved
    except OSError:
        return None


def _path_timestamp(path: Path) -> str:
    return datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat(
        timespec="seconds"
    )


def _load_json_file(path: Path) -> Any | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def _json_text_leaves(value: Any) -> list[str]:
    values: list[str] = []

    def visit(item: Any) -> None:
        if isinstance(item, dict):
            for key in sorted(item, key=str):
                visit(item[key])
        elif isinstance(item, list):
            for child in item:
                visit(child)
        elif isinstance(item, str):
            statement = re.sub(r"\s+", " ", item).strip()
            if statement:
                values.append(statement[:2000])

    visit(value)
    return list(dict.fromkeys(values))


def _document_text_lines(path: Path) -> list[str]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return []
    values = [re.sub(r"\s+", " ", line).strip()[:2000] for line in lines]
    return list(dict.fromkeys(value for value in values if value))


def _required_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise IPMemoryValidationError(f"{field} is required")
    return value.strip()


def _validate_scope_content_lane(scope: str, content_lane_id: str | None) -> None:
    if scope not in _SCOPES:
        raise IPMemoryValidationError("unsupported fact scope")
    if scope == "global" and content_lane_id is not None:
        raise IPMemoryValidationError(
            "global facts cannot have a content lane", code="ip_scope_mismatch"
        )
    if scope == "content_lane" and content_lane_id is None:
        raise IPMemoryValidationError(
            "content lane facts require a content lane", code="ip_scope_mismatch"
        )


def _require_row(row: Any, message: str) -> Any:
    if row is None:
        raise LookupError(message)
    return row


def _placeholders(values: Iterable[Any]) -> str:
    return ",".join("?" for _ in values)


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex}"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _utc_now_precise() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _fact_is_eligible_at(fact: Any, now: str) -> bool:
    current = _parse_timestamp(now)
    valid_from = _parse_timestamp(fact["valid_from"])
    valid_until = _parse_timestamp(fact["valid_until"])
    return (
        current is not None
        and valid_from is not None
        and valid_from <= current
        and (valid_until is None or current < valid_until)
    )


def _parse_timestamp(value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _normalized_statement(statement: str) -> str:
    normalized = unicodedata.normalize("NFKC", statement).casefold()
    return re.sub(r"[\s\W_]+", "", normalized, flags=re.UNICODE)


def _conflict_subject(statement: str) -> str:
    normalized = _normalized_statement(statement)
    for separator in ("是", "为"):
        if separator in normalized:
            return normalized.split(separator, 1)[0]
    return re.split(r"[:=]", normalized, maxsplit=1)[0]


def _write_snapshot_once(path: Path, snapshot: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = canonical_json(snapshot, unordered_keys=UNORDERED_ID_KEYS)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as temporary:
        temporary.write(body)
        temporary.write("\n")
        temporary_path = Path(temporary.name)
    try:
        path.hardlink_to(temporary_path)
    except BaseException:
        temporary_path.unlink(missing_ok=True)
        raise
    temporary_path.unlink(missing_ok=True)
