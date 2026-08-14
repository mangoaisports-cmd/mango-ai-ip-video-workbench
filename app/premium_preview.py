from __future__ import annotations

import argparse
import json
import math
import subprocess
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont

from .viral_cover import generate_viral_covers

from .pipeline import FFMPEG, pick_font, run, wrap_caption


WIDTH = 720
HEIGHT = 1280
FPS = 30
PREVIEW_DURATION = 12.0
THIRTY_SECOND_DURATION = 30.0
FULL_DURATION = 64.407551

GOLD = (255, 214, 104)
ORANGE = (255, 109, 55)
CREAM = (255, 248, 229)
MUTED = (204, 209, 215)
INK = (8, 10, 14)
GREEN = (117, 233, 186)
SUPPORTED_VARIANTS = ("glass", "frameless", "cinematic")


SCENES: tuple[dict[str, Any], ...] = (
    {
        "start": 0.0,
        "end": 3.0,
        "id": "real_question",
        "spoken": "真正要问的是创作者在AI面前",
        "kicker": "THE REAL QUESTION",
        "title": "工具会更新\n表达不会自动升级",
        "explain": "先明确内容目标，再决定用什么",
    },
    {
        "start": 3.0,
        "end": 6.87,
        "id": "ability_chain",
        "spoken": "会不会判断，会不会表达，会不会把想法做出来",
        "kicker": "ABILITY CHAIN",
        "title": "AI负责生成\n创作者负责决定什么值得留下",
        "nodes": ["判断", "表达", "作品"],
    },
    {
        "start": 6.87,
        "end": 9.73,
        "id": "release_signal",
        "spoken": "工具更新很快，先把工作流做稳",
        "kicker": "WORKFLOW SIGNAL",
        "title": "内容工作流",
        "metric": "LOCAL",
        "explain": "工具更新是信号，不是交付标准",
    },
    {
        "start": 9.73,
        "end": 12.0,
        "id": "reframe",
        "spoken": "看到新工具，第一反应不该是立刻全部换掉",
        "kicker": "REFRAME THE REACTION",
        "old": "立刻追新工具",
        "new": "先核对工作流",
        "explain": "从工具焦虑，转向交付判断",
    },
)


THIRTY_SECOND_SCENES: tuple[dict[str, Any], ...] = (
    SCENES[0],
    SCENES[1],
    SCENES[2],
    {
        "start": 9.731563,
        "end": 14.223649,
        "id": "reframe",
        "spoken": "看到新工具，第一反应不该是立刻全部换掉",
        "spoken_segments": [
            {"start": 9.731563, "end": 11.582583, "text": "看到新工具，第一反应不该是"},
            {"start": 11.582583, "end": 14.223649, "text": "立刻全部换掉"},
        ],
        "kicker": "REFRAME THE REACTION",
        "old": "立刻追新工具",
        "new": "先核对工作流",
        "explain": "从工具焦虑，转向交付判断",
    },
    {
        "start": 14.223649,
        "end": 18.248298,
        "id": "proximity",
        "spoken": "我更关心的是AI正在进入创作者的工作流",
        "kicker": "AI ENTERS THE WORKFLOW",
        "title": "AI不再停留在演示里\n它正在进入日常工作",
        "explain": "工具变近，审核和表达要提前",
    },
    {
        "start": 18.248298,
        "end": 26.001133,
        "id": "touchpoints",
        "spoken": "脚本、素材、剪辑和发布都需要核对",
        "spoken_segments": [
            {"start": 18.248298, "end": 20.499772, "text": "脚本先核对事实"},
            {"start": 20.499772, "end": 22.012652, "text": "素材先确认授权"},
            {"start": 22.015418, "end": 24.286575, "text": "剪辑先匹配表达"},
            {"start": 24.286575, "end": 26.001133, "text": "发布仍由人工确认"},
        ],
        "kicker": "FOUR WORKFLOW CHECKPOINTS",
        "title": "每个环节都需要可核对的工作流",
        "touchpoints": [
            {"start": 18.248298, "label": "脚本", "explain": "只使用已确认的事实"},
            {"start": 20.499772, "label": "素材", "explain": "只使用已授权的内容"},
            {"start": 22.015418, "label": "剪辑", "explain": "让画面服务于表达"},
            {"start": 24.286575, "label": "发布", "explain": "保留最终人工确认"},
        ],
    },
    {
        "start": 26.001133,
        "end": THIRTY_SECOND_DURATION,
        "id": "parent_question",
        "spoken": "所以创作者不要只问工具强不强、要不要立刻换模型",
        "spoken_segments": [
            {"start": 26.001133, "end": 29.201224, "text": "所以不要只问工具强不强"},
            {"start": 29.201224, "end": THIRTY_SECOND_DURATION, "text": "要不要立刻换模型"},
        ],
        "kicker": "ASK A BETTER WORKFLOW QUESTION",
        "old": ["工具到底强不强", "要不要立刻换模型"],
        "new": "工作流是否更可靠",
        "explain": "从产品参数，回到可交付结果",
    },
)


FULL_SCENES: tuple[dict[str, Any], ...] = (
    *THIRTY_SECOND_SCENES[:-1],
    {
        "start": 26.001133,
        "end": 30.943764,
        "id": "parent_question",
        "spoken": "所以创作者不要只问工具强不强、要不要立刻换模型",
        "spoken_segments": [
            {"start": 26.001133, "end": 29.201224, "text": "所以不要只问工具强不强"},
            {"start": 29.201224, "end": 30.943764, "text": "要不要立刻换模型"},
        ],
        "kicker": "ASK A BETTER WORKFLOW QUESTION",
        "old": ["工具到底强不强", "要不要立刻换模型"],
        "new": "工作流是否更可靠",
        "explain": "从产品参数，回到可交付结果",
    },
    {
        "start": 30.998775,
        "end": 40.046802,
        "id": "mission",
        "spoken": "这个工作台不是替代创作者，而是让每一步都更清楚",
        "spoken_segments": [
            {"start": 30.998775, "end": 36.703877, "text": "这个工作台不是替代创作者"},
            {"start": 36.719977, "end": 40.046802, "text": "而是让每一步都更清楚"},
        ],
        "kicker": "WHY THE WORKBENCH EXISTS",
        "old": "把决定交给工具",
        "new": "保留人的判断",
        "explain": "每个阶段都能回看、修改和确认",
        "turn": 36.719977,
    },
    {
        "start": 40.059092,
        "end": 44.020339,
        "id": "learning_change",
        "spoken": "AI会怎样改变内容制作的流程和判断",
        "spoken_segments": [
            {"start": 40.059092, "end": 43.023060, "text": "AI会怎样改变内容制作的流程"},
            {"start": 43.023060, "end": 44.020339, "text": "和判断"},
        ],
        "kicker": "TWO LEVELS OF CHANGE",
        "first": "制作流程",
        "second": "判断方式",
        "explain": "从怎么做，深入到如何核对",
        "turn": 43.023060,
    },
    {
        "start": 44.020339,
        "end": 48.314806,
        "id": "model_paradox",
        "spoken": "工具越来越强，创作者越不能跳过核对",
        "spoken_segments": [
            {"start": 44.020339, "end": 45.699500, "text": "工具越来越强"},
            {"start": 45.699500, "end": 48.314806, "text": "创作者越不能跳过核对"},
        ],
        "kicker": "THE CAPABILITY PARADOX",
        "first": "工具能力  ↑",
        "second": "自动化依赖  ↓",
        "new": "人工核对要求  ↑",
        "turn": 45.699500,
    },
    {
        "start": 48.314806,
        "end": 53.729002,
        "id": "capability_stack",
        "spoken": "更需要会取舍、会核对、会表达，最后交付可复用的作品",
        "spoken_segments": [
            {"start": 48.314806, "end": 49.549251, "text": "更需要"},
            {"start": 49.549251, "end": 51.893038, "text": "会取舍，会核对，会表达"},
            {"start": 51.893038, "end": 53.729002, "text": "最后交付可复用的作品"},
        ],
        "kicker": "THE CAPABILITY STACK",
        "title": "真正需要的是一条可核对的能力链",
        "steps": [
            {"start": 49.549251, "label": "取舍", "explain": "把目标说清楚"},
            {"start": 50.260000, "label": "核对", "explain": "知道什么可以使用"},
            {"start": 50.970000, "label": "表达", "explain": "把观点组织出来"},
            {"start": 51.893038, "label": "交付", "explain": "把想法变成结果"},
        ],
    },
    {
        "start": 53.759206,
        "end": 60.209569,
        "id": "family_cta",
        "spoken": "想看某个内容工作流，可以评论或私信：关键词",
        "spoken_segments": [
            {"start": 53.759206, "end": 55.494942, "text": "想看某个内容工作流"},
            {"start": 55.494942, "end": 58.508095, "text": "先确认你想优化哪一步"},
            {"start": 58.508095, "end": 60.209569, "text": "可以评论或私信：关键词"},
        ],
        "kicker": "CONTINUE THE WORKFLOW",
        "question": "你想先优化哪一步？",
        "cta": "评论或私信：关键词",
        "turn_question": 55.494942,
        "turn_cta": 58.508095,
    },
    {
        "start": 60.209569,
        "end": FULL_DURATION,
        "id": "lead_magnet",
        "spoken": "我会整理一份本地内容工作流核对表",
        "kicker": "LOCAL WORKFLOW TAKEAWAY",
        "title": "本地内容\n工作流核对表",
        "items": ["事实确认", "画面匹配", "人工确认"],
        "cta": "评论或私信：关键词",
    },
)


def clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def atmosphere_boost_percent(atmosphere: float) -> int:
    return max(0, int(round((atmosphere - 1.0) * 100)))


def ease_out(value: float) -> float:
    value = clamp(value)
    return 1 - (1 - value) ** 3


def ease_in_out(value: float) -> float:
    value = clamp(value)
    return value * value * (3 - 2 * value)


def scene_at(t: float, scenes: tuple[dict[str, Any], ...] = SCENES) -> dict[str, Any]:
    previous = scenes[0]
    for scene in scenes:
        if t < float(scene["start"]):
            return previous
        if float(scene["start"]) <= t < float(scene["end"]):
            return scene
        previous = scene
    return scenes[-1]


def cinematic_scenes_for_duration(duration: float) -> tuple[dict[str, Any], ...]:
    if duration > THIRTY_SECOND_DURATION:
        return FULL_SCENES
    if duration > PREVIEW_DURATION:
        return THIRTY_SECOND_SCENES
    return SCENES


def spoken_at(scene: dict[str, Any], t: float) -> str:
    segments = scene.get("spoken_segments") or []
    previous_text: str | None = None
    for segment in segments:
        if t < float(segment["start"]):
            return previous_text or str(segment["text"])
        if float(segment["start"]) <= t < float(segment["end"]):
            return str(segment["text"])
        previous_text = str(segment["text"])
    if segments:
        return previous_text or str(segments[0]["text"])
    return str(scene["spoken"])


def scene_progress(scene: dict[str, Any], t: float) -> float:
    return clamp((t - float(scene["start"])) / max(0.01, float(scene["end"]) - float(scene["start"])))


def scene_alpha(scene: dict[str, Any], t: float, fade: float = 0.24) -> int:
    start = float(scene["start"])
    end = float(scene["end"])
    alpha = min(clamp((t - start) / fade), clamp((end - t) / fade))
    return int(255 * alpha)


def _text_size(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont) -> tuple[int, int]:
    box = draw.textbbox((0, 0), text, font=font)
    return box[2] - box[0], box[3] - box[1]


def _left_lines(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont,
    x: int,
    y: int,
    fill: tuple[int, int, int, int],
    *,
    spacing: int = 9,
) -> int:
    cursor = y
    for line in text.split("\n"):
        draw.text((x, cursor), line, font=font, fill=fill, stroke_width=2, stroke_fill=(0, 0, 0, fill[3]))
        _, height = _text_size(draw, line, font)
        cursor += height + spacing
    return cursor


def _gradient_text(
    layer: Image.Image,
    text: str,
    font: ImageFont.FreeTypeFont,
    position: tuple[int, int],
    start_color: tuple[int, int, int],
    end_color: tuple[int, int, int],
    alpha: int,
    reveal: float = 1.0,
) -> None:
    mask = Image.new("L", layer.size, 0)
    mask_draw = ImageDraw.Draw(mask)
    mask_draw.text(position, text, font=font, fill=alpha, stroke_width=1, stroke_fill=alpha)
    reveal_x = int(position[0] + max(1, _text_size(mask_draw, text, font)[0]) * clamp(reveal))
    # Long Chinese titles can extend beyond the 9:16 canvas. Once the reveal
    # edge is past the right boundary, the mask is already fully visible and
    # Pillow must not receive an inverted rectangle (x0 > x1).
    if reveal_x < WIDTH:
        mask_draw.rectangle((max(0, reveal_x), 0, WIDTH, HEIGHT), fill=0)
    gradient = np.zeros((HEIGHT, WIDTH, 4), dtype=np.uint8)
    for channel in range(3):
        gradient[:, :, channel] = np.linspace(start_color[channel], end_color[channel], WIDTH, dtype=np.uint8)[None, :]
    gradient[:, :, 3] = 255
    gradient_image = Image.fromarray(gradient)
    layer.alpha_composite(Image.composite(gradient_image, Image.new("RGBA", layer.size), mask))


def _rounded_mask(size: tuple[int, int], radius: int) -> Image.Image:
    mask = Image.new("L", size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, size[0] - 1, size[1] - 1), radius=radius, fill=255)
    return mask


def _glass_panel(
    base: Image.Image,
    layer: Image.Image,
    box: tuple[int, int, int, int],
    *,
    alpha: int,
    radius: int = 28,
    glow: tuple[int, int, int] = GOLD,
    tint: tuple[int, int, int] = INK,
) -> None:
    x1, y1, x2, y2 = box
    size = (x2 - x1, y2 - y1)
    if size[0] <= 0 or size[1] <= 0:
        return
    crop = base.crop(box).filter(ImageFilter.GaussianBlur(15))
    shade = Image.new("RGBA", size, (*tint, int(alpha * 0.7)))
    crop = Image.alpha_composite(crop.convert("RGBA"), shade)
    mask = _rounded_mask(size, radius)
    layer.paste(crop, (x1, y1), mask)

    glow_layer = Image.new("RGBA", layer.size, (0, 0, 0, 0))
    glow_draw = ImageDraw.Draw(glow_layer)
    glow_draw.rounded_rectangle(box, radius=radius, outline=(*glow, int(alpha * 0.45)), width=7)
    layer.alpha_composite(glow_layer.filter(ImageFilter.GaussianBlur(11)))
    ImageDraw.Draw(layer).rounded_rectangle(box, radius=radius, outline=(*glow, int(alpha * 0.78)), width=2)


def _cinematic_base(image: Image.Image, t: float, atmosphere: float = 1.0) -> Image.Image:
    zoom = 1.012 + 0.006 * math.sin(t * 0.38)
    scaled = image.resize((int(WIDTH * zoom), int(HEIGHT * zoom)), Image.Resampling.LANCZOS)
    x = (scaled.width - WIDTH) // 2 + int(3 * math.sin(t * 0.31))
    y = (scaled.height - HEIGHT) // 2 + int(2 * math.cos(t * 0.27))
    base = scaled.crop((x, y, x + WIDTH, y + HEIGHT))
    base = ImageEnhance.Contrast(base).enhance(1.12)
    base = ImageEnhance.Color(base).enhance(0.88)
    base = ImageEnhance.Brightness(base).enhance(0.91).convert("RGBA")

    mood = Image.new("RGBA", base.size, (0, 0, 0, 0))
    mood_draw = ImageDraw.Draw(mood)
    mood_draw.ellipse((390, 160, 900, 780), fill=(*ORANGE, int(32 * atmosphere)))
    atmosphere_boost = clamp((atmosphere - 1.0) / 0.15, 0.0, 2.0)
    if atmosphere_boost > 0:
        mood_draw.ellipse((-260, 560, 460, 1420), fill=(*GREEN, int(13 * atmosphere_boost)))
        mood_draw.ellipse((250, -220, 920, 520), fill=(*GOLD, int(8 * atmosphere_boost)))
    mood = mood.filter(ImageFilter.GaussianBlur(100))
    base = Image.alpha_composite(base, mood)

    vignette = np.zeros((HEIGHT, WIDTH, 4), dtype=np.uint8)
    yy, xx = np.mgrid[0:HEIGHT, 0:WIDTH]
    dx = (xx - WIDTH * 0.5) / (WIDTH * 0.62)
    dy = (yy - HEIGHT * 0.47) / (HEIGHT * 0.62)
    distance = np.sqrt(dx * dx + dy * dy)
    vignette[:, :, 3] = np.clip((distance - 0.48) * 150, 0, 105).astype(np.uint8)
    base = Image.alpha_composite(base, Image.fromarray(vignette))

    grain = np.random.default_rng(int(t * FPS) + 91).normal(0, 5.0, (HEIGHT, WIDTH, 1))
    grain_rgb = np.repeat(grain, 3, axis=2) + 128
    grain_rgba = np.concatenate(
        [np.clip(grain_rgb, 0, 255).astype(np.uint8), np.full((HEIGHT, WIDTH, 1), 12, dtype=np.uint8)],
        axis=2,
    )
    return Image.alpha_composite(base, Image.fromarray(grain_rgba))


