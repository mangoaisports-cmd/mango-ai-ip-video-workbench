"""Local, deterministic selection of a production form for one video."""

from __future__ import annotations

from hashlib import sha256
from math import isfinite
from typing import Any, cast

from app.form_contracts import FormCandidate, PresentationModeOption
from app.ip_memory_hashing import profile_snapshot_sha256


FORM_TYPES = (
    "solo_talk",
    "ip_qa",
    "vlog_process",
    "onsite_case_comparison",
)
PRESENTATION_MODES = ("human", "digital_human", "hybrid")
FORM_VERSION = "1.0.0"
SCORE_WEIGHTS = {
    "script_structure": 25,
    "asset_match": 20,
    "truth_completeness": 20,
    "authorization_completeness": 15,
    "content_role_match": 10,
    "budget_and_timing": 10,
}

_RISK_ORDER = {"low": 0, "medium": 1, "high": 2, "blocked": 3}
_CATALOG: dict[str, dict[str, Any]] = {
    "solo_talk": {
        "display_name": "单人讲述",
        "summary": "由真人或获授权的数字人清晰讲解核心观点。",
        "required_assets": [],
        "truth_requirements": ["所有事实性表达必须来自已批准脚本或事实资产"],
        "authorization_requirements": [],
        "cost": 12.0,
        "duration": 30,
        "applicable_when": ["需要快速解释单一观点", "没有必须展示的现场过程"],
        "not_applicable_when": ["脚本承诺展示真实过程或个案前后对比"],
    },
    "ip_qa": {
        "display_name": "IP 问答",
        "summary": "以问题和回答组织已批准的知识表达。",
        "required_assets": [],
        "truth_requirements": ["问题答案必须能追溯至已批准脚本或事实资产"],
        "authorization_requirements": [],
        "cost": 16.0,
        "duration": 40,
        "applicable_when": ["脚本包含常见问题、疑问或分点回答"],
        "not_applicable_when": ["必须以真实过程画面证明结论"],
    },
    "vlog_process": {
        "display_name": "过程 Vlog",
        "summary": "用获得授权的真实过程素材记录步骤和结果。",
        "required_assets": ["real_process_video"],
        "truth_requirements": ["真实过程主张必须由真实过程素材支撑"],
        "authorization_requirements": ["location_authorization"],
        "cost": 18.0,
        "duration": 60,
        "applicable_when": ["脚本要记录制作、服务或生产过程"],
        "not_applicable_when": ["没有可用的真实过程证据"],
    },
    "onsite_case_comparison": {
        "display_name": "现场案例对比",
        "summary": "以已核验的现场案例和事实资产呈现对比。",
        "required_assets": ["verified_case_evidence"],
        "truth_requirements": ["前后对比必须由可核验事实资产支撑", "不得夸大个案效果"],
        "authorization_requirements": [
            "case_subject_authorization",
            "location_authorization",
        ],
        "cost": 20.0,
        "duration": 75,
        "applicable_when": ["脚本包含客户案例、现场证据或前后对比"],
        "not_applicable_when": ["没有事实资产或个案授权"],
    },
}


_PROFILE_BINDING_FIELDS = (
    "profile_snapshot_id",
    "profile_snapshot_sha256",
    "ip_id",
    "content_lane_id",
)


def _required_profile_binding(context: dict[str, Any]) -> dict[str, str]:
    binding = {
        field: str(context.get(field) or "").strip()
        for field in _PROFILE_BINDING_FIELDS
    }
    if not all(binding.values()):
        raise ValueError("profile_snapshot_required")
    return binding


