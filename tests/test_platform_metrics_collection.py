import json
import tempfile
import unittest
from pathlib import Path

from app.platform_metrics_collection import (
    initialize_tracking_platforms,
    merge_collection_result,
    parse_collector_output,
    record_collection_error,
)


class PlatformMetricsCollectionTests(unittest.TestCase):
    def test_missing_account_uses_generic_local_alias(self):
        with tempfile.TemporaryDirectory() as tmp:
            tracking = initialize_tracking_platforms(
                Path(tmp), {"douyin": {"name": "抖音"}}
            )

        self.assertEqual(tracking["platforms"]["douyin"]["account"], "local-account")

    def test_parses_last_json_line_after_cli_logs(self):
        output = 'cookie 有效\n{"platform":"tencent","metrics":{"play":13}}\n'

        result = parse_collector_output(output)

        self.assertEqual(result["metrics"]["play"], 13)

    def test_merges_snapshot_and_updates_public_metrics(self):
        with tempfile.TemporaryDirectory() as tmp:
            job_dir = Path(tmp)
            result = {
                "platform": "tencent",
                "platform_post_key": "post-1",
                "title": "标题",
                "posted_at": "2026年07月29日 14:01",
                "source_url": "https://channels.weixin.qq.com/platform/post/list",
                "collected_at": "2026-07-29T14:23:58+08:00",
                "metrics": {
                    "play": 13,
                    "likes": 2,
                    "comments": 1,
                    "shares": 3,
                    "recommendations": 4,
                },
            }

            payload = merge_collection_result(
                job_dir, result, account="sample-account"
            )

            self.assertEqual(payload["platforms"]["tencent"]["latest"]["play"], 13)
            self.assertEqual(payload["platforms"]["tencent"]["snapshots"][0]["play"], 13)
            metrics = json.loads((job_dir / "metrics.json").read_text())
            self.assertEqual(metrics["play"], "13")
            self.assertEqual(metrics["likes"], "2")
            self.assertIn("跨平台", metrics["notes"])

    def test_aggregates_latest_values_across_collected_platforms(self):
        with tempfile.TemporaryDirectory() as tmp:
            job_dir = Path(tmp)
            for platform, play, likes in (
                ("douyin", 116, 2),
                ("tencent", 16, 0),
            ):
                merge_collection_result(
                    job_dir,
                    {
                        "platform": platform,
                        "platform_post_key": f"{platform}-post",
                        "title": "同一条作品",
                        "posted_at": "2026-07-29",
                        "source_url": "https://example.com",
                        "collected_at": f"2026-07-29T15:0{play % 10}:00+08:00",
                        "metrics": {
                            "play": play,
                            "likes": likes,
                            "comments": 0,
                            "shares": 0,
                        },
                    },
                    account="sample-account",
                )

            metrics = json.loads((job_dir / "metrics.json").read_text())
            self.assertEqual(metrics["play"], "132")
            self.assertEqual(metrics["likes"], "2")
            self.assertEqual(metrics["source"], "platform_aggregate")
            self.assertEqual(metrics["platform_count"], 2)

    def test_initializes_rows_and_marks_login_required_without_fake_metrics(self):
        with tempfile.TemporaryDirectory() as tmp:
            job_dir = Path(tmp)

            tracking = initialize_tracking_platforms(
                job_dir,
                {
                    "douyin": {"account": "sample-account", "name": "抖音"},
                    "xiaohongshu": {"account": "sample-account", "name": "小红书"},
                },
            )
            tracking = record_collection_error(
                job_dir,
                platform="xiaohongshu",
                account="sample-account",
                message="小红书登录已失效，请重新登录",
            )

            self.assertEqual(
                tracking["platforms"]["xiaohongshu"]["state"], "login_required"
            )
            self.assertNotIn("latest", tracking["platforms"]["xiaohongshu"])
            self.assertEqual(
                tracking["platforms"]["douyin"]["state"], "waiting_sync"
            )

    def test_persists_deep_douyin_metrics_and_builds_speech_diagnosis(self):
        with tempfile.TemporaryDirectory() as tmp:
            job_dir = Path(tmp)
            (job_dir / "speech_verification.json").write_text(
                json.dumps(
                    {
                        "expected_normalized": "最后交付什么作品能核对评论先锋队",
                        "actual_normalized": "最后教父什么作品能和对评论先封对",
                        "status": "manually_approved",
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (job_dir / "digital-human-transcript.json").write_text(
                json.dumps(
                    {
                        "segments": [
                            {
                                "start": 7.56,
                                "end": 9.04,
                                "text": "最后教父什么作品",
                            },
                            {
                                "start": 9.04,
                                "end": 12.96,
                                "text": "能和对",
                            },
                            {
                                "start": 16.64,
                                "end": 21.0,
                                "text": "评论先封对",
                            },
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            result = {
                "platform": "douyin",
                "platform_post_key": "douyin-post",
                "title": "孩子用AI是偷懒？3个问题判断真实学习",
                "posted_at": "2026年07月28日 14:44",
                "source_url": "https://creator.douyin.com/creator-micro/content/manage",
                "collected_at": "2026-07-29T16:00:00+08:00",
                "metrics": {
                    "play": 117,
                    "likes": 2,
                    "comments": 0,
                    "shares": 0,
                },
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
                    "duration_seconds": 21.014,
                    "two_second_bounce_rate": 48.3333,
                    "three_second_completion_rate": None,
                    "five_second_completion_rate": 15.0,
                    "full_completion_rate": 2.6786,
                    "average_watch_seconds": 3.775,
                },
                "account_baseline": {
                    "sample_size": 13,
                    "median_play": 431,
                    "average_two_second_bounce_rate": 43.1798,
                    "average_five_second_completion_rate": 28.2565,
                    "average_watch_seconds": 6.348,
                },
                "account_audience_profile": {
                    "scope": "account_followers",
                    "age": [{"label": "31-40", "value": 41}],
                },
                "post_viewer_profile": None,
            }

            payload = merge_collection_result(
                job_dir, result, account="sample-account"
            )
            record = payload["platforms"]["douyin"]

            self.assertEqual(
                record["retention_metrics"]["full_completion_rate"], 2.6786
            )
            self.assertEqual(
                record["account_audience_profile"]["scope"],
                "account_followers",
            )
            self.assertIsNone(record["post_viewer_profile"])
            self.assertTrue(record["analysis"]["speech_qa"]["hard_failure"])
            self.assertNotIn(
                "retention_metrics", record["snapshots"][-1]
            )
            report = json.loads(
                (job_dir / "platform_metrics_analysis.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(
                report["platforms"]["douyin"]["confidence"], "low"
            )
            public_metrics = json.loads(
                (job_dir / "metrics.json").read_text(encoding="utf-8")
            )
            self.assertNotIn("full_completion_rate", public_metrics)

    def test_partial_deep_refresh_does_not_present_stale_analysis_as_current(self):
        with tempfile.TemporaryDirectory() as tmp:
            job_dir = Path(tmp)
            complete = {
                "platform": "douyin",
                "platform_post_key": "douyin-post",
                "title": "孩子用AI是偷懒？3个问题判断真实学习",
                "posted_at": "2026年07月28日 14:44",
                "source_url": "https://creator.douyin.com/creator-micro/content/manage",
                "collected_at": "2026-07-29T16:00:00+08:00",
                "metrics": {
                    "play": 117,
                    "likes": 2,
                    "comments": 0,
                    "shares": 0,
                },
                "deep_metrics_state": "collected",
                "metric_provenance": {"source": "creator_center"},
                "retention_metrics": {
                    "duration_seconds": 21.014,
                    "two_second_bounce_rate": 48.3333,
                    "five_second_completion_rate": 15.0,
                    "full_completion_rate": 2.6786,
                    "average_watch_seconds": 3.775,
                },
                "account_baseline": {"sample_size": 13},
                "account_audience_profile": {
                    "scope": "account_followers",
                    "age": [{"label": "31-40", "value": 41}],
                },
            }
            merge_collection_result(job_dir, complete, account="sample-account")

            partial = {
                "platform": "douyin",
                "platform_post_key": "douyin-post",
                "title": complete["title"],
                "posted_at": complete["posted_at"],
                "source_url": complete["source_url"],
                "collected_at": "2026-07-29T17:00:00+08:00",
                "metrics": {
                    "play": 118,
                    "likes": 2,
                    "comments": 0,
                    "shares": 0,
                },
                "deep_metrics_state": "partial",
                "deep_metrics_message": "基础数据已同步，深度指标暂不可用",
            }

            payload = merge_collection_result(
                job_dir, partial, account="sample-account"
            )
            record = payload["platforms"]["douyin"]

            self.assertEqual(record["latest"]["play"], 118)
            self.assertEqual(record["deep_metrics_state"], "partial")
            self.assertNotIn("retention_metrics", record)
            self.assertNotIn("account_baseline", record)
            self.assertNotIn("account_audience_profile", record)
            self.assertNotIn("metric_provenance", record)
            self.assertNotIn("analysis", record)
            report = json.loads(
                (job_dir / "platform_metrics_analysis.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertNotIn("douyin", report["platforms"])

    def test_audience_profiles_persist_only_aggregate_whitelisted_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            job_dir = Path(tmp)
            result = {
                "platform": "douyin",
                "platform_post_key": "douyin-post",
                "title": "目标作品",
                "posted_at": "2026年07月29日",
                "source_url": "https://creator.douyin.com",
                "collected_at": "2026-07-29T18:00:00+08:00",
                "metrics": {
                    "play": 10,
                    "likes": 1,
                    "comments": 0,
                    "shares": 0,
                },
                "deep_metrics_state": "partial",
                "retention_metrics": {
                    "duration_seconds": 10,
                    "two_second_bounce_rate": 40,
                },
                "account_audience_profile": {
                    "scope": "account_followers",
                    "age": [
                        {
                            "label": "31-40",
                            "value": 41,
                            "user_id": "must-not-persist",
                        }
                    ],
                    "followers": [
                        {"nickname": "must-not-persist", "user_id": "123"}
                    ],
                },
                "post_viewer_profile": {
                    "scope": "post_viewers",
                    "regions": [{"label": "广东", "value": 20}],
                    "viewer_ids": ["must-not-persist"],
                },
            }

            payload = merge_collection_result(
                job_dir, result, account="sample-account"
            )
            record = payload["platforms"]["douyin"]

            self.assertEqual(
                record["account_audience_profile"],
                {
                    "scope": "account_followers",
                    "age": [{"label": "31-40", "value": 41}],
                },
            )
            self.assertEqual(
                record["post_viewer_profile"],
                {
                    "scope": "post_viewers",
                    "regions": [{"label": "广东", "value": 20}],
                },
            )


if __name__ == "__main__":
    unittest.main()
