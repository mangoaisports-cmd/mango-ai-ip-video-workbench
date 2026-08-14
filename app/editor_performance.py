from __future__ import annotations

import json
import os
import re
from copy import deepcopy
from pathlib import Path
from typing import Any


PROFILE_PATH = (
    Path(__file__).resolve().parents[1] / "config" / "editor_performance_profile.json"
)
PROFILE_ENV_VAR = "MANGO_EDITOR_PERFORMANCE_PROFILE"
PUBLIC_DEFAULT_PROFILE: dict[str, Any] = {
    "version": "public-default-v1",
    "source": "built-in public defaults",
    "metrics": {
        "two_second_bounce_rate": None,
        "five_second_completion_rate": None,
        "average_watch_seconds": None,
        "latest_cover_ctr": None,
        "average_item_ctr": None,
    },
    "defaults": {
        "hook_window_seconds": 2.0,
        "primary_duration": {"min": 15, "target": 20, "max": 25},
        "alternate_duration": {"min": 45, "target": 52, "max": 60},
    },
    "positive_signals": ["真实结果", "可核对", "具体步骤", "工作流"],
    "negative_signals": ["空泛观点", "夸张承诺", "泛化新闻"],
    "publication_negative_patterns": ["保证爆款", "一键躺赢", "立刻翻倍"],
}
CLAUSE_PATTERN = re.compile(r"[^。！？!?；;，,\n]+[。！？!?；;，,]?")


