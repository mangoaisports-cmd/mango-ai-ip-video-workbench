import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.ip_video_agent import (
    _write_srt,
    editing_hard_rules,
    estimate_segments,
    metadata_to_segments,
    prepare_ip_video_plan,
    public_capabilities,
    split_script,
    voice_rate_percent,
)


class IPVideoAgentTests(unittest.TestCase):
    def test_hyperframes_remains_default_and_publish_is_manual(self):
        with patch(
            "app.ip_video_agent.collect_runtime_doctor",
            return_value={"hyperframes": {"status": "optional_unavailable"}},
        ):
            capabilities = public_capabilities()

        self.assertFalse(capabilities["hyperframes_active"])
        self.assertEqual(capabilities["default_renderer"], "HyperFrames")
        self.assertEqual(capabilities["hyperframes"]["status"], "optional_unavailable")
        self.assertFalse(capabilities["safety"]["auto_publish"])
        self.assertTrue(capabilities["safety"]["strategy_confirmation_required"])

    def test_video_use_rules_are_present(self):
        rules = editing_hard_rules()

        self.assertEqual(len(rules), 12)
        self.assertIn("人工确认策略", rules[10]["rule"])
        self.assertIn("edit目录", rules[11]["rule"])

    def test_voice_rate_is_clamped_for_edge_tts(self):
        self.assertEqual(voice_rate_percent(1.2), "+20%")
        self.assertEqual(voice_rate_percent(0.1), "-40%")
        self.assertEqual(voice_rate_percent(2.0), "+50%")

    def test_script_split_preserves_chinese_sentence_boundaries(self):
        self.assertEqual(split_script("第一句。第二句！\n第三句？"), ["第一句。", "第二句！", "第三句？"])
        segments = estimate_segments("第一句。第二句！")
        self.assertEqual(len(segments), 2)
        self.assertEqual(segments[0]["start"], 0.0)
        self.assertGreater(segments[1]["end"], segments[0]["end"])

    def test_edge_metadata_becomes_output_timeline(self):
        lines = [
            json.dumps(
                {
                    "type": "SentenceBoundary",
                    "offset": 1_000_000,
                    "duration": 15_000_000,
                    "text": "第一句。",
                }
            ),
            json.dumps(
                {
                    "type": "SentenceBoundary",
                    "offset": 17_000_000,
                    "duration": 18_000_000,
                    "text": "第二句。",
                }
            ),
        ]

        segments = metadata_to_segments(lines, audio_duration=3.7, fallback_text="备用")

        self.assertEqual(segments[0]["start"], 0.0)
        self.assertEqual(segments[-1]["end"], 3.7)
        self.assertEqual([item["text"] for item in segments], ["第一句。", "第二句。"])

    def test_plan_is_persisted_before_execution(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            asset_path = root / "authorized.mp4"
            asset_path.write_bytes(b"video")
            job_dir = root / "ipagent-1234567890"
            asset = {
                "asset_id": "asset-1",
                "title": "本人授权素材",
                "path": str(asset_path),
                "source_url": None,
                "source_type": "upload",
                "rights_confirmed": True,
            }
            with (
                patch("app.ip_video_agent._authorized_assets", return_value=[asset]),
                patch("app.ip_video_agent.create_job_dir", return_value=job_dir),
            ):
                plan = prepare_ip_video_plan(
                    {
                        "title": "测试标题",
                        "hook": "先看结果",
                        "script": "第一句。第二句。",
                        "content_line": "education",
                        "source_asset_ids": ["asset-1"],
                    }
                )

            self.assertEqual(plan["state"], "awaiting_strategy")
            self.assertFalse(plan["approvals"]["strategy"])
            self.assertTrue((job_dir / "ip_video_plan.json").is_file())
            self.assertTrue((job_dir / "edl.json").is_file())
            self.assertTrue((job_dir / "edit/takes_packed.md").is_file())
            self.assertIn("人工确认", (job_dir / "project.md").read_text(encoding="utf-8"))

    def test_srt_writer_removes_edge_boundary_overlap(self):
        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary) / "captions.srt"
            _write_srt(
                destination,
                [
                    {"start": 0.0, "end": 5.175, "text": "第一句"},
                    {"start": 5.125, "end": 9.875, "text": "第二句"},
                ],
            )

            content = destination.read_text(encoding="utf-8")

        self.assertIn("00:00:00,000 --> 00:00:05,125", content)
        self.assertIn("00:00:05,125 --> 00:00:09,875", content)


if __name__ == "__main__":
    unittest.main()
