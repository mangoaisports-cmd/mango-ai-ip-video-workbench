import unittest

from app.performance_analysis import analyze_video_metrics


class PerformanceAnalysisTests(unittest.TestCase):
    def test_low_watch_and_low_engagement_prioritize_hook_and_collectability(self) -> None:
        result = analyze_video_metrics(
            {
                "play": "1000",
                "watch": "22%",
                "likes": "10",
                "comments": "3",
                "saves": "4",
                "shares": "1",
                "messages": "0",
                "qualified_parent_leads": "0",
                "p0_intent": "0",
            },
            title="孩子学AI别只追工具",
        )

        self.assertEqual(result["state"], "ready")
        self.assertEqual(result["priorities"][0]["focus"], "重做前3秒")
        self.assertEqual(result["signals"]["engagement_rate"], 1.8)
        self.assertEqual(result["next_video"]["direction"], "清单型续篇")

    def test_real_leads_trigger_same_topic_case_followup(self) -> None:
        result = analyze_video_metrics(
            {
                "play": "800",
                "watch": "41%",
                "likes": "30",
                "comments": "8",
                "saves": "15",
                "shares": "5",
                "messages": "6",
                "qualified_parent_leads": "3",
                "p0_intent": "1",
            }
        )

        self.assertEqual(result["priorities"][0]["focus"], "立即做同主题案例篇")
        self.assertEqual(result["next_video"]["direction"], "同主题案例篇")
        self.assertEqual(result["signals"]["p0_to_lead_rate"], 33.33)

    def test_missing_core_metrics_does_not_invent_a_decision(self) -> None:
        result = analyze_video_metrics({"play": "", "watch": ""})

        self.assertEqual(result["state"], "collecting")
        self.assertIn("播放", result["missing"])
        self.assertIn("先补观看数据", result["priorities"][0]["focus"])

    def test_platform_retention_satisfies_watch_requirement(self) -> None:
        result = analyze_video_metrics(
            {
                "play": "173",
                "watch": "",
                "likes": "2",
                "comments": "0",
                "saves": "0",
                "shares": "0",
            },
            platform_analysis={
                "updated_at": "2026-07-29T18:15:40+08:00",
                "platforms": {
                    "douyin": {
                        "funnel": {
                            "two_second_bounce_rate": {
                                "state": "available",
                                "value": 48.76,
                                "unit": "%",
                            },
                            "five_second_completion_rate": {
                                "state": "available",
                                "value": 14.88,
                                "unit": "%",
                            },
                            "average_watch_seconds": {
                                "state": "available",
                                "value": 3.76,
                                "unit": "秒",
                            },
                            "full_completion_rate": {
                                "state": "available",
                                "value": 2.65,
                                "unit": "%",
                            },
                        },
                        "metric_provenance": {
                            "source": "creator_center",
                            "collected_at": "2026-07-29T18:15:40+08:00",
                        },
                    }
                },
            },
        )

        self.assertEqual(result["state"], "ready")
        self.assertNotIn("完播或平均观看", result["missing"])
        self.assertEqual(result["signals"]["watch_source"], "creator_center:douyin")
        self.assertEqual(result["signals"]["retention"]["average_watch_seconds"], 3.76)
        self.assertEqual(result["priorities"][0]["focus"], "重做前3秒")
        self.assertEqual(result["source_updated_at"], "2026-07-29T18:15:40+08:00")


if __name__ == "__main__":
    unittest.main()
