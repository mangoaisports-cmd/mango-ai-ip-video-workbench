from __future__ import annotations

import re
from typing import Any

from app.editor_performance import (
    build_editor_recommendations,
    build_script_variants,
    publication_risk_hits,
    rank_topic_candidates,
)


RISK_REPLACEMENTS = {
    "保证爆款": "提高内容被看见的机会",
    "必爆": "更有机会被看见",
    "稳赚": "降低试错成本",
    "一定涨粉": "更利于积累精准关注",
    "承诺提分": "帮助建立可验证的学习过程",
    "保证提分": "帮助建立可验证的学习过程",
    "保送": "升学规划",
    "百分百": "尽可能",
    "100%": "尽可能",
    "无风险": "风险可控",
    "全自动躺赚": "自动完成重复工作",
    "替代人工": "辅助人工判断",
}


def _compact(value: Any, limit: int = 60) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip(" ，。；;：:")
    return text[:limit].rstrip(" ，。；;：:")


def _replace_risks(text: str) -> tuple[str, list[dict[str, str]]]:
    revised = text
    revisions: list[dict[str, str]] = []
    for risky, safe in RISK_REPLACEMENTS.items():
        if risky not in revised:
            continue
        revised = revised.replace(risky, safe)
        revisions.append({"from": risky, "to": safe})
    return revised, revisions


def build_compliance_audit(
    package: dict[str, Any], guardrails: list[str]
) -> dict[str, Any]:
    """Apply safe copy revisions and expose every automated review decision."""
    original_title = str(package.get("title") or "")
    original_script = str(package.get("shootable_script") or "")
    original_description = str(package.get("publish_description") or "")
    negative_hits = publication_risk_hits(
        "\n".join((original_title, original_script, original_description))
    )
    final_title, title_revisions = _replace_risks(original_title)
    final_script, script_revisions = _replace_risks(original_script)
    final_description, description_revisions = _replace_risks(original_description)
    final_title = final_title[:30]

    evidence = _compact(package.get("evidence"), 120)
    cta = _compact(package.get("cta"), 120)
    audience = _compact(package.get("audience"), 80)
    all_revisions: list[dict[str, str]] = []
    for field, revisions in (
        ("标题", title_revisions),
        ("口播稿", script_revisions),
        ("发布文案", description_revisions),
    ):
        all_revisions.extend({"field": field, **item} for item in revisions)

    if evidence and evidence not in final_script:
        proof_line = f"这套判断来自{evidence}，不是对工具的空泛推荐。"
        cta_index = final_script.rfind("私信")
        if cta_index >= 0:
            final_script = final_script[:cta_index].rstrip() + "\n" + proof_line + "\n" + final_script[cta_index:]
        else:
            final_script = final_script.rstrip("。") + "。\n" + proof_line
        all_revisions.append(
            {"field": "口播稿", "from": "缺少可信凭证", "to": proof_line}
        )

    checks = [
        {
            "name": "无结果承诺",
            "passed": not any(risk in final_title + final_script for risk in RISK_REPLACEMENTS),
            "detail": "已扫描流量、收入、提分和绝对化承诺",
        },
        {
            "name": "可信凭证",
            "passed": bool(evidence and evidence in final_script),
            "detail": evidence or "没有检测到可信凭证",
        },
        {
            "name": "精准人群",
            "passed": bool(audience),
            "detail": audience or "没有检测到目标人群",
        },
        {
            "name": "单一CTA",
            "passed": bool(cta and (cta in final_script or "私信" in final_script)),
            "detail": cta or "没有检测到CTA",
        },
        {
            "name": "标题长度",
            "passed": 8 <= len(final_title) <= 30,
            "detail": f"{len(final_title)}字，平台安全范围8-30字",
        },
        {
            "name": "公开适宜性负样本",
            "passed": not negative_hits,
            "detail": (
                "未命中已知不可公开表达"
                if not negative_hits
                else "命中：" + "、".join(negative_hits)
            ),
        },
        {
            "name": "发布前人工确认",
            "passed": True,
            "detail": "自动审查不替代最终发布确认",
        },
    ]
    failed = [item for item in checks if not item["passed"]]
    score = max(0, 100 - len(failed) * 12 - (4 if all_revisions else 0))
    status = "needs_review" if failed else ("revised" if all_revisions else "passed")
    return {
        "status": status,
        "score": score,
        "summary": (
            "已自动修订风险表达，发布前只需确认事实"
            if all_revisions
            else "未发现高风险承诺，发布前只需确认事实"
        ),
        "checks": checks,
        "revisions": all_revisions,
        "guardrails": guardrails,
        "final_title": final_title,
        "final_script": final_script,
        "final_description": final_description,
    }


