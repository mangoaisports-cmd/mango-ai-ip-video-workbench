from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.viral_avatar import choose_benchmark_text, viral_avatar_profile


class ViralAvatarTests(unittest.TestCase):
    def test_chooses_latest_supported_benchmark(self) -> None:
        workspace = {
            "benchmarks": [
                {"url": "https://v.douyin.com/older/", "created_at": "2026-01-01"},
                {"url": "https://v.douyin.com/latest/", "created_at": "2026-02-01"},
            ]
        }
        with patch("app.viral_avatar.load_state", return_value=workspace):
            selected = choose_benchmark_text()
        self.assertEqual(selected, "https://v.douyin.com/latest/")

    def test_explicit_benchmark_has_priority(self) -> None:
        selected = choose_benchmark_text("参考 https://v.douyin.com/manual/ 做一条")
        self.assertIn("manual", selected)

    def test_profile_requires_ready_digital_human_not_old_source_video(self) -> None:
        workspace = {
            "account": {"account_name": "示例创作者"},
            "benchmarks": [
                {"url": "https://v.douyin.com/latest/", "created_at": "2026-02-01"}
            ],
            "assets": [],
        }
        with (
            patch("app.viral_avatar.load_state", return_value=workspace),
            patch(
                "app.digital_human.load_engine_settings",
                return_value={
                    "digital_human_enabled": True,
                    "digital_human_provider": "heygen",
                    "heygen": {"avatar_id": "avatar-1", "voice_id": "voice-1"},
                },
            ),
            patch(
                "app.digital_human.selected_digital_status",
                return_value={
                    "id": "heygen",
                    "label": "HeyGen Digital Twin",
                    "ready": True,
                    "avatar_id_configured": True,
                    "voice_id_configured": True,
                    "message": "HeyGen 数字人已就绪",
                },
            ),
        ):
            profile = viral_avatar_profile()

        self.assertTrue(profile["ready"])
        self.assertFalse(profile["source_ready"])
        self.assertTrue(profile["digital_human_ready"])
        self.assertEqual(profile["digital_human"]["state"], "ready_to_render")
        self.assertIn("最终人工确认", profile["autonomy"][-1])

    def test_profile_blocks_when_digital_human_engine_is_not_ready(self) -> None:
        workspace = {
            "benchmarks": [
                {"url": "https://v.douyin.com/latest/", "created_at": "2026-02-01"}
            ],
            "assets": [],
        }
        with (
            patch("app.viral_avatar.load_state", return_value=workspace),
            patch(
                "app.digital_human.load_engine_settings",
                return_value={
                    "digital_human_enabled": True,
                    "digital_human_provider": "heygen",
                    "heygen": {"avatar_id": "avatar-1", "voice_id": ""},
                },
            ),
            patch(
                "app.digital_human.selected_digital_status",
                return_value={
                    "id": "heygen",
                    "label": "HeyGen Digital Twin",
                    "ready": False,
                    "avatar_id_configured": True,
                    "voice_id_configured": False,
                    "message": "请填写授权 Voice ID",
                },
            ),
        ):
            profile = viral_avatar_profile()

        self.assertFalse(profile["ready"])
        self.assertEqual(profile["digital_human"]["state"], "setup_required")


if __name__ == "__main__":
    unittest.main()
