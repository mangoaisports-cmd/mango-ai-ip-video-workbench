from __future__ import annotations

import json
import re
from typing import Any
from urllib.error import URLError
from urllib.request import Request, urlopen

from app.editor_performance import build_script_variants


OLLAMA_URL = "http://127.0.0.1:11434"
NOISY_TOKENS = (
    "OpnAI",
    "盲国AI",
    "忙过AI",
    "有瓦",
    "发离",
    "指会",
    "偷看",
    "越聪明越不会",
    "不会用工具",
    "被淘汰",
)


def _clean_text(value: Any, fallback: str = "") -> str:
    text = re.sub(r"\s+", " ", str(value or ""))
    text = text.replace(",", "，").replace("?", "？").replace("!", "！")
    text = text.strip(" ，。；;：:")
    return text or fallback


def _looks_noisy(value: Any) -> bool:
    text = str(value or "")
    return any(token in text for token in NOISY_TOKENS)


def _normalize_script(value: Any) -> str:
    if isinstance(value, list):
        parts = [_clean_text(item) for item in value]
        return "\n".join(item for item in parts if item)
    text = str(value or "").strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
        text = re.sub(r"['\"]\s*[，,]\s*['\"]", "\n", text)
        text = text.replace("'", "").replace('"', "")
    return "\n".join(line.strip() for line in text.splitlines() if line.strip())


def _polish_hook(value: str) -> str:
    text = _clean_text(value)
    text = text.replace(
        "会不会判断会不会表达会不会把想法做出来",
        "会不会判断、会不会表达、会不会把想法做出来",
    )
    return text


def _clean_list(value: Any, fallback: list[str]) -> list[str]:
    if isinstance(value, str):
        items = re.split(r"[,，、#\n]+", value)
    elif isinstance(value, list):
        items = value
    else:
        items = []
    cleaned: list[str] = []
    for item in items:
        text = _clean_text(item).lstrip("#")
        if text and text not in cleaned:
            cleaned.append(text)
    return cleaned[:12] or fallback


def _clean_short_list(
    value: Any, fallback: list[str], *, max_chars: int = 20, minimum: int = 3
) -> list[str]:
    cleaned = [
        item for item in _clean_list(value, fallback)
        if len(item) <= max_chars and not _looks_noisy(item)
    ]
    return cleaned if len(cleaned) >= minimum else fallback