def _brand_header(layer: Image.Image, alpha: int = 240) -> None:
    draw = ImageDraw.Draw(layer)
    font = pick_font(19)
    draw.rounded_rectangle((26, 26, 302, 68), radius=18, fill=(8, 10, 14, int(alpha * 0.8)), outline=(*GOLD, int(alpha * 0.38)), width=1)
    draw.ellipse((41, 39, 53, 51), fill=(*ORANGE, alpha))
    draw.text((66, 33), "LOCAL IP VIDEO  ·  WORKFLOW", font=font, fill=(*CREAM, alpha))


def _light_sweep(layer: Image.Image, progress: float, alpha: int) -> None:
    sweep = Image.new("RGBA", layer.size, (0, 0, 0, 0))
    x = int(-180 + (WIDTH + 360) * clamp(progress))
    ImageDraw.Draw(sweep).polygon(
        [(x - 90, 0), (x + 20, 0), (x + 210, HEIGHT), (x + 80, HEIGHT)],
        fill=(*GOLD, int(alpha * 0.12)),
    )
    layer.alpha_composite(sweep.filter(ImageFilter.GaussianBlur(36)))


def _cinematic_atmosphere(layer: Image.Image, t: float, atmosphere: float) -> None:
    boost = clamp((atmosphere - 1.0) / 0.15, 0.0, 2.0)
    if boost <= 0:
        return
    _light_sweep(layer, (t % 7.5) / 7.5, int(118 * boost))
    bloom = Image.new("RGBA", layer.size, (0, 0, 0, 0))
    bloom_draw = ImageDraw.Draw(bloom)
    warm_x = int(520 + 32 * math.sin(t * 0.24))
    cool_x = int(120 + 28 * math.cos(t * 0.19))
    bloom_draw.ellipse((warm_x - 105, 520, warm_x + 105, 860), fill=(*ORANGE, int(10 * boost)))
    bloom_draw.ellipse((cool_x - 125, 710, cool_x + 125, 1110), fill=(*GREEN, int(8 * boost)))
    layer.alpha_composite(bloom.filter(ImageFilter.GaussianBlur(78)))


def _subtitle(layer: Image.Image, text: str, alpha: int) -> None:
    draw = ImageDraw.Draw(layer)
    font = pick_font(34)
    plate = Image.new("RGBA", layer.size, (0, 0, 0, 0))
    plate_draw = ImageDraw.Draw(plate)
    plate_draw.rounded_rectangle((38, 1042, WIDTH - 38, 1188), radius=34, fill=(4, 6, 9, int(alpha * 0.7)))
    plate_draw.rectangle((74, 1042, WIDTH - 74, 1045), fill=(*ORANGE, int(alpha * 0.75)))
    layer.alpha_composite(plate.filter(ImageFilter.GaussianBlur(0.4)))
    lines = wrap_caption(text, 15).split("\n")[:2]
    cursor = 1081
    for line in lines:
        width, height = _text_size(draw, line, font)
        draw.text(((WIDTH - width) / 2, cursor), line, font=font, fill=(*CREAM, alpha), stroke_width=3, stroke_fill=(0, 0, 0, alpha))
        cursor += height + 10


def _soft_floor(layer: Image.Image, top: int = 520, strength: int = 205) -> None:
    gradient = np.zeros((HEIGHT, WIDTH, 4), dtype=np.uint8)
    progress = np.clip((np.arange(HEIGHT) - top) / max(1, HEIGHT - top), 0, 1)
    gradient[:, :, 3] = (progress**1.6 * strength).astype(np.uint8)[:, None]
    layer.alpha_composite(Image.fromarray(gradient))


def _ambient_word(layer: Image.Image, word: str, y: int, alpha: int) -> None:
    ghost = Image.new("RGBA", layer.size, (0, 0, 0, 0))
    ghost_draw = ImageDraw.Draw(ghost)
    font = pick_font(88)
    width, _ = _text_size(ghost_draw, word, font)
    ghost_draw.text(
        (WIDTH - width - 22, y),
        word,
        font=font,
        fill=(255, 255, 255, 0),
        stroke_width=2,
        stroke_fill=(*GOLD, int(alpha * 0.12)),
    )
    layer.alpha_composite(ghost.filter(ImageFilter.GaussianBlur(0.5)))


def _brand_header_frameless(layer: Image.Image, alpha: int = 235) -> None:
    draw = ImageDraw.Draw(layer)
    font = pick_font(18)
    shadow = Image.new("RGBA", layer.size, (0, 0, 0, 0))
    shadow_draw = ImageDraw.Draw(shadow)
    shadow_draw.ellipse((29, 34, 45, 50), fill=(*ORANGE, int(alpha * 0.6)))
    shadow_draw.text((58, 31), "LOCAL IP VIDEO  /  WORKFLOW", font=font, fill=(*CREAM, alpha))
    layer.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(5)))
    draw.ellipse((31, 36, 43, 48), fill=(*ORANGE, alpha))
    draw.text((58, 31), "LOCAL IP VIDEO  /  WORKFLOW", font=font, fill=(*CREAM, alpha))
    draw.line((31, 61, 206, 61), fill=(*GOLD, int(alpha * 0.34)), width=1)


def _display_font(size: int) -> ImageFont.FreeTypeFont:
    for candidate in (
        "/System/Library/Fonts/Supplemental/Songti.ttc",
        "/Library/Fonts/AdobeSongStd-Light.otf",
    ):
        try:
            return ImageFont.truetype(candidate, size=size)
        except OSError:
            continue
    return pick_font(size)


def _latin_display_font(size: int) -> ImageFont.FreeTypeFont:
    try:
        return ImageFont.truetype("/System/Library/Fonts/NewYork.ttf", size=size)
    except OSError:
        return pick_font(size)


def _brand_header_cinematic(layer: Image.Image, alpha: int = 222) -> None:
    draw = ImageDraw.Draw(layer)
    draw.ellipse((32, 38, 41, 47), fill=(*ORANGE, alpha))
    draw.text((54, 31), "LOCAL IP VIDEO", font=pick_font(16), fill=(*CREAM, alpha))
    draw.text((188, 34), "WORKFLOW  /  REVIEW", font=pick_font(11), fill=(*MUTED, int(alpha * 0.74)))
    draw.line((32, 63, 176, 63), fill=(*GOLD, int(alpha * 0.30)), width=1)


def _subtitle_cinematic(layer: Image.Image, text: str, alpha: int) -> None:
    draw = ImageDraw.Draw(layer)
    font = pick_font(31)
    draw.line((66, 1048, 164, 1048), fill=(*ORANGE, int(alpha * 0.86)), width=3)
    lines = wrap_caption(text, 17).split("\n")[:2]
    cursor = 1078
    for line in lines:
        width, height = _text_size(draw, line, font)
        draw.text(
            ((WIDTH - width) / 2, cursor),
            line,
            font=font,
            fill=(*CREAM, alpha),
            stroke_width=3,
            stroke_fill=(0, 0, 0, int(alpha * 0.76)),
        )
        cursor += height + 9


def _cinematic_kicker(draw: ImageDraw.ImageDraw, text: str, y: int, alpha: int, color: tuple[int, int, int] = GOLD) -> None:
    draw.text((58, y), text, font=pick_font(14), fill=(*color, int(alpha * 0.84)))
    draw.line((58, y + 30, 112, y + 30), fill=(*color, int(alpha * 0.64)), width=2)