def _verify_profile_snapshot_binding(context: dict[str, Any]) -> dict[str, str]:
    """Fail closed unless the form context matches its job and frozen artifact."""

    binding = _required_profile_binding(context)
    owner = context.get("owning_one_click_job")
    artifact = context.get("frozen_profile_snapshot")
    if not isinstance(owner, dict) or not isinstance(artifact, dict):
        raise ValueError("profile_snapshot_required")
    if any(str(owner.get(field) or "").strip() != binding[field] for field in _PROFILE_BINDING_FIELDS):
        raise ValueError("profile_snapshot_mismatch")
    if any(str(artifact.get(field) or "").strip() != binding[field] for field in _PROFILE_BINDING_FIELDS):
        raise ValueError("profile_snapshot_tampered")
    body = {key: value for key, value in artifact.items() if key != "profile_snapshot_sha256"}
    if binding["profile_snapshot_sha256"] != profile_snapshot_sha256(body):
        raise ValueError("profile_snapshot_tampered")
    return binding


def _script_text(context: dict[str, Any]) -> str:
    return str(context.get("approved_script", {}).get("text", "")).lower()


def _script_fingerprint(context: dict[str, Any]) -> str:
    explicit = context.get("script_fingerprint")
    if explicit:
        return str(explicit)
    return "sha256:" + sha256(_script_text(context).encode("utf-8")).hexdigest()


def _assets(context: dict[str, Any]) -> list[dict[str, Any]]:
    return [asset for asset in context.get("available_assets", []) if isinstance(asset, dict)]


def _bound_authorization_refs(asset: dict[str, Any], context: dict[str, Any]) -> set[str]:
    """Return only explicit asset-to-context authorization bindings."""
    if asset.get("authorized") is not True:
        return set()
    context_refs = {ref for ref in context.get("authorization_refs", []) if isinstance(ref, str)}
    asset_refs: set[str] = set()
    if isinstance(asset.get("authorization_ref"), str):
        asset_refs.add(asset["authorization_ref"])
    if isinstance(asset.get("authorization_refs"), list):
        asset_refs.update(ref for ref in asset["authorization_refs"] if isinstance(ref, str))
    return context_refs & asset_refs


def _has_asset(context: dict[str, Any], kind: str, *, authorized_only: bool = False) -> bool:
    return any(
        asset.get("kind") == kind
        and (not authorized_only or bool(_bound_authorization_refs(asset, context)))
        for asset in _assets(context)
    )


def _claims_real_process(context: dict[str, Any]) -> bool:
    text = _script_text(context)
    return any(token in text for token in ("真实", "全过程", "过程", "生产", "制作", "打样", "质检", "现场"))


def _claims_case_comparison(context: dict[str, Any]) -> bool:
    text = _script_text(context)
    return any(token in text for token in ("客户", "案例", "对比", "前后", "效果"))


def _has_likeness_or_voice_authorization(context: dict[str, Any]) -> bool:
    subject = context.get("digital_human_subject")
    if not isinstance(subject, str) or not subject:
        return False
    for asset in _assets(context):
        if asset.get("kind") not in {
            "digital_human_authorization",
            "voice_authorization",
            "likeness_authorization",
        }:
            continue
        if asset.get("authorization_subject") != subject:
            continue
        scope = asset.get("authorization_use_scope")
        scopes = {scope} if isinstance(scope, str) else set(scope) if isinstance(scope, list) else set()
        if "digital_human" in scopes and _bound_authorization_refs(asset, context):
            return True
    return False


def _has_real_presenter_footage(context: dict[str, Any]) -> bool:
    return _has_asset(context, "real_presenter_footage", authorized_only=True) or _has_asset(
        context, "presenter_footage", authorized_only=True
    )


def _can_use_human_without_presenter(context: dict[str, Any], form_type: str) -> bool:
    return form_type == "vlog_process" and _has_asset(context, "real_process_video", authorized_only=True) or (
        form_type == "onsite_case_comparison"
        and _has_verified_case_evidence(context)
    )


def _has_verified_case_evidence(context: dict[str, Any]) -> bool:
    fact_asset_ids = set(context.get("fact_asset_ids", []))
    return any(
        asset.get("kind") == "verified_case_evidence"
        and asset.get("asset_id") in fact_asset_ids
        and len(_bound_authorization_refs(asset, context)) >= 2
        for asset in _assets(context)
    )


