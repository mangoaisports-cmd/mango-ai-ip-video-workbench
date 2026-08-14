from __future__ import annotations

import hashlib
import json
import re
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont


STYLE_VERSION = "1.0.0"


@dataclass(frozen=True, slots=True)
class FormStyleRanking:
    form: str
    candidates: list[dict[str, Any]]


STYLE_CATALOG: tuple[dict[str, Any], ...] = (
    {
        "style_id": "dense_ip_talk",
        "name_zh": "高密度 IP 口播",
        "summary": "人物主讲配合关键词、证据窗和紧凑节奏，前两秒直接给结果。",
        "suitable_for": "AI、Codex、家长观点、真实工作流与结果展示",
        "editing_features": ["2秒结果钩子", "关键词动效", "证据画中画", "高密字幕"],
        "capabilities": ["HyperFrames", "Remotion", "FFmpeg", "MoviePy"],
        "estimated_minutes": 8,
        "paid_services": [],
        "parameters": {
            "pace": "fast",
            "caption_density": "high",
            "pip": True,
            "transition_intensity": 2,
            "color_intensity": 2,
        },
    },
    {
        "style_id": "emotional_documentary",
        "name_zh": "情绪纪录片",
        "summary": "保留人物真实停顿，用生活细节、环境声和克制转场推进情绪。",
        "suitable_for": "家庭经历、价值转折、亲子观察与真实故事",
        "editing_features": ["真实停顿", "环境声", "缓慢推拉", "低密字幕"],
        "capabilities": ["HyperFrames", "FFmpeg", "MoviePy", "剪映"],
        "estimated_minutes": 10,
        "paid_services": [],
        "parameters": {
            "pace": "slow",
            "caption_density": "medium",
            "pip": False,
            "transition_intensity": 1,
            "color_intensity": 2,
        },
    },
    {
        "style_id": "rhythm_montage",
        "name_zh": "节奏卡点混剪",
        "summary": "按动作和语义节点快速切换素材，以音效、卡点和局部画中画增强记忆。",
        "suitable_for": "操作演示、步骤清单、前后对比和多素材成果展示",
        "editing_features": ["节奏卡点", "快速切换", "动态画中画", "音效反馈"],
        "capabilities": ["HyperFrames", "FFmpeg", "MoviePy", "剪映"],
        "estimated_minutes": 12,
        "paid_services": [],
        "parameters": {
            "pace": "fast",
            "caption_density": "medium",
            "pip": True,
            "transition_intensity": 3,
            "color_intensity": 2,
        },
    },
    {
        "style_id": "minimal_business",
        "name_zh": "极简商务",
        "summary": "用克制排版、数据层级和稳定镜头突出方法与可信度。",
        "suitable_for": "企业服务、方法论、专业分析和数据解读",
        "editing_features": ["信息层级", "数据卡片", "稳定转场", "品牌色强调"],
        "capabilities": ["HyperFrames", "Remotion", "FFmpeg"],
        "estimated_minutes": 8,
        "paid_services": [],
        "parameters": {
            "pace": "medium",
            "caption_density": "medium",
            "pip": True,
            "transition_intensity": 1,
            "color_intensity": 1,
        },
    },
    {
        "style_id": "cinematic_brand",
        "name_zh": "电影感产品 / 品牌",
        "summary": "以产品细节、光影层次和场景化镜头建立品牌质感。",
        "suitable_for": "产品发布、品牌故事、真实案例和形象片",
        "editing_features": ["电影调色", "细节特写", "空间转场", "品牌收束"],
        "capabilities": ["HyperFrames", "FFmpeg", "MoviePy", "剪映"],
        "estimated_minutes": 15,
        "paid_services": ["仅使用 AI 生成镜头时产生费用，选择前再次确认"],
        "parameters": {
            "pace": "medium",
            "caption_density": "low",
            "pip": False,
            "transition_intensity": 2,
            "color_intensity": 3,
        },
    },
    {
        "style_id": "faceless_explainer",
        "name_zh": "无真人知识讲解",
        "summary": "用图表、UI、图标和结构动画完整解释知识，不依赖人物出镜。",
        "suitable_for": "教程、知识解释、清单、模型和图表内容",
        "editing_features": ["结构动画", "图表解释", "UI 演示", "旁白字幕同步"],
        "capabilities": ["HyperFrames", "Remotion", "FFmpeg", "MoviePy"],
        "estimated_minutes": 12,
        "paid_services": [],
        "parameters": {
            "pace": "medium",
            "caption_density": "high",
            "pip": False,
            "transition_intensity": 2,
            "color_intensity": 2,
        },
    },
)