def _cinematic_real_question(layer: Image.Image, scene: dict[str, Any], t: float, alpha: int) -> None:
    progress = scene_progress(scene, t)
    enter = ease_out(progress / 0.30)
    draw = ImageDraw.Draw(layer)
    y = int(684 + 22 * (1 - enter))
    _cinematic_kicker(draw, scene["kicker"], y, alpha)
    title_y = y + 62
    for index, line in enumerate(str(scene["title"]).split("\n")):
        _gradient_text(
            layer,
            line,
            _display_font(39 if index == 0 else 42),
            (58, title_y),
            CREAM,
            ORANGE if index == 0 else GOLD,
            alpha,
            clamp(ease_in_out(progress / 0.54) * 1.35 - index * 0.26),
        )
        title_y += 69
    draw.text((58, y + 218), scene["explain"], font=pick_font(19), fill=(*MUTED, int(alpha * 0.84)))
    draw.line((58, y + 258, 58 + int(196 * ease_out(clamp((progress - 0.35) / 0.38))), y + 258), fill=(*ORANGE, int(alpha * 0.72)), width=2)


def _cinematic_ability_chain(layer: Image.Image, scene: dict[str, Any], t: float, alpha: int) -> None:
    progress = scene_progress(scene, t)
    draw = ImageDraw.Draw(layer)
    _cinematic_kicker(draw, scene["kicker"], 676, alpha)
    _left_lines(draw, scene["title"], _display_font(31), 58, 738, (*CREAM, alpha), spacing=10)
    centers = [104, 350, 596]
    line_y = 914
    line_progress = ease_out(clamp((progress - 0.12) / 0.70))
    draw.line((centers[0], line_y, centers[0] + int((centers[-1] - centers[0]) * line_progress), line_y), fill=(*GOLD, int(alpha * 0.52)), width=2)
    for index, (center, label) in enumerate(zip(centers, scene["nodes"])):
        local = ease_out(clamp((progress - index * 0.20) / 0.30))
        glow = Image.new("RGBA", layer.size, (0, 0, 0, 0))
        ImageDraw.Draw(glow).ellipse((center - 17, line_y - 17, center + 17, line_y + 17), fill=(*ORANGE, int(alpha * local * 0.24)))
        layer.alpha_composite(glow.filter(ImageFilter.GaussianBlur(14)))
        radius = 4 + int(2 * local)
        draw.ellipse((center - radius, line_y - radius, center + radius, line_y + radius), fill=(*GOLD, int(alpha * local)))
        font = _display_font(25)
        width, _ = _text_size(draw, label, font)
        draw.text((center - width / 2, line_y + 27), label, font=font, fill=(*CREAM, int(alpha * local)))
    draw.text((58, 1001), "JUDGE                 EXPRESS                  CREATE", font=pick_font(10), fill=(*MUTED, int(alpha * 0.58)))


def _cinematic_release_signal(layer: Image.Image, scene: dict[str, Any], t: float, alpha: int) -> None:
    progress = scene_progress(scene, t)
    draw = ImageDraw.Draw(layer)
    _cinematic_kicker(draw, scene["kicker"], 676, alpha, GREEN)
    _gradient_text(layer, scene["title"], _latin_display_font(76), (54, 734), GREEN, GOLD, alpha, ease_out(progress / 0.42))
    draw.text((532, 770), scene["metric"], font=pick_font(18), fill=(*CREAM, int(alpha * 0.82)))
    draw.line((530, 799, 650, 799), fill=(*GREEN, int(alpha * 0.54)), width=1)
    for index, width in enumerate((150, 244, 356)):
        y = 872 + index * 27
        revealed = int(width * ease_out(clamp((progress - 0.12 - index * 0.08) / 0.48)))
        draw.line((58, y, 650, y), fill=(255, 255, 255, int(alpha * 0.10)), width=1)
        draw.line((58, y, 58 + revealed, y), fill=(*GREEN, int(alpha * 0.82)), width=3)
    draw.text((58, 978), scene["explain"], font=pick_font(19), fill=(*MUTED, int(alpha * 0.84)))


def _cinematic_reframe(layer: Image.Image, scene: dict[str, Any], t: float, alpha: int) -> None:
    progress = scene_progress(scene, t)
    draw = ImageDraw.Draw(layer)
    _cinematic_kicker(draw, scene["kicker"], 676, alpha, ORANGE)
    old_alpha = int(alpha * (1 - 0.66 * ease_in_out(clamp((progress - 0.16) / 0.38))))
    draw.text((58, 744), scene["old"], font=_display_font(30), fill=(220, 220, 220, old_alpha))
    strike = int(220 * ease_out(clamp((progress - 0.12) / 0.36)))
    draw.line((54, 779, 54 + strike, 759), fill=(*ORANGE, int(alpha * 0.86)), width=4)
    new_enter = ease_out(clamp((progress - 0.32) / 0.34))
    _gradient_text(layer, scene["new"], _display_font(45), (58, 846), GOLD, ORANGE, int(alpha * new_enter), new_enter)
    draw.text((58, 932), scene["explain"], font=pick_font(19), fill=(*MUTED, int(alpha * new_enter * 0.84)))
    draw.line((58, 977, 58 + int(136 * new_enter), 977), fill=(*GOLD, int(alpha * new_enter * 0.64)), width=2)


def _cinematic_proximity(layer: Image.Image, scene: dict[str, Any], t: float, alpha: int) -> None:
    progress = scene_progress(scene, t)
    draw = ImageDraw.Draw(layer)
    _cinematic_kicker(draw, scene["kicker"], 666, alpha, GREEN)
    _left_lines(draw, scene["title"], _display_font(36), 58, 728, (*CREAM, alpha), spacing=10)

    orbit = Image.new("RGBA", layer.size, (0, 0, 0, 0))
    orbit_draw = ImageDraw.Draw(orbit)
    center = (110, 916)
    for index in range(3):
        local = ease_out(clamp((progress - index * 0.12) / 0.54))
        radius = int(18 + index * 22 + 8 * local)
        orbit_draw.arc(
            (center[0] - radius, center[1] - radius, center[0] + radius, center[1] + radius),
            start=205,
            end=205 + int(260 * local),
            fill=(*GREEN, int(alpha * (0.72 - index * 0.14))),
            width=2,
        )
    orbit_draw.ellipse((center[0] - 5, center[1] - 5, center[0] + 5, center[1] + 5), fill=(*ORANGE, alpha))
    layer.alpha_composite(orbit.filter(ImageFilter.GaussianBlur(0.3)))
    draw.text((188, 890), "AI  →  内容工作流", font=_display_font(29), fill=(*GOLD, alpha))
    draw.text((188, 944), scene["explain"], font=pick_font(18), fill=(*MUTED, int(alpha * 0.84)))


def _cinematic_touchpoints(layer: Image.Image, scene: dict[str, Any], t: float, alpha: int) -> None:
    touchpoints = list(scene["touchpoints"])
    active_index = max(index for index, item in enumerate(touchpoints) if t >= float(item["start"]))
    active = touchpoints[active_index]
    local_progress = clamp((t - float(active["start"])) / 0.48)
    draw = ImageDraw.Draw(layer)
    _cinematic_kicker(draw, scene["kicker"], 656, alpha, GREEN)
    draw.text((58, 715), scene["title"], font=pick_font(21), fill=(*MUTED, int(alpha * 0.82)))
    _gradient_text(
        layer,
        str(active["label"]),
        _display_font(58),
        (58, 768),
        GREEN,
        GOLD,
        alpha,
        ease_out(local_progress),
    )
    draw.text((58, 855), active["explain"], font=_display_font(25), fill=(*CREAM, int(alpha * 0.94)))

    centers = [92, 270, 448, 626]
    track_y = 958
    draw.line((centers[0], track_y, centers[-1], track_y), fill=(255, 255, 255, int(alpha * 0.18)), width=1)
    for index, (center, item) in enumerate(zip(centers, touchpoints)):
        reached = index <= active_index
        radius = 5 if reached else 3
        color = GREEN if index == active_index else (GOLD if reached else MUTED)
        draw.ellipse((center - radius, track_y - radius, center + radius, track_y + radius), fill=(*color, alpha if reached else int(alpha * 0.38)))
        font = _display_font(21)
        width, _ = _text_size(draw, str(item["label"]), font)
        draw.text((center - width / 2, track_y + 24), str(item["label"]), font=font, fill=(*color, alpha if reached else int(alpha * 0.40)))