def _has_case_evidence_asset(context: dict[str, Any]) -> bool:
    fact_asset_ids = set(context.get("fact_asset_ids", []))
    return any(
        asset.get("kind") == "verified_case_evidence" and asset.get("asset_id") in fact_asset_ids
        for asset in _assets(context)
    )


def _frozen_script_block_reasons(context: dict[str, Any]) -> list[str]:
    unsupported_process = _claims_real_process(context) and not _has_asset(
        context, "real_process_video", authorized_only=True
    )
    unsupported_case = _claims_case_comparison(context) and not _has_verified_case_evidence(context)
    return ["approved_script_claim_unsupported"] if unsupported_process or unsupported_case else []


def _presentation_modes(form_type: str, context: dict[str, Any]) -> list[PresentationModeOption]:
    human_available = _has_real_presenter_footage(context) or _can_use_human_without_presenter(context, form_type)
    digital_available = _has_likeness_or_voice_authorization(context)
    if form_type == "vlog_process" and _claims_real_process(context):
        digital_available = False
    hybrid_available = human_available and _has_likeness_or_voice_authorization(context)
    if form_type == "onsite_case_comparison" and bool(context.get("fact_asset_ids")):
        # Digital narration may explain evidence, but never replaces it.
        digital_available = False

    availability = {
        "human": human_available,
        "digital_human": digital_available,
        "hybrid": hybrid_available,
    }
    return [
        cast(PresentationModeOption, {
            "mode": mode,
            "label": {"human": "真人", "digital_human": "数字人", "hybrid": "真人加数字人"}[mode],
            "advantages": {
                "human": ["真实感强"],
                "digital_human": ["制作效率高"],
                "hybrid": ["兼顾真实画面与解释"],
            }[mode],
            "limitations": {
                "human": ["需要可用的真人或真实证据画面"],
                "digital_human": ["需要肖像或声音授权，不能替代真实证据"],
                "hybrid": ["同时需要真实画面和数字人授权"],
            }[mode],
            "required_assets": {
                "human": ["real_presenter_footage_or_authorized_evidence"],
                "digital_human": ["likeness_or_voice_authorization"],
                "hybrid": ["authorized_evidence", "likeness_or_voice_authorization"],
            }[mode],
            "available": availability[mode],
        })
        for mode in PRESENTATION_MODES
    ]


def _missing_assets(form_type: str, context: dict[str, Any]) -> list[str]:
    if form_type == "vlog_process" and not _has_asset(context, "real_process_video", authorized_only=True):
        return ["real_process_video"]
    if form_type == "onsite_case_comparison":
        missing: list[str] = []
        if not context.get("fact_asset_ids"):
            missing.append("fact_assets")
        if not _has_case_evidence_asset(context):
            missing.append("verified_case_evidence")
        return missing
    return []


def _block_reasons(form_type: str, context: dict[str, Any]) -> list[str]:
    reasons: list[str] = []
    if form_type == "vlog_process" and _claims_real_process(context):
        if not _has_asset(context, "real_process_video"):
            reasons.append("real_process_assets_required")
        elif not _has_asset(context, "real_process_video", authorized_only=True):
            reasons.append("authorization_required")
    if form_type == "onsite_case_comparison":
        if not context.get("fact_asset_ids") or not _has_case_evidence_asset(context):
            reasons.append("fact_assets_required")
        if not _has_verified_case_evidence(context):
            reasons.append("authorization_required")
    return reasons


def _authorization_risk(form_type: str, context: dict[str, Any], blocked: bool) -> str:
    if blocked:
        return "blocked"
    if form_type == "vlog_process" and _has_asset(context, "real_process_video", authorized_only=True):
        return "low"
    if form_type == "onsite_case_comparison" and _has_verified_case_evidence(context):
        return "low"
    return "low"


