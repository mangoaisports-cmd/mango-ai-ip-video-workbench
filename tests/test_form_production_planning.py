from typing import get_type_hints

import pytest

from app import hyperframes_renderer
from app.form_contracts import (
    DirectorPlan,
    DirectorPlanShot,
    FallbackEvent,
    MissingFallbackRecordError,
)
from app.media_engines import route_form_media
from app.production_planning import build_director_plan


STRUCTURES = {
    "solo_talk": ["hook", "position", "explanation", "evidence_or_example", "takeaway", "cta"],
    "ip_qa": ["question_hook", "direct_answer", "explanation", "evidence_or_example", "takeaway", "cta"],
    "vlog_process": ["context", "process_steps", "obstacle_or_detail", "result", "reflection", "cta"],
    "onsite_case_comparison": [
        "baseline",
        "intervention_or_difference",
        "evidence",
        "result",
        "limitation",
        "takeaway",
        "cta",
    ],
}


def selection_for(form_type):
    return {"form_id": form_type, "form_type": form_type, "form_version": "1.0.0", "presentation_mode": "human"}


def base_style_selection():
    return {"style_id": "documentary_clean"}


@pytest.fixture
def director_plan() -> DirectorPlan:
    shot: DirectorPlanShot = DirectorPlanShot(
        shot_id="director-shot-001",
        sequence=1,
        description="Approved source segment only",
        source_segment_ids=["line-1"],
        presentation_mode="human",
        required_assets=[],
        fallback="method_comparison_ui",
    )
    plan: DirectorPlan = DirectorPlan(
        form_id="ip_qa",
        form_version="1.0.0",
        shots=[shot],
        voiceover=[],
        on_screen_text=[],
        fallback_events=[],
    )
    plan.update(
        {
            "form_type": "ip_qa",
            "presentation_mode": "human",
            "qa_profile": "ip_qa_v1",
            "shot_plan": [shot],
            "source_fingerprints": {
                "approved_script": "sha256:script",
                "form_selection": "sha256:selection",
            },
        }
    )
    return plan


def complete_fallback_event() -> FallbackEvent:
    event: FallbackEvent = FallbackEvent(
        event_id="fallback-001",
        trigger="authorization_missing",
        original_plan="authorized_case_evidence",
        fallback_plan="method_comparison_ui",
        source_segment_ids=["line-1"],
        status="recorded",
    )
    event.update(
        {
            "stage": "media_routing",
            "original_route": "authorized_case_evidence",
            "fallback_route": "method_comparison_ui",
            "reason_code": "authorization_missing",
            "explicit_fallback": True,
            "affected_segment_ids": ["line-1"],
            "requires_user_review": True,
        }
    )
    return event


def test_hyperframes_render_manifest_preserves_confirmed_form(tmp_path, director_plan):
    manifest = hyperframes_renderer.build_hyperframes_manifest(
        director_plan=director_plan,
        output_dir=tmp_path,
    )

    for field in (
        "form_type",
        "presentation_mode",
        "qa_profile",
        "shot_plan",
        "source_fingerprints",
    ):
        assert manifest[field] == director_plan[field]


def test_hyperframes_manifest_snapshots_mutable_director_plan_payloads(tmp_path, director_plan):
    manifest = hyperframes_renderer.build_hyperframes_manifest(
        director_plan=director_plan,
        output_dir=tmp_path,
    )

    director_plan["shot_plan"][0]["description"] = "Changed after manifest creation"
    director_plan["source_fingerprints"]["approved_script"] = "sha256:changed"

    assert manifest["shot_plan"][0]["description"] == "Approved source segment only"
    assert manifest["source_fingerprints"]["approved_script"] == "sha256:script"

    manifest["shot_plan"][0]["description"] = "Changed through manifest"
    manifest["source_fingerprints"]["form_selection"] = "sha256:manifest"

    assert director_plan["shot_plan"][0]["description"] == "Changed after manifest creation"
    assert director_plan["source_fingerprints"]["form_selection"] == "sha256:selection"


@pytest.mark.parametrize(
    "fallback_event",
    [
        None,
        {**complete_fallback_event(), "explicit_fallback": False},
        {
            key: value
            for key, value in complete_fallback_event().items()
            if key != "requires_user_review"
        },
        {**complete_fallback_event(), "reason_code": ""},
        {**complete_fallback_event(), "affected_segment_ids": []},
    ],
)
def test_compatibility_render_requires_complete_explicit_fallback_record(
    tmp_path, director_plan, fallback_event
):
    with pytest.raises(MissingFallbackRecordError):
        hyperframes_renderer.build_compatibility_render_manifest(
            director_plan=director_plan,
            fallback_event=fallback_event,
            output_dir=tmp_path,
        )