def _cinematic_parent_question(layer: Image.Image, scene: dict[str, Any], t: float, alpha: int) -> None:
    progress = scene_progress(scene, t)
    draw = ImageDraw.Draw(layer)
    _cinematic_kicker(draw, scene["kicker"], 656, alpha, ORANGE)
    for index, text in enumerate(scene["old"]):
        local = ease_out(clamp((progress - index * 0.24) / 0.30))
        y = 724 + index * 67
        draw.text((58, y), text, font=_display_font(28), fill=(220, 220, 220, int(alpha * local * 0.62)))
        strike = int(244 * ease_out(clamp((progress - 0.12 - index * 0.24) / 0.30)))
        draw.line((54, y + 32, 54 + strike, y + 10), fill=(*ORANGE, int(alpha * 0.78)), width=3)
    new_enter = ease_out(clamp((progress - 0.42) / 0.34))
    _gradient_text(layer, scene["new"], _display_font(44), (58, 878), GOLD, ORANGE, int(alpha * new_enter), new_enter)
    draw.text((58, 952), scene["explain"], font=pick_font(19), fill=(*MUTED, int(alpha * new_enter * 0.84)))
    draw.line((58, 995, 58 + int(154 * new_enter), 995), fill=(*GOLD, int(alpha * new_enter * 0.62)), width=2)


def _cinematic_mission(layer: Image.Image, scene: dict[str, Any], t: float, alpha: int) -> None:
    progress = scene_progress(scene, t)
    turn = ease_out(clamp((t - float(scene["turn"])) / 0.72))
    draw = ImageDraw.Draw(layer)
    _cinematic_kicker(draw, scene["kicker"], 646, alpha, ORANGE)
    draw.text((58, 712), "工具不是替代创作者", font=_display_font(29), fill=(*CREAM, int(alpha * 0.92)))
    old_alpha = int(alpha * (0.74 - 0.46 * turn))
    draw.text((58, 784), scene["old"], font=_display_font(35), fill=(220, 220, 220, old_alpha))
    strike = int(270 * ease_out(clamp((progress - 0.14) / 0.28)))
    draw.line((54, 824, 54 + strike, 800), fill=(*ORANGE, int(alpha * 0.84)), width=4)
    _gradient_text(layer, scene["new"], _display_font(43), (58, 872), GOLD, ORANGE, int(alpha * turn), turn)
    draw.text((58, 946), scene["explain"], font=pick_font(19), fill=(*MUTED, int(alpha * turn * 0.84)))
    draw.line((58, 990, 58 + int(176 * turn), 990), fill=(*GOLD, int(alpha * turn * 0.60)), width=2)


def _cinematic_learning_change(layer: Image.Image, scene: dict[str, Any], t: float, alpha: int) -> None:
    progress = scene_progress(scene, t)
    second_enter = ease_out(clamp((t - float(scene["turn"])) / 0.46))
    draw = ImageDraw.Draw(layer)
    _cinematic_kicker(draw, scene["kicker"], 656, alpha, GREEN)
    draw.text((58, 716), "AI改变的不只是一个工具", font=pick_font(20), fill=(*MUTED, int(alpha * 0.82)))
    _gradient_text(layer, scene["first"], _display_font(46), (58, 770), GREEN, GOLD, alpha, ease_out(progress / 0.34))
    line_progress = ease_out(clamp((progress - 0.18) / 0.54))
    draw.line((72, 860, 72 + int(470 * line_progress), 860), fill=(*GREEN, int(alpha * 0.54)), width=2)
    draw.polygon([(530, 852), (548, 860), (530, 868)], fill=(*GREEN, int(alpha * line_progress)))
    _gradient_text(layer, scene["second"], _display_font(46), (238, 894), GOLD, ORANGE, int(alpha * second_enter), second_enter)
    draw.text((58, 982), scene["explain"], font=pick_font(19), fill=(*MUTED, int(alpha * max(0.35, second_enter) * 0.84)))


def _cinematic_model_paradox(layer: Image.Image, scene: dict[str, Any], t: float, alpha: int) -> None:
    progress = scene_progress(scene, t)
    turn = ease_out(clamp((t - float(scene["turn"])) / 0.52))
    draw = ImageDraw.Draw(layer)
    _cinematic_kicker(draw, scene["kicker"], 646, alpha, GREEN)
    _gradient_text(layer, scene["first"], _display_font(42), (58, 724), GREEN, GOLD, alpha, ease_out(progress / 0.34))
    draw.line((58, 808, 626, 808), fill=(255, 255, 255, int(alpha * 0.14)), width=1)
    draw.text((58, 844), scene["second"], font=_display_font(34), fill=(*MUTED, int(alpha * turn * 0.72)))
    strike = int(236 * ease_out(clamp((turn - 0.08) / 0.70)))
    draw.line((54, 881, 54 + strike, 860), fill=(*ORANGE, int(alpha * turn * 0.86)), width=4)
    _gradient_text(layer, scene["new"], _display_font(39), (58, 930), GOLD, ORANGE, int(alpha * turn), turn)


def _cinematic_capability_stack(layer: Image.Image, scene: dict[str, Any], t: float, alpha: int) -> None:
    steps = list(scene["steps"])
    reached = [index for index, item in enumerate(steps) if t >= float(item["start"])]
    active_index = reached[-1] if reached else -1
    draw = ImageDraw.Draw(layer)
    _cinematic_kicker(draw, scene["kicker"], 646, alpha, GREEN)
    draw.text((58, 706), scene["title"], font=_display_font(28), fill=(*CREAM, int(alpha * 0.90)))

    if active_index >= 0:
        active = steps[active_index]
        local = ease_out(clamp((t - float(active["start"])) / 0.42))
        _gradient_text(layer, str(active["label"]), _display_font(54), (58, 774), GREEN, GOLD, alpha, local)
        draw.text((58, 855), active["explain"], font=_display_font(24), fill=(*CREAM, int(alpha * 0.88)))
    else:
        draw.text((58, 790), "能力不是一个按钮", font=_display_font(37), fill=(*GOLD, int(alpha * 0.86)))

    centers = [94, 272, 450, 628]
    track_y = 958
    draw.line((centers[0], track_y, centers[-1], track_y), fill=(255, 255, 255, int(alpha * 0.16)), width=1)
    for index, (center, item) in enumerate(zip(centers, steps)):
        is_reached = index <= active_index
        is_active = index == active_index
        color = GREEN if is_active else (GOLD if is_reached else MUTED)
        radius = 5 if is_reached else 3
        draw.ellipse((center - radius, track_y - radius, center + radius, track_y + radius), fill=(*color, alpha if is_reached else int(alpha * 0.32)))
        font = _display_font(21)
        width, _ = _text_size(draw, str(item["label"]), font)
        draw.text((center - width / 2, track_y + 24), str(item["label"]), font=font, fill=(*color, alpha if is_reached else int(alpha * 0.36)))


def _cinematic_family_cta(layer: Image.Image, scene: dict[str, Any], t: float, alpha: int) -> None:
    progress = scene_progress(scene, t)
    question_enter = ease_out(clamp((t - float(scene["turn_question"])) / 0.56))
    cta_enter = ease_out(clamp((t - float(scene["turn_cta"])) / 0.48))
    draw = ImageDraw.Draw(layer)
    _cinematic_kicker(draw, scene["kicker"], 646, alpha, GOLD)
    draw.text((58, 710), "想继续优化工作流", font=_display_font(31), fill=(*CREAM, int(alpha * 0.90)))
    _gradient_text(layer, scene["question"], _display_font(39), (58, 790), GOLD, ORANGE, int(alpha * question_enter), question_enter)
    draw.text((58, 872), "先弄清影响，再决定学什么", font=pick_font(19), fill=(*MUTED, int(alpha * question_enter * 0.82)))
    cta_y = int(942 + 18 * (1 - cta_enter))
    draw.line((58, cta_y - 18, 58 + int(106 * cta_enter), cta_y - 18), fill=(*ORANGE, int(alpha * cta_enter)), width=3)
    draw.text((58, cta_y), scene["cta"], font=_display_font(34), fill=(*GREEN, int(alpha * cta_enter)))
    if progress > 0.12:
        draw.ellipse((620, 958, 628, 966), fill=(*GOLD, int(alpha * 0.62)))