SIGNALS = {
    "dense_ip_talk": ("codex", "ai", "观点", "工作流", "口播", "家长", "真实"),
    "emotional_documentary": ("经历", "故事", "情绪", "转折", "家庭", "孩子", "第一次"),
    "rhythm_montage": ("演示", "步骤", "结果", "素材", "卡点", "操作", "前后"),
    "minimal_business": ("企业", "方法", "专业", "数据", "服务", "分析"),
    "cinematic_brand": ("产品", "品牌", "发布", "案例", "质感", "形象"),
    "faceless_explainer": ("知识", "教程", "解释", "清单", "图表", "原理"),
}

EDITABLE_FIELDS = {
    "title",
    "hook",
    "primary_script",
    "alternate_script",
    "description",
    "tags",
    "cover_variants",
    "subtitle_emphasis",
    "visual_notes",
    "cta",
    "fact_confirmations",
    "account_context",
    "delivery_profile",
}

DELIVERY_EMOTIONS = {"natural_confident", "warm_explainer", "urgent_reminder"}

ALLOWED_PARAMETERS = {
    "pace",
    "caption_density",
    "pip",
    "transition_intensity",
    "color_intensity",
    "custom_requirements",
}


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _json_fingerprint(value: Any) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _content_text(*values: Any) -> str:
    chunks: list[str] = []
    for value in values:
        if isinstance(value, dict):
            chunks.append(json.dumps(value, ensure_ascii=False))
        elif isinstance(value, (list, tuple)):
            chunks.extend(str(item) for item in value)
        elif value is not None:
            chunks.append(str(value))
    return " ".join(chunks).lower()


def _build_account_context(copy_package: dict, account: dict) -> dict:
    return {
        "content_lane": str(
            account.get("positioning")
            or copy_package.get("content_line")
            or "AI带娃实操"
        ).strip(),
        "audience": str(
            copy_package.get("audience")
            or account.get("audience")
            or "关注孩子AI学习的成年人"
        ).strip(),
        "video_direction": str(
            copy_package.get("topic") or "AI真实使用与家庭判断"
        ).strip(),
        "core_point": str(
            copy_package.get("result") or copy_package.get("hook") or ""
        ).strip(),
        "desired_action": str(copy_package.get("cta") or "").strip(),
        "fact_boundary": str(
            copy_package.get("fact_boundary") or "只使用已确认事实，不虚构案例与结果"
        ).strip(),
    }


def _build_delivery_profile(copy_package: dict) -> dict:
    keywords = [
        str(item).strip()
        for item in copy_package.get("keywords") or []
        if str(item).strip()
    ]
    return {
        "speed": 1.10,
        "pitch": 0,
        "emotion": "natural_confident",
        "energy": 3,
        "emphasis_words": keywords[:8],
        "pause_plan": [
            "前2秒钩子后停顿0.2秒",
            "观点转折前停顿0.15秒",
            "结论后停顿0.25秒",
        ],
        "custom_direction": "短句、有重点、避免机械匀速",
    }


def _clamp_number(value: Any, minimum: float, maximum: float, default: float) -> float:
    try:
        return max(minimum, min(float(value), maximum))
    except (TypeError, ValueError):
        return default


