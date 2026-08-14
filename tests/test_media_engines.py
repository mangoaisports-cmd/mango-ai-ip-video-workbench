from __future__ import annotations

import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from app.media_engines import (
    _openai_image,
    build_static_visual_requests,
    build_visual_requests,
    default_engine_settings,
    load_engine_settings,
    render_digital_human,
    update_engine_settings,
)


class MediaEngineTests(unittest.TestCase):
    def test_digital_human_is_disabled_until_a_user_configures_a_provider(self) -> None:
        self.assertFalse(default_engine_settings()["digital_human_enabled"])

    def test_render_passes_confirmed_speed_and_reports_only_applied_settings(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.media_engines.selected_digital_status",
            return_value={"ready": True},
        ), patch(
            "app.media_engines._run_json",
            side_effect=[
                (0, {"video_id": "video-1"}, ""),
                (0, {}, ""),
            ],
        ) as run:
            output = Path(temp) / "digital-human-raw.mp4"
            output.write_bytes(b"video")
            result = render_digital_human(
                script="冻结稿",
                title="标题",
                output_dir=Path(temp),
                settings={
                    "digital_human_enabled": True,
                    "digital_human_provider": "heygen",
                    "heygen": {
                        "avatar_id": "a",
                        "voice_id": "v",
                        "resolution": "1080p",
                    },
                },
                delivery_profile={
                    "speed": 1.12,
                    "pitch": 1,
                    "emotion": "natural_confident",
                },
            )

        request = json.loads(run.call_args_list[0].args[0][4])
        self.assertEqual(request["voice_settings"], {"speed": 1.12, "pitch": 1})
        self.assertEqual(
            result["provider_applied_voice_settings"],
            {"speed": 1.12, "pitch": 1},
        )
        self.assertNotIn("emotion", result["provider_applied_voice_settings"])

    def test_render_clamps_supported_voice_settings(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.media_engines.selected_digital_status",
            return_value={"ready": True},
        ), patch(
            "app.media_engines._run_json",
            side_effect=[
                (0, {"video_id": "video-1"}, ""),
                (0, {}, ""),
            ],
        ):
            output = Path(temp) / "digital-human-raw.mp4"
            output.write_bytes(b"video")
            result = render_digital_human(
                script="冻结稿",
                title="标题",
                output_dir=Path(temp),
                settings={
                    "digital_human_enabled": True,
                    "digital_human_provider": "heygen",
                    "heygen": {"avatar_id": "a", "voice_id": "v"},
                },
                delivery_profile={"speed": 9, "pitch": -99},
            )

        self.assertEqual(
            result["provider_applied_voice_settings"],
            {"speed": 1.25, "pitch": -10},
        )

    def test_render_persists_video_id_before_download_and_resumes_without_create(
        self,
    ) -> None:
        recorded: list[dict] = []
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.media_engines.selected_digital_status",
            return_value={"ready": True},
        ), patch(
            "app.media_engines._run_json",
            side_effect=[
                (0, {"video_id": "video-paid-1"}, ""),
                (1, {}, "download failed"),
            ],
        ) as first_run:
            with self.assertRaisesRegex(Exception, "下载失败"):
                render_digital_human(
                    script="冻结稿",
                    title="标题",
                    output_dir=Path(temp),
                    settings={
                        "digital_human_enabled": True,
                        "digital_human_provider": "heygen",
                        "heygen": {"avatar_id": "a", "voice_id": "v"},
                    },
                    submission_callback=recorded.append,
                )

            self.assertEqual(recorded[0]["video_id"], "video-paid-1")
            self.assertEqual(len(first_run.call_args_list), 2)

            output = Path(temp) / "digital-human-raw.mp4"
            output.write_bytes(b"video")
            with patch(
                "app.media_engines._run_json",
                return_value=(0, {}, ""),
            ) as resumed_run:
                result = render_digital_human(
                    script="冻结稿",
                    title="标题",
                    output_dir=Path(temp),
                    settings={
                        "digital_human_enabled": True,
                        "digital_human_provider": "heygen",
                        "heygen": {"avatar_id": "a", "voice_id": "v"},
                    },
                    resume_video_id="video-paid-1",
                    submission_callback=recorded.append,
                )

        self.assertEqual(result["video_id"], "video-paid-1")
        self.assertEqual(len(resumed_run.call_args_list), 1)
        self.assertIn("download", resumed_run.call_args.args[0])

    def test_render_refuses_heygen_without_cloned_voice(self) -> None:
        settings = {
            "digital_human_enabled": True,
            "digital_human_provider": "heygen",
            "heygen": {"avatar_id": "avatar-1", "voice_id": ""},
        }
        with tempfile.TemporaryDirectory() as temp, patch(
            "app.media_engines.selected_digital_status",
            return_value={"ready": True, "label": "HeyGen Digital Twin"},
        ), patch("app.media_engines._run_json") as run:
            result = render_digital_human(
                script="必须说新文案",
                title="新标题",
                output_dir=Path(temp),
                settings=settings,
            )

        self.assertEqual(result["state"], "setup_required")
        self.assertIn("Voice ID", result["message"])
        run.assert_not_called()

    def test_settings_persist_without_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "media_engines.json"
            with patch("app.media_engines.ENGINE_SETTINGS_PATH", path):
                updated = update_engine_settings(
                    {
                        "digital_human_provider": "heygen",
                        "static_visual_provider": "gpt_image",
                        "visual_provider": "grok",
                        "max_static_images": 2,
                        "max_visual_clips": 2,
                        "heygen": {"avatar_id": "avatar-1"},
                        "openai": {"quality": "high"},
                    }
                )
                restored = load_engine_settings()

        self.assertEqual(updated["visual_provider"], "grok")
        self.assertEqual(restored["static_visual_provider"], "gpt_image")
        self.assertEqual(restored["openai"]["quality"], "high")
        self.assertEqual(restored["heygen"]["avatar_id"], "avatar-1")
        self.assertNotIn("api_key", str(restored))

    def test_visual_requests_skip_evidence_beats(self) -> None:
        requests = build_visual_requests(
            {
                "title": "AI教育",
                "production_plan": {
                    "visual_beat_plan": {
                        "beats": [
                            {"type": "evidence", "title": "真实证据", "start": 0},
                            {"type": "contrast", "title": "判断对比", "start": 3},
                        ]
                    }
                },
            },
            max_clips=2,
        )

        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0]["title"], "判断对比")
        self.assertFalse(requests[0]["evidence_allowed"])

    def test_static_requests_are_keyframes_not_evidence(self) -> None:
        requests = build_static_visual_requests(
            {
                "title": "教育AI判断",
                "production_plan": {
                    "tasks": [
                        {"visual_mode": "evidence_window", "title": "真实证据", "start": 0},
                        {"visual_mode": "process", "title": "先做判断再选工具", "start": 2.5},
                    ]
                },
            },
            max_images=2,
        )

        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0]["image_id"], "keyframe-01")
        self.assertEqual(requests[0]["usage"], "illustrative_keyframe")
        self.assertIn("不要出现任何文字", requests[0]["prompt"])

    def test_openai_image_writes_returned_base64(self) -> None:
        response = MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps(
            {"data": [{"b64_json": base64.b64encode(b"test-image").decode("ascii")}]}
        ).encode("utf-8")
        settings = {
            "openai": {
                "model": "gpt-image-2",
                "size": "1024x1536",
                "quality": "medium",
                "output_format": "png",
            }
        }
        with tempfile.TemporaryDirectory() as temp:
            destination = Path(temp) / "keyframe.png"
            with patch("app.media_engines._secret", return_value="secret"), patch(
                "app.media_engines.urlopen", return_value=response
            ) as mocked_open:
                result = _openai_image("9:16教育科技关键帧", destination, settings)
            request = mocked_open.call_args.args[0]
            body = json.loads(request.data.decode("utf-8"))

            self.assertEqual(destination.read_bytes(), b"test-image")
            self.assertEqual(result["provider"], "gpt_image")
            self.assertEqual(body["model"], "gpt-image-2")
            self.assertEqual(body["size"], "1024x1536")


