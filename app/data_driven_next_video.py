from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from . import one_click_jobs
from .ip_memory_hashing import profile_snapshot_sha256


DATA_DRIVEN_PIPELINE_VERSION = "2026-07-29.2"


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _write_json(path: Path, payload: dict[str, Any] | list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    temporary.replace(path)


def source_analysis_fingerprint(
    metrics: dict[str, Any],
    platform_analysis: dict[str, Any],
    next_video_analysis: dict[str, Any],
) -> str:
    canonical = json.dumps(
        {
            "pipeline_version": DATA_DRIVEN_PIPELINE_VERSION,
            "metrics": metrics,
            "platform_metrics_analysis": platform_analysis,
            "next_video_analysis": next_video_analysis,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _available_funnel(platform_analysis: dict[str, Any]) -> dict[str, dict[str, Any]]:
    platforms = platform_analysis.get("platforms")
    if not isinstance(platforms, dict):
        return {}
    ordered = [name for name in ("douyin", "xiaohongshu", "tencent") if name in platforms]
    ordered.extend(name for name in platforms if name not in ordered)
    for platform in ordered:
        analysis = platforms.get(platform)
        if not isinstance(analysis, dict):
            continue
        funnel = analysis.get("funnel")
        if isinstance(funnel, dict) and funnel:
            return {
                key: value
                for key, value in funnel.items()
                if isinstance(value, dict) and value.get("state") == "available"
            }
    return {}


def _number(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def build_data_driven_decisions(
    analysis: dict[str, Any], platform_analysis: dict[str, Any]
) -> list[dict[str, Any]]:
    funnel = _available_funnel(platform_analysis)
    retention = dict((analysis.get("signals") or {}).get("retention") or {})
    decisions: list[dict[str, Any]] = []

    def metric_value(key: str) -> tuple[float | None, float | None]:
        item = funnel.get(key) or {}
        current = _number(item.get("value"))
        if current is None:
            current = _number(retention.get(key))
        return current, _number(item.get("baseline"))

    two_second, two_second_baseline = metric_value("two_second_bounce_rate")
    if two_second is not None and (
        two_second >= 45
        or (
            two_second_baseline is not None
            and two_second >= two_second_baseline + 3
        )
    ):
        decisions.append(
            {
                "priority": 1,
                "metric": "two_second_bounce_rate",
                "current": two_second,
                "baseline": two_second_baseline,
                "timeline_range": "0-2s",
                "evidence": "前2秒跳出偏高",
                "action": "首句直接给家长问题和可验证结果，删除寒暄与背景铺垫。",
                "script_effect": "把作品结果和判断标准放进第一句。",
            }
        )

    five_second, five_second_baseline = metric_value(
        "five_second_completion_rate"
    )
    if five_second is not None and (
        five_second < 25
        or (
            five_second_baseline is not None
            and five_second < five_second_baseline * 0.75
        )
    ):
        decisions.append(
            {
                "priority": 2,
                "metric": "five_second_completion_rate",
                "current": five_second,
                "baseline": five_second_baseline,
                "timeline_range": "2-5s",
                "evidence": "前5秒流失明显",
                "action": "前5秒只保留一个判断和三项清单，不重复提问。",
                "script_effect": "第二句立即进入目标、核对、作品三项判断。",
            }
        )

    average_watch, average_watch_baseline = metric_value("average_watch_seconds")
    if average_watch is not None and (
        average_watch < 5
        or (
            average_watch_baseline is not None
            and average_watch < average_watch_baseline
        )
    ):
        decisions.append(
            {
                "priority": 3,
                "metric": "average_watch_seconds",
                "current": average_watch,
                "baseline": average_watch_baseline,
                "timeline_range": "0-15s",
                "evidence": "平均观看时长偏低",
                "action": "默认生成15-25秒主稿，核心结论在第10秒前说完。",
                "script_effect": "主稿压缩为四句，先结论后解释。",
            }
        )

    full_completion, full_completion_baseline = metric_value(
        "full_completion_rate"
    )
    if full_completion is not None and full_completion < 5:
        decisions.append(
            {
                "priority": 4,
                "metric": "full_completion_rate",
                "current": full_completion,
                "baseline": full_completion_baseline,
                "timeline_range": "结尾",
                "evidence": "完整完播偏低",
                "action": "删除强销售铺垫，结尾只保留一个低成本讨论问题。",
                "script_effect": "CTA改为单一评论问题。",
            }
        )

    engagement = _number((analysis.get("signals") or {}).get("engagement_rate"))
    if engagement is not None and engagement < 3:
        decisions.append(
            {
                "priority": 5,
                "metric": "engagement_rate",
                "current": engagement,
                "baseline": 3.0,
                "timeline_range": "主体",
                "evidence": "互动率低于可解释阈值",
                "action": "使用三步清单，让家长可以收藏并回答一个具体问题。",
                "script_effect": "主体改为三件事清单。",
            }
        )

    if not decisions:
        decisions.append(
            {
                "priority": 1,
                "metric": "validated_direction",
                "current": None,
                "baseline": None,
                "timeline_range": "全片",
                "evidence": "现有真实数据未显示明显单点短板",
                "action": "保留当前钩子结构，只提高具体性和事实可核验性。",
                "script_effect": "沿用方向，避免扩大未经证实的结论。",
            }
        )
    return decisions


def build_data_driven_copy_package(
    analysis: dict[str, Any],
    decisions: list[dict[str, Any]],
    *,
    account: dict[str, Any],
    source_package: dict[str, Any] | None = None,
) -> dict[str, Any]:
    source_package = source_package or {}
    next_video = dict(analysis.get("next_video") or {})
    signals = dict(analysis.get("signals") or {})
    title = str(
        next_video.get("title")
        or source_package.get("title")
        or "孩子学AI，先看能不能做出作品"
    ).strip()
    recommended_hook = str(
        next_video.get("hook")
        or "孩子学AI，先别数工具，先看他能不能做出一个作品。"
    ).strip()
    audience = str(
        source_package.get("audience")
        or account.get("audience")
        or "带孩子一起学习和使用AI的家庭"
    ).strip()
    result = str(
        source_package.get("result")
        or "让孩子说清目标、核对过程，并交付自己的作品"
    ).strip()
    has_conversion_signal = any(
        _number(signals.get(key)) not in (None, 0)
        for key in ("messages", "qualified_parent_leads", "p0_intent")
    )
    account_cta = str(
        account.get("desired_action")
        or account.get("cta")
        or source_package.get("cta")
        or ""
    ).strip()
    cta = (
        account_cta
        if has_conversion_signal and account_cta
        else "评论区告诉我，你最想先看孩子哪一步。"
    )
    hook_variants = [
        {
            "text": recommended_hook,
            "score": 92,
            "reason": "直接出现家长问题和作品结果，回应前2秒跳出。",
        },
        {
            "text": "孩子会用十个AI工具，不如先把一个作品讲清楚。",
            "score": 89,
            "reason": "用具体对比降低理解成本，适合清单型续篇。",
        },
        {
            "text": "判断孩子是不是真的会用AI，只看这三件事。",
            "score": 86,
            "reason": "数字清单进入快，方便收藏和复述。",
        },
    ]
    short_script = "\n".join(
        [
            hook_variants[0]["text"],
            "家长别数工具，先看三件事：目标能说清、过程会核对、结果能表达。",
            "能解释、能修改、能交付，才是真的会用AI。",
            cta,
        ]
    )
    long_script = "\n".join(
        [
            hook_variants[0]["text"],
            f"对{audience}来说，真正值得观察的不是孩子打开了多少工具。",
            "第一，看他能不能先说清楚要解决什么；第二，看他会不会核对AI给出的答案；第三，看他能不能把结果改成自己的作品并讲明白。",
            "如果这三步说不清，就先缩小任务，不要继续堆工具。",
            f"能反复解释、验证和修改，最后做到{result}，才是在建立未来真正需要的能力。",
            "我们会继续讨论孩子如何把AI用进真实学习和生活，而不是制造新的工具焦虑。",
            cta,
        ]
    )
    source_facts = list(source_package.get("fact_ledger") or [])
    source_facts.append(
        {
            "statement": "本稿仅依据真实发布后数据调整结构和节奏",
            "source": "源任务数据复盘",
            "authorized": True,
            "allowed_positions": ["制作说明"],
            "confirmed": True,
        }
    )
    cover_variants = [
        "孩子学AI\n先看能不能做出作品",
        "工具会得多\n不等于真的会用AI",
        "判断孩子会不会AI\n只看这三件事",
    ]
    visual_cards = [
        {
            "timeline": "0-2s",
            "text": "工具数量 ≠ AI能力",
            "visual": "HyperFrames 对比标题，口播人物保持主画面。",
        },
        {
            "timeline": "2-8s",
            "text": "目标 / 核对 / 作品",
            "visual": "三项清单逐项点亮，不使用虚构证据画面。",
        },
        {
            "timeline": "8-15s",
            "text": "解释 / 修改 / 交付",
            "visual": "关键词卡片与人物口播交替，结尾回到干净口播。",
        },
    ]
    return {
        "title": title,
        "hook": hook_variants[0]["text"],
        "hook_variants": hook_variants,
        "title_variants": [
            title,
            "孩子会用AI，不等于会了很多工具",
        ],
        "short_script": short_script,
        "long_script": long_script,
        "shootable_script": short_script,
        "description": f"{title}。用目标、核对和作品三件事判断孩子是否真正会用AI。",
        "publish_description": f"{title}。{cta}",
        "topic": str(next_video.get("direction") or "清单型续篇"),
        "audience": audience,
        "pain": "只看工具数量，忽略孩子是否能解释、核对和完成作品",
        "result": result,
        "cta": cta,
        "keywords": ["孩子学AI", "AI作品", "家庭AI学习", "判断能力", "项目式学习"],
        "tags": list(source_package.get("tags") or ["AI", "内容创作", "工作流"]),
        "cover_variants": cover_variants,
        "visual_cards": visual_cards,
        "fact_ledger": source_facts,
        "data_driven_decisions": decisions,
        "provider": "data_driven_rules",
        "production_mode": "digital_human_primary",
    }


def _source_package(source_dir: Path) -> dict[str, Any]:
    for name in ("one_click_package.json", "publish_pack.json"):
        payload = _read_json(source_dir / name)
        if payload:
            return payload
    return {}


def _source_benchmark_analysis(
    analysis: dict[str, Any],
    source_package: dict[str, Any],
    decisions: list[dict[str, Any]],
) -> dict[str, Any]:
    transcript = str(
        source_package.get("short_script")
        or source_package.get("shootable_script")
        or ""
    ).strip()
    return {
        "transcript": transcript,
        "transcript_text": transcript,
        "duration_seconds": 0,
        "summary": {
            "reusable_rules": [
                str(item.get("script_effect") or item.get("action") or "")
                for item in decisions
                if str(item.get("script_effect") or item.get("action") or "").strip()
            ],
            "source": "published_video_and_real_metrics",
            "source_title": analysis.get("source_title") or "",
        },
        "timeline": [],
        "visual_nodes": [],
        "transitions": [],
        "pip_changes": [],
        "subtitle_changes": [],
        "emotion_changes": [],
    }


def _material_summary() -> dict[str, Any]:
    return {
        "source_mode": "data_driven_next",
        "authorized_assets": [],
        "restricted_assets": [],
        "notes": [
            "本任务只复用源作品的账号事实与真实数据结论。",
            "不复用竞品原声、画面或未授权素材。",
        ],
    }


def _data_driven_idempotency_key(
    source_job_id: str,
    source_analysis_sha256: str,
    profile_snapshot_sha256_value: str,
) -> str:
    body = "\n".join(
        (source_job_id, source_analysis_sha256, profile_snapshot_sha256_value)
    )
    return "sha256:" + hashlib.sha256(body.encode("utf-8")).hexdigest()


def _load_historical_profile_snapshot(
    service: Any,
    profile_snapshot_id: str,
    ip_id: str,
    content_lane_id: str,
) -> dict[str, Any]:
    try:
        snapshot = dict(service.load_snapshot(profile_snapshot_id))
    except Exception as error:
        raise ValueError("profile_snapshot_tampered") from error
    digest = str(snapshot.get("profile_snapshot_sha256") or "").strip()
    body = {
        key: value
        for key, value in snapshot.items()
        if key != "profile_snapshot_sha256"
    }
    if (
        not digest
        or digest != profile_snapshot_sha256(body)
        or snapshot.get("ip_id") != ip_id
        or snapshot.get("content_lane_id") != content_lane_id
    ):
        raise ValueError("profile_snapshot_mismatch")
    return snapshot


def _read_json_object(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _validate_reusable_data_driven_job(
    job_id: str,
    *,
    service: Any,
    source_job_id: str,
    source_analysis_sha256: str,
    profile_snapshot_id: str,
    profile_snapshot_sha256_value: str,
    ip_id: str,
    content_lane_id: str,
    idempotency_key: str,
) -> tuple[dict[str, Any] | None, str]:
    try:
        payload = one_click_jobs.load_one_click_job(job_id, include_render=False)
    except FileNotFoundError:
        return None, "missing_job"
    except Exception:
        return None, "malformed_job"
    if not isinstance(payload, dict):
        return None, "malformed_job"

    expected = {
        "data_driven_idempotency_key": idempotency_key,
        "source_job_id": source_job_id,
        "source_analysis_sha256": source_analysis_sha256,
        "profile_snapshot_id": profile_snapshot_id,
        "profile_snapshot_sha256": profile_snapshot_sha256_value,
        "ip_id": ip_id,
        "content_lane_id": content_lane_id,
    }
    if any(payload.get(field) != value for field, value in expected.items()):
        return None, "binding_mismatch"

    try:
        snapshot = one_click_jobs._validate_profile_snapshot(payload, service)
    except Exception:
        return None, "snapshot_artifact_invalid"
    if any(snapshot.get(field) != expected[field] for field in (
        "profile_snapshot_id",
        "profile_snapshot_sha256",
        "ip_id",
        "content_lane_id",
    )):
        return None, "snapshot_artifact_invalid"

    work_dir = one_click_jobs.ONE_CLICK_DIR / job_id
    source_artifact = _read_json_object(work_dir / "data_driven_source.json")
    if source_artifact is None:
        return None, "data_source_artifact_invalid"
    if any(source_artifact.get(field) != expected[field] for field in (
        "source_job_id",
        "source_analysis_sha256",
        "profile_snapshot_id",
        "profile_snapshot_sha256",
        "ip_id",
        "content_lane_id",
    )):
        return None, "data_source_artifact_invalid"
    return payload, ""


def _quarantine_idempotency_entry(
    index_path: Path,
    index: dict[str, Any],
    versions: dict[str, Any],
    idempotency_key: str,
    entry: Any,
    reason: str,
) -> None:
    versions.pop(idempotency_key, None)
    existing_quarantine = index.get("quarantined_idempotency_entries")
    quarantined = (
        [item for item in existing_quarantine if isinstance(item, dict)]
        if isinstance(existing_quarantine, list)
        else []
    )
    quarantined.append(
        {
            "idempotency_key": idempotency_key,
            "job_id": str(entry.get("job_id") or "") if isinstance(entry, dict) else "",
            "reason": reason,
            "quarantined_at": _now_iso(),
        }
    )
    index["versions"] = versions
    index["quarantined_idempotency_entries"] = quarantined
    index["updated_at"] = _now_iso()
    _write_json(index_path, index)


def prepare_data_driven_next_job(
    source_job_id: str,
    *,
    source_dir: Path,
    account: dict[str, Any],
    digital_human_mode: str,
    ip_id: str,
    content_lane_id: str,
    requested_profile_version: str | int | None = None,
    profile_snapshot_id: str | None = None,
    ip_memory_service: Any | None = None,
) -> dict[str, Any]:
    if digital_human_mode not in one_click_jobs.DIGITAL_HUMAN_MODES:
        raise ValueError("数字人模式仅支持 HeyGen API 全自动或 HeyGen 网页半自动")
    ip_id = str(ip_id or "").strip()
    content_lane_id = str(content_lane_id or "").strip()
    profile_snapshot_id = str(profile_snapshot_id or "").strip()
    if not ip_id or not content_lane_id:
        raise ValueError("profile_snapshot_required")
    if profile_snapshot_id and requested_profile_version is not None:
        raise ValueError("profile_snapshot_selection_invalid")
    metrics = _read_json(source_dir / "metrics.json")
    platform_analysis = _read_json(source_dir / "platform_metrics_analysis.json")
    analysis = _read_json(source_dir / "next_video_analysis.json")
    if analysis.get("state") != "ready":
        missing = "、".join(str(item) for item in analysis.get("missing") or [])
        suffix = f"：{missing}" if missing else ""
        raise ValueError(f"核心数据尚未满足下一条制作条件{suffix}")

    fingerprint = source_analysis_fingerprint(metrics, platform_analysis, analysis)
    service = one_click_jobs._ip_memory_service(ip_memory_service)
    if profile_snapshot_id:
        profile_snapshot = _load_historical_profile_snapshot(
            service, profile_snapshot_id, ip_id, content_lane_id
        )
        job_id = ""
    else:
        job_id = uuid.uuid4().hex[:12]
        try:
            profile_snapshot = dict(
                service.freeze_task_snapshot(
                    job_id,
                    ip_id,
                    content_lane_id,
                    requested_profile_version if requested_profile_version is not None else "current",
                )
            )
        except Exception as error:
            raise ValueError("profile_snapshot_required") from error
    snapshot_digest = str(profile_snapshot["profile_snapshot_sha256"])
    idempotency_key = _data_driven_idempotency_key(
        source_job_id, fingerprint, snapshot_digest
    )
    index_path = source_dir / "next_video_production.json"
    index = _read_json(index_path)
    versions = dict(index.get("versions") or {}) if isinstance(index.get("versions"), dict) else {}
    existing = versions.get(idempotency_key)
    if existing is not None:
        if not isinstance(existing, dict) or not str(existing.get("job_id") or "").strip():
            _quarantine_idempotency_entry(
                index_path, index, versions, idempotency_key, existing, "malformed_index_entry"
            )
        else:
            payload, invalid_reason = _validate_reusable_data_driven_job(
                str(existing["job_id"]),
                service=service,
                source_job_id=source_job_id,
                source_analysis_sha256=fingerprint,
                profile_snapshot_id=str(profile_snapshot["profile_snapshot_id"]),
                profile_snapshot_sha256_value=snapshot_digest,
                ip_id=ip_id,
                content_lane_id=content_lane_id,
                idempotency_key=idempotency_key,
            )
            if payload is not None:
                return {**payload, "idempotent_reuse": True}
            _quarantine_idempotency_entry(
                index_path, index, versions, idempotency_key, existing, invalid_reason
            )

    decisions = build_data_driven_decisions(analysis, platform_analysis)
    source_package = _source_package(source_dir)
    copy_package = build_data_driven_copy_package(
        analysis,
        decisions,
        account=account,
        source_package=source_package,
    )
    benchmark_analysis = _source_benchmark_analysis(
        analysis, source_package, decisions
    )
    material_summary = _material_summary()
    if not job_id:
        job_id = uuid.uuid4().hex[:12]
    source_snapshot = {
        "source_job_id": source_job_id,
        "source_analysis_sha256": fingerprint,
        "profile_snapshot_id": profile_snapshot["profile_snapshot_id"],
        "profile_snapshot_sha256": snapshot_digest,
        "ip_id": ip_id,
        "content_lane_id": content_lane_id,
        "source_analysis_updated_at": analysis.get("source_updated_at") or "",
        "metrics_snapshot": metrics,
        "platform_metrics_analysis_snapshot": platform_analysis,
        "next_video_analysis_snapshot": analysis,
        "created_at": _now_iso(),
    }
    one_click_jobs.save_one_click_job(
        {
            "job_id": job_id,
            "state": "preparing_content_review",
            "stage": "data_driven_copy",
            "progress": 55,
            "message": "真实数据已锁定，正在生成下一条完整口播稿",
            "text": "",
            "url": "",
            "source_asset_id": "",
            "digital_human_requested": True,
            "digital_human_mode": digital_human_mode,
            "production_mode": "digital_human_primary",
            "initiated_by": "data_driven_next",
            "digital_human": None,
            "benchmark_asset_id": "",
            "render_job_id": "",
            "copy": copy_package,
            "benchmark_analysis": benchmark_analysis,
            "workspace_summary": {"account": account},
            "material_summary": material_summary,
            "data_driven_source": source_snapshot,
            "data_driven_decisions": decisions,
            "source_job_id": source_job_id,
            "source_analysis_sha256": fingerprint,
            "data_driven_idempotency_key": idempotency_key,
            "ip_id": ip_id,
            "content_lane_id": content_lane_id,
            "requested_profile_version": (
                None if profile_snapshot_id else requested_profile_version or "current"
            ),
            "profile_version": profile_snapshot["profile_version"],
            "profile_snapshot_id": profile_snapshot["profile_snapshot_id"],
            "profile_snapshot_sha256": snapshot_digest,
            "ip_context_legacy_unbound": False,
            "workflow_schema_version": one_click_jobs.CURRENT_WORKFLOW_SCHEMA_VERSION,
            "error": "",
            "auto_recovery_attempts": 0,
            "recovery_generation": 0,
            "recovery_attempt_token": "",
            "active_attempt_token": "",
            "created_at": _now_iso(),
        }
    )
    work_dir = one_click_jobs.ONE_CLICK_DIR / job_id
    one_click_jobs._write_profile_snapshot_copy(job_id, profile_snapshot)
    _write_json(work_dir / "data_driven_source.json", source_snapshot)
    _write_json(work_dir / "data_driven_decisions.json", decisions)
    payload = one_click_jobs.prepare_content_review(job_id)
    review = dict(payload.get("content_review") or {})
    review["data_driven_source"] = {
        "source_job_id": source_job_id,
        "source_title": analysis.get("source_title") or "",
        "source_analysis_updated_at": analysis.get("source_updated_at") or "",
        "source_analysis_sha256": fingerprint,
    }
    review["change_analysis"] = [
        {
            "dimension": str(item.get("metric") or "数据结论"),
            "retained": [str(item.get("evidence") or "")],
            "changed": str(item.get("script_effect") or item.get("action") or ""),
            "reason": str(item.get("action") or ""),
            "originality_boundary": "数据只用于改进结构和节奏，不作为对外成绩宣传。",
            "risk": "不得补写数据未证明的案例、收益或学习效果。",
        }
        for item in decisions
    ]
    _write_json(work_dir / "content_review.json", review)
    payload = one_click_jobs.update_one_click_job(
        job_id,
        content_review=review,
        data_driven_source=source_snapshot,
        data_driven_decisions=decisions,
    )
    versions[idempotency_key] = {
        "job_id": job_id,
        "source_job_id": source_job_id,
        "source_analysis_sha256": fingerprint,
        "profile_snapshot_sha256": snapshot_digest,
        "created_at": payload.get("created_at") or _now_iso(),
    }
    _write_json(
        index_path,
        {
            **index,
            "source_job_id": source_job_id,
            "latest_analysis_sha256": fingerprint,
            "versions": versions,
            "updated_at": _now_iso(),
        },
    )
    return {**payload, "idempotent_reuse": False}
