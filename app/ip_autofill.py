from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from .content_automation import automate_content_package
from .content_foundation import generate_scripts
from .runtime_paths import resolve_runtime_paths


LATEST_AUTOFILL_PATH = resolve_runtime_paths().ip_autofill_path

BUSINESS_TERMS = {
    "账号",
    "获客",
    "商业",
    "老板",
    "创业",
    "智能体",
    "剪辑",
    "矩阵",
    "效率",
    "变现",
}
CASE_TERMS = {"实测", "案例", "复盘", "结果", "验证", "演示"}
TRUST_TERMS = {"为什么", "判断", "避坑", "真相", "区别"}


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _compact(value: Any, fallback: str = "", limit: int = 160) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip(" ，。；;：:")
    return (text or fallback)[:limit]


def _split_pillars(value: str) -> list[str]:
    return [
        item.strip()
        for item in re.split(r"[、，,；;|/]+", value)
        if item.strip()
    ][:5]


def _infer_content_line(hint: str, requested: str) -> str:
    if requested in {"education", "business"}:
        return requested
    return "business" if any(term in hint for term in BUSINESS_TERMS) else "education"


def _infer_objective(hint: str, requested: str) -> str:
    if requested and requested != "auto":
        return _compact(requested, "认知", 12)
    if any(term in hint for term in CASE_TERMS):
        return "案例"
    if any(term in hint for term in TRUST_TERMS):
        return "信任"
    return "认知"


def _line_defaults(content_line: str) -> dict[str, str]:
    if content_line == "business":
        return {
            "topic": "一个人如何用IP智能体完成短视频全流程",
            "pain": "选题、写稿、剪辑和发布分散在多个工具里，账号越多越容易失控",
            "result": "得到一套可复核、可重复运行的内容生产闭环",
        }
    return {
        "topic": "孩子第一次使用AI应该先完成什么",
        "pain": "收藏了很多AI工具，却没有形成判断和真实作品",
        "result": "完成一个能展示、能解释、能复盘的AI项目",
    }


def _topic_from_hint(hint: str, fallback: str) -> str:
    if "剪辑" in hint and ("账号" in hint or "矩阵" in hint):
        return "AI剪辑智能体管理账号矩阵"
    if "IP智能体" in hint and ("账号" in hint or "矩阵" in hint):
        return "IP智能体管理账号矩阵"
    return _compact(hint, fallback, 18)


def _audience_for_line(account_audience: str, line_audience: str, content_line: str) -> str:
    raw = _compact(account_audience, "", 120)
    if not raw:
        return line_audience
    mixed = "家长" in raw and any(term in raw for term in ("创业", "老板", "经营"))
    if mixed:
        return line_audience
    if content_line == "business" and "家长" in raw:
        return line_audience
    if content_line == "education" and not any(term in raw for term in ("家长", "孩子", "学生")):
        return line_audience
    return raw


def _pillars_for_line(pillars: list[str], content_line: str) -> list[str]:
    if content_line == "business":
        relevant = [
            item
            for item in pillars
            if not any(term in item for term in ("家长", "青少年", "孩子", "学生"))
        ]
        return list(
            dict.fromkeys([*relevant, "IP智能体", "内容生产效率", "教育创业AI落地"])
        )[:3]
    relevant = [
        item
        for item in pillars
        if not any(term in item for term in ("老板", "获客", "变现", "账号矩阵"))
    ]
    return list(dict.fromkeys([*relevant, "家长AI认知", "青少年AI实践"]))[:3]


def _cta_for_line(account_cta: str, line_cta: str, content_line: str) -> str:
    raw = _compact(account_cta, "", 160)
    if not raw:
        return line_cta
    if content_line == "business" and any(
        term in raw for term in ("家庭", "家长", "孩子", "青少年")
    ):
        return line_cta
    if content_line == "education" and any(
        term in raw for term in ("AI转型", "获客", "老板", "商业")
    ):
        return line_cta
    return raw


def _patterns_for_line(patterns: list[str], content_line: str) -> list[str]:
    incompatible = (
        ("家长", "孩子", "青少年", "家庭AI", "提分", "升学")
        if content_line == "business"
        else ("老板", "获客", "变现", "账号矩阵", "AI转型")
    )
    return [
        pattern
        for pattern in patterns
        if not any(term in pattern for term in incompatible)
    ][:5]


