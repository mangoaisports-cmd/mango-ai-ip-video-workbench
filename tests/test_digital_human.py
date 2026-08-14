from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.digital_human import (
    build_digital_human_plan,
    digital_human_preflight,
    persist_digital_human_plan,
    verify_spoken_script,
)


class DigitalHumanTests(unittest.TestCase):
    def test_primary_preflight_requires_enabled_heygen_avatar_and_voice(self) -> None:
        settings = {
            "digital_human_enabled": False,
            "digital_human_provider": "heygen",
            "heygen": {"avatar_id": "avatar-1", "voice_id": "voice-1"},
        }
        with patch(
            "app.digital_human.selected_digital_status",
            return_value={"ready": True, "label": "HeyGen Digital Twin"},
        ):
            disabled = digital_human_preflight(settings)
            missing_voice = digital_human_preflight(
                {
                    **settings,
                    "digital_human_enabled": True,
                    "heygen": {"avatar_id": "avatar-1", "voice_id": ""},
                }
            )
            ready = digital_human_preflight(
                {**settings, "digital_human_enabled": True}
            )

        self.assertFalse(disabled["ready"])
        self.assertIn("开启", disabled["message"])
        self.assertFalse(missing_voice["ready"])
        self.assertIn("Voice ID", missing_voice["message"])
        self.assertTrue(ready["ready"])
        self.assertTrue(ready["voice_id_configured"])

    def test_spoken_script_verification_accepts_punctuation_not_old_copy(self) -> None:
        expected = "别再只收藏AI工具。真正重要的是把它放进真实工作流。"

        matched = verify_spoken_script(
            expected,
            "别再只收藏 AI 工具，真正重要的是，把它放进真实工作流！",
        )
        old_copy = verify_spoken_script(
            expected,
            "大家好，今天我们聊一聊孩子应该怎样学习人工智能。",
        )

        self.assertTrue(matched["passed"])
        self.assertGreaterEqual(matched["similarity"], 0.9)
        self.assertFalse(old_copy["passed"])
        self.assertIn("不一致", old_copy["message"])

    def engine_patches(self, *, ready: bool):
        settings = {
            "digital_human_enabled": True,
            "digital_human_provider": "heygen",
            "heygen": {"avatar_id": "avatar-1", "voice_id": "voice-1"},
        }
        status = {
            "id": "heygen",
            "label": "HeyGen Digital Twin",
            "ready": ready,
            "voice_id_configured": ready,
            "message": "HeyGen 数字人已就绪" if ready else "请在工作台连接 HeyGen API",
        }
        return (
            patch("app.digital_human.load_engine_settings", return_value=settings),
            patch("app.digital_human.selected_digital_status", return_value=status),
        )

    def workspace(self, root: Path) -> dict:
        first = root / "ordinary.mp4"
        preferred = root / "avatar.mp4"
        first.write_bytes(b"video")
        preferred.write_bytes(b"video")
        return {
            "account": {
                "account_name": "示例创作者",
                "positioning": "教育创业者的AI实战",
                "audience": "12-15岁孩子家长与教育创业者",
            },
            "assets": [
                {
                    "asset_id": "ordinary",
                    "title": "普通原片",
                    "kind": "video",
                    "rights_confirmed": True,
                    "path": str(first),
                    "tags": [],
                },
                {
                    "asset_id": "avatar",
                    "title": "本人正面数字人口播",
                    "kind": "video",
                    "rights_confirmed": True,
                    "path": str(preferred),
                    "tags": ["数字人", "本人"],
                },
            ],
        }

    def test_matches_authorized_appearance_and_keeps_honest_offline_state(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            workspace = self.workspace(Path(temp))
            settings_patch, status_patch = self.engine_patches(ready=False)
            with settings_patch, status_patch:
                plan = build_digital_human_plan(
                    workspace, preferred_asset_id="avatar", script="这是审查后的口播稿"
                )

        self.assertEqual(plan["state"], "setup_required")
        self.assertEqual(plan["appearance"]["asset_id"], "avatar")
        self.assertEqual(plan["voice"]["mode"], "provider_voice_pending")
        self.assertTrue(plan["script"]["matched"])
        self.assertEqual(plan["output"]["publish_default"], "数字人主版")

    def test_ready_when_both_compatible_services_are_online(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            workspace = self.workspace(Path(temp))
            settings_patch, status_patch = self.engine_patches(ready=True)
            with settings_patch, status_patch:
                plan = build_digital_human_plan(workspace, script="完整口播稿")

        self.assertEqual(plan["state"], "ready_to_render")
        self.assertEqual(plan["voice"]["mode"], "voice_clone")
        self.assertTrue(plan["services"]["ready"])

    def test_persists_plan_for_render_adapter(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            destination = root / "job" / "digital_human_plan.json"
            settings_patch, status_patch = self.engine_patches(ready=False)
            with settings_patch, status_patch:
                plan = persist_digital_human_plan(
                    destination, self.workspace(root), script="完整口播稿"
                )

            restored = json.loads(destination.read_text(encoding="utf-8"))

        self.assertEqual(restored["name"], plan["name"])
        self.assertTrue(restored["appearance"]["matched"])


if __name__ == "__main__":
    unittest.main()
