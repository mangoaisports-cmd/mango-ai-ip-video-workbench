from __future__ import annotations

import json
import math
import platform
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Sequence

import numpy as np
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps

from .runtime_paths import resolve_runtime_paths
from .runtime_settings import resolve_runtime_settings

RUNTIME_PATHS = resolve_runtime_paths()
RUNTIME_SETTINGS = resolve_runtime_settings(paths=RUNTIME_PATHS)
FFMPEG = str(RUNTIME_SETTINGS.ffmpeg_bin or shutil.which("ffmpeg") or "")
ROOT = RUNTIME_PATHS.source_root
FACE_SCORE_SOURCE = ROOT / "scripts" / "face_aesthetic_score.swift"
FACE_SCORE_BIN = RUNTIME_PATHS.bin_root / "face-aesthetic-score-v2"
PERSON_SEGMENTATION_SOURCE = ROOT / "scripts" / "person_segmentation.swift"
PERSON_SEGMENTATION_BIN = RUNTIME_PATHS.bin_root / "person-segmentation"
WIDTH = 1080
HEIGHT = 1440
VERTICAL_HEIGHT = 1920
PUBLICATION_NEGATIVE_PATTERNS = ("一键重启人生", "人生重启", "一键躺赢")

FONT_CANDIDATES = [
    *RUNTIME_SETTINGS.cover_font_paths,
    Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"),
    Path("/usr/share/fonts/opentype/noto/NotoSansCJKsc-Bold.otf"),
    Path("/System/Library/Fonts/PingFang.ttc"),
]

STYLES = (
    {
        "id": "mango_punch",
        "label": "冲突主封面",
        "accent": (255, 104, 47),
        "accent_2": (255, 210, 92),
        "tag": "家长先看",
        "reason": "冲突短句前置，适合信息流首屏停留",
    },
    {
        "id": "editorial_question",
        "label": "提问备选",
        "accent": (255, 221, 164),
        "accent_2": (255, 111, 61),
        "tag": "别被工具带着跑",
        "reason": "直接提问，适合评论与讨论",
    },
    {
        "id": "neon_answer",
        "label": "答案备选",
        "accent": (87, 230, 174),
        "accent_2": (255, 191, 71),
        "tag": "AI时代能力清单",
        "reason": "结果词突出，适合收藏与私信承接",
    },
)


