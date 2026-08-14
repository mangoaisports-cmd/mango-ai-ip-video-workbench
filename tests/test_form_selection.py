import pytest

from app.form_selection import (
    build_form_candidates,
    build_form_preview,
    validate_form_selection,
)
from app.ip_memory_hashing import profile_snapshot_sha256
from app.style_selection import build_style_candidates


def frozen_profile_context(**overrides):
    snapshot_body = {
        "profile_snapshot_id": "snapshot-a",
        "job_id": "job-a",
        "ip_id": "ip-a",
        "content_lane_id": "lane-a",
    }
    snapshot = {
        **snapshot_body,
        "profile_snapshot_sha256": profile_snapshot_sha256(snapshot_body),
    }
    context = {
        **{key: snapshot[key] for key in (
            "profile_snapshot_id", "profile_snapshot_sha256", "ip_id", "content_lane_id"
        )},
        "owning_one_click_job": {"job_id": "job-a", **{
            key: snapshot[key] for key in (
                "profile_snapshot_id", "profile_snapshot_sha256", "ip_id", "content_lane_id"
            )
        }},
        "frozen_profile_snapshot": dict(snapshot),
    }
    context.update(overrides)
    return context


def build_bound_form_candidates(context):
    return build_form_candidates(frozen_profile_context(**context))


def base_style_context():
    return {
        "copy_package": {
            "title": "知识教程：三个常见问题",
            "short_script": "回答三个常见问题。",
        },
        "benchmark_analysis": {},
        "material_summary": {},
    }


def build_styles(context):
    return build_style_candidates(
        context["copy_package"],
        context["benchmark_analysis"],
        context["material_summary"],
    )


def canonical_form_selection(form_type, presentation_mode):
    return {
        "form_id": f"{form_type}:1.0.0:sha256:test",
        "form_type": form_type,
        "form_version": "1.0.0",
        "presentation_mode": presentation_mode,
        "selected_at": "2026-08-01T00:00:00+08:00",
        "selected_by": "user",
        "rationale": "测试用已确认表现形式",
    }


BASELINE_STYLE_CANDIDATE_KEYS = {
    "style_id",
    "style_version",
    "name_zh",
    "summary",
    "suitable_for",
    "editing_features",
    "capabilities",
    "estimated_minutes",
    "paid_services",
    "parameters",
    "recommended",
    "recommendation_reason",
    "score",
    "primary_renderer",
    "preview_state",
}


def test_style_ranking_ip_qa_promotes_styles_with_question_card_support():
    context = base_style_context()
    context["material_summary"].update({
        "form_selection": canonical_form_selection("ip_qa", "hybrid"),
    })

    styles = build_styles(context)

    assert styles[0]["style_id"] == "dense_ip_talk"
    assert "形式适配" in styles[0]["recommendation_reason"]


def test_style_ranking_vlog_does_not_promote_faceless_explainer_over_real_footage_style():
    context = base_style_context()
    context["material_summary"].update({
        "form_selection": canonical_form_selection("vlog_process", "human"),
        "assets": [{"kind": "real_process_video"}],
    })

    styles = build_styles(context)

    assert styles[0]["style_id"] != "faceless_explainer"


def test_style_ranking_uses_only_verified_nested_form_selection():
    context = base_style_context()
    context["copy_package"].update({
        "form_type": "vlog_process",
        "presentation_mode": "human",
    })
    context["benchmark_analysis"].update({
        "form_type": "vlog_process",
        "presentation_mode": "human",
    })
    context["material_summary"]["form_selection"] = canonical_form_selection(
        "ip_qa", "hybrid"
    )

    styles = build_styles(context)

    assert styles[0]["style_id"] == "dense_ip_talk"
    assert "支持问题卡" in styles[0]["recommendation_reason"]


def test_style_ranking_without_verified_form_selection_preserves_old_behavior():
    context = base_style_context()
    context["copy_package"].update({
        "form_type": "ip_qa",
        "presentation_mode": "hybrid",
    })

    styles = build_styles(context)

    assert styles[0]["style_id"] == "faceless_explainer"
    assert "形式适配" not in styles[0]["recommendation_reason"]


