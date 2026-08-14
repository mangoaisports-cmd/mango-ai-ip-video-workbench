from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import uuid
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any

from PIL import Image, ImageStat

from .content_automation import build_hotspot_associations, build_platform_packages
from .content_foundation import get_asset, load_state
from .pipeline import (
    FFMPEG,
    JOBS_DIR,
    JobSpec,
    Segment,
    create_job_dir,
    load_brand_profile,
    media_duration,
    probe_media,
    process_video,
    remaining_long_silences,
    run,
)
from .production_planning import build_production_plan
from .runtime_paths import resolve_runtime_paths
from .runtime_doctor import collect_runtime_doctor
from .runtime_settings import resolve_runtime_settings


PLAN_FILE = "ip_video_plan.json"
JOB_ID_PATTERN = re.compile(r"^ipagent-[a-f0-9]{10}$")
ACTIVE_JOBS: set[str] = set()
JOB_LOCK = threading.RLock()
RUNTIME_SETTINGS = resolve_runtime_settings(paths=resolve_runtime_paths())
JY_SKILL_ROOT = RUNTIME_SETTINGS.jianying_skill_root
JY_EXPORT_SCRIPT = Path(__file__).resolve().parents[1] / "scripts/export_jianying_draft.py"

UPSTREAM_SOURCES = {
    "money_printer_turbo": {
        "url": "https://github.com/harry0703/MoneyPrinterTurbo",
        "commit": "9c25f8214e0ead58c7461a3a2d6fce4ef7f97497",
        "license": "MIT",
        "distilled": ["文本转旁白", "脚本顺序素材匹配", "批量任务状态"],
    },
    "video_use": {
        "url": "https://github.com/browser-use/video-use",
        "commit": "92c2b34e44c205cbc2acae7f6ca7c1c219d5dd66",
        "license": "MIT",
        "distilled": ["文本优先EDL", "策略先确认", "最多三轮自检", "project.md记忆"],
    },
    "jianying_editor_skill": {
        "url": "https://github.com/luoluoluo22/jianying-editor-skill",
        "commit": "f421c8a036f4fda888a83b38fc90bb9c00d6faa9",
        "license": "MIT",
        "distilled": ["剪映草稿副本", "多轨时间线", "手动导出交接"],
    },
    "capcut_mate": {
        "url": "https://github.com/Hommy-master/capcut-mate",
        "license": "Apache-2.0",
        "distilled": ["REST草稿适配器", "时间线数据校验"],
    },
}


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def _write_status(job_dir: Path, stage: str, progress: int, message: str) -> None:
    _write_json(
        job_dir / "status.json",
        {"stage": stage, "progress": progress, "message": message},
    )


def editing_hard_rules() -> list[dict[str, Any]]:
    return [
        {"id": 1, "rule": "字幕在画面包装完成后合成", "enforcement": "HyperFrames最终包装阶段"},
        {"id": 2, "rule": "每段素材先独立标准化再拼接", "enforcement": "edit/segments逐段H.264"},
        {"id": 3, "rule": "音频首尾保留30毫秒淡化", "enforcement": "旁白音轨afade"},
        {"id": 4, "rule": "叠加素材从自己的时间零点开始", "enforcement": "需要叠加层时使用PTS-STARTPTS"},
        {"id": 5, "rule": "字幕时间统一使用输出时间线", "enforcement": "TTS边界转transcript_override"},
        {"id": 6, "rule": "不在词内切断旁白", "enforcement": "只切画面，不切连续旁白"},
        {"id": 7, "rule": "剪口保留30至200毫秒呼吸边缘", "enforcement": "复用cuts_from_silences"},
        {"id": 8, "rule": "保存可追溯的逐句时间戳", "enforcement": "voice-boundaries.jsonl与transcript.json"},
        {"id": 9, "rule": "转写和旁白边界按任务缓存", "enforcement": "任务目录持久化"},
        {"id": 10, "rule": "重型视觉任务可以独立并行", "enforcement": "当前本地素材模式无需外部子任务"},
        {"id": 11, "rule": "执行剪辑前必须人工确认策略", "enforcement": "awaiting_strategy门"},
        {"id": 12, "rule": "中间产物集中在edit目录", "enforcement": "素材段、草稿包和自检帧均在edit/"},
    ]


