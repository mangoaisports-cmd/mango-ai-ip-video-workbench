from __future__ import annotations

from difflib import SequenceMatcher
from typing import Any

SPEECH_CRITICAL_TERMS = ("交付", "核对", "先锋队")


def _round(value: float | None, digits: int = 2) -> float | None:
    return None if value is None else round(float(value), digits)


def _seconds_label(value: float) -> str:
    rounded = round(float(value), 1)
    return str(int(rounded)) if rounded.is_integer() else str(rounded)


def _funnel_entry(
    value: float | None,
    *,
    baseline: float | None = None,
    unit: str = "%",
) -> dict[str, Any]:
    if value is None:
        return {
            "state": "unsupported",
            "value": None,
            "baseline": _round(baseline),
            "unit": unit,
            "message": "平台暂未提供",
        }
    return {
        "state": "available",
        "value": _round(value),
        "baseline": _round(baseline),
        "unit": unit,
        "message": "",
    }


def _mapped_actual_slice(
    matcher: SequenceMatcher[str], expected_start: int, length: int
) -> str:
    for _, i1, i2, j1, j2 in matcher.get_opcodes():
        if i1 <= expected_start < i2:
            offset = min(expected_start - i1, max(j2 - j1, 0))
            return matcher.b[j1 + offset : j1 + offset + length]
    return ""


def _speech_timeline(
    actual: str, segments: list[dict[str, Any]]
) -> dict[str, float] | None:
    for segment in segments:
        text = "".join(str(segment.get("text") or "").split()).lower()
        if actual and actual.lower() in text:
            return {
                "start": float(segment.get("start") or 0),
                "end": float(segment.get("end") or 0),
            }
    return None


def _build_speech_qa(
    speech_verification: dict[str, Any] | None,
) -> dict[str, Any]:
    speech = speech_verification or {}
    expected = str(speech.get("expected_normalized") or "")
    actual = str(speech.get("actual_normalized") or "")
    if not expected or not actual:
        return {
            "state": "unavailable",
            "hard_failure": False,
            "replacements": [],
            "message": "尚无可用于复盘的语音核验文本",
        }

    matcher: SequenceMatcher[str] = SequenceMatcher(
        None, expected, actual, autojunk=False
    )
    segments = speech.get("segments") or []
    replacements = []
    for term in SPEECH_CRITICAL_TERMS:
        search_from = 0
        while True:
            start = expected.find(term, search_from)
            if start < 0:
                break
            search_from = start + len(term)
            observed = _mapped_actual_slice(matcher, start, len(term))
            if not observed or observed == term:
                continue
            replacements.append(
                {
                    "expected": term,
                    "actual": observed,
                    "timeline": _speech_timeline(observed, segments),
                    "severity": "hard_failure",
                }
            )

    return {
        "state": "failed" if replacements else "passed",
        "hard_failure": bool(replacements),
        "replacements": replacements,
        "message": (
            "发现关键业务词疑似错读，需重新核验语音"
            if replacements
            else "未发现关键业务词错读"
        ),
    }