@pytest.mark.parametrize("field", sorted(FallbackEvent.__required_keys__))
def test_compatibility_render_manifest_rejects_every_missing_shared_fallback_field(
    tmp_path, director_plan, field
):
    fallback_event = complete_fallback_event()
    fallback_event.pop(field)

    with pytest.raises(MissingFallbackRecordError):
        hyperframes_renderer.build_compatibility_render_manifest(
            director_plan=director_plan,
            fallback_event=fallback_event,
            output_dir=tmp_path,
        )


def test_compatibility_render_manifest_tracks_shared_fallback_contract_drift(
    tmp_path, director_plan, monkeypatch
):
    monkeypatch.setattr(
        FallbackEvent,
        "__required_keys__",
        FallbackEvent.__required_keys__ | {"new_required_contract_field"},
    )

    with pytest.raises(MissingFallbackRecordError):
        hyperframes_renderer.build_compatibility_render_manifest(
            director_plan=director_plan,
            fallback_event=complete_fallback_event(),
            output_dir=tmp_path,
        )


@pytest.mark.parametrize("field", ["trigger", "status"])
def test_compatibility_render_manifest_rejects_unknown_fallback_domains(
    tmp_path, director_plan, field
):
    fallback_event = complete_fallback_event()
    fallback_event[field] = "unknown"

    with pytest.raises(MissingFallbackRecordError):
        hyperframes_renderer.build_compatibility_render_manifest(
            director_plan=director_plan,
            fallback_event=fallback_event,
            output_dir=tmp_path,
        )


def test_compatibility_render_manifest_snapshots_complete_explicit_fallback(
    tmp_path, director_plan
):
    fallback_event = complete_fallback_event()

    manifest = hyperframes_renderer.build_compatibility_render_manifest(
        director_plan=director_plan,
        fallback_event=fallback_event,
        output_dir=tmp_path,
    )

    fallback_event["reason_code"] = "changed_after_manifest_creation"

    assert manifest["fallback_event"]["reason_code"] == "authorization_missing"
    assert manifest["explicit_fallback"] is True

    manifest["fallback_event"]["fallback_route"] = "changed_through_manifest"

    assert fallback_event["fallback_route"] == "method_comparison_ui"


def test_compatibility_primary_render_rejects_missing_fallback_before_authoring(
    tmp_path, director_plan
):
    source = tmp_path / "source.mp4"
    source.write_bytes(b"video")
    output_dir = tmp_path / "output"

    with pytest.raises(MissingFallbackRecordError):
        hyperframes_renderer.render_hyperframes_primary(
            source_video=source,
            output_dir=output_dir,
            approved_script="Approved source segment only.",
            aligned_segments=[],
            scene_plan={},
            style_selection={},
            brand_profile={},
            director_plan=director_plan,
            compatibility_mode=True,
        )

    assert not (output_dir / "hyperframes-project").exists()


def approved_script_for(segments, fingerprint="sha256:script"):
    return {
        "text": "\n".join(item["approved_text"] for item in segments),
        "script_fingerprint": fingerprint,
    }


def segments_for(form_type):
    texts = ["这是已经批准的开场观点。", "真实案例需要确认来源和授权。", "关注后领取已批准的检查清单。"]
    return [
        {
            "segment_id": f"line-{index + 1}",
            "approved_text": text,
            "narrative_slot": STRUCTURES[form_type][index],
            "script_fingerprint": "sha256:script",
        }
        for index, text in enumerate(texts)
    ]


@pytest.mark.parametrize(("form_type", "expected_slots"), list(STRUCTURES.items()))
def test_director_plan_uses_form_narrative_structure(form_type, expected_slots):
    segments = segments_for(form_type)
    plan = build_director_plan(
        approved_script=approved_script_for(segments),
        form_selection=selection_for(form_type),
        style_selection=base_style_selection(),
        read_only_context={"context_fingerprint": "sha256:context"},
        available_assets=[],
        aligned_script_segments=segments,
    )

    assert plan["narrative_structure"] == expected_slots