def public_capabilities() -> dict[str, Any]:
    capcut_url = os.getenv("MANGO_CAPCUT_MATE_URL", "").strip()
    doctor = collect_runtime_doctor(
        resolve_runtime_paths(), RUNTIME_SETTINGS
    )
    skill_installed = bool(
        JY_SKILL_ROOT and (JY_SKILL_ROOT / "SKILL.md").is_file()
    )
    return {
        "name": "IP内容生产智能体",
        "default_renderer": "HyperFrames",
        "hyperframes_active": doctor["hyperframes"]["status"] == "available",
        "hyperframes": doctor["hyperframes"],
        "workflow": ["选题/脚本", "旁白或本人原声", "授权画面", "HyperFrames剪辑", "封面V2", "发布包", "人工确认"],
        "safety": {
            "strategy_confirmation_required": True,
            "auto_publish": False,
            "real_platform_account_access": False,
            "historical_material_deletion": False,
            "self_evaluation_max_attempts": 3,
        },
        "jianying": {
            "skill_installed": skill_installed,
            "skill_root": str(JY_SKILL_ROOT) if skill_installed else None,
            "macos_mode": "isolated_draft_package",
            "automatic_export": False,
            "message": "macOS只生成隔离草稿副本，最终在剪映内手动复核与导出。",
        },
        "capcut_mate": {
            "configured": bool(capcut_url),
            "base_url": capcut_url or None,
            "network_calls_enabled": False,
            "message": "仅保留可选REST适配位，不调用云端渲染。",
        },
        "hard_rules": editing_hard_rules(),
        "upstreams": UPSTREAM_SOURCES,
    }


def voice_rate_percent(value: float) -> str:
    clamped = max(0.6, min(1.5, float(value)))
    percent = int(round((clamped - 1.0) * 100))
    return f"{percent:+d}%"


def split_script(text: str) -> list[str]:
    normalized = re.sub(r"[ \t]+", " ", text.strip())
    parts = [item.strip() for item in re.split(r"(?<=[。！？!?；;])|\n+", normalized)]
    return [item for item in parts if item]


def estimate_segments(text: str, *, chars_per_second: float = 4.2) -> list[dict[str, Any]]:
    cursor = 0.0
    segments: list[dict[str, Any]] = []
    for sentence in split_script(text):
        visible_chars = len(re.sub(r"\s+", "", sentence))
        duration = max(1.2, visible_chars / max(2.0, chars_per_second))
        segments.append(
            {"start": round(cursor, 3), "end": round(cursor + duration, 3), "text": sentence}
        )
        cursor += duration
    return segments


def metadata_to_segments(
    metadata_lines: list[str], *, audio_duration: float, fallback_text: str
) -> list[dict[str, Any]]:
    segments: list[dict[str, Any]] = []
    for line in metadata_lines:
        try:
            item = json.loads(line)
        except (TypeError, json.JSONDecodeError):
            continue
        if item.get("type") != "SentenceBoundary" or not str(item.get("text") or "").strip():
            continue
        start = max(0.0, float(item.get("offset") or 0) / 10_000_000)
        duration = max(0.12, float(item.get("duration") or 0) / 10_000_000)
        segments.append(
            {
                "start": round(start, 3),
                "end": round(min(audio_duration, start + duration), 3),
                "text": str(item["text"]).strip(),
            }
        )
    if not segments:
        estimated = estimate_segments(fallback_text)
        estimate_duration = max((item["end"] for item in estimated), default=1.0)
        scale = audio_duration / estimate_duration
        segments = [
            {
                "start": round(float(item["start"]) * scale, 3),
                "end": round(float(item["end"]) * scale, 3),
                "text": item["text"],
            }
            for item in estimated
        ]
    if segments:
        segments[0]["start"] = 0.0
        segments[-1]["end"] = round(audio_duration, 3)
    return segments