def _cinematic_lead_magnet(layer: Image.Image, scene: dict[str, Any], t: float, alpha: int) -> None:
    progress = scene_progress(scene, t)
    draw = ImageDraw.Draw(layer)
    _cinematic_kicker(draw, scene["kicker"], 626, alpha, GREEN)
    title_y = 686
    for index, line in enumerate(str(scene["title"]).split("\n")):
        _gradient_text(
            layer,
            line,
            _display_font(39 if index == 0 else 45),
            (58, title_y),
            CREAM if index == 0 else GREEN,
            GOLD,
            alpha,
            clamp(ease_out(progress / 0.36) * 1.30 - index * 0.24),
        )
        title_y += 68
    for index, item in enumerate(scene["items"]):
        local = ease_out(clamp((progress - 0.18 - index * 0.14) / 0.24))
        y = 850 + index * 54
        draw.ellipse((60, y + 7, 72, y + 19), outline=(*GREEN, int(alpha * local)), width=2)
        draw.line((63, y + 13, 67, y + 17), fill=(*GREEN, int(alpha * local)), width=2)
        draw.line((67, y + 17, 75, y + 7), fill=(*GREEN, int(alpha * local)), width=2)
        draw.text((92, y), item, font=_display_font(24), fill=(*CREAM, int(alpha * local)))
    cta_enter = ease_out(clamp((progress - 0.56) / 0.28))
    draw.line((386, 990, 386 + int(70 * cta_enter), 990), fill=(*ORANGE, int(alpha * cta_enter)), width=2)
    draw.text((386, 938), scene["cta"], font=pick_font(21), fill=(*GOLD, int(alpha * cta_enter)))


def _subtitle_frameless(layer: Image.Image, text: str, alpha: int) -> None:
    draw = ImageDraw.Draw(layer)
    font = pick_font(35)
    draw.rounded_rectangle((72, 1042, 246, 1047), radius=2, fill=(*ORANGE, int(alpha * 0.92)))
    lines = wrap_caption(text, 15).split("\n")[:2]
    cursor = 1074
    for line in lines:
        width, height = _text_size(draw, line, font)
        draw.text(
            ((WIDTH - width) / 2, cursor),
            line,
            font=font,
            fill=(*CREAM, alpha),
            stroke_width=4,
            stroke_fill=(0, 0, 0, int(alpha * 0.82)),
        )
        cursor += height + 10


def _frameless_real_question(layer: Image.Image, scene: dict[str, Any], t: float, alpha: int) -> None:
    progress = scene_progress(scene, t)
    enter = ease_out(progress / 0.28)
    y = int(642 + 30 * (1 - enter))
    draw = ImageDraw.Draw(layer)
    _ambient_word(layer, "QUESTION", 574, alpha)
    draw.text((56, y), scene["kicker"], font=pick_font(18), fill=(*GOLD, alpha))
    draw.line((56, y + 42, 56, y + 220), fill=(*ORANGE, alpha), width=4)
    reveal = ease_in_out(progress / 0.48)
    title_y = y + 54
    for index, line in enumerate(str(scene["title"]).split("\n")):
        _gradient_text(
            layer,
            line,
            pick_font(45),
            (78, title_y),
            CREAM,
            ORANGE if index == 0 else GOLD,
            alpha,
            clamp(reveal * 1.35 - index * 0.24),
        )
        title_y += 69
    draw.text((78, y + 205), scene["explain"], font=pick_font(22), fill=(*MUTED, alpha))
    _light_sweep(layer, clamp((progress - 0.08) / 0.86), alpha)


def _frameless_ability_chain(layer: Image.Image, scene: dict[str, Any], t: float, alpha: int) -> None:
    progress = scene_progress(scene, t)
    draw = ImageDraw.Draw(layer)
    _ambient_word(layer, "ABILITY", 566, alpha)
    draw.text((56, 626), scene["kicker"], font=pick_font(18), fill=(*GOLD, alpha))
    _left_lines(draw, scene["title"], pick_font(34), 56, 668, (*CREAM, alpha), spacing=6)

    centers = [128, 360, 592]
    node_y = 875
    line_progress = ease_out(clamp((progress - 0.10) / 0.76))
    line_glow = Image.new("RGBA", layer.size, (0, 0, 0, 0))
    line_draw = ImageDraw.Draw(line_glow)
    line_draw.line((centers[0], node_y, centers[0] + int((centers[-1] - centers[0]) * line_progress), node_y), fill=(*ORANGE, int(alpha * 0.55)), width=9)
    layer.alpha_composite(line_glow.filter(ImageFilter.GaussianBlur(14)))
    draw.line((centers[0], node_y, centers[0] + int((centers[-1] - centers[0]) * line_progress), node_y), fill=(*GOLD, alpha), width=3)
    for index, (center, label) in enumerate(zip(centers, scene["nodes"])):
        local = ease_out(clamp((progress - index * 0.21) / 0.28))
        radius = int(36 + local * 8)
        glow = Image.new("RGBA", layer.size, (0, 0, 0, 0))
        ImageDraw.Draw(glow).ellipse((center - radius - 10, node_y - radius - 10, center + radius + 10, node_y + radius + 10), fill=(*ORANGE, int(alpha * local * 0.24)))
        layer.alpha_composite(glow.filter(ImageFilter.GaussianBlur(19)))
        draw.ellipse((center - radius, node_y - radius, center + radius, node_y + radius), fill=(5, 7, 10, int(alpha * 0.48)), outline=(*GOLD, int(alpha * local)), width=3)
        font = pick_font(25)
        tw, th = _text_size(draw, label, font)
        draw.text((center - tw / 2, node_y - th / 2 - 3), label, font=font, fill=(*CREAM, int(alpha * local)))
    draw.text((56, 947), "GENERATE     DECIDE     CREATE", font=pick_font(17), fill=(*MUTED, alpha))


def _frameless_release_signal(layer: Image.Image, scene: dict[str, Any], t: float, alpha: int) -> None:
    progress = scene_progress(scene, t)
    draw = ImageDraw.Draw(layer)
    _ambient_word(layer, "SIGNAL", 558, alpha)
    draw.text((56, 618), scene["kicker"], font=pick_font(18), fill=(*GREEN, alpha))
    _gradient_text(layer, scene["title"], pick_font(82), (52, 664), GREEN, GOLD, alpha, ease_out(progress / 0.40))
    draw.rounded_rectangle((500, 686, 660, 748), radius=30, fill=(4, 9, 9, int(alpha * 0.32)), outline=(*GREEN, int(alpha * 0.46)), width=1)
    draw.text((530, 700), scene["metric"], font=pick_font(25), fill=(*CREAM, alpha))
    for index in range(4):
        y = 798 + index * 28
        draw.line((58, y, 650, y), fill=(255, 255, 255, int(alpha * 0.12)), width=2)
        width = int((190 + index * 82) * ease_out(clamp((progress - 0.10 - index * 0.07) / 0.52)))
        draw.line((58, y, 58 + width, y), fill=(*GREEN, alpha), width=5)
    draw.text((58, 924), scene["explain"], font=pick_font(22), fill=(*MUTED, alpha))
    _light_sweep(layer, clamp((progress - 0.05) / 0.86), alpha)


def _frameless_reframe(layer: Image.Image, scene: dict[str, Any], t: float, alpha: int) -> None:
    progress = scene_progress(scene, t)
    draw = ImageDraw.Draw(layer)
    _ambient_word(layer, "REFRAME", 560, alpha)
    draw.text((56, 622), scene["kicker"], font=pick_font(18), fill=(*ORANGE, alpha))
    old_alpha = int(alpha * (1 - 0.58 * ease_in_out(clamp((progress - 0.20) / 0.34))))
    draw.text((56, 688), scene["old"], font=pick_font(40), fill=(223, 223, 223, old_alpha))
    strike = int(288 * ease_out(clamp((progress - 0.14) / 0.32)))
    draw.line((50, 730, 50 + strike, 704), fill=(*ORANGE, alpha), width=8)
    new_enter = ease_out(clamp((progress - 0.35) / 0.31))
    new_y = int(794 + 30 * (1 - new_enter))
    _gradient_text(layer, scene["new"], pick_font(52), (56, new_y), GOLD, ORANGE, int(alpha * new_enter), new_enter)
    draw.line((56, 876, 56 + int(510 * new_enter), 876), fill=(*GOLD, int(alpha * new_enter)), width=5)
    draw.text((56, 906), scene["explain"], font=pick_font(22), fill=(*MUTED, int(alpha * new_enter)))