def test_director_plan_never_invents_questions_cases_numbers_or_steps():
    source_text = "我只讲一个明确观点。"
    segments = [{"segment_id": "line-1", "approved_text": source_text, "narrative_slot": "direct_answer"}]
    plan = build_director_plan(
        approved_script=approved_script_for(segments, "sha256:x"),
        form_selection=selection_for("ip_qa"),
        style_selection=base_style_selection(),
        read_only_context={},
        available_assets=[],
        aligned_script_segments=segments,
    )

    emitted = " ".join(shot.get("display_text", "") for shot in plan["shot_plan"])
    assert "客户问" not in emitted
    assert "数据表明" not in emitted
    assert "第一步" not in emitted
    assert emitted == source_text


def test_every_emitted_shot_is_traceable_to_approved_segments():
    segments = segments_for("ip_qa")
    approved_ids = {item["segment_id"] for item in segments}
    plan = build_director_plan(
        approved_script=approved_script_for(segments),
        form_selection=selection_for("ip_qa"),
        style_selection=base_style_selection(),
        read_only_context={},
        available_assets=[],
        aligned_script_segments=segments,
    )

    for shot in plan["shot_plan"]:
        assert shot["source_segment_ids"]
        assert set(shot["source_segment_ids"]) <= approved_ids
        source_text = " ".join(
            item["approved_text"]
            for item in segments
            if item["segment_id"] in shot["source_segment_ids"]
        )
        for field in ("spoken_text", "display_text", "evidence_text", "question_text", "number_text", "step_text"):
            if shot.get(field):
                assert shot[field] in source_text


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("approved", False),
        ("approved", 0),
        ("approved", "false"),
        ("approval_status", "denied"),
        ("approval_status", "rejected"),
        ("aligned", 0),
        ("alignment_status", "not_aligned"),
    ],
)
def test_director_plan_rejects_every_explicit_non_positive_source_status(field, value):
    segment = {"segment_id": "line-1", "approved_text": "已批准脚本文本。", "narrative_slot": "position", field: value}
    plan = build_director_plan(
        approved_script=approved_script_for([segment]),
        form_selection=selection_for("solo_talk"),
        style_selection=base_style_selection(),
        read_only_context={},
        available_assets=[],
        aligned_script_segments=[segment],
    )

    assert plan["shot_plan"] == []


@pytest.mark.parametrize(
    ("field", "value", "expected_count"),
    [
        ("approval_status", "aligned", 0),
        ("alignment_status", "approved", 0),
        ("approval", "approved", 1),
        ("approval", "verified", 1),
        ("alignment", "aligned", 1),
        ("alignment", "verified", 1),
    ],
)
def test_director_plan_keeps_approval_and_alignment_positive_values_in_their_own_domains(
    field, value, expected_count
):
    segment = {"segment_id": "line-1", "approved_text": "已批准脚本文本。", "narrative_slot": "position", field: value}
    plan = build_director_plan(
        approved_script=approved_script_for([segment]),
        form_selection=selection_for("solo_talk"),
        style_selection=base_style_selection(),
        read_only_context={},
        available_assets=[],
        aligned_script_segments=[segment],
    )

    assert len(plan["shot_plan"]) == expected_count


@pytest.mark.parametrize(
    ("approved_text", "segment_fingerprint", "expected_count"),
    [
        ("批准 文本。", None, 1),
        ("脚本中不存在的文本。", None, 0),
        ("批准 文本。", "sha256:other", 0),
    ],
)
def test_default_source_eligibility_requires_approved_script_substring_and_matching_fingerprint(
    approved_text, segment_fingerprint, expected_count
):
    segment = {"segment_id": "line-1", "approved_text": approved_text, "narrative_slot": "position"}
    if segment_fingerprint is not None:
        segment["script_fingerprint"] = segment_fingerprint
    plan = build_director_plan(
        approved_script={"text": "前缀 批准 文本。 后缀", "script_fingerprint": "sha256:script"},
        form_selection=selection_for("solo_talk"),
        style_selection=base_style_selection(),
        read_only_context={},
        available_assets=[],
        aligned_script_segments=[segment],
    )

    assert len(plan["shot_plan"]) == expected_count


def test_director_plan_preserves_punctuated_and_long_distinct_segment_ids():
    long_prefix = "segment-" + "x" * 160
    segments = [
        {"segment_id": "line-1:", "approved_text": "基线。", "narrative_slot": "baseline"},
        {"segment_id": f"{long_prefix}a", "approved_text": "差异。", "narrative_slot": "intervention_or_difference"},
        {"segment_id": f"{long_prefix}b", "approved_text": "证据。", "narrative_slot": "evidence"},
    ]
    plan = build_director_plan(
        approved_script=approved_script_for(segments),
        form_selection=selection_for("onsite_case_comparison"),
        style_selection=base_style_selection(),
        read_only_context={},
        available_assets=[],
        aligned_script_segments=segments,
    )

    assert [shot["source_segment_ids"][0] for shot in plan["shot_plan"]] == [item["segment_id"] for item in segments]