def build_topic_candidates(package: dict[str, Any]) -> list[dict[str, Any]]:
    audience = _compact(package.get("audience"), 24) or "家长"
    if "与" in audience:
        audience = audience.split("与", 1)[0]
    if package.get("content_line") == "business":
        base = [
            ("冲突钩子", f"{audience}别再堆AI工具，先跑通一个真实流程", "别再堆工具", "痛点明确，适合冷启动拉停留", 96),
            ("结果前置", "一个人管多个账号，先把这3步串起来", "3步管账号", "结果和步骤同时出现，利于收藏", 93),
            ("误区纠正", "AI剪辑智能体最容易踩的坑，不是工具不够", "工具多不等于效率高", "反常识结构，利于评论讨论", 90),
            ("过程实证", "我用真实业务流程，验证了IP智能体的关键", "真实流程后的判断", "凭证前置，强化实战人设", 88),
            ("经营自测", f"{audience}自查：你是在用AI，还是只堆工具", "AI真的提效了吗", "低门槛自测，适合私信承接", 86),
        ]
        return [
            {
                "rank": index + 1,
                "angle": angle,
                "title": title[:30],
                "cover": cover,
                "reason": reason,
                "score": score,
                "recommended": index == 0,
            }
            for index, (angle, title, cover, reason, score) in enumerate(base)
        ]
    if "家长" in audience and len(audience) > 12:
        audience = "12-15岁孩子家长"
    base = [
        ("冲突钩子", f"{audience}别再囤AI工具，先做一个真实作品", "别再囤工具", "痛点明确，适合冷启动拉停留", 96),
        ("结果前置", "让孩子做出第一个AI作品，先完成这3步", "3步做出AI作品", "结果和步骤同时出现，利于收藏", 93),
        ("误区纠正", "孩子学AI最容易踩的坑，不是不会用工具", "学AI最容易踩的坑", "反常识结构，利于评论讨论", 90),
        ("过程实证", "我从真实教育落地里，验证了孩子学AI的关键", "真实落地后的判断", "凭证前置，强化真实经营者人设", 88),
        ("家长自测", f"{audience}自查：孩子是在用AI，还是只玩工具", "孩子真的会用AI吗", "低门槛自测，适合私信承接", 86),
    ]
    return [
        {
            "rank": index + 1,
            "angle": angle,
            "title": title[:30],
            "cover": cover,
            "reason": reason,
            "score": score,
            "recommended": index == 0,
        }
        for index, (angle, title, cover, reason, score) in enumerate(base)
    ]


def build_style_profile(package: dict[str, Any]) -> dict[str, Any]:
    patterns = list(package.get("benchmark_patterns") or [])
    return {
        "hook_style": "先冲突或结果，后解释",
        "rhythm": "短句快节奏，一句话一个观点",
        "visual_language": "前三秒大字卡 + 中段信息卡画中画 + 结尾单一CTA",
        "structure": patterns[:5]
        or ["前三秒直接给价值", "中段给步骤和凭证", "结尾只保留一个CTA"],
        "learning_boundary": "只学习结构、节奏和信息密度，不复制原稿、画面或声音",
    }


def build_visual_cards(package: dict[str, Any]) -> list[dict[str, Any]]:
    raw_pain = _compact(package.get("pain"), 80)
    raw_result = _compact(package.get("result"), 80)
    business = package.get("content_line") == "business"
    pain = (
        _compact(raw_pain, 22)
        if business
        else "家长只盯模型和工具，却忽略孩子的判断力"
        if "模型" in raw_pain or "工具" in raw_pain
        else (_compact(raw_pain, 22) or "收藏了很多工具，却没有真实作品")
    )
    result = (
        _compact(raw_result, 22)
        if business
        else "先完成一个真实AI作品，再谈工具选择"
        if "作品" in raw_result or "认知" in raw_result
        else (_compact(raw_result, 22) or "先完成一个能展示、能复盘的AI项目")
    )
    evidence = _compact(package.get("evidence"), 22) or "本人确认的可核验过程"
    problem_points = (
        ["不再堆叠工具", "先定义可交付结果"]
        if business
        else ["不再继续囤工具", "先定义一个真实任务"]
    )
    result_points = (
        ["讲清输入和标准", "让AI初稿并由真人复核"]
        if business
        else ["讲清要解决什么", "让AI初稿并用作品检查"]
    )
    return [
        {
            "start_ratio": 0.18,
            "end_ratio": 0.31,
            "kicker": "先看问题",
            "title": pain,
            "points": problem_points,
        },
        {
            "start_ratio": 0.43,
            "end_ratio": 0.58,
            "kicker": "3步完成",
            "title": result,
            "points": result_points,
        },
        {
            "start_ratio": 0.69,
            "end_ratio": 0.82,
            "kicker": "可信凭证",
            "title": evidence,
            "points": ["只讲真实做过的过程", "不虚构流量、收入或反馈"],
        },
    ]


def build_hotspot_associations(package: dict[str, Any]) -> list[dict[str, Any]]:
    """Select high-relevance publishing terms without pretending they are live trends."""
    title = str(package.get("title") or "")
    script = str(package.get("shootable_script") or "")
    candidates = [
        *list(package.get("keywords") or []),
        *list(package.get("related_terms") or []),
        *list(package.get("tags") or []),
    ]
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in candidates:
        term = _compact(str(raw).lstrip("#"), 18)
        if not term or term in seen:
            continue
        seen.add(term)
        direct_match = term in title or term in script
        score = 96 if term in title else 90 if direct_match else 78
        result.append(
            {
                "term": term,
                "score": score,
                "reason": "标题直接相关" if term in title else "口播语义相关" if direct_match else "账号主题相关",
                "source": "content_semantic_match",
                "live_verified": False,
            }
        )
    result.sort(key=lambda item: (-int(item["score"]), str(item["term"])))
    return result[:8]


