import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.pipeline import (
    FFMPEG,
    JobSpec,
    Segment,
    PipelineError,
    active_visual_beat,
    active_visual_card,
    benchmark_edit_sequence,
    bgm_filter,
    cuts_from_silences,
    keep_segments,
    map_segments,
    map_segments_ordered,
    map_time,
    publish_pack,
    subtract_cuts_ordered,
    transcribe,
    write_markdown_pack,
    wrap_caption,
)


class TimelineTests(unittest.TestCase):
    def test_brand_profile_falls_back_to_a_generic_example_not_a_legacy_source_file(self):
        import app.pipeline as pipeline

        self.assertFalse(hasattr(pipeline, "LEGACY_CONFIG_PATH"))
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            example = root / "brand_profile.json"
            example.write_text(
                json.dumps(
                    {
                        "brand": "本地创作者",
                        "education": {"tags": []},
                        "business": {"tags": []},
                        "guardrails": [],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            with (
                patch("app.pipeline.CONFIG_PATH", root / "missing.json"),
                patch("app.pipeline.EXAMPLE_CONFIG_PATH", example),
            ):
                profile = pipeline.load_brand_profile()

        self.assertEqual(profile["brand"], "本地创作者")

    def test_transcribe_stops_before_worker_when_ffmpeg_is_not_configured(self):
        with (
            tempfile.TemporaryDirectory() as temp,
            patch("app.pipeline.FFMPEG", ""),
            patch("app.pipeline.choose_whisper_python") as choose_python,
        ):
            source = Path(temp) / "audio.wav"
            source.write_bytes(b"audio")
            with self.assertRaisesRegex(PipelineError, "FFmpeg"):
                transcribe(source, Path(temp) / "transcript.json")

        choose_python.assert_not_called()

    def test_business_publish_pack_tracks_business_leads(self):
        pack = publish_pack(
            JobSpec(title="AI剪辑智能体", hook="一个人管理多个账号", content_line="business"),
            35.0,
        )

        metrics = str(pack["data_to_collect_after_24h"])
        self.assertIn("有效商业线索", metrics)
        self.assertNotIn("有效家长线索", metrics)

    def test_markdown_publish_pack_shows_profile_snapshot_identity(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "publish_pack.md"
            write_markdown_pack(
                path,
                {
                    "content_line": "education",
                    "objective": "认知",
                    "duration_seconds": 2.0,
                    "title": "标题",
                    "description": "描述",
                    "tags": ["AI"],
                    "publish_gate": ["人工确认"],
                    "data_to_collect_after_24h": ["播放"],
                    "profile_snapshot": {
                        "profile_snapshot_id": "snapshot-fixture",
                        "profile_snapshot_sha256": "sha256:fixture",
                    },
                },
            )

            text = path.read_text(encoding="utf-8")

        self.assertIn("snapshot-fixture", text)
        self.assertIn("sha256:fixture", text)

    def test_transcribe_explicitly_adds_homebrew_ffmpeg_to_worker_path(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "audio.wav"
            source.write_bytes(b"audio")
            destination = root / "transcript.json"
            captured = {}

            def fake_run(command, **kwargs):
                captured.update(kwargs)
                destination.write_text(
                    json.dumps({"segments": [{"start": 0, "end": 1, "text": "测试"}]}),
                    encoding="utf-8",
                )
                return subprocess.CompletedProcess(command, 0, "", "")

            with (
                patch("app.pipeline.choose_whisper_python", return_value=Path("/usr/bin/python3")),
                patch("app.pipeline.subprocess.run", side_effect=fake_run),
            ):
                segments = transcribe(source, destination)

        self.assertIn(str(Path(FFMPEG).resolve().parent), captured["env"]["PATH"].split(":"))
        self.assertEqual(captured["env"]["MANGO_FFMPEG"], FFMPEG)
        self.assertEqual(segments[0].text, "测试")

    def test_cuts_keep_breathing_room(self):
        cuts = cuts_from_silences([(1.0, 2.0), (4.0, 4.5)], duration=6.0, breath=0.1)
        self.assertEqual(cuts, [(1.1, 1.9), (4.1, 4.4)])

    def test_keep_segments_are_complement(self):
        keeps = keep_segments([(1.0, 2.0), (3.0, 4.0)], 5.0)
        self.assertEqual(keeps, [(0.0, 1.0), (2.0, 3.0), (4.0, 5.0)])

    def test_time_mapping(self):
        keeps = [(0.0, 2.0), (3.0, 5.0)]
        self.assertAlmostEqual(map_time(4.0, keeps), 3.0)
        mapped = map_segments([Segment(3.2, 4.2, "测试")], keeps)
        self.assertAlmostEqual(mapped[0].start, 2.2)
        self.assertAlmostEqual(mapped[0].end, 3.2)

    def test_caption_wraps_long_chinese(self):
        self.assertIn("\n", wrap_caption("这是一句需要自动换行的中文口播字幕", limit=8))

    def test_caption_does_not_split_ai(self):
        wrapped = wrap_caption("工厂老板都在用AI孩子还要等吗", limit=8)
        self.assertNotIn("A\nI", wrapped)

    def test_bgm_filter_prioritizes_voice(self):
        audio_filter = bgm_filter(0.08, True)
        self.assertIn("sidechaincompress", audio_filter)
        self.assertIn("asplit=2", audio_filter)
        self.assertIn("volume=0.080", audio_filter)

    def test_bgm_volume_is_clamped(self):
        audio_filter = bgm_filter(2, False)
        self.assertIn("volume=0.350", audio_filter)

    def test_visual_cards_resolve_normalized_timing(self):
        cards = [
            {"start_ratio": 0.25, "end_ratio": 0.5, "title": "关键信息"}
        ]

        active = active_visual_card(cards, t=20, duration=60)

        self.assertIsNotNone(active)
        card, start, end = active
        self.assertEqual(card["title"], "关键信息")
        self.assertEqual((start, end), (15, 30))
        self.assertIsNone(active_visual_card(cards, t=31, duration=60))

    def test_visual_beats_use_absolute_dense_timing(self):
        beats = [
            {"start": 3.0, "end": 6.0, "title": "模型变强不等于能力变强"},
            {"start": 6.0, "end": 9.0, "title": "进入真实任务"},
        ]

        active = active_visual_beat(beats, t=4.2)

        self.assertIsNotNone(active)
        beat, start, end = active
        self.assertEqual(beat["title"], "模型变强不等于能力变强")
        self.assertEqual((start, end), (3.0, 6.0))
        self.assertIsNone(active_visual_beat(beats, t=9.1))

    def test_benchmark_edit_moves_truthful_question_before_intro(self):
        segments = [
            Segment(0, 2, "我刚上完班下来"),
            Segment(2, 6, "现在接下来我们马上进入AI这里"),
            Segment(6, 10, "我建议所有家长让孩子接触AI"),
            Segment(42, 50, "未来老板要找的是会用AI的人才还是不会用AI的人才"),
        ]

        sequence, decision = benchmark_edit_sequence(segments, 50)

        self.assertEqual(sequence, [(42, 50), (6, 42)])
        self.assertEqual(decision["mode"], "spoken_cold_open")
        self.assertEqual(decision["removed_intro_seconds"], 6)

    def test_ordered_mapping_reflects_cold_open_timeline(self):
        keeps = subtract_cuts_ordered([(42, 50), (6, 42)], [(44, 45)])
        mapped = map_segments_ordered(
            [
                Segment(6, 10, "正文"),
                Segment(42, 50, "冷开场"),
            ],
            keeps,
        )

        self.assertEqual([item.text for item in mapped], ["冷开场", "正文"])
        self.assertAlmostEqual(mapped[1].start, 7)


if __name__ == "__main__":
    unittest.main()
