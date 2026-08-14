from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from .runtime_paths import resolve_runtime_paths
from .runtime_settings import resolve_runtime_settings


RUNTIME_PATHS = resolve_runtime_paths()
RUNTIME_SETTINGS = resolve_runtime_settings(paths=RUNTIME_PATHS)
ENGINE_SETTINGS_PATH = RUNTIME_PATHS.engine_settings_path
SECRET_PATH = RUNTIME_PATHS.secret_path
HEYGEN_BIN = RUNTIME_SETTINGS.heygen_bin
DREAMINA_BIN = RUNTIME_SETTINGS.dreamina_bin
HEYGEM_VIDEO_URL = os.getenv("MANGO_HEYGEM_VIDEO_URL", "http://127.0.0.1:8383")
HEYGEM_VOICE_URL = os.getenv("MANGO_HEYGEM_VOICE_URL", "http://127.0.0.1:18180")
XAI_API_BASE = os.getenv("MANGO_XAI_API_BASE", "https://api.x.ai/v1")
OPENAI_API_BASE = os.getenv("MANGO_OPENAI_API_BASE", "https://api.openai.com/v1")


class EngineSetupRequired(RuntimeError):
    pass


class EngineRenderError(RuntimeError):
    pass


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def default_engine_settings() -> dict[str, Any]:
    return {
        "schema_version": 2,
        "digital_human_provider": "heygen",
        "static_visual_provider": "none",
        "visual_provider": "none",
        "digital_human_enabled": False,
        "static_visual_enabled": False,
        "visual_assets_enabled": False,
        "max_static_images": 2,
        "max_visual_clips": 2,
        "heygen": {
            "avatar_id": "",
            "voice_id": "",
            "resolution": "1080p",
        },
        "heygem": {},
        "openai": {
            "model": "gpt-image-2",
            "size": "1024x1536",
            "quality": "medium",
            "output_format": "png",
        },
        "grok": {
            "model": "grok-imagine-video-1.5",
            "resolution": "720p",
            "duration": 6,
        },
        "dreamina": {
            "model": "seedance2.0fast",
            "resolution": "720p",
            "duration": 6,
        },
        "updated_at": now_iso(),
    }