@pytest.mark.parametrize(
    "segments",
    [
        [
            {"segment_id": "same", "approved_text": "一。", "narrative_slot": "hook"},
            {"segment_id": "same", "approved_text": "二。", "narrative_slot": "position"},
        ],
        [{"segment_id": "x" * 513, "approved_text": "一。", "narrative_slot": "hook"}],
        [{"segment_id": 1, "approved_text": "一。", "narrative_slot": "hook"}],
    ],
)
def test_director_plan_rejects_duplicate_or_unsafe_segment_ids(segments):
    with pytest.raises(ValueError, match="segment_id"):
        build_director_plan(
            approved_script=approved_script_for(segments),
            form_selection=selection_for("solo_talk"),
            style_selection=base_style_selection(),
            read_only_context={},
            available_assets=[],
            aligned_script_segments=segments,
        )


def test_director_plan_omits_segments_without_an_explicit_valid_slot_and_keeps_cta_as_cta():
    segments = [
        {"segment_id": "unknown", "approved_text": "无结构映射。"},
        {"segment_id": "cta", "approved_text": "领取清单。", "narrative_slot": "cta"},
    ]
    plan = build_director_plan(
        approved_script=approved_script_for(segments),
        form_selection=selection_for("onsite_case_comparison"),
        style_selection=base_style_selection(),
        read_only_context={},
        available_assets=[],
        aligned_script_segments=segments,
    )

    assert [(shot["source_segment_ids"], shot["narrative_slot"]) for shot in plan["shot_plan"]] == [(["cta"], "cta")]


def test_director_plan_numbers_only_emitted_shots_and_scene_intents_contiguously():
    segments = [
        {"segment_id": "omitted-first", "approved_text": "无结构映射一。"},
        {"segment_id": "hook", "approved_text": "开场。", "narrative_slot": "hook"},
        {"segment_id": "omitted-middle", "approved_text": "无结构映射二。", "slot": "not-a-slot"},
        {"segment_id": "cta", "approved_text": "领取清单。", "narrative_slot": "cta"},
    ]
    plan = build_director_plan(
        approved_script=approved_script_for(segments),
        form_selection=selection_for("solo_talk"),
        style_selection=base_style_selection(),
        read_only_context={},
        available_assets=[],
        aligned_script_segments=segments,
    )

    assert [shot["sequence"] for shot in plan["shot_plan"]] == [1, 2]
    assert [shot["shot_id"] for shot in plan["shot_plan"]] == ["director-shot-001", "director-shot-002"]
    assert [shot["scene_intent_id"] for shot in plan["shot_plan"]] == ["scene-001", "scene-002"]
    assert [intent["scene_intent_id"] for intent in plan["scene_intents"]] == ["scene-001", "scene-002"]


def test_director_plan_emits_form_qa_profile_and_all_payload_fingerprints():
    segments = segments_for("vlog_process")
    assets = [{"asset_id": "asset-1", "source_segment_ids": ["line-1"]}]
    plan = build_director_plan(
        approved_script=approved_script_for(segments, "sha256:stale-upstream"),
        form_selection=selection_for("vlog_process"),
        style_selection=base_style_selection(),
        read_only_context={"context_fingerprint": "sha256:context"},
        available_assets=assets,
        aligned_script_segments=segments,
    )

    assert plan["qa_profile"] == "vlog_process_v1"
    assert set(plan["source_fingerprints"]) == {
        "approved_script",
        "form_selection",
        "style_selection",
        "read_only_context",
        "available_assets",
        "aligned_script_segments",
    }
    assert plan["source_fingerprints"]["approved_script"] != "sha256:stale-upstream"
    assert all(value.startswith("sha256:") for value in plan["source_fingerprints"].values())


def test_director_plan_rejects_non_json_like_fingerprint_inputs():
    segment = {"segment_id": "line-1", "approved_text": "批准文本。", "narrative_slot": "hook"}
    with pytest.raises(ValueError, match="JSON-like"):
        build_director_plan(
            approved_script=approved_script_for([segment]),
            form_selection=selection_for("solo_talk"),
            style_selection=base_style_selection(),
            read_only_context={},
            available_assets=[{"asset_id": "asset-1", "metadata": {"unordered"}}],
            aligned_script_segments=[segment],
        )


