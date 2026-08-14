import json
import tempfile
import unittest
from pathlib import Path

from app.content_foundation import _prepare_download_profile


class DownloadProfileTests(unittest.TestCase):
    def test_same_profile_keeps_partial_for_resume(self):
        with tempfile.TemporaryDirectory() as temporary:
            staging = Path(temporary)
            partial = staging / "downloaded" / "video.mp4.tmp"
            partial.parent.mkdir(parents=True)
            partial.write_bytes(b"keep")
            (staging / "download_profile.json").write_text(
                json.dumps({"url": "https://v.douyin.com/test/", "video_quality": "540p"}),
                encoding="utf-8",
            )

            reset = _prepare_download_profile(staging, "https://v.douyin.com/test/", "540p")

            self.assertFalse(reset)
            self.assertEqual(partial.read_bytes(), b"keep")

    def test_quality_change_clears_incompatible_partial(self):
        with tempfile.TemporaryDirectory() as temporary:
            staging = Path(temporary)
            partial = staging / "downloaded" / "video.mp4.tmp"
            partial.parent.mkdir(parents=True)
            partial.write_bytes(b"highest-quality-bytes")
            (staging / "config.json").write_text(
                json.dumps({"video_quality": "highest"}), encoding="utf-8"
            )
            (staging / "download_progress.json").write_text("{}", encoding="utf-8")

            reset = _prepare_download_profile(staging, "https://v.douyin.com/test/", "540p")

            self.assertTrue(reset)
            self.assertFalse(partial.exists())
            self.assertFalse((staging / "download_progress.json").exists())


if __name__ == "__main__":
    unittest.main()
