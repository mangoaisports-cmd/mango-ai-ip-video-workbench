from __future__ import annotations

import base64
import json
import re
import shutil
import subprocess
from collections import Counter
from pathlib import Path
from typing import Any, Callable
from urllib.error import URLError
from urllib.request import Request, urlopen

from PIL import Image, ImageChops, ImageDraw, ImageStat

from .pipeline import FFMPEG, media_duration, probe_media


OLLAMA_URL = "http://127.0.0.1:11434"
DEFAULT_INTERVAL_SECONDS = 2.5
MAX_ANALYSIS_FRAMES = 160


def _json_request(url: str, payload: dict[str, Any] | None = None, timeout: int = 5) -> dict[str, Any]:
    body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="GET" if payload is None else "POST",
    )
    with urlopen(request, timeout=timeout) as response:
        result = json.loads(response.read().decode("utf-8"))
    if not isinstance(result, dict):
        raise ValueError("本机模型返回格式无效")
    return result


def _extract_json(text: str) -> dict[str, Any]:
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("视觉模型没有返回 JSON")
    result = json.loads(text[start : end + 1])
    if not isinstance(result, dict):
        raise ValueError("视觉模型 JSON 不是对象")
    return result


def _ollama_models() -> list[dict[str, Any]]:
    try:
        payload = _json_request(f"{OLLAMA_URL}/api/tags", timeout=2)
    except (OSError, URLError, ValueError, json.JSONDecodeError):
        return []
    return [item for item in payload.get("models", []) if isinstance(item, dict)]


def _vision_model(models: list[dict[str, Any]]) -> str | None:
    for item in models:
        name = str(item.get("name") or item.get("model") or "")
        if "vision" in name.lower():
            return name
    return None


def _text_model(models: list[dict[str, Any]]) -> str | None:
    candidates = [
        item
        for item in models
        if "embed" not in str(item.get("name") or item.get("model") or "").lower()
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda item: int(item.get("size") or 10**18))
    return str(candidates[0].get("name") or candidates[0].get("model") or "") or None


def _ollama_chat(
    model: str,
    prompt: str,
    *,
    image_path: Path | None = None,
    timeout: int = 300,
) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "user", "content": prompt}
    if image_path:
        message["images"] = [base64.b64encode(image_path.read_bytes()).decode("ascii")]
    response = _json_request(
        f"{OLLAMA_URL}/api/chat",
        {
            "model": model,
            "stream": False,
            "format": "json",
            "think": False,
            "messages": [
                {"role": "system", "content": "你是短视频编导，只输出严格JSON。"},
                message,
            ],
            "options": {"temperature": 0.2, "num_predict": 2200},
        },
        timeout=timeout,
    )
    return _extract_json(str(response.get("message", {}).get("content", "")))


def _spoken_text(segments: list[dict[str, Any]], start: float, end: float) -> str:
    parts = []
    for segment in segments:
        if float(segment.get("end") or 0) <= start or float(segment.get("start") or 0) >= end:
            continue
        text = re.sub(r"\s+", "", str(segment.get("text") or ""))
        if text:
            parts.append(text)
    return "".join(parts)


def _content_role(text: str, index: int, total: int) -> str:
    if index == 0:
        return "前三秒钩子"
    if index >= max(1, total - 2):
        return "收束与CTA"
    if any(token in text for token in ("为什么", "怎么", "是不是", "？", "?")):
        return "问题/悬念"
    if re.search(r"\d", text) or any(token in text for token in ("数据", "案例", "证明", "结果")):
        return "证据/数字"
    if any(token in text for token in ("第一", "第二", "第三", "步骤", "方法", "流程")):
        return "方法/步骤"
    if any(token in text for token in ("但是", "不是", "而是", "真正", "其实")):
        return "反转/判断"
    return "解释/推进"


def _extract_frames(video: Path, destination: Path, interval_seconds: float) -> list[Path]:
    destination.mkdir(parents=True, exist_ok=True)
    pattern = destination / "frame-%04d.jpg"
    subprocess.run(
        [
            FFMPEG,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(video),
            "-vf",
            f"fps=1/{interval_seconds},scale=432:-2",
            "-frames:v",
            str(MAX_ANALYSIS_FRAMES),
            "-q:v",
            "4",
            str(pattern),
        ],
        check=True,
    )
    return sorted(destination.glob("frame-*.jpg"))


def _frame_metrics(frames: list[Path]) -> list[dict[str, float]]:
    metrics: list[dict[str, float]] = []
    previous: Image.Image | None = None
    for path in frames:
        with Image.open(path) as opened:
            image = opened.convert("RGB")
            gray = image.convert("L")
            brightness = float(ImageStat.Stat(gray).mean[0])
            scene_change = 0.0
            if previous is not None:
                diff = ImageChops.difference(previous, image)
                scene_change = float(sum(ImageStat.Stat(diff).mean) / 3)
            metrics.append(
                {
                    "brightness": round(brightness, 1),
                    "scene_change": round(scene_change, 1),
                }
            )
            previous = image.copy()
    return metrics