def _score_details(form_type: str, context: dict[str, Any]) -> dict[str, float]:
    text = _script_text(context)
    process_asset = _has_asset(context, "real_process_video", authorized_only=True)
    case_evidence = _has_verified_case_evidence(context)
    question_script = any(token in text for token in ("问题", "问答", "为什么", "怎么"))
    script_structure = {
        "solo_talk": 20.0,
        "ip_qa": 25.0 if question_script else 15.0,
        "vlog_process": 25.0 if _claims_real_process(context) else 10.0,
        "onsite_case_comparison": 25.0 if _claims_case_comparison(context) else 10.0,
    }[form_type]
    asset_match = {
        "solo_talk": 10.0,
        "ip_qa": 10.0,
        "vlog_process": 20.0 if process_asset else 0.0,
        "onsite_case_comparison": 20.0 if case_evidence else 0.0,
    }[form_type]
    truth = {
        "solo_talk": 20.0,
        "ip_qa": 20.0,
        "vlog_process": 20.0 if (not _claims_real_process(context) or process_asset) else 0.0,
        "onsite_case_comparison": 20.0 if case_evidence else 0.0,
    }[form_type]
    blocked = bool(_block_reasons(form_type, context))
    authorization = 0.0 if blocked and "authorization_required" in _block_reasons(form_type, context) else SCORE_WEIGHTS["authorization_completeness"]
    role = str(context.get("content_role", "")).lower()
    role_match = 10.0 if (
        (form_type == "vlog_process" and role in {"process", "documentary"})
        or (form_type == "onsite_case_comparison" and role in {"case", "proof", "conversion"})
        or (form_type == "ip_qa" and role in {"qa", "education", "authority"})
        or (form_type == "solo_talk" and role in {"opinion", "explanation"})
    ) else 5.0
    cost = float(_CATALOG[form_type]["cost"])
    ceiling = context.get("budget_ceiling")
    budget = 10.0 if ceiling is None or float(ceiling) >= cost else 0.0
    return {
        "script_structure": script_structure,
        "asset_match": asset_match,
        "truth_completeness": truth,
        "authorization_completeness": authorization,
        "content_role_match": role_match,
        "budget_and_timing": budget,
    }


def score_form_candidate(candidate: dict[str, Any], context: dict[str, Any]) -> float:
    """Return the 100-point explainable score for a candidate without side effects."""
    form_type = str(candidate["form_type"])
    return float(sum(_score_details(form_type, context).values()))