def _authorized_assets(asset_ids: list[str]) -> list[dict[str, Any]]:
    if asset_ids:
        assets = []
        for asset_id in asset_ids:
            item = get_asset(asset_id)
            if not item:
                raise ValueError(f"素材不存在：{asset_id}")
            assets.append(item)
    else:
        assets = [
            item
            for item in load_state().get("assets", [])
            if item.get("kind") == "video" and item.get("rights_confirmed")
        ][:8]
    if not assets:
        raise ValueError("请先在素材库上传至少一条已确认授权的视频")
    normalized: list[dict[str, Any]] = []
    for item in assets:
        if item.get("kind") != "video":
            raise ValueError(f"素材不是视频：{item.get('title') or item.get('asset_id')}")
        if not item.get("rights_confirmed"):
            raise ValueError(f"素材未确认授权：{item.get('title') or item.get('asset_id')}")
        path = Path(str(item.get("path") or ""))
        if not path.is_file():
            raise ValueError(f"素材文件不存在：{item.get('title') or item.get('asset_id')}")
        normalized.append(
            {
                "asset_id": item["asset_id"],
                "title": item.get("title") or item["asset_id"],
                "path": str(path),
                "source_url": item.get("source_url"),
                "source_type": item.get("source_type"),
                "rights_confirmed": True,
            }
        )
    return normalized


def _build_edl(segments: list[dict[str, Any]], assets: list[dict[str, Any]]) -> dict[str, Any]:
    ranges = []
    for index, segment in enumerate(segments):
        asset = assets[index % len(assets)]
        ranges.append(
            {
                "range_id": f"range-{index + 1:03d}",
                "start": segment["start"],
                "end": segment["end"],
                "quote": segment["text"],
                "asset_id": asset["asset_id"],
                "asset_title": asset["title"],
                "beat": "脚本顺序语义配画",
                "reason": "只使用已确认授权素材；画面相关性与证据表达进入人工复核。",
            }
        )
    return {
        "version": "1.0",
        "strategy": "text_first_narrated_montage",
        "ranges": ranges,
        "total_duration": round(max((item["end"] for item in segments), default=0.0), 3),
        "human_review_required": True,
    }


def _packed_transcript(segments: list[dict[str, Any]]) -> str:
    rows = ["# Packed transcript", "", "| 时间 | 旁白 |", "| --- | --- |"]
    rows.extend(
        f"| {float(item['start']):.3f}-{float(item['end']):.3f} | {str(item['text']).replace('|', '｜')} |"
        for item in segments
    )
    return "\n".join(rows) + "\n"


def _project_memory(plan: dict[str, Any], *, outcome: str = "等待策略确认") -> str:
    decisions = plan.get("strategy", {}).get("decisions", [])
    return "\n".join(
        [
            "# IP视频项目记忆",
            "",
            f"## Session 1 · {plan['created_at']}",
            "",
            f"- Strategy: {plan['strategy']['name']}",
            f"- Outcome: {outcome}",
            f"- Renderer: HyperFrames",
            f"- Voice: {plan['voice']['name']} @ {plan['voice']['rate']}",
            "- Decisions:",
            *[f"  - {item}" for item in decisions],
            "- Outstanding:",
            "  - 人工确认剪辑策略",
            "  - 人工复核素材授权、语义、成片与平台信息",
            "",
        ]
    )