def _fit_script_duration(
    variants: list[dict[str, Any]],
    *,
    duration: int,
    pain: str,
    result: str,
    evidence: str,
    cta: str,
) -> list[dict[str, Any]]:
    if duration > 45:
        return variants
    pain_short = re.split(r"[，。；]", pain, maxsplit=1)[0] or pain
    evidence_short = re.split(r"[，。；]", evidence, maxsplit=1)[0] or evidence
    fitted: list[dict[str, Any]] = []
    for variant in variants:
        item = dict(variant)
        item["body"] = "\n".join(
            [
                str(item["hook"]),
                f"真正的问题是：{pain_short}。",
                "流程只留三步：定输入、AI出初稿、真人核对交付。",
                f"凭证是{evidence_short}。",
                f"先{result}，再按真实数据迭代。",
                cta + "。",
            ]
        )
        fitted.append(item)
    return fitted


def build_ip_autofill(
    payload: dict[str, Any],
    *,
    workspace: dict[str, Any],
    profile: dict[str, Any],
    platform_state: dict[str, Any],
) -> dict[str, Any]:
    account = dict(workspace.get("account") or {})
    hint = _compact(payload.get("direction_hint"), "", 240)
    content_line = _infer_content_line(
        hint, str(payload.get("content_line") or "auto")
    )
    objective = _infer_objective(hint, str(payload.get("objective") or "auto"))
    line = profile[content_line]
    defaults = _line_defaults(content_line)
    pillars = _pillars_for_line(
        _split_pillars(str(account.get("content_pillars") or "")), content_line
    )
    topic = _topic_from_hint(
        hint, pillars[0] if pillars else defaults["topic"]
    )
    audience = _audience_for_line(
        str(account.get("audience") or ""), str(line["audience"]), content_line
    )
    proof = _compact(account.get("proof"), "待补充真实经历或交付物", 160)
    cta = _cta_for_line(
        str(account.get("cta") or ""), str(line["cta"]), content_line
    )
    pain = _compact(payload.get("pain"), defaults["pain"], 120)
    result = _compact(payload.get("result"), defaults["result"], 120)

    benchmark_input = {
        "title": _compact(payload.get("benchmark_title"), "", 120),
        "hook": _compact(payload.get("benchmark_hook"), "", 160),
        "url": _compact(payload.get("benchmark_url"), "", 500),
        "notes": _compact(payload.get("benchmark_notes"), "", 300),
    }
    if not any(benchmark_input.values()):
        benchmarks = list(workspace.get("benchmarks") or [])
        if benchmarks:
            latest = benchmarks[0]
            benchmark_input = {
                key: _compact(latest.get(key), "", 500 if key == "url" else 300)
                for key in ("title", "hook", "url", "notes")
            }

    script_payload = {
        "content_line": content_line,
        "objective": objective,
        "topic": topic,
        "audience": audience,
        "pain": pain,
        "result": result,
        "evidence": proof,
        "cta": cta,
        "duration": int(payload.get("duration") or 60),
    }
    variants = _fit_script_duration(
        generate_scripts(script_payload, profile, persist=False),
        duration=int(script_payload["duration"]),
        pain=pain,
        result=result,
        evidence=proof,
        cta=cta,
    )
    preferred_framework = "凭证结果型" if objective == "案例" else "人群问题型"
    selected = next(
        (item for item in variants if item["framework"] == preferred_framework),
        variants[0],
    )
    benchmark_patterns = _patterns_for_line(
        list((workspace.get("analysis") or {}).get("reusable_patterns") or []),
        content_line,
    )
    package = automate_content_package(
        {
            "content_line": content_line,
            "title": selected["title"],
            "hook": selected["hook"],
            "shootable_script": selected["body"],
            "publish_description": f"{selected['title']}。{cta}",
            "audience": audience,
            "pain": pain,
            "result": result,
            "evidence": proof,
            "cta": cta,
            "keywords": list(dict.fromkeys([topic, *pillars]))[:6],
            "tags": list(line.get("tags") or []),
            "related_terms": pillars,
            "benchmark_patterns": benchmark_patterns,
        },
        account=account,
        guardrails=list(profile.get("guardrails") or []),
    )

    assets = list(workspace.get("assets") or [])
    requested_source = str(payload.get("source_asset_id") or "")
    authorized_videos = [
        item
        for item in assets
        if item.get("kind") == "video"
        and item.get("rights_confirmed")
        and not item.get("analysis_only")
        and Path(str(item.get("path") or "")).is_file()
    ]
    selected_source = next(
        (item for item in authorized_videos if item.get("asset_id") == requested_source),
        authorized_videos[0] if authorized_videos else None,
    )
    benchmark_assets = [
        item
        for item in assets
        if item.get("kind") == "video" and item.get("analysis_only")
    ]
    enabled_accounts = [
        item
        for item in (platform_state.get("accounts") or {}).values()
        if item.get("enabled")
    ]
    ready_targets = [
        item["platform"]
        for item in enabled_accounts
        if item.get("valid") is True
        and item.get("cookie_present")
        and not item.get("stale")
    ]
    blockers: list[str] = []
    if proof.startswith("待补充"):
        blockers.append("缺少可核验的真实凭证")
    if selected_source is None:
        blockers.append("素材库缺少已授权真人视频")
    if not benchmark_input["url"] and not benchmark_assets:
        blockers.append("尚未提供可分析的对标样本")

    autofill_log = [
        {"field": "内容线", "value": content_line, "source": "方向关键词自动判断"},
        {"field": "目标人群", "value": audience, "source": "IP账号档案"},
        {"field": "可信凭证", "value": proof, "source": "IP账号档案"},
        {"field": "CTA", "value": cta, "source": "IP账号档案/品牌默认"},
        {"field": "口播稿", "value": selected["framework"], "source": "三稿自动赛选"},
        {
            "field": "剪辑素材",
            "value": selected_source.get("title") if selected_source else "待补授权素材",
            "source": "授权素材库",
        },
        {
            "field": "发布平台",
            "value": "、".join(item["name"] for item in enabled_accounts) or "未启用",
            "source": "账号矩阵",
        },
    ]
    generated_at = now_iso()
    return {
        "schema_version": 1,
        "generated_at": generated_at,
        "state": "ready_for_plan" if not blockers else "needs_input",
        "direction": {
            "hint": hint,
            "content_line": content_line,
            "objective": objective,
            "positioning": _compact(account.get("positioning"), profile["identity"], 120),
            "audience": audience,
            "content_pillars": pillars,
        },
        "requirements": script_payload,
        "benchmark": benchmark_input,
        "script_variants": variants,
        "selected_script": selected,
        "content_package": package,
        "production": {
            "default_renderer": "HyperFrames",
            "strategy": "text_first_narrated_montage",
            "voice_name": str(payload.get("voice_name") or "zh-CN-XiaoxiaoNeural"),
            "voice_rate": float(payload.get("voice_rate") or 1.0),
            "source_asset_ids": [selected_source["asset_id"]] if selected_source else [],
            "benchmark_asset_id": benchmark_assets[0]["asset_id"] if benchmark_assets else "",
            "covers": ["3:4", "9:16", "4:3"],
        },
        "distribution": {
            "enabled_targets": [item["platform"] for item in enabled_accounts],
            "ready_targets": ready_targets,
            "platform_packages": package["platform_packages"],
            "auto_publish": False,
        },
        "confirmations": [
            "确认IP方向与真实凭证",
            "确认对标只用于结构分析",
            "确认剪辑策略与素材授权",
            "确认成片、版权与平台信息",
        ],
        "autofill_log": autofill_log,
        "readiness": {
            "can_generate_script": True,
            "can_render": selected_source is not None,
            "can_publish_after_review": bool(ready_targets),
            "blockers": blockers,
        },
        "ip_video_payload": {
            "title": package["title"],
            "hook": package["hook"],
            "script": package["shootable_script"],
            "content_line": content_line,
            "objective": objective,
            "voice_name": str(payload.get("voice_name") or "zh-CN-XiaoxiaoNeural"),
            "voice_rate": float(payload.get("voice_rate") or 1.0),
            "source_asset_ids": [selected_source["asset_id"]] if selected_source else [],
        },
    }


def build_first_six_prefill(workspace: dict[str, Any]) -> dict[str, str]:
    """Derive editable first-six defaults without persisting the workspace."""
    from .pipeline import load_brand_profile

    account = workspace.get("account")
    safe_workspace = dict(workspace)
    safe_workspace["account"] = dict(account) if isinstance(account, dict) else {}
    autofill = build_ip_autofill(
        {},
        workspace=safe_workspace,
        profile=load_brand_profile(),
        platform_state={"accounts": {}},
    )
    return {
        "1": _compact(autofill["direction"]["positioning"]),
        "2": _compact(autofill["direction"]["audience"]),
        "3": _compact(autofill["requirements"]["pain"]),
        "4": _compact(autofill["requirements"]["evidence"]),
        "5": "、".join(autofill["direction"]["content_pillars"]),
        "6": _compact(autofill["requirements"]["cta"]),
    }


def save_ip_autofill(
    payload: dict[str, Any], path: Path = LATEST_AUTOFILL_PATH
) -> dict[str, Any]:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    temporary.replace(path)
    return payload


def load_ip_autofill(path: Path = LATEST_AUTOFILL_PATH) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None
