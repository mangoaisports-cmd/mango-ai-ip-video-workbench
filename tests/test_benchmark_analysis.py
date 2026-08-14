import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from app.benchmark_analysis import analyze_benchmark_video


class BenchmarkAnalysisTests(unittest.TestCase):
    def test_builds_full_transcript_and_2_5_second_timeline_then_cleans_frames(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            video = root / "benchmark.mp4"
            video.write_bytes(b"temporary-test-video")
            work_dir = root / "job"
            work_dir.mkdir()

            def fake_extract(_video, destination, _interval):
                destination.mkdir(parents=True, exist_ok=True)
                paths = []
                for index, color in enumerate(((24, 30, 42), (220, 80, 46)), start=1):
                    path = destination / f"frame-{index:04d}.jpg"
                    Image.new("RGB", (432, 768), color).save(path)
                    paths.append(path)
                return paths

            segments = [
                {"start": 0.0, "end": 2.2, "text": "为什么爆款开头要先给结果？"},
                {"start": 2.2, "end": 5.0, "text": "第一步先说清楚观众能得到什么。"},
            ]
            with (
                patch("app.benchmark_analysis.probe_media", return_value={}),
                patch("app.benchmark_analysis.media_duration", return_value=5.0),
                patch("app.benchmark_analysis._extract_frames", side_effect=fake_extract),
                patch("app.benchmark_analysis._ollama_models", return_value=[]),
            ):
                result = analyze_benchmark_video(video, segments, work_dir)

            self.assertEqual(result["interval_seconds"], 2.5)
            self.assertEqual(result["frame_count"], 2)
            self.assertIn("为什么爆款开头", result["transcript"]["text"])
            self.assertEqual(result["timeline"][0]["content_role"], "前三秒钩子")
            self.assertFalse(result["cache_policy"]["persist_video"])
            self.assertFalse((work_dir / "benchmark-visual-scratch").exists())


if __name__ == "__main__":
    unittest.main()