def prepare_ip_video_plan(payload: dict[str, Any]) -> dict[str, Any]:
    title = str(payload.get("title") or "").strip()
    hook = str(payload.get("hook") or "").strip()
    script = str(payload.get("script") or "").strip()
    if not title or not hook or not script:
        raise ValueError("标题、前三秒钩子和完整口播稿不能为空")
    if len(script) > 5000:
        raise ValueError("单次口播稿不能超过5000字")
    content_line = str(payload.get("content_line") or "education")
    if content_line not in {"education", "business"}:
        raise ValueError("content_line 必须是 education 或 business")
    assets = _authorized_assets(list(payload.get("source_asset_ids") or []))
    estimated = estimate_segments(script)
    if not estimated:
        raise ValueError("口播稿没有可执行句子")
    job_dir = create_job_dir(f"ipagent-{uuid.uuid4().hex[:10]}")
    edit_dir = job_dir / "edit"
    edit_dir.mkdir(parents=True, exist_ok=True)
    plan = {
        "job_id": job_dir.name,
        "state": "awaiting_strategy",
        "created_at": now_iso(),
        "title": title,
        "hook": hook,
        "script": script,
        "content_line": content_line,
        "objective": str(payload.get("objective") or "认知"),
        "voice": {
            "provider": "edge-tts",
            "name": str(payload.get("voice_name") or "zh-CN-XiaoxiaoNeural"),
            "rate": max(0.6, min(1.5, float(payload.get("voice_rate") or 1.0))),
            "clone": False,
        },
        "strategy": {
            "name": "文本优先旁白混剪 + HyperFrames包装",
            "estimated_duration": round(estimated[-1]["end"], 2),
            "decisions": [
                "旁白保持连续，只按句义切换授权画面",
                "每2.4至3.4秒安排一次信息层变化",
                "字幕、封面V2和发布包复用现有HyperFrames流水线",
                "剪映仅生成隔离草稿副本，不自动导出或覆盖旧草稿",
                "成片停在人工确认，不自动发布",
            ],
        },
        "source_assets": assets,
        "estimated_transcript": estimated,
        "edl": _build_edl(estimated, assets),
        "hard_rules": editing_hard_rules(),
        "upstreams": UPSTREAM_SOURCES,
        "approvals": {"strategy": False},
    }
    _write_json(job_dir / PLAN_FILE, plan)
    _write_json(job_dir / "edl.json", plan["edl"])
    _write_json(job_dir / "source_manifest.json", {"assets": assets, "rights_gate": "passed"})
    (edit_dir / "takes_packed.md").write_text(_packed_transcript(estimated), encoding="utf-8")
    (job_dir / "project.md").write_text(_project_memory(plan), encoding="utf-8")
    _write_status(job_dir, "awaiting_strategy", 10, "剪辑策略已生成，等待人工确认后执行")
    return plan


def _job_dir(job_id: str) -> Path:
    if not JOB_ID_PATTERN.fullmatch(job_id):
        raise ValueError("无效的IP视频任务ID")
    job_dir = JOBS_DIR / job_id
    if not job_dir.is_dir():
        raise FileNotFoundError("IP视频任务不存在")
    return job_dir


def load_ip_video_plan(job_id: str) -> dict[str, Any]:
    job_dir = _job_dir(job_id)
    path = job_dir / PLAN_FILE
    if not path.is_file():
        raise FileNotFoundError("IP视频策略不存在")
    return json.loads(path.read_text(encoding="utf-8"))


def approve_ip_video_plan(job_id: str) -> dict[str, Any]:
    with JOB_LOCK:
        if job_id in ACTIVE_JOBS:
            raise ValueError("该任务已经在执行")
        plan = load_ip_video_plan(job_id)
        if plan.get("state") not in {"awaiting_strategy", "failed"}:
            raise ValueError("当前任务不在等待策略确认状态")
        plan["state"] = "queued"
        plan["approvals"] = {"strategy": True, "approved_at": now_iso()}
        _write_json(_job_dir(job_id) / PLAN_FILE, plan)
        _write_status(_job_dir(job_id), "queued", 12, "策略已确认，旁白混剪任务已进入队列")
        ACTIVE_JOBS.add(job_id)
        return plan