def _normalize_account_context(value: Any) -> dict:
    context = dict(value or {}) if isinstance(value, dict) else {}
    return {key: str(context.get(key) or "").strip() for key in (
        "content_lane",
        "audience",
        "video_direction",
        "core_point",
        "desired_action",
        "fact_boundary",
    )}


def _normalize_delivery_profile(value: Any) -> dict:
    profile = dict(value or {}) if isinstance(value, dict) else {}
    emotion = str(profile.get("emotion") or "natural_confident").strip()
    return {
        "speed": _clamp_number(profile.get("speed"), 0.75, 1.25, 1.10),
        "pitch": int(_clamp_number(profile.get("pitch"), -10, 10, 0)),
        "emotion": emotion if emotion in DELIVERY_EMOTIONS else "natural_confident",
        "energy": int(_clamp_number(profile.get("energy"), 1, 5, 3)),
        "emphasis_words": [
            str(item).strip()
            for item in profile.get("emphasis_words") or []
            if str(item).strip()
        ][:8],
        "pause_plan": [
            str(item).strip()
            for item in profile.get("pause_plan") or []
            if str(item).strip()
        ],
        "custom_direction": str(profile.get("custom_direction") or "").strip(),
    }


def _catalog_item(style_id: str) -> dict[str, Any]:
    return next(deepcopy(item) for item in STYLE_CATALOG if item["style_id"] == style_id)


FORM_FIT_LIMIT = 6


def _canonical_form_selection(material_summary: dict) -> tuple[str, str]:
    selection = material_summary.get("form_selection")
    if not isinstance(selection, dict):
        return "", ""
    form_type = str(selection.get("form_type") or "").strip()
    presentation_mode = str(selection.get("presentation_mode") or "").strip()
    if form_type not in {
        "solo_talk",
        "ip_qa",
        "vlog_process",
        "onsite_case_comparison",
    }:
        return "", ""
    if presentation_mode not in {"human", "digital_human", "hybrid"}:
        return "", ""
    return form_type, presentation_mode


def _has_material_kind(material_summary: dict, kind: str) -> bool:
    assets = material_summary.get("assets") or material_summary.get("available_assets") or []
    return any(
        isinstance(asset, dict) and str(asset.get("kind") or "").strip() == kind
        for asset in assets
    )


def _bounded_form_fit(value: int) -> int:
    return max(-FORM_FIT_LIMIT, min(int(value), FORM_FIT_LIMIT))


def _form_fit_score(
    style_id: str,
    form_type: str,
    presentation_mode: str,
    material_summary: dict,
) -> tuple[int, str]:
    if form_type == "ip_qa":
        if style_id == "dense_ip_talk":
            score = 5 + int(presentation_mode in {"human", "hybrid"})
            return _bounded_form_fit(score), "支持问题卡与人物主讲"
        return 0, "未启用问题卡优先适配"

    if form_type == "vlog_process" and _has_material_kind(
        material_summary, "real_process_video"
    ):
        process_fit = {
            "rhythm_montage": 6,
            "emotional_documentary": 4,
            "cinematic_brand": 3,
            "faceless_explainer": -6,
        }.get(style_id, 0)
        if process_fit:
            reason = (
                "真实过程素材适配"
                if process_fit > 0
                else "真实过程素材不适合无真人讲解"
            )
            return _bounded_form_fit(process_fit), reason
    return 0, "未启用形式适配"