if __name__ == "__main__":
    unittest.main()


def _task6_paid_intent_fixture(tmp_path):
    import hashlib

    from app.form_contracts import AuthorityManifest
    from app.form_state_store import FormStateStore

    store = FormStateStore(
        tmp_path / "form-state.sqlite3", mirror_path=tmp_path / "status.json"
    )
    store.initialize()
    created = store.create_job("job-paid", input_fingerprint="fp-paid")
    generation = store.register_authority_manifest(
        created.job_id, AuthorityManifest("ip-v1", (), (), ("script-v1",))
    )
    artifact = store.bind_artifact(
        created.job_id,
        artifact_id="render-paid",
        artifact_type="render_plan",
        generation_id=generation.generation_id,
        content_hash="sha256:render-paid",
        source_segment_ids=("segment-1",),
    )
    confirmed = store.transition(
        created.job_id,
        expected_revision=created.status_revision,
        status="FORM_CONFIRMED",
        payload={"form_selection": {"form_type": "solo_talk"}},
    )
    payload = {"prompt": "paid payload"}
    payload_hash = "sha256:" + hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    intent, pending = store.create_paid_intent(
        job_id=created.job_id,
        generation_id=generation.generation_id,
        operation="digital_human.render",
        provider="injected-only",
        idempotency_key="task6-paid-key",
        payload=payload,
        payload_hash=payload_hash,
        artifact_id=artifact.artifact_id,
        artifact_hash=artifact.artifact_hash,
        expected_revision=confirmed.status_revision,
    )
    store.write_compatibility_mirror(created.job_id)
    return store, intent, pending


