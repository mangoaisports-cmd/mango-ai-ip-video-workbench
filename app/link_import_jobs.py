from __future__ import annotations

import json
import re
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from .content_foundation import extract_supported_url, get_asset, import_link
from .runtime_paths import resolve_runtime_paths


IMPORT_JOBS_DIR = resolve_runtime_paths().import_jobs_root
REFERENCE_VIDEO_QUALITY = "540p"
OWNED_VIDEO_QUALITY = "1080p"
ANALYSIS_VIDEO_QUALITY = "360p"
JOB_ID_PATTERN = re.compile(r"^[a-f0-9]{12}$")
JOB_LOCK = threading.RLock()
ACTIVE_JOBS: set[str] = set()


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def validate_job_id(job_id: str) -> str:
    if not JOB_ID_PATTERN.fullmatch(job_id):
        raise ValueError("导入任务 ID 无效")
    return job_id


def job_dir(job_id: str) -> Path:
    return IMPORT_JOBS_DIR / validate_job_id(job_id)


def job_status_path(job_id: str) -> Path:
    return job_dir(job_id) / "status.json"


def load_import_job(job_id: str) -> dict[str, Any]:
    path = job_status_path(job_id)
    if not path.exists():
        raise FileNotFoundError("导入任务不存在")
    return json.loads(path.read_text(encoding="utf-8"))


def save_import_job(payload: dict[str, Any]) -> dict[str, Any]:
    payload = dict(payload)
    job_id = validate_job_id(str(payload["job_id"]))
    destination = job_status_path(job_id)
    destination.parent.mkdir(parents=True, exist_ok=True)
    payload["updated_at"] = now_iso()
    temp_path = destination.with_suffix(".tmp")
    temp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temp_path.replace(destination)
    return payload


def update_import_job(job_id: str, **updates: Any) -> dict[str, Any]:
    with JOB_LOCK:
        payload = load_import_job(job_id)
        payload.update(updates)
        return save_import_job(payload)