def build_style_candidates(
    copy_package: dict,
    benchmark_analysis: dict,
    material_summary: dict,
    *,
    offset: int = 0,
    limit: int = 4,
) -> list[dict]:
    text = _content_text(copy_package, benchmark_analysis, material_summary)
    form_type, presentation_mode = _canonical_form_selection(material_summary)
    scores: list[tuple[int, int, str, int, str]] = []
    for order, item in enumerate(STYLE_CATALOG):
        style_id = str(item["style_id"])
        content_score = sum(3 for signal in SIGNALS[style_id] if signal in text)
        if material_summary.get("screen_recording") and style_id in {
            "dense_ip_talk",
            "rhythm_montage",
            "faceless_explainer",
        }:
            content_score += 4
        if material_summary.get("talking_head") and style_id in {
            "dense_ip_talk",
            "emotional_documentary",
        }:
            content_score += 2
        if material_summary.get("product_shots") and style_id == "cinematic_brand":
            content_score += 5
        form_fit, form_fit_reason = _form_fit_score(
            style_id, form_type, presentation_mode, material_summary
        )
        score = content_score + form_fit
        scores.append((score, -order, style_id, form_fit, form_fit_reason))
    ranked = [item[2] for item in sorted(scores, reverse=True)]
    if ranked:
        rotation = max(0, int(offset)) % len(ranked)
        ranked = ranked[rotation:] + ranked[:rotation]
    cards: list[dict] = []
    for index, style_id in enumerate(ranked[: max(3, min(int(limit), 6))]):
        card = _catalog_item(style_id)
        score, _, _, form_fit, form_fit_reason = next(
            item for item in scores if item[2] == style_id
        )
        content_score = score - form_fit
        recommendation_reason = (
            f"检测到 {content_score} 分内容匹配信号，适合本条的素材结构和表达节奏。"
            if content_score
            else "当前内容没有强制风格信号，按稳定交付和本地处理能力推荐。"
        )
        if form_type:
            recommendation_reason = (
                f"{recommendation_reason} 形式适配 {form_fit:+d} 分：{form_fit_reason}。"
            )
        card.update(
            {
                "style_version": STYLE_VERSION,
                "recommended": index == 0,
                "recommendation_reason": recommendation_reason,
                "score": score,
                "primary_renderer": "HyperFrames",
                "preview_state": "pending",
            }
        )
        cards.append(card)
    return cards


def rank_styles_for_form(
    *,
    form: str | None = None,
    selected_form: str | None = None,
    candidates: list[dict[str, Any]],
) -> FormStyleRanking:
    """Return an ordered style list while preserving the confirmed form verbatim."""
    if form is not None and selected_form is not None and str(form).strip() != str(selected_form).strip():
        raise ValueError("所选剪辑风格与已确认的视频形式不一致")
    confirmed_form = str(form if form is not None else selected_form or "").strip()
    if not confirmed_form:
        raise ValueError("缺少已确认的视频形式，无法排序剪辑风格")

    ranked = sorted(
        (deepcopy(candidate) for candidate in candidates),
        key=lambda candidate: -float(candidate.get("score", 0)),
    )
    return FormStyleRanking(form=confirmed_form, candidates=ranked)


def validate_style_selection(candidates: list[dict], payload: dict) -> dict:
    style_id = str(payload.get("style_id") or "").strip()
    card = next((item for item in candidates if item.get("style_id") == style_id), None)
    if card is None:
        raise ValueError("所选风格不在当前候选中，请刷新后重新选择")
    supplied = payload.get("parameters") or {}
    if not isinstance(supplied, dict):
        raise ValueError("风格参数格式无效")
    unknown = set(supplied) - ALLOWED_PARAMETERS
    if unknown:
        raise ValueError(f"风格参数不受支持：{', '.join(sorted(unknown))}")
    normalized = deepcopy(card.get("parameters") or {})
    normalized.update(supplied)
    if normalized.get("pace") not in {"slow", "medium", "fast"}:
        raise ValueError("剪辑节奏仅支持 slow、medium 或 fast")
    if normalized.get("caption_density") not in {"low", "medium", "high"}:
        raise ValueError("字幕密度仅支持 low、medium 或 high")
    normalized["pip"] = bool(normalized.get("pip"))
    for key in ("transition_intensity", "color_intensity"):
        try:
            normalized[key] = max(1, min(int(normalized.get(key) or 1), 3))
        except (TypeError, ValueError) as error:
            raise ValueError(f"{key} 必须是 1 到 3 的整数") from error
    normalized["custom_requirements"] = str(
        normalized.get("custom_requirements") or ""
    ).strip()[:1000]
    return {
        "style_id": style_id,
        "style_version": str(card.get("style_version") or STYLE_VERSION),
        "name_zh": str(card.get("name_zh") or style_id),
        "parameters": normalized,
        "capabilities": list(card.get("capabilities") or []),
        "paid_services": list(card.get("paid_services") or []),
        "primary_renderer": "HyperFrames",
    }