def test_style_candidates_keep_task_baseline_public_key_set():
    styles = build_styles(base_style_context())

    assert all(set(style) == BASELINE_STYLE_CANDIDATE_KEYS for style in styles)


def test_style_ranking_rejects_missing_or_invalid_canonical_form_enums():
    for form_selection in (
        {"form_type": "ip_qa"},
        canonical_form_selection("unsupported_form", "hybrid"),
        canonical_form_selection("vlog_process", "unsupported_mode"),
    ):
        context = base_style_context()
        context["material_summary"]["form_selection"] = form_selection

        styles = build_styles(context)

        assert styles[0]["style_id"] == "faceless_explainer"
        assert "形式适配" not in styles[0]["recommendation_reason"]


def test_build_form_candidates_returns_complete_four_form_catalog():
    candidates = build_bound_form_candidates({
        "approved_script": {"text": "三个常见问题"},
        "available_assets": [],
        "fact_asset_ids": [],
        "authorization_refs": [],
        "budget_ceiling": 20,
    })

    assert {item["form_type"] for item in candidates} == {
        "solo_talk",
        "ip_qa",
        "vlog_process",
        "onsite_case_comparison",
    }
    required = {
        "form_id", "form_type", "form_version", "display_name", "summary",
        "recommended", "score", "recommendation_reasons",
        "applicable_when", "not_applicable_when", "presentation_modes",
        "required_assets", "missing_assets", "truth_requirements",
        "authorization_requirements", "authorization_risk", "estimated_cost",
        "estimated_duration_minutes", "preview_plan", "fallback_plan",
        "qa_standard", "risk_flags", "blocked", "block_reasons",
    }
    assert all(required <= set(item) for item in candidates)


def test_form_candidates_reject_missing_profile_snapshot() -> None:
    with pytest.raises(ValueError, match="profile_snapshot_required"):
        build_form_candidates({
            "approved_script": {"text": "三个常见问题"},
            "available_assets": [],
        })


def test_form_candidates_fail_closed_when_frozen_snapshot_binding_is_tampered() -> None:
    context = frozen_profile_context(
        approved_script={"text": "三个常见问题"},
        frozen_profile_snapshot={
            "profile_snapshot_id": "snapshot-a",
            "profile_snapshot_sha256": "b" * 64,
            "ip_id": "ip-a",
            "content_lane_id": "lane-a",
        },
    )

    with pytest.raises(ValueError, match="profile_snapshot_tampered"):
        build_form_candidates(context)


def test_form_candidates_accept_a_verified_historical_snapshot() -> None:
    historical_body = {
        "profile_snapshot_id": "snapshot-a",
        "job_id": "original-job",
        "ip_id": "ip-a",
        "content_lane_id": "lane-a",
    }
    context = frozen_profile_context(
        approved_script={"text": "三个常见问题"},
        profile_snapshot_sha256=profile_snapshot_sha256(historical_body),
        owning_one_click_job={
            "job_id": "rerun-job",
            "profile_snapshot_id": "snapshot-a",
            "profile_snapshot_sha256": profile_snapshot_sha256(historical_body),
            "ip_id": "ip-a",
            "content_lane_id": "lane-a",
        },
        frozen_profile_snapshot={
            **historical_body,
            "profile_snapshot_sha256": profile_snapshot_sha256(historical_body),
        },
    )

    candidates = build_form_candidates(context)

    assert candidates[0]["profile_snapshot_id"] == "snapshot-a"


def test_real_process_assets_make_vlog_rank_above_solo_talk():
    candidates = build_bound_form_candidates({
        "approved_script": {"text": "今天记录从打样到质检的全过程"},
        "available_assets": [
            {
                "asset_id": "a1",
                "kind": "real_process_video",
                "authorized": True,
                "authorization_ref": "auth-location-1",
            }
        ],
        "fact_asset_ids": [],
        "authorization_refs": ["auth-location-1"],
    })
    ranked = [item["form_type"] for item in candidates if not item["blocked"]]
    assert ranked.index("vlog_process") < ranked.index("solo_talk")


