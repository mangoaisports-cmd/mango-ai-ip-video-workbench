import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app.one_click_recovery import (
    build_failure_summary,
    classify_failure,
    recovery_delay,
)
from app.one_click_jobs import reconcile_interrupted_one_click_jobs


class OneClickRecoveryPolicyTests(unittest.TestCase):
    def test_network_eof_is_recoverable_import_failure(self):
        result = classify_failure(
            "download interrupted: unexpected EOF", "import", "heygen_web_manual"
        )
        self.assertEqual(result["category"], "transient_network")
        self.assertTrue(result["recoverable"])
        self.assertEqual(result["matched_solution"]["id"], "resume_import_download")
        self.assertEqual(result["paid_call_risk"], "none")

    def test_network_failure_cannot_override_paid_provider_uncertainty(self):
        result = classify_failure(
            "connection reset while waiting for provider", "digital_human", "heygen_api_auto"
        )
        self.assertEqual(result["category"], "provider_unknown_submission")
        self.assertFalse(result["recoverable"])
        self.assertEqual(result["paid_call_risk"], "possible")

    def test_manual_web_mode_at_digital_human_stage_stays_at_human_gate(self):
        result = classify_failure(
            "connection reset", "digital_human", "heygen_web_manual"
        )
        self.assertEqual(result["category"], "human_gate")
        self.assertFalse(result["recoverable"])
        self.assertEqual(result["matched_solution"]["id"], "wait_for_heygen_web_import")

    def test_credit_failure_never_retries(self):
        result = classify_failure(
            "HeyGen insufficient_credit", "digital_human", "heygen_api_auto"
        )
        self.assertEqual(result["category"], "provider_credit")
        self.assertFalse(result["recoverable"])
        self.assertIn("网页订阅", result["shortest_action"])

    def test_identity_failure_never_guesses_another_asset(self):
        result = classify_failure(
            "HeyGen avatar_not_found", "digital_human", "heygen_api_auto"
        )
        self.assertEqual(result["category"], "provider_identity")
        self.assertFalse(result["recoverable"])
        self.assertEqual(result["paid_call_risk"], "none")
        self.assertIn("provider ID", result["shortest_action"])

    def test_service_interruption_resumes_from_checkpoint(self):
        result = classify_failure(
            "worker stopped because the workbench service exited", "hyperframes_render", "local"
        )
        self.assertEqual(result["category"], "service_interrupted")
        self.assertTrue(result["recoverable"])
        self.assertEqual(
            result["matched_solution"]["id"], "restart_workbench_resume_checkpoint"
        )
        self.assertEqual(result["paid_call_risk"], "none")

    def test_local_transcription_process_failure_resumes_analysis(self):
        result = classify_failure(
            "whisper subprocess exited with code 1", "transcribe_benchmark", "local"
        )
        self.assertEqual(result["category"], "local_runtime")
        self.assertTrue(result["recoverable"])
        self.assertEqual(result["matched_solution"]["id"], "resume_local_analysis")

    def test_verify_speech_transcription_interrupt_resumes_speech_verification(self):
        for error_text in (
            "Whisper subprocess exited unexpectedly",
            "FunASR transcription process interrupted",
            "FFmpeg timeout while reading digital-human audio",
            "unexpected EOF while verifying speech",
            "network interruption while verifying speech",
        ):
            with self.subTest(error_text=error_text):
                result = classify_failure(
                    error_text,
                    "verify_speech",
                    "heygen_api_auto",
                    provider_submission_id="provider-video-123",
                )
                self.assertEqual(result["category"], "local_runtime")
                self.assertTrue(result["recoverable"])
                self.assertEqual(
                    result["matched_solution"]["id"],
                    "resume_speech_verification",
                )
                self.assertEqual(
                    result["matched_solution"]["resume_stage"], "verify_speech"
                )

    def test_hyperframes_browser_process_interruption_resumes_render(self):
        for error_text in (
            "render process interrupted",
            "HyperFrames browser process exited unexpectedly",
        ):
            with self.subTest(error_text=error_text):
                result = classify_failure(error_text, "hyperframes_render", "local")
                self.assertEqual(result["category"], "local_runtime")
                self.assertTrue(result["recoverable"])
                self.assertEqual(
                    result["matched_solution"]["id"], "resume_hyperframes_render"
                )

    def test_hyperframes_timeout_keeps_recoverable_render_route(self):
        result = classify_failure(
            "render browser timeout", "hyperframes_render", "local"
        )
        self.assertEqual(result["category"], "local_runtime")
        self.assertTrue(result["recoverable"])
        self.assertEqual(result["matched_solution"]["id"], "resume_hyperframes_render")

    def test_missing_source_stops_without_using_old_video(self):
        result = classify_failure(
            "source file missing: /tmp/input.mp4", "import", "local"
        )
        self.assertEqual(result["category"], "missing_artifact")
        self.assertFalse(result["recoverable"])
        self.assertIn("原始素材", result["shortest_action"])

    def test_missing_speech_artifact_can_repeat_local_verification(self):
        result = classify_failure(
            "missing artifact speech_verification.json", "verify_speech", "heygen_web_manual"
        )
        self.assertEqual(result["category"], "missing_artifact")
        self.assertTrue(result["recoverable"])
        self.assertEqual(result["matched_solution"]["id"], "resume_speech_verification")
        self.assertEqual(result["paid_call_risk"], "none")

    def test_recoverable_media_solutions_declare_validation_contracts(self):
        speech = classify_failure(
            "missing artifact speech_verification.json", "verify_speech", "heygen_web_manual"
        )["matched_solution"]
        hyperframes = classify_failure(
            "render process interrupted", "hyperframes_render", "local"
        )["matched_solution"]

        self.assertIn("validation_id", speech)
        self.assertIn("required_artifacts", speech)
        self.assertEqual(speech["validation_id"], "validate_speech_resume_inputs")
        self.assertIn("digital-human-raw.mp4", speech["required_artifacts"])
        self.assertIn("approved_script_fingerprint", speech["required_artifacts"])
        self.assertIn("validation_id", hyperframes)
        self.assertIn("required_artifacts", hyperframes)
        self.assertEqual(
            hyperframes["validation_id"], "validate_hyperframes_resume_inputs"
        )
        self.assertIn("digital-human-raw.mp4", hyperframes["required_artifacts"])
        self.assertIn("speech_verification.json", hyperframes["required_artifacts"])
        self.assertIn("approved_script_fingerprint", hyperframes["required_artifacts"])
        self.assertIn("style_selection.json", hyperframes["required_artifacts"])

    def test_missing_material_authorization_stops_at_human_gate(self):
        result = classify_failure(
            "material authorization missing: licensed image proof unavailable",
            "material_analysis",
            "local",
        )
        self.assertEqual(result["category"], "human_gate")
        self.assertFalse(result["recoverable"])
        self.assertEqual(
            result["matched_solution"]["id"], "resolve_material_authorization"
        )
        self.assertIn("授权", result["shortest_action"])

    def test_frozen_script_speech_mismatch_is_a_hard_stop(self):
        result = classify_failure(
            "speech does not match frozen_script approved text", "verify_speech", "heygen_web_manual"
        )
        self.assertEqual(result["category"], "content_mismatch")
        self.assertFalse(result["recoverable"])
        self.assertEqual(result["matched_solution"]["id"], "manual_content_review")

    def test_qa_hard_failure_stays_at_manual_gate(self):
        result = classify_failure(
            "QA hard failure: black frame and subtitle outside safe area",
            "hyperframes_qa",
            "local",
        )
        self.assertEqual(result["category"], "human_gate")
        self.assertFalse(result["recoverable"])
        self.assertEqual(result["matched_solution"]["id"], "manual_qa_review")

    def test_style_gate_is_never_bypassed(self):
        result = classify_failure(
            "style selection required before final rendering",
            "STYLE_SELECTION_REQUIRED",
            "heygen_web_manual",
        )
        self.assertEqual(result["category"], "human_gate")
        self.assertFalse(result["recoverable"])
        self.assertEqual(result["matched_solution"]["id"], "hold_style_selection")

    def test_content_gate_is_manual_non_paid_and_never_auto_recovered(self):
        result = classify_failure(
            "awaiting content review",
            "CONTENT_REVIEW_REQUIRED",
            "heygen_web_manual",
        )

        self.assertEqual(result["category"], "human_gate")
        self.assertEqual(
            result["matched_solution"]["resume_stage"], "CONTENT_REVIEW_REQUIRED"
        )
        self.assertFalse(result["auto_retry_allowed"])
        self.assertEqual(result["paid_call_risk"], "none")
        self.assertEqual(
            result["shortest_action"],
            "检查完整逐字稿、赛道方向和新口播稿后确认冻结",
        )

    def test_startup_reconciliation_leaves_manual_review_gates_untouched(self):
        gates = (
            ("aaaaaaaaaaaa", "awaiting_content_review", "CONTENT_REVIEW_REQUIRED"),
            ("bbbbbbbbbbbb", "awaiting_style_selection", "STYLE_SELECTION_REQUIRED"),
        )
        with TemporaryDirectory() as temp:
            root = Path(temp)
            for job_id, state, stage in gates:
                status_path = root / job_id / "status.json"
                status_path.parent.mkdir(parents=True)
                status_path.write_text(
                    json.dumps({"job_id": job_id, "state": state, "stage": stage}),
                    encoding="utf-8",
                )

            with patch("app.one_click_jobs.ONE_CLICK_DIR", root):
                recovered = reconcile_interrupted_one_click_jobs()

            self.assertEqual(recovered, [])
            for job_id, state, stage in gates:
                persisted = json.loads(
                    (root / job_id / "status.json").read_text(encoding="utf-8")
                )
                self.assertEqual(persisted["state"], state)
                self.assertEqual(persisted["stage"], stage)

    def test_manual_web_handoff_waits_for_user(self):
        result = classify_failure(
            "awaiting_manual HeyGen web import", "heygen_web_manual", "heygen_web_manual"
        )
        self.assertEqual(result["category"], "human_gate")
        self.assertFalse(result["recoverable"])
        self.assertEqual(result["matched_solution"]["id"], "wait_for_heygen_web_import")

    def test_unknown_error_is_not_automatically_retried(self):
        result = classify_failure("something unexpected happened", "copy", "local")
        self.assertEqual(result["category"], "unknown")
        self.assertFalse(result["recoverable"])
        self.assertEqual(result["matched_solution"]["id"], "manual_inspection")

    def test_backoff_stops_after_two_attempts(self):
        self.assertEqual(recovery_delay(1), 3)
        self.assertEqual(recovery_delay(2), 10)
        self.assertIsNone(recovery_delay(3))

    def test_failure_summary_is_structured_and_truncates_technical_detail(self):
        summary = build_failure_summary(
            "download interrupted: unexpected EOF" + "!" * 500,
            "import",
            "heygen_web_manual",
            attempt=2,
        )
        self.assertEqual(summary["failed_stage"], "import")
        self.assertEqual(summary["category"], "transient_network")
        self.assertEqual(summary["recovery_attempt"], 2)
        self.assertEqual(summary["next_delay_seconds"], 10)
        self.assertLessEqual(len(summary["technical_detail"]), 240)
        self.assertIn("resume_import_download", summary["matched_solution"]["id"])


if __name__ == "__main__":
    unittest.main()