def list_import_jobs(limit: int = 20) -> list[dict[str, Any]]:
    IMPORT_JOBS_DIR.mkdir(parents=True, exist_ok=True)
    paths = sorted(
        IMPORT_JOBS_DIR.glob("*/status.json"),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    jobs: list[dict[str, Any]] = []
    for path in paths[: max(1, min(limit, 100))]:
        try:
            jobs.append(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError):
            continue
    return jobs


def _is_active(job_id: str) -> bool:
    with JOB_LOCK:
        return job_id in ACTIVE_JOBS


def prepare_import_job(
    text: str,
    rights_confirmed: bool = False,
    *,
    temporary: bool = False,
) -> tuple[dict[str, Any], bool]:
    url = extract_supported_url(text)
    video_quality = (
        ANALYSIS_VIDEO_QUALITY
        if temporary
        else OWNED_VIDEO_QUALITY
        if rights_confirmed
        else REFERENCE_VIDEO_QUALITY
    )
    with JOB_LOCK:
        for existing in list_import_jobs(limit=100):
            if (
                existing.get("url") != url
                or bool(existing.get("rights_confirmed")) != rights_confirmed
                or bool(existing.get("temporary")) != temporary
            ):
                continue
            state = existing.get("state")
            existing_asset = existing.get("asset") or {}
            temporary_path = Path(str(existing_asset.get("path") or ""))
            if state == "succeeded" and (
                (temporary and temporary_path.is_file())
                or (not temporary and get_asset(str(existing.get("asset_id", ""))))
            ):
                existing["reused"] = True
                return existing, False
            if _is_active(existing["job_id"]):
                existing["reused"] = True
                return existing, False
            existing.update(
                {
                    "state": "queued",
                    "stage": "resuming",
                    "message": (
                        "已找到未完成分析，准备从保留进度继续提取音画"
                        if temporary
                        else "已找到未完成任务，准备从保留进度继续"
                    ),
                    "can_retry": False,
                    "error": "",
                    "attempts": int(existing.get("attempts", 0)) + 1,
                    "reused": True,
                    "video_quality": existing.get("video_quality", video_quality),
                    "temporary": temporary,
                }
            )
            return save_import_job(existing), True

        job_id = uuid.uuid4().hex[:12]
        payload = {
            "job_id": job_id,
            "asset_id": job_id,
            "url": url,
            "text": text.strip(),
            "rights_confirmed": rights_confirmed,
            "temporary": temporary,
            "video_quality": video_quality,
            "state": "queued",
            "stage": "queued",
            "message": (
                "对标音画临时提取任务已排队，不会进入素材库"
                if temporary
                else "后台导入任务已排队"
            ),
            "downloaded_bytes": 0,
            "total_bytes": None,
            "percent": 0,
            "attempts": 1,
            "can_retry": False,
            "error": "",
            "asset": None,
            "created_at": now_iso(),
            "updated_at": now_iso(),
            "reused": False,
        }
        return save_import_job(payload), True


def prepare_retry(job_id: str) -> tuple[dict[str, Any], bool]:
    with JOB_LOCK:
        payload = load_import_job(job_id)
        if payload.get("state") == "succeeded":
            return payload, False
        if _is_active(job_id):
            return payload, False
        payload.update(
            {
                "state": "queued",
                "stage": "resuming",
                "message": (
                    "准备从已保留进度继续提取对标音画"
                    if payload.get("temporary")
                    else "准备从已保留进度继续下载"
                ),
                "can_retry": False,
                "error": "",
                "attempts": int(payload.get("attempts", 0)) + 1,
            }
        )
        return save_import_job(payload), True


def _progress_message(
    downloaded: int,
    total: int | None,
    percent: float | None,
    *,
    temporary: bool = False,
) -> str:
    downloaded_mb = downloaded / 1024 / 1024
    action = "正在临时读取对标音画" if temporary else "正在后台下载"
    if total:
        total_mb = total / 1024 / 1024
        return f"{action}：{downloaded_mb:.1f} / {total_mb:.1f} MB（{percent or 0:.1f}%）"
    return f"{action}：已读取 {downloaded_mb:.1f} MB"


def _friendly_error(error: Exception, *, temporary: bool = False) -> str:
    message = str(error)
    lowered = message.lower()
    action = "提取对标音画" if temporary else "下载"
    if "登录态" in message or "cookie" in lowered or "login" in lowered:
        return f"抖音登录态不可用，请先在账号管理重新登录后继续{action}"
    if "最长等待时间" in message:
        return f"本次{action}等待时间过长，进度已经保留，可稍后继续"
    if "下载中断" in message or "failed downloading" in lowered or "timeout" in lowered:
        return f"网络中断或抖音响应过慢，进度已经保留，可点击继续{action}"
    return f"{action}暂时失败，已保留可恢复数据；可点击继续"


def run_import_job(
    job_id: str,
    importer: Callable[..., dict[str, Any]] = import_link,
) -> None:
    validate_job_id(job_id)
    with JOB_LOCK:
        if job_id in ACTIVE_JOBS:
            return
        ACTIVE_JOBS.add(job_id)
    try:
        payload = update_import_job(
            job_id,
            state="running",
            stage="resolving",
            message=(
                "正在解析分享链接并准备临时读取低清音画，不会进入素材库"
                if load_import_job(job_id).get("temporary")
                else "正在解析分享链接并准备下载"
            ),
            can_retry=False,
            percent=2,
        )
        staging = job_dir(job_id) / "staging"

        def on_progress(progress: dict[str, Any]) -> None:
            downloaded = int(progress.get("downloaded_bytes") or 0)
            total_value = progress.get("total_bytes")
            total = int(total_value) if isinstance(total_value, (int, float)) and total_value > 0 else None
            percent_value = progress.get("percent")
            percent = float(percent_value) if isinstance(percent_value, (int, float)) else None
            update_import_job(
                job_id,
                state="running",
                stage="downloading",
                downloaded_bytes=downloaded,
                total_bytes=total,
                percent=percent,
                message=_progress_message(
                    downloaded,
                    total,
                    percent,
                    temporary=bool(payload.get("temporary")),
                ),
            )

        asset = importer(
            payload["text"],
            rights_confirmed=bool(payload.get("rights_confirmed")),
            asset_id=payload["asset_id"],
            staging=staging,
            timeout=3600,
            video_quality=str(payload.get("video_quality") or REFERENCE_VIDEO_QUALITY),
            temporary=bool(payload.get("temporary")),
            progress_callback=on_progress,
        )
        update_import_job(
            job_id,
            state="succeeded",
            stage="complete",
            message=asset.get("message", "链接素材已入库"),
            downloaded_bytes=int(asset.get("size") or 0),
            total_bytes=int(asset.get("size") or 0),
            percent=100,
            can_retry=False,
            error="",
            asset=asset,
        )
    except Exception as error:
        try:
            current = load_import_job(job_id)
            update_import_job(
                job_id,
                state="failed",
                stage="paused",
                message=_friendly_error(error, temporary=bool(current.get("temporary"))),
                can_retry=True,
                error=str(error)[-2400:],
                percent=current.get("percent"),
            )
        except Exception:
            pass
    finally:
        with JOB_LOCK:
            ACTIVE_JOBS.discard(job_id)
