import unittest

from PIL import Image, ImageFont

from app.premium_preview import (
    GOLD,
    GREEN,
    HEIGHT,
    SCENES,
    FULL_DURATION,
    FULL_SCENES,
    SUPPORTED_VARIANTS,
    THIRTY_SECOND_SCENES,
    WIDTH,
    _gradient_text,
    atmosphere_boost_percent,
    cinematic_scenes_for_duration,
    scene_at,
    scene_progress,
    spoken_at,
)


class PremiumPreviewTests(unittest.TestCase):
    def test_twelve_second_preview_has_four_semantic_scenes(self) -> None:
        self.assertEqual(len(SCENES), 4)
        self.assertEqual(SCENES[0]["start"], 0.0)
        self.assertEqual(SCENES[-1]["end"], 12.0)
        self.assertEqual([scene["id"] for scene in SCENES], [
            "real_question",
            "ability_chain",
            "release_signal",
            "reframe",
        ])

    def test_scene_boundaries_follow_the_actual_spoken_timeline(self) -> None:
        self.assertEqual(scene_at(0.1)["id"], "real_question")
        self.assertEqual(scene_at(3.2)["id"], "ability_chain")
        self.assertEqual(scene_at(7.0)["id"], "release_signal")
        self.assertEqual(scene_at(10.0)["id"], "reframe")

    def test_scene_progress_is_clamped(self) -> None:
        scene = SCENES[1]
        self.assertEqual(scene_progress(scene, 2.0), 0.0)
        self.assertEqual(scene_progress(scene, 8.0), 1.0)

    def test_frameless_variant_is_available_without_replacing_glass_preview(self) -> None:
        self.assertEqual(SUPPORTED_VARIANTS, ("glass", "frameless", "cinematic"))

    def test_atmosphere_boost_is_explicit_and_bounded_for_output_names(self) -> None:
        self.assertEqual(atmosphere_boost_percent(1.0), 0)
        self.assertEqual(atmosphere_boost_percent(1.15), 15)

    def test_thirty_second_preview_uses_real_extended_timeline(self) -> None:
        self.assertEqual(THIRTY_SECOND_SCENES[0]["start"], 0.0)
        self.assertEqual(THIRTY_SECOND_SCENES[-1]["end"], 30.0)
        self.assertEqual(scene_at(15.0, THIRTY_SECOND_SCENES)["id"], "proximity")
        self.assertEqual(scene_at(22.5, THIRTY_SECOND_SCENES)["id"], "touchpoints")
        self.assertEqual(scene_at(28.0, THIRTY_SECOND_SCENES)["id"], "parent_question")

    def test_dynamic_subtitles_follow_synthetic_touchpoint_timing(self) -> None:
        scene = scene_at(21.0, THIRTY_SECOND_SCENES)
        self.assertEqual(spoken_at(scene, 21.0), "素材先确认授权")
        self.assertEqual(spoken_at(scene, 22.013), "素材先确认授权")
        self.assertEqual(spoken_at(scene, 23.0), "剪辑先匹配表达")
        self.assertEqual(spoken_at(scene, 25.0), "发布仍由人工确认")

    def test_full_preview_extends_to_real_tight_cut_duration(self) -> None:
        self.assertEqual(FULL_SCENES[0]["start"], 0.0)
        self.assertEqual(FULL_SCENES[-1]["end"], FULL_DURATION)
        self.assertEqual(scene_at(31.5, FULL_SCENES)["id"], "mission")
        self.assertEqual(scene_at(41.0, FULL_SCENES)["id"], "learning_change")
        self.assertEqual(scene_at(45.0, FULL_SCENES)["id"], "model_paradox")
        self.assertEqual(scene_at(50.0, FULL_SCENES)["id"], "capability_stack")
        self.assertEqual(scene_at(56.0, FULL_SCENES)["id"], "family_cta")
        self.assertEqual(scene_at(62.0, FULL_SCENES)["id"], "lead_magnet")

    def test_timeline_gaps_hold_the_previous_scene(self) -> None:
        self.assertEqual(scene_at(30.97, FULL_SCENES)["id"], "parent_question")
        self.assertEqual(scene_at(40.05, FULL_SCENES)["id"], "mission")

    def test_scene_set_selection_preserves_short_and_medium_previews(self) -> None:
        self.assertIs(cinematic_scenes_for_duration(12.0), SCENES)
        self.assertIs(cinematic_scenes_for_duration(30.0), THIRTY_SECOND_SCENES)
        self.assertIs(cinematic_scenes_for_duration(FULL_DURATION), FULL_SCENES)

    def test_gradient_reveal_accepts_titles_wider_than_the_canvas(self) -> None:
        layer = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))

        _gradient_text(
            layer,
            "这是一条会超出九比十六画布宽度的超长中文标题" * 4,
            ImageFont.load_default(),
            (54, 734),
            GREEN,
            GOLD,
            255,
            1.0,
        )

        self.assertIsNotNone(layer.getbbox())

    def test_default_storyboard_uses_synthetic_workflow_copy(self) -> None:
        storyboard_text = "\n".join(
            str(value)
            for scene in FULL_SCENES
            for value in scene.values()
            if isinstance(value, str)
        )

        self.assertNotIn("GPT", storyboard_text)
        self.assertNotIn("OpenAI 7月", storyboard_text)
        self.assertNotIn("有娃家庭", storyboard_text)
        self.assertIn("工作流", storyboard_text)


if __name__ == "__main__":
    unittest.main()