def _assert_task6_postcommit(error, *, intent, snapshot, status, receipt=None):
    assert error.committed is True
    assert error.job_id == intent.job_id
    assert error.intent_id == intent.intent_id
    assert error.status_revision == snapshot.status_revision
    assert error.status == status
    assert error.receipt == receipt
    assert error.reconciliation_required is True


def test_paid_claim_mirror_failure_reports_committed_contract(tmp_path):
    import pytest

    from app.form_state_store import PostCommitMirrorSyncError
    from app.media_engines import execute_paid_intent

    store, intent, pending = _task6_paid_intent_fixture(tmp_path)
    provider_calls = []
    with patch.object(
        store, "write_compatibility_mirror", side_effect=OSError("mirror failed")
    ), pytest.raises(PostCommitMirrorSyncError) as captured:
        execute_paid_intent(
            state_store=store,
            intent_id=intent.intent_id,
            lease_owner="worker-a",
            expected_revision=pending.status_revision,
            provider_call=lambda claimed: provider_calls.append(claimed),
        )

    persisted = store.read_paid_intent(intent.intent_id)
    snapshot = store.read_job(intent.job_id)
    _assert_task6_postcommit(
        captured.value, intent=intent, snapshot=snapshot, status="CLAIMED"
    )
    assert captured.value.reconciliation_action == "resume_claimed_intent"
    assert captured.value.provider_call_started is False
    assert persisted.status == "CLAIMED"
    assert provider_calls == []


