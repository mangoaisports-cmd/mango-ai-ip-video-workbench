from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO, Callable
from urllib.parse import urlparse

from .runtime_paths import resolve_runtime_paths


RUNTIME_PATHS = resolve_runtime_paths()
ROOT = RUNTIME_PATHS.source_root
DATA_DIR = RUNTIME_PATHS.data_root
FOUNDATION_DIR = RUNTIME_PATHS.foundation_root
ASSETS_DIR = RUNTIME_PATHS.assets_root
STATE_PATH = RUNTIME_PATHS.workspace_state_path
STATE_LOCK = threading.Lock()

SUPPORTED_VIDEO_SUFFIXES = {".mp4", ".mov", ".m4v", ".webm"}
SUPPORTED_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}
SUPPORTED_AUDIO_SUFFIXES = {".mp3", ".wav", ".m4a", ".aac", ".flac"}
SUPPORTED_LINK_HOSTS = {
    "douyin.com",
    "iesdouyin.com",
    "tiktok.com",
}
MAX_ASSET_BYTES = 600 * 1024 * 1024

def _configured_path(name: str) -> Path | None:
    value = os.getenv(name, "").strip()
    return Path(value).expanduser().resolve() if value else None


DOUYIN_DOWNLOADER_ROOT = _configured_path("MANGO_DOUYIN_DOWNLOADER_ROOT")
DOUYIN_DOWNLOADER_PYTHON = (
    DOUYIN_DOWNLOADER_ROOT / ".venv/bin/python"
    if DOUYIN_DOWNLOADER_ROOT is not None
    else None
)
DOUYIN_COOKIE_STATE = _configured_path("MANGO_DOUYIN_COOKIE_STATE")
DOUYIN_VIDEO_QUALITIES = {"highest", "1080p", "720p", "540p", "480p", "360p", "lowest"}


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def empty_state() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "account": {
            "account_name": "本地创作者",
            "positioning": "待确认内容定位",
            "audience": "待确认受众",
            "proof": "需由本人补充并确认的真实依据",
            "content_pillars": "待确认内容线",
            "cta": "",
        },
        "benchmarks": [],
        "analysis": None,
        "scripts": [],
        "assets": [],
        "updated_at": now_iso(),
    }


def load_state() -> dict[str, Any]:
    FOUNDATION_DIR.mkdir(parents=True, exist_ok=True)
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    if not STATE_PATH.exists():
        state = empty_state()
        save_state(state)
        return state
    try:
        state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        state = empty_state()
    defaults = empty_state()
    for key, value in defaults.items():
        state.setdefault(key, value)
    return state


def save_state(state: dict[str, Any]) -> None:
    FOUNDATION_DIR.mkdir(parents=True, exist_ok=True)
    state["updated_at"] = now_iso()
    temp_path = STATE_PATH.with_suffix(".tmp")
    temp_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    temp_path.replace(STATE_PATH)


def update_state(mutator: Any) -> dict[str, Any]:
    with STATE_LOCK:
        state = load_state()
        mutator(state)
        save_state(state)
        return state


def extract_supported_url(text: str) -> str:
    match = re.search(r"https?://[^\s<>。，！？]+", text.strip())
    if not match:
        raise ValueError("没有识别到可用链接")
    url = match.group(0).rstrip(".,;:!?、")
    host = (urlparse(url).hostname or "").lower()
    if not any(host == allowed or host.endswith(f".{allowed}") for allowed in SUPPORTED_LINK_HOSTS):
        raise ValueError("基础层当前仅支持抖音与 TikTok 链接")
    return url


def kind_from_suffix(suffix: str) -> str:
    suffix = suffix.lower()
    if suffix in SUPPORTED_VIDEO_SUFFIXES:
        return "video"
    if suffix in SUPPORTED_IMAGE_SUFFIXES:
        return "image"
    if suffix in SUPPORTED_AUDIO_SUFFIXES:
        return "audio"
    raise ValueError("仅支持常用视频、图片和音频文件")


def persist_stream(stream: BinaryIO, suffix: str, *, max_bytes: int = MAX_ASSET_BYTES) -> tuple[str, Path, int]:
    kind_from_suffix(suffix)
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    asset_id = uuid.uuid4().hex[:12]
    destination = ASSETS_DIR / f"{asset_id}{suffix.lower()}"
    size = 0
    try:
        with destination.open("wb") as output:
            while True:
                chunk = stream.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > max_bytes:
                    raise ValueError("单个素材不能超过600MB")
                output.write(chunk)
    except Exception:
        destination.unlink(missing_ok=True)
        raise
    return asset_id, destination, size