def _font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for candidate in FONT_CANDIDATES:
        if candidate.is_file():
            try:
                return ImageFont.truetype(str(candidate), size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def _clean_text(value: str) -> str:
    value = re.sub(r"[#@]\S+", "", str(value or ""))
    value = re.sub(r"[，。！？、,.!?：:；;\s]+", "", value)
    return value.strip()


def _short_lines(value: str, *, target: int = 7, max_lines: int = 3) -> list[str]:
    text = _clean_text(value)
    if not text:
        return ["这件事", "家长要", "先看懂"]
    if len(text) <= target:
        return [text]
    lines: list[str] = []
    while text and len(lines) < max_lines:
        remaining_slots = max_lines - len(lines)
        take = min(target, max(3, math.ceil(len(text) / remaining_slots)))
        lines.append(text[:take])
        text = text[take:]
    if text:
        lines[-1] = (lines[-1] + text)[: target + 2]
    return lines


def suggest_cover_hooks(title: str, hook: str = "") -> list[str]:
    safe_title = str(title or "")
    safe_hook = str(hook or "")
    for pattern in PUBLICATION_NEGATIVE_PATTERNS:
        safe_title = safe_title.replace(pattern, "")
        safe_hook = safe_hook.replace(pattern, "")
    combined = f"{safe_title}{safe_hook}"
    lower_combined = combined.lower()
    has_codex = "codex" in lower_combined
    result_signal = next(
        (
            signal
            for signal in ("真实工作流", "工作流", "真实截图", "截图", "付款", "AI作品", "作品", "真实结果", "结果")
            if signal.lower() in lower_combined
        ),
        "",
    )
    if has_codex or result_signal:
        tool = "Codex" if has_codex else "AI"
        result = result_signal or "具体结果"
        return [
            f"家长先看｜{tool}{result}",
            f"孩子用AI｜先看{result}",
            f"别焦虑｜先核对{result}",
        ]
    if "孩子" in combined and any(word in combined for word in ("模型", "GPT", "工具", "AI")):
        return [
            "模型越强｜孩子越要会判断",
            "别急着教孩子｜追新模型",
            "AI时代｜孩子真正要练什么？",
        ]
    primary = _clean_text(safe_title)[:18] or _clean_text(safe_hook)[:18] or "一个判断改变结果"
    return [
        primary,
        (_clean_text(safe_hook)[:16] or f"别急着做｜{primary[:8]}"),
        f"真正要解决的｜不是{primary[:7]}",
    ]


def _extract_frame(video: Path, output: Path, seconds: float) -> None:
    subprocess.run(
        [
            FFMPEG,
            "-y",
            "-v",
            "error",
            "-ss",
            f"{seconds:.3f}",
            "-i",
            str(video),
            "-frames:v",
            "1",
            "-q:v",
            "2",
            str(output),
        ],
        check=True,
    )


def _portrait_score(image: Image.Image) -> float:
    gray = np.asarray(image.convert("L"), dtype=np.float32)
    height, width = gray.shape
    face_band = gray[int(height * 0.06) : int(height * 0.64), int(width * 0.13) : int(width * 0.87)]
    sharpness = float(np.diff(face_band, axis=0).var() + np.diff(face_band, axis=1).var())
    exposure_penalty = abs(float(face_band.mean()) - 105.0) * 1.4
    return round(sharpness - exposure_penalty, 3)


def _ensure_face_scorer() -> Path | None:
    if platform.system() != "Darwin" or not FACE_SCORE_SOURCE.is_file():
        return None
    compiler = shutil.which("swiftc") or "/usr/bin/swiftc"
    if not Path(compiler).is_file():
        return None
    needs_build = not FACE_SCORE_BIN.is_file() or (
        FACE_SCORE_SOURCE.stat().st_mtime > FACE_SCORE_BIN.stat().st_mtime
    )
    if needs_build:
        FACE_SCORE_BIN.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                compiler,
                "-O",
                "-framework",
                "Vision",
                "-framework",
                "Foundation",
                str(FACE_SCORE_SOURCE),
                "-o",
                str(FACE_SCORE_BIN),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    return FACE_SCORE_BIN


def _expression_scores(frames: list[Path]) -> list[dict[str, Any]]:
    scorer = _ensure_face_scorer()
    if scorer is None or not frames:
        return []
    result = subprocess.run(
        [str(scorer), *(str(frame) for frame in frames)],
        check=True,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    payload = json.loads(result.stdout)
    return [item for item in payload if item.get("detected")]


def _select_diverse_frames(
    candidates: list[dict[str, Any]],
    *,
    count: int = 3,
    minimum_gap: float = 0.8,
) -> list[dict[str, Any]]:
    selected: list[dict[str, Any]] = []
    for candidate in sorted(candidates, key=lambda item: item["score"], reverse=True):
        if all(abs(candidate["time"] - item["time"]) >= minimum_gap for item in selected):
            selected.append(candidate)
        if len(selected) >= count:
            break
    return selected


def expression_passes(item: dict[str, Any], *, require_hand: bool = True) -> bool:
    mouth_value = item.get("mouthOpenRatio")
    mouth = float(mouth_value if mouth_value is not None else 1)
    left_eye = float(item.get("leftEyeOpenRatio") or 0)
    right_eye = float(item.get("rightEyeOpenRatio") or 0)
    return (
        float(item.get("confidence") or 0) >= 0.85
        and 0.035 <= mouth <= 0.20
        and min(left_eye, right_eye) >= 0.18
        and float(item.get("roll") or 0) <= 0.28
        and float(item.get("yaw") or 0) <= 0.32
        and float(item.get("gazeScore") or 0) >= 0.42
        and (not require_hand or bool(item.get("handDetected")))
    )


def choose_portrait_frames(video: Path, work_dir: Path) -> list[dict[str, Any]]:
    candidate_times = (0.7, 1.5, 3.4, 6.9)
    work_dir.mkdir(parents=True, exist_ok=True)
    scan_pattern = work_dir / "scan-%05d.jpg"
    try:
        subprocess.run(
            [
                FFMPEG,
                "-y",
                "-v",
                "error",
                "-i",
                str(video),
                "-t",
                "90",
                "-vf",
                "fps=10,scale=360:640",
                "-q:v",
                "4",
                str(scan_pattern),
            ],
            check=True,
        )
        scan_frames = sorted(work_dir.glob("scan-*.jpg"))
        expression = _expression_scores(scan_frames)
        strict_scored: list[dict[str, Any]] = []
        relaxed_scored: list[dict[str, Any]] = []
        for item in expression:
            frame_path = Path(str(item["path"]))
            match = re.search(r"scan-(\d+)\.jpg$", frame_path.name)
            if not match:
                continue
            timestamp = (int(match.group(1)) - 1) / 10.0
            mouth = float(item.get("mouthOpenRatio") or 1)
            left_eye = float(item.get("leftEyeOpenRatio") or 0)
            right_eye = float(item.get("rightEyeOpenRatio") or 0)
            if not expression_passes(item, require_hand=False):
                continue
            with Image.open(frame_path) as image:
                clarity = _portrait_score(image)
            face_area = float(item.get("faceArea") or 0)
            candidate = {
                "scan_path": frame_path,
                "time": timestamp,
                "score": round(
                    float(item.get("aestheticScore") or 0)
                    + clarity * 0.08
                    + face_area * 100,
                    3,
                ),
                "mouth_open_ratio": round(mouth, 4),
                "eye_open_ratio": round((left_eye + right_eye) / 2, 4),
                "face_area": round(face_area, 4),
                "face_center_x": round(float(item.get("faceCenterX") or 0.5), 4),
                "eye_line_y": round(float(item.get("eyeLineY") or 0.38), 4),
                "gaze_score": round(float(item.get("gazeScore") or 0), 4),
                "hand_detected": bool(item.get("handDetected")),
                "hand_confidence": round(float(item.get("handConfidence") or 0), 4),
                "hand_area": round(float(item.get("handArea") or 0), 4),
                "hand_center_x": round(float(item.get("handCenterX") or 0), 4),
                "hand_center_y": round(float(item.get("handCenterY") or 0), 4),
            }
            if expression_passes(item, require_hand=True):
                candidate["expression_gate"] = "emotion_gaze_hand_passed"
                strict_scored.append(candidate)
            else:
                candidate["score"] = round(float(candidate["score"]) - 90, 3)
                candidate["expression_gate"] = "fallback_no_hand"
                relaxed_scored.append(candidate)
        selected = _select_diverse_frames(strict_scored or relaxed_scored)
        if selected:
            candidates: list[dict[str, Any]] = []
            for index, item in enumerate(selected, start=1):
                path = work_dir / f"candidate-{index:02d}.jpg"
                _extract_frame(video, path, item["time"])
                candidates.append({**item, "path": path})
            return candidates
    except (OSError, subprocess.CalledProcessError, json.JSONDecodeError):
        pass

    candidates = []
    for index, seconds in enumerate(candidate_times, start=1):
        path = work_dir / f"candidate-{index:02d}.jpg"
        try:
            _extract_frame(video, path, seconds)
            with Image.open(path) as image:
                score = _portrait_score(image)
            candidates.append(
                {
                    "path": path,
                    "time": seconds,
                    "score": score,
                    "expression_gate": "fallback_unverified",
                }
            )
        except (OSError, subprocess.CalledProcessError):
            path.unlink(missing_ok=True)
    if not candidates:
        raise RuntimeError("无法从真人原片提取封面候选帧")
    return sorted(candidates, key=lambda item: item["score"], reverse=True)


def _ensure_person_segmenter() -> Path | None:
    # 封面任务中禁止临时编译：Swift/CoreImage 首次编译可能阻塞数分钟。
    # 预编译器存在时自动使用，否则稳定降级为本地焦点遮罩。
    if platform.system() != "Darwin" or not PERSON_SEGMENTATION_BIN.is_file():
        return None
    return PERSON_SEGMENTATION_BIN


def _person_mask(frame: Path, output: Path) -> Path | None:
    try:
        segmenter = _ensure_person_segmenter()
        if segmenter is None:
            return None
        subprocess.run(
            [str(segmenter), str(frame), str(output)],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return output if output.is_file() and output.stat().st_size else None
    except (OSError, subprocess.CalledProcessError):
        output.unlink(missing_ok=True)
        return None


def _anchored_crop_box(
    image: Image.Image,
    frame_meta: dict[str, Any],
    output_size: tuple[int, int],
) -> tuple[int, int, int, int]:
    target_ratio = output_size[0] / output_size[1]
    source_ratio = image.width / image.height
    if source_ratio > target_ratio:
        crop_height = image.height
        crop_width = int(round(crop_height * target_ratio))
    else:
        crop_width = image.width
        crop_height = int(round(crop_width / target_ratio))
    face_x = float(frame_meta.get("face_center_x") or 0.5) * image.width
    eye_y = float(frame_meta.get("eye_line_y") or 0.38) * image.height
    left = int(round(face_x - crop_width * 0.55))
    top = int(round(eye_y - crop_height * 0.375))
    left = max(0, min(left, image.width - crop_width))
    top = max(0, min(top, image.height - crop_height))
    return left, top, left + crop_width, top + crop_height


def _warm_commercial_enhance(image: Image.Image) -> Image.Image:
    image = ImageEnhance.Brightness(image.convert("RGB")).enhance(1.035)
    image = ImageEnhance.Contrast(image).enhance(1.18)
    image = ImageEnhance.Color(image).enhance(1.17)
    image = ImageEnhance.Sharpness(image).enhance(1.32)
    array = np.asarray(image, dtype=np.float32)
    array[..., 0] *= 1.035
    array[..., 1] *= 1.005
    array[..., 2] *= 0.955
    return Image.fromarray(np.clip(array, 0, 255).astype(np.uint8))


def _fallback_focus_mask(size: tuple[int, int], frame_meta: dict[str, Any]) -> Image.Image:
    width, height = size
    mask = Image.new("L", size, 0)
    draw = ImageDraw.Draw(mask)
    face_x = int(width * 0.55)
    eye_y = int(height * 0.375)
    draw.ellipse(
        (face_x - int(width * 0.19), eye_y - int(height * 0.15), face_x + int(width * 0.19), eye_y + int(height * 0.18)),
        fill=255,
    )
    draw.rounded_rectangle(
        (int(width * 0.23), int(height * 0.32), int(width * 0.92), int(height * 1.08)),
        radius=int(width * 0.24),
        fill=255,
    )
    if frame_meta.get("hand_detected"):
        hand_x = int(float(frame_meta.get("hand_center_x") or 0.5) * width)
        hand_y = int(float(frame_meta.get("hand_center_y") or 0.55) * height)
        radius = int(width * 0.13)
        draw.ellipse((hand_x - radius, hand_y - radius, hand_x + radius, hand_y + radius), fill=255)
    return mask.filter(ImageFilter.GaussianBlur(max(8, int(width * 0.025))))


def _vignette(size: tuple[int, int]) -> Image.Image:
    width, height = size
    yy, xx = np.mgrid[0:height, 0:width]
    nx = np.abs(xx - width / 2) / (width / 2)
    ny = np.abs(yy - height / 2) / (height / 2)
    edge = np.clip((nx**2 + ny**2 - 0.42) / 0.95, 0, 1)
    alpha = (edge * 128).astype(np.uint8)
    rgba = np.zeros((height, width, 4), dtype=np.uint8)
    rgba[..., :3] = (3, 5, 9)
    rgba[..., 3] = alpha
    return Image.fromarray(rgba)


def _cover_base(
    image: Image.Image,
    frame_meta: dict[str, Any],
    output_size: tuple[int, int],
    accent: tuple[int, int, int],
    person_mask: Image.Image | None = None,
) -> Image.Image:
    crop_box = _anchored_crop_box(image, frame_meta, output_size)
    subject = _warm_commercial_enhance(image.crop(crop_box).resize(output_size, Image.Resampling.LANCZOS))
    background = ImageEnhance.Brightness(
        subject.filter(ImageFilter.GaussianBlur(max(18, int(output_size[0] * 0.022))))
    ).enhance(0.76)
    if person_mask is not None:
        focus = person_mask.convert("L").crop(crop_box).resize(output_size, Image.Resampling.LANCZOS)
        focus = ImageEnhance.Contrast(focus).enhance(1.35).filter(ImageFilter.GaussianBlur(4))
    else:
        focus = _fallback_focus_mask(output_size, frame_meta)
    base = Image.composite(subject, background, focus).convert("RGBA")
    edge_glow = Image.new("RGBA", output_size, (0, 0, 0, 0))
    glow_draw = ImageDraw.Draw(edge_glow)
    glow_draw.ellipse(
        (-int(output_size[0] * 0.28), int(output_size[1] * 0.50), int(output_size[0] * 0.72), int(output_size[1] * 1.08)),
        fill=(*accent, 66),
    )
    base = Image.alpha_composite(base, edge_glow.filter(ImageFilter.GaussianBlur(int(output_size[0] * 0.10))))
    return Image.alpha_composite(base, _vignette(output_size))


def _fit_font(draw: ImageDraw.ImageDraw, text: str, max_width: int, start: int, minimum: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for size in range(start, minimum - 1, -2):
        font = _font(size)
        if draw.textbbox((0, 0), text, font=font, stroke_width=3)[2] <= max_width:
            return font
    return _font(minimum)


def _split_cover_titles(hook: str) -> tuple[str, str]:
    parts = [part.strip() for part in re.split(r"[｜|/]", hook) if part.strip()]
    if len(parts) >= 2:
        return parts[0][:11], parts[1][:12]
    text = _clean_text(hook)
    split_at = max(3, min(7, len(text) // 2))
    return (text[:split_at] or "先看重点", text[split_at : split_at + 12] or "一条讲清")


def _sticker_tags(title: str, hook: str) -> list[str]:
    combined = f"{title}{hook}"
    if "封面" in combined:
        return ["自动总结亮点", "照片直接生成", "字体贴纸自定义", "！不用设计基础"]
    if ("孩子" in combined or "家长" in combined) and "AI" in combined:
        return ["家长先看重点", "判断比工具重要", "真实经营视角", "！不用追新模型"]
    return ["自动提炼亮点", "真人原片生成", "标题贴纸自适应", "！不需要设计基础"]


def _side_callout(title: str, hook: str) -> str:
    combined = f"{title}{hook}"
    if "封面" in combined or "生成" in combined:
        return "甩给它就行"
    if "孩子" in combined or "家长" in combined:
        return "这一句最关键"
    return "重点看这里"


def _draw_arrow(draw: ImageDraw.ImageDraw, start: tuple[int, int], end: tuple[int, int], color: tuple[int, int, int, int], width: int) -> None:
    draw.line((start, end), fill=color, width=width)
    angle = math.atan2(end[1] - start[1], end[0] - start[0])
    length = width * 3.2
    left = (int(end[0] - length * math.cos(angle - 0.62)), int(end[1] - length * math.sin(angle - 0.62)))
    right = (int(end[0] - length * math.cos(angle + 0.62)), int(end[1] - length * math.sin(angle + 0.62)))
    draw.polygon((end, left, right), fill=color)


def _draw_cover(
    base: Image.Image,
    output: Path,
    hook: str,
    title: str,
    style: dict[str, Any],
    index: int,
) -> None:
    canvas = base.copy().convert("RGBA")
    draw = ImageDraw.Draw(canvas)
    accent = tuple(style["accent"])
    accent_2 = tuple(style["accent_2"])
    width, height = canvas.size
    top_title, bottom_title = _split_cover_titles(hook)

    top_shadow_y = int(height * 0.035)
    top_font = _fit_font(draw, top_title, int(width * 0.82), int(width * 0.094), int(width * 0.060))
    top_box = draw.textbbox((0, 0), top_title, font=top_font, stroke_width=4)
    top_x = (width - (top_box[2] - top_box[0])) // 2
    draw.text((top_x + 5, top_shadow_y + 7), top_title, font=top_font, fill=(0, 0, 0, 190), stroke_width=5, stroke_fill=(0, 0, 0, 210))
    draw.text((top_x, top_shadow_y), top_title, font=top_font, fill=(255, 255, 255, 255), stroke_width=3, stroke_fill=(8, 10, 14, 225))
    draw.rounded_rectangle(
        (int(width * 0.05), int(height * 0.13), int(width * 0.25), int(height * 0.165)),
        radius=int(width * 0.018),
        fill=(*accent, 242),
    )
    draw.text((int(width * 0.072), int(height * 0.137)), str(style["tag"]), font=_font(int(width * 0.027)), fill=(8, 10, 14, 255))
    draw.text((int(width * 0.77), int(height * 0.14)), "MANGO AI", font=_font(int(width * 0.026)), fill=(255, 255, 255, 220))

    icon_size = int(width * 0.088)
    icon_gap = int(width * 0.018)
    icon_left = int(width * 0.045)
    icon_top = int(height * 0.42)
    for icon_index, glyph in enumerate(("AI", "播", "字", "图")):
        col, row = icon_index % 2, icon_index // 2
        x = icon_left + col * (icon_size + icon_gap)
        y = icon_top + row * (icon_size + icon_gap)
        draw.rounded_rectangle((x, y, x + icon_size, y + icon_size), radius=int(icon_size * 0.22), fill=(11, 15, 23, 218), outline=(*accent_2, 230), width=3)
        glyph_font = _fit_font(draw, glyph, int(icon_size * 0.72), int(icon_size * 0.38), int(icon_size * 0.25))
        box = draw.textbbox((0, 0), glyph, font=glyph_font)
        draw.text((x + (icon_size - (box[2] - box[0])) // 2, y + (icon_size - (box[3] - box[1])) // 2 - box[1]), glyph, font=glyph_font, fill=(255, 255, 255, 255))

    tags = _sticker_tags(title, hook)
    tag_y = int(height * 0.60)
    for tag_index, tag in enumerate(tags):
        tag_font = _font(int(width * 0.025))
        box = draw.textbbox((0, 0), tag, font=tag_font)
        tag_width = min(int(width * 0.42), box[2] - box[0] + int(width * 0.055))
        x = int(width * 0.045) + (tag_index % 2) * int(width * 0.29)
        y = tag_y + (tag_index // 2) * int(height * 0.052)
        draw.rounded_rectangle((x, y, x + tag_width, y + int(height * 0.038)), radius=int(height * 0.018), fill=(8, 11, 18, 215), outline=(*accent, 220), width=2)
        draw.text((x + int(width * 0.022), y + int(height * 0.006)), tag, font=tag_font, fill=(255, 255, 255, 240))

    bang_layer = Image.new("RGBA", (int(width * 0.26), int(width * 0.22)), (0, 0, 0, 0))
    bang_draw = ImageDraw.Draw(bang_layer)
    bang_draw.text((0, 0), "!!", font=_font(int(width * 0.15)), fill=(*accent_2, 255), stroke_width=5, stroke_fill=(10, 12, 18, 225))
    bang_layer = bang_layer.rotate(13, resample=Image.Resampling.BICUBIC, expand=True)
    canvas.alpha_composite(bang_layer, (int(width * 0.75), int(height * 0.17)))

    thumb_width, thumb_height = int(width * 0.26), int(height * 0.15)
    thumbnail = ImageOps.fit(base.convert("RGB"), (thumb_width, thumb_height), method=Image.Resampling.LANCZOS)
    thumb_card = Image.new("RGBA", (thumb_width + 16, thumb_height + 16), (255, 255, 255, 245))
    thumb_card.alpha_composite(thumbnail.convert("RGBA"), (8, 8))
    thumb_card = thumb_card.rotate(-5, resample=Image.Resampling.BICUBIC, expand=True)
    thumb_x, thumb_y = int(width * 0.70), int(height * 0.46)
    canvas.alpha_composite(thumb_card, (thumb_x, thumb_y))
    draw = ImageDraw.Draw(canvas)
    _draw_arrow(draw, (thumb_x + int(thumb_width * 0.48), thumb_y + thumb_height + 24), (int(width * 0.61), int(height * 0.62)), (*accent_2, 255), max(8, int(width * 0.011)))
    draw.text((int(width * 0.70), int(height * 0.64)), _side_callout(title, hook), font=_font(int(width * 0.032)), fill=(255, 255, 255, 245), stroke_width=2, stroke_fill=(5, 7, 11, 220))

    floor = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    floor_array = np.zeros((height, width, 4), dtype=np.uint8)
    start_y = int(height * 0.68)
    alpha = np.linspace(0, 232, height - start_y, dtype=np.uint8)
    floor_array[start_y:, :, :3] = (4, 6, 10)
    floor_array[start_y:, :, 3] = alpha[:, None]
    floor = Image.fromarray(floor_array)
    canvas = Image.alpha_composite(canvas, floor)
    draw = ImageDraw.Draw(canvas)
    bottom_lines = _short_lines(bottom_title, target=7, max_lines=2)
    bottom_y = int(height * 0.73)
    for line_index, line in enumerate(bottom_lines):
        bottom_font = _fit_font(draw, line, int(width * 0.90), int(width * (0.145 if line_index == len(bottom_lines) - 1 else 0.125)), int(width * 0.085))
        box = draw.textbbox((0, 0), line, font=bottom_font, stroke_width=5)
        x = (width - (box[2] - box[0])) // 2
        fill = (*accent_2, 255) if line_index == len(bottom_lines) - 1 else (255, 255, 255, 255)
        draw.text((x + 6, bottom_y + 8), line, font=bottom_font, fill=(0, 0, 0, 210), stroke_width=7, stroke_fill=(0, 0, 0, 220))
        draw.text((x, bottom_y), line, font=bottom_font, fill=fill, stroke_width=4, stroke_fill=(6, 8, 12, 235))
        bottom_y += int(getattr(bottom_font, "size", int(width * 0.09)) * 1.06)
    draw.text((int(width * 0.05), int(height * 0.955)), f"真实本人原片 · HYPERFRAMES COVER V2  /  0{index}", font=_font(int(width * 0.024)), fill=(255, 255, 255, 165))
    canvas.convert("RGB").save(output, "JPEG", quality=94, optimize=True)


def _write_landscape_cover(portrait: Path, output: Path) -> None:
    with Image.open(portrait) as image:
        image = image.convert("RGB")
        background = ImageOps.fit(image, (960, 720), method=Image.Resampling.LANCZOS)
        background = ImageEnhance.Brightness(background.filter(ImageFilter.GaussianBlur(28))).enhance(0.42)
        foreground = image.resize((540, 720), Image.Resampling.LANCZOS)
        background.paste(foreground, ((960 - 540) // 2, 0))
        background.save(output, "JPEG", quality=93, optimize=True)


def generate_viral_covers(
    video: Path,
    output_dir: Path,
    *,
    title: str,
    hook: str = "",
    suggested_hooks: Sequence[str] | None = None,
) -> dict[str, Any]:
    output_dir.mkdir(parents=True, exist_ok=True)
    work_dir = output_dir / ".cover-candidates"
    frames = choose_portrait_frames(video, work_dir)
    primary_frame = frames[0]
    person_mask_path = _person_mask(primary_frame["path"], work_dir / "person-mask.png")
    hooks = list(suggested_hooks or suggest_cover_hooks(title, hook))[:3]
    while len(hooks) < 3:
        hooks.append(hooks[-1] if hooks else title)

    variants: list[dict[str, Any]] = []
    with Image.open(primary_frame["path"]) as raw_source:
        source = ImageOps.exif_transpose(raw_source).convert("RGB")
        mask: Image.Image | None = None
        if person_mask_path:
            with Image.open(person_mask_path) as raw_mask:
                mask = ImageOps.exif_transpose(raw_mask).convert("L")
        enhanced_master = _cover_base(
            source,
            primary_frame,
            (WIDTH, VERTICAL_HEIGHT),
            tuple(STYLES[0]["accent"]),
            mask,
        )
        enhanced_master.convert("RGB").save(output_dir / "enhanced-frame.jpg", "JPEG", quality=95, optimize=True)
        for index, (style, text) in enumerate(zip(STYLES, hooks), start=1):
            filename = f"cover-{index:02d}.jpg"
            vertical_filename = f"cover-vertical-{index:02d}.jpg"
            # 三个版本只比较标题与视觉语言，不拿不同表情干扰个人形象判断。
            portrait_base = _cover_base(
                source,
                primary_frame,
                (WIDTH, HEIGHT),
                tuple(style["accent"]),
                mask,
            )
            vertical_base = _cover_base(
                source,
                primary_frame,
                (WIDTH, VERTICAL_HEIGHT),
                tuple(style["accent"]),
                mask,
            )
            _draw_cover(portrait_base, output_dir / filename, text, title, style, index)
            _draw_cover(vertical_base, output_dir / vertical_filename, text, title, style, index)
            variants.append(
                {
                    "rank": index,
                    "filename": filename,
                    "vertical_filename": vertical_filename,
                    "hook": text,
                    "top_title": _split_cover_titles(text)[0],
                    "bottom_title": _split_cover_titles(text)[1],
                    "tag_texts": _sticker_tags(title, text),
                    "style": style["id"],
                    "label": style["label"],
                    "reason": style["reason"],
                    "source_time": primary_frame["time"],
                    "frame_score": primary_frame["score"],
                    "expression_gate": primary_frame.get("expression_gate", "unknown"),
                    "mouth_open_ratio": primary_frame.get("mouth_open_ratio"),
                    "eye_open_ratio": primary_frame.get("eye_open_ratio"),
                    "gaze_score": primary_frame.get("gaze_score"),
                    "hand_detected": bool(primary_frame.get("hand_detected")),
                    "hand_confidence": primary_frame.get("hand_confidence"),
                    "eye_line_target": "37.5%",
                    "subject_position": "55% 37.5%",
                    "selected": index == 1,
                }
            )

    shutil.copy2(output_dir / variants[0]["filename"], output_dir / "cover.jpg")
    shutil.copy2(output_dir / variants[0]["vertical_filename"], output_dir / "cover-vertical.jpg")
    _write_landscape_cover(output_dir / "cover.jpg", output_dir / "cover-landscape.jpg")
    manifest = {
        "version": 2,
        "mode": "auto_viral_cover_v2",
        "selected_filename": variants[0]["filename"],
        "publish_filename": "cover.jpg",
        "vertical_filename": "cover-vertical.jpg",
        "enhanced_frame_filename": "enhanced-frame.jpg",
        "publish_landscape_filename": "cover-landscape.jpg",
        "publish_aspect": "9:16 master + 3:4 portrait + 4:3 landscape",
        "selection_rule": "优先选择嘴巴微张、眼神近似直视、面部活跃且带手势的帧；双眼线固定在画面顶部37.5%，没有合格手势时明确标记复核",
        "quality_gate": "passed" if primary_frame.get("expression_gate") == "emotion_gaze_hand_passed" else "needs_review",
        "person_separation": "apple_vision" if person_mask_path else "local_focus_fallback",
        "generative_face_redraw": False,
        "variants": variants,
    }
    (output_dir / "cover_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    shutil.rmtree(work_dir, ignore_errors=True)
    return manifest


def select_viral_cover(job_dir: Path, filename: str) -> dict[str, Any]:
    manifest_path = job_dir / "cover_manifest.json"
    if not manifest_path.is_file():
        raise ValueError("当前任务还没有网感封面")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    allowed = {item["filename"] for item in manifest.get("variants", [])}
    if filename not in allowed:
        raise ValueError("封面候选不存在")
    selected = job_dir / filename
    if not selected.is_file():
        raise ValueError("封面文件已丢失")
    shutil.copy2(selected, job_dir / "cover.jpg")
    selected_variant = next(
        (item for item in manifest.get("variants", []) if item.get("filename") == filename),
        {},
    )
    vertical_filename = str(selected_variant.get("vertical_filename") or "")
    vertical = job_dir / vertical_filename if vertical_filename else None
    if vertical and vertical.is_file():
        shutil.copy2(vertical, job_dir / "cover-vertical.jpg")
    _write_landscape_cover(job_dir / "cover.jpg", job_dir / "cover-landscape.jpg")
    manifest["selected_filename"] = filename
    for item in manifest.get("variants", []):
        item["selected"] = item.get("filename") == filename
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest
