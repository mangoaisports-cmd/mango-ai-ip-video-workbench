import tempfile
import unittest
from pathlib import Path

import app.link_import_jobs as jobs


SHARE_TEXT = "测试视频 https://v.douyin.com/QRI0yhLDfeg/ 复制此链接"


class LinkImportJobTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.original_dir = jobs.IMPORT_JOBS_DIR
        jobs.IMPORT_JOBS_DIR = Path(self.temp.name) / "import_jobs"
        jobs.ACTIVE_JOBS.clear()

    def tearDown(self):
        jobs.ACTIVE_JOBS.clear()
        jobs.IMPORT_JOBS_DIR = self.original_dir
        self.temp.cleanup()

    def test_submit_creates_persistent_background_job(self):
        job, should_start = jobs.prepare_import_job(SHARE_TEXT, rights_confirmed=False)

        self.assertTrue(should_start)
        self.assertEqual(job["state"], "queued")
        self.assertTrue(jobs.job_status_path(job["job_id"]).exists())
        self.assertFalse(job["rights_confirmed"])
        self.assertEqual(job["video_quality"], "540p")

    def test_temporary_benchmark_job_uses_low_resolution_without_material_dedupe(self):
        persistent, _ = jobs.prepare_import_job(SHARE_TEXT, rights_confirmed=False)
        temporary, should_start = jobs.prepare_import_job(
            SHARE_TEXT, rights_confirmed=False, temporary=True
        )

        self.assertTrue(should_start)
        self.assertNotEqual(temporary["job_id"], persistent["job_id"])
        self.assertTrue(temporary["temporary"])
        self.assertEqual(temporary["video_quality"], "360p")
        self.assertIn("进入素材库", temporary["message"])

    def test_failed_job_is_reused_for_resume(self):
        job, _ = jobs.prepare_import_job(SHARE_TEXT)
        partial = jobs.job_dir(job["job_id"]) / "staging" / "downloaded" / "video.mp4.tmp"
        partial.parent.mkdir(parents=True)
        partial.write_bytes(b"partial")
        jobs.update_import_job(job["job_id"], state="failed", stage="paused", can_retry=True)

        resumed, should_start = jobs.prepare_import_job(SHARE_TEXT)

        self.assertTrue(should_start)
        self.assertEqual(resumed["job_id"], job["job_id"])
        self.assertEqual(resumed["stage"], "resuming")
        self.assertEqual(partial.read_bytes(), b"partial")

    def test_runner_persists_progress_and_success(self):
        job, _ = jobs.prepare_import_job(SHARE_TEXT)

        def fake_importer(text, **kwargs):
            kwargs["progress_callback"](
                {"downloaded_bytes": 5, "total_bytes": 10, "percent": 50}
            )
            return {
                "asset_id": kwargs["asset_id"],
                "title": "测试素材",
                "size": 10,
                "message": "已导入，仅用于对标分析",
            }

        jobs.run_import_job(job["job_id"], importer=fake_importer)
        result = jobs.load_import_job(job["job_id"])

        self.assertEqual(result["state"], "succeeded")
        self.assertEqual(result["percent"], 100)
        self.assertEqual(result["asset"]["title"], "测试素材")
        self.assertEqual(result["video_quality"], "540p")

    def test_runner_turns_timeout_into_retryable_message(self):
        job, _ = jobs.prepare_import_job(SHARE_TEXT)

        def failing_importer(text, **kwargs):
            partial = kwargs["staging"] / "downloaded" / "video.mp4.tmp"
            partial.parent.mkdir(parents=True)
            partial.write_bytes(b"keep-me")
            kwargs["progress_callback"](
                {"downloaded_bytes": 7, "total_bytes": None, "percent": None}
            )
            raise RuntimeError("download timeout")

        jobs.run_import_job(job["job_id"], importer=failing_importer)
        result = jobs.load_import_job(job["job_id"])

        self.assertEqual(result["state"], "failed")
        self.assertTrue(result["can_retry"])
        self.assertIn("进度已经保留", result["message"])
        partial = jobs.job_dir(job["job_id"]) / "staging" / "downloaded" / "video.mp4.tmp"
        self.assertEqual(partial.read_bytes(), b"keep-me")

    def test_temporary_runner_uses_analysis_language_and_flag(self):
        job, _ = jobs.prepare_import_job(SHARE_TEXT, temporary=True)
        captured = {}

        def fake_importer(text, **kwargs):
            captured.update(kwargs)
            kwargs["progress_callback"](
                {"downloaded_bytes": 5, "total_bytes": 10, "percent": 50}
            )
            return {
                "asset_id": kwargs["asset_id"],
                "title": "临时对标缓存",
                "path": str(kwargs["staging"].parent / "benchmark-analysis-cache.mp4"),
                "size": 10,
                "temporary": True,
                "message": "已提取临时分析缓存，不进入素材库",
            }

        jobs.run_import_job(job["job_id"], importer=fake_importer)
        result = jobs.load_import_job(job["job_id"])

        self.assertTrue(captured["temporary"])
        self.assertEqual(captured["video_quality"], "360p")
        self.assertIn("不进入素材库", result["message"])


if __name__ == "__main__":
    unittest.main()
