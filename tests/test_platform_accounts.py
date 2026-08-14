import json
import subprocess
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from app.platform_accounts import (
    account_cookie_path,
    account_session_health,
    apply_check_result,
    build_upload_command,
    check_platform_account,
    default_account_state,
    load_account_state,
    preserve_succeeded_publish_states,
    public_account_state,
    run_session_maintenance_cycle,
    save_account_state,
    succeeded_publish_platforms,
    validate_account_alias,
)


class PlatformAccountTests(unittest.TestCase):
    def test_defaults_keep_all_platforms_disabled_until_user_connects_them(self):
        state = default_account_state()
        enabled = [name for name, item in state["accounts"].items() if item["enabled"]]
        self.assertEqual(enabled, [])
        self.assertEqual(state["version"], 3)
        self.assertTrue(
            all(item["account"] == "local-account" for item in state["accounts"].values())
        )
        self.assertFalse(state["accounts"]["douyin"]["session_monitor_enabled"])

    def test_rejects_unsafe_account_alias(self):
        with self.assertRaises(ValueError):
            validate_account_alias("../other-account")

    def test_state_round_trip_keeps_platform_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "accounts.json"
            state = default_account_state()
            state["accounts"]["bilibili"]["enabled"] = True
            state["accounts"]["bilibili"]["settings"]["tid"] = 251
            save_account_state(state, path)
            loaded = load_account_state(path)
            self.assertTrue(loaded["accounts"]["bilibili"]["enabled"])
            self.assertEqual(loaded["accounts"]["bilibili"]["settings"]["tid"], 251)

    def test_login_lifecycle_fields_round_trip_and_check_finishes_state(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "accounts.json"
            state = default_account_state()
            state["accounts"]["tencent"].update(
                {
                    "login_state": "pending",
                    "login_started_at": "2026-07-14T15:00:00+08:00",
                    "status_message": "等待扫码和手机确认",
                }
            )
            saved = save_account_state(state, path)
            self.assertEqual(saved["accounts"]["tencent"]["login_state"], "pending")

            checked = apply_check_result(
                saved,
                {
                    "platform": "tencent",
                    "valid": True,
                    "checked_at": "2026-07-14T15:01:00+08:00",
                    "message": "视频号登录有效",
                },
            )
            self.assertEqual(checked["accounts"]["tencent"]["login_state"], "succeeded")
            self.assertEqual(
                checked["accounts"]["tencent"]["login_finished_at"],
                "2026-07-14T15:01:00+08:00",
            )
            self.assertEqual(
                checked["accounts"]["tencent"]["recovery_state"], "healthy"
            )

    def test_stale_login_is_not_counted_as_publish_ready(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cookie = account_cookie_path(root, "douyin", "sample-account")
            cookie.parent.mkdir(parents=True)
            cookie.write_text("{}", encoding="utf-8")
            state = default_account_state()
            state["accounts"]["douyin"].update(
                {
                    "valid": True,
                    "last_checked": "2026-07-01T10:00:00+08:00",
                }
            )
            public = public_account_state(state, root, True)

        self.assertTrue(public["accounts"]["douyin"]["stale"])
        self.assertEqual(public["ready_count"], 0)

    def test_session_health_distinguishes_expired_and_healthy(self):
        now = datetime.fromisoformat("2026-07-17T12:00:00+08:00")
        healthy = account_session_health(
            {"valid": True, "last_checked": "2026-07-17T11:30:00+08:00"},
            at=now,
        )
        expired = account_session_health(
            {"valid": False, "last_checked": "2026-07-17T11:30:00+08:00"},
            at=now,
        )
        self.assertEqual(healthy["state"], "healthy")
        self.assertEqual(expired["state"], "expired")

    def test_monitor_cycle_requests_recovery_without_launching_login(self):
        state = default_account_state()
        state["monitor"]["enabled"] = True
        state["accounts"]["douyin"].update(
            {
                "enabled": True,
                "session_monitor_enabled": True,
                "auto_recover": True,
                "next_check_at": "",
            }
        )

        def checker(_binary, _root, platform, _account):
            return {
                "platform": platform,
                "valid": False,
                "cookie_present": True,
                "message": "抖音登录已失效",
                "output": "",
                "checked_at": "2026-07-17T12:00:00+08:00",
            }

        refreshed, results, recovery = run_session_maintenance_cycle(
            "sau",
            Path("/tmp/sau"),
            state,
            at=datetime.fromisoformat("2026-07-17T12:00:00+08:00"),
            checker=checker,
        )

        self.assertEqual(len(results), 1)
        self.assertEqual(recovery, [{"platform": "douyin", "account": "local-account"}])
        self.assertEqual(
            refreshed["accounts"]["douyin"]["recovery_state"], "launch_requested"
        )
        self.assertEqual(refreshed["accounts"]["douyin"]["recovery_attempts"], 1)

    def test_public_state_reports_cookie_without_exposing_its_contents(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = default_account_state()
            cookie = account_cookie_path(
                root, "douyin", state["accounts"]["douyin"]["account"]
            )
            cookie.parent.mkdir(parents=True)
            cookie.write_text('{"secret":"not returned"}', encoding="utf-8")
            result = public_account_state(state, root, True)
            self.assertTrue(result["accounts"]["douyin"]["cookie_present"])
            self.assertNotIn("secret", str(result))

    def test_check_uses_real_cli_contract(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cookie = account_cookie_path(root, "douyin", "sample-account")
            cookie.parent.mkdir(parents=True)
            cookie.write_text("{}", encoding="utf-8")
            captured = {}

            def runner(command, **kwargs):
                captured["command"] = command
                return subprocess.CompletedProcess(command, 0, stdout="valid")

            result = check_platform_account("sau", root, "douyin", "sample-account", runner=runner)
            self.assertTrue(result["valid"])
            self.assertEqual(captured["command"], ["sau", "douyin", "check", "--account", "sample-account"])

    def test_bilibili_publish_command_has_required_tid(self):
        command = build_upload_command(
            "sau",
            "bilibili",
            {"account": "sample-account", "settings": {"tid": 249}},
            Path("/tmp/job"),
            {"title": "标题", "description": "简介", "tags": ["AI", "教育"]},
        )
        self.assertIn("--tid", command)
        self.assertEqual(command[command.index("--tid") + 1], "249")
        self.assertNotIn("--headless", command)

    def test_xiaohongshu_command_clamps_title_and_tags(self):
        command = build_upload_command(
            "sau",
            "xiaohongshu",
            {"account": "sample-account", "settings": {}},
            Path("/tmp/job"),
            {"title": "一二三四五六七八九十一二三四五六七八九十一二三", "tags": list("ABCDEFGHIJK")},
        )
        self.assertEqual(len(command[command.index("--title") + 1]), 20)
        self.assertEqual(len(command[command.index("--tags") + 1].split(",")), 10)

    def test_publish_command_uses_platform_specific_copy_when_available(self):
        command = build_upload_command(
            "sau",
            "douyin",
            {"account": "sample-account", "settings": {}},
            Path("/tmp/job"),
            {
                "title": "通用标题",
                "description": "通用简介",
                "tags": ["通用"],
                "platform_packages": {
                    "douyin": {
                        "title": "抖音专用标题",
                        "description": "抖音专用简介",
                        "tags": ["抖音", "教育"],
                    }
                },
            },
        )

        self.assertEqual(command[command.index("--title") + 1], "抖音专用标题")
        self.assertEqual(command[command.index("--desc") + 1], "抖音专用简介")
        self.assertEqual(command[command.index("--tags") + 1], "抖音,教育")

    def test_douyin_publish_command_uses_selected_dual_aspect_covers(self):
        with tempfile.TemporaryDirectory() as directory:
            job = Path(directory)
            (job / "cover.jpg").write_bytes(b"portrait")
            (job / "cover-landscape.jpg").write_bytes(b"landscape")
            command = build_upload_command(
                "sau",
                "douyin",
                {"account": "sample-account", "settings": {}},
                job,
                {"title": "标题", "description": "简介", "tags": ["AI"]},
            )
            self.assertEqual(
                command[command.index("--thumbnail-portrait") + 1],
                str(job / "cover.jpg"),
            )
            self.assertEqual(
                command[command.index("--thumbnail-landscape") + 1],
                str(job / "cover-landscape.jpg"),
            )

    def test_douyin_platform_auto_cover_skips_unstable_cover_editor(self):
        with tempfile.TemporaryDirectory() as directory:
            job = Path(directory)
            (job / "cover.jpg").write_bytes(b"portrait")
            (job / "cover-landscape.jpg").write_bytes(b"landscape")

            command = build_upload_command(
                "sau",
                "douyin",
                {
                    "account": "sample-account",
                    "settings": {"cover_mode": "platform_auto"},
                },
                job,
                {"title": "标题", "description": "简介", "tags": ["AI"]},
            )

            self.assertNotIn("--thumbnail-portrait", command)
            self.assertNotIn("--thumbnail-landscape", command)

    def test_successful_platforms_are_deduplicated_for_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            job = Path(directory)
            (job / "publish_status.json").write_text(
                json.dumps({"state": "succeeded"}), encoding="utf-8"
            )
            (job / "multi_publish_status.json").write_text(
                json.dumps(
                    {
                        "state": "partial",
                        "platforms": {
                            "douyin": {"state": "succeeded"},
                            "xiaohongshu": {"state": "succeeded"},
                            "bilibili": {"state": "failed"},
                        },
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(
                succeeded_publish_platforms(job), ["douyin", "xiaohongshu"]
            )

    def test_retry_preserves_previous_successful_platform_receipts(self):
        with tempfile.TemporaryDirectory() as directory:
            job = Path(directory)
            (job / "multi_publish_status.json").write_text(
                json.dumps(
                    {
                        "platforms": {
                            "xiaohongshu": {
                                "state": "succeeded",
                                "message": "平台已接收发布任务",
                            },
                            "douyin": {"state": "failed"},
                        }
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            states = preserve_succeeded_publish_states(
                job,
                {"douyin": {"state": "queued"}},
            )

            self.assertEqual(states["douyin"]["state"], "queued")
            self.assertEqual(states["xiaohongshu"]["state"], "succeeded")


if __name__ == "__main__":
    unittest.main()