def _split_sentences(script: str) -> list[str]:
    return [item.strip() for item in re.split(r"(?<=[。！？!?；;])", script) if item.strip()]


def _script_timeline(script: str) -> list[dict[str, Any]]:
    sentences = _split_sentences(script) or ([script.strip()] if script.strip() else [])
    cursor = 0.0
    timeline: list[dict[str, Any]] = []
    for index, text in enumerate(sentences):
        duration = max(1.1, min(6.0, len(re.sub(r"\s+", "", text)) / 4.2))
        end = round(cursor + duration, 2)
        emphasis = re.sub(r"[，。！？；：,.!?;:\s]", "", text)[:8]
        timeline.append(
            {
                "index": index + 1,
                "start": round(cursor, 2),
                "end": end,
                "text": text,
                "subtitle_emphasis": emphasis,
                "scene_intent": "人物口播" if index % 2 == 0 else "同语义证据或界面",
                "editing_note": "句首关键词快速入场，句尾留出阅读时间",
            }
        )
        cursor = end
    return timeline


def _timeline_coverage_ratio(segments: list[dict[str, Any]], duration: float) -> float | None:
    if duration <= 0:
        return None

    intervals: list[tuple[float, float]] = []
    for segment in segments:
        start = max(0.0, min(float(segment["start"]), duration))
        end = max(0.0, min(float(segment["end"]), duration))
        if end > start:
            intervals.append((start, end))
    intervals.sort()

    covered = 0.0
    merged_start: float | None = None
    merged_end: float | None = None
    for start, end in intervals:
        if merged_end is None or start > merged_end:
            if merged_start is not None:
                covered += merged_end - merged_start
            merged_start, merged_end = start, end
        else:
            merged_end = max(merged_end, end)
    if merged_start is not None:
        covered += merged_end - merged_start
    return min(1.0, covered / duration)


def _benchmark_payload(analysis: dict) -> dict[str, Any]:
    transcript = analysis.get("transcript") or {}
    if isinstance(transcript, str):
        transcript = {"text": transcript, "segments": []}
    raw_segments = list(transcript.get("segments") or analysis.get("segments") or [])
    segments: list[dict[str, Any]] = []
    for item in raw_segments:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or item.get("spoken_text") or "").strip()
        if not text:
            continue
        segments.append(
            {
                **item,
                "start": round(float(item.get("start") or 0), 3),
                "end": round(float(item.get("end") or 0), 3),
                "text": text,
            }
        )
    segments.sort(key=lambda item: (item["start"], item["end"]))
    reported_text = str(
        transcript.get("text") or analysis.get("transcript_text") or ""
    ).strip()
    # Timestamped ASR segments are canonical because summary text may be truncated upstream.
    full_segment_text = "".join(str(item["text"]) for item in segments).strip()
    text = full_segment_text or reported_text
    duration = max(0.0, float(analysis.get("duration_seconds") or 0))
    last_timestamp = max((float(item["end"]) for item in segments), default=0.0)
    coverage_ratio = _timeline_coverage_ratio(segments, duration)
    return {
        "transcript": text,
        "segments": segments,
        "transcript_completeness": {
            "source": "all_timestamp_segments" if segments else "reported_text_only",
            "segment_count": len(segments),
            "last_timestamp": round(last_timestamp, 3),
            "video_duration": round(duration, 3),
            "timeline_coverage_ratio": round(coverage_ratio, 3)
            if coverage_ratio is not None
            else None,
            "all_segments_included": bool(segments) and text == full_segment_text,
            "reported_text_was_shorter": bool(
                reported_text
                and len(re.sub(r"\s+", "", reported_text))
                < len(re.sub(r"\s+", "", full_segment_text))
            ),
        },
        "timeline": list(analysis.get("timeline") or []),
        "visual_nodes": list(analysis.get("visual_nodes") or []),
        "transitions": list(analysis.get("transitions") or []),
        "pip_changes": list(analysis.get("pip_changes") or []),
        "subtitle_changes": list(analysis.get("subtitle_changes") or []),
        "emotion_changes": list(analysis.get("emotion_changes") or []),
    }