def compose_frameless_frame(image: Image.Image, t: float) -> Image.Image:
    base = _cinematic_base(image.convert("RGB"), t)
    layer = Image.new("RGBA", base.size, (0, 0, 0, 0))
    _soft_floor(layer, 500, 214)
    _brand_header_frameless(layer)
    scene = scene_at(t)
    alpha = scene_alpha(scene, t)
    renderer = {
        "real_question": _frameless_real_question,
        "ability_chain": _frameless_ability_chain,
        "release_signal": _frameless_release_signal,
        "reframe": _frameless_reframe,
    }[str(scene["id"])]
    renderer(layer, scene, t, alpha)
    _subtitle_frameless(layer, str(scene["spoken"]), alpha)

    draw = ImageDraw.Draw(layer)
    progress = int((WIDTH - 56) * clamp(t / PREVIEW_DURATION))
    draw.line((28, HEIGHT - 14, WIDTH - 28, HEIGHT - 14), fill=(255, 255, 255, 34), width=3)
    draw.line((28, HEIGHT - 14, 28 + progress, HEIGHT - 14), fill=(*ORANGE, 235), width=4)
    return Image.alpha_composite(base, layer).convert("RGB")


def compose_cinematic_frame(
    image: Image.Image,
    t: float,
    *,
    scenes: tuple[dict[str, Any], ...] = SCENES,
    total_duration: float = PREVIEW_DURATION,
    atmosphere: float = 1.0,
) -> Image.Image:
    base = _cinematic_base(image.convert("RGB"), t, atmosphere)
    layer = Image.new("RGBA", base.size, (0, 0, 0, 0))
    _soft_floor(layer, 575, 202)
    _cinematic_atmosphere(layer, t, atmosphere)
    _brand_header_cinematic(layer)
    scene = scene_at(t, scenes)
    alpha = 255
    renderer = {
        "real_question": _cinematic_real_question,
        "ability_chain": _cinematic_ability_chain,
        "release_signal": _cinematic_release_signal,
        "reframe": _cinematic_reframe,
        "proximity": _cinematic_proximity,
        "touchpoints": _cinematic_touchpoints,
        "parent_question": _cinematic_parent_question,
        "mission": _cinematic_mission,
        "learning_change": _cinematic_learning_change,
        "model_paradox": _cinematic_model_paradox,
        "capability_stack": _cinematic_capability_stack,
        "family_cta": _cinematic_family_cta,
        "lead_magnet": _cinematic_lead_magnet,
    }[str(scene["id"])]
    renderer(layer, scene, t, alpha)
    _subtitle_cinematic(layer, spoken_at(scene, t), alpha)

    draw = ImageDraw.Draw(layer)
    progress = int((WIDTH - 84) * clamp(t / total_duration))
    draw.line((42, HEIGHT - 13, WIDTH - 42, HEIGHT - 13), fill=(255, 255, 255, 24), width=2)
    draw.line((42, HEIGHT - 13, 42 + progress, HEIGHT - 13), fill=(*ORANGE, 210), width=2)
    return Image.alpha_composite(base, layer).convert("RGB")


def _scene_real_question(base: Image.Image, layer: Image.Image, scene: dict[str, Any], t: float, alpha: int) -> None:
    progress = scene_progress(scene, t)
    enter = ease_out(progress / 0.24)
    panel_y = int(648 + 34 * (1 - enter))
    box = (34, panel_y, WIDTH - 34, 948)
    _glass_panel(base, layer, box, alpha=alpha, glow=GOLD, tint=(9, 9, 9))
    draw = ImageDraw.Draw(layer)
    draw.text((62, panel_y + 30), scene["kicker"], font=pick_font(18), fill=(*GOLD, alpha))
    reveal = ease_in_out(progress / 0.42)
    title_font = pick_font(43)
    y = panel_y + 80
    for line_index, line in enumerate(str(scene["title"]).split("\n")):
        line_reveal = clamp((reveal * 1.35) - line_index * 0.28)
        _gradient_text(layer, line, title_font, (62, y), CREAM, GOLD if line_index else ORANGE, alpha, line_reveal)
        y += 67
    underline = int(330 * ease_out(clamp((progress - 0.34) / 0.34)))
    draw.rounded_rectangle((62, panel_y + 224, 62 + underline, panel_y + 230), radius=3, fill=(*ORANGE, alpha))
    draw.text((62, panel_y + 248), scene["explain"], font=pick_font(23), fill=(*MUTED, alpha))
    _light_sweep(layer, clamp((progress - 0.08) / 0.84), alpha)


def _scene_ability_chain(base: Image.Image, layer: Image.Image, scene: dict[str, Any], t: float, alpha: int) -> None:
    progress = scene_progress(scene, t)
    box = (34, 612, WIDTH - 34, 956)
    _glass_panel(base, layer, box, alpha=alpha, glow=ORANGE, tint=(7, 9, 12))
    draw = ImageDraw.Draw(layer)
    draw.text((60, 638), scene["kicker"], font=pick_font(18), fill=(*GOLD, alpha))
    _left_lines(draw, scene["title"], pick_font(33), 60, 682, (*CREAM, alpha), spacing=6)

    centers = [126, 360, 594]
    node_y = 864
    line_progress = ease_out(clamp((progress - 0.12) / 0.72))
    draw.line((centers[0], node_y, centers[0] + int((centers[-1] - centers[0]) * line_progress), node_y), fill=(*GOLD, int(alpha * 0.66)), width=4)
    for index, (center, label) in enumerate(zip(centers, scene["nodes"])):
        local = ease_out(clamp((progress - index * 0.22) / 0.27))
        radius = int(39 + local * 8)
        glow = Image.new("RGBA", layer.size, (0, 0, 0, 0))
        ImageDraw.Draw(glow).ellipse((center - radius - 8, node_y - radius - 8, center + radius + 8, node_y + radius + 8), fill=(*ORANGE, int(alpha * 0.20 * local)))
        layer.alpha_composite(glow.filter(ImageFilter.GaussianBlur(18)))
        draw.ellipse((center - radius, node_y - radius, center + radius, node_y + radius), fill=(15, 17, 22, int(alpha * 0.92)), outline=(*GOLD, int(alpha * local)), width=3)
        font = pick_font(25)
        tw, th = _text_size(draw, label, font)
        draw.text((center - tw / 2, node_y - th / 2 - 3), label, font=font, fill=(*CREAM, int(alpha * local)))
    draw.text((60, 924), "GENERATE  →  DECIDE  →  CREATE", font=pick_font(17), fill=(*MUTED, alpha))


def _scene_release_signal(base: Image.Image, layer: Image.Image, scene: dict[str, Any], t: float, alpha: int) -> None:
    progress = scene_progress(scene, t)
    box = (34, 622, WIDTH - 34, 954)
    _glass_panel(base, layer, box, alpha=alpha, glow=GREEN, tint=(7, 11, 12))
    draw = ImageDraw.Draw(layer)
    draw.text((60, 648), scene["kicker"], font=pick_font(18), fill=(*GREEN, alpha))
    _gradient_text(layer, scene["title"], pick_font(75), (56, 700), GREEN, GOLD, alpha, ease_out(progress / 0.38))
    draw.rounded_rectangle((474, 700, 650, 786), radius=20, fill=(12, 18, 19, int(alpha * 0.82)), outline=(*GREEN, int(alpha * 0.56)), width=2)
    draw.text((501, 718), scene["metric"], font=pick_font(29), fill=(*CREAM, alpha))
    for index in range(4):
        y = 828 + index * 23
        draw.rounded_rectangle((60, y, 628, y + 7), radius=4, fill=(47, 54, 57, int(alpha * 0.66)))
        width = int((170 + index * 74) * ease_out(clamp((progress - 0.10 - index * 0.07) / 0.52)))
        draw.rounded_rectangle((60, y, 60 + width, y + 7), radius=4, fill=(*GREEN, alpha))
    draw.text((60, 924), scene["explain"], font=pick_font(21), fill=(*MUTED, alpha))


def _scene_reframe(base: Image.Image, layer: Image.Image, scene: dict[str, Any], t: float, alpha: int) -> None:
    progress = scene_progress(scene, t)
    box = (34, 624, WIDTH - 34, 958)
    _glass_panel(base, layer, box, alpha=alpha, glow=ORANGE, tint=(10, 8, 8))
    draw = ImageDraw.Draw(layer)
    draw.text((60, 650), scene["kicker"], font=pick_font(18), fill=(*ORANGE, alpha))

    old_alpha = int(alpha * (1 - 0.50 * ease_in_out(clamp((progress - 0.22) / 0.35))))
    draw.text((60, 710), scene["old"], font=pick_font(38), fill=(218, 218, 218, old_alpha))
    strike = int(270 * ease_out(clamp((progress - 0.18) / 0.31)))
    draw.line((56, 744, 56 + strike, 724), fill=(*ORANGE, alpha), width=7)

    new_enter = ease_out(clamp((progress - 0.37) / 0.30))
    new_y = int(803 + 26 * (1 - new_enter))
    _gradient_text(layer, scene["new"], pick_font(48), (60, new_y), GOLD, ORANGE, int(alpha * new_enter), new_enter)
    bar_width = int(536 * ease_out(clamp((progress - 0.48) / 0.30)))
    draw.rounded_rectangle((60, 882, 60 + bar_width, 889), radius=3, fill=(*GOLD, int(alpha * new_enter)))
    draw.text((60, 912), scene["explain"], font=pick_font(22), fill=(*MUTED, int(alpha * new_enter)))