def test_director_plan_constructs_shared_director_plan_and_shot_contract_fields():
    segments = segments_for("solo_talk")
    plan = build_director_plan(
        approved_script=approved_script_for(segments),
        form_selection=selection_for("solo_talk"),
        style_selection=base_style_selection(),
        read_only_context={},
        available_assets=[],
        aligned_script_segments=segments,
    )

    assert get_type_hints(build_director_plan)["return"] is DirectorPlan
    assert DirectorPlan.__required_keys__ <= plan.keys()
    assert plan["shots"] == plan["shot_plan"]
    assert all(DirectorPlanShot.__required_keys__ <= shot.keys() for shot in plan["shot_plan"])


def test_vlog_rejects_ai_video_as_real_process_footage():
    result = route_form_media(
        shot={"semantic_role": "real_process", "source_segment_ids": ["line-001"]},
        form_type="vlog_process",
        assets=[{"asset_id": "ai1", "kind": "ai_video"}],
        fact_asset_ids=[],
        authorization_refs=[],
    )

    assert result["asset_id"] is None
    assert result["route"] == "process_timeline_ui"
    assert result["fallback_events"][0]["reason_code"] == "real_process_asset_missing"


def test_vlog_routes_only_real_process_video_with_exact_bound_authorization():
    result = route_form_media(
        shot={"shot_id": "vlog-authorized", "semantic_role": "real_process"},
        form_type="vlog_process",
        assets=[
            {
                "asset_id": "process-1",
                "kind": "real_process_video",
                "authorization_refs": ["auth-process-1"],
            }
        ],
        fact_asset_ids=[],
        authorization_refs=["auth-process-1"],
    )

    assert result["route"] == "authorized_real_process"
    assert result["asset_id"] == "process-1"
    assert result["authorization_refs"] == ["auth-process-1"]
    assert result["fallback_events"] == []


def test_case_evidence_requires_matching_fact_asset_and_exact_authorization_binding():
    result = route_form_media(
        shot={"shot_id": "case-authorized", "semantic_role": "case_evidence", "fact_asset_id": "fact-1"},
        form_type="onsite_case_comparison",
        assets=[
            {
                "asset_id": "case-1",
                "kind": "verified_case_evidence",
                "fact_asset_id": "fact-1",
                "authorization_ref": "auth-case-1",
            },
            {
                "asset_id": "case-substring",
                "kind": "verified_case_evidence",
                "fact_asset_id": "fact-1",
                "authorization_ref": "auth-case-1-extra",
            },
        ],
        fact_asset_ids=["fact-1"],
        authorization_refs=["auth-case-1"],
    )

    assert result["route"] == "authorized_case_evidence"
    assert result["asset_id"] == "case-1"
    assert result["source_policy"] == "evidence"


def test_case_evidence_rejects_unbound_authorization_and_records_complete_fallback_event():
    result = route_form_media(
        shot={"semantic_role": "case_evidence", "fact_asset_id": "fact-1", "source_segment_ids": ["line-006"]},
        form_type="onsite_case_comparison",
        assets=[
            {
                "asset_id": "case-1",
                "kind": "verified_case_evidence",
                "fact_asset_id": "fact-1",
                "authorization_ref": "auth-case-1-extra",
            }
        ],
        fact_asset_ids=["fact-1"],
        authorization_refs=["auth-case-1"],
    )

    event = result["fallback_events"][0]
    assert result["route"] == "method_comparison_ui"
    assert result["source_policy"] == "ui_only"
    assert event["reason_code"] == "authorization_missing"
    assert event["affected_segment_ids"] == ["line-006"]
    assert {
        "event_id", "trigger", "original_plan", "fallback_plan", "source_segment_ids", "status",
        "stage", "original_route", "fallback_route", "reason_code", "explicit_fallback",
        "affected_segment_ids", "requires_user_review",
    } <= event.keys()


def test_case_evidence_slot_never_routes_to_ai_reenactment():
    result = route_form_media(
        shot={"shot_id": "case-ai", "semantic_role": "case_evidence"},
        form_type="onsite_case_comparison",
        assets=[{"asset_id": "ai1", "kind": "ai_reenactment"}],
        fact_asset_ids=["fact-1"],
        authorization_refs=[],
    )

    assert result["asset_id"] is None
    assert result["source_policy"] != "evidence"
    assert result["route"] in {"method_comparison_ui", "blocked"}


