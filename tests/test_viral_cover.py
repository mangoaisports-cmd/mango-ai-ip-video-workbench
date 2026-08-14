import json
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from app.viral_cover import (
    FONT_CANDIDATES,
    _sticker_tags,
    _anchored_crop_box,
    _draw_cover,
    expression_passes,
    select_viral_cover,
    suggest_cover_hooks,
)


class ViralCoverTests(unittest.TestCase):
    def test_default_font_candidates_do_not_depend_on_a_specific_user_home(self) -> None:
        candidates = [str(candidate) for candidate in FONT_CANDIDATES]

        self.assertFalse(
            any(("/" + "Users/") in candidate for candidate in candidates)
        )
        self.assertFalse(any("童天真" in candidate for candidate in candidates))

    def test_codex_parent_cover_names_a_real_result_without_anxiety_copy(self) -> None:
        hooks = suggest_cover_hooks(
            "我用Codex跑通真实工作流",
            "家长先看孩子怎样完成AI作品",
        )
        combined = "".join(hooks)

        self.assertIn("家长", combined)
        self.assertIn("Codex", combined)
        self.assertIn("工作流", combined)
        self.assertFalse(any(word in combined for word in ("淘汰", "落后", "完蛋")))

    def test_known_unsuitable_phrase_is_not_returned_as_cover_hook(self) -> None:
        hooks = suggest_cover_hooks("一键重启人生", "孩子使用AI")

        self.assertNotIn("一键重启人生", "".join(hooks))

    def test_parent_ai_cover_tags_do_not_claim_human_source(self) -> None:
        tags = _sticker_tags("家长别信AI自动提分", "先做认知判断")

        self.assertIn("判断比工具重要", tags)
        self.assertNotIn("真人原片生成", tags)

    def test_expression_gate_requires_lively_face_gaze_and_hand(self) -> None:
        good = {
            "confidence": 1,
            "mouthOpenRatio": 0.08,
            "leftEyeOpenRatio": 0.27,
            "rightEyeOpenRatio": 0.26,
            "roll": 0,
            "yaw": 0,
            "gazeScore": 0.82,
            "handDetected": True,
        }
        self.assertTrue(expression_passes(good))
        self.assertFalse(expression_passes({**good, "mouthOpenRatio": 0.01}))
        self.assertFalse(expression_passes({**good, "mouthOpenRatio": 0.33}))
        self.assertFalse(expression_passes({**good, "leftEyeOpenRatio": 0.08}))
        self.assertFalse(expression_passes({**good, "gazeScore": 0.2}))
        self.assertFalse(expression_passes({**good, "handDetected": False}))
        self.assertTrue(expression_passes({**good, "handDetected": False}, require_hand=False))

    def test_eye_line_crop_targets_37_point_5_percent(self) -> None:
        image = Image.new("RGB", (1080, 1920), "black")
        box = _anchored_crop_box(
            image,
            {"face_center_x": 0.55, "eye_line_y": 0.35},
            (1080, 1440),
        )
        eye_y = 0.35 * image.height
        mapped = (eye_y - box[1]) / (box[3] - box[1])
        self.assertAlmostEqual(mapped, 0.375, places=3)

    def test_sticker_cover_renders_expected_portrait_size(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "cover.jpg"
            base = Image.new("RGBA", (1080, 1440), (28, 30, 36, 255))
            _draw_cover(
                base,
                output,
                "别熬夜做封面｜AI一键生成",
                "AI封面工作流",
                {
                    "accent": (255, 104, 47),
                    "accent_2": (255, 210, 92),
                    "tag": "效率工具",
                },
                1,
            )
            with Image.open(output) as rendered:
                self.assertEqual(rendered.size, (1080, 1440))

    def test_parent_ai_topic_gets_current_video_cover_hooks(self) -> None:
        hooks = suggest_cover_hooks(
            "别只问模型强不强，先看孩子会不会判断和表达",
            "孩子在AI面前会不会把想法做出来",
        )
        self.assertEqual(hooks[0], "模型越强｜孩子越要会判断")
        self.assertIn("追新模型", hooks[1])
        self.assertIn("真正要练什么", hooks[2])

    def test_cover_selection_updates_publish_cover_and_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            job_dir = Path(temp)
            Image.new("RGB", (90, 160), "orange").save(job_dir / "cover-01.jpg")
            Image.new("RGB", (90, 160), "green").save(job_dir / "cover-02.jpg")
            manifest = {
                "selected_filename": "cover-01.jpg",
                "variants": [
                    {"filename": "cover-01.jpg", "selected": True},
                    {"filename": "cover-02.jpg", "selected": False},
                ],
            }
            (job_dir / "cover_manifest.json").write_text(
                json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
            )

            updated = select_viral_cover(job_dir, "cover-02.jpg")

            self.assertEqual(updated["selected_filename"], "cover-02.jpg")
            self.assertTrue((job_dir / "cover.jpg").is_file())
            self.assertFalse(updated["variants"][0]["selected"])
            self.assertTrue(updated["variants"][1]["selected"])

    def test_cover_selection_rejects_unknown_filename(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            job_dir = Path(temp)
            (job_dir / "cover_manifest.json").write_text(
                json.dumps({"variants": [{"filename": "cover-01.jpg"}]}),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "封面候选不存在"):
                select_viral_cover(job_dir, "other.jpg")


if __name__ == "__main__":
    unittest.main()