def build_platform_metrics_analysis(
    platform_record: dict[str, Any],
    *,
    speech_verification: dict[str, Any] | None = None,
) -> dict[str, Any]:
    retention = platform_record.get("retention_metrics") or {}
    baseline = platform_record.get("account_baseline") or {}
    raw_sample_size = baseline.get("sample_size")
    sample_size = (
        int(raw_sample_size) if raw_sample_size not in (None, "") else None
    )
    confidence = (
        "low"
        if sample_size is None or sample_size < 20
        else ("medium" if sample_size < 100 else "high")
    )

    two_second = retention.get("two_second_bounce_rate")
    baseline_two_second = baseline.get("average_two_second_bounce_rate")
    five_second = retention.get("five_second_completion_rate")
    baseline_five_second = baseline.get(
        "average_five_second_completion_rate"
    )
    duration = retention.get("duration_seconds")
    average_watch = retention.get("average_watch_seconds")
    full_completion = retention.get("full_completion_rate")

    funnel = {
        "two_second_bounce_rate": _funnel_entry(
            two_second, baseline=baseline_two_second
        ),
        "three_second_completion_rate": _funnel_entry(
            retention.get("three_second_completion_rate")
        ),
        "five_second_completion_rate": _funnel_entry(
            five_second, baseline=baseline_five_second
        ),
        "average_watch_seconds": _funnel_entry(
            average_watch,
            baseline=baseline.get("average_watch_seconds"),
            unit="秒",
        ),
        "full_completion_rate": _funnel_entry(full_completion),
    }

    comparison = {
        "two_second_bounce_rate": {
            "current": _round(two_second),
            "baseline": _round(baseline_two_second),
            "delta": (
                _round(float(two_second) - float(baseline_two_second))
                if two_second is not None and baseline_two_second is not None
                else None
            ),
        },
        "five_second_completion_rate": {
            "current": _round(five_second),
            "baseline": _round(baseline_five_second),
            "delta": (
                _round(float(five_second) - float(baseline_five_second))
                if five_second is not None and baseline_five_second is not None
                else None
            ),
        },
    }

    repairs = []
    if (
        two_second is not None
        and baseline_two_second is not None
        and float(two_second) - float(baseline_two_second) >= 3
    ):
        repairs.append(
            {
                "metric": "two_second_bounce_rate",
                "current": _round(two_second),
                "baseline": _round(baseline_two_second),
                "delta": _round(float(two_second) - float(baseline_two_second)),
                "evidence": "前2秒跳出高于账号平均至少3个百分点",
                "timeline_range": "0-2s",
                "action": "真实冲突、结果或问题立即前置，并移除首帧空画面。",
                "priority": 1,
            }
        )
    if (
        five_second is not None
        and baseline_five_second is not None
        and float(five_second) < float(baseline_five_second) * 0.75
    ):
        repairs.append(
            {
                "metric": "five_second_completion_rate",
                "current": _round(five_second),
                "baseline": _round(baseline_five_second),
                "delta": _round(float(five_second) - float(baseline_five_second)),
                "evidence": "5秒完播低于账号平均的75%",
                "timeline_range": "2-5s",
                "action": "删除重复提问和解释，三个判断点各控制在约1秒。",
                "priority": 2,
            }
        )
    duration_value = (
        float(duration) if duration not in (None, 0) else None
    )
    watch_ratio = (
        float(average_watch) / float(duration)
        if average_watch is not None and duration not in (None, 0)
        else None
    )
    if watch_ratio is not None and watch_ratio < 0.30:
        repair_end = min(duration_value or 16.0, 16.0)
        if duration_value is not None and duration_value < 15:
            conclusion_by = max(2.0, duration_value * 0.5)
            watch_action = (
                f"把判断结论提前到第{_seconds_label(conclusion_by)}秒前，"
                "并删除低信息密度片段。"
            )
        else:
            watch_action = "主版压缩到15-16秒，并把判断结论提前到第10秒前。"
        repairs.append(
            {
                "metric": "average_watch_ratio",
                "current": _round(watch_ratio * 100),
                "baseline": 30.0,
                "delta": _round(watch_ratio * 100 - 30),
                "evidence": "平均观看不足视频时长的30%",
                "timeline_range": f"0-{_seconds_label(repair_end)}s",
                "action": watch_action,
                "priority": 3,
            }
        )
    if full_completion is not None and float(full_completion) < 5:
        ending = duration_value or 16.0
        ending_start = max(0.0, ending - 2.0)
        repairs.append(
            {
                "metric": "full_completion_rate",
                "current": _round(full_completion),
                "baseline": 5.0,
                "delta": _round(float(full_completion) - 5),
                "evidence": "完整完播率低于5%",
                "timeline_range": (
                    f"{_seconds_label(ending_start)}-"
                    f"{_seconds_label(ending)}s"
                ),
                "action": "删除冷流量强转化，只保留一个低成本评论问题。",
                "priority": 4,
            }
        )

    speech_qa = _build_speech_qa(speech_verification)
    if repairs:
        summary = "当前作品主要损失发生在前5秒，需先修开头和信息密度。"
    else:
        summary = "现有留存未触发首版硬阈值，继续收集样本。"
    if speech_qa["hard_failure"]:
        summary += " 同时存在关键业务词错读，语音需先修复。"

    return {
        "summary": summary,
        "confidence": confidence,
        "sample_size": sample_size,
        "funnel": funnel,
        "comparison": comparison,
        "repair_recommendations": repairs,
        "speech_qa": speech_qa,
        "metric_provenance": platform_record.get("metric_provenance") or {},
    }