def _json_request(url: str, payload: dict[str, Any] | None = None, timeout: int = 3) -> dict[str, Any]:
    body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="GET" if payload is None else "POST",
    )
    with urlopen(request, timeout=timeout) as response:
        loaded = json.loads(response.read().decode("utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError("本机模型返回格式无效")
    return loaded


def _ollama_model() -> str | None:
    try:
        payload = _json_request(f"{OLLAMA_URL}/api/tags", timeout=2)
    except (OSError, URLError, ValueError, json.JSONDecodeError):
        return None
    candidates = [
        item for item in payload.get("models", [])
        if "embedding" not in (item.get("capabilities") or [])
        and "embed" not in str(item.get("name", "")).lower()
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda item: int(item.get("size") or 10**18))
    return str(candidates[0].get("name") or candidates[0].get("model") or "") or None


def _extract_json(text: str) -> dict[str, Any]:
    text = text.strip()
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("模型没有返回 JSON")
    payload = json.loads(text[start : end + 1])
    if not isinstance(payload, dict):
        raise ValueError("模型 JSON 不是对象")
    return payload


def _has_unsupported_education_outcome(text: str, evidence: str) -> bool:
    """Reject invented learning outcomes unless the supplied evidence contains them."""
    compact = re.sub(r"\s+", "", str(text or ""))
    grounded = re.sub(r"\s+", "", str(evidence or ""))
    risky_patterns = (
        r"(?:成绩|分数|学习效率).{0,8}(?:提升|提高|增长|改善)",
        r"(?:提升|提高|增长|减少|节省).{0,6}\d+(?:\.\d+)?%",
        r"(?:每天|每周).{0,8}(?:减少|节省).{0,8}\d+",
        r"(?:真实数据|真实案例).{0,8}(?:证明|显示|表明)",
    )
    for pattern in risky_patterns:
        match = re.search(pattern, compact)
        if match and match.group(0) not in grounded:
            return True
    return False


def _covers_family_ai_judgment(text: str) -> bool:
    compact = re.sub(r"\s+", "", str(text or ""))
    concepts = (
        ("任务", "问题"),
        ("核对", "验证", "检查"),
        ("解释", "说清"),
        ("作品", "交付"),
    )
    return sum(any(term in compact for term in group) for group in concepts) >= 3


def _fallback_package(
    account: dict[str, Any],
    benchmark: dict[str, Any],
    benchmark_text: str,
    source_text: str,
    source_hook: str,
    brand_tags: list[str],
    production_mode: str = "human_source",
) -> dict[str, Any]:
    audience = _clean_text(account.get("audience"), "关注 AI 学习与创作的成年人")
    proof = _clean_text(account.get("proof"), "本人确认的可核验过程")
    cta = _clean_text(
        account.get("desired_action") or account.get("cta"),
        "",
    )
    digital_primary = production_mode == "digital_human_primary"
    benchmark_theme = f"{benchmark.get('title', '')} {benchmark_text[:1200]}"
    family_ai_debunk = digital_primary and any(
        token in benchmark_theme for token in ("消耗", "耗光", "能耗", "一瓶水", "夸张")
    )
    if family_ai_debunk:
        hook = "3个问题判断：孩子用AI就是偷懒吗？"
        title = "3个问题判断孩子是不是在依赖AI"
        topic = "家长如何判断孩子是在使用AI，还是依赖AI"
        pain = "家长容易被“用了AI就不会思考”的夸张说法带着走"
        result = "让孩子说清要解决什么、核对答案、解释过程，并交付自己的作品"
    elif digital_primary:
        hook = "改完文案还在用旧声音，所谓一键成片就没有真正重做内容。"
        title = "文案改了，声音和画面也要重做"
        topic = "从对标分析到数字人新口播的内容生产闭环"
        pain = "文案、声音和画面没有使用同一份新脚本，成片只是旧素材换包装"
        result = "让原创文案直接驱动克隆音色、数字人口播和自动剪辑"
    else:
        hook = _clean_text(source_hook, "未来老板招人，会用AI还是不会用AI？")
    if not digital_primary and "未来" in hook and "AI" in hook.upper():
        title = "未来老板招人，会用AI还是不会用AI？"
        topic = "孩子现在为什么要开始用AI完成真实任务"
        pain = "家长收藏了很多AI工具，孩子却还没有真正做出作品"
        result = "让孩子先完成一个能展示、能复盘的AI项目"
    elif not digital_primary and ("判断" in hook or "表达" in hook):
        title = "别只问模型强不强，先看孩子会不会判断和表达"
        topic = "AI越强，孩子越需要判断、表达和作品能力"
        pain = "家长只盯着模型和工具，忽略了孩子真正需要建立的能力"
        result = "让孩子会提问、会判断、会表达，并完成自己的AI作品"
    elif not digital_primary:
        title = f"{hook[:24]}：家长真正该看什么"
        topic = "孩子学AI如何从真实任务开始"
        pain = "只追工具和概念，没有真实作品"
        result = "完成一个能验证思路的AI项目"
    if family_ai_debunk:
        script_lines = [
            hook,
            "别急着禁止，也别只看他有没有打开AI。",
            "先问三件事：他要解决什么、AI为什么这样回答、最后拿什么作品证明自己真的懂了。",
            "说不清过程、不会核对、没有自己的交付物，才是依赖。",
            "能解释、能验证、能修改，AI就是学习工具。",
            f"这套判断来自{proof}，不拿未经验证的提分数据吓家长。",
        ] + ([cta + "。"] if cta else [])
    else:
        script_lines = (
        [
            hook,
            f"真正的卡点是：{pain}。",
            "正确顺序是先分析对标结构，再生成原创文案，并冻结为本次唯一口播稿。",
            "接着让授权克隆音色和数字人按新稿重新开口，最后再进入字幕、节奏和封面包装。",
            f"这套判断来自{proof}，每一步都要留下可核对的结果。",
            f"最终目标是{result}。",
        ]
        if digital_primary
        else [
            hook + ("" if hook.endswith(("？", "?", "！", "!")) else "。"),
            f"{audience}，这不是一道关于工具多少的问题，而是孩子能不能把AI用进真实任务。",
            f"很多人现在的卡点是：{pain}。",
            "我的建议是先别继续囤工具，先给孩子一个有输入、有过程、有交付物的小任务。",
            "第一步，讲清楚要解决什么；第二步，让AI给出初稿；第三步，用真实作品检查结果。",
            f"我会继续用{proof}，把哪些方法有效、哪些只是概念讲清楚。",
            f"最终要的不是孩子会背多少AI名词，而是{result}。",
        ]
        ) + ([cta + "。"] if cta else [])
    script = "\n".join(script_lines)
    package = {
        "title": title,
        "hook": hook,
        "shootable_script": script,
        "publish_description": f"{title}。{cta}".rstrip("。"),
        "topic": topic,
        "audience": audience,
        "pain": pain,
        "result": result,
        "evidence": proof,
        "cta": cta,
        "keywords": ["孩子学AI", "真实任务", "AI作品", "家长AI认知", "青少年AI"],
        "tags": brand_tags or ["AI", "内容创作", "家庭学习", "工作流"],
        "related_terms": ["AI工具", "项目式学习", "作品输出", "家庭教育", "未来能力"],
        "benchmark_patterns": [
            "前三秒直接抛冲突或二选一问题",
            "先给继续观看的理由，再解释方法",
            "中段用具体步骤承接，结尾只保留一个CTA",
        ],
        "benchmark_title": _clean_text(benchmark.get("title"), "对标视频"),
        "benchmark_opening": benchmark_text[:800],
        "source_summary": source_text[:1200],
        "provider": "rules",
        "production_mode": production_mode,
    }
    if family_ai_debunk:
        package["short_script"] = "\n".join(
            [
                hook,
                "先问3件事：解决什么、为什么信这个答案、最后交付什么作品。",
                "能解释、能核对、能修改，才是在学习。",
                f"这套判断来自{proof}。",
            ] + ([cta + "。"] if cta else [])
        )
    package["long_script"] = script
    package.update(build_script_variants(package))
    return package


def generate_content_package(
    *,
    account: dict[str, Any],
    benchmark: dict[str, Any],
    benchmark_text: str,
    source_text: str,
    source_hook: str,
    brand_tags: list[str],
    benchmark_analysis: dict[str, Any] | None = None,
    production_mode: str = "human_source",
) -> dict[str, Any]:
    """Generate every copy field, with a deterministic fallback when local AI is unavailable."""
    fallback = _fallback_package(
        account,
        benchmark,
        benchmark_text,
        source_text,
        source_hook,
        brand_tags,
        production_mode,
    )
    family_ai_debunk = (
        production_mode == "digital_human_primary"
        and fallback.get("topic") == "家长如何判断孩子是在使用AI，还是依赖AI"
    )
    deep_summary = (
        benchmark_analysis.get("summary", {})
        if isinstance(benchmark_analysis, dict)
        else {}
    )
    reusable_rules = deep_summary.get("reusable_rules")
    if isinstance(reusable_rules, list) and reusable_rules:
        fallback["benchmark_patterns"] = [
            str(item).strip() for item in reusable_rules if str(item).strip()
        ][:8]
    timeline_context: list[dict[str, Any]] = []
    if isinstance(benchmark_analysis, dict):
        for item in benchmark_analysis.get("timeline", [])[:80]:
            if not isinstance(item, dict):
                continue
            timeline_context.append(
                {
                    "time": f"{float(item.get('start') or 0):.1f}-{float(item.get('end') or 0):.1f}",
                    "spoken": str(item.get("spoken_text") or "")[:100],
                    "role": str(item.get("content_role") or ""),
                    "visual": str(item.get("visual") or "")[:100],
                    "device": str(item.get("attention_device") or ""),
                }
            )
    model = _ollama_model()
    if not model:
        return fallback

    digital_primary = production_mode == "digital_human_primary"
    source_constraint = (
        "hook、short_script和long_script必须结合IP档案与对标结构重新创作；禁止引用、续写或保留旧真人原片台词。"
        if digital_primary
        else "真人原片是本次成片唯一声音来源，hook必须原样使用“本人原片强句”，不能改字。"
    )
    source_context = (
        "本次不读取旧真人原片；新文案将直接驱动克隆音色和数字人重新口播。"
        if digital_primary
        else f"本人原片转写：{source_text[:4500]}\n本人原片强句（hook必须完全一致）：{source_hook}"
    )
    prompt = f"""
你是本地创作者口播编导。请只返回一个JSON对象，不要解释。

目标：参考对标视频的开头结构，为本地创作者生成一套完整的一键文案包；禁止复制对方原稿，禁止虚构案例、收入、流量、用户反馈或系统已跑通。

硬约束：
1. {source_constraint}
2. title要适配本人原片内容，直接给价值或冲突，不写空泛口号，28个汉字以内。
3. short_script是15-25秒默认出片稿，前2秒直接出现材料里已有的真实冲突、结果、数字凭证或工作流，不慢铺垫。
4. long_script是45-60秒人工备选稿，不默认生成第二条数字人成片；一句话一个观点，结构为：人群/问题/结果/可信凭证，结尾只保留给定CTA。
5. 优先使用当前材料中已经确认的事实、授权截图、真实工作流或可核验结果；没有证据时不得补写。
6. 禁止使用“一键重启人生”等夸张、低质、误导或不可公开表达。
7. evidence与cta必须使用给定值，不得改成未经证实的说法。
8. keywords、tags、related_terms各给5-8个，benchmark_patterns给3条结构判断。

账号资料：{json.dumps(account, ensure_ascii=False)}
对标标题：{benchmark.get('title', '')}
对标完整逐字稿：{benchmark_text[:9000]}
对标深度总结：{json.dumps(deep_summary, ensure_ascii=False)[:6000]}
对标每2.5秒音画时间轴：{json.dumps(timeline_context, ensure_ascii=False)[:9000]}
{source_context}

JSON字段必须包含：title, hook, short_script, long_script, publish_description, topic, audience, pain, result, evidence, cta, keywords, tags, related_terms, benchmark_patterns, source_summary。
""".strip()
    try:
        response = _json_request(
            f"{OLLAMA_URL}/api/chat",
            {
                "model": model,
                "stream": False,
                "format": "json",
                "think": False,
                "messages": [
                    {"role": "system", "content": "你只输出严格JSON。"},
                    {"role": "user", "content": prompt},
                ],
                "options": {"temperature": 0.35, "num_predict": 1800},
            },
            timeout=240,
        )
        generated = _extract_json(str(response.get("message", {}).get("content", "")))
    except Exception:
        return fallback

    package = dict(fallback)
    for key in (
        "title",
        "publish_description",
        "topic",
        "audience",
        "pain",
        "result",
        "source_summary",
    ):
        value = _clean_text(generated.get(key))
        if value and not _looks_noisy(value):
            package[key] = value
    if family_ai_debunk:
        # Keep the concrete judgment actions; generic model summaries otherwise
        # collapse "three checks" into a claim without naming the checks.
        package["topic"] = fallback["topic"]
        package["pain"] = fallback["pain"]
        package["result"] = fallback["result"]
    generated_legacy_script = _normalize_script(generated.get("shootable_script"))
    generated_short = _normalize_script(
        generated.get("short_script") or generated_legacy_script
    )
    generated_long = _normalize_script(
        generated.get("long_script") or generated_legacy_script
    )
    generated_short_acceptable = (
        generated_short
        and not _looks_noisy(generated_short)
        and not _has_unsupported_education_outcome(
            generated_short, fallback["evidence"]
        )
        and (
            not family_ai_debunk
            or _covers_family_ai_judgment(generated_short)
        )
    )
    if generated_short_acceptable:
        package["short_script"] = generated_short
    generated_long_acceptable = (
        generated_long
        and len(generated_long) >= 50
        and not _looks_noisy(generated_long)
        and not _has_unsupported_education_outcome(
            generated_long, fallback["evidence"]
        )
        and (
            not family_ai_debunk
            or _covers_family_ai_judgment(generated_long)
        )
    )
    if generated_long_acceptable:
        package["long_script"] = generated_long
    if family_ai_debunk:
        # Cross-niche debunk rewrites stay deterministic: the model may improve
        # title metadata, but cannot rearrange facts, actions, or the CTA.
        package["short_script"] = fallback["short_script"]
        package["long_script"] = fallback["long_script"]
    if len(package["title"]) < 8 or _looks_noisy(package["title"]):
        package["title"] = fallback["title"]
    if len(package["title"]) > 30:
        package["title"] = fallback["title"]
    package["title"] = package["title"][:30]
    if digital_primary:
        package["hook"] = _clean_text(generated.get("hook"), fallback["hook"])
    else:
        package["hook"] = _polish_hook(source_hook) or fallback["hook"]
    package["evidence"] = fallback["evidence"]
    package["cta"] = fallback["cta"]
    for field in ("short_script", "long_script"):
        script = str(package.get(field) or "")
        if package["cta"] not in script:
            lines = [
                line
                for line in script.splitlines()
                if "私信" not in line and "评论" not in line
            ]
            clean_script = "\n".join(lines).rstrip("。")
            package[field] = clean_script + "。\n" + package["cta"] + "。"
    package["keywords"] = _clean_short_list(
        generated.get("keywords"), fallback["keywords"], max_chars=18, minimum=4
    )
    package["tags"] = _clean_short_list(
        generated.get("tags"), fallback["tags"], max_chars=14, minimum=3
    )
    for tag in brand_tags:
        if tag not in package["tags"]:
            package["tags"].append(tag)
    package["tags"] = package["tags"][:10]
    package["related_terms"] = _clean_short_list(
        generated.get("related_terms"), fallback["related_terms"], max_chars=18, minimum=3
    )
    package["benchmark_patterns"] = _clean_list(
        generated.get("benchmark_patterns"), fallback["benchmark_patterns"]
    )[:5]
    package.update(build_script_variants(package))
    package["provider"] = f"ollama:{model}"
    package["production_mode"] = production_mode
    return package