def compose_premium_frame(image: Image.Image, t: float) -> Image.Image:
    base = _cinematic_base(image.convert("RGB"), t)
    layer = Image.new("RGBA", base.size, (0, 0, 0, 0))
    _brand_header(layer)
    scene = scene_at(t)
    alpha = scene_alpha(scene, t)
    renderer = {
        "real_question": _scene_real_question,
        "ability_chain": _scene_ability_chain,
        "release_signal": _scene_release_signal,
        "reframe": _scene_reframe,
    }[str(scene["id"])]
    renderer(base, layer, scene, t, alpha)
    _subtitle(layer, str(scene["spoken"]), alpha)

    draw = ImageDraw.Draw(layer)
    progress = int((WIDTH - 52) * clamp(t / PREVIEW_DURATION))
    draw.rounded_rectangle((26, HEIGHT - 18, WIDTH - 26, HEIGHT - 12), radius=3, fill=(255, 255, 255, 36))
    draw.rounded_rectangle((26, HEIGHT - 18, 26 + progress, HEIGHT - 12), radius=3, fill=(*ORANGE, 235))
    return Image.alpha_composite(base, layer).convert("RGB")


def render_preview(
    source: Path,
    output_dir: Path,
    duration: float = PREVIEW_DURATION,
    variant: str = "glass",
    atmosphere: float = 1.0,
    cover_source: Path | None = None,
    scenes: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None = None,
    cover_title: str = "",
    cover_hook: str = "",
    suggested_hooks: list[str] | None = None,
) -> dict[str, Any]:
    if variant not in SUPPORTED_VARIANTS:
        raise ValueError(f"不支持的样片版本：{variant}")
    if not 0.8 <= atmosphere <= 1.3:
        raise ValueError("光影氛围系数必须在0.8至1.3之间")
    output_dir.mkdir(parents=True, exist_ok=True)
    duration_label = int(round(duration))
    stem = {
        "glass": f"a2-premium-{duration_label}s",
        "frameless": f"a2-frameless-{duration_label}s",
        "cinematic": f"a2-cinematic-{duration_label}s",
    }[variant]
    atmosphere_percent = atmosphere_boost_percent(atmosphere) if variant == "cinematic" else 0
    if atmosphere_percent:
        stem += f"-light{atmosphere_percent}"
    silent = output_dir / f"{stem}-silent.mp4"
    final = output_dir / f"{stem}.mp4"
    decoder = subprocess.Popen(
        [
            FFMPEG,
            "-v",
            "error",
            "-i",
            str(source),
            "-t",
            f"{duration:.3f}",
            "-vf",
            f"scale={WIDTH}:{HEIGHT},fps={FPS}",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-",
        ],
        stdout=subprocess.PIPE,
    )
    encoder = subprocess.Popen(
        [
            FFMPEG,
            "-y",
            "-v",
            "error",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-s",
            f"{WIDTH}x{HEIGHT}",
            "-r",
            str(FPS),
            "-i",
            "-",
            "-an",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
            str(silent),
        ],
        stdin=subprocess.PIPE,
    )
    if decoder.stdout is None or encoder.stdin is None:
        raise RuntimeError("无法建立A2样片渲染管道")

    frame_bytes = WIDTH * HEIGHT * 3
    rendered_frames = 0
    selected_scenes = tuple(scenes or cinematic_scenes_for_duration(duration))
    while True:
        raw = decoder.stdout.read(frame_bytes)
        if len(raw) != frame_bytes:
            break
        frame = Image.frombytes("RGB", (WIDTH, HEIGHT), raw)
        t = rendered_frames / FPS
        if variant == "cinematic":
            composed = compose_cinematic_frame(
                frame,
                t,
                scenes=selected_scenes,
                total_duration=duration,
                atmosphere=atmosphere,
            )
        else:
            composer = compose_frameless_frame if variant == "frameless" else compose_premium_frame
            composed = composer(frame, t)
        encoder.stdin.write(composed.tobytes())
        rendered_frames += 1
    decoder.stdout.close()
    encoder.stdin.close()
    decoder.wait()
    encoder.wait()
    if decoder.returncode != 0 or encoder.returncode != 0:
        raise RuntimeError(f"A2样片渲染失败：decoder={decoder.returncode}, encoder={encoder.returncode}")

    run(
        [
            FFMPEG,
            "-y",
            "-v",
            "error",
            "-i",
            str(silent),
            "-i",
            str(source),
            "-t",
            f"{duration:.3f}",
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-shortest",
            str(final),
        ]
    )
    concept = {
        "style": {
            "glass": "A2 · 黑金科技骨架 + 芒果橙品牌温度",
            "frameless": "A2-1 · 无框电影排版 + 黑金芒果橙",
            "cinematic": "HyperFrames · 克制电影排版 + 宋体留白",
        }[variant]
        + (
            " · 完整64秒成片"
            if duration > THIRTY_SECOND_DURATION
            else (" · 30秒连续片段" if duration > PREVIEW_DURATION else "")
        )
        + (f" · 光影+{atmosphere_percent}%" if atmosphere_percent else ""),
        "variant": variant,
        "motion_intensity": "2/3",
        "atmosphere": atmosphere,
        "atmosphere_boost_percent": atmosphere_percent,
        "duration": duration,
        "source": str(source),
        "final": str(final),
        "scenes": list(selected_scenes if variant == "cinematic" else SCENES),
        "acceptance": [
            "四段效果逐句匹配口播语义",
            {
                "glass": "使用渐变光影、磨砂玻璃、遮罩揭示和空间光晕",
                "frameless": "移除大面积承载框，只保留软渐变、悬浮文字和空间光晕",
                "cinematic": "压低字号、扩大留白，每段只保留一个语义视觉锚点",
            }[variant],
            "真人面部保持清晰，不被主标题遮挡",
            *( ["12至30秒按真实转写时间轴继续拆分，学习、搜索、写作、作品逐项出现"] if duration > PREVIEW_DURATION else [] ),
            *( ["30至64秒继续按真实转写扩展使命、学习变化、能力链、私信引导和清单交付"] if duration > THIRTY_SECOND_DURATION else [] ),
            *( [f"只增强{atmosphere_percent}%氛围光，不整体提亮，不增加承载框"] if atmosphere_percent else [] ),
            "样片确认前不改整条视频和发布链",
        ],
    }
    selected_cover_source = cover_source if cover_source and cover_source.is_file() else source
    concept["cover_source"] = str(selected_cover_source)
    concept["cover_manifest"] = generate_viral_covers(
        selected_cover_source,
        output_dir,
        title=cover_title or "工具越强，越要保留人工核对",
        hook=cover_hook or "别急着追新工具，先核对工作流",
        suggested_hooks=suggested_hooks
        or [
            cover_title or "工具越强｜越要保留人工核对",
            cover_hook or "别急着追新工具｜先核对工作流",
            "AI时代｜把观点做成作品",
        ],
    )
    (output_dir / "concept.json").write_text(json.dumps(concept, ensure_ascii=False, indent=2), encoding="utf-8")
    return concept


def main() -> None:
    parser = argparse.ArgumentParser(description="渲染A2黑金×芒果橙12秒高级感样片")
    parser.add_argument("source", type=Path)
    parser.add_argument("output_dir", type=Path)
    parser.add_argument("--variant", choices=SUPPORTED_VARIANTS, default="glass")
    parser.add_argument("--duration", type=float, default=PREVIEW_DURATION)
    parser.add_argument("--atmosphere", type=float, default=1.0)
    args = parser.parse_args()
    result = render_preview(
        args.source,
        args.output_dir,
        duration=args.duration,
        variant=args.variant,
        atmosphere=args.atmosphere,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
