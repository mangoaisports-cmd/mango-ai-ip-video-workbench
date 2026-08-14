from __future__ import annotations

from datetime import datetime, timezone
from difflib import SequenceMatcher
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import stat
from typing import Any
from uuid import uuid4

from app.ip_memory_hashing import canonical_json
from app.ip_memory_store import IPMemoryStore
from app.runtime_paths import resolve_runtime_paths


_METRIC_FILES = (
    "metrics.json",
    "platform_metrics_analysis.json",
    "next_video_analysis.json",
)
_ANXIETY_TERMS = ("焦虑", "恐惧", "害怕", "别再")
_HARD_CTA_TERMS = ("私信", "领取", "下单", "购买", "立刻", "马上")
_SOFT_CTA_TERMS = ("评论", "留言", "告诉我", "想看")
_GENERIC_RESULT_TERMS = ("学会", "提升", "变好", "有效", "成长")
_CONCRETE_RESULT_TERMS = ("作品", "清单", "交付", "步骤", "核对", "案例")
_NUMBER_CLAIM = re.compile(r"(?:\d+(?:\.\d+)?[%％]|第\d+|\d+个)")
_JOB_ID_PATTERN = re.compile(r"^[a-f0-9]{12}$")
_SENTENCE_BOUNDARY = re.compile(r"[。！？!?\n]")


