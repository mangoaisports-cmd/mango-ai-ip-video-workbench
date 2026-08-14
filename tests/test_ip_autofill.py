import tempfile
import unittest
from pathlib import Path

from app.ip_autofill import build_ip_autofill
from app.pipeline import load_brand_profile


class IPAutofillTests(unittest.TestCase):
    def test_business_hint_fills_full_non_publishing_package(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.mp4"
            source.write_bytes(b"authorized")
            workspace = {
                "account": {
                    "account_name": "示例创作者",
                    "positioning": "教育创业者的AI实战",
                    "audience": "教育创业者与实体小老板",
                    "proof": "真实教育经营、课程设计和AI落地过程",
                    "content_pillars": "AI智能体、短视频工作流、教育创业",
                    "cta": "私信「AI转型」获取流程清单",
                },
                "analysis": {
                    "reusable_patterns": [
                        "前三秒先给结果",
                        "中段展示真实步骤",
                        "人群入口：先点名12-15岁孩子家长",
                        "转化动作：私信领取家庭AI认知判断清单",
                    ]
                },
                "benchmarks": [
                    {
                        "title": "一个IP智能体管理多个账号",
                        "hook": "一个人如何管理N个账号",
                        "url": "https://v.douyin.com/test/",
                        "notes": "只学习结构",
                    }
                ],
                "assets": [
                    {
                        "asset_id": "owned-video",
                        "title": "本人授权口播",
                        "kind": "video",
                        "path": str(source),
                        "rights_confirmed": True,
                        "analysis_only": False,
                    }
                ],
            }
            platform_state = {
                "accounts": {
                    "douyin": {
                        "platform": "douyin",
                        "name": "抖音",
                        "enabled": True,
                        "valid": True,
                        "cookie_present": True,
                        "stale": False,
                    }
                }
            }
            result = build_ip_autofill(
                {
                    "direction_hint": "AI剪辑智能体如何让一个人管理账号矩阵",
                    "duration": 45,
                },
                workspace=workspace,
                profile=load_brand_profile(),
                platform_state=platform_state,
            )

        self.assertEqual(result["direction"]["content_line"], "business")
        self.assertEqual(result["direction"]["audience"], "教育创业者与实体小老板")
        self.assertNotIn("家长AI认知", result["direction"]["content_pillars"])
        self.assertIn("账号矩阵", result["selected_script"]["title"])
        self.assertIn("AI转型", result["selected_script"]["body"])
        self.assertNotIn("家庭AI认知", result["selected_script"]["body"])
        self.assertNotIn("先做到得到", result["selected_script"]["body"])
        self.assertLess(len(result["selected_script"]["body"]), 240)
        self.assertEqual(len(result["script_variants"]), 3)
        self.assertEqual(result["production"]["default_renderer"], "HyperFrames")
        self.assertEqual(result["production"]["source_asset_ids"], ["owned-video"])
        self.assertIn("douyin", result["distribution"]["platform_packages"])
        self.assertFalse(result["distribution"]["auto_publish"])
        self.assertTrue(result["readiness"]["can_render"])
        self.assertEqual(result["state"], "ready_for_plan")
        business_package = str(result["content_package"])
        self.assertNotIn("家庭AI认知", business_package)
        self.assertNotIn("孩子家长", business_package)

    def test_missing_authorized_source_remains_visible_blocker(self):
        workspace = {
            "account": {
                "positioning": "AI实战",
                "audience": "教育创业者",
                "proof": "真实课程设计与AI落地过程",
                "content_pillars": "AI智能体、内容生产、教育创业",
                "cta": "私信领取清单",
            },
            "analysis": {},
            "benchmarks": [],
            "assets": [],
        }
        result = build_ip_autofill(
            {"direction_hint": "IP智能体"},
            workspace=workspace,
            profile=load_brand_profile(),
            platform_state={"accounts": {}},
        )

        self.assertFalse(result["readiness"]["can_render"])
        self.assertTrue(
            any("授权" in blocker for blocker in result["readiness"]["blockers"])
        )
        self.assertEqual(result["state"], "needs_input")


if __name__ == "__main__":
    unittest.main()