def build_form_candidates(context: dict[str, Any]) -> list[dict[str, Any]]:
    """Build every candidate locally, deterministically, and with blocked options visible."""
    profile_binding = _verify_profile_snapshot_binding(context)
    fingerprint = _script_fingerprint(context)
    candidates: list[dict[str, Any]] = []
    for form_type in FORM_TYPES:
        catalog = _CATALOG[form_type]
        block_reasons = list(dict.fromkeys(_frozen_script_block_reasons(context) + _block_reasons(form_type, context)))
        blocked = bool(block_reasons)
        breakdown = _score_details(form_type, context)
        candidate: FormCandidate = {
            "form_id": f"{form_type}:{FORM_VERSION}:{fingerprint}",
            "form_type": cast(Any, form_type),
            "form_version": FORM_VERSION,
            "display_name": catalog["display_name"],
            "summary": catalog["summary"],
            "recommended": False,
            "score": float(sum(breakdown.values())),
            "recommendation_reasons": [
                f"{name}={value:g}/{SCORE_WEIGHTS[name]:g}" for name, value in breakdown.items() if value
            ],
            "applicable_when": list(catalog["applicable_when"]),
            "not_applicable_when": list(catalog["not_applicable_when"]),
            "presentation_modes": _presentation_modes(form_type, context),
            "required_assets": list(catalog["required_assets"]),
            "missing_assets": _missing_assets(form_type, context),
            "truth_requirements": list(catalog["truth_requirements"]),
            "authorization_requirements": list(catalog["authorization_requirements"]),
            "authorization_risk": cast(Any, _authorization_risk(form_type, context, blocked)),
            "estimated_cost": {
                "currency": "CNY",
                "amount": float(catalog["cost"]),
                "breakdown": {"local_preproduction": float(catalog["cost"])},
                "assumptions": ["仅本地规划和低清预览，不含付费调用"],
            },
            "estimated_duration_minutes": int(catalog["duration"]),
            "preview_plan": "本地分镜和低清预览指令；不调用外部生成服务。",
            "fallback_plan": "缺少所需事实或授权时，改为不含该主张的单人讲述。",
            "qa_standard": ["事实可追溯", "授权齐全", "与批准脚本一致"],
            "risk_flags": list(block_reasons),
            "blocked": blocked,
            "block_reasons": block_reasons,
        }
        candidate.update(profile_binding)
        candidate["score_breakdown"] = breakdown
        candidates.append(candidate)

    candidates.sort(key=lambda item: (
        item["blocked"],
        -float(item["score"]),
        float(item["estimated_cost"]["amount"]),
        _RISK_ORDER[item["authorization_risk"]],
    ))
    for candidate in candidates:
        if not candidate["blocked"]:
            candidate["recommended"] = True
            break
    return candidates


def validate_form_selection(
    selection: dict[str, Any], candidates: list[dict[str, Any]], context: dict[str, Any]
) -> dict[str, Any]:
    """Validate a selection against the current candidate catalog and current context."""
    # Eligibility is a function of the current context, never a caller's cached catalog.
    _ = candidates
    current_candidates = build_form_candidates(context)
    form_type = selection.get("form_type")
    candidate = next((item for item in current_candidates if item["form_type"] == form_type), None)
    if candidate is None:
        return {"valid": False, "error_code": "unknown_form_candidate"}
    if selection.get("form_id") and selection["form_id"] != candidate["form_id"]:
        return {"valid": False, "error_code": "unknown_form_candidate"}
    if selection.get("form_version") != candidate["form_version"]:
        return {"valid": False, "error_code": "stale_form_version"}
    if candidate["blocked"]:
        return {"valid": False, "error_code": "form_blocked", "block_reasons": candidate["block_reasons"]}
    if selection.get("script_fingerprint") != _script_fingerprint(context):
        return {"valid": False, "error_code": "stale_script_fingerprint"}
    if selection.get("content_revision") != context.get("content_revision", 0):
        return {"valid": False, "error_code": "stale_content_revision"}
    allowed = {option["mode"] for option in candidate["presentation_modes"] if option["available"]}
    if selection.get("presentation_mode") not in allowed:
        return {"valid": False, "error_code": "presentation_mode_not_allowed", "allowed_modes": sorted(allowed)}
    cost_ceiling = selection.get("accepted_cost_ceiling", -1)
    if isinstance(cost_ceiling, bool) or not isinstance(cost_ceiling, (int, float)) or not isfinite(cost_ceiling):
        return {"valid": False, "error_code": "invalid_cost_ceiling"}
    if cost_ceiling < float(candidate["estimated_cost"]["amount"]):
        return {"valid": False, "error_code": "insufficient_cost_ceiling"}
    return {"valid": True, "candidate": candidate}


def build_form_preview(candidate: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    """Return a pure-local, low-resolution preview plan without paid service calls."""
    return {
        "form_id": candidate["form_id"],
        "form_version": candidate["form_version"],
        "local_only": True,
        "resolution": "low",
        "storyboard": [
            {"sequence": 1, "instruction": f"以 {candidate['display_name']} 开场并呈现批准脚本主题"},
            {"sequence": 2, "instruction": "本地拼接可用授权素材与文字说明"},
        ],
        "paid_calls": [],
    }