def load_editor_performance_profile(path: Path | None = None) -> dict[str, Any]:
    configured_path = os.getenv(PROFILE_ENV_VAR, "").strip()
    profile_path = Path(path) if path else (
        Path(configured_path).expanduser()
        if configured_path
        else PROFILE_PATH if PROFILE_PATH.is_file() else None
    )
    if profile_path is None:
        return deepcopy(PUBLIC_DEFAULT_PROFILE)
    loaded = json.loads(profile_path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError("编辑器性能配置必须是 JSON 对象")
    return loaded


def _compact_text(value: Any) -> str:
    return re.sub(r"\s+", "", str(value or "")).strip()


def estimate_spoken_seconds(text: str, chars_per_second: float = 4.4) -> float:
    if chars_per_second <= 0:
        raise ValueError("chars_per_second 必须大于 0")
    characters = len(_compact_text(text))
    return round(characters / chars_per_second, 2)


def publication_risk_hits(
    text: str, profile: dict[str, Any] | None = None
) -> list[str]:
    active = profile or load_editor_performance_profile()
    source = str(text or "")
    return [
        str(pattern)
        for pattern in active.get("publication_negative_patterns", [])
        if str(pattern) and str(pattern) in source
    ]


def _in_duration(text: str, duration: dict[str, Any]) -> bool:
    seconds = estimate_spoken_seconds(text)
    return float(duration["min"]) <= seconds <= float(duration["max"])


def _sentences(value: Any) -> list[str]:
    text = str(value or "").strip()
    return [item.strip() for item in CLAUSE_PATTERN.findall(text) if item.strip()]


def _first_two_signal_hits(text: str, profile: dict[str, Any]) -> list[str]:
    opening = _compact_text(text)[:9].lower()
    hits = [
        str(signal)
        for signal in profile.get("positive_signals", [])
        if str(signal).lower() in opening
    ]
    if re.search(r"\d", opening):
        hits.append("数字")
    return hits


def _finish_sentence(value: Any) -> str:
    text = str(value or "").strip(" ，,。；;\n")
    if not text:
        return ""
    return text + ("" if text.endswith(("。", "？", "！", "?", "!")) else "。")


def _build_primary_script(
    package: dict[str, Any], duration: dict[str, Any], *, evidence_first: bool = False
) -> str:
    minimum_chars = int(float(duration["min"]) * 4.4)
    maximum_chars = int(float(duration["max"]) * 4.4)
    preferred_fields = (
        ("result", "evidence", "hook", "cta")
        if evidence_first
        else ("hook", "result", "evidence", "cta")
    )
    preferred = [_finish_sentence(package.get(field)) for field in preferred_fields]
    candidates = [] if evidence_first else _sentences(package.get("short_script"))
    candidates.extend(item for item in preferred if item)
    candidates.extend(_sentences(package.get("shootable_script")))

    selected: list[str] = []
    seen: set[str] = set()
    for clause in candidates:
        normalized = clause.strip(" ，,。；;")
        if not normalized or normalized in seen:
            continue
        proposed = "".join(selected + [clause])
        if len(_compact_text(proposed)) > maximum_chars:
            continue
        selected.append(clause)
        seen.add(normalized)
        if len(_compact_text("".join(selected))) >= minimum_chars:
            break

    if not selected:
        return _finish_sentence(package.get("hook") or package.get("shootable_script"))

    cta = _finish_sentence(package.get("cta"))
    compact_cta = cta.strip(" ，,。；;")
    if cta and compact_cta not in _compact_text("".join(selected)):
        while len(selected) > 1 and len(_compact_text("".join(selected) + cta)) > maximum_chars:
            selected.pop()
        if len(_compact_text("".join(selected) + cta)) <= maximum_chars:
            selected.append(cta)
    return "\n".join(selected)


def build_script_variants(
    package: dict[str, Any], profile: dict[str, Any] | None = None
) -> dict[str, Any]:
    active = profile or load_editor_performance_profile()
    primary_duration = active["defaults"]["primary_duration"]
    alternate_duration = active["defaults"]["alternate_duration"]
    supplied_short = str(package.get("short_script") or "").strip()
    supplied_long = str(package.get("long_script") or "").strip()
    current_script = str(package.get("shootable_script") or "").strip()
    digital_primary = package.get("production_mode") == "digital_human_primary"
    supplied_short_ready = bool(
        supplied_short
        and _in_duration(supplied_short, primary_duration)
        and (
            not digital_primary
            or _first_two_signal_hits(supplied_short, active)
        )
    )
    current_script_ready = bool(
        current_script
        and _in_duration(current_script, primary_duration)
        and (
            not digital_primary
            or _first_two_signal_hits(current_script, active)
        )
    )

    if supplied_short_ready:
        short_script = supplied_short
    elif supplied_short:
        short_script = _build_primary_script(
            package, primary_duration, evidence_first=digital_primary
        )
    elif current_script_ready:
        short_script = current_script
    else:
        short_script = _build_primary_script(
            package, primary_duration, evidence_first=digital_primary
        )

    if supplied_long:
        long_script = supplied_long
    elif current_script and current_script != short_script:
        long_script = current_script
    else:
        long_script = short_script

    primary_seconds = estimate_spoken_seconds(short_script)
    alternate_seconds = estimate_spoken_seconds(long_script)
    primary = {
        "id": "short_15_25",
        "label": "15-25秒默认短版",
        "script": short_script,
        "target_seconds": primary_duration["target"],
        "estimated_seconds": primary_seconds,
        "within_target": _in_duration(short_script, primary_duration),
        "render_default": True,
        "manual_only": False,
    }
    alternate = {
        "id": "long_45_60",
        "label": "45-60秒人工备选",
        "script": long_script,
        "target_seconds": alternate_duration["target"],
        "estimated_seconds": alternate_seconds,
        "within_target": _in_duration(long_script, alternate_duration),
        "render_default": False,
        "manual_only": True,
    }
    return {
        "short_script": short_script,
        "long_script": long_script,
        "shootable_script": short_script,
        "script_variants": {"primary": primary, "alternate": alternate},
    }


def build_editor_recommendations(
    package: dict[str, Any], profile: dict[str, Any] | None = None
) -> dict[str, Any]:
    active = profile or load_editor_performance_profile()
    rendered_opening = str(
        package.get("short_script")
        or package.get("shootable_script")
        or package.get("hook")
        or ""
    )
    first_two_seconds = _compact_text(rendered_opening)[:9]
    first_two_hits = _first_two_signal_hits(rendered_opening, active)
    combined = "\n".join(
        str(package.get(field) or "")
        for field in ("title", "hook", "short_script", "shootable_script")
    )
    lower_combined = combined.lower()
    signal_hits = [
        str(signal)
        for signal in active.get("positive_signals", [])
        if str(signal).lower() in lower_combined
    ]
    risk_hits = publication_risk_hits(combined, active)
    return {
        "profile_version": active["version"],
        "source": active["source"],
        "hook_window_seconds": active["defaults"]["hook_window_seconds"],
        "first_two_seconds": first_two_seconds,
        "first_two_seconds_signal_hits": first_two_hits,
        "first_two_seconds_passed": bool(first_two_hits),
        "preferred_signals": active["positive_signals"],
        "signal_hits": signal_hits,
        "cover_formula": "目标受众一眼识别 + 具体结果 + 克制表达",
        "publication_risk_hits": risk_hits,
        "publication_ready": not risk_hits,
        "diagnostic": {
            "two_second_bounce_rate": active["metrics"]["two_second_bounce_rate"],
            "goal": "真实冲突、结果、数字凭证或可核对过程前置",
        },
    }


def rank_topic_candidates(
    candidates: list[dict[str, Any]],
    package: dict[str, Any],
    profile: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    active = profile or load_editor_performance_profile()
    ranked: list[dict[str, Any]] = []
    for index, candidate in enumerate(candidates):
        item = deepcopy(candidate)
        candidate_text = " ".join(
            str(item.get(field) or "")
            for field in ("title", "cover", "angle", "reason")
        ).lower()
        hits = [
            str(signal)
            for signal in active.get("positive_signals", [])
            if str(signal).lower() in candidate_text
        ]
        penalties = [
            str(signal)
            for signal in active.get("negative_signals", [])
            if str(signal).lower() in candidate_text
        ]
        base_score = float(item.get("score") or 0)
        item["editor_signal_hits"] = hits
        item["editor_negative_hits"] = penalties
        item["editor_signal_score"] = round(
            base_score + len(hits) * 8 - len(penalties) * 20, 2
        )
        item["_original_order"] = index
        ranked.append(item)

    ranked.sort(
        key=lambda item: (-item["editor_signal_score"], item["_original_order"])
    )
    for index, item in enumerate(ranked):
        item.pop("_original_order", None)
        item["rank"] = index + 1
        item["recommended"] = index == 0
    return ranked