def test_paid_dispatch_mirror_failure_can_resume_without_duplicate_provider(tmp_path):
    import pytest

    from app.form_state_store import PostCommitMirrorSyncError
    from app.media_engines import (
        execute_paid_intent,
        resume_paid_intent_after_mirror_failure,
    )

    store, intent, pending = _task6_paid_intent_fixture(tmp_path)
    provider_calls = []

    def provider(claimed):
        provider_calls.append(claimed.intent_id)
        return {"provider_receipt_ref": "receipt-task6"}

    with patch.object(
        store,
        "write_compatibility_mirror",
        side_effect=[None, OSError("dispatch mirror failed")],
    ), pytest.raises(PostCommitMirrorSyncError) as captured:
        execute_paid_intent(
            state_store=store,
            intent_id=intent.intent_id,
            lease_owner="worker-a",
            expected_revision=pending.status_revision,
            provider_call=provider,
        )

    dispatching = store.read_paid_intent(intent.intent_id)
    dispatch_snapshot = store.read_job(intent.job_id)
    _assert_task6_postcommit(
        captured.value,
        intent=intent,
        snapshot=dispatch_snapshot,
        status="DISPATCHING",
    )
    assert captured.value.reconciliation_action == "resume_dispatch_after_mirror_repair"
    assert captured.value.provider_call_started is False
    assert dispatching.status == "DISPATCHING"
    assert provider_calls == []

    receipted, _snapshot = resume_paid_intent_after_mirror_failure(
        state_store=store,
        error=captured.value,
        provider_call=provider,
    )
    assert receipted.status == "RECEIPTED"
    assert receipted.provider_receipt_ref == "receipt-task6"
    assert provider_calls == [intent.intent_id]


def test_paid_dispatch_mirror_recovery_execution_right_is_single_consumer(tmp_path):
    import threading

    import pytest

    from app.form_state_store import PostCommitMirrorSyncError
    from app.media_engines import execute_paid_intent, resume_paid_intent_after_mirror_failure

    store, intent, pending = _task6_paid_intent_fixture(tmp_path)
    with patch.object(
        store,
        "write_compatibility_mirror",
        side_effect=[None, OSError("dispatch mirror failed")],
    ), pytest.raises(PostCommitMirrorSyncError) as captured:
        execute_paid_intent(
            state_store=store,
            intent_id=intent.intent_id,
            lease_owner="worker-a",
            expected_revision=pending.status_revision,
            provider_call=lambda _claimed: {"provider_receipt_ref": "not-called"},
        )

    first_provider_started = threading.Event()
    release_first_provider = threading.Event()
    provider_calls = []
    outcomes = []
    lock = threading.Lock()

    def provider(claimed):
        with lock:
            provider_calls.append(claimed.intent_id)
            call_number = len(provider_calls)
        if call_number == 1:
            first_provider_started.set()
            assert release_first_provider.wait(timeout=5)
        return {"provider_receipt_ref": "receipt-single-consumer"}

    def recover():
        try:
            result = resume_paid_intent_after_mirror_failure(
                state_store=store,
                error=captured.value,
                provider_call=provider,
            )
            outcomes.append(("ok", result[0].status))
        except Exception as error:
            outcomes.append(("error", type(error).__name__))

    first = threading.Thread(target=recover)
    second = threading.Thread(target=recover)
    first.start()
    assert first_provider_started.wait(timeout=5)
    second.start()
    second.join(timeout=5)
    release_first_provider.set()
    first.join(timeout=5)

    assert not first.is_alive()
    assert not second.is_alive()
    assert provider_calls == [intent.intent_id]
    assert sorted(kind for kind, _detail in outcomes) == ["error", "ok"]
    persisted = store.read_paid_intent(intent.intent_id)
    assert persisted.status == "RECEIPTED"
    assert persisted.provider_receipt_ref == "receipt-single-consumer"


