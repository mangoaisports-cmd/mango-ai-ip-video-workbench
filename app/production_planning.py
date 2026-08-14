from __future__ import annotations

import math
import re
from copy import deepcopy
from hashlib import sha256
from json import dumps
from types import MappingProxyType
from typing import Any, cast

from app.form_contracts import DirectorPlan, DirectorPlanShot


SAFE_ZONE_TEMPLATE = {
    "canvas": {"width": 720, "height": 1280},
    "subject": {"x": 180, "y": 92, "width": 360, "height": 760, "label": "真人主体安全区"},
    "evidence": {"x": 30, "y": 350, "width": 260, "height": 310, "label": "证据窗口"},
    "title": {"x": 430, "y": 350, "width": 260, "height": 310, "label": "扩展标题"},
    "lower_card": {"x": 34, "y": 672, "width": 652, "height": 260, "label": "兼容原片信息卡"},
    "caption": {"x": 32, "y": 970, "width": 656, "height": 192, "label": "动态字幕"},
    "platform_reserved": {"top": 82, "bottom": 118},
    "rule": "拍摄主体保持在中间安全区时，证据放左、扩展标题放右；旧原片不满足构图时自动降级到下方信息卡。",
}

VISUAL_BEAT_TYPES = (
    "headline",
    "contrast",
    "process",
    "metric",
    "checklist",
    "evidence_window",
    "rule_card",
    "safety_diagram",
)

VISUAL_BEAT_LABELS = {
    "headline": "扩展大标题",
    "contrast": "左右对比",
    "process": "流程进度",
    "metric": "大数字/强词",
    "checklist": "逐项清单",
    "evidence_window": "证据窗口",
    "rule_card": "规则沉淀",
    "safety_diagram": "结构图解",
}

TRANSITIONS = ("fade", "slide_left", "scale", "wipe_line", "slide_right")


NARRATIVE_STRUCTURES = MappingProxyType(
    {
        "solo_talk": (
            "hook",
            "position",
            "explanation",
            "evidence_or_example",
            "takeaway",
            "cta",
        ),
        "ip_qa": (
            "question_hook",
            "direct_answer",
            "explanation",
            "evidence_or_example",
            "takeaway",
            "cta",
        ),
        "vlog_process": (
            "context",
            "process_steps",
            "obstacle_or_detail",
            "result",
            "reflection",
            "cta",
        ),
        "onsite_case_comparison": (
            "baseline",
            "intervention_or_difference",
            "evidence",
            "result",
            "limitation",
            "takeaway",
            "cta",
        ),
    }
)

FORM_QA_PROFILES = MappingProxyType(
    {
        "solo_talk": "solo_talk_v1",
        "ip_qa": "ip_qa_v1",
        "vlog_process": "vlog_process_v1",
        "onsite_case_comparison": "onsite_case_comparison_v1",
    }
)

MAX_SEGMENT_ID_LENGTH = 512


def _clean(value: Any, limit: int = 120) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip(" ，。；;：:")[:limit]


