from __future__ import annotations

import json
import re
from difflib import SequenceMatcher
from datetime import datetime
from pathlib import Path
from typing import Any

from .media_engines import heygem_status, load_engine_settings, selected_digital_status


RAW_ASSET_PATTERN = re.compile(r"^[0-9a-f]{20,}(?:_raw)?\.[a-z0-9]+$", re.IGNORECASE)
SPEECH_TEXT_PATTERN = re.compile(r"[^\u4e00-\u9fffA-Za-z0-9]+")


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def heygem_service_status() -> dict[str, Any]:
    status = heygem_status(load_engine_settings())
    return {
        "provider": "HeyGem compatible",
        "ready": bool(status.get("ready")),
        "video_online": bool(status.get("ready")),
        "voice_online": bool(status.get("ready")),
        **status,
    }


def digital_human_preflight(settings: dict[str, Any] | None = None) -> dict[str, Any]:
    settings = settings or load_engine_settings()
    provider = str(settings.get("digital_human_provider") or "heygen")
    status = selected_digital_status(settings)
    config = dict(settings.get("heygen") or {})
    avatar_ready = bool(str(config.get("avatar_id") or "").strip())
    voice_ready = bool(str(config.get("voice_id") or "").strip())
    message = "HeyGen 数字人与克隆音色已就绪"
    if not settings.get("digital_human_enabled"):
        message = "请先开启数字人主成片"
    elif provider != "heygen":
        message = "数字人主链路当前必须选择 HeyGen"
    elif not status.get("ready"):
        message = str(status.get("message") or "HeyGen 尚未就绪")
    elif not avatar_ready:
        message = "请先配置本人 HeyGen Avatar ID"
    elif not voice_ready:
        message = "请先配置本人克隆音色 Voice ID"
    ready = bool(
        settings.get("digital_human_enabled")
        and provider == "heygen"
        and status.get("ready")
        and avatar_ready
        and voice_ready
    )
    return {
        "ready": ready,
        "state": "ready" if ready else "setup_required",
        "provider": provider,
        "provider_label": status.get("label") or provider,
        "avatar_id_configured": avatar_ready,
        "voice_id_configured": voice_ready,
        "message": message,
    }


def _normalize_spoken_text(value: str) -> str:
    return SPEECH_TEXT_PATTERN.sub("", str(value or "")).lower()


def verify_spoken_script(expected: str, actual: str) -> dict[str, Any]:
    expected_normalized = _normalize_spoken_text(expected)
    actual_normalized = _normalize_spoken_text(actual)
    matcher = SequenceMatcher(None, expected_normalized, actual_normalized, autojunk=False)
    similarity = matcher.ratio() if expected_normalized and actual_normalized else 0.0
    matched_characters = sum(block.size for block in matcher.get_matching_blocks())
    coverage = matched_characters / len(expected_normalized) if expected_normalized else 0.0
    passed = bool(expected_normalized and similarity >= 0.82 and coverage >= 0.82)
    return {
        "passed": passed,
        "similarity": round(similarity, 4),
        "coverage": round(coverage, 4),
        "expected_characters": len(expected_normalized),
        "actual_characters": len(actual_normalized),
        "expected_normalized": expected_normalized,
        "actual_normalized": actual_normalized,
        "message": "数字人实际语音与冻结新文案一致" if passed else "数字人实际语音与冻结新文案不一致，已阻止进入剪辑",
    }


def appearance_label(source: dict[str, Any] | None, account_name: str) -> str:
    if not source:
        return ""
    title = str(source.get("title") or "").strip()
    if not title or RAW_ASSET_PATTERN.fullmatch(Path(title).name):
        return f"{account_name or '本人'} · 本人授权口播形象"
    return title


def select_avatar_source(
    workspace: dict[str, Any], preferred_asset_id: str = ""
) -> dict[str, Any] | None:
    candidates: list[tuple[int, int, float, dict[str, Any]]] = []
    for asset in workspace.get("assets", []):
        path = Path(str(asset.get("path") or ""))
        if asset.get("kind") != "video" or not asset.get("rights_confirmed") or not path.is_file():
            continue
        preferred = int(bool(preferred_asset_id and asset.get("asset_id") == preferred_asset_id))
        score = 0
        title = str(asset.get("title") or "").lower()
        tags = " ".join(str(item) for item in asset.get("tags", []))
        for keyword, value in (("数字人", 12), ("口播", 10), ("本人", 8), ("正面", 6)):
            if keyword in title or keyword in tags:
                score += value
        candidates.append((preferred, score, path.stat().st_mtime, asset))
    return max(candidates, key=lambda item: item[:3])[3] if candidates else None


def build_digital_human_plan(
    workspace: dict[str, Any],
    *,
    preferred_asset_id: str = "",
    script: str = "",
) -> dict[str, Any]:
    account = workspace.get("account", {})
    source = select_avatar_source(workspace, preferred_asset_id)
    settings = load_engine_settings()
    services = selected_digital_status(settings)
    preflight = digital_human_preflight(settings)
    source_ready = bool(source)
    ready = bool(preflight["ready"])
    provider = str(settings.get("digital_human_provider") or "heygen")
    voice_ready = ready and bool(preflight.get("voice_id_configured"))
    return {
        "state": "ready_to_render" if ready else "setup_required",
        "production_mode": "digital_human_primary",
        "provider": provider,
        "provider_label": services.get("label") or provider,
        "name": f"{account.get('account_name') or '本地创作者'}数字人分身",
        "role": account.get("positioning") or "待确认内容定位",
        "audience": account.get("audience") or "目标用户",
        "appearance": {
            "matched": source_ready or bool(preflight.get("avatar_id_configured")),
            "asset_id": source.get("asset_id", "") if source else "",
            "title": appearance_label(source, str(account.get("account_name") or "")),
            "source_title": source.get("title", "") if source else "",
            "rule": "只使用本人确认授权的 HeyGen Avatar ID；本地旧口播不参与本次成片",
        },
        "voice": {
            "mode": "voice_clone" if voice_ready else "provider_voice_pending",
            "label": "本人克隆音色" if voice_ready else "待配置授权音色",
            "rule": "不使用未授权音色；未真实渲染时绝不显示音色匹配完成",
        },
        "script": {
            "matched": bool(script.strip()),
            "characters": len(script.strip()),
            "rule": "冻结新稿是数字人语音、字幕和HyperFrames时间轴的唯一来源",
        },
        "output": {
            "primary": "数字人新口播 HyperFrames 主版",
            "backup": "无自动降级版本",
            "publish_default": "数字人主版",
            "human_review_required": True,
        },
        "services": services,
        "preflight": preflight,
        "message": preflight["message"],
        "updated_at": now_iso(),
    }


def persist_digital_human_plan(
    destination: Path,
    workspace: dict[str, Any],
    *,
    preferred_asset_id: str = "",
    script: str = "",
) -> dict[str, Any]:
    plan = build_digital_human_plan(
        workspace, preferred_asset_id=preferred_asset_id, script=script
    )
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(destination.suffix + ".tmp")
    temporary.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(destination)
    return plan
