import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.content_foundation import analyze_account, empty_state, extract_supported_url, generate_scripts, import_link
from app.pipeline import load_brand_profile


class FoundationTests(unittest.TestCase):
    def test_empty_state_is_generic_and_does_not_ship_a_personal_profile(self):
        account = empty_state()["account"]

        self.assertEqual(account["account_name"], "本地创作者")
        self.assertEqual(account["cta"], "")
        self.assertNotIn("童", str(account))
        self.assertNotIn("芒果", str(account))

    def test_temporary_link_analysis_is_not_registered_in_material_library(self):
        with tempfile.TemporaryDirectory() as temp:
            video = Path(temp) / "benchmark-analysis-cache.mp4"
            video.write_bytes(b"temporary")
            with (
                patch("app.content_foundation._import_douyin", return_value=(video, {"title": "对标"})),
                patch("app.content_foundation.register_asset") as register,
            ):
                record = import_link(
                    "https://v.douyin.com/abc123/",
                    temporary=True,
                    video_quality="360p",
                )

        register.assert_not_called()
        self.assertTrue(record["temporary"])
        self.assertEqual(record["source_type"], "temporary_link_analysis")
        self.assertIn("不进入素材库", record["message"])

    def test_extracts_url_from_douyin_share_text(self):
        value = extract_supported_url("复制这段 https://v.douyin.com/abc123/ 打开抖音")
        self.assertEqual(value, "https://v.douyin.com/abc123/")

    def test_rejects_untrusted_link_host(self):
        with self.assertRaises(ValueError):
            extract_supported_url("http://127.0.0.1:8000/private")

    def test_account_analysis_surfaces_missing_evidence(self):
        result = analyze_account(
            {
                "account_name": "测试账号",
                "positioning": "AI教育实践",
                "audience": "12-15岁孩子家长",
                "proof": "",
                "content_pillars": "家长认知、项目实践、AI工具",
                "cta": "私信领取清单",
            },
            persist=False,
        )
        self.assertLess(result["analysis"]["dimensions"]["真实凭证"], 20)
        self.assertTrue(any("可核验" in item for item in result["analysis"]["gaps"]))

    def test_script_generation_never_hides_missing_evidence(self):
        scripts = generate_scripts(
            {
                "content_line": "education",
                "topic": "孩子第一次用AI做项目",
                "audience": "12-15岁孩子家长",
                "pain": "不知道怎么开始",
                "result": "完成一个可展示的作品",
                "evidence": "",
            },
            load_brand_profile(),
            persist=False,
        )
        self.assertEqual(len(scripts), 3)
        self.assertTrue(all(item["warnings"] for item in scripts))
        self.assertTrue(all("待补充真实" in item["body"] for item in scripts))


if __name__ == "__main__":
    unittest.main()
