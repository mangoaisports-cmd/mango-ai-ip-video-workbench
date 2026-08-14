import json
from typing import get_type_hints

import pytest

from app.form_contracts import (
    AssetCompatibility,
    BlockedFormSelectionError,
    DirectorPlan,
    EstimatedCost,
    FallbackEvent,
    FormCandidate,
    FormContractError,
    FormQAReport,
    FormSelection,
    MissingFallbackRecordError,
    PresentationModeOption,
    StaleFormSelectionError,
)


def test_form_candidate_contract_contains_all_cross_module_fields():
    assert set(get_type_hints(FormCandidate)) == {
        "form_id", "form_type", "form_version", "display_name", "summary",
        "recommended", "score", "recommendation_reasons",
        "applicable_when", "not_applicable_when", "presentation_modes",
        "required_assets", "missing_assets", "truth_requirements",
        "authorization_requirements", "authorization_risk",
        "estimated_cost", "estimated_duration_minutes", "preview_plan",
        "fallback_plan", "qa_standard", "risk_flags", "blocked",
        "block_reasons",
    }


def _round_trip(value):
    encoded = json.dumps(value)
    return json.loads(encoded)


def test_every_shared_contract_round_trips_with_stable_keys():
    presentation_mode = {
        "mode": "human",
        "label": "真人出镜",
        "advantages": ["自然"],
        "limitations": [],
        "required_assets": [],
        "available": True,
    }
    estimated_cost = {
        "currency": "CNY",
        "amount": 100.0,
        "breakdown": {"shooting": 100.0},
        "assumptions": ["单人拍摄"],
    }
    candidate = {
        "form_id": "solo-001",
        "form_type": "solo_talk",
        "form_version": "1.0",
        "display_name": "单人讲述",
        "summary": "单人正面表达",
        "recommended": True,
        "score": 0.9,
        "recommendation_reasons": ["素材充分"],
        "applicable_when": ["有明确讲述者"],
        "not_applicable_when": [],
        "presentation_modes": [presentation_mode],
        "required_assets": [],
        "missing_assets": [],
        "truth_requirements": ["事实可核验"],
        "authorization_requirements": [],
        "authorization_risk": "low",
        "estimated_cost": estimated_cost,
        "estimated_duration_minutes": 3,
        "preview_plan": "先展示冲突",
        "fallback_plan": "改为旁白",
        "qa_standard": ["无未经授权素材"],
        "risk_flags": [],
        "blocked": False,
        "block_reasons": [],
    }
    selection = {
        "form_id": "solo-001",
        "form_version": "1.0",
        "selected_at": "2026-07-30T00:00:00Z",
        "selected_by": "planner",
        "rationale": "最适合当前素材",
    }
    shot = {
        "shot_id": "s1",
        "sequence": 1,
        "description": "开场",
        "source_segment_ids": ["seg-1"],
        "presentation_mode": "human",
        "required_assets": [],
        "fallback": "使用字幕",
    }
    director_plan = {
        "form_id": "solo-001",
        "form_version": "1.0",
        "shots": [shot],
        "voiceover": [],
        "on_screen_text": [],
        "fallback_events": [],
    }
    fallback_event = {
        "event_id": "fb1",
        "trigger": "缺少现场画面",
        "original_plan": "现场拍摄",
        "fallback_plan": "使用授权图片",
        "source_segment_ids": ["seg-1"],
        "status": "ready",
    }
    asset_compatibility = {
        "asset_id": "asset-1",
        "asset_type": "image",
        "compatible": True,
        "supported_form_ids": ["solo-001"],
        "incompatibility_reasons": [],
        "authorization_status": "verified",
    }
    qa_report = {
        "form_id": "solo-001",
        "form_version": "1.0",
        "passed": True,
        "checks": [{"name": "授权", "passed": True, "details": "已核验"}],
        "blocking_issues": [],
        "warnings": [],
    }

    values = {
        FormCandidate: candidate,
        PresentationModeOption: presentation_mode,
        EstimatedCost: estimated_cost,
        FormSelection: selection,
        DirectorPlan: director_plan,
        FallbackEvent: fallback_event,
        AssetCompatibility: asset_compatibility,
        FormQAReport: qa_report,
    }
    for contract, value in values.items():
        result = _round_trip(value)
        assert set(result) == set(get_type_hints(contract))

    assert set(shot) >= {"source_segment_ids"}


def test_domain_exceptions_share_form_contract_error():
    assert issubclass(StaleFormSelectionError, FormContractError)
    assert issubclass(BlockedFormSelectionError, FormContractError)
    assert issubclass(MissingFallbackRecordError, FormContractError)
