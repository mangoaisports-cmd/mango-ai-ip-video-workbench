from __future__ import annotations

import unittest
from unittest.mock import patch

from app.transcript_normalization import normalize_chinese
from app.transcribe_worker import whisper_installation_status


class TranscribeWorkerTests(unittest.TestCase):
    def test_missing_whisper_is_reported_as_optional_setup(self) -> None:
        with patch("app.transcribe_worker.importlib.util.find_spec", return_value=None):
            status = whisper_installation_status()

        self.assertEqual(status["status"], "optional_unavailable")
        self.assertIn("Whisper", status["message"])

    def test_normalizes_common_whisper_traditional_chinese(self) -> None:
        actual = normalize_chinese("專注創業 賣課 自動 系統 團隊實測 課程設計 推薦")

        self.assertEqual(actual, "专注创业 卖课 自动 系统 团队实测 课程设计 推荐")


if __name__ == "__main__":
    unittest.main()