def test_paid_dispatch_recovery_crash_requires_reconciliation_without_blind_retry(tmp_path):
    import pytest

    from app.form_state_store import PostCommitMirrorSyncError
    from app.media_engines import execute_paid_intent, resume_paid_intent_after_mirror_failure

    store, intent, pending = _task6_paid_intent_fixture(tmp_path)
    with patch.object(
        store,
        "write_compatibility_mirror",
        side_effect=[None, OSError("dispatch mirror failed")],
    ), pytest.raises(PostCommitMirrorSyncError) as captured:
        execute_paid_intent(
            state_store=store,
            intent_id=intent.intent_id,
            lease_owner="worker-a",
            expected_revision=pending.status_revision,
            provider_call=lambda _claimed: {"provider_receipt_ref": "not-called"},
        )

    provider_calls = []

    def crashing_provider(claimed):
        provider_calls.append(claimed.intent_id)
        raise RuntimeError("provider outcome unknown")

    with pytest.raises(RuntimeError, match="provider outcome unknown"):
        resume_paid_intent_after_mirror_failure(
            state_store=store,
            error=captured.value,
            provider_call=crashing_provider,
        )

    persisted = store.read_paid_intent(intent.intent_id)
    assert persisted.status == "RECONCILIATION_REQUIRED"
    retry_calls = []
    with pytest.raises(Exception):
        resume_paid_intent_after_mirror_failure(
            state_store=store,
            error=captured.value,
            provider_call=lambda claimed: retry_calls.append(claimed.intent_id),
        )
    assert provider_calls == [intent.intent_id]
    assert retry_calls == []


def test_confirm_form_initial_authority_cannot_change_form_with_paid_downstream(tmp_path):
    import pytest

    from app.form_state_store import InvalidTransitionError

    store, intent, _pending = _task6_paid_intent_fixture(tmp_path)
    current = store.read_job(intent.job_id)
    generation = store.current_authority_generation(intent.job_id)
    changed_payload = dict(current.payload)
    changed_selection = dict(changed_payload["form_selection"])
    original_form = changed_selection["form_type"]
    changed_selection.update(
        {"form_type": "ip_qa", "idempotency_key": "selection-changed"}
    )
    changed_payload["form_selection"] = changed_selection

    with pytest.raises(InvalidTransitionError, match="rotate_authority"):
        store.confirm_form_with_initial_authority(
            intent.job_id,
            expected_revision=current.status_revision,
            payload=changed_payload,
            manifest=generation.manifest,
        )

    persisted = store.read_job(intent.job_id)
    assert persisted.payload["form_selection"]["form_type"] == original_form
    assert store.read_paid_intent(intent.intent_id).status == "PENDING"


def test_paid_receipt_mirror_failure_preserves_receipt_and_never_recalls_provider(tmp_path):
    import pytest

    from app.form_state_store import PostCommitMirrorSyncError
    from app.media_engines import execute_paid_intent

    store, intent, pending = _task6_paid_intent_fixture(tmp_path)
    provider_calls = []

    def provider(claimed):
        provider_calls.append(claimed.intent_id)
        return {"provider_receipt_ref": "receipt-task6"}

    with patch.object(
        store,
        "write_compatibility_mirror",
        side_effect=[None, None, OSError("receipt mirror failed")],
    ), pytest.raises(PostCommitMirrorSyncError) as captured:
        execute_paid_intent(
            state_store=store,
            intent_id=intent.intent_id,
            lease_owner="worker-a",
            expected_revision=pending.status_revision,
            provider_call=provider,
        )

    persisted = store.read_paid_intent(intent.intent_id)
    snapshot = store.read_job(intent.job_id)
    _assert_task6_postcommit(
        captured.value,
        intent=intent,
        snapshot=snapshot,
        status="RECEIPTED",
        receipt="receipt-task6",
    )
    assert captured.value.reconciliation_action == "mirror_receipted_intent_from_sqlite"
    assert captured.value.provider_call_started is True
    assert persisted.provider_receipt_ref == "receipt-task6"
    assert provider_calls == [intent.intent_id]

    result = execute_paid_intent(
        state_store=store,
        intent_id=intent.intent_id,
        lease_owner="worker-a",
        expected_revision=snapshot.status_revision,
        provider_call=provider,
    )
    assert result is None
    assert provider_calls == [intent.intent_id]
