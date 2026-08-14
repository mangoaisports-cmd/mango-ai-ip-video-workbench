from __future__ import annotations

import re
from typing import Any


def _number(value: Any) -> float | None:
    text = str(value or "").strip().replace(",", "")
    match = re.search(r"-?\d+(?:\.\d+)?", text)
    return float(match.group()) if match else None


def _count(value: Any) -> float:
    return max(0.0, _number(value) or 0.0)


def _rate(value: float, denominator: float) -> float | None:
    return round(value / denominator * 100, 2) if denominator > 0 else None


def _platform_retention(platform_analysis: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(platform_analysis, dict):
        return {}
    platforms = platform_analysis.get("platforms")
    if not isinstance(platforms, dict):
        return {}
    ordered = [name for name in ("douyin", "xiaohongshu", "tencent") if name in platforms]
    ordered.extend(name for name in platforms if name not in ordered)
    metric_keys = (
        "two_second_bounce_rate",
        "three_second_completion_rate",
        "five_second_completion_rate",
        "average_watch_seconds",
        "full_completion_rate",
    )
    for platform in ordered:
        analysis = platforms.get(platform)
        if not isinstance(analysis, dict):
            continue
        funnel = analysis.get("funnel")
        if not isinstance(funnel, dict):
            continue
        values: dict[str, float] = {}
        for key in metric_keys:
            item = funnel.get(key)
            if not isinstance(item, dict) or item.get("state") != "available":
                continue
            value = _number(item.get("value"))
            if value is not None:
                values[key] = value
        if not any(
            key in values
            for key in (
                "three_second_completion_rate",
                "five_second_completion_rate",
                "average_watch_seconds",
                "full_completion_rate",
            )
        ):
            continue
        provenance = analysis.get("metric_provenance") or {}
        return {
            "platform": platform,
            "source": str(provenance.get("source") or "platform_metrics"),
            "collected_at": str(
                provenance.get("collected_at")
                or platform_analysis.get("updated_at")
                or ""
            ),
            "values": values,
        }
    return {}


def analyze_video_metrics(
    metrics: dict[str, Any],
    *,
    title: str = "",
    hook: str = "",
    platform_analysis: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Turn real post metrics into a small, explainable next-video decision."""
    play = _count(metrics.get("play"))
    manual_watch_text = str(metrics.get("watch") or "").strip()
    retention = _platform_retention(platform_analysis)
    retention_values = retention.get("values", {})
    if manual_watch_text:
        watch_text = manual_watch_text
        watch_source = "manual"
    elif retention:
        watch_parts = []
        if "full_completion_rate" in retention_values:
            watch_parts.append(
                f"完整完播 {retention_values['full_completion_rate']:g}%"
            )
        if "average_watch_seconds" in retention_values:
            watch_parts.append(
                f"平均观看 {retention_values['average_watch_seconds']:g}秒"
            )
        if "five_second_completion_rate" in retention_values:
            watch_parts.append(
                f"5秒完播 {retention_values['five_second_completion_rate']:g}%"
            )
        watch_text = "；".join(watch_parts)
        watch_source = f"{retention['source']}:{retention['platform']}"
    else:
        watch_text = ""
        watch_source = ""
    watch_value = _number(manual_watch_text)
    watch_percent = (
        watch_value
        if "%" in manual_watch_text and watch_value is not None
        else retention_values.get("full_completion_rate")
    )
    likes = _count(metrics.get("likes"))
    comments = _count(metrics.get("comments"))
    saves = _count(metrics.get("saves"))
    shares = _count(metrics.get("shares"))
    messages = _count(metrics.get("messages"))
    leads = _count(metrics.get("qualified_parent_leads"))
    p0 = _count(metrics.get("p0_intent"))
    interactions = likes + comments + saves + shares
    engagement_rate = _rate(interactions, play)
    message_rate = _rate(messages, play)
    lead_rate = _rate(leads, play)
    p0_rate = _rate(p0, leads)

    missing = []
    if play <= 0:
        missing.append("播放")
    if not watch_text:
        missing.append("完播或平均观看")
    if not any(
        str(metrics.get(key) or "").strip()
        for key in ("likes", "comments", "saves", "shares")
    ):
        missing.append("互动")

    priorities: list[dict[str, str]] = []
    two_second_bounce = retention_values.get("two_second_bounce_rate")
    five_second_completion = retention_values.get("five_second_completion_rate")
    weak_platform_retention = (
        (two_second_bounce is not None and two_second_bounce >= 45)
        or (five_second_completion is not None and five_second_completion < 30)
        or (watch_percent is not None and watch_percent < 30)
    )
    if weak_platform_retention:
        priorities.append(
            {
                "level": "P0",
                "focus": "重做前3秒",
                "action": "直接说人群、问题和结果，删除寒暄与背景铺垫。",
            }
        )
    elif watch_percent is not None:
        priorities.append(
            {
                "level": "P1",
                "focus": "延续当前钩子",
                "action": "保留开头判断，把中段改成更具体的步骤或证据。",
            }
        )
    elif watch_text:
        priorities.append(
            {
                "level": "P1",
                "focus": "压缩中段信息",
                "action": "已获得真实平均观看数据；把核心判断提前，并删去重复解释。",
            }
        )
    else:
        priorities.append(
            {
                "level": "P0",
                "focus": "先补观看数据",
                "action": "收集完播率或平均观看时长后，再决定是改开头还是改中段。",
            }
        )

    if engagement_rate is not None and engagement_rate < 3:
        priorities.append(
            {
                "level": "P1",
                "focus": "增加可收藏性",
                "action": "下一条使用清单、对比或三步法，结尾只留一个互动动作。",
            }
        )
    elif engagement_rate is not None:
        priorities.append(
            {
                "level": "P2",
                "focus": "复制高互动结构",
                "action": "沿用当前话题，增加一个可讨论的选择题。",
            }
        )

    if messages > 0 or leads > 0:
        priorities.append(
            {
                "level": "P1",
                "focus": "放大精准转化",
                "action": "继续同一问题做下集，用真实过程证据承接私信CTA。",
            }
        )
    if p0 > 0:
        priorities.insert(
            0,
            {
                "level": "P0",
                "focus": "立即做同主题案例篇",
                "action": "既然已有P0意向，下一条优先讲交付过程、适合人群和不适合人群。",
            },
        )

    priorities = priorities[:3]
    source_title = title.strip() or "上一条口播"
    next_angle = (
        "同主题案例篇"
        if p0 > 0 or leads > 0
        else "清单型续篇"
        if engagement_rate is not None and engagement_rate < 3
        else "同观点深挖篇"
    )
    next_hook = (
        "已经有家长开始问了：孩子学AI，到底怎么才算做出了作品？"
        if messages > 0
        else "如果孩子学了很多AI工具，却没有一个能展示的作品，先检查这3件事。"
    )
    return {
        "state": "collecting" if missing else "ready",
        "source_title": source_title,
        "source_hook": hook.strip(),
        "source_updated_at": str(
            retention.get("collected_at") or metrics.get("collected_at") or ""
        ),
        "missing": missing,
        "signals": {
            "play": int(play),
            "watch": watch_text,
            "watch_source": watch_source,
            "retention": retention_values,
            "interactions": int(interactions),
            "engagement_rate": engagement_rate,
            "messages": int(messages),
            "message_rate": message_rate,
            "qualified_parent_leads": int(leads),
            "lead_rate": lead_rate,
            "p0_intent": int(p0),
            "p0_to_lead_rate": p0_rate,
        },
        "priorities": priorities,
        "next_video": {
            "direction": next_angle,
            "title": "孩子学AI，不要只看学了多少工具",
            "hook": next_hook,
            "format": "真人口播 + HyperFrames + 三步清单",
            "cta": "只保留一个与本条目标一致的CTA",
        },
        "decision_boundary": "建议只基于已填写的真实发布后数据；数据缺失时不伪造自动结论。",
    }
