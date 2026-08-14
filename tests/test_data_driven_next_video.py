import json
import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.data_driven_next_video import (
    build_data_driven_copy_package,
    build_data_driven_decisions,
    prepare_data_driven_next_job,
    source_analysis_fingerprint,
)
from app.ip_memory_db import IPMemoryDatabase
from app.ip_memory_service import IPMemoryService
from app.ip_memory_store import IPMemoryStore


def ready_analysis() -> dict:
    return {
        "state": "ready",
        "source_title": "孩子用AI是偷懒？3个问题判断真实学习",
        "source_updated_at": "2026-07-29T18:15:40+08:00",
        "missing": [],
        "signals": {
            "play": 173,
            "watch_source": "creator_center:douyin",
            "retention": {
                "two_second_bounce_rate": 48.76,
                "five_second_completion_rate": 14.88,
                "average_watch_seconds": 3.76,
                "full_completion_rate": 2.65,
            },
            "engagement_rate": 1.16,
            "messages": 0,
            "qualified_parent_leads": 0,
            "p0_intent": 0,
        },
        "priorities": [
            {
                "level": "P0",
                "focus": "重做前3秒",
                "action": "直接说人群、问题和结果，删除寒暄与背景铺垫。",
            },
            {
                "level": "P1",
                "focus": "增加可收藏性",
                "action": "下一条使用清单、对比或三步法。",
            },
        ],
        "next_video": {
            "direction": "清单型续篇",
            "title": "孩子学AI，不要只看学了多少工具",
            "hook": "孩子学AI，先别数工具，先看他能不能做出一个作品。",
            "format": "真人口播 + HyperFrames + 三步清单",
            "cta": "只保留一个低成本互动动作",
        },
    }


def deep_metrics() -> dict:
    return {
        "updated_at": "2026-07-29T18:15:40+08:00",
        "platforms": {
            "douyin": {
                "funnel": {
                    "two_second_bounce_rate": {
                        "state": "available",
                        "value": 48.76,
                        "baseline": 43.18,
                    },
                    "five_second_completion_rate": {
                        "state": "available",
                        "value": 14.88,
                        "baseline": 28.26,
                    },
                    "average_watch_seconds": {
                        "state": "available",
                        "value": 3.76,
                        "baseline": 6.35,
                    },
                    "full_completion_rate": {
                        "state": "available",
                        "value": 2.65,
                        "baseline": None,
                    },
                }
            }
        },
    }


def profile_service(root: Path) -> tuple[IPMemoryService, str, str]:
    database = IPMemoryDatabase(root / "ip-memory.sqlite3")
    database.migrate()
    store = IPMemoryStore(database)
    ip_id = store.create_ip("Task 8 IP")["ip_id"]
    lane_id = store.create_content_lane(ip_id, "Education", "Parents", "traffic")[
        "content_lane_id"
    ]
    service = IPMemoryService(store)
    service.create_profile_version(ip_id, "initial profile")
    return service, ip_id, lane_id


def data_driven_key(
    source_job_id: str, source_analysis_sha256: str, profile_snapshot_sha256: str
) -> str:
    body = "\n".join(
        (source_job_id, source_analysis_sha256, profile_snapshot_sha256)
    )
    return "sha256:" + hashlib.sha256(body.encode("utf-8")).hexdigest()


def write_ready_source(source_dir: Path) -> None:
    source_dir.mkdir(parents=True, exist_ok=True)
    for name, payload in (
        ("metrics.json", {"play": "173", "likes": "2"}),
        ("platform_metrics_analysis.json", deep_metrics()),
        ("next_video_analysis.json", ready_analysis()),
    ):
        (source_dir / name).write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )


class DataDrivenNextVideoTests(unittest.TestCase):
    def test_real_retention_builds_traceable_edit_decisions(self) -> None:
        decisions = build_data_driven_decisions(ready_analysis(), deep_metrics())

        self.assertEqual(decisions[0]["metric"], "two_second_bounce_rate")
        self.assertEqual(decisions[0]["timeline_range"], "0-2s")
        self.assertEqual(decisions[0]["current"], 48.76)
        self.assertTrue(
            any(item["metric"] == "five_second_completion_rate" for item in decisions)
        )
        self.assertTrue(
            any(item["metric"] == "average_watch_seconds" for item in decisions)
        )
        self.assertTrue(
            any(item["metric"] == "engagement_rate" for item in decisions)
        )

    def test_copy_package_changes_structure_without_claiming_platform_percentages(
        self,
    ) -> None:
        decisions = build_data_driven_decisions(ready_analysis(), deep_metrics())
        package = build_data_driven_copy_package(
            ready_analysis(),
            decisions,
            account={
                "account_name": "本地创作者",
                "audience": "带孩子一起学习和使用AI的家庭",
                "cta": "评论区告诉我，你最想先看孩子哪一步。",
            },
        )

        self.assertEqual(len(package["hook_variants"]), 3)
        self.assertIn("作品", package["short_script"])
        self.assertIn("三件事", package["short_script"])
        self.assertIn("评论区", package["cta"])
        self.assertNotIn("48.76", package["short_script"])
        self.assertNotIn("14.88", package["short_script"])
        self.assertGreaterEqual(len(package["cover_variants"]), 2)
        self.assertTrue(package["data_driven_decisions"])

    def test_fingerprint_is_deterministic_and_changes_with_source_data(self) -> None:
        metrics = {"play": "173", "likes": "2"}
        first = source_analysis_fingerprint(
            metrics, deep_metrics(), ready_analysis()
        )
        second = source_analysis_fingerprint(
            dict(metrics), deep_metrics(), ready_analysis()
        )
        changed = source_analysis_fingerprint(
            {"play": "174", "likes": "2"}, deep_metrics(), ready_analysis()
        )

        self.assertEqual(first, second)
        self.assertNotEqual(first, changed)

    def test_same_metrics_with_different_frozen_profiles_creates_distinct_jobs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_dir = root / "jobs" / "source-job"
            source_dir.mkdir(parents=True)
            for name, payload in (
                ("metrics.json", {"play": "173", "likes": "2"}),
                ("platform_metrics_analysis.json", deep_metrics()),
                ("next_video_analysis.json", ready_analysis()),
            ):
                (source_dir / name).write_text(
                    json.dumps(payload, ensure_ascii=False), encoding="utf-8"
                )
            service, ip_id, lane_id = profile_service(root)
            first_snapshot = service.freeze_task_snapshot("historical-a", ip_id, lane_id)
            service.create_profile_version(ip_id, "revised profile")
            second_snapshot = service.freeze_task_snapshot("historical-b", ip_id, lane_id)

            with (
                patch("app.one_click_jobs.ONE_CLICK_DIR", root / "one-click"),
                patch("app.one_click_jobs._ip_memory_service", return_value=service),
            ):
                first = prepare_data_driven_next_job(
                    "source-job",
                    source_dir=source_dir,
                    account={},
                    digital_human_mode="heygen_web_manual",
                    ip_id=ip_id,
                    content_lane_id=lane_id,
                    profile_snapshot_id=first_snapshot["profile_snapshot_id"],
                    ip_memory_service=service,
                )
                second = prepare_data_driven_next_job(
                    "source-job",
                    source_dir=source_dir,
                    account={},
                    digital_human_mode="heygen_web_manual",
                    ip_id=ip_id,
                    content_lane_id=lane_id,
                    profile_snapshot_id=second_snapshot["profile_snapshot_id"],
                    ip_memory_service=service,
                )

        self.assertNotEqual(first["job_id"], second["job_id"])
        self.assertEqual(first["profile_snapshot_id"], first_snapshot["profile_snapshot_id"])
        self.assertEqual(second["profile_snapshot_id"], second_snapshot["profile_snapshot_id"])
        self.assertEqual(first["ip_id"], ip_id)
        self.assertEqual(first["content_lane_id"], lane_id)

    def test_data_driven_profile_version_and_historical_snapshot_are_mutually_exclusive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_dir = root / "source"
            source_dir.mkdir()
            service, ip_id, lane_id = profile_service(root)
            snapshot = service.freeze_task_snapshot("historical", ip_id, lane_id)

            with self.assertRaisesRegex(ValueError, "profile_snapshot_selection_invalid"):
                prepare_data_driven_next_job(
                    "source-job",
                    source_dir=source_dir,
                    account={},
                    digital_human_mode="heygen_web_manual",
                    ip_id=ip_id,
                    content_lane_id=lane_id,
                    requested_profile_version="current",
                    profile_snapshot_id=snapshot["profile_snapshot_id"],
                    ip_memory_service=service,
                )

    def test_tampered_idempotency_index_cannot_reuse_an_unrelated_job(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_dir = root / "jobs" / "source-job"
            one_click_dir = root / "one-click"
            write_ready_source(source_dir)
            service, ip_id, lane_id = profile_service(root)
            requested_snapshot = service.freeze_task_snapshot("historical-a", ip_id, lane_id)
            service.create_profile_version(ip_id, "revised profile")
            unrelated_snapshot = service.freeze_task_snapshot("historical-b", ip_id, lane_id)
            source_hash = source_analysis_fingerprint(
                {"play": "173", "likes": "2"}, deep_metrics(), ready_analysis()
            )
            poisoned_key = data_driven_key(
                "source-job",
                source_hash,
                requested_snapshot["profile_snapshot_sha256"],
            )

            with (
                patch("app.one_click_jobs.ONE_CLICK_DIR", one_click_dir),
                patch("app.one_click_jobs._ip_memory_service", return_value=service),
            ):
                unrelated = prepare_data_driven_next_job(
                    "source-job",
                    source_dir=source_dir,
                    account={},
                    digital_human_mode="heygen_web_manual",
                    ip_id=ip_id,
                    content_lane_id=lane_id,
                    profile_snapshot_id=unrelated_snapshot["profile_snapshot_id"],
                    ip_memory_service=service,
                )
                (source_dir / "next_video_production.json").write_text(
                    json.dumps(
                        {
                            "source_job_id": "source-job",
                            "versions": {poisoned_key: {"job_id": unrelated["job_id"]}},
                        }
                    ),
                    encoding="utf-8",
                )

                rebuilt = prepare_data_driven_next_job(
                    "source-job",
                    source_dir=source_dir,
                    account={},
                    digital_human_mode="heygen_web_manual",
                    ip_id=ip_id,
                    content_lane_id=lane_id,
                    profile_snapshot_id=requested_snapshot["profile_snapshot_id"],
                    ip_memory_service=service,
                )

            repaired = json.loads(
                (source_dir / "next_video_production.json").read_text(encoding="utf-8")
            )
        self.assertNotEqual(rebuilt["job_id"], unrelated["job_id"])
        self.assertFalse(rebuilt["idempotent_reuse"])
        self.assertEqual(repaired["versions"][poisoned_key]["job_id"], rebuilt["job_id"])
        self.assertEqual(repaired["quarantined_idempotency_entries"][-1]["reason"], "binding_mismatch")

    def test_missing_or_malformed_idempotency_targets_are_quarantined_before_rebuild(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_dir = root / "jobs" / "source-job"
            one_click_dir = root / "one-click"
            write_ready_source(source_dir)
            service, ip_id, lane_id = profile_service(root)
            snapshot = service.freeze_task_snapshot("historical", ip_id, lane_id)
            source_hash = source_analysis_fingerprint(
                {"play": "173", "likes": "2"}, deep_metrics(), ready_analysis()
            )
            key = data_driven_key(
                "source-job", source_hash, snapshot["profile_snapshot_sha256"]
            )

            with (
                patch("app.one_click_jobs.ONE_CLICK_DIR", one_click_dir),
                patch("app.one_click_jobs._ip_memory_service", return_value=service),
            ):
                for job_id, reason in (("deadbeefcafe", "missing_job"), ("badbadbadbad", "malformed_job")):
                    if reason == "malformed_job":
                        malformed_dir = one_click_dir / job_id
                        malformed_dir.mkdir(parents=True)
                        (malformed_dir / "status.json").write_text("[]", encoding="utf-8")
                    (source_dir / "next_video_production.json").write_text(
                        json.dumps({"versions": {key: {"job_id": job_id}}}),
                        encoding="utf-8",
                    )

                    rebuilt = prepare_data_driven_next_job(
                        "source-job",
                        source_dir=source_dir,
                        account={},
                        digital_human_mode="heygen_web_manual",
                        ip_id=ip_id,
                        content_lane_id=lane_id,
                        profile_snapshot_id=snapshot["profile_snapshot_id"],
                        ip_memory_service=service,
                    )
                    repaired = json.loads(
                        (source_dir / "next_video_production.json").read_text(encoding="utf-8")
                    )

                    self.assertFalse(rebuilt["idempotent_reuse"])
                    self.assertEqual(repaired["versions"][key]["job_id"], rebuilt["job_id"])
                    self.assertEqual(
                        repaired["quarantined_idempotency_entries"][-1]["reason"], reason
                    )

    def test_task_creation_stops_at_content_review_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_dir = root / "jobs" / "source-job"
            one_click_dir = root / "one-click"
            source_dir.mkdir(parents=True)
            (source_dir / "metrics.json").write_text(
                json.dumps({"play": "173", "likes": "2"}, ensure_ascii=False),
                encoding="utf-8",
            )
            (source_dir / "platform_metrics_analysis.json").write_text(
                json.dumps(deep_metrics(), ensure_ascii=False),
                encoding="utf-8",
            )
            (source_dir / "next_video_analysis.json").write_text(
                json.dumps(ready_analysis(), ensure_ascii=False),
                encoding="utf-8",
            )
            service, ip_id, lane_id = profile_service(root)
            snapshot = service.freeze_task_snapshot("historical", ip_id, lane_id)

            with (
                patch("app.one_click_jobs.ONE_CLICK_DIR", one_click_dir),
                patch("app.one_click_jobs._ip_memory_service", return_value=service),
            ):
                first = prepare_data_driven_next_job(
                    "source-job",
                    source_dir=source_dir,
                    account={
                        "account_name": "本地创作者",
                        "audience": "带孩子一起学习和使用AI的家庭",
                    },
                    digital_human_mode="heygen_web_manual",
                    ip_id=ip_id,
                    content_lane_id=lane_id,
                    profile_snapshot_id=snapshot["profile_snapshot_id"],
                    ip_memory_service=service,
                )
                second = prepare_data_driven_next_job(
                    "source-job",
                    source_dir=source_dir,
                    account={
                        "account_name": "本地创作者",
                        "audience": "带孩子一起学习和使用AI的家庭",
                    },
                    digital_human_mode="heygen_web_manual",
                    ip_id=ip_id,
                    content_lane_id=lane_id,
                    profile_snapshot_id=snapshot["profile_snapshot_id"],
                    ip_memory_service=service,
                )

            self.assertEqual(first["state"], "awaiting_content_review")
            self.assertEqual(first["stage"], "CONTENT_REVIEW_REQUIRED")
            self.assertEqual(first["initiated_by"], "data_driven_next")
            self.assertFalse(first["publish_allowed"])
            self.assertIsNone(first["digital_human"])
            self.assertEqual(first["job_id"], second["job_id"])
            self.assertFalse(first["idempotent_reuse"])
            self.assertTrue(second["idempotent_reuse"])
            self.assertTrue(first["content_review"]["rewrite"]["primary"]["script"])
            self.assertGreaterEqual(
                first["content_review"]["rewrite"]["primary"]["estimated_seconds"],
                15,
            )
            self.assertLessEqual(
                first["content_review"]["rewrite"]["primary"]["estimated_seconds"],
                25,
            )
            self.assertGreaterEqual(
                first["content_review"]["rewrite"]["alternate"]["estimated_seconds"],
                45,
            )
            self.assertLessEqual(
                first["content_review"]["rewrite"]["alternate"]["estimated_seconds"],
                60,
            )
            self.assertTrue(
                (one_click_dir / first["job_id"] / "data_driven_source.json").exists()
            )
            self.assertTrue(
                (
                    one_click_dir
                    / first["job_id"]
                    / "data_driven_decisions.json"
                ).exists()
            )

    def test_task_creation_rejects_analysis_that_is_not_ready(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source_dir = Path(tmp)
            (source_dir / "metrics.json").write_text("{}", encoding="utf-8")
            (source_dir / "platform_metrics_analysis.json").write_text(
                "{}", encoding="utf-8"
            )
            (source_dir / "next_video_analysis.json").write_text(
                json.dumps(
                    {
                        "state": "collecting",
                        "missing": ["完播或平均观看"],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValueError, "核心数据"):
                prepare_data_driven_next_job(
                    "source-job",
                    source_dir=source_dir,
                    account={},
                    digital_human_mode="heygen_web_manual",
                    ip_id="ip-a",
                    content_lane_id="lane-a",
                )


if __name__ == "__main__":
    unittest.main()