def test_ai_reenactment_is_illustration_only_with_required_disclosure():
    result = route_form_media(
        shot={"shot_id": "solo-ai", "semantic_role": "illustration"},
        form_type="solo_talk",
        assets=[{"asset_id": "ai1", "kind": "ai_reenactment"}],
        fact_asset_ids=[],
        authorization_refs=[],
    )

    assert result["route"] == "ai_reenactment_illustration"
    assert result["asset_id"] == "ai1"
    assert result["source_policy"] == "illustration_only"
    assert result["disclosure"] == "AI情境演绎"


def test_ip_qa_never_uses_media_to_generate_user_identity_chat_or_feedback():
    result = route_form_media(
        shot={"shot_id": "ip-sensitive", "semantic_role": "direct_answer"},
        form_type="ip_qa",
        assets=[{"asset_id": "feedback-1", "kind": "customer_feedback", "user_name": "某用户"}],
        fact_asset_ids=[],
        authorization_refs=[],
    )

    assert result["route"] == "qa_outline_ui"
    assert result["asset_id"] is None
    assert result["source_policy"] == "ui_only"
    assert result["fallback_events"][0]["reason_code"] == "ip_qa_media_identity_or_feedback_disallowed"


def test_missing_safe_ui_and_clean_talking_head_blocks_with_an_explicit_fallback():
    result = route_form_media(
        shot={
            "shot_id": "vlog-blocked",
            "semantic_role": "real_process",
            "ui_available": False,
            "clean_talking_head_available": False,
        },
        form_type="vlog_process",
        assets=[],
        fact_asset_ids=[],
        authorization_refs=[],
    )

    assert result["route"] == "blocked"
    assert result["paid_call"] is None
    assert result["fallback_events"][0]["explicit_fallback"] is True


def test_case_evidence_without_a_shot_fact_asset_id_falls_back_even_when_an_asset_is_authorized():
    result = route_form_media(
        shot={"shot_id": "case-missing-fact", "semantic_role": "case_evidence"},
        form_type="onsite_case_comparison",
        assets=[
            {
                "asset_id": "case-1",
                "kind": "verified_case_evidence",
                "fact_asset_id": "fact-1",
                "authorization_ref": "auth-case-1",
            }
        ],
        fact_asset_ids=["fact-1"],
        authorization_refs=["auth-case-1"],
    )

    assert result["route"] == "method_comparison_ui"
    assert result["fallback_events"][0]["reason_code"] == "shot_fact_asset_id_missing"


@pytest.mark.parametrize(
    "asset",
    [
        {"asset_id": "ai-missing-policy", "kind": "ai_reenactment"},
        {
            "asset_id": "ai-nested-chat",
            "kind": "ai_reenactment",
            "content_policy": {
                "no_fabricated_identity": True,
                "no_fabricated_chat": True,
                "no_fabricated_feedback": True,
            },
            "metadata": {"prompt": "生成客户聊天反馈截图"},
        },
    ],
)
def test_ip_qa_rejects_ai_illustration_without_a_safe_structured_content_policy(asset):
    result = route_form_media(
        shot={"shot_id": "ip-ai-policy", "semantic_role": "illustration"},
        form_type="ip_qa",
        assets=[asset],
        fact_asset_ids=[],
        authorization_refs=[],
    )

    assert result["route"] == "qa_outline_ui"
    assert result["asset_id"] is None
    assert result["fallback_events"][0]["reason_code"] == "ip_qa_ai_content_policy_unsafe"


def test_ip_qa_real_question_card_requires_an_explicit_question_source_policy():
    result = route_form_media(
        shot={"shot_id": "ip-question-missing", "semantic_role": "question_hook"},
        form_type="ip_qa",
        assets=[{"asset_id": "question-1", "kind": "real_question_card"}],
        fact_asset_ids=[],
        authorization_refs=[],
    )

    assert result["route"] == "qa_outline_ui"
    assert result["fallback_events"][0]["reason_code"] == "ip_qa_question_source_policy_missing"


