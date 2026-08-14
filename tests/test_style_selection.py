from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from app.style_selection import (
    STYLE_CATALOG,
    build_content_review,
    build_style_candidates,
    refreeze_content,
    render_style_storyboards,
    validate_content_confirmation,
    validate_style_selection,
)


class StyleSelectionTests(unittest.TestCase):
    def test_catalog_covers_required_hyperframes_styles(self) -> None:
        self.assertEqual(
            {item["style_id"] for item in STYLE_CATALOG},
            {
                "dense_ip_talk",
                "emotional_documentary",
                "rhythm_montage",
                "minimal_business",
                "cinematic_brand",
                "faceless_explainer",
            },
        )

    def test_ranking_changes_with_content_and_exposes_complete_cards(self) -> None:
        tech = build_style_candidates(
            {"title": "Codex自动工作流", "short_script": "展示真实操作结果"},
            {"summary": {"visual_patterns": ["快节奏证据窗"]}},
            {"talking_head": True, "screen_recording": True},
        )
        story = build_style_candidates(
            {"title": "我和孩子第一次讨论未来", "short_script": "一段家庭经历与价值转折"},
            {"summary": {"visual_patterns": ["慢节奏情绪推进"]}},
            {"talking_head": True, "screen_recording": False},
        )
        self.assertNotEqual(tech[0]["style_id"], story[0]["style_id"])
        required = {
            "style_id",
            "style_version",
            "name_zh",
            "summary",
            "suitable_for",
            "editing_features",
            "capabilities",
            "estimated_minutes",
            "paid_services",
            "parameters",
            "recommended",
            "recommendation_reason",
        }
        for card in tech:
            self.assertTrue(required <= card.keys())

    def test_content_review_contains_details_and_autofill(self) -> None:
        copy_package = {
            "title": "原创标题",
            "hook": "原创钩子",
            "short_script": "原创短稿。第二句。",
            "long_script": "原创长稿。",
            "description": "简介",
            "tags": ["AI"],
            "cover_variants": ["封面一"],
            "visual_cards": [],
            "platform_packages": {},
        }
        benchmark = {
            "transcript": {
                "text": "对标完整原稿",
                "segments": [{"start": 0.0, "end": 2.5, "text": "原句"}],
            },
            "timeline": [
                {
                    "start": 0.0,
                    "end": 2.5,
                    "spoken_text": "原句",
                    "transition": "稳定",
                }
            ],
            "summary": {"reusable_rules": ["先给冲突"]},
        }
        review = build_content_review(copy_package, benchmark, {"talking_head": True})
        self.assertEqual(review["benchmark"]["transcript"], "原句")
        self.assertEqual(
            review["benchmark"]["segments"][0],
            {"start": 0.0, "end": 2.5, "text": "原句"},
        )
        self.assertEqual(review["rewrite"]["primary"]["timeline"][0]["start"], 0.0)
        self.assertTrue(review["change_analysis"][0]["reason"])
        self.assertTrue(review["autofill"]["title"])
        self.assertIn("fact_ledger", review)

    def test_content_review_rebuilds_full_transcript_from_every_timestamp_segment(self) -> None:
        benchmark = {
            "duration_seconds": 12.0,
            "transcript": {
                "text": "只缓存了前两句。",
                "segments": [
                    {"start": 0.0, "end": 2.5, "text": "第一句。"},
                    {"start": 2.5, "end": 5.0, "text": "第二句。"},
                    {"start": 5.0, "end": 8.5, "text": "第三句不能丢。"},
                    {"start": 8.5, "end": 11.6, "text": "最后一句也要展示。"},
                ],
            },
        }

        review = build_content_review(
            {"title": "原创", "short_script": "新稿。", "long_script": "长稿。"},
            benchmark,
            {},
        )

        self.assertEqual(
            review["benchmark"]["transcript"],
            "第一句。第二句。第三句不能丢。最后一句也要展示。",
        )
        self.assertEqual(review["benchmark"]["transcript_completeness"]["segment_count"], 4)
        self.assertEqual(review["benchmark"]["transcript_completeness"]["last_timestamp"], 11.6)
        self.assertTrue(review["benchmark"]["transcript_completeness"]["all_segments_included"])

    def test_content_review_autofills_account_context_and_delivery_profile(self) -> None:
        review = build_content_review(
            {
                "title": "Codex不是工具清单",
                "short_script": "先看孩子能不能讲清问题。",
                "long_script": "长版口播。",
                "audience": "带孩子一起学AI的家庭",
                "topic": "孩子使用AI",
                "pain": "家长只会囤工具",
                "cta": "一起讨论孩子未来的发展",
                "keywords": ["Codex", "AI", "孩子"],
            },
            {
                "duration_seconds": 3.0,
                "transcript": {
                    "text": "完整原稿",
                    "segments": [{"start": 0.0, "end": 2.9, "text": "完整原稿"}],
                },
            },
            {},
            account={"positioning": "AI带娃实操", "audience": "关注孩子AI学习的成年人"},
        )
        self.assertEqual(review["account_context"]["content_lane"], "AI带娃实操")
        self.assertEqual(review["account_context"]["video_direction"], "孩子使用AI")
        self.assertEqual(review["delivery_profile"]["speed"], 1.10)
        self.assertIn("AI", review["delivery_profile"]["emphasis_words"])

    def test_content_confirmation_rejects_incomplete_benchmark_transcript(self) -> None:
        review = build_content_review(
            {"title": "原创", "short_script": "新稿。", "long_script": "长稿。"},
            {
                "duration_seconds": 30.0,
                "transcript": {
                    "text": "只有开头",
                    "segments": [{"start": 0.0, "end": 2.0, "text": "只有开头"}],
                },
            },
            {},
        )
        with self.assertRaisesRegex(ValueError, "逐字稿不完整"):
            validate_content_confirmation(review)

    def test_content_confirmation_rejects_unknown_video_duration(self) -> None:
        review = build_content_review(
            {"title": "原创", "short_script": "新稿。", "long_script": "长稿。"},
            {
                "transcript": {
                    "text": "只有一个带时间戳的片段",
                    "segments": [
                        {"start": 0.0, "end": 2.0, "text": "只有一个带时间戳的片段"}
                    ],
                },
            },
            {},
        )

        with self.assertRaisesRegex(ValueError, "时长|来源"):
            validate_content_confirmation(review)

    def test_content_confirmation_blocks_unconfirmed_fact_after_synonym_rewrite(self) -> None:
        review = build_content_review(
            {
                "title": "原创",
                "short_script": "这套方法能让效果直接翻倍。",
                "long_script": "长稿。",
                "fact_ledger": [
                    {
                        "statement": "100%效果",
                        "source": "待核验截图",
                        "authorized": False,
                        "confirmed": False,
                        "allowed_positions": ["正文"],
                    }
                ],
            },
            {
                "duration_seconds": 3.0,
                "transcript": {
                    "text": "完整原稿",
                    "segments": [{"start": 0.0, "end": 3.0, "text": "完整原稿"}],
                },
            },
            {},
        )

        with self.assertRaisesRegex(ValueError, "事实|授权"):
            validate_content_confirmation(review)

    def test_content_confirmation_allows_explicitly_confirmed_authorized_fact(self) -> None:
        review = build_content_review(
            {
                "title": "原创",
                "short_script": "这套方法能让效果直接翻倍。",
                "long_script": "长稿。",
                "fact_ledger": [
                    {
                        "statement": "100%效果",
                        "source": "已核验截图",
                        "authorized": True,
                        "confirmed": True,
                        "allowed_positions": ["正文"],
                    }
                ],
            },
            {
                "duration_seconds": 3.0,
                "transcript": {
                    "text": "完整原稿",
                    "segments": [{"start": 0.0, "end": 3.0, "text": "完整原稿"}],
                },
            },
            {},
        )

        validate_content_confirmation(review)

    def test_refreeze_applies_fact_confirmation_without_editing_fact_text(self) -> None:
        review = build_content_review(
            {
                "title": "原创",
                "short_script": "这套判断来自真实实践。",
                "long_script": "长稿。",
                "fact_ledger": [
                    {
                        "statement": "本人确认的可核验过程",
                        "source": "本人实践",
                        "authorized": False,
                        "confirmed": False,
                        "allowed_positions": ["正文", "证据窗"],
                    }
                ],
            },
            {
                "duration_seconds": 3.0,
                "transcript": {
                    "text": "完整原稿",
                    "segments": [{"start": 0.0, "end": 3.0, "text": "完整原稿"}],
                },
            },
            {},
        )

        with tempfile.TemporaryDirectory() as directory:
            revised = refreeze_content(
                review,
                {
                    "fact_confirmations": [
                        {"index": 0, "confirmed": True, "authorized": True}
                    ]
                },
                Path(directory),
            )

        fact = revised["fact_ledger"][0]
        self.assertEqual(fact["statement"], "本人确认的可核验过程")
        self.assertTrue(fact["confirmed"])
        self.assertTrue(fact["authorized"])

    def test_refreeze_rejects_unknown_fact_confirmation_index(self) -> None:
        review = build_content_review(
            {
                "title": "原创",
                "short_script": "主稿。",
                "long_script": "长稿。",
                "fact_ledger": [{"statement": "事实", "confirmed": False, "authorized": False}],
            },
            {
                "duration_seconds": 3.0,
                "transcript": {
                    "text": "完整原稿",
                    "segments": [{"start": 0.0, "end": 3.0, "text": "完整原稿"}],
                },
            },
            {},
        )

        with tempfile.TemporaryDirectory() as directory, self.assertRaisesRegex(
            ValueError, "事实"
        ):
            refreeze_content(
                review,
                {
                    "fact_confirmations": [
                        {"index": 4, "confirmed": True, "authorized": True}
                    ]
                },
                Path(directory),
            )

    def test_content_confirmation_rejects_transcript_with_large_internal_gap(self) -> None:
        review = build_content_review(
            {"title": "原创", "short_script": "新稿。", "long_script": "长稿。"},
            {
                "duration_seconds": 30.0,
                "transcript": {
                    "text": "开头和结尾",
                    "segments": [
                        {"start": 0.0, "end": 1.0, "text": "开头"},
                        {"start": 29.0, "end": 30.0, "text": "结尾"},
                    ],
                },
            },
            {},
        )

        with self.assertRaisesRegex(ValueError, "逐字稿不完整"):
            validate_content_confirmation(review)

    def test_refreeze_preserves_revision_and_changes_fingerprint(self) -> None:
        review = build_content_review(
            {"title": "原题", "short_script": "原稿。", "long_script": "长稿。"},
            {"transcript": {"text": "对标", "segments": []}, "timeline": []},
            {},
        )
        with tempfile.TemporaryDirectory() as temp:
            revision_dir = Path(temp)
            first = refreeze_content(review, {"title": "新标题"}, revision_dir)
            second = refreeze_content(first, {"primary_script": "修改后的口播"}, revision_dir)
            self.assertEqual(second["content_revision"], first["content_revision"] + 1)
            self.assertNotEqual(second["script_fingerprint"], first["script_fingerprint"])
            self.assertEqual(len(list(revision_dir.glob("revision-*.json"))), 2)
            self.assertEqual(
                json.loads((revision_dir / "revision-0002.json").read_text(encoding="utf-8"))[
                    "content_revision"
                ],
                2,
            )

    def test_storyboard_fallback_always_creates_preview_images(self) -> None:
        review = build_content_review(
            {"title": "原题", "short_script": "原稿。", "long_script": "长稿。"},
            {"transcript": {"text": "对标", "segments": []}, "timeline": []},
            {},
        )
        candidates = build_style_candidates(review["autofill"], {}, {}, limit=3)
        with tempfile.TemporaryDirectory() as temp:
            previews = render_style_storyboards(candidates, review, Path(temp))
            self.assertTrue(all(Path(item["storyboard_path"]).is_file() for item in previews))
            self.assertTrue(
                all(
                    item["preview_state"] in {"storyboard_ready", "video_preview_ready"}
                    for item in previews
                )
            )

    def test_selection_rejects_non_candidate_and_normalizes_parameters(self) -> None:
        candidates = build_style_candidates({"title": "AI口播"}, {}, {}, limit=3)
        with self.assertRaisesRegex(ValueError, "不在当前候选"):
            validate_style_selection(candidates, {"style_id": "cinematic_brand"})
        selected = validate_style_selection(
            candidates,
            {
                "style_id": candidates[0]["style_id"],
                "parameters": {"transition_intensity": 99, "pip": True},
            },
        )
        self.assertEqual(selected["parameters"]["transition_intensity"], 3)
        self.assertTrue(selected["parameters"]["pip"])


if __name__ == "__main__":
    unittest.main()
