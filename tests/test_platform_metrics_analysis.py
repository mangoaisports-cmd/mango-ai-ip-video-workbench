import unittest

from app.platform_metrics_analysis import build_platform_metrics_analysis


class PlatformMetricsAnalysisTests(unittest.TestCase):
    def setUp(self):
        self.record = {
            "metric_provenance": {
                "source": "creator_center",
                "exact_fields": [
                    "two_second_bounce_rate",
                    "five_second_completion_rate",
                    "full_completion_rate",
                    "average_watch_seconds",
                ],
            },
            "retention_metrics": {
                "duration_seconds": 21.0,
                "two_second_bounce_rate": 48.74,
                "three_second_completion_rate": None,
                "five_second_completion_rate": 14.29,
                "full_completion_rate": 2.70,
                "average_watch_seconds": 4.0,
            },
            "account_baseline": {
                "sample_size": 13,
                "average_two_second_bounce_rate": 43.18,
                "average_five_second_completion_rate": 28.26,
                "average_watch_seconds": 6.35,
            },
        }

    def test_builds_unsupported_three_second_and_ordered_repairs(self):
        analysis = build_platform_metrics_analysis(self.record)

        self.assertEqual(analysis["confidence"], "low")
        self.assertEqual(
            analysis["funnel"]["three_second_completion_rate"]["state"],
            "unsupported",
        )
        self.assertIsNone(
            analysis["funnel"]["three_second_completion_rate"]["value"]
        )
        self.assertEqual(
            [
                item["timeline_range"]
                for item in analysis["repair_recommendations"]
            ],
            ["0-2s", "2-5s", "0-16s", "19-21s"],
        )

    def test_two_second_delta_of_exactly_three_points_triggers(self):
        self.record["retention_metrics"]["two_second_bounce_rate"] = 46.18
        analysis = build_platform_metrics_analysis(self.record)

        self.assertIn(
            "two_second_bounce_rate",
            [item["metric"] for item in analysis["repair_recommendations"]],
        )

    def test_five_second_at_exactly_seventy_five_percent_does_not_trigger(self):
        self.record["retention_metrics"]["five_second_completion_rate"] = 21.195
        analysis = build_platform_metrics_analysis(self.record)

        self.assertNotIn(
            "five_second_completion_rate",
            [item["metric"] for item in analysis["repair_recommendations"]],
        )

    def test_watch_ratio_and_full_completion_thresholds(self):
        self.record["retention_metrics"].update(
            {
                "duration_seconds": 20.0,
                "average_watch_seconds": 5.9,
                "full_completion_rate": 4.99,
            }
        )
        analysis = build_platform_metrics_analysis(self.record)
        metrics = [
            item["metric"] for item in analysis["repair_recommendations"]
        ]

        self.assertIn("average_watch_ratio", metrics)
        self.assertIn("full_completion_rate", metrics)

    def test_flags_observed_keyword_mispronunciations_as_hard_failure(self):
        speech = {
            "expected_normalized": (
                "三个问题判断孩子用ai就是偷懒吗先问三件事解决什么"
                "为什么信这个答案最后交付什么作品能解释能核对能修改"
                "才是在学习评论或私信先锋队加入家庭ai共学讨论"
            ),
            "actual_normalized": (
                "三个问题判断孩子用ai就是頭懶吗先问三件事解決什么"
                "为什么信这个答案最后教父什么作品能解釋能和对能修改"
                "才是在学习評論或私信先封对加入家庭ai共学討論"
            ),
            "segments": [
                {"start": 7.56, "end": 9.04, "text": "最后教父什么作品"},
                {"start": 9.04, "end": 12.96, "text": "能解釋能和对能修改"},
                {
                    "start": 16.64,
                    "end": 21.0,
                    "text": "評論或私信先封对加入家庭AI共学討論",
                },
            ],
            "status": "manually_approved",
        }
        analysis = build_platform_metrics_analysis(
            self.record, speech_verification=speech
        )
        replacements = {
            (item["expected"], item["actual"])
            for item in analysis["speech_qa"]["replacements"]
        }

        self.assertTrue(analysis["speech_qa"]["hard_failure"])
        self.assertIn(("交付", "教父"), replacements)
        self.assertIn(("核对", "和对"), replacements)
        self.assertIn(("先锋队", "先封对"), replacements)

    def test_checks_every_occurrence_of_a_critical_term(self):
        analysis = build_platform_metrics_analysis(
            self.record,
            speech_verification={
                "expected_normalized": "先交付初稿再交付成片",
                "actual_normalized": "先交付初稿再教父成片",
                "segments": [
                    {"start": 4.0, "end": 6.0, "text": "再教父成片"}
                ],
            },
        )

        replacements = analysis["speech_qa"]["replacements"]
        self.assertEqual(len(replacements), 1)
        self.assertEqual(replacements[0]["expected"], "交付")
        self.assertEqual(replacements[0]["actual"], "教父")
        self.assertTrue(analysis["speech_qa"]["hard_failure"])

    def test_short_video_repair_ranges_never_exceed_duration(self):
        self.record["retention_metrics"].update(
            {
                "duration_seconds": 10.0,
                "two_second_bounce_rate": 43.18,
                "five_second_completion_rate": 28.26,
                "average_watch_seconds": 2.0,
                "full_completion_rate": 2.0,
            }
        )

        analysis = build_platform_metrics_analysis(self.record)
        repairs = {
            item["metric"]: item
            for item in analysis["repair_recommendations"]
        }

        self.assertEqual(
            repairs["average_watch_ratio"]["timeline_range"], "0-10s"
        )
        self.assertNotIn(
            "15-16秒", repairs["average_watch_ratio"]["action"]
        )
        self.assertEqual(
            repairs["full_completion_rate"]["timeline_range"], "8-10s"
        )

    def test_missing_sample_size_remains_unknown_with_low_confidence(self):
        self.record["account_baseline"]["sample_size"] = None

        analysis = build_platform_metrics_analysis(self.record)

        self.assertIsNone(analysis["sample_size"])
        self.assertEqual(analysis["confidence"], "low")


if __name__ == "__main__":
    unittest.main()