def register_asset(record: dict[str, Any]) -> dict[str, Any]:
    normalized = {
        "asset_id": record["asset_id"],
        "title": record.get("title") or record["asset_id"],
        "kind": record["kind"],
        "path": str(record["path"]),
        "source_type": record.get("source_type", "upload"),
        "provider": record.get("provider"),
        "source_url": record.get("source_url"),
        "creator": record.get("creator"),
        "duration": record.get("duration"),
        "tags": record.get("tags", []),
        "rights_confirmed": bool(record.get("rights_confirmed")),
        "analysis_only": not bool(record.get("rights_confirmed")),
        "size": record.get("size"),
        "created_at": record.get("created_at", now_iso()),
    }

    def mutate(state: dict[str, Any]) -> None:
        state["assets"] = [item for item in state["assets"] if item.get("asset_id") != normalized["asset_id"]]
        state["assets"].insert(0, normalized)

    update_state(mutate)
    return normalized


def get_asset(asset_id: str) -> dict[str, Any] | None:
    return next((item for item in load_state()["assets"] if item.get("asset_id") == asset_id), None)


def _read_download_progress(staging: Path) -> dict[str, Any]:
    progress_path = staging / "download_progress.json"
    if progress_path.exists():
        try:
            payload = json.loads(progress_path.read_text(encoding="utf-8"))
            if isinstance(payload, dict):
                return payload
        except (json.JSONDecodeError, OSError):
            pass
    partials = list((staging / "downloaded").rglob("*.tmp"))
    downloaded = sum(path.stat().st_size for path in partials if path.is_file())
    return {
        "downloaded_bytes": downloaded,
        "total_bytes": None,
        "percent": None,
        "completed": False,
    }