def test_case_comparison_is_blocked_without_facts_and_authorization():
    candidates = build_bound_form_candidates({
        "approved_script": {"text": "客户使用前后效果对比"},
        "available_assets": [],
        "fact_asset_ids": [],
        "authorization_refs": [],
    })
    case = next(
        item for item in candidates
        if item["form_type"] == "onsite_case_comparison"
    )
    assert case["blocked"] is True
    assert "fact_assets_required" in case["block_reasons"]
    assert "authorization_required" in case["block_reasons"]


def test_real_process_claim_is_blocked_when_the_available_footage_is_unauthorized():
    candidates = build_bound_form_candidates({
        "approved_script": {"text": "真实生产全过程"},
        "available_assets": [
            {"asset_id": "a1", "kind": "real_process_video", "authorized": False}
        ],
        "authorization_refs": [],
    })
    vlog = next(item for item in candidates if item["form_type"] == "vlog_process")
    assert vlog["blocked"] is True
    assert "authorization_required" in vlog["block_reasons"]
    assert vlog["authorization_risk"] == "blocked"


def test_vlog_rejects_pure_digital_human_for_real_process_claim():
    context = frozen_profile_context(**{
        "script_fingerprint": "sha256:one",
        "content_revision": 1,
        "approved_script": {"text": "真实生产全过程"},
        "available_assets": [
            {
                "asset_id": "a1",
                "kind": "real_process_video",
                "authorized": True,
                "authorization_ref": "auth-location-1",
            }
        ],
        "authorization_refs": ["auth-location-1"],
        "fact_asset_ids": [],
    })
    candidates = build_bound_form_candidates(context)
    result = validate_form_selection({
        "form_type": "vlog_process",
        "form_version": "1.0.0",
        "presentation_mode": "digital_human",
        "script_fingerprint": "sha256:one",
        "content_revision": 1,
        "accepted_cost_ceiling": 100,
    }, candidates, context)
    assert result["valid"] is False
    assert result["error_code"] == "presentation_mode_not_allowed"


def test_already_authorized_process_assets_have_low_authorization_risk():
    candidates = build_bound_form_candidates({
        "approved_script": {"text": "记录生产过程"},
        "available_assets": [
            {
                "asset_id": "a1",
                "kind": "real_process_video",
                "authorized": True,
                "authorization_ref": "auth-process-1",
            }
        ],
        "authorization_refs": ["auth-process-1"],
    })
    vlog = next(item for item in candidates if item["form_type"] == "vlog_process")
    assert vlog["authorization_risk"] == "low"


def test_selection_checks_staleness_budget_and_preview_is_local_only():
    context = frozen_profile_context(**{
        "script_fingerprint": "sha256:one",
        "content_revision": 2,
        "approved_script": {"text": "三个常见问题"},
        "available_assets": [
            {
                "asset_id": "a1",
                "kind": "real_presenter_footage",
                "authorized": True,
                "authorization_ref": "auth-presenter-1",
            }
        ],
        "authorization_refs": ["auth-presenter-1"],
    })
    candidates = build_bound_form_candidates(context)
    solo = next(item for item in candidates if item["form_type"] == "solo_talk")
    selection = {
        "form_type": "solo_talk",
        "form_version": "1.0.0",
        "presentation_mode": "human",
        "script_fingerprint": "sha256:one",
        "content_revision": 2,
        "accepted_cost_ceiling": 100,
    }
    assert validate_form_selection(selection, candidates, context)["valid"] is True
    stale = {**selection, "script_fingerprint": "sha256:stale"}
    assert validate_form_selection(stale, candidates, context)["error_code"] == "stale_script_fingerprint"
    underfunded = {**selection, "accepted_cost_ceiling": 0}
    assert validate_form_selection(underfunded, candidates, context)["error_code"] == "insufficient_cost_ceiling"
    preview = build_form_preview(solo, context)
    assert preview["local_only"] is True
    assert preview["resolution"] == "low"
    assert preview["paid_calls"] == []