def build_content_review(
    copy_package: dict,
    benchmark_analysis: dict,
    material_summary: dict,
    account: dict | None = None,
) -> dict:
    primary_script = str(
        copy_package.get("short_script") or copy_package.get("shootable_script") or ""
    ).strip()
    alternate_script = str(copy_package.get("long_script") or "").strip()
    benchmark = _benchmark_payload(benchmark_analysis)
    retained = list((benchmark_analysis.get("summary") or {}).get("reusable_rules") or [])
    title = str(copy_package.get("title") or "待确认标题").strip()
    hook = str(copy_package.get("hook") or "").strip()
    facts = list(copy_package.get("fact_ledger") or [])
    evidence = copy_package.get("evidence")
    if not facts and evidence:
        facts.append(
            {
                "statement": str(evidence),
                "source": str(copy_package.get("evidence_source") or "待补充来源"),
                "authorized": bool(copy_package.get("evidence_authorized")),
                "allowed_positions": ["正文", "证据窗"],
                "confirmed": False,
            }
        )
    autofill = {
        "title": title,
        "hook": hook,
        "primary_script": primary_script,
        "alternate_script": alternate_script,
        "description": str(copy_package.get("description") or "").strip(),
        "tags": list(copy_package.get("tags") or []),
        "cover_variants": list(copy_package.get("cover_variants") or []),
        "subtitle_emphasis": [
            item["subtitle_emphasis"] for item in _script_timeline(primary_script)
        ],
        "visual_notes": list(copy_package.get("visual_cards") or []),
        "cta": str(copy_package.get("cta") or "").strip(),
    }
    review = {
        "benchmark": benchmark,
        "rewrite": {
            "primary": {
                "label": "15-25秒主稿",
                "script": primary_script,
                "estimated_seconds": round(
                    _script_timeline(primary_script)[-1]["end"]
                    if _script_timeline(primary_script)
                    else 0.0,
                    2,
                ),
                "timeline": _script_timeline(primary_script),
            },
            "alternate": {
                "label": "45-60秒人工备选稿",
                "script": alternate_script,
                "estimated_seconds": round(
                    _script_timeline(alternate_script)[-1]["end"]
                    if _script_timeline(alternate_script)
                    else 0.0,
                    2,
                ),
                "timeline": _script_timeline(alternate_script),
                "auto_render": False,
            },
        },
        "change_analysis": [
            {
                "dimension": "结构与节奏",
                "retained": retained or ["仅迁移对标的结构、节奏和信息密度"],
                "changed": "人物观点、措辞、事实与行动建议均改为当前 IP 的原创表达",
                "reason": "保留可复用的注意力结构，同时避免逐句仿写和素材复制",
                "originality_boundary": "不得复用对标原声、逐句文案或未授权画面",
                "risk": "事实、数字和案例仍需依据事实账本逐条确认",
            }
        ],
        "fact_ledger": facts,
        "material_summary": deepcopy(material_summary),
        "autofill": autofill,
        "account_context": _build_account_context(copy_package, account or {}),
        "delivery_profile": _build_delivery_profile(copy_package),
        "content_revision": 1,
        "frozen_at": _now_iso(),
    }
    review["script_fingerprint"] = _json_fingerprint(
        {"primary_script": primary_script, "title": title, "revision": 1}
    )
    return review


