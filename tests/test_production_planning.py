import unittest

from app.production_planning import build_production_plan, build_visual_beat_plan, repetition_score


class ProductionPlanningTests(unittest.TestCase):
    def test_digital_human_plan_uses_digital_subject_language(self) -> None:
        plan = build_production_plan(
            segments=[{"start": 0, "end": 4, "text": "这是数字人按新稿重新口播"}],
            package={
                "production_mode": "digital_human_primary",
                "result": "完成数字人新口播",
            },
            duration=4,
            visual_cards=[],
            rules=[],
        )

        generated = str(plan)
        self.assertIn("数字人主体", generated)
        self.assertIn("数字人口播保留", generated)
        self.assertNotIn("真人底片", generated)
        self.assertNotIn("旧原片", generated)

    def test_plan_splits_long_video_into_thirty_second_batches(self) -> None:
        plan = build_production_plan(
            segments=[
                {"start": 0, "end": 5, "text": "OpenAI发布了一个新模型"},
                {"start": 31, "end": 36, "text": "真正要问的是孩子会不会判断"},
                {"start": 62, "end": 66, "text": "私信我领取判断清单"},
            ],
            package={"pain": "只盯工具", "result": "做出真实作品"},
            duration=66,
            visual_cards=[
                {"start_ratio": 0.2, "end_ratio": 0.3, "title": "判断力比工具更重要"}
            ],
            rules=[{"rule_id": "a", "active": True}],
            batch_seconds=30,
        )

        self.assertEqual(plan["summary"]["batches"], 3)
        self.assertEqual(len(plan["tasks"]), 3)
        self.assertEqual(plan["tasks"][0]["visual_mode"], "证据窗口")
        self.assertTrue(plan["tasks"][0]["human_review_required"])
        self.assertEqual(plan["visual_cards"][0]["title_mode"], "semantic_extension")
        self.assertEqual(plan["visual_beat_plan"]["summary"]["beat_count"], 22)
        self.assertLessEqual(plan["visual_beat_plan"]["summary"]["maximum_interval_seconds"], 3.0)

    def test_extension_title_is_not_a_subtitle_repeater(self) -> None:
        exact = repetition_score("孩子要会判断会表达", "孩子要会判断会表达")
        extension = repetition_score("孩子要会判断会表达", "关键不在工具而在真实作品")

        self.assertEqual(exact, 1)
        self.assertLess(extension, 0.72)

    def test_dense_visual_beats_rotate_effect_types_without_subtitle_repetition(self) -> None:
        plan = build_visual_beat_plan(
            segments=[
                {"start": 0, "end": 4, "text": "家长不要只问模型强不强"},
                {"start": 4, "end": 8, "text": "孩子要学会判断表达并做出作品"},
                {"start": 8, "end": 12, "text": "真实案例和来源都要确认"},
            ],
            package={"evidence": "真实课程设计过程", "result": "完成可检查的AI作品"},
            duration=12,
            interval_seconds=3,
        )

        self.assertEqual(plan["summary"]["beat_count"], 4)
        self.assertGreaterEqual(len({item["type"] for item in plan["beats"]}), 3)
        self.assertEqual(plan["summary"]["title_repeat_failures"], 0)
        self.assertTrue(all(2.4 <= item["duration"] <= 3.4 for item in plan["beats"]))

    def test_business_plan_uses_business_cta_extensions(self) -> None:
        plan = build_production_plan(
            segments=[
                {"start": 0, "end": 4, "text": "流程只留三步"},
                {"start": 4, "end": 8, "text": "私信AI转型获取清单"},
            ],
            package={
                "content_line": "business",
                "pain": "账号越多越容易失控",
                "result": "完成可复核的内容生产闭环",
            },
            duration=8,
            visual_cards=[],
            rules=[],
        )

        generated = str(plan)
        self.assertNotIn("家庭AI", generated)
        self.assertNotIn("孩子", generated)
        self.assertIn("流程", generated)


if __name__ == "__main__":
    unittest.main()