def test_unsupported_frozen_real_process_claim_blocks_every_form():
    candidates = build_bound_form_candidates({
        "approved_script": {"text": "真实生产全过程"},
        "available_assets": [],
        "fact_asset_ids": [],
        "authorization_refs": [],
    })
    assert all(candidate["blocked"] for candidate in candidates)
    assert all(
        "approved_script_claim_unsupported" in candidate["block_reasons"]
        for candidate in candidates
    )


def test_validation_rebuilds_candidates_against_current_context():
    original_context = frozen_profile_context(**{
        "script_fingerprint": "sha256:stable",
        "content_revision": 1,
        "approved_script": {"text": "真实生产全过程"},
        "available_assets": [{
            "asset_id": "p1",
            "kind": "real_process_video",
            "authorized": True,
            "authorization_ref": "auth-location-1",
        }],
        "authorization_refs": ["auth-location-1"],
    })
    stale_candidates = build_bound_form_candidates(original_context)
    current_context = {**original_context, "available_assets": [], "authorization_refs": []}
    result = validate_form_selection({
        "form_type": "vlog_process",
        "form_version": "1.0.0",
        "presentation_mode": "human",
        "script_fingerprint": "sha256:stable",
        "content_revision": 1,
        "accepted_cost_ceiling": 100,
    }, stale_candidates, current_context)
    assert result["valid"] is False
    assert result["error_code"] == "form_blocked"


def test_unrelated_authorization_reference_cannot_authorize_process_footage():
    candidates = build_bound_form_candidates({
        "approved_script": {"text": "真实生产全过程"},
        "available_assets": [
            {"asset_id": "p1", "kind": "real_process_video", "authorized": False}
        ],
        "authorization_refs": ["unrelated-policy-reference"],
    })
    vlog = next(item for item in candidates if item["form_type"] == "vlog_process")
    assert vlog["blocked"] is True
    assert "authorization_required" in vlog["block_reasons"]


def test_opaque_voice_named_reference_cannot_enable_digital_human():
    candidates = build_bound_form_candidates({
        "approved_script": {"text": "三个常见问题"},
        "authorization_refs": ["voice-policy"],
    })
    solo = next(item for item in candidates if item["form_type"] == "solo_talk")
    modes = {option["mode"]: option["available"] for option in solo["presentation_modes"]}
    assert modes["digital_human"] is False
    assert modes["hybrid"] is False


def test_fully_bound_case_authorizations_are_low_risk_not_catalog_high():
    candidates = build_bound_form_candidates({
        "approved_script": {"text": "客户使用前后效果对比"},
        "available_assets": [{
            "asset_id": "case-1",
            "kind": "verified_case_evidence",
            "authorized": True,
            "authorization_refs": ["auth-subject-1", "auth-location-1"],
        }],
        "fact_asset_ids": ["case-1"],
        "authorization_refs": ["auth-subject-1", "auth-location-1"],
    })
    case = next(item for item in candidates if item["form_type"] == "onsite_case_comparison")
    assert case["blocked"] is False
    assert case["authorization_risk"] == "low"


def test_non_numeric_cost_ceiling_is_a_deterministic_invalid_selection():
    context = frozen_profile_context(**{
        "script_fingerprint": "sha256:one",
        "content_revision": 2,
        "approved_script": {"text": "三个常见问题"},
        "available_assets": [
            {
                "asset_id": "a1",
                "kind": "real_presenter_footage",
                "authorized": True,
                "authorization_ref": "auth-presenter-1",
            }
        ],
        "authorization_refs": ["auth-presenter-1"],
    })
    candidates = build_bound_form_candidates(context)
    result = validate_form_selection({
        "form_type": "solo_talk",
        "form_version": "1.0.0",
        "presentation_mode": "human",
        "script_fingerprint": "sha256:one",
        "content_revision": 2,
        "accepted_cost_ceiling": None,
    }, candidates, context)
    assert result == {"valid": False, "error_code": "invalid_cost_ceiling"}
