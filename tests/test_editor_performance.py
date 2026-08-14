from __future__ import annotations

import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app.editor_performance import (
    PUBLIC_DEFAULT_PROFILE,
    build_editor_recommendations,
    build_script_variants,
    load_editor_performance_profile,
    publication_risk_hits,
    rank_topic_candidates,
)


def _public_profile() -> dict:
    return deepcopy(PUBLIC_DEFAULT_PROFILE)


class EditorPerformanceTests(unittest.TestCase):
    def test_missing_local_profile_uses_public_generic_defaults(self) -> None:
        with TemporaryDirectory() as directory, patch(
            "app.editor_performance.PROFILE_PATH", Path(directory) / "missing.json"
        ):
            profile = load_editor_performance_profile()

        self.assertEqual(profile["source"], "built-in public defaults")
        self.assertIsNone(profile["metrics"]["two_second_bounce_rate"])
        self.assertEqual(
            profile["defaults"]["primary_duration"],
            {"min": 15, "target": 20, "max": 25},
        )
        self.assertEqual(
            profile["defaults"]["alternate_duration"],
            {"min": 45, "target": 52, "max": 60},
        )

    def test_variants_keep_short_primary_and_long_manual_alternate(self) -> None:
        result = build_script_variants(
            {
                "hook": "先看一个真实结果，再决定怎么继续。",
                "result": "真实结果已经可核对。",
                "evidence": "已授权的工作流截图。",
                "cta": "评论或私信关键词领取清单",
                "shootable_script": (
                    "完整步骤可以逐项核对。"
                    "补充说明可以继续复用。"
                ),
            },
            profile=_public_profile(),
        )

        primary = result["script_variants"]["primary"]
        alternate = result["script_variants"]["alternate"]
        self.assertEqual(result["shootable_script"], result["short_script"])
        self.assertEqual(primary["target_seconds"], 20)
        self.assertTrue(primary["render_default"])
        self.assertFalse(alternate["render_default"])
        self.assertTrue(alternate["manual_only"])
        self.assertLessEqual(15, primary["estimated_seconds"])
        self.assertLessEqual(primary["estimated_seconds"], 25)

    def test_known_unsuitable_title_is_a_risk_hit(self) -> None:
        self.assertEqual(
            publication_risk_hits("保证爆款", _public_profile()), ["保证爆款"]
        )

    def test_digital_primary_fronts_an_existing_result_when_opening_is_slow(self) -> None:
        result = build_script_variants(
            {
                "production_mode": "digital_human_primary",
                "hook": "先从一个常见误区说起。",
                "short_script": (
                    "先从一个常见误区说起。"
                    "我们先把背景讲清楚，再慢慢补充具体步骤。"
                    "最后再看实际结果。"
                ),
                "result": "真实结果已经可核对。",
                "evidence": "已授权的工作流截图。",
                "cta": "评论或私信关键词领取清单",
            },
            profile=_public_profile(),
        )

        self.assertTrue(result["short_script"].startswith("真实结果"))

    def test_recommendations_expose_first_two_seconds_and_non_publish_gate(self) -> None:
        recommendations = build_editor_recommendations(
            {
                "title": "保证爆款",
                "hook": "真实结果可核对，再决定怎么继续。",
                "shootable_script": "真实结果已经可核对，接着看具体步骤。",
            },
            profile=_public_profile(),
        )

        self.assertTrue(recommendations["first_two_seconds"].startswith("真实结果"))
        self.assertTrue(recommendations["first_two_seconds_passed"])
        self.assertEqual(
            recommendations["cover_formula"],
            "目标受众一眼识别 + 具体结果 + 克制表达",
        )
        self.assertFalse(recommendations["publication_ready"])

    def test_topic_ranking_scores_existing_text_without_rewriting_it(self) -> None:
        candidates = [
            {"title": "空泛观点", "score": 100},
            {"title": "真实工作流", "score": 80},
        ]
        ranked = rank_topic_candidates(
            candidates, {"title": "本地创作者"}, profile=_public_profile()
        )

        self.assertEqual(
            {item["title"] for item in ranked},
            {"空泛观点", "真实工作流"},
        )
        self.assertEqual(ranked[0]["title"], "真实工作流")
        self.assertIn("工作流", ranked[0]["editor_signal_hits"])


if __name__ == "__main__":
    unittest.main()