class IPMemoryLearning:
    """Record only explicit edits and verified local metric-analysis evidence."""

    def __init__(
        self, store: IPMemoryStore, *, one_click_root: Path | None = None
    ) -> None:
        self.store = store
        self.one_click_root = (
            Path(one_click_root)
            if one_click_root is not None
            else resolve_runtime_paths().one_click_jobs_root
        )

    def record_edit_pattern(
        self,
        ip_id: str,
        content_lane_id: str,
        job_id: str,
        before: str,
        after: str,
        *,
        detector_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        _required_text(ip_id, "ip_id")
        _required_text(content_lane_id, "content_lane_id")
        job_id = _safe_job_id(_required_text(job_id, "job_id"))
        before = _required_text(before, "before")
        after = _required_text(after, "after")
        self._owned_job_dir(ip_id, content_lane_id, self.one_click_root / job_id)
        patterns = _detect_patterns(before, after, detector_context)
        if not patterns:
            raise ValueError("edit does not match the deterministic preference catalog")

        now = _utc_now()
        candidates: list[dict[str, Any]] = []
        with self.store._database.transaction(immediate=True) as conn:
            _require_ip_and_lane(conn, ip_id, content_lane_id)
            for pattern, evidence in patterns:
                candidate_id = _new_id("preference-candidate")
                conn.execute(
                    """
                    INSERT OR IGNORE INTO preference_candidates
                        (preference_candidate_id, ip_id, content_lane_id, platform,
                         pattern, examples, occurrence_count, confidence, status,
                         created_at, updated_at)
                    VALUES (?, ?, ?, NULL, ?, '[]', 0, 0.0, 'observing', ?, ?)
                    """,
                    (candidate_id, ip_id, content_lane_id, pattern, now, now),
                )
                row = conn.execute(
                    """
                    SELECT * FROM preference_candidates
                    WHERE ip_id=? AND content_lane_id=? AND platform IS NULL AND pattern=?
                    """,
                    (ip_id, content_lane_id, pattern),
                ).fetchone()
                if row is None:  # pragma: no cover - unique index is the guard
                    raise sqlite3.OperationalError("preference candidate insert was lost")
                candidate_id = str(row["preference_candidate_id"])
                conn.execute(
                    """
                    INSERT OR IGNORE INTO preference_candidate_examples
                        (example_id, preference_candidate_id, task_id, before_text,
                         after_text, created_at, detector_evidence)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        _new_id("preference-example"),
                        candidate_id,
                        job_id,
                        before,
                        after,
                        now,
                        _json(evidence),
                    ),
                )
                examples = conn.execute(
                    """
                    SELECT task_id, before_text, after_text, detector_evidence
                    FROM preference_candidate_examples
                    WHERE preference_candidate_id=?
                    ORDER BY created_at, example_id
                    """,
                    (candidate_id,),
                ).fetchall()
                occurrence_count = len(examples)
                status = "proposed" if occurrence_count >= 3 else "observing"
                confidence = min(1.0, occurrence_count / 3)
                example_payload = [
                    {
                        "job_id": item["task_id"],
                        "before": item["before_text"],
                        "after": item["after_text"],
                        "detector_evidence": json.loads(item["detector_evidence"]),
                    }
                    for item in examples
                ]
                conn.execute(
                    """
                    UPDATE preference_candidates
                    SET examples=?, occurrence_count=?, confidence=?, status=?, updated_at=?
                    WHERE ip_id=? AND preference_candidate_id=?
                    """,
                    (
                        _json(example_payload),
                        occurrence_count,
                        confidence,
                        status,
                        now,
                        ip_id,
                        candidate_id,
                    ),
                )
                candidate = conn.execute(
                    """
                    SELECT * FROM preference_candidates
                    WHERE ip_id=? AND preference_candidate_id=?
                    """,
                    (ip_id, candidate_id),
                ).fetchone()
                candidates.append(_preference_candidate(candidate, example_payload))
        return {
            **candidates[0],
            "patterns": [item[0] for item in patterns],
            "candidates": candidates,
        }

    def ingest_performance_files(
        self,
        ip_id: str,
        job_dir: Path,
    ) -> dict[str, Any]:
        _required_text(ip_id, "ip_id")
        owned_dir, status = self._owned_job_dir(ip_id, None, Path(job_dir))
        content_lane_id = _required_text(
            status.get("content_lane_id"), "content_lane_id"
        )
        account_id = _job_account_binding(status)
        if account_id is None:
            raise ValueError("one-click job lacks an immutable account binding")
        metrics, platform_analysis, next_analysis = _load_verified_metric_artifacts(owned_dir)
        platform_rows = platform_analysis.get("platforms")
        assert isinstance(platform_rows, dict)  # established by validation above
        source_body = {
            "metrics_snapshot": metrics,
            "platform_metrics_analysis_snapshot": platform_analysis,
            "next_video_analysis_snapshot": next_analysis,
        }
        now = _utc_now()
        memories: list[dict[str, Any]] = []
        with self.store._database.transaction() as conn:
            _require_ip_and_lane(conn, ip_id, content_lane_id)
            for platform, platform_snapshot in sorted(platform_rows.items()):
                if not isinstance(platform, str) or not platform.strip():
                    raise ValueError("platform metrics analysis contains an invalid platform")
                if not isinstance(platform_snapshot, dict):
                    raise ValueError("platform metrics analysis contains an invalid entry")
                video_format_id = _video_format(next_analysis)
                scoped_body = {
                    **source_body,
                    "scope": {
                        "ip_id": ip_id,
                        "content_lane_id": content_lane_id,
                        "platform": platform,
                        "account_id": account_id,
                        "video_format_id": video_format_id,
                    },
                }
                digest = "sha256:" + hashlib.sha256(
                    canonical_json(scoped_body, unordered_keys=frozenset()).encode("utf-8")
                ).hexdigest()
                existing = conn.execute(
                    """
                    SELECT * FROM performance_memories
                    WHERE ip_id=? AND source_analysis_sha256=?
                    """,
                    (ip_id, digest),
                ).fetchone()
                if existing is None:
                    conn.execute(
                        """
                        INSERT INTO performance_memories
                            (memory_id, ip_id, platform, account_id, content_lane_id,
                             video_format_id, sample_size, time_window,
                             confidence_level, evidence, recommendation, expires_at,
                             source_analysis_sha256, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, 0, 'all_verified_evidence',
                                'observing', ?, ?, NULL, ?, ?, ?)
                        """,
                        (
                            _new_id("performance"),
                            ip_id,
                            platform,
                            account_id,
                            content_lane_id,
                            video_format_id,
                            _json(_evidence(source_body, digest)),
                            _recommendation(next_analysis),
                            digest,
                            now,
                            now,
                        ),
                    )
                sample_size = conn.execute(
                    """
                    SELECT COUNT(*) FROM performance_memories
                    WHERE ip_id=? AND content_lane_id=? AND platform=?
                      AND account_id=? AND video_format_id=?
                    """,
                    (ip_id, content_lane_id, platform, account_id, video_format_id),
                ).fetchone()[0]
                confidence_level = _confidence_level(sample_size)
                conn.execute(
                    """
                    UPDATE performance_memories
                    SET sample_size=?, confidence_level=?, updated_at=?
                    WHERE ip_id=? AND content_lane_id=? AND platform=?
                      AND account_id=? AND video_format_id=?
                    """,
                    (
                        sample_size,
                        confidence_level,
                        now,
                        ip_id,
                        content_lane_id,
                        platform,
                        account_id,
                        video_format_id,
                    ),
                )
                memory = conn.execute(
                    """
                    SELECT * FROM performance_memories
                    WHERE ip_id=? AND source_analysis_sha256=?
                    """,
                    (ip_id, digest),
                ).fetchone()
                memories.append(_performance_memory(memory))
        if not memories:
            raise ValueError("platform metrics analysis contains no platform evidence")
        primary = memories[0]
        return {**primary, "memories": memories, "ingested_count": len(memories)}

    def ingest_performance_job(self, ip_id: str, job_id: str) -> dict[str, Any]:
        safe_job_id = _safe_job_id(job_id)
        return self.ingest_performance_files(ip_id, self.one_click_root / safe_job_id)

    def _owned_job_dir(
        self,
        ip_id: str,
        content_lane_id: str | None,
        job_dir: Path,
    ) -> tuple[Path, dict[str, Any]]:
        """Return one real persisted job directory; no caller path is trusted."""

        safe_job_id = _safe_job_id(job_dir.name)
        configured_root = self.one_click_root.absolute()
        expected_dir = configured_root / safe_job_id
        if job_dir.absolute() != expected_dir:
            raise ValueError("job directory must be the canonical one-click job path")
        if _is_symlink_or_not_directory(expected_dir):
            raise ValueError("one-click job directory is missing or unsafe")
        status_path = expected_dir / "status.json"
        status = _read_regular_json(status_path, "job status")
        if status.get("job_id") != safe_job_id:
            raise ValueError("job status does not match its directory")
        if status.get("ip_id") != ip_id or (
            content_lane_id is not None
            and status.get("content_lane_id") != content_lane_id
        ):
            raise ValueError("one-click job does not belong to the requested IP and lane")
        return expected_dir, status

    def list_applicable_recommendations(
        self, ip_id: str, content_lane_id: str, platform: str
    ) -> list[dict[str, Any]]:
        _required_text(ip_id, "ip_id")
        _required_text(content_lane_id, "content_lane_id")
        _required_text(platform, "platform")
        with self.store._database.transaction() as conn:
            _require_ip_and_lane(conn, ip_id, content_lane_id)
            preference_rows = conn.execute(
                """
                SELECT * FROM preference_candidates
                WHERE ip_id=? AND content_lane_id=? AND platform IS NULL
                  AND status='proposed'
                ORDER BY updated_at, preference_candidate_id
                """,
                (ip_id, content_lane_id),
            ).fetchall()
            performance_rows = conn.execute(
                """
                SELECT * FROM (
                    SELECT memory.*,
                           ROW_NUMBER() OVER (
                               PARTITION BY memory.account_id, memory.video_format_id
                               ORDER BY memory.updated_at DESC, memory.memory_id DESC
                           ) AS scope_rank
                    FROM performance_memories AS memory
                    WHERE ip_id=? AND content_lane_id=? AND platform=?
                )
                WHERE scope_rank=1
                ORDER BY account_id, video_format_id, updated_at
                """,
                (ip_id, content_lane_id, platform),
            ).fetchall()
            recommendations = []
            for row in preference_rows:
                examples = _load_json_array(row["examples"])
                recommendations.append(
                    {
                        "kind": "preference",
                        "preference_candidate_id": row["preference_candidate_id"],
                        "pattern": row["pattern"],
                        "status": row["status"],
                        "sample_size": row["occurrence_count"],
                        "confidence_level": _confidence_level(row["occurrence_count"]),
                        "examples": examples,
                        "explanation": _pattern_explanation(row["pattern"]),
                        "non_causal": True,
                        "requires_human_confirmation": True,
                    }
                )
            for row in performance_rows:
                memory = _performance_memory(row)
                recommendations.append(
                    {
                        "kind": "performance",
                        "memory_id": memory["memory_id"],
                        "platform": memory["platform"],
                        "account_id": memory["account_id"],
                        "video_format_id": memory["video_format_id"],
                        "sample_size": memory["sample_size"],
                        "confidence_level": memory["confidence_level"],
                        "recommendation": memory["recommendation"],
                        "evidence": memory["evidence"],
                        "explanation": "仅汇总已校验的本地分析样本，不表示因果关系。",
                        "non_causal": True,
                    }
                )
        return recommendations

    def list_learning_records(
        self,
        ip_id: str,
        content_lane_id: str,
        platform: str | None = None,
    ) -> dict[str, Any]:
        """Read all learning evidence in one IP/lane scope without merging platforms."""
        _required_text(ip_id, "ip_id")
        _required_text(content_lane_id, "content_lane_id")
        if platform is not None:
            platform = _required_text(platform, "platform")
        with self.store._database.transaction() as conn:
            _require_ip_and_lane(conn, ip_id, content_lane_id)
            preference_rows = conn.execute(
                """
                SELECT * FROM preference_candidates
                WHERE ip_id=? AND (content_lane_id IS NULL OR content_lane_id=?)
                ORDER BY updated_at DESC, preference_candidate_id DESC
                """,
                (ip_id, content_lane_id),
            ).fetchall()
            confirmed_rows = conn.execute(
                """
                SELECT * FROM confirmed_preferences
                WHERE ip_id=?
                  AND (content_lane_id IS NULL OR content_lane_id=?)
                  AND (platform IS NULL OR platform=?)
                ORDER BY updated_at DESC, preference_id DESC
                """,
                (ip_id, content_lane_id, platform),
            ).fetchall()
            performance_sql = """
                SELECT * FROM performance_memories
                WHERE ip_id=? AND content_lane_id=?
            """
            performance_parameters: list[Any] = [ip_id, content_lane_id]
            if platform is not None:
                performance_sql += " AND platform=?"
                performance_parameters.append(platform)
            performance_sql += " ORDER BY updated_at DESC, memory_id DESC"
            performance_rows = conn.execute(
                performance_sql, tuple(performance_parameters)
            ).fetchall()

            preference_candidates = []
            for row in preference_rows:
                examples = _load_json_array(row["examples"])
                preference_candidates.append(_preference_candidate(row, examples))
            confirmed_preferences = []
            for row in confirmed_rows:
                item = dict(row)
                item["source_refs"] = _load_json_array(item["source_refs"])
                confirmed_preferences.append(item)
            performance_memories = [
                _performance_memory(row) for row in performance_rows
            ]
        return {
            "ip_id": ip_id,
            "content_lane_id": content_lane_id,
            "platform": platform,
            "preference_candidates": preference_candidates,
            "confirmed_preferences": confirmed_preferences,
            "performance_memories": performance_memories,
        }


def _detect_patterns(
    before: str, after: str, detector_context: dict[str, Any] | None
) -> list[tuple[str, dict[str, Any]]]:
    """Return every independently evidenced catalog pattern in catalog order.

    Pattern matching deliberately has no winner-takes-all precedence: one human
    edit may evidence several distinct changes, and each is persisted separately.
    """

    removed_spans, added_spans = _changed_spans(before, after)
    base_evidence = {
        "removed_spans": removed_spans,
        "added_spans": added_spans,
    }
    patterns: list[tuple[str, dict[str, Any]]] = []

    removed_anxiety = _terms_in_spans(_ANXIETY_TERMS, removed_spans)
    if removed_anxiety and not any(term in after for term in removed_anxiety):
        patterns.append((
            "remove_anxiety_hook",
            {**base_evidence, "removed_terms": removed_anxiety},
        ))

    removed_hard_cta = _terms_in_spans(_HARD_CTA_TERMS, removed_spans)
    added_soft_cta = _terms_in_spans(_SOFT_CTA_TERMS, added_spans)
    if (
        removed_hard_cta
        and added_soft_cta
        and not any(term in after for term in removed_hard_cta)
    ):
        patterns.append((
            "replace_hard_cta",
            {
                **base_evidence,
                "removed_hard_cta": removed_hard_cta,
                "added_soft_cta": added_soft_cta,
            },
        ))

    opening_before = _opening_span(before)
    opening_after = _opening_span(after)
    opening_removed, opening_added = _changed_spans(opening_before, opening_after)
    if (
        len(opening_before) >= 24
        and len(opening_after) * 100 <= len(opening_before) * 65
        and opening_removed
    ):
        patterns.append((
            "shorten_opening",
            {
                **base_evidence,
                "opening_before": opening_before,
                "opening_after": opening_after,
                "opening_removed_spans": opening_removed,
                "opening_added_spans": opening_added,
            },
        ))

    approved_numbers = _approved_unverified_numbers(detector_context)
    removed_numbers = [
        number for number in approved_numbers if number in "".join(removed_spans)
    ]
    if removed_numbers and not any(number in after for number in removed_numbers):
        patterns.append((
            "remove_unverified_number",
            {
                **base_evidence,
                "approved_unverified_numbers": removed_numbers,
            },
        ))

    removed_generic = _terms_in_spans(_GENERIC_RESULT_TERMS, removed_spans)
    added_concrete = _terms_in_spans(_CONCRETE_RESULT_TERMS, added_spans)
    if (
        removed_generic
        and added_concrete
        and not any(term in after for term in removed_generic)
    ):
        patterns.append((
            "prefer_concrete_result",
            {
                **base_evidence,
                "removed_generic_result": removed_generic,
                "added_concrete_result": added_concrete,
            },
        ))
    return patterns


def _changed_spans(before: str, after: str) -> tuple[list[str], list[str]]:
    removed: list[str] = []
    added: list[str] = []
    for tag, before_start, before_end, after_start, after_end in SequenceMatcher(
        a=before, b=after, autojunk=False
    ).get_opcodes():
        if tag in {"delete", "replace"} and before_start != before_end:
            removed.append(before[before_start:before_end])
        if tag in {"insert", "replace"} and after_start != after_end:
            added.append(after[after_start:after_end])
    return removed, added


def _terms_in_spans(terms: tuple[str, ...], spans: list[str]) -> list[str]:
    return [term for term in terms if any(term in span for span in spans)]


def _opening_span(text: str) -> str:
    match = _SENTENCE_BOUNDARY.search(text)
    if match is not None:
        return text[: match.end()].strip()
    return text[:120].strip()


def _approved_unverified_numbers(context: dict[str, Any] | None) -> list[str]:
    if not isinstance(context, dict):
        return []
    entries = context.get("unverified_number_evidence")
    if not isinstance(entries, list):
        return []
    approved: list[str] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        number = entry.get("text")
        if (
            entry.get("approved") is True
            and entry.get("status") == "unverified"
            and isinstance(number, str)
            and _NUMBER_CLAIM.fullmatch(number.strip())
        ):
            approved.append(number.strip())
    return approved


def _load_verified_metric_artifacts(
    job_dir: Path,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    payloads: list[dict[str, Any]] = []
    for filename in _METRIC_FILES:
        path = job_dir / filename
        payloads.append(_read_regular_json(path, f"metric artifact: {filename}"))
    metrics, platform_analysis, next_analysis = payloads
    if next_analysis.get("state") != "ready":
        raise ValueError("analysis state must be ready")
    if not isinstance(platform_analysis.get("platforms"), dict) or not platform_analysis["platforms"]:
        raise ValueError("platform metrics analysis contains no platform evidence")
    return metrics, platform_analysis, next_analysis


def _safe_job_id(job_id: str) -> str:
    if not isinstance(job_id, str) or not _JOB_ID_PATTERN.fullmatch(job_id):
        raise ValueError("job id is invalid")
    return job_id


def _is_symlink_or_not_directory(path: Path) -> bool:
    try:
        return path.is_symlink() or not stat.S_ISDIR(path.lstat().st_mode)
    except OSError:
        return True


def _read_regular_json(path: Path, label: str) -> dict[str, Any]:
    try:
        mode = path.lstat().st_mode
        if path.is_symlink() or not stat.S_ISREG(mode):
            raise ValueError(f"{label} must be a regular file")
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"invalid {label}") from error
    if not isinstance(payload, dict):
        raise ValueError(f"invalid {label}")
    return payload


def _job_account_binding(status: dict[str, Any]) -> str | None:
    workspace = status.get("workspace_summary")
    content_review = status.get("content_review")
    candidates = (
        workspace.get("account") if isinstance(workspace, dict) else None,
        status.get("account_context"),
        content_review.get("account_context") if isinstance(content_review, dict) else None,
    )
    for account in candidates:
        if not isinstance(account, dict):
            continue
        for key in ("account_id", "account", "id", "account_name"):
            value = account.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def _video_format(next_analysis: dict[str, Any]) -> str:
    next_video = next_analysis.get("next_video")
    if not isinstance(next_video, dict):
        raise ValueError("next video analysis lacks a video format")
    return _required_text(next_video.get("format"), "video format")


def _confidence_level(sample_size: int) -> str:
    if sample_size < 3:
        return "observing"
    if sample_size < 6:
        return "low"
    if sample_size < 12:
        return "medium"
    return "high"


def _pattern_explanation(pattern: str) -> str:
    return {
        "remove_anxiety_hook": "在多个不同任务中，焦虑式开头被改为直接呈现问题或结果。",
        "replace_hard_cta": "在多个不同任务中，强转化 CTA 被改为低成本互动 CTA。",
        "shorten_opening": "在多个不同任务中，较长开头被显著压缩。",
        "remove_unverified_number": "在多个不同任务中，未经来源校验的数字化表述被删除。",
        "prefer_concrete_result": "在多个不同任务中，泛化结果表述被改为可交付、可核对的具体结果。",
    }[pattern]


def _evidence(source_body: dict[str, Any], digest: str) -> dict[str, Any]:
    return {**source_body, "source_analysis_sha256": digest}


def _recommendation(next_analysis: dict[str, Any]) -> str:
    priorities = next_analysis.get("priorities")
    if isinstance(priorities, list) and priorities and isinstance(priorities[0], dict):
        action = str(priorities[0].get("action") or "").strip()
        if action:
            return action
    next_video = next_analysis.get("next_video")
    if isinstance(next_video, dict):
        direction = str(next_video.get("direction") or "").strip()
        if direction:
            return direction
    return "继续收集已校验的真实样本。"


def _preference_candidate(row: Any, examples: list[dict[str, Any]]) -> dict[str, Any]:
    return {**dict(row), "examples": examples}


def _performance_memory(row: Any) -> dict[str, Any]:
    result = dict(row)
    result["evidence"] = json.loads(result["evidence"])
    return result


def _load_json_array(value: Any) -> list[Any]:
    loaded = json.loads(value)
    return loaded if isinstance(loaded, list) else []


def _require_ip_and_lane(conn: Any, ip_id: str, content_lane_id: str) -> None:
    if conn.execute("SELECT 1 FROM ip_profiles WHERE ip_id=?", (ip_id,)).fetchone() is None:
        raise LookupError("ip does not exist")
    if conn.execute(
        "SELECT 1 FROM content_lanes WHERE ip_id=? AND content_lane_id=?",
        (ip_id, content_lane_id),
    ).fetchone() is None:
        raise LookupError("content lane does not belong to ip")


def _required_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    return value.strip()


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex}"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