def build_platform_packages(package: dict[str, Any]) -> dict[str, dict[str, Any]]:
    title = _compact(package.get("title"), 30)
    description = _compact(package.get("publish_description"), 220)
    tags = [str(item).lstrip("#") for item in package.get("tags") or []][:8]
    keywords = [str(item) for item in package.get("keywords") or []][:6]
    hotspots = [str(item.get("term") or "") for item in package.get("hotspot_associations") or []]
    publishing_terms = list(dict.fromkeys(tags + hotspots))
    cta = _compact(package.get("cta"), 80)
    business = package.get("content_line") == "business"
    xiaohongshu_suffix = "｜流程拆解" if business else "｜家长必看"
    xiaohongshu_context = (
        "先收藏这套流程，对照当前的选题、剪辑和发布环节逐项检查。"
        if business
        else "家长可以先收藏，对照孩子目前的AI使用方式逐项检查。"
    )
    xiaohongshu_tags = ["AI商业IP", "内容工作流"] if business else ["家长必看", "AI启蒙"]
    return {
        "douyin": {
            "name": "抖音",
            "title": title[:30],
            "description": description,
            "tags": publishing_terms[:5],
            "hotspot_terms": hotspots[:3],
            "strategy": "短标题 + 5个精准标签 + 单一私信CTA",
        },
        "xiaohongshu": {
            "name": "小红书",
            "title": (title + xiaohongshu_suffix)[:20],
            "description": f"{description}\n\n{xiaohongshu_context}{cta}",
            "tags": list(dict.fromkeys(publishing_terms + xiaohongshu_tags))[:8],
            "hotspot_terms": hotspots[:4],
            "strategy": "搜索型标题 + 收藏理由 + 场景关键词",
        },
        "bilibili": {
            "name": "B站",
            "title": (title + "｜完整方法拆解")[:40],
            "description": f"本期拆解：{description}\n关键词：{' / '.join(keywords)}",
            "tags": list(dict.fromkeys(publishing_terms + keywords))[:10],
            "hotspot_terms": hotspots[:5],
            "strategy": "完整问题描述 + 方法拆解 + 搜索关键词",
        },
        "tencent": {
            "name": "视频号",
            "title": title[:28],
            "description": f"{description}\n{cta}",
            "tags": publishing_terms[:5],
            "hotspot_terms": hotspots[:3],
            "strategy": "熟人信任语境 + 真实凭证 + 私信承接",
        },
        "kuaishou": {
            "name": "快手",
            "title": title[:28],
            "description": description,
            "tags": publishing_terms[:5],
            "hotspot_terms": hotspots[:3],
            "strategy": "口语化标题 + 直接问题 + 明确结果",
        },
        "youtube": {
            "name": "YouTube Shorts",
            "title": (title + " #Shorts")[:60],
            "description": f"{description}\n\nKeywords: {', '.join(keywords)}",
            "tags": list(dict.fromkeys(publishing_terms + keywords))[:12],
            "hotspot_terms": hotspots[:5],
            "strategy": "可搜索标题 + 中英关键词 + Shorts标识",
        },
    }


def automate_content_package(
    package: dict[str, Any], *, account: dict[str, Any], guardrails: list[str]
) -> dict[str, Any]:
    result = dict(package)
    result.update(build_script_variants(result))

    primary_input = dict(result)
    primary_input["shootable_script"] = result["short_script"]
    audit = build_compliance_audit(primary_input, guardrails)

    alternate_input = dict(result)
    alternate_input["shootable_script"] = result["long_script"]
    alternate_audit = build_compliance_audit(alternate_input, guardrails)

    result["title"] = audit["final_title"]
    result["publish_description"] = audit["final_description"]
    result["short_script"] = audit["final_script"]
    result["long_script"] = alternate_audit["final_script"]
    result.update(build_script_variants(result))
    result["compliance_audit"] = audit
    result["alternate_compliance_audit"] = alternate_audit
    result["editor_recommendations"] = build_editor_recommendations(result)
    result["style_profile"] = build_style_profile(result)
    result["topic_candidates"] = rank_topic_candidates(
        build_topic_candidates(result), result
    )
    result["cover_variants"] = [item["cover"] for item in result["topic_candidates"][:3]]
    result["visual_cards"] = build_visual_cards(result)
    result["hotspot_associations"] = build_hotspot_associations(result)
    result["platform_packages"] = build_platform_packages(result)
    result["automation_summary"] = {
        "account": account.get("account_name") or "本地创作者",
        "topics": len(result["topic_candidates"]),
        "platforms": len(result["platform_packages"]),
        "visual_cards": len(result["visual_cards"]),
        "hotspots": len(result["hotspot_associations"]),
        "compliance": audit["status"],
    }
    return result
