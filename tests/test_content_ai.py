from __future__ import annotations

import unittest
from unittest.mock import patch

from app.content_ai import generate_content_package


class ContentAITests(unittest.TestCase):
    def test_energy_debunk_maps_to_family_ai_judgment_without_fake_results(self) -> None:
        with patch("app.content_ai._ollama_model", return_value=None):
            package = generate_content_package(
                account={
                    "audience": "带孩子一起学AI的家庭",
                    "proof": "真实教育经营、课程设计和AI落地过程",
                    "cta": "旧CTA",
                    "desired_action": "评论或私信「先锋队」",
                },
                benchmark={"title": "5个问题就消耗一瓶水？AI能耗没这么夸张"},
                benchmark_text="每问AI五个问题就消耗一瓶水，真的有这么夸张吗？",
                source_text="",
                source_hook="",
                brand_tags=["本地创作者"],
                production_mode="digital_human_primary",
            )

        self.assertIn("3个问题判断", package["short_script"])
        self.assertIn("解决什么", package["short_script"])
        self.assertIn("能核对", package["short_script"])
        self.assertNotIn("成绩提升", package["short_script"])
        self.assertNotRegex(package["short_script"], r"\d+%")
        self.assertIn("评论或私信「先锋队」", package["short_script"])

    def test_model_education_outcome_claims_fall_back_when_not_evidenced(self) -> None:
        fake = {
            "message": {
                "content": (
                    '{"title":"AI让孩子学习更快","hook":"孩子使用AI真的会偷懒吗？",'
                    '"short_script":"真实数据显示，AI让成绩提升30%，每天减少1小时学习。评论或私信关键词。",'
                    '"long_script":"真实案例证明，AI学习效率提升30%，孩子每天减少1小时学习时间，'
                    '但成绩反而提高。这些结果已经得到验证。评论或私信关键词领取清单。"}'
                )
            }
        }
        with patch("app.content_ai._ollama_model", return_value="local-model"), patch(
            "app.content_ai._json_request", return_value=fake
        ):
            package = generate_content_package(
                account={
                    "audience": "带孩子一起学AI的家庭",
                    "proof": "真实教育经营、课程设计和AI落地过程",
                    "cta": "评论或私信关键词领取清单",
                },
                benchmark={"title": "AI能耗没这么夸张"},
                benchmark_text="五个问题消耗一瓶水，真的有这么夸张吗？",
                source_text="",
                source_hook="",
                brand_tags=["本地创作者"],
                production_mode="digital_human_primary",
            )

        self.assertNotIn("成绩提升30%", package["short_script"])
        self.assertNotIn("每天减少1小时", package["long_script"])
        self.assertIn("能核对", package["short_script"])

    def test_family_ai_model_must_name_the_judgment_actions(self) -> None:
        fake = {
            "message": {
                "content": (
                    '{"title":"孩子用AI是偷懒吗","hook":"孩子用AI是偷懒吗？",'
                    '"short_script":"通过3个标准判断孩子是否真的在学习。评论或私信关键词。",'
                    '"long_script":"家长不用焦虑，接下来通过三个标准判断孩子有没有真正学习。'
                    '这套方法非常简单，所有家庭都可以照着做。评论或私信关键词领取清单。"}'
                )
            }
        }
        with patch("app.content_ai._ollama_model", return_value="local-model"), patch(
            "app.content_ai._json_request", return_value=fake
        ):
            package = generate_content_package(
                account={
                    "audience": "带孩子一起学AI的家庭",
                    "proof": "本人确认的可核验过程",
                    "desired_action": "评论或私信「先锋队」",
                },
                benchmark={"title": "AI能耗并没有这么夸张"},
                benchmark_text="五个问题消耗一瓶水，真的有这么夸张吗？",
                source_text="",
                source_hook="",
                brand_tags=["本地创作者"],
                production_mode="digital_human_primary",
            )

        self.assertIn("能核对", package["short_script"])
        self.assertIn("作品", package["short_script"])
        self.assertIn("评论或私信「先锋队」", package["short_script"])

    def test_digital_package_exposes_short_primary_and_long_manual_alternate(self) -> None:
        with patch("app.content_ai._ollama_model", return_value=None):
            package = generate_content_package(
                account={
                    "audience": "12-15岁孩子家长",
                    "proof": "本人授权的真实工作流截图",
                    "cta": "评论或私信关键词领取清单",
                },
                benchmark={"title": "Codex真实工作流"},
                benchmark_text="先展示真实结果，再解释孩子怎样使用AI。",
                source_text="",
                source_hook="",
                brand_tags=["本地创作者"],
                production_mode="digital_human_primary",
            )

        self.assertTrue(package["short_script"])
        self.assertTrue(package["long_script"])
        self.assertEqual(package["shootable_script"], package["short_script"])
        self.assertTrue(package["script_variants"]["primary"]["render_default"])
        self.assertTrue(package["script_variants"]["alternate"]["manual_only"])

    def test_digital_human_mode_uses_new_generated_hook_not_old_source(self) -> None:
        fake = {
            "message": {
                "content": '{"title":"一个人管多个账号，先改这条流程","hook":"你以为账号多需要更多人，其实先要重做内容流水线。",'
                '"shootable_script":"你以为账号多需要更多人，其实先要重做内容流水线。先拆对标结构，再生成原创文案，最后让数字人按新稿重新口播并完成人工复核。这套判断来自真实内容生产测试。私信AI转型领取流程清单。",'
                '"keywords":["IP智能体","账号矩阵","内容流水线","数字人"],"tags":["AI商业IP","AI智能体","数字人"],'
                '"related_terms":["自动剪辑","克隆音色","内容生产"],"benchmark_patterns":["结果前置","展示步骤","人工复核"]}'
            }
        }
        with patch("app.content_ai._ollama_model", return_value="local-model"), patch(
            "app.content_ai._json_request", return_value=fake
        ):
            package = generate_content_package(
                account={
                    "audience": "教育创业者与实体老板",
                    "proof": "真实内容生产测试",
                    "cta": "私信AI转型领取流程清单",
                },
                benchmark={"title": "对标"},
                benchmark_text="对标视频旧文案",
                source_text="旧真人原片逐字稿",
                source_hook="旧真人原片开场",
                brand_tags=["AI商业IP"],
                production_mode="digital_human_primary",
            )

        self.assertEqual(
            package["hook"],
            "你以为账号多需要更多人，其实先要重做内容流水线",
        )
        self.assertNotIn("旧真人原片", package["shootable_script"])
        self.assertEqual(package["production_mode"], "digital_human_primary")

    def test_deep_benchmark_rules_feed_deterministic_copy_package(self):
        with patch("app.content_ai._ollama_model", return_value=None):
            package = generate_content_package(
                account={"audience": "家长", "proof": "真实课程设计", "cta": "评论或私信关键词"},
                benchmark={"title": "对标"},
                benchmark_text="完整逐字稿",
                source_text="本人原片",
                source_hook="先看结果",
                brand_tags=["本地创作者"],
                benchmark_analysis={
                    "summary": {"reusable_rules": ["标题解释口播，不做字幕复读机", "每2.5秒切换信息表达"]}
                },
            )

        self.assertEqual(
            package["benchmark_patterns"],
            ["标题解释口播，不做字幕复读机", "每2.5秒切换信息表达"],
        )

    def test_rule_fallback_fills_every_required_field(self) -> None:
        with patch("app.content_ai._ollama_model", return_value=None):
            package = generate_content_package(
                account={
                    "audience": "12-15岁孩子家长",
                    "proof": "真实教育经营与课程设计过程",
                    "cta": "评论或私信「关键词」领取清单",
                },
                benchmark={"title": "对标标题"},
                benchmark_text="前三秒先抛出一个强冲突，再解释方法。",
                source_text="未来老板要找的是会用AI的人才还是不会用AI的人才。",
                source_hook="未来老板要找的是会用AI的人才还是不会用AI的人才",
                brand_tags=["本地创作者", "AI教育"],
            )

        self.assertEqual(package["provider"], "rules")
        self.assertEqual(package["hook"], "未来老板要找的是会用AI的人才还是不会用AI的人才")
        self.assertIn("真实教育经营与课程设计过程", package["shootable_script"])
        self.assertIn("评论或私信「关键词」领取清单", package["shootable_script"])
        for field in ("title", "keywords", "tags", "related_terms", "benchmark_patterns"):
            self.assertTrue(package[field])

    def test_generated_hook_and_evidence_cannot_override_real_inputs(self) -> None:
        fake = {
            "message": {
                "content": '{"title":"AI标题","hook":"虚构钩子","shootable_script":"脚本正文",'
                '"evidence":"虚构案例","cta":"虚构CTA","keywords":["AI"],"tags":["测试"],'
                '"related_terms":["教育"],"benchmark_patterns":["先冲突"]}'
            }
        }
        with patch("app.content_ai._ollama_model", return_value="local-model"), patch(
            "app.content_ai._json_request", return_value=fake
        ):
            package = generate_content_package(
                account={"audience": "家长", "proof": "真实凭证", "cta": "真实CTA"},
                benchmark={"title": "对标"},
                benchmark_text="对标转写",
                source_text="本人转写",
                source_hook="本人原片强句",
                brand_tags=["本地创作者"],
            )

        self.assertEqual(package["hook"], "本人原片强句")
        self.assertEqual(package["evidence"], "真实凭证")
        self.assertEqual(package["cta"], "真实CTA")
        self.assertIn("真实CTA", package["shootable_script"])

    def test_noisy_model_copy_falls_back_to_clean_script(self) -> None:
        fake = {
            "message": {
                "content": '{"title":"孩子越聪明越不会用工具","shootable_script":"OpnAI和盲国AI发离问有瓦",'
                '"keywords":["OpnAI","判断力"],"related_terms":["盲国AI"],"tags":["AI教育"],'
                '"benchmark_patterns":["先冲突"]}'
            }
        }
        with patch("app.content_ai._ollama_model", return_value="local-model"), patch(
            "app.content_ai._json_request", return_value=fake
        ):
            package = generate_content_package(
                account={"audience": "家长", "proof": "真实凭证", "cta": "真实CTA"},
                benchmark={"title": "对标"},
                benchmark_text="对标转写",
                source_text="本人转写",
                source_hook="孩子在AI面前会不会判断，会不会表达",
                brand_tags=["本地创作者"],
            )

        self.assertNotIn("OpnAI", package["shootable_script"])
        self.assertNotIn("越聪明越不会", package["title"])
        self.assertNotIn("盲国AI", package["related_terms"])

    def test_long_model_title_and_malformed_keyword_list_use_fallbacks(self) -> None:
        fake = {
            "message": {
                "content": '{"title":"这是一个超过三十个汉字而且没有必要这么长的模型生成标题应该被替换掉",'
                '"shootable_script":"这是一段足够长的正常口播稿，用来测试不会因为长度而回退。真正要问的是孩子会不会判断，会不会表达，最后评论或私信关键词领取清单。",'
                '"keywords":["这是一整段错误地塞进关键词列表的超长正文"],"tags":["AI教育"],'
                '"related_terms":["这也是一整段不应该作为关联词的正文"],"benchmark_patterns":["先冲突"]}'
            }
        }
        with patch("app.content_ai._ollama_model", return_value="local-model"), patch(
            "app.content_ai._json_request", return_value=fake
        ):
            package = generate_content_package(
                account={"audience": "家长", "proof": "真实凭证", "cta": "真实CTA"},
                benchmark={"title": "对标"}, benchmark_text="对标", source_text="本人",
                source_hook="孩子在AI面前会不会判断，会不会表达", brand_tags=["本地创作者"],
            )

        self.assertLessEqual(len(package["title"]), 30)
        self.assertGreaterEqual(len(package["keywords"]), 4)
        self.assertTrue(all(len(item) <= 18 for item in package["keywords"]))

    def test_stringified_script_list_is_rendered_as_clean_lines(self) -> None:
        fake = {
            "message": {
                "content": '{"title":"别只问模型强不强","shootable_script":"[\'第一句先点出家长真正需要关注的问题，不要继续追逐工具和模型参数。\'， \'第二句说明孩子更需要判断、表达和完成真实作品的能力。\'， \'第三句用真实教育经营和课程设计过程支撑判断，并公开方法验证过程。\'， \'最后评论或私信关键词领取家庭AI认知判断清单。\']",'
                '"keywords":["孩子AI","判断力","表达力","真实作品"],"tags":["AI教育","本地创作者","家庭教育"],'
                '"related_terms":["AI工具","项目学习","未来能力"],"benchmark_patterns":["先冲突"]}'
            }
        }
        with patch("app.content_ai._ollama_model", return_value="local-model"), patch(
            "app.content_ai._json_request", return_value=fake
        ):
            package = generate_content_package(
                account={"audience": "家长", "proof": "真实凭证", "cta": "真实CTA"},
                benchmark={"title": "对标"}, benchmark_text="对标", source_text="本人",
                source_hook="真正要问的是孩子会不会判断会不会表达会不会把想法做出来",
                brand_tags=["本地创作者"],
            )

        self.assertTrue(package["shootable_script"].splitlines()[0].startswith("第一句先点出"))
        self.assertNotIn("['", package["shootable_script"])
        self.assertIn("会不会判断、会不会表达", package["hook"])

    def test_model_prompt_uses_a_generic_creator_workflow(self) -> None:
        fake = {"message": {"content": "{}"}}
        with patch("app.content_ai._ollama_model", return_value="local-model"), patch(
            "app.content_ai._json_request", return_value=fake
        ) as request:
            generate_content_package(
                account={"audience": "创作者", "proof": "已确认的资料", "cta": ""},
                benchmark={"title": "对标"},
                benchmark_text="对标转写",
                source_text="本人转写",
                source_hook="先展示可核对的结果",
                brand_tags=["示例标签"],
            )

        prompt = request.call_args.args[1]["messages"][1]["content"]
        self.assertIn("本地创作者口播编导", prompt)
        self.assertNotIn("教育招生", prompt)
        self.assertNotIn("Codex", prompt)