def validate_content_confirmation(review: dict) -> None:
    completeness = dict((review.get("benchmark") or {}).get("transcript_completeness") or {})
    coverage = completeness.get("timeline_coverage_ratio")
    if not completeness.get("all_segments_included"):
        raise ValueError("对标逐字稿不完整，请重新转写后再确认")
    if (
        str(completeness.get("source") or "") != "all_timestamp_segments"
        or float(completeness.get("video_duration") or 0) <= 0
        or coverage is None
    ):
        raise ValueError("对标逐字稿时长或来源不明，请重新转写后再确认")
    if float(coverage) < 0.85:
        raise ValueError("对标逐字稿不完整：时间轴覆盖不足85%")
    autofill = dict(review.get("autofill") or {})
    primary_script = str(autofill.get("primary_script") or "").strip()
    if not primary_script:
        raise ValueError("15-25秒主稿为空，不能确认")
    for fact in list(review.get("fact_ledger") or []):
        if not isinstance(fact, dict):
            raise ValueError("事实账本包含无法核验的条目，请删除或重新确认")
        if fact.get("confirmed") is not True or fact.get("authorized") is not True:
            statement = str(fact.get("statement") or "未命名风险事实").strip()
            raise ValueError(
                f"风险事实尚未确认或素材未授权，请删除或明确确认：{statement}"
            )
    context = dict(review.get("account_context") or {})
    for key in ("content_lane", "audience", "video_direction"):
        if not str(context.get(key) or "").strip():
            raise ValueError(f"内容复核缺少必要字段：{key}")