def load_engine_settings() -> dict[str, Any]:
    ENGINE_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    defaults = default_engine_settings()
    if not ENGINE_SETTINGS_PATH.exists():
        save_engine_settings(defaults)
        return defaults
    try:
        current = json.loads(ENGINE_SETTINGS_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        current = {}
    merged = dict(defaults)
    merged.update({key: value for key, value in current.items() if key not in {"heygen", "openai", "grok", "dreamina"}})
    for provider in ("heygen", "openai", "grok", "dreamina"):
        merged[provider] = {**defaults[provider], **dict(current.get(provider) or {})}
    merged["schema_version"] = defaults["schema_version"]
    return merged


def save_engine_settings(settings: dict[str, Any]) -> dict[str, Any]:
    payload = dict(settings)
    payload["updated_at"] = now_iso()
    ENGINE_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    temporary = ENGINE_SETTINGS_PATH.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(ENGINE_SETTINGS_PATH)
    return payload


def update_engine_settings(updates: dict[str, Any]) -> dict[str, Any]:
    settings = load_engine_settings()
    digital_provider = str(updates.get("digital_human_provider") or settings["digital_human_provider"])
    static_visual_provider = str(
        updates.get("static_visual_provider") or settings["static_visual_provider"]
    )
    visual_provider = str(updates.get("visual_provider") or settings["visual_provider"])
    if digital_provider not in {"heygen", "heygem"}:
        raise ValueError("数字人引擎仅支持 heygen 或 heygem")
    if visual_provider not in {"dreamina", "grok", "none"}:
        raise ValueError("动态视觉引擎仅支持 dreamina、grok 或 none")
    if static_visual_provider not in {"gpt_image", "none"}:
        raise ValueError("静态视觉引擎仅支持 gpt_image 或 none")
    settings["digital_human_provider"] = digital_provider
    settings["static_visual_provider"] = static_visual_provider
    settings["visual_provider"] = visual_provider
    for key in ("digital_human_enabled", "static_visual_enabled", "visual_assets_enabled"):
        if key in updates:
            settings[key] = bool(updates[key])
    if "max_visual_clips" in updates:
        settings["max_visual_clips"] = max(0, min(3, int(updates["max_visual_clips"])))
    if "max_static_images" in updates:
        settings["max_static_images"] = max(0, min(3, int(updates["max_static_images"])))
    for provider in ("heygen", "openai", "grok", "dreamina"):
        if provider in updates and isinstance(updates[provider], dict):
            settings[provider] = {**dict(settings.get(provider) or {}), **updates[provider]}
    return save_engine_settings(settings)


def _load_secrets() -> dict[str, str]:
    try:
        return json.loads(SECRET_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def save_local_secret(name: str, value: str) -> None:
    value = value.strip()
    if not value:
        raise ValueError("密钥不能为空")
    secrets = _load_secrets()
    secrets[name] = value
    SECRET_PATH.parent.mkdir(parents=True, exist_ok=True)
    temporary = SECRET_PATH.with_suffix(".tmp")
    temporary.write_text(json.dumps(secrets, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.chmod(0o600)
    temporary.replace(SECRET_PATH)
    SECRET_PATH.chmod(0o600)


def _secret(name: str, env_name: str) -> str:
    return str(os.getenv(env_name) or _load_secrets().get(name) or "").strip()


def _run_json(
    command: list[str],
    *,
    timeout: int = 60,
    stdin: str | None = None,
) -> tuple[int, dict[str, Any], str]:
    try:
        result = subprocess.run(
            command,
            input=stdin,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            check=False,
            env={**os.environ, "NO_PROXY": "localhost,127.0.0.1,::1"},
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return 1, {}, str(error)
    output = (result.stdout or "").strip()
    try:
        payload = json.loads(output) if output else {}
    except json.JSONDecodeError:
        payload = {}
    return result.returncode, payload, output


def connect_heygen(api_key: str) -> dict[str, Any]:
    if HEYGEN_BIN is None or not HEYGEN_BIN.is_file():
        raise EngineSetupRequired("HeyGen CLI 尚未安装")
    code, _, output = _run_json(
        [str(HEYGEN_BIN), "auth", "login", "--api-key"],
        timeout=90,
        stdin=api_key.strip() + "\n",
    )
    if code != 0:
        raise EngineRenderError(f"HeyGen 连接失败：{_safe_error(output)}")
    return heygen_status(load_engine_settings())


def connect_grok(api_key: str) -> dict[str, Any]:
    save_local_secret("xai_api_key", api_key)
    return grok_status(load_engine_settings())


def connect_openai(api_key: str) -> dict[str, Any]:
    api_key = api_key.strip()
    if not api_key:
        raise ValueError("OpenAI API Key 不能为空")
    request = Request(
        f"{OPENAI_API_BASE}/models/gpt-image-2",
        headers={"Authorization": f"Bearer {api_key}"},
    )
    try:
        with urlopen(request, timeout=30) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")
        raise EngineRenderError(f"OpenAI 连接失败：{_safe_error(detail)}") from error
    except URLError as error:
        raise EngineRenderError(f"OpenAI 网络错误：{error.reason}") from error
    if str(payload.get("id") or "") != "gpt-image-2":
        raise EngineRenderError("OpenAI 已响应，但未确认 GPT Image 2 模型权限")
    save_local_secret("openai_api_key", api_key)
    return openai_image_status(load_engine_settings())


def start_dreamina_login() -> dict[str, Any]:
    if DREAMINA_BIN is None or not DREAMINA_BIN.is_file():
        raise EngineSetupRequired("即梦 CLI 尚未安装")
    code, payload, output = _run_json(
        [str(DREAMINA_BIN), "login", "--headless"], timeout=30
    )
    if code != 0:
        raise EngineRenderError(f"即梦登录启动失败：{_safe_error(output)}")
    verification_uri = _find_value(
        payload, {"verification_uri", "verification_url", "verification_uri_complete"}
    )
    user_code = _find_value(payload, {"user_code"})
    device_code = _find_value(payload, {"device_code"})
    if not verification_uri:
        matched = re.search(r"https?://[^\s\"']+", output)
        verification_uri = matched.group(0) if matched else ""
    return {
        "started": bool(verification_uri and user_code),
        "verification_uri": verification_uri,
        "user_code": user_code,
        "device_code": device_code,
        "message": "请打开验证地址并输入授权码；完成后回到工作台刷新状态。",
    }


def complete_dreamina_login(device_code: str) -> dict[str, Any]:
    device_code = device_code.strip()
    if not device_code:
        raise ValueError("缺少即梦 device_code")
    if DREAMINA_BIN is None or not DREAMINA_BIN.is_file():
        raise EngineSetupRequired("即梦 CLI 尚未安装")
    code, _, output = _run_json(
        [
            str(DREAMINA_BIN),
            "login",
            "checklogin",
            f"--device_code={device_code}",
            "--poll=30",
        ],
        timeout=90,
    )
    if code != 0:
        raise EngineRenderError(f"即梦授权尚未完成：{_safe_error(output)}")
    return dreamina_status(load_engine_settings())


def _safe_error(output: str, limit: int = 500) -> str:
    cleaned = re.sub(r"(?i)(api[_ -]?key|authorization|bearer)[\s\"':=]+[^\s\"']+", r"\1=<redacted>", output)
    return cleaned[-limit:] or "未返回具体原因"


def _port_open(url: str, timeout: float = 0.2) -> bool:
    parsed = urlparse(url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def heygem_status(_: dict[str, Any] | None = None) -> dict[str, Any]:
    video_online = _port_open(HEYGEM_VIDEO_URL)
    voice_online = _port_open(HEYGEM_VOICE_URL)
    machine = platform.machine().lower()
    system = platform.system().lower()
    local_compatible = not (system == "darwin" and machine in {"arm64", "aarch64"})
    ready = video_online and voice_online and local_compatible
    return {
        "id": "heygem",
        "label": "HeyGem 本地节点",
        "installed": video_online or voice_online,
        "authenticated": ready,
        "configured": ready,
        "ready": ready,
        "local_compatible": local_compatible,
        "message": (
            "HeyGem 本地渲染节点在线"
            if ready
            else "当前 Mac 无兼容 GPU 节点；可切换到 HeyGen 云端"
        ),
    }


def heygen_status(settings: dict[str, Any] | None = None) -> dict[str, Any]:
    settings = settings or load_engine_settings()
    installed = HEYGEN_BIN is not None and HEYGEN_BIN.is_file()
    authenticated = False
    auth_message = "HeyGen CLI 尚未安装"
    if installed:
        code, payload, output = _run_json([str(HEYGEN_BIN), "auth", "status"], timeout=30)
        authenticated = code == 0 and "error" not in payload
        auth_message = "HeyGen 已连接" if authenticated else "请在工作台连接 HeyGen API"
        if code != 0 and output and "no API key" not in output:
            auth_message = f"HeyGen 检查失败：{_safe_error(output, 160)}"
    config = dict(settings.get("heygen") or {})
    avatar_configured = bool(str(config.get("avatar_id") or "").strip())
    voice_configured = bool(str(config.get("voice_id") or "").strip())
    configured = avatar_configured and voice_configured
    ready = installed and authenticated and configured
    return {
        "id": "heygen",
        "label": "HeyGen Digital Twin",
        "installed": installed,
        "authenticated": authenticated,
        "configured": configured,
        "ready": ready,
        "avatar_id_configured": avatar_configured,
        "voice_id_configured": voice_configured,
        "resolution": config.get("resolution") or "1080p",
        "message": (
            "HeyGen 数字人已就绪"
            if ready
            else "HeyGen 已连接，请填写本人 Avatar ID 和授权 Voice ID"
            if authenticated
            else auth_message
        ),
    }


def dreamina_status(settings: dict[str, Any] | None = None) -> dict[str, Any]:
    settings = settings or load_engine_settings()
    installed = DREAMINA_BIN is not None and DREAMINA_BIN.is_file()
    authenticated = False
    if installed:
        code, _, _ = _run_json([str(DREAMINA_BIN), "user_credit"], timeout=30)
        authenticated = code == 0
    config = dict(settings.get("dreamina") or {})
    return {
        "id": "dreamina",
        "label": "即梦 Seedance",
        "installed": installed,
        "authenticated": authenticated,
        "configured": authenticated,
        "ready": installed and authenticated,
        "model": config.get("model") or "seedance2.0fast",
        "message": "即梦已登录，可生成视觉素材" if authenticated else "请先完成即梦 OAuth 登录",
    }


def grok_status(settings: dict[str, Any] | None = None) -> dict[str, Any]:
    settings = settings or load_engine_settings()
    configured = bool(_secret("xai_api_key", "XAI_API_KEY"))
    config = dict(settings.get("grok") or {})
    return {
        "id": "grok",
        "label": "Grok Imagine",
        "installed": True,
        "authenticated": configured,
        "configured": configured,
        "ready": configured,
        "model": config.get("model") or "grok-imagine-video-1.5",
        "message": "Grok Imagine 已连接" if configured else "请在工作台连接 xAI API",
    }


def openai_image_status(settings: dict[str, Any] | None = None) -> dict[str, Any]:
    settings = settings or load_engine_settings()
    configured = bool(_secret("openai_api_key", "OPENAI_API_KEY"))
    config = dict(settings.get("openai") or {})
    return {
        "id": "gpt_image",
        "label": "GPT Image 2",
        "installed": True,
        "authenticated": configured,
        "configured": configured,
        "ready": configured,
        "model": config.get("model") or "gpt-image-2",
        "size": config.get("size") or "1024x1536",
        "quality": config.get("quality") or "medium",
        "message": "GPT Image 2 已连接，可生成9:16关键帧" if configured else "请在工作台连接 OpenAI API",
    }


def public_engine_state() -> dict[str, Any]:
    settings = load_engine_settings()
    digital = {
        "heygen": heygen_status(settings),
        "heygem": heygem_status(settings),
    }
    static_visual = {
        "gpt_image": openai_image_status(settings),
        "none": {
            "id": "none",
            "label": "不生成AI关键帧",
            "installed": True,
            "authenticated": True,
            "configured": True,
            "ready": True,
            "message": "动态引擎将直接按文本生成辅助镜头",
        },
    }
    dynamic_visual = {
        "dreamina": dreamina_status(settings),
        "grok": grok_status(settings),
        "none": {
            "id": "none",
            "label": "不生成外部视觉素材",
            "installed": True,
            "authenticated": True,
            "configured": True,
            "ready": True,
            "message": "仅使用本人原片与 HyperFrames 包装",
        },
    }
    safe_settings = json.loads(json.dumps(settings))
    selected_digital = digital[settings["digital_human_provider"]]
    primary_ready = bool(
        settings.get("digital_human_enabled")
        and settings.get("digital_human_provider") == "heygen"
        and selected_digital.get("ready")
        and selected_digital.get("avatar_id_configured")
        and selected_digital.get("voice_id_configured")
    )
    return {
        "settings": safe_settings,
        "digital_human": digital,
        "static_visual": static_visual,
        "dynamic_visual": dynamic_visual,
        "visual": dynamic_visual,
        "selected": {
            "digital_human": selected_digital,
            "static_visual": static_visual[settings["static_visual_provider"]],
            "dynamic_visual": dynamic_visual[settings["visual_provider"]],
            "visual": dynamic_visual[settings["visual_provider"]],
        },
        "primary_digital_human": {
            "ready": primary_ready,
            "provider": settings.get("digital_human_provider"),
            "avatar_id_configured": bool(selected_digital.get("avatar_id_configured")),
            "voice_id_configured": bool(selected_digital.get("voice_id_configured")),
            "message": (
                "克隆音色数字人主路径已就绪"
                if primary_ready
                else selected_digital.get("message") or "数字人主路径尚未就绪"
            ),
        },
        "orchestrator": {
            "id": "codex",
            "label": "Codex 口播总控 Agent",
            "ready": True,
            "capabilities": [
                "对标逐字稿与2.5秒画面拆解",
                "爆款结构原创改写与合规审查",
                "数字人与视觉素材供应商路由",
                "HyperFrames高级包装、封面与发布前审核",
            ],
        },
    }


def selected_digital_status(settings: dict[str, Any] | None = None) -> dict[str, Any]:
    settings = settings or load_engine_settings()
    return (
        heygen_status(settings)
        if settings["digital_human_provider"] == "heygen"
        else heygem_status(settings)
    )


def selected_visual_status(settings: dict[str, Any] | None = None) -> dict[str, Any]:
    settings = settings or load_engine_settings()
    if settings["visual_provider"] == "dreamina":
        return dreamina_status(settings)
    if settings["visual_provider"] == "grok":
        return grok_status(settings)
    return public_engine_state()["visual"]["none"]


def selected_static_visual_status(settings: dict[str, Any] | None = None) -> dict[str, Any]:
    settings = settings or load_engine_settings()
    if settings["static_visual_provider"] == "gpt_image":
        return openai_image_status(settings)
    return public_engine_state()["static_visual"]["none"]


def _find_value(payload: Any, keys: set[str]) -> str:
    if isinstance(payload, dict):
        for key, value in payload.items():
            if key in keys and isinstance(value, str) and value:
                return value
        for value in payload.values():
            found = _find_value(value, keys)
            if found:
                return found
    if isinstance(payload, list):
        for item in payload:
            found = _find_value(item, keys)
            if found:
                return found
    return ""


def render_digital_human(
    *,
    script: str,
    title: str,
    output_dir: Path,
    settings: dict[str, Any] | None = None,
    delivery_profile: dict[str, Any] | None = None,
    progress_callback: Callable[[str], None] | None = None,
    submission_callback: Callable[[dict[str, Any]], None] | None = None,
    resume_video_id: str = "",
) -> dict[str, Any]:
    settings = settings or load_engine_settings()
    delivery = dict(delivery_profile or {})
    applied_voice_settings = {
        "speed": round(
            max(0.75, min(1.25, float(delivery.get("speed") or 1.10))),
            2,
        ),
        "pitch": max(-10, min(10, int(delivery.get("pitch") or 0))),
    }
    provider = str(settings["digital_human_provider"])
    status = selected_digital_status(settings)
    if not settings.get("digital_human_enabled"):
        return {"state": "disabled", "provider": provider, "message": "数字人输出已关闭"}
    if not status.get("ready"):
        return {
            "state": "setup_required",
            "provider": provider,
            "message": status.get("message") or "数字人引擎尚未就绪",
        }
    if provider != "heygen":
        return {
            "state": "setup_required",
            "provider": provider,
            "message": "HeyGem 节点已识别，但当前版本尚未配置其渲染协议",
        }
    config = dict(settings.get("heygen") or {})
    voice_id = str(config.get("voice_id") or "").strip()
    if not voice_id:
        return {
            "state": "setup_required",
            "provider": provider,
            "message": "数字人主版必须配置本人授权 Voice ID，不能改用默认音色",
        }
    output_dir.mkdir(parents=True, exist_ok=True)
    raw_video = output_dir / "digital-human-raw.mp4"
    request_payload: dict[str, Any] = {
        "type": "avatar",
        "avatar_id": str(config["avatar_id"]),
        "script": script.strip(),
        "aspect_ratio": "9:16",
        "resolution": str(config.get("resolution") or "1080p"),
        "output_format": "mp4",
        "fit": "cover",
        "background": {"type": "color", "value": "#080B10"},
        "caption": {"file_format": "srt"},
        "title": title[:120],
        "voice_settings": applied_voice_settings,
    }
    request_payload["voice_id"] = voice_id
    video_id = str(resume_video_id or "").strip()
    if not video_id:
        if progress_callback:
            progress_callback("正在提交 HeyGen 数字人渲染")
        code, payload, output = _run_json(
            [
                str(HEYGEN_BIN),
                "video",
                "create",
                "-d",
                json.dumps(request_payload, ensure_ascii=False),
                "--wait",
            ],
            timeout=3600,
        )
        if code != 0:
            raise EngineRenderError(f"HeyGen 数字人渲染失败：{_safe_error(output)}")
        video_id = str(_find_value(payload, {"video_id", "id"}) or "").strip()
        if not video_id:
            raise EngineRenderError("HeyGen 已返回结果，但缺少 video_id")
        if submission_callback:
            submission_callback(
                {
                    "provider": "heygen",
                    "video_id": video_id,
                    "task_id": video_id,
                    "provider_applied_voice_settings": applied_voice_settings,
                    "submitted_at": now_iso(),
                }
            )
    if progress_callback:
        progress_callback(
            "已找到 HeyGen 远端任务，正在恢复下载数字人原片"
            if resume_video_id
            else "HeyGen 渲染完成，正在下载数字人原片"
        )
    code, _, output = _run_json(
        [
            str(HEYGEN_BIN),
            "video",
            "download",
            video_id,
            "--output-path",
            str(raw_video),
            "--force",
        ],
        timeout=900,
    )
    if code != 0 or not raw_video.is_file() or raw_video.stat().st_size == 0:
        raise EngineRenderError(f"HeyGen 成片下载失败：{_safe_error(output)}")
    return {
        "state": "rendered",
        "provider": "heygen",
        "provider_label": str(status.get("label") or "HeyGen"),
        "video_id": video_id,
        "raw_video": str(raw_video),
        "provider_applied_voice_settings": applied_voice_settings,
        "message": "HeyGen 数字人原片已真实生成",
        "rendered_at": now_iso(),
    }


def build_visual_requests(copy_package: dict[str, Any], max_clips: int = 2) -> list[dict[str, Any]]:
    plan = dict(copy_package.get("production_plan") or {})
    beats = list((plan.get("visual_beat_plan") or {}).get("beats") or [])
    if not beats:
        beats = list(plan.get("tasks") or [])
    requests: list[dict[str, Any]] = []
    for item in beats:
        beat_type = str(item.get("type") or item.get("visual_mode") or "")
        if beat_type in {"evidence", "evidence_window"} or item.get("human_review_required"):
            continue
        title = str(item.get("title") or item.get("title_extension") or copy_package.get("title") or "AI教育")
        spoken = str(item.get("spoken_text") or "")
        requests.append(
            {
                "clip_id": f"visual-{len(requests) + 1:02d}",
                "start": float(item.get("start") or 0),
                "duration": 6,
                "type": beat_type or "illustration",
                "title": title[:60],
                "prompt": (
                    "9:16竖屏，克制高级的电影感科技教育辅助镜头，黑金与芒果橙点缀，"
                    f"视觉表达：{title}。语义背景：{spoken[:90]}。"
                    "真实光影、缓慢推镜、留出字幕安全区；不要人物正脸、不要文字、不要品牌标志。"
                ),
                "usage": "illustrative_broll",
                "evidence_allowed": False,
            }
        )
        if len(requests) >= max(0, min(3, int(max_clips))):
            break
    return requests


def build_static_visual_requests(
    copy_package: dict[str, Any], max_images: int = 2
) -> list[dict[str, Any]]:
    requests = build_visual_requests(copy_package, max_images)
    return [
        {
            **item,
            "image_id": f"keyframe-{index:02d}",
            "prompt": (
                f"{item['prompt']} 单张电影级静态关键帧，主体构图清晰，"
                "景深自然，适合后续图生视频；画面内不要出现任何文字、字幕、水印或标志。"
            ),
            "usage": "illustrative_keyframe",
        }
        for index, item in enumerate(requests, start=1)
    ]


def _download_url(url: str, destination: Path, headers: dict[str, str] | None = None) -> None:
    request = Request(url, headers=headers or {})
    with urlopen(request, timeout=180) as response:
        destination.write_bytes(response.read())


def _openai_image(prompt: str, destination: Path, settings: dict[str, Any]) -> dict[str, Any]:
    key = _secret("openai_api_key", "OPENAI_API_KEY")
    if not key:
        raise EngineSetupRequired("请先连接 OpenAI API")
    config = dict(settings.get("openai") or {})
    body = json.dumps(
        {
            "model": config.get("model") or "gpt-image-2",
            "prompt": prompt,
            "size": config.get("size") or "1024x1536",
            "quality": config.get("quality") or "medium",
            "output_format": config.get("output_format") or "png",
        },
        ensure_ascii=False,
    ).encode("utf-8")
    request = Request(
        f"{OPENAI_API_BASE}/images/generations",
        data=body,
        method="POST",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    try:
        with urlopen(request, timeout=180) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")
        raise EngineRenderError(f"GPT Image 2 API 错误：{_safe_error(detail)}") from error
    except URLError as error:
        raise EngineRenderError(f"GPT Image 2 网络错误：{error.reason}") from error
    data = list(payload.get("data") or [])
    image_b64 = str(data[0].get("b64_json") or "") if data else ""
    if not image_b64:
        raise EngineRenderError("GPT Image 2 已响应，但没有返回图像数据")
    try:
        destination.write_bytes(base64.b64decode(image_b64, validate=True))
    except (binascii.Error, ValueError, TypeError) as error:
        raise EngineRenderError("GPT Image 2 返回了无效的图像数据") from error
    if not destination.is_file() or destination.stat().st_size == 0:
        raise EngineRenderError("GPT Image 2 关键帧写入失败")
    return {
        "provider": "gpt_image",
        "model": config.get("model") or "gpt-image-2",
        "size": config.get("size") or "1024x1536",
        "quality": config.get("quality") or "medium",
    }


def _image_data_uri(path: Path) -> str:
    media_type = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
    return f"data:{media_type};base64,{base64.b64encode(path.read_bytes()).decode('ascii')}"


def _grok_clip(
    prompt: str,
    destination: Path,
    settings: dict[str, Any],
    reference_image: Path | None = None,
) -> dict[str, Any]:
    key = _secret("xai_api_key", "XAI_API_KEY")
    if not key:
        raise EngineSetupRequired("请先连接 xAI API")
    config = dict(settings.get("grok") or {})
    payload: dict[str, Any] = {
        "model": config.get("model") or "grok-imagine-video-1.5",
        "prompt": prompt,
        "duration": int(config.get("duration") or 6),
        "resolution": config.get("resolution") or "720p",
    }
    if reference_image and reference_image.is_file():
        payload["image"] = {"url": _image_data_uri(reference_image)}
    else:
        payload["aspect_ratio"] = "9:16"
    body = json.dumps(payload).encode("utf-8")
    request = Request(
        f"{XAI_API_BASE}/videos/generations",
        data=body,
        method="POST",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    try:
        with urlopen(request, timeout=60) as response:
            created = json.loads(response.read().decode("utf-8"))
        request_id = _find_value(created, {"request_id", "id"})
        if not request_id:
            raise EngineRenderError("Grok 未返回 request_id")
        deadline = time.monotonic() + 900
        while time.monotonic() < deadline:
            poll = Request(
                f"{XAI_API_BASE}/videos/{request_id}",
                headers={"Authorization": f"Bearer {key}"},
            )
            with urlopen(poll, timeout=60) as response:
                result = json.loads(response.read().decode("utf-8"))
            state = str(result.get("status") or "").lower()
            if state in {"done", "completed", "succeeded"}:
                video_url = _find_value(result, {"url", "video_url"})
                if not video_url:
                    raise EngineRenderError("Grok 已完成，但未返回视频地址")
                _download_url(video_url, destination)
                return {
                    "request_id": request_id,
                    "provider": "grok",
                    "mode": "image_to_video" if reference_image else "text_to_video",
                    "source_image": str(reference_image) if reference_image else "",
                }
            if state in {"failed", "expired", "cancelled"}:
                raise EngineRenderError(f"Grok 视觉素材生成失败：{state}")
            time.sleep(5)
    except HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")
        raise EngineRenderError(f"Grok API 错误：{_safe_error(detail)}") from error
    except URLError as error:
        raise EngineRenderError(f"Grok 网络错误：{error.reason}") from error
    raise EngineRenderError("Grok 视觉素材生成超时")


def _dreamina_clip(
    prompt: str,
    destination: Path,
    settings: dict[str, Any],
    reference_image: Path | None = None,
) -> dict[str, Any]:
    config = dict(settings.get("dreamina") or {})
    clip_dir = destination.parent / f".{destination.stem}-download"
    clip_dir.mkdir(parents=True, exist_ok=True)
    command = [
        str(DREAMINA_BIN),
        "image2video" if reference_image and reference_image.is_file() else "text2video",
        f"--prompt={prompt}",
        f"--duration={int(config.get('duration') or 6)}",
        "--ratio=9:16",
        f"--video_resolution={config.get('resolution') or '720p'}",
        f"--model_version={config.get('model') or 'seedance2.0fast'}",
        "--poll=300",
    ]
    if reference_image and reference_image.is_file():
        command.insert(2, f"--image={reference_image}")
    code, payload, output = _run_json(command, timeout=420)
    if code != 0:
        raise EngineRenderError(f"即梦视觉素材生成失败：{_safe_error(output)}")
    submit_id = _find_value(payload, {"submit_id", "task_id", "id"})
    if not submit_id:
        matched = re.search(
            r'(?i)(?:submit[_ -]?id|task[_ -]?id)[\s\"\':=]+([A-Za-z0-9_-]+)',
            output,
        )
        submit_id = matched.group(1) if matched else ""
    if submit_id:
        code, _, query_output = _run_json(
            [
                str(DREAMINA_BIN),
                "query_result",
                f"--submit_id={submit_id}",
                f"--download_dir={clip_dir}",
            ],
            timeout=420,
        )
        if code != 0:
            raise EngineRenderError(f"即梦素材下载失败：{_safe_error(query_output)}")
    videos = sorted(clip_dir.rglob("*.mp4"), key=lambda item: item.stat().st_mtime, reverse=True)
    if not videos:
        raise EngineRenderError("即梦任务已提交，但本机尚未取得视频文件")
    shutil.copy2(videos[0], destination)
    return {
        "submit_id": submit_id,
        "provider": "dreamina",
        "mode": "image_to_video" if reference_image else "text_to_video",
        "source_image": str(reference_image) if reference_image else "",
    }


def generate_static_visuals(
    *,
    copy_package: dict[str, Any],
    output_dir: Path,
    settings: dict[str, Any] | None = None,
    progress_callback: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    settings = settings or load_engine_settings()
    provider = str(settings["static_visual_provider"])
    requests = build_static_visual_requests(
        copy_package, int(settings.get("max_static_images") or 0)
    )
    manifest: dict[str, Any] = {
        "state": "planned",
        "provider": provider,
        "requests": requests,
        "images": [],
        "rule": "AI关键帧只作说明与视觉扩展，不得替代事实证据。",
        "updated_at": now_iso(),
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    if not settings.get("static_visual_enabled") or provider == "none":
        manifest.update({"state": "disabled", "message": "GPT 静态关键帧生成已关闭"})
    elif not requests:
        manifest.update({"state": "not_needed", "message": "本次没有适合生成的关键帧"})
    else:
        status = selected_static_visual_status(settings)
        if not status.get("ready"):
            manifest.update({"state": "setup_required", "message": status.get("message")})
        else:
            for index, item in enumerate(requests, start=1):
                if progress_callback:
                    progress_callback(
                        f"正在用 {status['label']} 生成9:16关键帧 {index}/{len(requests)}"
                    )
                destination = output_dir / f"{item['image_id']}.png"
                try:
                    provider_result = _openai_image(str(item["prompt"]), destination, settings)
                    manifest["images"].append(
                        {**item, **provider_result, "path": str(destination), "state": "generated"}
                    )
                except (EngineSetupRequired, EngineRenderError) as error:
                    manifest["images"].append({**item, "state": "failed", "message": str(error)})
            generated = [item for item in manifest["images"] if item.get("state") == "generated"]
            manifest.update(
                {
                    "state": "generated" if generated else "failed",
                    "message": f"已生成 {len(generated)}/{len(requests)} 张 GPT Image 2 关键帧",
                }
            )
    (output_dir.parent / "static_visual_materials.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return manifest


def generate_visual_materials(
    *,
    copy_package: dict[str, Any],
    output_dir: Path,
    settings: dict[str, Any] | None = None,
    reference_images: list[dict[str, Any]] | None = None,
    progress_callback: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    settings = settings or load_engine_settings()
    provider = str(settings["visual_provider"])
    requests = build_visual_requests(copy_package, int(settings.get("max_visual_clips") or 0))
    manifest: dict[str, Any] = {
        "state": "planned",
        "provider": provider,
        "requests": requests,
        "clips": [],
        "input_mode": "image_to_video" if reference_images else "text_to_video",
        "static_source_count": len(reference_images or []),
        "rule": "AI生成镜头只能作为演示性B-roll，不得作为事实证据。",
        "updated_at": now_iso(),
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    if not settings.get("visual_assets_enabled") or provider == "none":
        manifest.update({"state": "disabled", "message": "外部视觉素材生成已关闭"})
    elif not requests:
        manifest.update({"state": "not_needed", "message": "本次没有适合生成的辅助镜头"})
    else:
        status = selected_visual_status(settings)
        if not status.get("ready"):
            manifest.update({"state": "setup_required", "message": status.get("message")})
        else:
            for index, item in enumerate(requests, start=1):
                if progress_callback:
                    progress_callback(f"正在用 {status['label']} 生成辅助镜头 {index}/{len(requests)}")
                destination = output_dir / f"{item['clip_id']}.mp4"
                reference_item = (reference_images or [])[index - 1] if index <= len(reference_images or []) else {}
                reference_value = str(reference_item.get("path") or "") if reference_item else ""
                reference_path = Path(reference_value) if reference_value else None
                try:
                    provider_result = (
                        _grok_clip(str(item["prompt"]), destination, settings, reference_path)
                        if provider == "grok"
                        else _dreamina_clip(str(item["prompt"]), destination, settings, reference_path)
                    )
                    manifest["clips"].append(
                        {**item, **provider_result, "path": str(destination), "state": "generated"}
                    )
                except (EngineSetupRequired, EngineRenderError) as error:
                    manifest["clips"].append({**item, "state": "failed", "message": str(error)})
            generated = [item for item in manifest["clips"] if item.get("state") == "generated"]
            manifest.update(
                {
                    "state": "generated" if generated else "failed",
                    "message": f"已生成 {len(generated)}/{len(requests)} 个AI辅助镜头",
                }
            )
    (output_dir.parent / "visual_materials.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return manifest


FORM_MEDIA_POLICIES: dict[str, dict[str, str]] = {
    "solo_talk": {"default_route": "clean_talking_head"},
    "ip_qa": {"default_route": "clean_talking_head"},
    "vlog_process": {
        "real_process": "authorized_real_process",
        "fallback": "process_timeline_ui",
    },
    "onsite_case_comparison": {
        "case_evidence": "authorized_case_evidence",
        "fallback": "method_comparison_ui",
    },
}

_REAL_PROCESS_KINDS = {"real_process_video", "real_process_footage"}
_REAL_CASE_EVIDENCE_KINDS = {"verified_case_evidence", "real_case_evidence"}
_AI_REENACTMENT_KINDS = {"ai_reenactment", "ai_video", "ai_image"}
_IP_QA_SENSITIVE_MEDIA_KINDS = {
    "user_identity",
    "customer_identity",
    "user_chat",
    "chat_screenshot",
    "customer_feedback",
    "feedback",
    "testimonial",
}
_IP_QA_AI_POLICY_FIELDS = (
    "no_fabricated_identity",
    "no_fabricated_chat",
    "no_fabricated_feedback",
)
_IP_QA_QUESTION_CARD_KINDS = {"real_question_card", "question_card"}
_IP_QA_SAFE_QUESTION_SOURCE_POLICIES = {"confirmed_faq", "editorial_prompt"}
_IP_QA_VERIFIED_USER_QUESTION_POLICY = "verified_user_question"
_IP_QA_PROHIBITED_CONTENT_TOKENS = (
    "customer",
    "user",
    "identity",
    "chat",
    "feedback",
    "testimonial",
    "review",
    "客户",
    "用户",
    "身份",
    "聊天",
    "反馈",
    "评价",
)


def _normalized_identifier(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _normalized_identifiers(values: Any) -> list[str]:
    if not isinstance(values, list):
        return []
    return list(dict.fromkeys(value for item in values if (value := _normalized_identifier(item))))


def _asset_authorization_refs(asset: dict[str, Any]) -> list[str]:
    """Return only authorization references declared directly on this asset."""
    refs: list[str] = []
    single_ref = _normalized_identifier(asset.get("authorization_ref"))
    if single_ref:
        refs.append(single_ref)
    refs.extend(_normalized_identifiers(asset.get("authorization_refs")))
    return list(dict.fromkeys(refs))


def _bound_asset_authorization_refs(
    asset: dict[str, Any], authorization_refs: list[str]
) -> list[str]:
    allowed_refs = set(_normalized_identifiers(authorization_refs))
    return [ref for ref in _asset_authorization_refs(asset) if ref in allowed_refs]


def _source_segment_ids(shot: dict[str, Any]) -> list[str]:
    segment_ids = shot.get("source_segment_ids")
    if isinstance(segment_ids, list):
        return _normalized_identifiers(segment_ids)
    segment_id = _normalized_identifier(shot.get("source_segment_id"))
    return [segment_id] if segment_id else []


def _fallback_event(
    *,
    shot: dict[str, Any],
    original_route: str,
    fallback_route: str,
    reason_code: str,
) -> dict[str, Any]:
    segment_ids = _source_segment_ids(shot)
    shot_id = _normalized_identifier(shot.get("shot_id"))
    identity = {
        "shot_id": shot_id or "",
        "source_segment_ids": segment_ids,
        "original_route": original_route,
        "fallback_route": fallback_route,
        "reason_code": reason_code,
    }
    event_hash = hashlib.sha256(
        json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:16]
    return {
        "event_id": f"media-fallback-{event_hash}",
        "trigger": reason_code,
        "original_plan": original_route,
        "fallback_plan": fallback_route,
        "source_segment_ids": segment_ids,
        "status": "blocked" if fallback_route == "blocked" else "fallback_applied",
        "stage": "scene_assets",
        "original_route": original_route,
        "fallback_route": fallback_route,
        "reason_code": reason_code,
        "explicit_fallback": True,
        "affected_segment_ids": segment_ids,
        "requires_user_review": True,
    }


def _media_route_result(
    *,
    route: str,
    asset_id: str | None = None,
    source_policy: str,
    authorization_refs: list[str] | None = None,
    disclosure: str | None = None,
    fallback_events: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "route": route,
        "asset_id": asset_id,
        "source_policy": source_policy,
        "authorization_refs": authorization_refs or [],
        "disclosure": disclosure,
        "paid_call": None,
        "fallback_events": fallback_events or [],
    }


class PaidReceiptReconciliationRequired(RuntimeError):
    """A provider receipt exists but could not be sealed after bounded CAS retries."""

    def __init__(
        self,
        *,
        intent_id: str,
        idempotency_key: str,
        provider_receipt_ref: str,
    ) -> None:
        self.intent_id = intent_id
        self.idempotency_key = idempotency_key
        self.provider_receipt_ref = provider_receipt_ref
        super().__init__(
            "paid receipt reconciliation required for "
            f"intent={intent_id!r} idempotency_key={idempotency_key!r} "
            f"provider_receipt_ref={provider_receipt_ref!r}"
        )


def _sync_paid_state_mirror(
    state_store: Any,
    snapshot: Any,
    intent: Any,
    *,
    operation: str,
    reconciliation_action: str,
    receipt: str | None = None,
    provider_call_started: bool = False,
) -> None:
    state_store.sync_compatibility_mirror_after_commit(
        snapshot,
        operation=operation,
        reconciliation_action=reconciliation_action,
        intent=intent,
        status=intent.status,
        receipt=receipt,
        provider_call_started=provider_call_started,
    )


def _paid_receipt_ref(receipt: Any) -> str:
    if isinstance(receipt, str):
        receipt_ref = receipt.strip()
    elif isinstance(receipt, dict):
        receipt_ref = str(receipt.get("provider_receipt_ref") or "").strip()
    else:
        receipt_ref = ""
    if not receipt_ref:
        raise ValueError("injected paid provider must return provider_receipt_ref")
    return receipt_ref


def execute_claimed_paid_intent(
    *,
    state_store: Any,
    claimed_intent: Any,
    expected_revision: int,
    provider_call: Any,
) -> tuple[Any, Any] | None:
    """Commit dispatch, call once outside SQLite, then reconcile its receipt.

    Callback failures leave the row DISPATCHING. Recovery must reconcile or retry
    with the same provider idempotency key; it must not create a fresh intent.
    """

    dispatched = state_store.recheck_paid_intent(
        claimed_intent.intent_id,
        lease_owner=claimed_intent.lease_owner,
        expected_revision=expected_revision,
    )
    if dispatched is None:
        return None
    current, dispatch_snapshot = dispatched
    _sync_paid_state_mirror(
        state_store,
        dispatch_snapshot,
        current,
        operation="paid_dispatch",
        reconciliation_action="resume_dispatch_after_mirror_repair",
    )
    receipt = provider_call(current)
    receipt_ref = _paid_receipt_ref(receipt)
    from .form_state_store import StateConflictError

    revision = dispatch_snapshot.status_revision
    persisted = current
    for _attempt in range(8):
        try:
            if persisted.status == "RECONCILIATION_REQUIRED":
                snapshot = state_store.record_paid_reconciliation_receipt(
                    current.intent_id,
                    provider_receipt_ref=receipt_ref,
                    lease_owner=current.lease_owner,
                    expected_revision=revision,
                    expected_generation_id=current.generation_id,
                    expected_provider=current.provider,
                    expected_idempotency_key=current.idempotency_key,
                )
            else:
                snapshot = state_store.record_paid_receipt(
                    current.intent_id,
                    provider_receipt_ref=receipt_ref,
                    lease_owner=current.lease_owner,
                    expected_revision=revision,
                )
            persisted_receipt = state_store.read_paid_intent(current.intent_id)
            _sync_paid_state_mirror(
                state_store,
                snapshot,
                persisted_receipt,
                operation="paid_receipt",
                reconciliation_action="mirror_receipted_intent_from_sqlite",
                receipt=receipt_ref,
                provider_call_started=True,
            )
            return persisted_receipt, snapshot
        except StateConflictError:
            persisted = state_store.read_paid_intent(current.intent_id)
            if (
                persisted.status == "RECEIPTED"
                and persisted.provider_receipt_ref == receipt_ref
                and persisted.lease_owner == current.lease_owner
            ):
                return persisted, state_store.read_job(current.job_id)
            if (
                persisted.status == "RECONCILIATION_RECEIPTED"
                and persisted.provider_receipt_ref == receipt_ref
                and persisted.generation_id == current.generation_id
                and persisted.provider == current.provider
                and persisted.idempotency_key == current.idempotency_key
                and persisted.lease_owner == current.lease_owner
            ):
                return persisted, state_store.read_job(current.job_id)
            if persisted.status == "RECONCILIATION_REQUIRED":
                if (
                    persisted.generation_id != current.generation_id
                    or persisted.provider != current.provider
                    or persisted.idempotency_key != current.idempotency_key
                    or persisted.lease_owner != current.lease_owner
                ):
                    break
                revision = state_store.read_job(current.job_id).status_revision
                continue
            if (
                persisted.status != "DISPATCHING"
                or persisted.lease_owner != current.lease_owner
            ):
                break
            revision = state_store.read_job(current.job_id).status_revision
    raise PaidReceiptReconciliationRequired(
        intent_id=current.intent_id,
        idempotency_key=current.idempotency_key,
        provider_receipt_ref=receipt_ref,
    )


def execute_paid_intent(
    *,
    state_store: Any,
    intent_id: str,
    lease_owner: str,
    expected_revision: int,
    provider_call: Any,
    lease_seconds: int = 300,
) -> tuple[Any, Any] | None:
    """Claim from SQLite and execute only the resulting generation-bound intent."""

    claimed = state_store.claim_paid_intent(
        intent_id,
        lease_owner=lease_owner,
        expected_revision=expected_revision,
        lease_seconds=lease_seconds,
    )
    if claimed is None:
        return None
    claimed_intent, snapshot = claimed
    _sync_paid_state_mirror(
        state_store,
        snapshot,
        claimed_intent,
        operation="paid_claim",
        reconciliation_action="resume_claimed_intent",
    )
    return execute_claimed_paid_intent(
        state_store=state_store,
        claimed_intent=claimed_intent,
        expected_revision=snapshot.status_revision,
        provider_call=provider_call,
    )


def resume_paid_intent_after_mirror_failure(
    *,
    state_store: Any,
    error: Any,
    provider_call: Any,
) -> tuple[Any, Any] | None:
    """Resume only the exact committed paid state described by the contract."""

    from .form_state_store import PostCommitMirrorSyncError

    if not isinstance(error, PostCommitMirrorSyncError) or not error.committed:
        raise ValueError("a committed post-mirror contract is required")
    if not error.intent_id or not error.job_id:
        raise ValueError("paid mirror recovery requires job_id and intent_id")
    intent = state_store.read_paid_intent(error.intent_id)
    snapshot = state_store.read_job(error.job_id)
    if intent.job_id != error.job_id or intent.status != error.status:
        raise ValueError("paid intent changed after the mirror failure")
    state_store.sync_compatibility_mirror_after_commit(
        snapshot,
        operation="paid_mirror_reconciliation",
        reconciliation_action=error.reconciliation_action,
        intent=intent,
        status=intent.status,
        receipt=intent.provider_receipt_ref,
        provider_call_started=error.provider_call_started,
    )

    if error.reconciliation_action == "mirror_receipted_intent_from_sqlite":
        return intent, snapshot
    if error.provider_call_started:
        raise ValueError("provider call may have started; receipt reconciliation is required")
    if error.reconciliation_action == "resume_claimed_intent":
        if intent.status != "CLAIMED":
            raise ValueError("claimed intent is no longer resumable")
        return execute_claimed_paid_intent(
            state_store=state_store,
            claimed_intent=intent,
            expected_revision=snapshot.status_revision,
            provider_call=provider_call,
        )
    if error.reconciliation_action != "resume_dispatch_after_mirror_repair":
        raise ValueError("unsupported paid mirror reconciliation action")
    if intent.status != "DISPATCHING" or intent.provider_receipt_ref is not None:
        raise ValueError("dispatching intent is no longer safe to resume")

    acquired, execution_snapshot = state_store.acquire_paid_recovery_execution(
        intent.intent_id,
        lease_owner=intent.lease_owner,
        expected_revision=snapshot.status_revision,
        expected_generation_id=intent.generation_id,
        expected_provider=intent.provider,
        expected_idempotency_key=intent.idempotency_key,
    )
    _sync_paid_state_mirror(
        state_store,
        execution_snapshot,
        acquired,
        operation="paid_recovery_execution",
        reconciliation_action="reconcile_paid_recovery_execution",
    )
    receipt_ref = _paid_receipt_ref(provider_call(acquired))
    from .form_state_store import StateConflictError

    revision = execution_snapshot.status_revision
    for _attempt in range(8):
        try:
            receipted_snapshot = state_store.record_paid_recovery_receipt(
                intent.intent_id,
                provider_receipt_ref=receipt_ref,
                lease_owner=intent.lease_owner,
                expected_revision=revision,
                expected_generation_id=intent.generation_id,
                expected_provider=intent.provider,
                expected_idempotency_key=intent.idempotency_key,
            )
            break
        except StateConflictError:
            persisted = state_store.read_paid_intent(intent.intent_id)
            if (
                persisted.provider_receipt_ref == receipt_ref
                and persisted.status in {"RECEIPTED", "RECONCILIATION_RECEIPTED"}
            ):
                return persisted, state_store.read_job(intent.job_id)
            if (
                persisted.status != "RECONCILIATION_REQUIRED"
                or persisted.generation_id != intent.generation_id
                or persisted.lease_owner != intent.lease_owner
                or persisted.provider != intent.provider
                or persisted.idempotency_key != intent.idempotency_key
            ):
                raise PaidReceiptReconciliationRequired(
                    intent_id=intent.intent_id,
                    idempotency_key=intent.idempotency_key,
                    provider_receipt_ref=receipt_ref,
                )
            revision = state_store.read_job(intent.job_id).status_revision
    else:
        raise PaidReceiptReconciliationRequired(
            intent_id=intent.intent_id,
            idempotency_key=intent.idempotency_key,
            provider_receipt_ref=receipt_ref,
        )
    receipted = state_store.read_paid_intent(intent.intent_id)
    _sync_paid_state_mirror(
        state_store,
        receipted_snapshot,
        receipted,
        operation="paid_receipt",
        reconciliation_action="mirror_receipted_intent_from_sqlite",
        receipt=receipt_ref,
        provider_call_started=True,
    )
    return receipted, receipted_snapshot


def _safe_semantic_fallback(
    *,
    shot: dict[str, Any],
    original_route: str,
    ui_route: str,
    reason_code: str,
) -> dict[str, Any]:
    if shot.get("ui_available") is not False:
        route = ui_route
        source_policy = "ui_only"
    elif shot.get("clean_talking_head_available") is not False:
        route = "clean_talking_head"
        source_policy = "approved_script_only"
    else:
        route = "blocked"
        source_policy = "blocked"
    return _media_route_result(
        route=route,
        source_policy=source_policy,
        fallback_events=[
            _fallback_event(
                shot=shot,
                original_route=original_route,
                fallback_route=route,
                reason_code=reason_code,
            )
        ],
    )


def _is_ip_qa_sensitive_media(asset: dict[str, Any]) -> bool:
    kind = str(asset.get("kind") or "").strip().lower()
    return kind in _IP_QA_SENSITIVE_MEDIA_KINDS or any(
        key in asset
        for key in ("user_identity", "customer_identity", "user_name", "customer_name", "chat_content", "feedback_text")
    )


def _asset_id(asset: dict[str, Any]) -> str | None:
    return _normalized_identifier(asset.get("asset_id"))


def _contains_ip_qa_prohibited_content(value: Any) -> bool:
    if isinstance(value, dict):
        return any(
            _contains_ip_qa_prohibited_content(key) or _contains_ip_qa_prohibited_content(item)
            for key, item in value.items()
        )
    if isinstance(value, list):
        return any(_contains_ip_qa_prohibited_content(item) for item in value)
    if isinstance(value, str):
        lowered = value.lower()
        return any(token in lowered for token in _IP_QA_PROHIBITED_CONTENT_TOKENS)
    return False


def _has_safe_ip_qa_ai_content_policy(asset: dict[str, Any]) -> bool:
    policy = asset.get("content_policy")
    if not isinstance(policy, dict) or any(policy.get(field) is not True for field in _IP_QA_AI_POLICY_FIELDS):
        return False
    return not _contains_ip_qa_prohibited_content(
        {key: value for key, value in asset.items() if key != "content_policy"}
    )


def _question_source_policy_failure_reason(
    asset: dict[str, Any], authorization_refs: list[str]
) -> str | None:
    policy = asset.get("question_source_policy")
    if not isinstance(policy, str) or not policy.strip():
        return "ip_qa_question_source_policy_missing"
    if policy in _IP_QA_SAFE_QUESTION_SOURCE_POLICIES:
        return None
    if policy != _IP_QA_VERIFIED_USER_QUESTION_POLICY:
        return "ip_qa_question_source_policy_unsafe"
    source_ref = _normalized_identifier(asset.get("question_source_ref"))
    if not source_ref:
        return "ip_qa_question_source_policy_unsafe"
    asset_refs = set(_asset_authorization_refs(asset))
    current_refs = set(_normalized_identifiers(authorization_refs))
    return None if source_ref in asset_refs and source_ref in current_refs else "ip_qa_question_source_policy_unsafe"


def _has_stable_shot_identity(shot: dict[str, Any]) -> bool:
    return bool(_normalized_identifier(shot.get("shot_id"))) or bool(_source_segment_ids(shot))


def _is_illustration_role(semantic_role: str) -> bool:
    return semantic_role in {"illustration", "b_roll", "contextual_illustration"}


def route_form_media(
    shot: dict[str, Any],
    form_type: str,
    assets: list[dict[str, Any]],
    fact_asset_ids: list[str],
    authorization_refs: list[str],
) -> dict[str, Any]:
    """Select a truth-safe media route without changing form or initiating paid work."""
    if not _has_stable_shot_identity(shot):
        raise ValueError("shot_identity_required")
    semantic_role = str(shot.get("semantic_role") or "").strip().lower()
    usable_assets = [asset for asset in assets if isinstance(asset, dict)]

    if form_type not in FORM_MEDIA_POLICIES:
        return _safe_semantic_fallback(
            shot=shot,
            original_route="unsupported_form_media",
            ui_route="content_outline_ui",
            reason_code="unsupported_form_type",
        )

    if form_type == "ip_qa":
        ai_assets = [
            asset for asset in usable_assets if str(asset.get("kind") or "") in _AI_REENACTMENT_KINDS
        ]
        if any(not _has_safe_ip_qa_ai_content_policy(asset) for asset in ai_assets):
            return _safe_semantic_fallback(
                shot=shot,
                original_route="ai_reenactment_illustration",
                ui_route="qa_outline_ui",
                reason_code="ip_qa_ai_content_policy_unsafe",
            )
        question_policy_failure = next(
            (
                _question_source_policy_failure_reason(asset, authorization_refs)
                for asset in usable_assets
                if str(asset.get("kind") or "") in _IP_QA_QUESTION_CARD_KINDS
                and _question_source_policy_failure_reason(asset, authorization_refs) is not None
            ),
            None,
        )
        if question_policy_failure:
            return _safe_semantic_fallback(
                shot=shot,
                original_route="real_question_card",
                ui_route="qa_outline_ui",
                reason_code=question_policy_failure,
            )
        if any(_is_ip_qa_sensitive_media(asset) for asset in usable_assets):
            return _safe_semantic_fallback(
                shot=shot,
                original_route="media_backed_ip_qa",
                ui_route="qa_outline_ui",
                reason_code="ip_qa_media_identity_or_feedback_disallowed",
            )

    if form_type == "vlog_process" and semantic_role == "real_process":
        process_kind_assets = [
            asset for asset in usable_assets if str(asset.get("kind") or "") in _REAL_PROCESS_KINDS
        ]
        real_process_assets = [asset for asset in process_kind_assets if _asset_id(asset)]
        for asset in real_process_assets:
            bound_refs = _bound_asset_authorization_refs(asset, authorization_refs)
            if bound_refs:
                return _media_route_result(
                    route="authorized_real_process",
                    asset_id=_asset_id(asset),
                    source_policy="real_process",
                    authorization_refs=bound_refs,
                )
        return _safe_semantic_fallback(
            shot=shot,
            original_route="authorized_real_process",
            ui_route="process_timeline_ui",
            reason_code=(
                "authorization_missing"
                if real_process_assets
                else "asset_id_missing"
                if process_kind_assets
                else "real_process_asset_missing"
            ),
        )

    if form_type == "onsite_case_comparison" and semantic_role == "case_evidence":
        allowed_fact_ids = set(_normalized_identifiers(fact_asset_ids))
        requested_fact_id = _normalized_identifier(shot.get("fact_asset_id"))
        if not requested_fact_id:
            return _safe_semantic_fallback(
                shot=shot,
                original_route="authorized_case_evidence",
                ui_route="method_comparison_ui",
                reason_code="shot_fact_asset_id_missing",
            )
        fact_bound_assets = [
            asset
            for asset in usable_assets
            if str(asset.get("kind") or "") in _REAL_CASE_EVIDENCE_KINDS
            and _normalized_identifier(asset.get("fact_asset_id")) in allowed_fact_ids
            and _normalized_identifier(asset.get("fact_asset_id")) == requested_fact_id
        ]
        factual_assets = [asset for asset in fact_bound_assets if _asset_id(asset)]
        for asset in factual_assets:
            bound_refs = _bound_asset_authorization_refs(asset, authorization_refs)
            if bound_refs:
                return _media_route_result(
                    route="authorized_case_evidence",
                    asset_id=_asset_id(asset),
                    source_policy="evidence",
                    authorization_refs=bound_refs,
                )
        return _safe_semantic_fallback(
            shot=shot,
            original_route="authorized_case_evidence",
            ui_route="method_comparison_ui",
            reason_code=(
                "authorization_missing"
                if factual_assets
                else "asset_id_missing"
                if fact_bound_assets
                else "fact_asset_missing"
            ),
        )

    if _is_illustration_role(semantic_role):
        for asset in usable_assets:
            if str(asset.get("kind") or "") in _AI_REENACTMENT_KINDS:
                return _media_route_result(
                    route="ai_reenactment_illustration",
                    asset_id=str(asset.get("asset_id") or "") or None,
                    source_policy="illustration_only",
                    disclosure="AI情境演绎",
                )

    return _media_route_result(route="clean_talking_head", source_policy="approved_script_only")