def _prepare_download_profile(staging: Path, url: str, video_quality: str) -> bool:
    """Clear partial data only when it cannot be resumed with the requested profile."""
    if video_quality not in DOUYIN_VIDEO_QUALITIES:
        raise ValueError("不支持的抖音视频清晰度")

    output_dir = staging / "downloaded"
    config_path = staging / "config.json"
    profile_path = staging / "download_profile.json"
    progress_path = staging / "download_progress.json"
    previous: dict[str, Any] = {}
    source_path = profile_path if profile_path.exists() else config_path
    if source_path.exists():
        try:
            loaded = json.loads(source_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                previous = loaded
        except (json.JSONDecodeError, OSError):
            previous = {}

    previous_quality = previous.get("video_quality", "highest") if previous else None
    previous_url = previous.get("url")
    incompatible = bool(
        output_dir.exists()
        and previous
        and (
            previous_quality != video_quality
            or (previous_url and previous_url != url)
        )
    )
    if incompatible:
        shutil.rmtree(output_dir, ignore_errors=True)
        progress_path.unlink(missing_ok=True)

    profile_path.write_text(
        json.dumps(
            {"url": url, "video_quality": video_quality, "updated_at": now_iso()},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return incompatible


def _import_douyin(
    url: str,
    asset_id: str,
    *,
    staging: Path | None = None,
    timeout: int = 3600,
    video_quality: str = "540p",
    temporary: bool = False,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[Path, dict[str, Any]]:
    if DOUYIN_DOWNLOADER_ROOT is None or DOUYIN_DOWNLOADER_PYTHON is None:
        raise RuntimeError("抖音链接适配器尚未配置，请设置本地下载器路径后再导入")
    if DOUYIN_COOKIE_STATE is None:
        raise RuntimeError("抖音链接适配器尚未配置登录态路径")
    runner = DOUYIN_DOWNLOADER_ROOT / "run.py"
    if not DOUYIN_DOWNLOADER_PYTHON.is_file() or not runner.is_file():
        raise RuntimeError("抖音链接适配器未安装，请部署 jiji262/douyin-downloader")
    if not DOUYIN_COOKIE_STATE.is_file():
        raise RuntimeError("未找到抖音登录态，请先在发布页完成扫码登录")

    staging = staging or (ASSETS_DIR / ".imports" / asset_id)
    output_dir = staging / "downloaded"
    config_path = staging / "config.json"
    log_path = staging / "downloader.log"
    progress_path = staging / "download_progress.json"
    staging.mkdir(parents=True, exist_ok=True)
    profile_reset = _prepare_download_profile(staging, url, video_quality)
    completed = False
    try:
        cookie_state = json.loads(DOUYIN_COOKIE_STATE.read_text(encoding="utf-8"))
        cookies = {
            item["name"]: item["value"]
            for item in cookie_state.get("cookies", [])
            if item.get("name") and item.get("value")
        }
        config = {
            "path": str(output_dir),
            "link": [],
            "music": False,
            "cover": False,
            "avatar": False,
            "json": True,
            "folderstyle": False,
            "group_by_mode": False,
            "database": False,
            "thread": 2,
            "retry_times": 2,
            "video_quality": video_quality,
            "progress": {"quiet_logs": True},
            "cookies": cookies,
            "browser_fallback": {"enabled": False},
            "transcript": {"enabled": False},
        }
        config_path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
        command = [
            str(DOUYIN_DOWNLOADER_PYTHON),
            str(runner),
            "-c",
            str(config_path),
            "-p",
            str(output_dir),
            "-u",
            url,
            "--show-warnings",
        ]
        environment = os.environ.copy()
        environment["MANGO_DOWNLOAD_PROGRESS_FILE"] = str(progress_path)
        started_at = time.monotonic()
        with log_path.open("a", encoding="utf-8") as log:
            if profile_reset:
                log.write(
                    f"\n[{now_iso()}] download profile changed; cleared incompatible partial data\n"
                )
            log.write(f"\n[{now_iso()}] start or resume {url}\n")
            log.flush()
            process = subprocess.Popen(
                command,
                cwd=DOUYIN_DOWNLOADER_ROOT,
                text=True,
                stdout=log,
                stderr=subprocess.STDOUT,
                env=environment,
            )
            while process.poll() is None:
                progress = _read_download_progress(staging)
                if progress_callback:
                    progress_callback(progress)
                if time.monotonic() - started_at > timeout:
                    process.terminate()
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)
                    raise RuntimeError(
                        "下载超过后台任务最长等待时间，已保留当前进度，可稍后继续"
                    )
                time.sleep(1)
            returncode = process.returncode
        if progress_callback:
            progress_callback(_read_download_progress(staging))
        videos = sorted(output_dir.rglob("*.mp4"), key=lambda item: item.stat().st_mtime)
        if returncode != 0 or not videos:
            log_tail = log_path.read_text(encoding="utf-8", errors="replace")[-1800:].strip()
            raise RuntimeError(
                "下载中断，已保留已下载进度；可点击继续下载"
                + (f"。下载器回执：{log_tail}" if log_tail else "")
            )
        source_video = videos[-1]
        destination = (
            staging.parent / "benchmark-analysis-cache.mp4"
            if temporary
            else ASSETS_DIR / f"{asset_id}.mp4"
        )
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.unlink(missing_ok=True)
        shutil.move(str(source_video), destination)
        metadata_files = sorted(output_dir.rglob("*_data.json"), key=lambda item: item.stat().st_mtime)
        metadata: dict[str, Any] = {}
        if metadata_files:
            try:
                metadata = json.loads(metadata_files[-1].read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                metadata = {}
        completed = True
        return destination, metadata
    finally:
        if completed:
            shutil.rmtree(staging, ignore_errors=True)


def _import_with_ytdlp(
    url: str,
    asset_id: str,
    *,
    staging: Path | None = None,
    temporary: bool = False,
) -> tuple[Path, dict[str, Any]]:
    try:
        import yt_dlp
    except ImportError as error:  # pragma: no cover - exercised through API deployment check
        raise RuntimeError("链接导入组件未安装，请安装 requirements.txt") from error

    output_root = staging.parent if temporary and staging else ASSETS_DIR
    output_root.mkdir(parents=True, exist_ok=True)
    template = str(output_root / ("benchmark-analysis-cache.%(ext)s" if temporary else f"{asset_id}.%(ext)s"))
    options = {
        "outtmpl": template,
        "format": "bv*+ba/b",
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "restrictfilenames": True,
        "max_filesize": MAX_ASSET_BYTES,
        "socket_timeout": 30,
    }
    try:
        with yt_dlp.YoutubeDL(options) as downloader:
            info = downloader.extract_info(url, download=True)
            prepared = Path(downloader.prepare_filename(info))
    except Exception as error:
        for partial in output_root.glob("benchmark-analysis-cache.*" if temporary else f"{asset_id}.*"):
            partial.unlink(missing_ok=True)
        raise RuntimeError(f"链接导入失败：{error}") from error

    candidates = [
        path
        for path in output_root.glob("benchmark-analysis-cache.*" if temporary else f"{asset_id}.*")
        if path.suffix not in {".part", ".ytdl", ".json"}
    ]
    path = prepared if prepared.exists() else (max(candidates, key=lambda item: item.stat().st_mtime) if candidates else prepared)
    if not path.exists():
        raise RuntimeError("已解析链接，但未找到下载后的视频文件")
    return path, info


def import_link(
    text: str,
    *,
    rights_confirmed: bool = False,
    asset_id: str | None = None,
    staging: Path | None = None,
    timeout: int = 3600,
    video_quality: str = "540p",
    temporary: bool = False,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    url = extract_supported_url(text)
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    asset_id = asset_id or uuid.uuid4().hex[:12]
    host = (urlparse(url).hostname or "").lower()
    if (
        host == "douyin.com"
        or host.endswith(".douyin.com")
        or host == "iesdouyin.com"
        or host.endswith(".iesdouyin.com")
    ):
        path, info = _import_douyin(
            url,
            asset_id,
            staging=staging,
            timeout=timeout,
            video_quality=video_quality,
            temporary=temporary,
            progress_callback=progress_callback,
        )
        author = info.get("author") if isinstance(info.get("author"), dict) else {}
        title = info.get("desc") or info.get("title") or f"链接素材 {asset_id}"
        creator = author.get("nickname") or info.get("uploader")
        raw_duration = info.get("duration")
        duration = raw_duration / 1000 if isinstance(raw_duration, (int, float)) and raw_duration > 10000 else raw_duration
        provider = "jiji262/douyin-downloader"
    else:
        path, info = _import_with_ytdlp(
            url, asset_id, staging=staging, temporary=temporary
        )
        title = info.get("title") or f"链接素材 {asset_id}"
        creator = info.get("uploader") or info.get("creator")
        duration = info.get("duration")
        provider = "yt-dlp"
    kind = kind_from_suffix(path.suffix)
    raw_record = {
        "asset_id": asset_id,
        "title": title,
        "kind": kind,
        "path": str(path),
        "source_type": "temporary_link_analysis" if temporary else "link",
        "provider": provider,
        "source_url": url,
        "creator": creator,
        "duration": duration,
        "tags": ["对标分析", "临时缓存"] if temporary else ["链接导入", "对标素材"],
        "rights_confirmed": rights_confirmed,
        "analysis_only": not rights_confirmed,
        "temporary": temporary,
        "size": path.stat().st_size,
        "created_at": now_iso(),
    }
    record = raw_record if temporary else register_asset(raw_record)
    record["message"] = (
        "已提取临时分析缓存，不进入素材库"
        if temporary
        else "已导入且可用于剪辑"
        if rights_confirmed
        else "已导入，仅用于对标分析"
    )
    return record


def _present(value: str, minimum: int = 2) -> bool:
    return len(value.strip()) >= minimum


def analyze_account(payload: dict[str, Any], *, persist: bool = True) -> dict[str, Any]:
    account = {
        "account_name": str(payload.get("account_name", "")).strip(),
        "positioning": str(payload.get("positioning", "")).strip(),
        "audience": str(payload.get("audience", "")).strip(),
        "proof": str(payload.get("proof", "")).strip(),
        "content_pillars": str(payload.get("content_pillars", "")).strip(),
        "cta": str(payload.get("cta", "")).strip(),
    }
    benchmark = {
        "benchmark_id": uuid.uuid4().hex[:10],
        "title": str(payload.get("benchmark_title", "")).strip(),
        "hook": str(payload.get("benchmark_hook", "")).strip(),
        "url": str(payload.get("benchmark_url", "")).strip(),
        "notes": str(payload.get("benchmark_notes", "")).strip(),
        "created_at": now_iso(),
    }
    dimensions = {
        "定位清晰": 20 if all(_present(account[key]) for key in ("positioning", "audience")) else 8,
        "真实凭证": 20 if _present(account["proof"], 6) else 5,
        "内容支柱": 20 if _present(account["content_pillars"], 6) else 7,
        "转化承接": 20 if _present(account["cta"], 6) else 6,
        "对标输入": 20 if _present(benchmark["hook"], 6) and (_present(benchmark["title"]) or _present(benchmark["notes"], 6)) else 6,
    }
    gaps: list[str] = []
    if dimensions["真实凭证"] < 20:
        gaps.append("补一条可核验的真实经历、过程或交付物，不用空泛身份背书。")
    if dimensions["内容支柱"] < 20:
        gaps.append("把长期内容收敛到 3 个可连续更新的支柱。")
    if dimensions["对标输入"] < 20:
        gaps.append("补齐对标视频的标题、前3秒和爆点结构，只提炼模式，不复制原稿。")
    reusable = [
        f"人群入口：先点名「{account['audience'] or '目标人群'}」",
        f"可信凭证：用「{account['proof'] or '待补真实凭证'}」支撑判断",
        f"转化动作：统一承接为「{account['cta'] or '待设置CTA'}」",
    ]
    if benchmark["hook"]:
        reusable.insert(1, f"对标钩子模式：从「{benchmark['hook']}」提炼冲突与信息差，重写为自有观点。")
    analysis = {
        "score": sum(dimensions.values()),
        "dimensions": dimensions,
        "positioning_sentence": f"{account['account_name'] or '这个账号'}，为{account['audience'] or '目标用户'}提供{account['positioning'] or '真实可验证的解决方案'}。",
        "reusable_patterns": reusable,
        "gaps": gaps or ["基础信息齐全，下一步用 3 条不同钩子做小样本测试。"],
        "recommended_mix": "为每条已确认内容线分别运行小样本测试，不混用受众、事实依据或 CTA。",
        "created_at": now_iso(),
    }

    def mutate(state: dict[str, Any]) -> None:
        state["account"] = account
        if any(benchmark[key] for key in ("title", "hook", "url", "notes")):
            state["benchmarks"].insert(0, benchmark)
            state["benchmarks"] = state["benchmarks"][:30]
        state["analysis"] = analysis

    if persist:
        update_state(mutate)
    return {"account": account, "benchmark": benchmark, "analysis": analysis}


def _clean_sentence(value: str, fallback: str) -> str:
    cleaned = re.sub(r"[\r\n]+", " ", value).strip("。，, ")
    return cleaned or fallback


def generate_scripts(
    payload: dict[str, Any], profile: dict[str, Any], *, persist: bool = True
) -> list[dict[str, Any]]:
    content_line = str(payload.get("content_line", "education"))
    if content_line not in {"education", "business"}:
        raise ValueError("内容线必须是 education 或 business")
    line = profile[content_line]
    topic = _clean_sentence(str(payload.get("topic", "")), "AI如何进入真实学习与工作")
    audience = _clean_sentence(str(payload.get("audience", "")), line["audience"])
    pain = _clean_sentence(str(payload.get("pain", "")), "面对AI只有焦虑，不知道第一步怎么做")
    result = _clean_sentence(str(payload.get("result", "")), "得到一个可验证的第一步")
    evidence_raw = str(payload.get("evidence", "")).strip()
    evidence = _clean_sentence(evidence_raw, "待补充真实经历或交付物")
    cta = _clean_sentence(str(payload.get("cta", "")), line["cta"])
    objective = _clean_sentence(str(payload.get("objective", "")), "认知")
    try:
        duration = max(30, min(180, int(payload.get("duration", 60))))
    except (TypeError, ValueError):
        duration = 60
    evidence_warning = not _present(evidence_raw, 6)

    variants = [
        (
            "人群问题型",
            f"{audience}，如果你还在{pain}，这条先看完。",
            f"{topic}：别先追工具，先跑通第一步",
        ),
        (
            "反常识型",
            f"解决{pain}，关键不是再收藏一个AI工具。",
            f"{topic}：真正的起点不是工具",
        ),
        (
            "凭证结果型",
            f"我用{evidence}验证了一件事：{result}。" if not evidence_warning else f"关于{topic}，先别听概念，只看三个能验证的动作。",
            f"{topic}：用真实过程换一个可验证结果",
        ),
    ]
    scripts: list[dict[str, Any]] = []
    for framework, hook, title in variants:
        body_lines = [
            hook,
            f"你真正要解决的是：{pain}。",
            f"我的判断是：把「{topic}」拆成一次能完成、能检查的小任务。",
            "第一，先定义输入和期望结果。",
            "第二，让AI给出初稿，但保留人的判断和取舍。",
            "第三，用真实交付物检查，不用「好像懂了」代替结果。",
            f"这条内容的凭证是：{evidence}。",
            f"目标不是追求一次性完美，而是先{result}。",
            cta + "。",
        ]
        script = {
            "script_id": uuid.uuid4().hex[:10],
            "framework": framework,
            "content_line": content_line,
            "objective": objective,
            "duration": duration,
            "title": title[:30],
            "hook": hook,
            "body": "\n".join(body_lines),
            "cta": cta,
            "evidence": evidence,
            "warnings": (["当前凭证是占位文本，拍摄前必须换成真实经历或交付物。"] if evidence_warning else []),
            "created_at": now_iso(),
        }
        scripts.append(script)

    def mutate(state: dict[str, Any]) -> None:
        state["scripts"] = scripts + state["scripts"]
        state["scripts"] = state["scripts"][:60]

    if persist:
        update_state(mutate)
    return scripts