def refreeze_content(review: dict, updates: dict, revision_dir: Path) -> dict:
    unknown = set(updates) - EDITABLE_FIELDS
    if unknown:
        raise ValueError(f"包含不可编辑字段：{', '.join(sorted(unknown))}")
    revised = deepcopy(review)
    autofill = dict(revised.get("autofill") or {})
    for key, value in updates.items():
        if key == "fact_confirmations":
            facts = deepcopy(revised.get("fact_ledger") or [])
            seen: set[int] = set()
            for confirmation in list(value or []):
                if not isinstance(confirmation, dict):
                    raise ValueError("事实确认格式无效")
                index = confirmation.get("index")
                if not isinstance(index, int) or index < 0 or index >= len(facts):
                    raise ValueError("事实确认指向了不存在的条目")
                if index in seen:
                    raise ValueError("同一事实不能重复确认")
                seen.add(index)
                facts[index]["confirmed"] = confirmation.get("confirmed") is True
                facts[index]["authorized"] = confirmation.get("authorized") is True
            revised["fact_ledger"] = facts
            continue
        if key == "account_context":
            context = deepcopy(revised.get("account_context") or {})
            if isinstance(value, dict):
                context.update(deepcopy(value))
            revised["account_context"] = _normalize_account_context(context)
            continue
        if key == "delivery_profile":
            profile = deepcopy(revised.get("delivery_profile") or {})
            if isinstance(value, dict):
                profile.update(deepcopy(value))
            revised["delivery_profile"] = _normalize_delivery_profile(profile)
            continue
        if key in {"tags", "cover_variants", "subtitle_emphasis", "visual_notes"}:
            autofill[key] = list(value or [])
        else:
            autofill[key] = str(value or "").strip()
    revised["autofill"] = autofill
    primary = str(autofill.get("primary_script") or "").strip()
    alternate = str(autofill.get("alternate_script") or "").strip()
    revised.setdefault("rewrite", {}).setdefault("primary", {}).update(
        {
            "script": primary,
            "timeline": _script_timeline(primary),
            "estimated_seconds": (
                _script_timeline(primary)[-1]["end"] if _script_timeline(primary) else 0.0
            ),
        }
    )
    revised["rewrite"].setdefault("alternate", {}).update(
        {
            "script": alternate,
            "timeline": _script_timeline(alternate),
            "estimated_seconds": (
                _script_timeline(alternate)[-1]["end"] if _script_timeline(alternate) else 0.0
            ),
            "auto_render": False,
        }
    )
    revised["content_revision"] = int(review.get("content_revision") or 0) + 1
    revised["frozen_at"] = _now_iso()
    revised["script_fingerprint"] = _json_fingerprint(
        {
            "primary_script": primary,
            "title": autofill.get("title"),
            "revision": revised["content_revision"],
        }
    )
    revision_dir.mkdir(parents=True, exist_ok=True)
    destination = revision_dir / f"revision-{revised['content_revision'] - 1:04d}.json"
    temporary = destination.with_suffix(".tmp")
    temporary.write_text(json.dumps(review, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(destination)
    return revised


def _font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = (
        "/System/Library/Fonts/PingFang.ttc",
        "/System/Library/Fonts/STHeiti Medium.ttc",
        "/Library/Fonts/SourceHanSansSC-Regular.otf",
    )
    for candidate in candidates:
        if Path(candidate).is_file():
            try:
                return ImageFont.truetype(candidate, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def _wrapped(text: str, width: int) -> list[str]:
    compact = re.sub(r"\s+", " ", text).strip()
    return [compact[index : index + width] for index in range(0, len(compact), width)] or [""]


def render_style_storyboards(
    candidates: list[dict], review: dict, output_dir: Path
) -> list[dict]:
    output_dir.mkdir(parents=True, exist_ok=True)
    title = str((review.get("autofill") or {}).get("title") or "待确认标题")
    timeline = list(((review.get("rewrite") or {}).get("primary") or {}).get("timeline") or [])
    beats = [str(item.get("text") or "") for item in timeline[:3]]
    while len(beats) < 3:
        beats.append(title)
    results: list[dict] = []
    palettes = (
        ("#0B0D10", "#FF5A3D", "#F5F7FA"),
        ("#111827", "#22C55E", "#F8FAFC"),
        ("#171717", "#FACC15", "#FFFFFF"),
        ("#0F172A", "#38BDF8", "#F8FAFC"),
    )
    for index, candidate in enumerate(candidates):
        style_dir = output_dir / str(candidate["style_id"])
        style_dir.mkdir(parents=True, exist_ok=True)
        destination = style_dir / "storyboard.jpg"
        background, accent, foreground = palettes[index % len(palettes)]
        canvas = Image.new("RGB", (360, 640), background)
        draw = ImageDraw.Draw(canvas)
        draw.rectangle((0, 0, 360, 8), fill=accent)
        draw.text((22, 24), str(candidate["name_zh"]), font=_font(24), fill=foreground)
        draw.text((22, 58), "HYPERFRAMES STYLE PREVIEW", font=_font(10), fill=accent)
        for frame_index, beat in enumerate(beats):
            top = 92 + frame_index * 166
            draw.rounded_rectangle(
                (20, top, 340, top + 146), radius=6, fill="#161B22", outline="#343A46"
            )
            draw.text((34, top + 14), f"0{frame_index + 1}", font=_font(12), fill=accent)
            line_y = top + 42
            for line in _wrapped(beat, 16)[:3]:
                draw.text((34, line_y), line, font=_font(17), fill=foreground)
                line_y += 25
            feature = str(candidate.get("editing_features", ["语义动效"])[frame_index % 4])
            draw.text((34, top + 119), feature, font=_font(11), fill="#AEB8C8")
        draw.text((22, 604), "低成本分镜预览 · 最终渲染前仍需确认", font=_font(11), fill="#AEB8C8")
        canvas.save(destination, "JPEG", quality=90)
        item = deepcopy(candidate)
        item.update(
            {
                "storyboard_path": str(destination),
                "preview_state": "storyboard_ready",
                "preview_type": "storyboard",
            }
        )
        results.append(item)
    return results
