import unittest

from app.content_automation import automate_content_package, build_compliance_audit


def sample_package() -> dict:
    return {
        "title": "必爆：孩子学AI只要这三步",
        "hook": "孩子学AI，到底先学工具还是先做作品？",
        "shootable_script": (
            "12-15岁孩子家长，别再只收藏工具。"
            "我会用真实教育经营、课程设计和AI落地过程讲清判断。"
            "先定义任务，再让AI出初稿，最后用作品检查。"
            "评论或私信「关键词」领取家庭AI认知判断清单。"
        ),
        "publish_description": "必爆，孩子学AI先做真实作品。",
        "audience": "12-15岁孩子家长",
        "pain": "收藏了很多AI工具，孩子仍然没有真实作品",
        "result": "完成一个能讲清思路的AI项目",
        "evidence": "真实教育经营、课程设计和AI落地过程",
        "cta": "评论或私信「关键词」领取家庭AI认知判断清单",
        "keywords": ["孩子学AI", "AI作品"],
        "tags": ["本地创作者", "AI教育"],
        "related_terms": ["真实任务"],
        "benchmark_patterns": ["前三秒直接抛冲突", "中段给具体步骤"],
    }


class ContentAutomationTests(unittest.TestCase):
    def test_known_negative_example_cannot_pass_compliance(self) -> None:
        source = sample_package()
        source["title"] = "一键躺赢"

        audit = build_compliance_audit(source, ["不使用夸张误导表达"])

        self.assertEqual(audit["status"], "needs_review")
        self.assertTrue(
            any(
                check["name"] == "公开适宜性负样本" and not check["passed"]
                for check in audit["checks"]
            )
        )

    def test_automation_audits_both_variants_and_attaches_editor_diagnostics(self) -> None:
        source = sample_package()
        source["long_script"] = source["shootable_script"] * 3

        package = automate_content_package(
            source,
            account={"account_name": "示例创作者"},
            guardrails=["不虚构案例和数据"],
        )

        self.assertEqual(package["shootable_script"], package["short_script"])
        self.assertIn("alternate_compliance_audit", package)
        self.assertIn("editor_recommendations", package)
        self.assertFalse(package["script_variants"]["alternate"]["render_default"])

    def test_compliance_audit_rewrites_risky_promises(self) -> None:
        audit = build_compliance_audit(sample_package(), ["不承诺流量结果"])

        self.assertEqual(audit["status"], "revised")
        self.assertNotIn("必爆", audit["final_title"])
        self.assertGreaterEqual(len(audit["revisions"]), 2)

    def test_full_automation_builds_visible_work_products(self) -> None:
        package = automate_content_package(
            sample_package(),
            account={"account_name": "示例创作者"},
            guardrails=["不虚构案例和数据"],
        )

        self.assertEqual(len(package["topic_candidates"]), 5)
        self.assertEqual(len(package["visual_cards"]), 3)
        self.assertEqual(len(package["platform_packages"]), 6)
        self.assertTrue(package["topic_candidates"][0]["recommended"])
        self.assertIn("douyin", package["platform_packages"])
        self.assertEqual(package["automation_summary"]["account"], "示例创作者")
        self.assertGreaterEqual(len(package["hotspot_associations"]), 1)
        self.assertFalse(package["hotspot_associations"][0]["live_verified"])
        self.assertIn("hotspot_terms", package["platform_packages"]["douyin"])

    def test_business_package_does_not_emit_education_copy(self) -> None:
        source = sample_package()
        source.update(
            {
                "content_line": "business",
                "title": "AI剪辑智能体管理账号矩阵",
                "hook": "一个人怎样稳定管理多个内容账号？",
                "shootable_script": "先定输入，再让AI生成初稿，最后由真人复核交付。",
                "publish_description": "用AI剪辑智能体管理账号矩阵。",
                "audience": "教育创业者与实体小老板",
                "pain": "选题、写稿、剪辑和发布分散在多个工具里",
                "result": "得到一套可复核的内容生产闭环",
                "cta": "私信「AI转型」获取流程清单",
                "keywords": ["AI剪辑智能体", "账号矩阵"],
                "tags": ["AI商业IP", "AI智能体"],
                "related_terms": ["内容生产效率"],
                "benchmark_patterns": ["前三秒先给结果", "中段展示真实步骤"],
            }
        )

        package = automate_content_package(
            source,
            account={"account_name": "示例创作者"},
            guardrails=["不虚构案例和数据"],
        )

        generated = str(
            {
                "topics": package["topic_candidates"],
                "cards": package["visual_cards"],
                "platforms": package["platform_packages"],
            }
        )
        self.assertNotIn("家长", generated)
        self.assertNotIn("孩子", generated)
        self.assertIn("账号", generated)


if __name__ == "__main__":
    unittest.main()