def _characters(value: str) -> set[str]:
    return set(re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", value).lower())


def _digital_human_primary(package: dict[str, Any]) -> bool:
    return package.get("production_mode") == "digital_human_primary"


def repetition_score(spoken: str, title: str) -> float:
    spoken_chars = _characters(spoken)
    title_chars = _characters(title)
    if not spoken_chars or not title_chars:
        return 0.0
    return len(spoken_chars & title_chars) / len(title_chars)


def _semantic_kind(text: str) -> tuple[str, str, str, bool]:
    normalized = text.replace(" ", "")
    if any(token in normalized for token in ("发布", "数据", "案例", "证明", "来源", "GPT", "OpenAI")):
        return "evidence", "证据窗口", "evidence", True
    if any(token in normalized for token in ("第一步", "第二步", "第三步", "会遇到", "流程", "结构")):
        return "diagram", "步骤图解", "lower", False
    if any(token in normalized for token in ("真正", "不要只问", "更关心", "越不能", "不是", "而是")):
        return "extension_title", "标题扩展", "title", False
    if any(token in normalized for token in ("私信", "领取", "发一份", "关注")):
        return "cta", "行动引导", "lower", False
    return "talking_head", "纯口播", "subject", False


def _extension_title(kind: str, package: dict[str, Any], spoken: str) -> str:
    business = package.get("content_line") == "business"
    if kind == "evidence":
        candidate = "公开信息只作背景，判断必须回到真实任务"
    elif kind == "diagram":
        candidate = "把输入和交付变成可检查的流程" if business else "把AI使用变成可检查的作品流程"
    elif kind == "cta":
        candidate = "先核对流程，再领取下一步清单" if business else "先做家庭AI认知判断，再决定学什么"
    elif kind == "extension_title":
        candidate = "关键不在工具，而在可复核的交付" if business else "关键不在工具，而在判断、表达和作品"
    else:
        candidate = (
            "数字人口播保留，包装只辅助理解"
            if _digital_human_primary(package)
            else "真人口播保留，包装只辅助理解"
        )
    if repetition_score(spoken, candidate) > 0.72:
        return "这句话的价值在于下一步怎么做"
    return candidate


def _beat_title(spoken: str, package: dict[str, Any], beat_type: str, index: int) -> str:
    """Create an explanatory title instead of copying the spoken subtitle."""
    normalized = spoken.replace(" ", "")
    if "不是" in normalized and "而是" in normalized:
        title = "真正的分水岭，在后半句"
    elif any(token in normalized for token in ("模型", "工具", "GPT", "OpenAI")):
        title = "模型变强 ≠ 人的能力自动变强"
    elif "判断" in normalized and "表达" in normalized:
        title = "判断 → 表达 → 作品，缺一不可"
    elif any(token in normalized for token in ("家长", "孩子", "学习")):
        title = "先换判断框架，再决定学什么"
    elif any(token in normalized for token in ("第一步", "第二步", "第三步", "流程")):
        title = "每一步都要留下可检查的结果"
    elif any(token in normalized for token in ("真实", "案例", "证明", "来源", "发布", "数据")):
        title = "能核验，才叫可信凭证"
    elif any(token in normalized for token in ("私信", "领取", "关注")):
        title = "先完成判断，再领取下一步清单"
    elif "AI" in normalized:
        title = "把AI放进真实任务，而不是工具收藏夹"
    else:
        fallbacks = (
            "观点要落到一次可检查的行动",
            "信息出现之后，必须给出判断",
            "从知道概念，到做出真实结果",
            "包装帮助理解，判断仍由人完成",
        )
        title = fallbacks[index % len(fallbacks)]

    if beat_type == "rule_card":
        title = "本次纠错，写成下次不再错的规则"
    elif beat_type == "safety_diagram":
        title = (
            "数字人、证据、标题各守一个安全区"
            if _digital_human_primary(package)
            else "真人、证据、标题各守一个安全区"
        )
    elif beat_type == "evidence_window" and not any(
        token in normalized for token in ("真实", "案例", "证明", "来源", "发布", "数据")
    ):
        title = "证据要卡住当前语义，不是主题相关就够"
    elif beat_type == "metric":
        title = "3秒一个信息变化"

    if repetition_score(spoken, title) > 0.72:
        title = "这句话的价值，在它改变了下一步做法"
    return _clean(title, 42)


def _beat_points(beat_type: str, package: dict[str, Any]) -> list[str]:
    business = package.get("content_line") == "business"
    if beat_type == "contrast":
        return ["只堆模型与工具", "输入、交付与复核"] if business else ["只追模型与工具", "判断、表达与作品"]
    if beat_type == "process":
        return ["定义输入", "AI执行", "真人复核"] if business else ["定义任务", "AI执行", "作品检查"]
    if beat_type == "checklist":
        return ["语义是否匹配", "证据是否可用", "画面是否安全"]
    if beat_type == "evidence_window":
        evidence = _clean(package.get("evidence"), 24) or "等待真实凭证"
        return [evidence, "来源与授权确认后使用"]
    if beat_type == "rule_card":
        return ["发现错误", "写成规则", "下一批自动复用"]
    if beat_type == "safety_diagram":
        subject = "数字人居中" if _digital_human_primary(package) else "真人居中"
        return ["证据在左", subject, "扩展标题在右"]
    if beat_type == "metric":
        return ["2.4–3.4秒", "一次只表达一个变化"]
    result = _clean(package.get("result"), 30)
    return [result or "把观点变成可检查结果"]


def _beat_type(kind: str, index: int) -> str:
    preferred = {
        "evidence": ("evidence_window", "checklist", "rule_card"),
        "diagram": ("process", "checklist", "safety_diagram"),
        "extension_title": ("contrast", "headline", "metric"),
        "cta": ("checklist", "headline", "rule_card"),
        "talking_head": VISUAL_BEAT_TYPES,
    }
    options = preferred.get(kind, VISUAL_BEAT_TYPES)
    return options[index % len(options)]


def build_visual_beat_plan(
    *,
    segments: list[dict[str, Any]],
    package: dict[str, Any],
    duration: float,
    interval_seconds: float = 3.0,
) -> dict[str, Any]:
    """Translate speech into dense 2–3 second visual production beats."""
    clean_segments = [
        {
            "start": max(0.0, float(item.get("start", 0))),
            "end": max(0.0, float(item.get("end", 0))),
            "text": _clean(item.get("text"), 180),
        }
        for item in segments
        if _clean(item.get("text"), 180)
    ]
    duration = max(duration, max((item["end"] for item in clean_segments), default=0.0))
    interval_seconds = max(2.4, min(3.4, float(interval_seconds)))
    beat_count = max(1, int(math.ceil(max(duration, 0.1) / interval_seconds)))
    beats: list[dict[str, Any]] = []

    for index in range(beat_count):
        start = round(index * interval_seconds, 2)
        end = round(min(duration, (index + 1) * interval_seconds), 2)
        if end <= start:
            continue
        midpoint = (start + end) / 2
        active = next(
            (item for item in clean_segments if item["start"] <= midpoint < item["end"]),
            None,
        )
        if not active and clean_segments:
            active = min(clean_segments, key=lambda item: abs(item["start"] - midpoint))
        spoken = str((active or {}).get("text") or "")
        kind, _, _, requires_evidence = _semantic_kind(spoken)
        beat_type = _beat_type(kind, index)
        title = _beat_title(spoken, package, beat_type, index)
        points = _beat_points(beat_type, package)
        beats.append(
            {
                "beat_id": f"beat-{index + 1:03d}",
                "index": index + 1,
                "start": start,
                "end": end,
                "duration": round(end - start, 2),
                "type": beat_type,
                "type_label": VISUAL_BEAT_LABELS[beat_type],
                "transition": TRANSITIONS[index % len(TRANSITIONS)],
                "kicker": (
                    "REAL EVIDENCE"
                    if beat_type == "evidence_window"
                    else "VISUAL BEAT"
                ),
                "title": title,
                "points": points,
                "spoken_text": spoken,
                "title_repetition_score": round(repetition_score(spoken, title), 2),
                "title_passed": repetition_score(spoken, title) <= 0.72,
                "placement": "lower_safe_system",
                "evidence_status": (
                    "requires_authorized_asset" if beat_type == "evidence_window" else "not_required"
                ),
                "human_review_required": bool(requires_evidence or beat_type == "evidence_window"),
            }
        )

    type_counts = {
        beat_type: sum(item["type"] == beat_type for item in beats)
        for beat_type in VISUAL_BEAT_TYPES
    }
    durations = [float(item["duration"]) for item in beats]
    return {
        "version": "1.0",
        "target_interval_seconds": interval_seconds,
        "beats": beats,
        "summary": {
            "beat_count": len(beats),
            "average_interval_seconds": round(sum(durations) / len(durations), 2) if durations else 0,
            "maximum_interval_seconds": round(max(durations), 2) if durations else 0,
            "title_repeat_failures": sum(not item["title_passed"] for item in beats),
            "evidence_reviews": sum(item["human_review_required"] for item in beats),
            "type_counts": type_counts,
        },
        "rule": (
            "数字人新口播连续，信息层每2.4–3.4秒切换；标题负责扩展理解，证据必须真实且已授权。"
            if _digital_human_primary(package)
            else "真人底片连续，信息层每2.4–3.4秒切换；标题负责扩展理解，证据必须真实且已授权。"
        ),
    }


def _batch_index(start: float, batch_seconds: int) -> int:
    return int(max(0.0, start) // batch_seconds) + 1


def build_production_plan(
    *,
    segments: list[dict[str, Any]],
    package: dict[str, Any],
    duration: float,
    visual_cards: list[dict[str, Any]],
    rules: list[dict[str, Any]],
    batch_seconds: int = 30,
) -> dict[str, Any]:
    duration = max(duration, max((float(item.get("end", 0)) for item in segments), default=0.0))
    batch_count = max(1, int(math.ceil(duration / batch_seconds)))
    batches = [
        {
            "batch": index + 1,
            "start": index * batch_seconds,
            "end": round(min(duration, (index + 1) * batch_seconds), 2),
            "label": f"第{index + 1}批 · {index * batch_seconds}-{min(int(math.ceil(duration)), (index + 1) * batch_seconds)}秒",
            "gate": "语义、证据、标题扩展、安全区逐项通过后进入下一批",
            "status": "planned",
        }
        for index in range(batch_count)
    ]

    tasks: list[dict[str, Any]] = []
    for index, segment in enumerate(segments):
        text = _clean(segment.get("text"), 180)
        if not text:
            continue
        start = float(segment.get("start", 0))
        end = max(start, float(segment.get("end", start)))
        kind, visual_mode, requested_placement, requires_evidence = _semantic_kind(text)
        extension = _extension_title(kind, package, text)
        repeat = repetition_score(text, extension)
        tasks.append(
            {
                "task_id": f"shot-{index + 1:02d}",
                "batch": _batch_index(start, batch_seconds),
                "start": round(start, 2),
                "end": round(end, 2),
                "spoken_text": text,
                "semantic": kind,
                "visual_mode": visual_mode,
                "title_extension": extension,
                "title_repetition_score": round(repeat, 2),
                "title_passed": repeat <= 0.72,
                "evidence_requirement": (
                    "需要人工确认来源、授权和画面是否卡住当前语义"
                    if requires_evidence
                    else "不需要外部证据"
                ),
                "placement_requested": requested_placement,
                "placement_applied": (
                    "lower_safe_fallback" if requested_placement in {"evidence", "title"} else requested_placement
                ),
                "automation_scope": "AI先完成语义分类和制作建议，人工只确认证据与审美",
                "human_review_required": requires_evidence,
                "status": "auto_planned",
            }
        )

    planned_cards: list[dict[str, Any]] = []
    for index, card in enumerate(visual_cards):
        planned = dict(card)
        target_time = float(card.get("start_ratio", 0)) * duration
        selected = min(tasks, key=lambda item: abs(float(item["start"]) - target_time)) if tasks else None
        if selected:
            planned.update(
                {
                    "production_task_id": selected["task_id"],
                    "spoken_text": selected["spoken_text"],
                    "title_mode": "semantic_extension",
                    "title_repetition_score": repetition_score(
                        selected["spoken_text"], str(card.get("title") or "")
                    ),
                    "placement_requested": selected["placement_requested"],
                    "placement": "lower_safe_fallback",
                }
            )
        planned_cards.append(planned)

    evidence_tasks = sum(item["human_review_required"] for item in tasks)
    visual_beat_plan = build_visual_beat_plan(
        segments=segments,
        package=package,
        duration=duration,
        interval_seconds=3.0,
    )
    safe_zone = deepcopy(SAFE_ZONE_TEMPLATE)
    if _digital_human_primary(package):
        safe_zone["subject"]["label"] = "数字人主体安全区"
        safe_zone["lower_card"]["label"] = "数字人信息卡"
        safe_zone["rule"] = "数字人主体保持在中间安全区，证据放左、扩展标题放右；构图冲突时自动降级到下方信息卡。"
    return {
        "version": "1.1",
        "batch_seconds": batch_seconds,
        "batches": batches,
        "tasks": tasks,
        "safe_zone": safe_zone,
        "visual_cards": planned_cards,
        "visual_beat_plan": visual_beat_plan,
        "rule_snapshot": [item for item in rules if item.get("active", True)],
        "summary": {
            "batches": len(batches),
            "semantic_tasks": len(tasks),
            "auto_planned": len(tasks),
            "human_evidence_reviews": evidence_tasks,
            "safe_fallback_cards": len(planned_cards),
            "title_repeat_failures": sum(not item["title_passed"] for item in tasks),
            "visual_beats": visual_beat_plan["summary"]["beat_count"],
            "visual_beat_interval": visual_beat_plan["summary"]["average_interval_seconds"],
        },
        "professional_boundary": (
            "AI负责语义分类、制作任务、包装执行和规则复用；素材授权、证据适配、语义补充与最终审美必须人工确认。"
        ),
    }


def _is_json_like(value: Any) -> bool:
    if value is None or isinstance(value, (str, bool, int, float)):
        return True
    if isinstance(value, list):
        return all(_is_json_like(item) for item in value)
    if isinstance(value, dict):
        return all(isinstance(key, str) and _is_json_like(item) for key, item in value.items())
    return False


def stable_fingerprint(value: Any) -> str:
    if not _is_json_like(value):
        raise ValueError("source fingerprints require JSON-like input values")
    try:
        payload = dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as error:
        raise ValueError("source fingerprints require JSON-like input values") from error
    return f"sha256:{sha256(payload.encode('utf-8')).hexdigest()}"


_stable_fingerprint = stable_fingerprint


def _form_type_from_selection(form_selection: dict[str, Any]) -> str:
    nested = form_selection.get("selected_form")
    candidates = (
        form_selection.get("form_type"),
        form_selection.get("selected_form_type"),
        nested.get("form_type") if isinstance(nested, dict) else None,
        form_selection.get("form_id"),
    )
    for candidate in candidates:
        if candidate in NARRATIVE_STRUCTURES:
            return str(candidate)
    raise ValueError("form_selection must identify one supported form_type")


def _normalized_source_text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _is_positive_source_state(value: Any, accepted_strings: set[str]) -> bool:
    if value is True:
        return True
    if isinstance(value, int) and not isinstance(value, bool) and value == 1:
        return True
    if isinstance(value, str):
        return value.strip().lower() in accepted_strings
    return False


def _is_approved_and_aligned(segment: dict[str, Any], approved_script: dict[str, Any]) -> bool:
    approved_text = _normalized_source_text(segment.get("approved_text"))
    approved_script_text = _normalized_source_text(approved_script.get("text"))
    if not approved_text or approved_text not in approved_script_text:
        return False
    segment_fingerprint = segment.get("script_fingerprint")
    if segment_fingerprint is not None and segment_fingerprint != approved_script.get("script_fingerprint"):
        return False
    approval_fields = (
        "approved",
        "approval",
        "approval_status",
        "approval_state",
    )
    alignment_fields = (
        "aligned",
        "alignment",
        "alignment_status",
        "alignment_state",
    )
    return all(
        field not in segment or _is_positive_source_state(segment[field], {"true", "approved", "verified"})
        for field in approval_fields
    ) and all(
        field not in segment or _is_positive_source_state(segment[field], {"true", "aligned", "verified"})
        for field in alignment_fields
    )


def _validated_approved_segments(
    aligned_script_segments: list[dict[str, Any]],
    approved_script: dict[str, Any],
    *,
    authoritative: bool = False,
) -> list[dict[str, Any]]:
    seen_ids: set[str] = set()
    approved_segments: list[dict[str, Any]] = []
    for segment in aligned_script_segments:
        segment_id = segment.get("segment_id")
        if not isinstance(segment_id, str) or not segment_id.strip() or len(segment_id) > MAX_SEGMENT_ID_LENGTH:
            raise ValueError("segment_id must be a non-empty string within the safety limit")
        if segment_id in seen_ids:
            raise ValueError("segment_id values must be unique")
        seen_ids.add(segment_id)
        if authoritative and (
            segment.get("approved") is not True or segment.get("aligned") is not True
        ):
            continue
        if _is_approved_and_aligned(segment, approved_script):
            approved_segments.append(segment)
    return approved_segments


def _source_slot(
    segment: dict[str, Any], structure: tuple[str, ...], *, authoritative: bool = False
) -> str | None:
    aliases = {
        "question": "question_hook",
        "answer": "direct_answer",
        "steps": "process_steps",
        "process": "process_steps",
    }
    for key in ("narrative_slot", "structure_slot", "slot"):
        candidate = segment.get(key)
        if authoritative:
            candidate = aliases.get(candidate, candidate)
        elif candidate == "question":
            candidate = "question_hook"
        if isinstance(candidate, str) and candidate in structure:
            return candidate
    return None


def _asset_ids_for_segment(segment: dict[str, Any], available_asset_ids: set[str]) -> list[str]:
    raw_ids = segment.get("asset_ids", segment.get("required_assets", []))
    if isinstance(raw_ids, str):
        raw_ids = [raw_ids]
    if not isinstance(raw_ids, list):
        return []
    return [str(asset_id) for asset_id in raw_ids if str(asset_id) in available_asset_ids]


def _source_derived_fields(text: str, semantic: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    if semantic == "evidence":
        fields["evidence_text"] = text
    if any(marker in text for marker in ("?", "？", "吗", "为何", "为什么", "怎么", "如何")):
        fields["question_text"] = text
    number = re.search(r"\d+(?:\.\d+)?(?:[%％]|个|项|步|次|天|分钟|秒)?", text)
    if number:
        fields["number_text"] = number.group(0)
    if any(marker in text for marker in ("第一步", "第二步", "第三步", "第", "步骤")):
        fields["step_text"] = text
    return fields


def director_plan_content_hash(director_plan: dict[str, Any]) -> str:
    """Return the stable hash of plan content, excluding its binding envelope."""
    content = deepcopy(director_plan)
    for field in (
        "job_id",
        "generation_id",
        "artifact_id",
        "artifact_type",
        "content_hash",
        "source_segment_ids",
    ):
        content.pop(field, None)
    return _stable_fingerprint(content)


def build_director_plan(
    approved_script: dict[str, Any],
    form_selection: dict[str, Any],
    style_selection: dict[str, Any],
    read_only_context: dict[str, Any],
    available_assets: list[dict[str, Any]],
    aligned_script_segments: list[dict[str, Any]],
    *,
    state_store: Any | None = None,
    job_id: str | None = None,
    generation_id: str | None = None,
    artifact_id: str | None = None,
) -> DirectorPlan:
    """Build a form-aware plan without adding facts beyond approved segments."""
    form_type = _form_type_from_selection(form_selection)
    structure = NARRATIVE_STRUCTURES[form_type]
    presentation_mode = str(
        form_selection.get("presentation_mode")
        or style_selection.get("presentation_mode")
        or "human"
    )
    style_id = str(style_selection.get("style_id") or style_selection.get("selected_style_id") or "")
    available_asset_ids = {
        str(item.get("asset_id") or item.get("id"))
        for item in available_assets
        if item.get("asset_id") or item.get("id")
    }
    source_fingerprints = {
        "approved_script": _stable_fingerprint(approved_script),
        "form_selection": _stable_fingerprint(form_selection),
        "style_selection": _stable_fingerprint(style_selection),
        "read_only_context": _stable_fingerprint(read_only_context),
        "available_assets": _stable_fingerprint(available_assets),
        "aligned_script_segments": _stable_fingerprint(aligned_script_segments),
    }
    authoritative = state_store is not None
    approved_segments = _validated_approved_segments(
        aligned_script_segments, approved_script, authoritative=authoritative
    )
    render_source_contract: list[dict[str, Any]] = []
    for segment in approved_segments:
        if "start" not in segment or "end" not in segment:
            continue
        try:
            start = float(segment["start"])
            end = float(segment["end"])
        except (TypeError, ValueError):
            continue
        if not math.isfinite(start) or not math.isfinite(end):
            continue
        render_source_contract.append(
            {
                "segment_id": str(segment["segment_id"]),
                "text": _normalized_source_text(segment.get("approved_text")),
                "start": start,
                "end": end,
            }
        )

    shot_plan: list[DirectorPlanShot] = []
    scene_intents: list[dict[str, Any]] = []
    for segment in approved_segments:
        narrative_slot = _source_slot(segment, structure, authoritative=authoritative)
        if narrative_slot is None:
            continue
        index = len(shot_plan)
        segment_id = cast(str, segment["segment_id"])
        spoken_text = _normalized_source_text(segment.get("approved_text"))
        semantic, visual_mode, placement, requires_evidence = _semantic_kind(spoken_text)
        scene_intent_id = f"scene-{index + 1:03d}"
        source_segment_ids = [segment_id]
        required_assets = _asset_ids_for_segment(segment, available_asset_ids)
        scene_intents.append(
            {
                "scene_intent_id": scene_intent_id,
                "source_segment_ids": source_segment_ids,
                "semantic": semantic,
                "visual_mode": visual_mode,
                "placement_requested": placement,
                "requires_authorized_asset": requires_evidence,
            }
        )
        shot: DirectorPlanShot = {
            "shot_id": f"director-shot-{index + 1:03d}",
            "sequence": index + 1,
            "description": spoken_text,
            "source_segment_ids": source_segment_ids,
            "presentation_mode": presentation_mode,
            "required_assets": required_assets,
            "fallback": "omit this shot if its approved source segment is removed",
        }
        shot.update(
            {
            "narrative_slot": narrative_slot,
            "spoken_text": spoken_text,
            "display_text": spoken_text,
            "scene_intent_id": scene_intent_id,
            }
        )
        shot["narrative_slot"] = narrative_slot
        shot.update(_source_derived_fields(spoken_text, semantic))
        shot_plan.append(shot)

    emitted_source_ids = {item["source_segment_ids"][0] for item in shot_plan}
    asset_bindings: list[dict[str, Any]] = []
    for asset in available_assets:
        asset_id = str(asset.get("asset_id") or asset.get("id") or "")
        source_ids = asset.get("source_segment_ids", asset.get("segment_ids", []))
        if isinstance(source_ids, str):
            source_ids = [source_ids]
        if not asset_id or not isinstance(source_ids, list):
            continue
        linked_source_ids = [str(item) for item in source_ids if str(item) in emitted_source_ids]
        if linked_source_ids:
            asset_bindings.append({"asset_id": asset_id, "source_segment_ids": linked_source_ids})

    director_plan: DirectorPlan = {
        "form_id": str(form_selection.get("form_id") or form_type),
        "form_version": str(form_selection.get("form_version") or "1.0.0"),
        "shots": shot_plan,
        "voiceover": [shot["spoken_text"] for shot in shot_plan],
        "on_screen_text": [shot["display_text"] for shot in shot_plan],
        "fallback_events": ["omit the corresponding shot" for _ in shot_plan],
    }
    director_plan.update({
        "director_plan_version": "1.0.0",
        "form_type": form_type,
        "presentation_mode": presentation_mode,
        "style_id": style_id,
        "narrative_structure": list(structure),
        "shot_plan": shot_plan,
        "scene_intents": scene_intents,
        "editing_strategy": {
            "narrative_owner": "form_selection",
            "visual_route_owner": "semantic_scene_intents",
            "style_scope": "presentation only; style does not alter approved facts or narrative structure",
            "empty_slot_policy": "omit empty slots",
        },
        "asset_bindings": asset_bindings,
        "fallback_chain": [
            {
                "fallback_id": f"omit-{shot['shot_id']}",
                "trigger": "approved source segment is removed",
                "action": "omit the corresponding shot",
                "source_segment_ids": shot["source_segment_ids"],
            }
            for shot in shot_plan
        ],
        "qa_profile": FORM_QA_PROFILES[form_type],
        "source_fingerprints": source_fingerprints,
        "approved_script_text": str(approved_script.get("text") or ""),
        "render_source_contract": render_source_contract,
    })
    authoritative_values = (state_store, job_id, generation_id, artifact_id)
    if any(value is not None for value in authoritative_values):
        identifiers = (job_id, generation_id, artifact_id)
        if state_store is None or any(
            not isinstance(value, str) or not value.strip() for value in identifiers
        ):
            raise ValueError(
                "state_store、job_id、generation_id 与 artifact_id 必须同时提供"
            )
        normalized_job_id = cast(str, job_id).strip()
        normalized_generation_id = cast(str, generation_id).strip()
        normalized_artifact_id = cast(str, artifact_id).strip()
        source_segment_ids = tuple(
            sorted(
                {
                    source_id
                    for shot in shot_plan
                    for source_id in shot["source_segment_ids"]
                }
            )
        )
        if not source_segment_ids:
            raise ValueError("director plan requires approved source segments")
        content_hash = director_plan_content_hash(director_plan)
        state_store.bind_artifact(
            normalized_job_id,
            artifact_id=normalized_artifact_id,
            artifact_type="director_plan",
            generation_id=normalized_generation_id,
            content_hash=content_hash,
            source_segment_ids=source_segment_ids,
        )
        director_plan.update(
            {
                "job_id": normalized_job_id,
                "generation_id": normalized_generation_id,
                "artifact_id": normalized_artifact_id,
                "artifact_type": "director_plan",
                "content_hash": content_hash,
                "source_segment_ids": list(source_segment_ids),
            }
        )
    return director_plan