def _synthesize_voice(plan: dict[str, Any], edit_dir: Path) -> tuple[Path, list[dict[str, Any]]]:
    import edge_tts

    audio_path = edit_dir / "narration.mp3"
    metadata_path = edit_dir / "voice-boundaries.jsonl"
    communicator = edge_tts.Communicate(
        plan["script"],
        voice=plan["voice"]["name"],
        rate=voice_rate_percent(float(plan["voice"]["rate"])),
        boundary="SentenceBoundary",
    )
    communicator.save_sync(str(audio_path), str(metadata_path))
    duration = media_duration(probe_media(audio_path))
    lines = metadata_path.read_text(encoding="utf-8").splitlines() if metadata_path.exists() else []
    segments = metadata_to_segments(lines, audio_duration=duration, fallback_text=plan["script"])
    _write_json(edit_dir / "narration_transcript.json", {"segments": segments})
    (edit_dir / "takes_packed.md").write_text(_packed_transcript(segments), encoding="utf-8")
    return audio_path, segments


def _active_text(segments: list[dict[str, Any]], midpoint: float) -> str:
    active = next(
        (item for item in segments if float(item["start"]) <= midpoint < float(item["end"])),
        None,
    )
    if active:
        return str(active["text"])
    return str(segments[-1]["text"]) if segments else ""


def _build_narrated_source(
    *,
    audio_path: Path,
    segments: list[dict[str, Any]],
    assets: list[dict[str, Any]],
    job_dir: Path,
) -> tuple[Path, list[dict[str, Any]]]:
    edit_dir = job_dir / "edit"
    segment_dir = edit_dir / "segments"
    segment_dir.mkdir(parents=True, exist_ok=True)
    duration = media_duration(probe_media(audio_path))
    chunk_seconds = 3.0
    chunk_count = max(1, int(math.ceil(duration / chunk_seconds)))
    chunk_files: list[Path] = []
    schedule: list[dict[str, Any]] = []
    for index in range(chunk_count):
        start = index * chunk_seconds
        end = min(duration, start + chunk_seconds)
        chunk_duration = max(0.12, end - start)
        asset = assets[index % len(assets)]
        asset_path = Path(asset["path"])
        asset_duration = media_duration(probe_media(asset_path))
        max_offset = max(0.0, asset_duration - chunk_duration - 0.05)
        source_offset = min(max_offset, (index * 1.7) % max(0.1, max_offset)) if max_offset else 0.0
        output = segment_dir / f"segment-{index + 1:03d}.mp4"
        fade_out = max(0.0, chunk_duration - 0.12)
        run(
            [
                FFMPEG,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-stream_loop",
                "-1",
                "-ss",
                f"{source_offset:.3f}",
                "-i",
                str(asset_path),
                "-t",
                f"{chunk_duration:.3f}",
                "-vf",
                "scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280,"
                f"fps=30,eq=contrast=1.03:saturation=1.04,fade=t=in:st=0:d=0.12,"
                f"fade=t=out:st={fade_out:.3f}:d=0.12,format=yuv420p",
                "-an",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "20",
                str(output),
            ]
        )
        chunk_files.append(output)
        schedule.append(
            {
                "segment": index + 1,
                "start": round(start, 3),
                "end": round(end, 3),
                "source_start": round(source_offset, 3),
                "asset_id": asset["asset_id"],
                "asset_title": asset["title"],
                "spoken_text": _active_text(segments, (start + end) / 2),
                "file": str(output),
            }
        )
    concat_file = edit_dir / "segments.txt"
    concat_file.write_text(
        "\n".join(f"file '{path.as_posix()}'" for path in chunk_files) + "\n",
        encoding="utf-8",
    )
    montage = edit_dir / "visual-montage.mp4"
    run(
        [
            FFMPEG,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_file),
            "-c",
            "copy",
            str(montage),
        ]
    )
    source = job_dir / "narrated-source.mp4"
    fade_out = max(0.0, duration - 0.03)
    run(
        [
            FFMPEG,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(montage),
            "-i",
            str(audio_path),
            "-filter_complex",
            f"[1:a]afade=t=in:st=0:d=0.03,afade=t=out:st={fade_out:.3f}:d=0.03[a]",
            "-map",
            "0:v:0",
            "-map",
            "[a]",
            "-t",
            f"{duration:.3f}",
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-movflags",
            "+faststart",
            str(source),
        ]
    )
    return source, schedule