@pytest.mark.parametrize(
    ("form_type", "semantic_role", "asset"),
    [
        (
            "vlog_process",
            "real_process",
            {"kind": "real_process_video", "authorization_ref": "auth-process-1"},
        ),
        (
            "onsite_case_comparison",
            "case_evidence",
            {
                "kind": "verified_case_evidence",
                "fact_asset_id": "fact-1",
                "authorization_ref": "auth-case-1",
            },
        ),
    ],
)
def test_authorized_media_routes_reject_assets_without_a_nonempty_asset_id(form_type, semantic_role, asset):
    shot = {"shot_id": f"asset-id-{form_type}", "semantic_role": semantic_role}
    if semantic_role == "case_evidence":
        shot["fact_asset_id"] = "fact-1"
    result = route_form_media(
        shot=shot,
        form_type=form_type,
        assets=[asset],
        fact_asset_ids=["fact-1"],
        authorization_refs=["auth-process-1", "auth-case-1"],
    )

    assert result["asset_id"] is None
    assert result["route"] in {"process_timeline_ui", "method_comparison_ui"}
    assert result["fallback_events"]


def test_ip_qa_unsafe_media_respects_availability_and_can_block():
    result = route_form_media(
        shot={
            "shot_id": "ip-unsafe-blocked",
            "semantic_role": "illustration",
            "ui_available": False,
            "clean_talking_head_available": False,
        },
        form_type="ip_qa",
        assets=[{"asset_id": "ai-unsafe", "kind": "ai_reenactment"}],
        fact_asset_ids=[],
        authorization_refs=[],
    )

    assert result["route"] == "blocked"
    assert result["fallback_events"][0]["status"] == "blocked"


def test_fallback_event_id_is_stable_and_distinguishes_shots_and_reasons():
    missing_fact_shot = {"shot_id": "shot-1", "semantic_role": "case_evidence", "source_segment_ids": ["line-1"]}
    first = route_form_media(
        shot=missing_fact_shot,
        form_type="onsite_case_comparison",
        assets=[],
        fact_asset_ids=["fact-1"],
        authorization_refs=[],
    )
    repeated = route_form_media(
        shot=missing_fact_shot,
        form_type="onsite_case_comparison",
        assets=[],
        fact_asset_ids=["fact-1"],
        authorization_refs=[],
    )
    authorization_missing = route_form_media(
        shot={"shot_id": "shot-1", "semantic_role": "case_evidence", "fact_asset_id": "fact-1", "source_segment_ids": ["line-1"]},
        form_type="onsite_case_comparison",
        assets=[{"asset_id": "case-1", "kind": "verified_case_evidence", "fact_asset_id": "fact-1"}],
        fact_asset_ids=["fact-1"],
        authorization_refs=[],
    )
    different_shot = route_form_media(
        shot={"shot_id": "shot-2", "semantic_role": "case_evidence", "source_segment_ids": ["line-1"]},
        form_type="onsite_case_comparison",
        assets=[],
        fact_asset_ids=["fact-1"],
        authorization_refs=[],
    )

    assert first["fallback_events"][0]["event_id"] == repeated["fallback_events"][0]["event_id"]
    assert first["fallback_events"][0]["event_id"] != authorization_missing["fallback_events"][0]["event_id"]
    assert first["fallback_events"][0]["event_id"] != different_shot["fallback_events"][0]["event_id"]


def test_route_form_media_requires_a_stable_shot_or_source_segment_identity():
    with pytest.raises(ValueError, match="shot_identity_required"):
        route_form_media(
            shot={"semantic_role": "case_evidence"},
            form_type="onsite_case_comparison",
            assets=[],
            fact_asset_ids=[],
            authorization_refs=[],
        )


def test_fallback_event_id_is_idempotent_for_a_segment_identity_and_distinguishes_segments():
    def fallback_for(segment_id):
        return route_form_media(
            shot={"semantic_role": "case_evidence", "source_segment_ids": [segment_id]},
            form_type="onsite_case_comparison",
            assets=[],
            fact_asset_ids=[],
            authorization_refs=[],
        )["fallback_events"][0]["event_id"]

    assert fallback_for("line-1") == fallback_for("line-1")
    assert fallback_for("line-1") != fallback_for("line-2")


@pytest.mark.parametrize("policy", ["fabricated_customer", "confirmed_faq_typo", "editorial_promtp", "unknown"])
def test_ip_qa_question_source_policy_rejects_unknown_or_fabricated_values(policy):
    result = route_form_media(
        shot={"shot_id": "question-shot", "semantic_role": "question_hook"},
        form_type="ip_qa",
        assets=[
            {
                "asset_id": "question-card",
                "kind": "real_question_card",
                "question_source_policy": policy,
            }
        ],
        fact_asset_ids=[],
        authorization_refs=[],
    )

    assert result["route"] == "qa_outline_ui"
    assert result["fallback_events"][0]["reason_code"] == "ip_qa_question_source_policy_unsafe"