def _contact_sheets(
    frames: list[Path], destination: Path, interval_seconds: float
) -> list[dict[str, Any]]:
    destination.mkdir(parents=True, exist_ok=True)
    sheets: list[dict[str, Any]] = []
    per_sheet = 9
    cell_width, cell_height, label_height = 320, 180, 28
    for sheet_index, start in enumerate(range(0, len(frames), per_sheet), start=1):
        subset = frames[start : start + per_sheet]
        canvas = Image.new("RGB", (cell_width * 3, (cell_height + label_height) * 3), "#090c10")
        draw = ImageDraw.Draw(canvas)
        indexes = []
        for local_index, path in enumerate(subset):
            global_index = start + local_index
            with Image.open(path) as opened:
                tile = opened.convert("RGB")
                tile.thumbnail((cell_width, cell_height))
                x = (local_index % 3) * cell_width
                y = (local_index // 3) * (cell_height + label_height)
                canvas.paste(tile, (x + (cell_width - tile.width) // 2, y))
                timestamp = global_index * interval_seconds
                draw.rectangle((x, y + cell_height, x + cell_width, y + cell_height + label_height), fill="#111822")
                draw.text((x + 8, y + cell_height + 6), f"#{global_index + 1}  {timestamp:.1f}s", fill="#f6f8fb")
                indexes.append({"index": global_index + 1, "time": round(timestamp, 1)})
        path = destination / f"sheet-{sheet_index:02d}.jpg"
        canvas.save(path, quality=82, optimize=True)
        sheets.append({"path": path, "frames": indexes})
    return sheets


def _vision_sheet_analysis(
    model: str, sheet: dict[str, Any]
) -> dict[int, dict[str, str]]:
    labels = "、".join(f"#{item['index']}={item['time']}秒" for item in sheet["frames"])
    prompt = f"""
这是一张按时间排列的短视频九宫格，格子底部编号为：{labels}。
请逐格分析真实可见内容，不猜测看不清的文字。每格返回：
- visual：主体、场景、界面或证据画面
- layout：真人/标题/字幕/证据的空间布局
- text_overlay：能确认的屏幕大字；看不清写“不可确认”
- transition：相对上一格是稳定、切镜、缩放、录屏切入、卡片变化中的哪一种
- attention_device：大标题、大数字、对比、流程、清单、证据窗、规则卡、纯口播中的一种
只返回JSON：{{"frames":[{{"index":1,"visual":"","layout":"","text_overlay":"","transition":"","attention_device":""}}]}}
""".strip()
    result = _ollama_chat(model, prompt, image_path=Path(sheet["path"]))
    output: dict[int, dict[str, str]] = {}
    for item in result.get("frames", []):
        if not isinstance(item, dict):
            continue
        try:
            index = int(item.get("index"))
        except (TypeError, ValueError):
            continue
        output[index] = {
            key: str(item.get(key) or "").strip()
            for key in ("visual", "layout", "text_overlay", "transition", "attention_device")
        }
    return output


def _fallback_summary(timeline: list[dict[str, Any]], transcript: str) -> dict[str, Any]:
    roles = Counter(str(item["content_role"]) for item in timeline)
    visual_modes = Counter(str(item["attention_device"]) for item in timeline)
    first = next((item for item in timeline if item.get("spoken_text")), timeline[0] if timeline else {})
    return {
        "hook": str(first.get("spoken_text") or transcript[:80] or "开头直接进入主题"),
        "content_structure": [item for item, _ in roles.most_common(5)],
        "talking_points": [
            str(item.get("spoken_text"))
            for item in timeline
            if item.get("spoken_text") and item.get("content_role") in {"反转/判断", "方法/步骤", "证据/数字"}
        ][:8],
        "rhetoric": ["先给继续观看理由", "一句话一个信息点", "结尾保留单一行动"],
        "visual_patterns": [item for item, _ in visual_modes.most_common(6)],
        "reusable_rules": [
            "只复用结构和节奏，不复制对方原话与画面",
            "每2–3秒变化一次信息表达形式，真人主体可保持稳定",
            "标题用于解释和扩展口播，不做字幕复读机",
            "证据画面必须卡住当前语义并确认授权",
        ],
        "risk_notes": ["视觉模型结果需在成片审核时人工复核", "不可把对标案例改写成自己的真实凭证"],
    }


def _deep_summary(
    model: str | None,
    timeline: list[dict[str, Any]],
    transcript: str,
) -> tuple[dict[str, Any], str]:
    fallback = _fallback_summary(timeline, transcript)
    if not model:
        return fallback, "rules"
    compressed = [
        {
            "time": f"{item['start']:.1f}-{item['end']:.1f}",
            "spoken": item["spoken_text"][:110],
            "visual": item["visual"][:110],
            "role": item["content_role"],
            "device": item["attention_device"],
        }
        for item in timeline[:120]
    ]
    prompt = f"""
你是短视频爆款结构分析师。根据逐字稿与2.5秒画面时间轴做深度总结，只学习结构，不复制原稿。
完整逐字稿：{transcript[:10000]}
时间轴：{json.dumps(compressed, ensure_ascii=False)}

只返回JSON，字段：
hook（开头为何让人停留）、content_structure（阶段结构数组）、talking_points（核心要点数组）、
rhetoric（钩子与话术机制数组）、visual_patterns（视觉节奏数组）、reusable_rules（可迁移规则数组）、
risk_notes（不能照搬或需人工判断的事项数组）。
""".strip()
    try:
        generated = _ollama_chat(model, prompt, timeout=300)
        summary = dict(fallback)
        for key in summary:
            value = generated.get(key)
            if isinstance(value, str) and value.strip():
                summary[key] = value.strip()
            elif isinstance(value, list) and value:
                summary[key] = [str(item).strip() for item in value if str(item).strip()][:12]
        return summary, f"ollama:{model}"
    except Exception:
        return fallback, "rules"


def analyze_benchmark_video(
    video: Path,
    segments: list[dict[str, Any]],
    work_dir: Path,
    *,
    interval_seconds: float = DEFAULT_INTERVAL_SECONDS,
    progress_callback: Callable[[int, int], None] | None = None,
) -> dict[str, Any]:
    duration = media_duration(probe_media(video))
    scratch = work_dir / "benchmark-visual-scratch"
    frame_dir = scratch / "frames"
    sheet_dir = scratch / "sheets"
    transcript = "".join(str(item.get("text") or "").strip() for item in segments)
    models = _ollama_models()
    vision_model = _vision_model(models)
    try:
        frames = _extract_frames(video, frame_dir, interval_seconds)
        metrics = _frame_metrics(frames)
        sheets = _contact_sheets(frames, sheet_dir, interval_seconds)
        vision: dict[int, dict[str, str]] = {}
        for index, sheet in enumerate(sheets, start=1):
            if progress_callback:
                progress_callback(index, len(sheets))
            if not vision_model:
                continue
            try:
                vision.update(_vision_sheet_analysis(vision_model, sheet))
            except Exception:
                continue

        timeline: list[dict[str, Any]] = []
        total = len(frames)
        for offset, _ in enumerate(frames):
            start = round(offset * interval_seconds, 2)
            end = round(min(duration, start + interval_seconds), 2)
            visible = vision.get(offset + 1, {})
            metric = metrics[offset]
            scene_change = metric["scene_change"]
            fallback_visual = (
                "画面明显切换，需核对新画面承担的信息功能"
                if scene_change >= 28
                else "画面主体相对稳定，信息变化主要来自口播或包装层"
            )
            timeline.append(
                {
                    "index": offset + 1,
                    "start": start,
                    "end": end,
                    "spoken_text": _spoken_text(segments, start, end),
                    "content_role": _content_role(_spoken_text(segments, start, end), offset, total),
                    "visual": visible.get("visual") or fallback_visual,
                    "layout": visible.get("layout") or "待人工复核",
                    "screen_text": visible.get("text_overlay") or "不可确认",
                    "transition": visible.get("transition") or ("切镜" if scene_change >= 28 else "稳定"),
                    "attention_device": visible.get("attention_device") or ("证据窗" if scene_change >= 28 else "纯口播"),
                    "scene_change_score": scene_change,
                    "brightness": metric["brightness"],
                }
            )

        summary, summary_provider = _deep_summary(_text_model(models), timeline, transcript)
        return {
            "version": 1,
            "status": "analyzed",
            "scope": "完整逐字稿 + 每2.5秒低清抽帧分析；不把对标视频作为可复用素材",
            "duration_seconds": round(duration, 2),
            "interval_seconds": interval_seconds,
            "frame_count": len(frames),
            "transcript": {"text": transcript, "segments": segments},
            "timeline": timeline,
            "summary": summary,
            "providers": {
                "vision": f"ollama:{vision_model}" if vision_model else "frame-metrics",
                "summary": summary_provider,
            },
            "cache_policy": {
                "source": "360p临时分析缓存",
                "persist_video": False,
                "cleanup": "逐字稿与分析JSON写入任务；源视频、抽帧和联系表分析完成后删除",
            },
        }
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