def _package_context(plan: dict[str, Any]) -> dict[str, Any]:
    line = load_brand_profile()[plan["content_line"]]
    package = {
        "content_line": plan["content_line"],
        "title": plan["title"],
        "hook": plan["hook"],
        "shootable_script": plan["script"],
        "publish_description": f"{plan['title']}。{line['cta']}",
        "cta": line["cta"],
        "tags": list(line["tags"]),
        "keywords": list(line["tags"]),
        "related_terms": list(line["tags"]),
    }
    package["hotspot_associations"] = build_hotspot_associations(package)
    package["platform_packages"] = build_platform_packages(package)
    return package


def _write_srt(path: Path, segments: list[dict[str, Any]]) -> None:
    def timestamp(value: float) -> str:
        milliseconds = int(round(max(0.0, value) * 1000))
        hours, remainder = divmod(milliseconds, 3_600_000)
        minutes, remainder = divmod(remainder, 60_000)
        seconds, millis = divmod(remainder, 1000)
        return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"

    rows = []
    clean_segments: list[dict[str, Any]] = []
    for index, item in enumerate(segments):
        start = float(item["start"])
        end = float(item["end"])
        if index + 1 < len(segments):
            end = min(end, float(segments[index + 1]["start"]))
        if end - start < 0.05:
            continue
        clean_segments.append({**item, "start": start, "end": end})
    for index, item in enumerate(clean_segments, start=1):
        rows.extend(
            [
                str(index),
                f"{timestamp(float(item['start']))} --> {timestamp(float(item['end']))}",
                str(item["text"]),
                "",
            ]
        )
    path.write_text("\n".join(rows), encoding="utf-8")


def _create_jianying_package(job_dir: Path, final_video: Path, segments: list[dict[str, Any]]) -> dict[str, Any]:
    manifest = {
        "state": "not_available",
        "automatic_export": False,
        "historical_drafts_modified": False,
        "message": "剪映Skill未安装，HyperFrames成片不受影响。",
    }
    if (
        JY_SKILL_ROOT is None
        or not (JY_SKILL_ROOT / "SKILL.md").is_file()
        or not JY_EXPORT_SCRIPT.is_file()
    ):
        _write_json(job_dir / "jianying_export.json", manifest)
        return manifest
    srt_path = job_dir / "edit" / "captions.srt"
    _write_srt(srt_path, segments)
    drafts_root = job_dir / "edit" / "jianying-drafts"
    base_name = f"mango-ai-{job_dir.name}"
    draft_name = base_name
    suffix = 2
    while (drafts_root / draft_name).exists():
        draft_name = f"{base_name}-{suffix}"
        suffix += 1
    command = [
        sys.executable,
        str(JY_EXPORT_SCRIPT),
        "--skill-root",
        str(JY_SKILL_ROOT),
        "--drafts-root",
        str(drafts_root),
        "--name",
        draft_name,
        "--video",
        str(final_video),
        "--srt",
        str(srt_path),
    ]
    result = subprocess.run(command, text=True, capture_output=True, timeout=120, check=False)
    if result.returncode == 0:
        try:
            detail = json.loads(result.stdout.strip().splitlines()[-1])
        except (IndexError, json.JSONDecodeError):
            detail = {"drafts_root": str(drafts_root)}
        manifest.update(
            {
                "state": "draft_package_created",
                "message": "已生成隔离剪映草稿副本；macOS需在剪映中人工复核并导出。",
                "draft": detail,
                "srt": str(srt_path),
            }
        )
    else:
        manifest.update(
            {
                "state": "failed",
                "message": "剪映草稿副本生成失败，HyperFrames成片仍可正常审核。",
                "error": (result.stderr or result.stdout)[-1600:],
            }
        )
    _write_json(job_dir / "jianying_export.json", manifest)
    return manifest