@pytest.mark.parametrize("policy", ["confirmed_faq", "editorial_prompt"])
def test_ip_qa_question_source_policy_accepts_confirmed_or_editorial_sources(policy):
    result = route_form_media(
        shot={"shot_id": "question-shot", "semantic_role": "question_hook"},
        form_type="ip_qa",
        assets=[
            {
                "asset_id": "question-card",
                "kind": "real_question_card",
                "question_source_policy": policy,
            }
        ],
        fact_asset_ids=[],
        authorization_refs=[],
    )

    assert result["fallback_events"] == []


@pytest.mark.parametrize(
    ("asset_refs", "current_refs"),
    [([], ["auth-question-1"]), (["auth-question-1"], []), (["auth-question-1-extra"], ["auth-question-1"])],
)
def test_ip_qa_verified_user_question_requires_an_exact_asset_and_current_authorization_binding(asset_refs, current_refs):
    result = route_form_media(
        shot={"shot_id": "question-shot", "semantic_role": "question_hook"},
        form_type="ip_qa",
        assets=[
            {
                "asset_id": "question-card",
                "kind": "real_question_card",
                "question_source_policy": "verified_user_question",
                "question_source_ref": "auth-question-1",
                "authorization_refs": asset_refs,
            }
        ],
        fact_asset_ids=[],
        authorization_refs=current_refs,
    )

    assert result["route"] == "qa_outline_ui"
    assert result["fallback_events"][0]["reason_code"] == "ip_qa_question_source_policy_unsafe"


def test_ip_qa_verified_user_question_accepts_an_exact_asset_and_current_authorization_binding():
    result = route_form_media(
        shot={"shot_id": "question-shot", "semantic_role": "question_hook"},
        form_type="ip_qa",
        assets=[
            {
                "asset_id": "question-card",
                "kind": "real_question_card",
                "question_source_policy": "verified_user_question",
                "question_source_ref": "auth-question-1",
                "authorization_refs": ["auth-question-1"],
            }
        ],
        fact_asset_ids=[],
        authorization_refs=["auth-question-1"],
    )

    assert result["fallback_events"] == []


def test_route_form_media_rejects_whitespace_only_source_segment_identity():
    with pytest.raises(ValueError, match="shot_identity_required"):
        route_form_media(
            shot={"semantic_role": "case_evidence", "source_segment_ids": ["   ", "\t"]},
            form_type="onsite_case_comparison",
            assets=[],
            fact_asset_ids=[],
            authorization_refs=[],
        )


@pytest.mark.parametrize(
    ("source_ref", "asset_refs", "current_refs"),
    [
        ("   ", ["   "], ["   "]),
        ("auth-question-1", ["   "], ["auth-question-1"]),
        ("auth-question-1", ["auth-question-1"], ["   "]),
    ],
)
def test_verified_user_question_rejects_blank_source_or_authorization_refs(source_ref, asset_refs, current_refs):
    result = route_form_media(
        shot={"shot_id": "question-blank-ref", "semantic_role": "question_hook"},
        form_type="ip_qa",
        assets=[
            {
                "asset_id": "question-card",
                "kind": "real_question_card",
                "question_source_policy": "verified_user_question",
                "question_source_ref": source_ref,
                "authorization_refs": asset_refs,
            }
        ],
        fact_asset_ids=[],
        authorization_refs=current_refs,
    )

    assert result["route"] == "qa_outline_ui"
    assert result["fallback_events"][0]["reason_code"] == "ip_qa_question_source_policy_unsafe"


def test_trimmed_nonblank_ids_and_refs_are_the_only_values_used_for_routing_and_events():
    result = route_form_media(
        shot={"semantic_role": "real_process", "source_segment_ids": ["  ", " line-1 ", "\t", "line-2"]},
        form_type="vlog_process",
        assets=[
            {
                "asset_id": " process-1 ",
                "kind": "real_process_video",
                "authorization_refs": [" ", " auth-process-1 ", ""],
            }
        ],
        fact_asset_ids=[],
        authorization_refs=["\t", "auth-process-1", " "],
    )

    assert result["asset_id"] == "process-1"
    assert result["authorization_refs"] == ["auth-process-1"]

    def fallback_event_id(segment_id):
        return route_form_media(
            shot={"semantic_role": "case_evidence", "source_segment_ids": [" ", segment_id]},
            form_type="onsite_case_comparison",
            assets=[],
            fact_asset_ids=[],
            authorization_refs=[],
        )["fallback_events"][0]["event_id"]

    assert fallback_event_id(" line-1 ") == fallback_event_id("line-1")
