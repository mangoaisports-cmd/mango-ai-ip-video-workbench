from __future__ import annotations

import asyncio
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.main import (
    FrozenContentPayload,
    MultiPublishPayload,
    NextVideoProductionPayload,
    OneClickPayload,
    StyleSelectionPayload,
    ViralAvatarPayload,
    app,
    app_lifespan,
    validate_manual_publish_targets,
)
from app.one_click_jobs import load_one_click_job, prepare_one_click_job, update_one_click_job
from pathlib import Path
from tempfile import TemporaryDirectory


class OneClickApiTests(unittest.TestCase):
    def test_publish_targets_must_match_platform_confirmations(self) -> None:
        payload = MultiPublishPayload(
            targets=["xiaohongshu"],
            confirmed_targets=["xiaohongshu"],
        )
        self.assertEqual(
            validate_manual_publish_targets(
                payload.targets,
                payload.confirmed_targets,
            ),
            ["xiaohongshu"],
        )

        with self.assertRaisesRegex(ValueError, "逐个平台"):
            validate_manual_publish_targets(["xiaohongshu"], [])

    def test_public_default_blocks_multi_publish_before_any_adapter_work(self) -> None:
        with TemporaryDirectory() as tmp:
            jobs_dir = Path(tmp)
            job_dir = jobs_dir / "public-release-job"
            job_dir.mkdir()
            (job_dir / "final.mp4").write_bytes(b"video")
            (job_dir / "publish_pack.json").write_text("{}", encoding="utf-8")
            (job_dir / "approvals.json").write_text(
                '{"script": true, "video": true, "platform": true}',
                encoding="utf-8",
            )
            with patch("app.main.JOBS_DIR", jobs_dir):
                response = TestClient(app).post(
                    "/api/jobs/public-release-job/publish-multi",
                    json={"targets": ["douyin"], "confirmed_targets": ["douyin"]},
                )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["detail"]["code"], "publishing_disabled")

    def test_api_exposes_data_driven_next_video_route(self) -> None:
        routes = {
            (route.path, method)
            for route in app.routes
            for method in getattr(route, "methods", set())
        }

        self.assertIn(
            ("/api/jobs/{source_job_id}/next-video/create", "POST"),
            routes,
        )

    def test_data_driven_next_video_route_creates_content_review_task(self) -> None:
        with TemporaryDirectory() as tmp:
            jobs_dir = Path(tmp)
            (jobs_dir / "source-job").mkdir()
            expected = {
                "job_id": "abcdef123456",
                "source_job_id": "source-job",
                "state": "awaiting_content_review",
                "stage": "CONTENT_REVIEW_REQUIRED",
                "content_review": {"content_revision": 1},
                "data_driven_decisions": [{"metric": "two_second_bounce_rate"}],
                "publish_allowed": False,
                "idempotent_reuse": False,
            }
            with (
                patch("app.main.JOBS_DIR", jobs_dir),
                patch(
                    "app.main.prepare_data_driven_next_job",
                    return_value=expected,
                ) as prepare,
            ):
                response = TestClient(app).post(
                    "/api/jobs/source-job/next-video/create",
                    json={
                        "digital_human_mode": "heygen_web_manual",
                        "ip_id": "ip-a",
                        "content_lane_id": "lane-a",
                        "profile_snapshot_id": "snapshot-historical",
                    },
                )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["stage"], "CONTENT_REVIEW_REQUIRED")
        self.assertFalse(response.json()["publish_allowed"])
        self.assertEqual(
            prepare.call_args.kwargs["digital_human_mode"],
            "heygen_web_manual",
        )
        self.assertEqual(
            prepare.call_args.kwargs["source_dir"],
            jobs_dir / "source-job",
        )
        self.assertEqual(prepare.call_args.kwargs["ip_id"], "ip-a")
        self.assertEqual(prepare.call_args.kwargs["content_lane_id"], "lane-a")
        self.assertEqual(
            prepare.call_args.kwargs["profile_snapshot_id"], "snapshot-historical"
        )
        self.assertIsNone(prepare.call_args.kwargs["requested_profile_version"])

    def test_data_driven_next_video_route_rejects_missing_ip_scope(self) -> None:
        with TemporaryDirectory() as tmp:
            jobs_dir = Path(tmp)
            (jobs_dir / "source-job").mkdir()
            with (
                patch("app.main.JOBS_DIR", jobs_dir),
                patch("app.main.prepare_data_driven_next_job") as prepare,
            ):
                response = TestClient(app).post(
                    "/api/jobs/source-job/next-video/create",
                    json={"digital_human_mode": "heygen_web_manual"},
                )

        self.assertEqual(response.status_code, 422)
        self.assertIn("ip_scope_required", str(response.json()))
        prepare.assert_not_called()

    def test_data_driven_next_video_route_rejects_conflicting_profile_selectors(self) -> None:
        with TemporaryDirectory() as tmp:
            jobs_dir = Path(tmp)
            (jobs_dir / "source-job").mkdir()
            with (
                patch("app.main.JOBS_DIR", jobs_dir),
                patch("app.main.prepare_data_driven_next_job") as prepare,
            ):
                response = TestClient(app).post(
                    "/api/jobs/source-job/next-video/create",
                    json={
                        "ip_id": "ip-a",
                        "content_lane_id": "lane-a",
                        "requested_profile_version": "current",
                        "profile_snapshot_id": "snapshot-historical",
                    },
                )

        self.assertEqual(response.status_code, 422)
        self.assertIn("profile_snapshot_selection_invalid", str(response.json()))
        prepare.assert_not_called()

    def test_next_video_payload_defaults_to_web_subscription_mode(self) -> None:
        payload = NextVideoProductionPayload(ip_id="ip-a", content_lane_id="lane-a")

        self.assertEqual(payload.digital_human_mode, "heygen_web_manual")

    def test_lifespan_reconciles_after_account_monitor_startup(self) -> None:
        events: list[str] = []
        with (
            patch("app.main.start_account_monitor", side_effect=lambda: events.append("monitor")),
            patch(
                "app.main.reconcile_interrupted_one_click_jobs",
                side_effect=lambda: events.append("scan") or ["abcdef123456"],
            ),
            patch(
                "app.main.start_reconciled_one_click_jobs",
                side_effect=lambda ids: events.append(f"workers:{ids[0]}"),
            ),
            patch("app.main.stop_account_monitor", side_effect=lambda: events.append("stop")),
        ):
            async def run_lifespan() -> None:
                async with app_lifespan(app):
                    events.append("yield")

            asyncio.run(run_lifespan())

        self.assertEqual(events, ["monitor", "scan", "workers:abcdef123456", "yield", "stop"])

    def test_lifespan_reconciliation_failure_still_yields_and_stops_monitor(self) -> None:
        events: list[str] = []
        with (
            patch("app.main.start_account_monitor", side_effect=lambda: events.append("monitor")),
            patch(
                "app.main.reconcile_interrupted_one_click_jobs",
                side_effect=OSError("disk unavailable"),
            ),
            patch("app.main.start_reconciled_one_click_jobs") as start_workers,
            patch("app.main.stop_account_monitor", side_effect=lambda: events.append("stop")),
            patch("app.main.LOGGER.warning") as warning,
        ):
            async def run_lifespan() -> None:
                async with app_lifespan(app):
                    events.append("yield")

            asyncio.run(run_lifespan())

        self.assertEqual(events, ["monitor", "yield", "stop"])
        start_workers.assert_not_called()
        warning.assert_called_once()

    def test_lifespan_worker_setup_failure_still_yields_and_stops_monitor(self) -> None:
        events: list[str] = []
        with (
            patch("app.main.start_account_monitor", side_effect=lambda: events.append("monitor")),
            patch(
                "app.main.reconcile_interrupted_one_click_jobs",
                return_value=["abcdef123456"],
            ),
            patch(
                "app.main.start_reconciled_one_click_jobs",
                side_effect=RuntimeError("thread unavailable"),
            ),
            patch("app.main.stop_account_monitor", side_effect=lambda: events.append("stop")),
            patch("app.main.LOGGER.warning") as warning,
        ):
            async def run_lifespan() -> None:
                async with app_lifespan(app):
                    events.append("yield")

            asyncio.run(run_lifespan())

        self.assertEqual(events, ["monitor", "yield", "stop"])
        warning.assert_called_once()

    def test_one_click_requires_digital_human_primary_mode(self) -> None:
        payload = OneClickPayload(text="https://v.douyin.com/example/")

        self.assertTrue(payload.digital_human)
        with self.assertRaises(ValidationError):
            OneClickPayload(
                text="https://v.douyin.com/example/",
                digital_human=False,
            )

    def test_viral_avatar_requires_digital_human_primary_mode(self) -> None:
        payload = ViralAvatarPayload()

        self.assertTrue(payload.digital_human)
        with self.assertRaises(ValidationError):
            ViralAvatarPayload(digital_human=False)

    def test_one_click_defaults_to_api_auto_and_accepts_web_manual(self) -> None:
        automatic = OneClickPayload(text="https://v.douyin.com/example/")
        manual = OneClickPayload(
            text="https://v.douyin.com/example/",
            digital_human_mode="heygen_web_manual",
        )

        self.assertEqual(
            automatic.model_dump().get("digital_human_mode"),
            "heygen_api_auto",
        )
        self.assertEqual(
            manual.model_dump().get("digital_human_mode"),
            "heygen_web_manual",
        )

    def test_one_click_rejects_unknown_digital_human_mode(self) -> None:
        with self.assertRaises(ValidationError):
            OneClickPayload(
                text="https://v.douyin.com/example/",
                digital_human_mode="unpublished_internal_api",
            )

    def test_api_exposes_task_scoped_heygen_web_import(self) -> None:
        routes = {
            (route.path, method)
            for route in app.routes
            for method in getattr(route, "methods", set())
        }

        self.assertIn(("/api/one-click/{job_id}/heygen-web-import", "POST"), routes)

    def test_api_exposes_review_and_style_routes(self) -> None:
        routes = {
            (route.path, method)
            for route in app.routes
            for method in getattr(route, "methods", set())
        }
        self.assertIn(("/api/one-click/{job_id}/style-options", "GET"), routes)
        self.assertIn(("/api/one-click/{job_id}/frozen-content", "PUT"), routes)
        self.assertIn(("/api/one-click/{job_id}/retranscribe-benchmark", "POST"), routes)
        self.assertIn(("/api/one-click/{job_id}/style-refresh", "POST"), routes)
        self.assertIn(("/api/one-click/{job_id}/style-select", "POST"), routes)
        self.assertIn(("/api/one-click/{job_id}/style-rerender", "POST"), routes)
        self.assertIn(
            ("/api/one-click/{job_id}/style-preview/{style_id}", "GET"), routes
        )
        self.assertIn(
            ("/api/one-click/{job_id}/speech-review", "POST"), routes
        )

    def test_speech_review_approval_queues_background_resume(self) -> None:
        client = TestClient(app)
        with (
            patch(
                "app.main.prepare_speech_review_decision",
                return_value={"job_id": "abc", "state": "queued"},
                create=True,
            ) as decide,
            patch("app.main.run_one_click_job") as render,
        ):
            response = client.post(
                "/api/one-click/abc/speech-review",
                json={"decision": "approve", "note": "已试听并接受当前音量"},
            )

        self.assertEqual(response.status_code, 200)
        decide.assert_called_once_with(
            "abc",
            decision="approve",
            note="已试听并接受当前音量",
        )
        render.assert_called_once_with("abc")

    def test_content_confirm_endpoint_does_not_start_background_render(self) -> None:
        client = TestClient(app)
        with (
            patch(
                "app.main.confirm_frozen_content",
                return_value={"job_id": "abc", "state": "awaiting_style_selection"},
                create=True,
            ) as confirm,
            patch("app.main.run_one_click_job") as render,
        ):
            response = client.post(
                "/api/one-click/abc/content-confirm",
                json={
                    "expected_content_revision": 3,
                    "expected_script_fingerprint": "fingerprint-value-3",
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["state"], "awaiting_style_selection")
        confirm.assert_called_once_with(
            "abc",
            expected_content_revision=3,
            expected_script_fingerprint="fingerprint-value-3",
        )
        render.assert_not_called()

    def test_content_confirm_endpoint_rejects_missing_revision_binding(self) -> None:
        response = TestClient(app).post("/api/one-click/abc/content-confirm")

        self.assertEqual(response.status_code, 422)

    def test_frozen_content_payload_preserves_context_delivery_and_regenerate_flag(self) -> None:
        payload = FrozenContentPayload(
            account_context={
                "content_lane": "parent fitness",
                "audience": "parents of young children",
                "video_direction": "show a clear movement progression",
                "core_point": "practice builds confidence",
            },
            delivery_profile={
                "speed": 1.2,
                "pitch": -2,
                "emotion": "warm_explainer",
                "energy": 4,
                "emphasis_words": ["confidence"],
                "pause_plan": ["after hook"],
            },
            regenerate_from_context=True,
        )

        body = payload.model_dump(exclude_none=True)
        self.assertEqual(body["account_context"]["content_lane"], "parent fitness")
        self.assertEqual(body["delivery_profile"]["emotion"], "warm_explainer")
        self.assertEqual(body["delivery_profile"]["custom_direction"], "")
        self.assertTrue(body["regenerate_from_context"])

    def test_frozen_content_save_stays_successful_when_learning_is_unavailable(self) -> None:
        previous = {"copy": {"short_script": "现在就私信我领取资料"}}
        saved = {"job_id": "abcdef123456", "copy": {"short_script": "评论告诉我想看什么"}}
        with (
            patch("app.main.load_one_click_job", return_value=previous),
            patch("app.main.save_frozen_content", return_value=saved),
            patch("app.main.get_ip_memory_learning", side_effect=RuntimeError("db offline")),
        ):
            response = TestClient(app).put(
                "/api/one-click/abcdef123456/frozen-content", json={}
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["job_id"], "abcdef123456")
        self.assertEqual(response.json()["learning_status"], "pending")
        self.assertIn("db offline", response.json()["learning_error"])

    def test_style_payload_rejects_unknown_parameter(self) -> None:
        with self.assertRaises(ValidationError):
            StyleSelectionPayload(
                style_id="dense_ip_talk", parameters={"shell": "rm"}
            )

    def test_job_payload_exposes_backend_manual_retry_eligibility(self) -> None:
        with TemporaryDirectory() as temp, patch("app.one_click_jobs.ONE_CLICK_DIR", Path(temp)):
            safe = prepare_one_click_job("https://v.douyin.com/example/")
            credit = prepare_one_click_job("https://v.douyin.com/example/")
            blocked = prepare_one_click_job("https://v.douyin.com/example/")
            update_one_click_job(
                safe["job_id"],
                state="failed_needs_action",
                stage="import",
                failure_summary={"category": "transient_network", "recoverable": True},
            )
            update_one_click_job(
                credit["job_id"],
                state="failed_needs_action",
                stage="digital_human",
                failure_summary={"category": "provider_credit", "recoverable": False},
            )
            update_one_click_job(
                blocked["job_id"],
                state="failed_needs_action",
                stage="digital_human",
                failure_summary={"category": "provider_unknown_submission", "recoverable": False},
            )

            safe_payload = load_one_click_job(safe["job_id"], include_render=False)
            credit_payload = load_one_click_job(credit["job_id"], include_render=False)
            blocked_payload = load_one_click_job(blocked["job_id"], include_render=False)

        self.assertTrue(safe_payload["failure_summary"]["manual_retry_allowed"])
        self.assertTrue(credit_payload["failure_summary"]["manual_retry_allowed"])
        self.assertFalse(blocked_payload["failure_summary"]["manual_retry_allowed"])

    def test_one_click_api_rejects_unscoped_new_jobs_with_a_stable_error(self) -> None:
        with patch("app.main.run_one_click_job"):
            response = TestClient(app).post(
                "/api/one-click", json={"text": "https://v.douyin.com/example/"}
            )

        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["detail"]["code"], "ip_context_required")

    def test_api_exposes_ip_context_prepare_and_snapshot_confirmation_actions(self) -> None:
        routes = {
            (route.path, method)
            for route in app.routes
            for method in getattr(route, "methods", set())
        }

        self.assertIn(("/api/one-click/{job_id}/ip-context/prepare", "POST"), routes)
        self.assertIn(("/api/one-click/{job_id}/ip-snapshot/confirm", "POST"), routes)

    def test_ip_snapshot_confirmation_action_resumes_nonpublishing_preparation(self) -> None:
        service = object()
        expected = {
            "job_id": "abcdef123456",
            "state": "ip_snapshot_frozen",
            "stage": "IP_SNAPSHOT_FROZEN",
            "publish_allowed": False,
        }
        with (
            patch("app.main.get_ip_memory_service", return_value=service),
            patch("app.main.confirm_ip_snapshot", return_value=expected) as confirm,
            patch("app.main.run_one_click_job") as worker,
        ):
            response = TestClient(app).post(
                "/api/one-click/abcdef123456/ip-snapshot/confirm"
            )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["publish_allowed"])
        confirm.assert_called_once_with("abcdef123456", ip_memory_service=service)
        worker.assert_called_once_with("abcdef123456")


if __name__ == "__main__":
    unittest.main()