def _frame_visible(path: Path) -> bool:
    with Image.open(path).convert("RGB") as image:
        stats = ImageStat.Stat(image.resize((160, 284)))
        mean = sum(stats.mean) / 3
        variance = sum(stats.var) / 3
    return mean > 4.0 and variance > 3.0


def _self_evaluate(job_dir: Path, *, max_attempts: int = 3) -> dict[str, Any]:
    final = job_dir / "final.mp4"
    reports: list[dict[str, Any]] = []
    for attempt in range(1, max_attempts + 1):
        probe = probe_media(final)
        duration = media_duration(probe)
        video_stream = next((s for s in probe.get("streams", []) if s.get("codec_type") == "video"), {})
        audio_stream = next((s for s in probe.get("streams", []) if s.get("codec_type") == "audio"), {})
        frame_dir = job_dir / "edit" / "self-eval" / f"attempt-{attempt}"
        frame_dir.mkdir(parents=True, exist_ok=True)
        frames = []
        for label, position in (("first", 0.1), ("middle", duration / 2), ("last", max(0.1, duration - 0.2))):
            frame_path = frame_dir / f"{label}.jpg"
            run(
                [
                    FFMPEG,
                    "-y",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-ss",
                    f"{position:.3f}",
                    "-i",
                    str(final),
                    "-frames:v",
                    "1",
                    str(frame_path),
                ]
            )
            frames.append({"label": label, "path": str(frame_path), "visible": _frame_visible(frame_path)})
        width = int(video_stream.get("width") or 0)
        height = int(video_stream.get("height") or 0)
        silences = remaining_long_silences(final)
        disruptive_silences = [
            [start, end]
            for start, end in silences
            if (end - start >= 0.6)
            or (start > 0.3 and end < duration - 0.3 and end - start >= 0.35)
        ]
        checks = {
            "h264_video": video_stream.get("codec_name") == "h264",
            "aac_audio": audio_stream.get("codec_name") == "aac",
            "vertical_9_16": bool(width and height and abs(width / height - 9 / 16) < 0.02),
            "duration_positive": duration > 0.5,
            "representative_frames_visible": all(item["visible"] for item in frames),
            "no_disruptive_silence": len(disruptive_silences) == 0,
            "strategy_approved": json.loads((job_dir / PLAN_FILE).read_text(encoding="utf-8"))["approvals"]["strategy"],
            "subtitles_rendered_last": (job_dir / "captions.ass").is_file(),
            "manual_review_required": True,
        }
        passed = all(checks.values())
        reports.append(
            {
                "attempt": attempt,
                "passed": passed,
                "duration": round(duration, 3),
                "video": {"codec": video_stream.get("codec_name"), "width": width, "height": height},
                "audio": {"codec": audio_stream.get("codec_name")},
                "frames": frames,
                "detected_silences": silences,
                "disruptive_silences": disruptive_silences,
                "checks": checks,
            }
        )
        if passed:
            break
        if attempt < max_attempts:
            preserved = job_dir / f"final-attempt-{attempt}.mp4"
            shutil.copy2(final, preserved)
            repaired = job_dir / "edit" / f"final-repair-{attempt}.mp4"
            run(
                [
                    FFMPEG,
                    "-y",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-i",
                    str(final),
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-crf",
                    "18",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "192k",
                    "-movflags",
                    "+faststart",
                    str(repaired),
                ]
            )
            shutil.copy2(repaired, final)
    report = {
        "max_attempts": max_attempts,
        "attempts_used": len(reports),
        "passed": bool(reports and reports[-1]["passed"]),
        "attempts": reports,
        "human_review_required": True,
        "hard_rules": editing_hard_rules(),
    }
    _write_json(job_dir / "self_eval.json", report)
    return report


