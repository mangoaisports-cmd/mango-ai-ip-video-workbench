from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .platform_metrics_analysis import build_platform_metrics_analysis

PLATFORM_METRIC_NAMES = {
    "douyin": "抖音",
    "xiaohongshu": "小红书",
    "tencent": "视频号",
}
DEEP_METRIC_KEYS = {
    "metric_provenance",
    "retention_metrics",
    "account_baseline",
    "account_audience_profile",
    "post_viewer_profile",
    "deep_metrics_state",
    "deep_metrics_message",
}
AUDIENCE_DISTRIBUTION_KEYS = (
    "gender",
    "age",
    "regions",
    "interests",
    "active_hours",
)


def _load_tracking(job_dir: Path) -> dict[str, Any]:
    path = job_dir / "metrics_tracking.json"
    if not path.exists():
        return {"state": "collecting", "platforms": {}}
    return json.loads(path.read_text(encoding="utf-8"))


def _write_tracking(job_dir: Path, tracking: dict[str, Any]) -> dict[str, Any]:
    (job_dir / "metrics_tracking.json").write_text(
        json.dumps(tracking, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return tracking


def _load_speech_verification(job_dir: Path) -> dict[str, Any] | None:
    path = job_dir / "speech_verification.json"
    if not path.exists():
        return None
    speech = json.loads(path.read_text(encoding="utf-8"))
    transcript_path = job_dir / "digital-human-transcript.json"
    if transcript_path.exists():
        transcript = json.loads(transcript_path.read_text(encoding="utf-8"))
        speech["segments"] = transcript.get("segments") or []
    return speech


def _sanitize_audience_profile(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    profile: dict[str, Any] = {}
    scope = str(value.get("scope") or "").strip()
    if scope:
        profile["scope"] = scope[:50]
    for key in AUDIENCE_DISTRIBUTION_KEYS:
        entries = []
        for item in value.get(key) or []:
            if not isinstance(item, dict):
                continue
            label = str(item.get("label") or "").strip()
            metric = item.get("value")
            if not label or isinstance(metric, bool) or not isinstance(
                metric, (int, float)
            ):
                continue
            entries.append({"label": label[:100], "value": metric})
        if entries:
            profile[key] = entries
    return profile or None


def _write_platform_analysis(
    job_dir: Path, tracking: dict[str, Any]
) -> None:
    payload = {
        "updated_at": tracking.get("updated_at", ""),
        "platforms": {
            platform: item["analysis"]
            for platform, item in tracking.get("platforms", {}).items()
            if isinstance(item.get("analysis"), dict)
        },
    }
    (job_dir / "platform_metrics_analysis.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def initialize_tracking_platforms(
    job_dir: Path, platforms: dict[str, dict[str, str]]
) -> dict[str, Any]:
    tracking = _load_tracking(job_dir)
    for platform, item in platforms.items():
        record = tracking["platforms"].setdefault(platform, {"snapshots": []})
        record.setdefault("snapshots", [])
        record.update(
            {
                "account": str(item.get("account") or "local-account"),
                "name": str(
                    item.get("name")
                    or PLATFORM_METRIC_NAMES.get(platform)
                    or platform
                ),
            }
        )
        if record.get("state") not in {"collected", "login_required"}:
            record["state"] = "waiting_sync"
            record["message"] = "等待同步平台作品数据"
    tracking["updated_at"] = datetime.now().astimezone().isoformat(
        timespec="seconds"
    )
    return _write_tracking(job_dir, tracking)


def record_collection_error(
    job_dir: Path,
    *,
    platform: str,
    account: str,
    message: str,
) -> dict[str, Any]:
    tracking = _load_tracking(job_dir)
    record = tracking["platforms"].setdefault(platform, {"snapshots": []})
    login_required = any(
        marker in message for marker in ("登录", "cookie", "授权")
    )
    record.update(
        {
            "account": account,
            "name": PLATFORM_METRIC_NAMES.get(platform, platform),
            "state": "login_required" if login_required else "sync_failed",
            "message": message,
            "last_attempt_at": datetime.now().astimezone().isoformat(
                timespec="seconds"
            ),
        }
    )
    tracking["state"] = "attention_required" if login_required else "partial"
    tracking["updated_at"] = record["last_attempt_at"]
    return _write_tracking(job_dir, tracking)


def _write_aggregate_metrics(job_dir: Path, tracking: dict[str, Any]) -> None:
    collected = [
        item
        for item in tracking.get("platforms", {}).values()
        if item.get("state") == "collected" and isinstance(item.get("latest"), dict)
    ]
    if not collected:
        return
    aggregate = {
        key: sum(int(item["latest"].get(key, 0)) for item in collected)
        for key in ("play", "likes", "comments", "saves", "shares")
    }
    metrics_path = job_dir / "metrics.json"
    public_metrics = (
        json.loads(metrics_path.read_text(encoding="utf-8"))
        if metrics_path.exists()
        else {}
    )
    for key, value in aggregate.items():
        public_metrics[key] = str(value)
    public_metrics.update(
        {
            "collected_at": tracking.get("updated_at", ""),
            "source": "platform_aggregate",
            "platform_count": len(collected),
            "notes": (
                f"跨平台自动汇总：{len(collected)} 个平台最近一次公开指标。"
                "各平台明细、同步状态和采集时间见上方列表；"
                "完播、平均观看及私信线索仍保持人工确认。"
            ),
        }
    )
    metrics_path.write_text(
        json.dumps(public_metrics, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def parse_collector_output(output: str) -> dict[str, Any]:
    for line in reversed(str(output or "").splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict) and payload.get("platform"):
            return payload
    raise ValueError("平台数据采集器没有返回结构化结果")


def merge_collection_result(
    job_dir: Path, result: dict[str, Any], *, account: str
) -> dict[str, Any]:
    tracking = _load_tracking(job_dir)
    platform = str(result["platform"])
    metrics = {key: int(value) for key, value in result.get("metrics", {}).items()}
    collected_at = str(result.get("collected_at") or datetime.now().astimezone().isoformat(timespec="seconds"))
    record = tracking["platforms"].setdefault(
        platform,
        {
            "account": account,
            "state": "collecting",
            "snapshots": [],
        },
    )
    snapshot = {"collected_at": collected_at, **metrics}
    if not record["snapshots"] or record["snapshots"][-1] != snapshot:
        record["snapshots"].append(snapshot)
    record.update(
        {
            "account": account,
            "name": PLATFORM_METRIC_NAMES.get(platform, platform),
            "state": "collected",
            "platform_post_key": result.get("platform_post_key", ""),
            "matched_title": result.get("title", ""),
            "posted_at": result.get("posted_at", ""),
            "source_url": result.get("source_url", ""),
            "latest": metrics,
            "last_collected_at": collected_at,
            "next_collect_at": (
                datetime.now().astimezone() + timedelta(minutes=30)
            ).isoformat(timespec="seconds"),
            "message": "已从平台内容管理页同步公开指标",
        }
    )
    if "deep_metrics_state" in result:
        for key in DEEP_METRIC_KEYS - set(result):
            record.pop(key, None)
        record.pop("analysis", None)
    for key in DEEP_METRIC_KEYS:
        if key in result:
            if key in {"account_audience_profile", "post_viewer_profile"}:
                record[key] = _sanitize_audience_profile(result[key])
            else:
                record[key] = result[key]
    provenance = record.get("metric_provenance")
    if isinstance(provenance, dict):
        provenance["collected_at"] = collected_at
    if isinstance(record.get("retention_metrics"), dict):
        record["analysis"] = build_platform_metrics_analysis(
            record,
            speech_verification=_load_speech_verification(job_dir),
        )
    states = {
        item.get("state") for item in tracking.get("platforms", {}).values()
    }
    tracking["state"] = (
        "attention_required"
        if "login_required" in states
        else ("partial" if "sync_failed" in states else "collected")
    )
    tracking["updated_at"] = collected_at
    _write_tracking(job_dir, tracking)
    _write_aggregate_metrics(job_dir, tracking)
    _write_platform_analysis(job_dir, tracking)
    return tracking


def collect_sau_job_metrics(
    job_dir: Path,
    *,
    platform: str,
    sau_bin: str,
    sau_root: Path,
    account: str,
    title: str,
    timeout: int = 180,
) -> dict[str, Any]:
    command = [
        sau_bin,
        platform,
        "metrics",
        "--account",
        account,
        "--title",
        title,
    ]
    result = subprocess.run(
        command,
        cwd=sau_root,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=timeout,
        check=False,
    )
    if result.returncode != 0:
        name = PLATFORM_METRIC_NAMES.get(platform, platform)
        raise RuntimeError((result.stdout or f"{name}指标采集失败")[-3000:])
    payload = parse_collector_output(result.stdout or "")
    return merge_collection_result(job_dir, payload, account=account)


def collect_douyin_job_metrics(
    job_dir: Path,
    *,
    sau_bin: str,
    sau_root: Path,
    account: str,
    title: str,
    timeout: int = 180,
) -> dict[str, Any]:
    return collect_sau_job_metrics(
        job_dir,
        platform="douyin",
        sau_bin=sau_bin,
        sau_root=sau_root,
        account=account,
        title=title,
        timeout=timeout,
    )


def collect_tencent_job_metrics(
    job_dir: Path,
    *,
    sau_bin: str,
    sau_root: Path,
    account: str,
    title: str,
    timeout: int = 180,
) -> dict[str, Any]:
    return collect_sau_job_metrics(
        job_dir,
        platform="tencent",
        sau_bin=sau_bin,
        sau_root=sau_root,
        account=account,
        title=title,
        timeout=timeout,
    )