def run_ip_video_job(job_id: str) -> None:
    job_dir = _job_dir(job_id)
    edit_dir = job_dir / "edit"
    try:
        plan = load_ip_video_plan(job_id)
        if not plan.get("approvals", {}).get("strategy"):
            raise RuntimeError("剪辑策略尚未人工确认")
        plan["state"] = "running"
        _write_json(job_dir / PLAN_FILE, plan)
        _write_status(job_dir, "narration", 18, "正在生成标准中文旁白与逐句时间戳")
        audio_path, segments = _synthesize_voice(plan, edit_dir)
        _write_status(job_dir, "material_match", 30, "正在按脚本顺序匹配授权画面")
        source, schedule = _build_narrated_source(
            audio_path=audio_path,
            segments=segments,
            assets=list(plan["source_assets"]),
            job_dir=job_dir,
        )
        actual_edl = _build_edl(segments, list(plan["source_assets"]))
        actual_edl["visual_schedule"] = schedule
        _write_json(job_dir / "edl.json", actual_edl)
        _write_json(
            job_dir / "source_manifest.json",
            {"assets": plan["source_assets"], "rights_gate": "passed", "visual_schedule": schedule},
        )
        package = _package_context(plan)
        production_plan = build_production_plan(
            segments=segments,
            package=package,
            duration=media_duration(probe_media(audio_path)),
            visual_cards=[],
            rules=[{"category": "video-use", "rule": item["rule"], "active": True} for item in editing_hard_rules()],
            batch_seconds=30,
        )
        spec = JobSpec(
            title=plan["title"],
            hook=plan["hook"],
            content_line=plan["content_line"],
            objective=plan["objective"],
            transcript_override=segments,
            source_name="IP智能体授权旁白混剪",
            script_id=f"ipagent-{job_id}",
            script_body=plan["script"],
            platform_packages=package["platform_packages"],
            production_plan=production_plan,
            visual_beats=list(production_plan["visual_beat_plan"]["beats"]),
            visual_beat_context=package,
        )
        _write_status(job_dir, "a2_2", 45, "正在执行HyperFrames字幕、语义包装、封面V2与发布包")
        result = process_video(source, spec, job_dir, model="tiny")
        _write_status(job_dir, "self_eval", 98, "正在检查首帧、中帧、尾帧、音画与长静音")
        self_eval = _self_evaluate(job_dir, max_attempts=3)
        timeline = json.loads((job_dir / "timeline.json").read_text(encoding="utf-8"))
        jianying = _create_jianying_package(
            job_dir,
            Path(result["final_video"]),
            list(timeline.get("segments") or segments),
        )
        result["self_eval"] = str(job_dir / "self_eval.json")
        result["jianying_export"] = jianying
        _write_json(job_dir / "result.json", result)
        plan["state"] = "succeeded" if self_eval["passed"] else "needs_review"
        plan["completed_at"] = now_iso()
        plan["actual_duration"] = result.get("duration")
        _write_json(job_dir / PLAN_FILE, plan)
        (job_dir / "project.md").write_text(
            _project_memory(
                plan,
                outcome=(
                    f"HyperFrames成片完成；自检{self_eval['attempts_used']}轮通过；等待人工确认"
                    if self_eval["passed"]
                    else f"HyperFrames成片完成；自检{self_eval['attempts_used']}轮后仍需人工处理"
                ),
            ),
            encoding="utf-8",
        )
        _write_status(
            job_dir,
            "complete",
            100,
            "旁白混剪、HyperFrames、封面和发布包已完成，等待人工确认"
            if self_eval["passed"]
            else "成片已生成，但自检未全部通过，请人工复核",
        )
    except Exception as error:
        try:
            plan = load_ip_video_plan(job_id)
            plan["state"] = "failed"
            plan["error"] = str(error)[-2000:]
            _write_json(job_dir / PLAN_FILE, plan)
            _write_status(job_dir, "failed", 100, f"旁白混剪失败：{error}")
        except Exception:
            pass
    finally:
        with JOB_LOCK:
            ACTIVE_JOBS.discard(job_id)
