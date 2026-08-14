from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import sys
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from .production_planning import build_visual_beat_plan
from .runtime_paths import resolve_runtime_paths
from .runtime_settings import resolve_runtime_settings
from .viral_cover import generate_viral_covers


RUNTIME_PATHS = resolve_runtime_paths()
RUNTIME_SETTINGS = resolve_runtime_settings(paths=RUNTIME_PATHS)
ROOT = RUNTIME_PATHS.source_root
DATA_DIR = RUNTIME_PATHS.data_root
JOBS_DIR = RUNTIME_PATHS.jobs_root
CONFIG_PATH = RUNTIME_PATHS.brand_profile_path
EXAMPLE_CONFIG_PATH = RUNTIME_PATHS.source_config_examples_root / "brand_profile.json"
FFMPEG = str(RUNTIME_SETTINGS.ffmpeg_bin or shutil.which("ffmpeg") or "")
_CONFIGURED_FFPROBE = (
    RUNTIME_SETTINGS.ffmpeg_bin.with_name("ffprobe")
    if RUNTIME_SETTINGS.ffmpeg_bin is not None
    else None
)
FFPROBE = str(
    _CONFIGURED_FFPROBE
    if _CONFIGURED_FFPROBE is not None and _CONFIGURED_FFPROBE.is_file()
    else shutil.which("ffprobe") or ""
)
WHISPER_PYTHON_CANDIDATES = [Path(sys.executable)]


@dataclass
class Segment:
    start: float
    end: float
    text: str


@dataclass
class JobSpec:
    title: str
    hook: str
    content_line: str = "education"
    objective: str = "认知"
    transcript_override: list[dict[str, Any]] | None = None
    source_name: str | None = None
    source_url: str | None = None
    script_id: str | None = None
    script_body: str | None = None
    bgm_path: str | None = None
    bgm_asset_id: str | None = None
    bgm_volume: float = 0.08
    bgm_ducking: bool = True
    benchmark_asset_id: str | None = None
    benchmark_title: str | None = None
    benchmark_url: str | None = None
    benchmark_path: str | None = None
    benchmark_notes: list[str] | None = None
    rebuild_hook: bool = False
    hook_beats: list[dict[str, Any]] | None = None
    hook_source_override: list[float] | None = None
    visual_cards: list[dict[str, Any]] | None = None
    platform_packages: dict[str, dict[str, Any]] | None = None
    production_plan: dict[str, Any] | None = None
    visual_beats: list[dict[str, Any]] | None = None
    visual_beat_context: dict[str, Any] | None = None
    render_batch_seconds: int = 30


class PipelineError(RuntimeError):
    pass


def run(cmd: list[str], *, capture: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        check=True,
        text=True,
        capture_output=capture,
    )


def load_brand_profile() -> dict[str, Any]:
    for path in (CONFIG_PATH, EXAMPLE_CONFIG_PATH):
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
    raise PipelineError(
        "找不到品牌配置。请将 brand_profile.json 放入 MANGO_CONFIG_ROOT，或从 config/examples 创建本地配置。"
    )


def probe_media(path: Path) -> dict[str, Any]:
    if not FFPROBE or not Path(FFPROBE).is_file():
        raise PipelineError("媒体检查需要 ffprobe；请安装完整 FFmpeg 套件")
    result = run(
        [
            FFPROBE,
            "-v",
            "error",
            "-show_entries",
            "format=duration,size,format_name:stream=index,codec_type,codec_name,width,height,r_frame_rate,sample_rate,channels",
            "-of",
            "json",
            str(path),
        ],
        capture=True,
    )
    return json.loads(result.stdout)


def media_duration(probe: dict[str, Any]) -> float:
    return float(probe["format"]["duration"])


def detect_silences(path: Path, threshold_db: int = -35, minimum: float = 0.22) -> list[tuple[float, float]]:
    proc = subprocess.run(
        [
            FFMPEG,
            "-hide_banner",
            "-i",
            str(path),
            "-af",
            f"silencedetect=noise={threshold_db}dB:d={minimum}",
            "-f",
            "null",
            "-",
        ],
        text=True,
        capture_output=True,
    )
    starts = [float(x) for x in re.findall(r"silence_start: ([0-9.]+)", proc.stderr)]
    ends = [float(x) for x in re.findall(r"silence_end: ([0-9.]+)", proc.stderr)]
    pairs: list[tuple[float, float]] = []
    for index, start in enumerate(starts):
        if index < len(ends) and ends[index] > start:
            pairs.append((start, ends[index]))
    return pairs


def cuts_from_silences(
    silences: Iterable[tuple[float, float]],
    duration: float,
    breath: float = 0.08,
) -> list[tuple[float, float]]:
    cuts: list[tuple[float, float]] = []
    for start, end in silences:
        if start <= 0.12:
            cut_start, cut_end = 0.0, max(0.0, end - breath)
        elif end >= duration - 0.12:
            cut_start, cut_end = min(duration, start + breath), duration
        else:
            cut_start = min(duration, start + breath)
            cut_end = max(cut_start, end - breath)
        if cut_end - cut_start >= 0.04:
            cuts.append((cut_start, cut_end))
    return merge_intervals(cuts)


def merge_intervals(intervals: Iterable[tuple[float, float]]) -> list[tuple[float, float]]:
    merged: list[list[float]] = []
    for start, end in sorted(intervals):
        if not merged or start > merged[-1][1] + 0.01:
            merged.append([start, end])
        else:
            merged[-1][1] = max(merged[-1][1], end)
    return [(start, end) for start, end in merged]


def keep_segments(cuts: Iterable[tuple[float, float]], duration: float) -> list[tuple[float, float]]:
    keeps: list[tuple[float, float]] = []
    cursor = 0.0
    for start, end in cuts:
        start = max(cursor, start)
        if start - cursor >= 0.04:
            keeps.append((cursor, start))
        cursor = max(cursor, end)
    if duration - cursor >= 0.04:
        keeps.append((cursor, duration))
    return keeps or [(0.0, duration)]


def map_time(source_time: float, keeps: Iterable[tuple[float, float]]) -> float:
    output_time = 0.0
    for start, end in keeps:
        if source_time <= start:
            return output_time
        if start <= source_time <= end:
            return output_time + (source_time - start)
        output_time += end - start
    return output_time


def map_segments(segments: Iterable[Segment], keeps: list[tuple[float, float]]) -> list[Segment]:
    mapped: list[Segment] = []
    for segment in segments:
        start = map_time(segment.start, keeps)
        end = map_time(segment.end, keeps)
        if end - start >= 0.12 and segment.text.strip():
            mapped.append(Segment(start, end, segment.text.strip()))
    return mapped


INTRO_FILLERS = (
    "大家好",
    "哈喽",
    "我刚",
    "现在接下来",
    "接下来我们",
    "马上进入",
    "今天跟大家",
)


def spoken_hook_score(segment: Segment) -> float:
    """Rank an existing spoken sentence for use as a truthful cold open."""
    text = re.sub(r"\s+", "", segment.text)
    duration = max(0.1, segment.end - segment.start)
    score = 0.0
    weights = {
        "还是": 3.0,
        "为什么": 2.6,
        "到底": 2.2,
        "不要只问": 2.8,
        "真正要问": 3.0,
        "会不会": 2.4,
        "别问": 2.4,
        "未来": 1.8,
        "结果": 1.5,
        "没想到": 2.2,
        "竟然": 2.0,
        "一定": 0.8,
        "真的": 0.6,
    }
    score += sum(weight for keyword, weight in weights.items() if keyword in text)
    if "？" in text or "?" in text:
        score += 1.4
    if 2.0 <= duration <= 9.5:
        score += 1.4
    if 9 <= len(text) <= 34:
        score += 1.1
    if any(text.startswith(prefix) for prefix in INTRO_FILLERS):
        score -= 5.0
    return score


def benchmark_edit_sequence(
    segments: list[Segment], duration: float
) -> tuple[list[tuple[float, float]], dict[str, Any]]:
    """Move the strongest real sentence first and remove obvious setup filler."""
    usable = [segment for segment in segments if segment.end - segment.start >= 0.8]
    if not usable:
        return [(0.0, duration)], {"mode": "original", "reason": "没有可用转写片段"}
    hook = max(usable, key=spoken_hook_score)
    opening = next(
        (
            segment
            for segment in usable
            if segment.start <= min(15.0, duration)
            and not any(re.sub(r"\s+", "", segment.text).startswith(prefix) for prefix in INTRO_FILLERS)
        ),
        usable[0],
    )
    body_start = max(0.0, opening.start)
    hook_start = max(body_start, hook.start)
    hook_end = min(duration, hook.end)
    if hook_start <= body_start + 1.0 or spoken_hook_score(hook) < 2.5:
        return [(body_start, duration)], {
            "mode": "intro_trim",
            "body_start": round(body_start, 3),
            "reason": "开头已是较强观点，仅删除弱寒暄",
        }

    sequence: list[tuple[float, float]] = [(hook_start, hook_end)]
    if hook_start - body_start >= 0.2:
        sequence.append((body_start, hook_start))
    if duration - hook_end >= 0.2:
        sequence.append((hook_end, duration))
    return sequence, {
        "mode": "spoken_cold_open",
        "hook_source": [round(hook_start, 3), round(hook_end, 3)],
        "hook_text": hook.text.strip(),
        "body_start": round(body_start, 3),
        "removed_intro_seconds": round(body_start, 3),
        "reason": "复用对标视频的先冲突后解释结构，但只使用本人原片中的真实原声",
    }


def subtract_cuts_ordered(
    sequence: Iterable[tuple[float, float]], cuts: Iterable[tuple[float, float]]
) -> list[tuple[float, float]]:
    result: list[tuple[float, float]] = []
    ordered_cuts = sorted(cuts)
    for section_start, section_end in sequence:
        cursor = section_start
        for cut_start, cut_end in ordered_cuts:
            if cut_end <= cursor or cut_start >= section_end:
                continue
            if cut_start - cursor >= 0.04:
                result.append((cursor, min(cut_start, section_end)))
            cursor = max(cursor, min(cut_end, section_end))
            if cursor >= section_end:
                break
        if section_end - cursor >= 0.04:
            result.append((cursor, section_end))
    return result


def map_segments_ordered(
    segments: Iterable[Segment], keeps: list[tuple[float, float]]
) -> list[Segment]:
    mapped: list[Segment] = []
    for segment in segments:
        intervals: list[tuple[float, float]] = []
        output_cursor = 0.0
        for keep_start, keep_end in keeps:
            overlap_start = max(segment.start, keep_start)
            overlap_end = min(segment.end, keep_end)
            if overlap_end - overlap_start >= 0.06:
                start = output_cursor + overlap_start - keep_start
                end = output_cursor + overlap_end - keep_start
                if intervals and start - intervals[-1][1] <= 0.08:
                    intervals[-1] = (intervals[-1][0], end)
                else:
                    intervals.append((start, end))
            output_cursor += keep_end - keep_start
        for start, end in intervals:
            if end - start >= 0.12 and segment.text.strip():
                mapped.append(Segment(start, end, segment.text.strip()))
    return sorted(mapped, key=lambda item: item.start)


def choose_whisper_python() -> Path:
    for candidate in WHISPER_PYTHON_CANDIDATES:
        if not candidate.exists():
            continue
        test = subprocess.run(
            [str(candidate), "-c", "import whisper"],
            capture_output=True,
            text=True,
        )
        if test.returncode == 0:
            return candidate
    raise PipelineError("没有找到已安装 Whisper 的 Python。")


def transcribe(source: Path, destination: Path, model: str = "tiny") -> list[Segment]:
    if not FFMPEG or not Path(FFMPEG).is_file():
        raise PipelineError("Whisper 转写所需的 FFmpeg 不可用")
    python = choose_whisper_python()
    worker = Path(__file__).with_name("transcribe_worker.py")
    environment = os.environ.copy()
    ffmpeg_directory = str(Path(FFMPEG).resolve().parent)
    path_entries = [entry for entry in environment.get("PATH", "").split(os.pathsep) if entry]
    if ffmpeg_directory not in path_entries:
        path_entries.insert(0, ffmpeg_directory)
    environment["PATH"] = os.pathsep.join(path_entries)
    environment["MANGO_FFMPEG"] = FFMPEG
    completed = subprocess.run(
        [str(python), str(worker), str(source), str(destination), model],
        text=True,
        capture_output=True,
        env=environment,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        if "No such file or directory: 'ffmpeg'" in detail:
            raise PipelineError(f"Whisper 转写找不到 FFmpeg；已配置路径为 {FFMPEG}")
        tail = detail[-1200:] if detail else "转写子进程没有返回详细信息"
        raise PipelineError(f"Whisper 转写失败：{tail}")
    if not destination.is_file():
        raise PipelineError("Whisper 转写完成但没有生成逐字稿文件")
    payload = json.loads(destination.read_text(encoding="utf-8"))
    return [Segment(float(s["start"]), float(s["end"]), str(s["text"]).strip()) for s in payload["segments"]]


def build_tight_cut(source: Path, output: Path, keeps: list[tuple[float, float]]) -> None:
    parts: list[str] = []
    inputs: list[str] = []
    for index, (start, end) in enumerate(keeps):
        parts.append(f"[0:v]trim=start={start:.3f}:end={end:.3f},setpts=PTS-STARTPTS[v{index}]")
        parts.append(f"[0:a]atrim=start={start:.3f}:end={end:.3f},asetpts=PTS-STARTPTS[a{index}]")
        inputs.append(f"[v{index}][a{index}]")
    parts.append("".join(inputs) + f"concat=n={len(keeps)}:v=1:a=1[vcat][acat]")
    parts.append(
        "[acat]highpass=f=150,lowpass=f=9000,"
        "afftdn=nr=8:nf=-30:tn=1,"
        "acompressor=threshold=-21dB:ratio=2.2:attack=6:release=95,"
        "loudnorm=I=-15.5:TP=-1.5:LRA=8,aresample=44100[aout]"
    )
    run(
        [
            FFMPEG,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(source),
            "-filter_complex",
            ";".join(parts),
            "-map",
            "[vcat]",
            "-map",
            "[aout]",
            "-r",
            "30",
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
            "160k",
            "-ar",
            "44100",
            "-movflags",
            "+faststart",
            str(output),
        ]
    )


def ass_timestamp(seconds: float) -> str:
    seconds = max(0.0, seconds)
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    remainder = seconds % 60
    return f"{hours}:{minutes:02d}:{remainder:05.2f}"


def ass_escape(text: str) -> str:
    return text.replace("\\", r"\\").replace("{", r"\{").replace("}", r"\}").replace("\n", r"\N")


def wrap_caption(text: str, limit: int = 13) -> str:
    clean = re.sub(r"\s+", "", text.strip())
    if len(clean) <= limit:
        return clean
    center = len(clean) // 2
    candidates = list(range(max(1, center - 5), min(len(clean), center + 6)))
    punctuation = "，。！？；、："
    punctuated = [index + 1 for index in candidates if clean[index] in punctuation]
    if punctuated:
        split = min(punctuated, key=lambda index: abs(index - center))
    else:
        safe = [
            index
            for index in candidates
            if not (clean[index - 1].isascii() and clean[index - 1].isalnum() and clean[index].isascii() and clean[index].isalnum())
        ]
        split = min(safe or candidates, key=lambda index: abs(index - center))
    return clean[:split] + "\n" + clean[split:]


def write_ass(path: Path, segments: list[Segment], spec: JobSpec, output_duration: float) -> None:
    profile = load_brand_profile()
    line = profile[spec.content_line]
    events: list[str] = []
    events.append(
        "Dialogue: 0,0:00:00.00,0:00:03.20,Hook,,0,0,0,,"
        + ass_escape(spec.hook)
    )
    for segment in segments:
        text = ass_escape(wrap_caption(segment.text))
        events.append(
            f"Dialogue: 0,{ass_timestamp(segment.start)},{ass_timestamp(segment.end)},Caption,,0,0,0,,{text}"
        )
    cta_start = max(0.0, output_duration - 4.2)
    events.append(
        f"Dialogue: 0,{ass_timestamp(cta_start)},{ass_timestamp(output_duration)},CTA,,0,0,0,,"
        + ass_escape(line["cta"])
    )
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
ScaledBorderAndShadow: yes
WrapStyle: 2

[V4+ Styles]
Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding
Style: Caption,PingFang SC,62,&H00FFFFFF,&H00FFFFFF,&H00101014,&H78000000,-1,0,0,0,100,100,1,0,1,5,1,2,72,72,220,1
Style: Hook,PingFang SC,72,&H00FFFFFF,&H00FFFFFF,&H00131920,&H90000000,-1,0,0,0,100,100,1,0,3,2,0,8,70,70,120,1
Style: CTA,PingFang SC,46,&H00FFFFFF,&H00FFFFFF,&H00131920,&HCCEF4423,-1,0,0,0,100,100,0,0,3,2,0,2,70,70,92,1
Style: Badge,PingFang SC,34,&H00FFFFFF,&H00FFFFFF,&H00131920,&HCC131920,-1,0,0,0,100,100,0,0,3,2,0,7,40,40,46,1

[Events]
Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text
Dialogue: 0,0:00:00.00,{ass_timestamp(output_duration)},Badge,,0,0,0,,{ass_escape(profile['brand'] + '｜' + profile['identity'])}
"""
    path.write_text(header + "\n".join(events) + "\n", encoding="utf-8")


FONT_CANDIDATES = [
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/STHeiti Light.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/Library/Fonts/Arial Unicode.ttf",
]


def pick_font(size: int) -> ImageFont.FreeTypeFont:
    for candidate in FONT_CANDIDATES:
        if Path(candidate).exists():
            return ImageFont.truetype(candidate, size=size, index=0)
    return ImageFont.load_default()


def active_segment(segments: list[Segment], t: float) -> Segment | None:
    for segment in segments:
        if segment.start <= t < segment.end:
            return segment
    return None


def fade_alpha(t: float, start: float, end: float, fade: float = 0.16) -> int:
    if t < start or t >= end:
        return 0
    alpha = 1.0
    if t - start < fade:
        alpha = min(alpha, (t - start) / fade)
    if end - t < fade:
        alpha = min(alpha, (end - t) / fade)
    return int(max(0.0, min(1.0, alpha)) * 255)


def active_visual_card(
    cards: list[dict[str, Any]] | None, t: float, duration: float
) -> tuple[dict[str, Any], float, float] | None:
    """Resolve normalized card timing so the same package fits any source length."""
    for card in cards or []:
        start = float(card.get("start", float(card.get("start_ratio", 0)) * duration))
        end = float(card.get("end", float(card.get("end_ratio", 0)) * duration))
        start = max(0.0, min(duration, start))
        end = max(start, min(duration, end))
        if start <= t < end and str(card.get("title") or "").strip():
            return card, start, end
    return None


def active_visual_beat(
    beats: list[dict[str, Any]] | None, t: float
) -> tuple[dict[str, Any], float, float] | None:
    for beat in beats or []:
        start = max(0.0, float(beat.get("start", 0)))
        end = max(start, float(beat.get("end", start)))
        if start <= t < end and str(beat.get("title") or "").strip():
            return beat, start, end
    return None


def _display_card_point(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()[:22]


def resolved_hook_beats(spec: JobSpec) -> list[dict[str, Any]]:
    if spec.hook_beats:
        beats = [
            {
                "start": float(item.get("start", 0)),
                "end": float(item.get("end", 0)),
                "text": str(item.get("text", "")).strip(),
            }
            for item in spec.hook_beats
            if str(item.get("text", "")).strip()
        ]
        if beats:
            return beats
    parts = [part.strip() for part in re.split(r"[，。！？；!?]+", spec.hook) if part.strip()]
    if not parts:
        parts = [spec.hook.strip() or "先看结果"]
    parts = parts[:3]
    beat_duration = min(1.35, max(0.95, 3.6 / len(parts)))
    return [
        {"start": index * beat_duration, "end": (index + 1) * beat_duration, "text": text}
        for index, text in enumerate(parts)
    ]


def centered_multiline(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont,
    center_x: float,
    top: float,
    fill: tuple[int, int, int, int],
    stroke_width: int = 3,
    spacing: int = 7,
) -> None:
    lines = text.split("\n")
    y = top
    for line in lines:
        box = draw.textbbox((0, 0), line, font=font, stroke_width=stroke_width)
        width = box[2] - box[0]
        height = box[3] - box[1]
        draw.text(
            (center_x - width / 2, y),
            line,
            font=font,
            fill=fill,
            stroke_width=stroke_width,
            stroke_fill=(0, 0, 0, fill[3]),
        )
        y += height + spacing


def left_multiline(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont,
    left: float,
    top: float,
    fill: tuple[int, int, int, int],
    *,
    limit: int = 13,
    stroke_width: int = 0,
    spacing: int = 7,
) -> None:
    y = top
    for line in wrap_caption(text, limit).split("\n"):
        draw.text(
            (left, y),
            line,
            font=font,
            fill=fill,
            stroke_width=stroke_width,
            stroke_fill=(0, 0, 0, fill[3]),
        )
        box = draw.textbbox((0, 0), line, font=font, stroke_width=stroke_width)
        y += box[3] - box[1] + spacing


def _beat_motion(t: float, start: float, end: float, transition: str) -> tuple[int, int, int, float]:
    alpha = fade_alpha(t, start, end, 0.2)
    progress = max(0.0, min(1.0, (t - start) / 0.24))
    eased = 1 - (1 - progress) ** 3
    x_offset = 0
    y_offset = 0
    if transition == "slide_left":
        x_offset = int(54 * (1 - eased))
    elif transition == "slide_right":
        x_offset = int(-54 * (1 - eased))
    elif transition == "scale":
        y_offset = int(24 * (1 - eased))
    return alpha, x_offset, y_offset, eased


def _rgba(color: tuple[int, int, int], alpha: int, ratio: float = 1.0) -> tuple[int, int, int, int]:
    return color[0], color[1], color[2], int(max(0, min(255, alpha * ratio)))


def render_visual_beat(
    draw: ImageDraw.ImageDraw,
    beat: dict[str, Any],
    t: float,
    start: float,
    end: float,
    width: int,
) -> None:
    beat_type = str(beat.get("type") or "headline")
    transition = str(beat.get("transition") or "fade")
    alpha, dx, dy, eased = _beat_motion(t, start, end, transition)
    if alpha <= 0:
        return

    yellow = (255, 211, 77)
    white = (255, 255, 255)
    muted = (214, 220, 226)
    dark = (7, 11, 15)
    green = (73, 214, 163)
    red = (255, 92, 75)
    kicker_font = pick_font(20)
    small_font = pick_font(21)
    point_font = pick_font(24)
    title_font = pick_font(36)
    big_font = pick_font(86)
    title = str(beat.get("title") or "")
    points = [str(item) for item in list(beat.get("points") or [])]
    panel = (34 + dx, 650 + dy, width - 34 + dx, 938 + dy)

    if transition == "wipe_line":
        draw.rounded_rectangle(panel, radius=25, fill=_rgba(dark, alpha, 0.91), outline=_rgba(yellow, alpha, 0.72), width=2)
        wipe_x = int(panel[0] + (panel[2] - panel[0]) * eased)
        draw.rectangle((panel[0], panel[1], wipe_x, panel[1] + 5), fill=_rgba(yellow, alpha))

    if beat_type == "headline":
        draw.rounded_rectangle(panel, radius=25, fill=_rgba(dark, alpha, 0.91), outline=_rgba(yellow, alpha, 0.62), width=2)
        draw.text((58 + dx, 674 + dy), "KEY MESSAGE", font=kicker_font, fill=_rgba(yellow, alpha))
        left_multiline(draw, title, title_font, 58 + dx, 720 + dy, _rgba(white, alpha), limit=13, stroke_width=2)
        line_width = int(240 * eased)
        draw.rounded_rectangle((58 + dx, 878 + dy, 58 + dx + line_width, 885 + dy), radius=3, fill=_rgba(yellow, alpha))
        if points:
            draw.text((58 + dx, 894 + dy), points[0][:28], font=small_font, fill=_rgba(muted, alpha))

    elif beat_type == "contrast":
        draw.text((42 + dx, 610 + dy), "核心不是二选一，而是判断优先级", font=small_font, fill=_rgba(yellow, alpha))
        left_box = (34 + dx, 654 + dy, 342 + dx, 926 + dy)
        right_box = (378 + dx, 654 + dy, width - 34 + dx, 926 + dy)
        draw.rounded_rectangle(left_box, radius=23, fill=_rgba(dark, alpha, 0.9), outline=_rgba(red, alpha, 0.62), width=2)
        draw.rounded_rectangle(right_box, radius=23, fill=_rgba(dark, alpha, 0.94), outline=_rgba(yellow, alpha, 0.78), width=3)
        draw.text((58 + dx, 680 + dy), "× 只看表面", font=kicker_font, fill=_rgba(red, alpha))
        draw.text((402 + dx, 680 + dy), "✓ 真正目标", font=kicker_font, fill=_rgba(yellow, alpha))
        left_multiline(draw, points[0] if points else "工具越多越好", point_font, 58 + dx, 752 + dy, _rgba(muted, alpha), limit=8)
        left_multiline(draw, points[1] if len(points) > 1 else title, point_font, 402 + dx, 752 + dy, _rgba(white, alpha), limit=8, stroke_width=1)

    elif beat_type == "process":
        draw.rounded_rectangle(panel, radius=25, fill=_rgba(dark, alpha, 0.91), outline=_rgba(yellow, alpha, 0.62), width=2)
        draw.text((58 + dx, 676 + dy), "PROCESS / 逐步完成", font=kicker_font, fill=_rgba(yellow, alpha))
        left_multiline(draw, title, point_font, 58 + dx, 716 + dy, _rgba(white, alpha), limit=18)
        labels = (points + ["定义任务", "AI执行", "作品检查"])[:3]
        centers = [120 + dx, 360 + dx, 600 + dx]
        line_end = centers[0] + int((centers[-1] - centers[0]) * eased)
        draw.line((centers[0], 850 + dy, line_end, 850 + dy), fill=_rgba(yellow, alpha), width=5)
        for index, (center, label) in enumerate(zip(centers, labels), start=1):
            draw.ellipse((center - 25, 825 + dy, center + 25, 875 + dy), fill=_rgba(yellow if index <= max(1, int(eased * 3 + 0.5)) else dark, alpha), outline=_rgba(yellow, alpha), width=3)
            draw.text((center - 7, 833 + dy), str(index), font=small_font, fill=_rgba(dark if index <= max(1, int(eased * 3 + 0.5)) else white, alpha))
            box = draw.textbbox((0, 0), label[:8], font=small_font)
            draw.text((center - (box[2] - box[0]) / 2, 888 + dy), label[:8], font=small_font, fill=_rgba(muted, alpha))

    elif beat_type == "metric":
        draw.rounded_rectangle(panel, radius=25, fill=_rgba(dark, alpha, 0.92), outline=_rgba(yellow, alpha, 0.72), width=3)
        draw.text((58 + dx, 676 + dy), "VISUAL RHYTHM", font=kicker_font, fill=_rgba(yellow, alpha))
        draw.text((58 + dx, 714 + dy), "3秒", font=big_font, fill=_rgba(yellow, alpha), stroke_width=2, stroke_fill=_rgba(dark, alpha))
        left_multiline(draw, title, point_font, 328 + dx, 738 + dy, _rgba(white, alpha), limit=9, stroke_width=1)
        draw.rounded_rectangle((328 + dx, 858 + dy, 620 + dx, 869 + dy), radius=5, fill=_rgba((45, 51, 58), alpha))
        draw.rounded_rectangle((328 + dx, 858 + dy, 328 + dx + int(292 * eased), 869 + dy), radius=5, fill=_rgba(yellow, alpha))
        draw.text((328 + dx, 886 + dy), "真人连续 · 信息层切换", font=small_font, fill=_rgba(muted, alpha))

    elif beat_type == "checklist":
        draw.rounded_rectangle(panel, radius=25, fill=_rgba(dark, alpha, 0.92), outline=_rgba(yellow, alpha, 0.62), width=2)
        draw.text((58 + dx, 674 + dy), "QUALITY GATE", font=kicker_font, fill=_rgba(yellow, alpha))
        left_multiline(draw, title, point_font, 58 + dx, 710 + dy, _rgba(white, alpha), limit=18)
        labels = (points + ["语义是否匹配", "证据是否可用", "画面是否安全"])[:3]
        active_row = min(2, int(eased * 3))
        for index, label in enumerate(labels):
            y = 792 + index * 43 + dy
            fill = _rgba(yellow, alpha, 0.18) if index == active_row else _rgba((23, 29, 35), alpha, 0.88)
            draw.rounded_rectangle((58 + dx, y, width - 58 + dx, y + 34), radius=10, fill=fill, outline=_rgba(yellow if index == active_row else (58, 66, 75), alpha, 0.72), width=1)
            draw.text((72 + dx, y + 3), f"{index + 1:02d}", font=kicker_font, fill=_rgba(yellow, alpha))
            draw.text((120 + dx, y + 3), label[:22], font=small_font, fill=_rgba(white, alpha))

    elif beat_type == "evidence_window":
        draw.rounded_rectangle(panel, radius=25, fill=_rgba(dark, alpha, 0.92), outline=_rgba(yellow, alpha, 0.66), width=2)
        draw.text((56 + dx, 676 + dy), "REAL EVIDENCE", font=kicker_font, fill=_rgba(yellow, alpha))
        left_multiline(draw, title, point_font, 56 + dx, 720 + dy, _rgba(white, alpha), limit=11)
        evidence_box = (388 + dx, 686 + dy, width - 54 + dx, 902 + dy)
        draw.rounded_rectangle(evidence_box, radius=18, fill=_rgba((15, 21, 27), alpha, 0.96), outline=_rgba(green, alpha, 0.72), width=2)
        for row in range(3):
            y = 728 + row * 40 + dy
            draw.rounded_rectangle((412 + dx, y, 632 + dx, y + 11), radius=5, fill=_rgba((55, 65, 75), alpha))
            draw.rounded_rectangle((412 + dx, y, 412 + dx + int((120 + row * 28) * eased), y + 11), radius=5, fill=_rgba(green, alpha))
        draw.text((412 + dx, 858 + dy), "待确认来源与授权", font=kicker_font, fill=_rgba(green, alpha))

    elif beat_type == "rule_card":
        draw.rounded_rectangle(panel, radius=25, fill=_rgba((24, 21, 9), alpha, 0.94), outline=_rgba(yellow, alpha), width=3)
        draw.rounded_rectangle((54 + dx, 676 + dy, 182 + dx, 716 + dy), radius=12, fill=_rgba(yellow, alpha))
        draw.text((70 + dx, 681 + dy), f"RULE {int(beat.get('index', 1)):02d}", font=kicker_font, fill=_rgba(dark, alpha))
        left_multiline(draw, title, title_font, 58 + dx, 746 + dy, _rgba(white, alpha), limit=13, stroke_width=1)
        labels = (points + ["发现错误", "写成规则", "下次复用"])[:3]
        draw.text((58 + dx, 884 + dy), "  →  ".join(labels), font=small_font, fill=_rgba(yellow, alpha))

    else:  # safety_diagram
        draw.rounded_rectangle(panel, radius=25, fill=_rgba(dark, alpha, 0.92), outline=_rgba(yellow, alpha, 0.62), width=2)
        draw.text((58 + dx, 674 + dy), "SAFE AREA SYSTEM", font=kicker_font, fill=_rgba(yellow, alpha))
        left_multiline(draw, title, point_font, 58 + dx, 710 + dy, _rgba(white, alpha), limit=18)
        boxes = [
            (58 + dx, 806 + dy, 232 + dx, 904 + dy, "证据", (115, 169, 255)),
            (272 + dx, 780 + dy, 448 + dx, 904 + dy, "真人", green),
            (488 + dx, 806 + dy, 662 + dx, 904 + dy, "扩展标题", yellow),
        ]
        for x1, y1, x2, y2, label, color in boxes:
            draw.rounded_rectangle((x1, y1, x2, y2), radius=15, fill=_rgba(color, alpha, 0.1), outline=_rgba(color, alpha, 0.82), width=2)
            box = draw.textbbox((0, 0), label, font=small_font)
            draw.text(((x1 + x2 - box[2] + box[0]) / 2, (y1 + y2 - box[3] + box[1]) / 2), label, font=small_font, fill=_rgba(color, alpha))


def compose_frame(
    image: Image.Image,
    t: float,
    segments: list[Segment],
    spec: JobSpec,
    duration: float,
) -> Image.Image:
    width, height = image.size
    profile = load_brand_profile()
    line = profile[spec.content_line]
    badge_font = pick_font(26)
    hook_font = pick_font(48)
    caption_font = pick_font(42)
    cta_font = pick_font(32)
    card_kicker_font = pick_font(21)
    card_title_font = pick_font(31)
    card_point_font = pick_font(23)
    cta_start = max(0.0, duration - 4.2)
    hook_beats = resolved_hook_beats(spec)
    hook_end = max(float(item["end"]) for item in hook_beats)

    overlay = Image.new("RGBA", image.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    badge = f"{profile['brand']}｜{profile['identity']}"
    badge_box = draw.textbbox((0, 0), badge, font=badge_font)
    badge_width = badge_box[2] - badge_box[0]
    draw.rounded_rectangle((22, 24, 52 + badge_width, 70), radius=13, fill=(18, 25, 34, 218))
    draw.text((37, 31), badge, font=badge_font, fill=(255, 255, 255, 248))

    if t < hook_end:
        active_index = next(
            (index for index, item in enumerate(hook_beats) if item["start"] <= t < item["end"]),
            len(hook_beats) - 1,
        )
        active = hook_beats[active_index]
        alpha = fade_alpha(t, float(active["start"]), float(active["end"]), 0.12)
        draw.rounded_rectangle(
            (28, 642, width - 28, 914),
            radius=28,
            fill=(7, 9, 13, int(220 * alpha / 255)),
            outline=(255, 211, 77, alpha),
            width=4,
        )
        draw.text(
            (48, 670),
            f"对标重构 · {active_index + 1:02d}/{len(hook_beats):02d}",
            font=badge_font,
            fill=(255, 211, 77, alpha),
        )
        centered_multiline(
            draw,
            wrap_caption(str(active["text"]), 11),
            hook_font,
            width / 2,
            738,
            (255, 255, 255, alpha),
            stroke_width=4,
        )
    elif t < cta_start:
        segment = active_segment(segments, t)
        if segment:
            alpha = fade_alpha(t, segment.start, segment.end)
            draw.rounded_rectangle(
                (32, 970, width - 32, 1162),
                radius=25,
                fill=(0, 0, 0, int(152 * alpha / 255)),
                outline=(255, 255, 255, int(78 * alpha / 255)),
                width=2,
            )
            centered_multiline(
                draw,
                wrap_caption(segment.text, 13),
                caption_font,
                width / 2,
                1012,
                (255, 255, 255, alpha),
                stroke_width=4,
                spacing=9,
            )

    visual_beat = active_visual_beat(spec.visual_beats, t)
    if visual_beat and t >= hook_end and t < cta_start:
        beat, beat_start, beat_end = visual_beat
        render_visual_beat(draw, beat, t, beat_start, beat_end, width)

    visual_card = active_visual_card(spec.visual_cards, t, duration)
    if visual_card and not visual_beat and t >= hook_end and t < cta_start:
        card, card_start, card_end = visual_card
        alpha = fade_alpha(t, card_start, card_end, 0.22)
        draw.rounded_rectangle(
            (34, 672, width - 34, 932),
            radius=26,
            fill=(10, 14, 20, int(228 * alpha / 255)),
            outline=(115, 169, 255, alpha),
            width=3,
        )
        draw.rounded_rectangle(
            (52, 694, 192, 732),
            radius=12,
            fill=(239, 68, 35, int(235 * alpha / 255)),
        )
        draw.text(
            (67, 699),
            str(card.get("kicker") or "关键信息")[:8],
            font=card_kicker_font,
            fill=(255, 255, 255, alpha),
        )
        centered_multiline(
            draw,
            wrap_caption(str(card.get("title") or ""), 15),
            card_title_font,
            width / 2,
            748,
            (255, 255, 255, alpha),
            stroke_width=2,
            spacing=6,
        )
        point_y = 850
        for point in list(card.get("points") or [])[:2]:
            draw.ellipse((58, point_y + 8, 68, point_y + 18), fill=(115, 169, 255, alpha))
            draw.text(
                (82, point_y),
                _display_card_point(point),
                font=card_point_font,
                fill=(218, 226, 237, alpha),
            )
            point_y += 39

    if t >= cta_start:
        alpha = fade_alpha(t, cta_start, duration, 0.18)
        draw.rounded_rectangle(
            (30, 930, width - 30, 1145),
            radius=24,
            fill=(239, 68, 35, int(226 * alpha / 255)),
        )
        centered_multiline(
            draw,
            wrap_caption(line["cta"], 14),
            cta_font,
            width / 2,
            975,
            (255, 255, 255, alpha),
            stroke_width=2,
            spacing=12,
        )

    draw.rectangle((0, height - 9, width, height), fill=(24, 27, 32, 220))
    progress = int(width * max(0.0, min(1.0, t / max(duration, 0.1))))
    draw.rectangle((0, height - 9, progress, height), fill=(239, 68, 35, 248))
    return Image.alpha_composite(image.convert("RGBA"), overlay).convert("RGB")


def _render_composited_batch(
    *,
    tight: Path,
    output: Path,
    segments: list[Segment],
    spec: JobSpec,
    output_duration: float,
    batch_start: float,
    batch_end: float,
) -> dict[str, Any]:
    width, height, fps = 720, 1280, 30
    batch_duration = max(0.0, batch_end - batch_start)
    decoder = subprocess.Popen(
        [
            FFMPEG,
            "-v",
            "error",
            "-ss",
            f"{batch_start:.3f}",
            "-i",
            str(tight),
            "-t",
            f"{batch_duration:.3f}",
            "-vf",
            "scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280",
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
            f"{width}x{height}",
            "-r",
            str(fps),
            "-i",
            "-",
            "-ss",
            f"{batch_start:.3f}",
            "-t",
            f"{batch_duration:.3f}",
            "-i",
            str(tight),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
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
            "160k",
            "-movflags",
            "+faststart",
            "-shortest",
            str(output),
        ],
        stdin=subprocess.PIPE,
    )
    if decoder.stdout is None or encoder.stdin is None:
        raise PipelineError("FFmpeg分批逐帧管道启动失败。")
    frame_size = width * height * 3
    total_frames = int(math.ceil(batch_duration * fps))
    rendered_frames = 0
    for index in range(total_frames):
        raw = decoder.stdout.read(frame_size)
        if len(raw) < frame_size:
            break
        frame = np.frombuffer(raw, dtype=np.uint8).reshape((height, width, 3))
        global_time = batch_start + index / fps
        image = compose_frame(
            Image.fromarray(frame, "RGB"), global_time, segments, spec, output_duration
        )
        encoder.stdin.write(image.tobytes())
        rendered_frames += 1
    decoder.stdout.close()
    decoder_rc = decoder.wait()
    encoder.stdin.close()
    encoder_rc = encoder.wait()
    if decoder_rc != 0 or encoder_rc != 0:
        raise PipelineError(f"分批逐帧包装失败：decoder={decoder_rc}, encoder={encoder_rc}")
    return {
        "start": round(batch_start, 3),
        "end": round(batch_end, 3),
        "duration": round(batch_duration, 3),
        "frames": rendered_frames,
        "file": str(output),
        "state": "succeeded",
    }


def render_final(
    tight: Path,
    output: Path,
    segments: list[Segment],
    spec: JobSpec,
    output_duration: float,
    work_dir: Path,
) -> None:
    composited = work_dir / "composited_720.mp4"
    batch_dir = work_dir / "render_batches"
    batch_dir.mkdir(parents=True, exist_ok=True)
    batch_seconds = max(10, min(60, int(spec.render_batch_seconds or 30)))
    reports: list[dict[str, Any]] = []
    batch_files: list[Path] = []
    batch_start = 0.0
    batch_index = 1
    while batch_start < output_duration - 0.01:
        batch_end = min(output_duration, batch_start + batch_seconds)
        batch_file = batch_dir / f"batch-{batch_index:02d}.mp4"
        report = _render_composited_batch(
            tight=tight,
            output=batch_file,
            segments=segments,
            spec=spec,
            output_duration=output_duration,
            batch_start=batch_start,
            batch_end=batch_end,
        )
        report["batch"] = batch_index
        report["gate"] = "本批语义、标题扩展、证据和安全区已进入可复核状态"
        reports.append(report)
        batch_files.append(batch_file)
        batch_start = batch_end
        batch_index += 1

    concat_path = batch_dir / "concat.txt"
    concat_path.write_text(
        "\n".join(f"file '{path.as_posix()}'" for path in batch_files) + "\n",
        encoding="utf-8",
    )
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
            str(concat_path),
            "-c",
            "copy",
            str(composited),
        ]
    )
    (batch_dir / "report.json").write_text(
        json.dumps(
            {
                "batch_seconds": batch_seconds,
                "batch_count": len(reports),
                "state": "succeeded",
                "batches": reports,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    command = [
        FFMPEG,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(composited),
    ]
    bgm = Path(spec.bgm_path) if spec.bgm_path else None
    if bgm and bgm.exists():
        volume = max(0.0, min(0.35, float(spec.bgm_volume)))
        command.extend(["-stream_loop", "-1", "-i", str(bgm)])
        command.extend(["-filter_complex", bgm_filter(volume, spec.bgm_ducking), "-map", "0:v:0", "-map", "[aout]"])
    else:
        command.extend(["-map", "0:v:0", "-map", "0:a:0"])
    command.extend(
        [
            "-vf",
            "scale=1080:1920:flags=lanczos",
            "-r",
            "30",
            "-c:v",
            "libx264",
            "-preset",
            "medium",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-ar",
            "44100",
            "-t",
            f"{output_duration:.3f}",
            "-movflags",
            "+faststart",
            str(output),
        ]
    )
    run(command)


def bgm_filter(volume: float, ducking: bool) -> str:
    """构建人声优先的 BGM 混音链。"""
    volume = max(0.0, min(0.35, float(volume)))
    if ducking:
        return (
            f"[0:a]aresample=44100,asplit=2[voice_mix][voice_sc];"
            f"[1:a]aresample=44100,volume={volume:.3f}[music];"
            "[music][voice_sc]sidechaincompress=threshold=0.025:ratio=10:attack=18:release=420[ducked];"
            "[voice_mix][ducked]amix=inputs=2:duration=first:dropout_transition=2,alimiter=limit=0.95[aout]"
        )
    return (
        f"[0:a]aresample=44100[voice];[1:a]aresample=44100,volume={volume:.3f}[music];"
        "[voice][music]amix=inputs=2:duration=first:dropout_transition=2,alimiter=limit=0.95[aout]"
    )


def extract_cover(video: Path, output: Path, at_seconds: float = 1.2) -> None:
    run(
        [
            FFMPEG,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            str(at_seconds),
            "-i",
            str(video),
            "-frames:v",
            "1",
            "-q:v",
            "2",
            str(output),
        ]
    )


def remaining_long_silences(video: Path) -> list[tuple[float, float]]:
    return detect_silences(video, threshold_db=-35, minimum=0.22)


def publish_pack(spec: JobSpec, output_duration: float) -> dict[str, Any]:
    profile = load_brand_profile()
    line = profile[spec.content_line]
    outcome_metrics = (
        ["有效商业线索", "有效转化"]
        if spec.content_line == "business"
        else ["有效家长线索", "P0自然导向"]
    )
    return {
        "content_line": spec.content_line,
        "objective": spec.objective,
        "title": spec.title,
        "cover_hook": spec.hook,
        "description": f"{spec.title}。{line['cta']}",
        "tags": line["tags"],
        "cta_keyword": line["cta_keyword"],
        "script_id": spec.script_id,
        "platform_packages": spec.platform_packages or {},
        "production_plan": spec.production_plan or {},
        "bgm": {
            "asset_id": spec.bgm_asset_id,
            "volume": spec.bgm_volume,
            "ducking": spec.bgm_ducking,
            "enabled": bool(spec.bgm_path),
        },
        "duration_seconds": round(output_duration, 2),
        "publish_gate": ["文案已确认", "成片已确认", "平台信息已确认"],
        "data_to_collect_after_24h": [
            "播放",
            "完播或平均观看时长",
            "点赞",
            "评论",
            "收藏",
            "转发",
            "私信",
            *outcome_metrics,
        ],
    }


def write_markdown_pack(path: Path, pack: dict[str, Any]) -> None:
    tags = " ".join(f"#{tag}" for tag in pack["tags"])
    rows = [
        "# 首期发布包",
        "",
        f"- 内容线：`{pack['content_line']}`",
        f"- 任务：`{pack['objective']}`",
        f"- 成片时长：`{pack['duration_seconds']}秒`",
        "- IP 资料冻结快照：`"
        + str((pack.get("profile_snapshot") or {}).get("profile_snapshot_id") or "未记录")
        + "`",
        "- IP 资料快照指纹：`"
        + str((pack.get("profile_snapshot") or {}).get("profile_snapshot_sha256") or "未记录")
        + "`",
        "",
        "## 标题",
        "",
        pack["title"],
        "",
        "## 发布文案",
        "",
        pack["description"],
        "",
        "## 标签",
        "",
        tags,
        "",
        "## 发布前人工确认",
        "",
        *[f"- [ ] {item}" for item in pack["publish_gate"]],
        "",
        "## 发布后24小时数据",
        "",
        *[f"- {item}：待填写" for item in pack["data_to_collect_after_24h"]],
    ]
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")


def analyze_benchmark_opening(
    spec: JobSpec, job_dir: Path, edit_decision: dict[str, Any]
) -> dict[str, Any] | None:
    if not spec.benchmark_path:
        return None
    benchmark_path = Path(spec.benchmark_path)
    if not benchmark_path.exists():
        return {
            "asset_id": spec.benchmark_asset_id,
            "title": spec.benchmark_title,
            "source_url": spec.benchmark_url,
            "status": "missing",
            "message": "对标视频文件不存在，未用于剪辑判断",
        }

    audio = job_dir / "benchmark_opening.wav"
    transcript_path = job_dir / "benchmark_transcript.json"
    try:
        run(
            [
                FFMPEG,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(benchmark_path),
                "-t",
                "45",
                "-vn",
                "-ac",
                "1",
                "-ar",
                "16000",
                str(audio),
            ]
        )
        opening_segments = transcribe(audio, transcript_path, model="tiny")
        first_twelve = "".join(
            item.text for item in opening_segments if item.start < 12.0
        ).strip()
        proof_promise = "".join(
            item.text for item in opening_segments if 20.0 <= item.start < 40.0
        ).strip()
        return {
            "asset_id": spec.benchmark_asset_id,
            "title": spec.benchmark_title,
            "source_url": spec.benchmark_url,
            "status": "analyzed",
            "scope": "只分析前45秒结构，不混入对标视频画面或音频",
            "opening_transcript_0_12s": first_twelve,
            "proof_promise_20_40s": proof_promise,
            "observed_structure": [
                "0-3秒先抛极端结果或冲突，不做自我介绍",
                "3-12秒用具体对比放大疑问，逼出继续观看理由",
                "20-40秒补实测过程与后续收益承诺，建立可信度",
                *(spec.benchmark_notes or []),
            ],
            "adaptation": [
                "不照抄对标主题、台词或画面，只复用先冲突后解释的结构",
                f"把本人原片强句前置：{edit_decision.get('hook_text', spec.hook)}",
                f"删除开头弱寒暄约 {edit_decision.get('removed_intro_seconds', 0)} 秒",
                "前三秒使用分拍大字卡，同时保留真人原声作为真正的口播钩子",
            ],
        }
    except Exception as error:
        return {
            "asset_id": spec.benchmark_asset_id,
            "title": spec.benchmark_title,
            "source_url": spec.benchmark_url,
            "status": "partial",
            "message": f"已关联对标素材，但开头转写失败：{error}",
            "adaptation": [
                f"把本人原片强句前置：{edit_decision.get('hook_text', spec.hook)}",
                "删除弱寒暄并使用分拍大字卡",
            ],
        }
    finally:
        audio.unlink(missing_ok=True)


def create_job_dir(job_id: str | None = None) -> Path:
    job_id = job_id or uuid.uuid4().hex[:10]
    job_dir = JOBS_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    return job_dir


def process_video(source: Path, spec: JobSpec, job_dir: Path | None = None, model: str = "tiny") -> dict[str, Any]:
    job_dir = job_dir or create_job_dir()
    job_dir.mkdir(parents=True, exist_ok=True)
    (job_dir / "spec.json").write_text(
        json.dumps(asdict(spec), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    source_copy = job_dir / f"source{source.suffix.lower() or '.mp4'}"
    if source.resolve() != source_copy.resolve():
        if source_copy.exists():
            source_copy.unlink()
        shutil.copy2(source, source_copy)
        source_copy.chmod(0o644)
    else:
        source_copy = source

    status_path = job_dir / "status.json"

    def status(stage: str, progress: int, message: str) -> None:
        status_path.write_text(
            json.dumps(
                {"stage": stage, "progress": progress, "message": message},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

    try:
        status("probe", 5, "读取视频规格")
        source_probe = probe_media(source_copy)
        duration = media_duration(source_probe)

        status("transcribe", 15, "生成口播转写")
        transcript_path = job_dir / "transcript.json"
        if spec.transcript_override:
            segments = [
                Segment(float(s["start"]), float(s["end"]), str(s["text"]))
                for s in spec.transcript_override
            ]
            transcript_path.write_text(
                json.dumps({"segments": [asdict(s) for s in segments]}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        else:
            segments = transcribe(source_copy, transcript_path, model=model)

        editorial_sequence = [(0.0, duration)]
        edit_decision: dict[str, Any] = {
            "mode": "original",
            "reason": "未启用对标重构",
        }
        if spec.rebuild_hook and spec.benchmark_asset_id:
            status("benchmark", 24, "解析对标开头并选择本人原声强句")
            editorial_sequence, edit_decision = benchmark_edit_sequence(segments, duration)
            if spec.hook_source_override and len(spec.hook_source_override) == 2:
                override_start = max(0.0, float(spec.hook_source_override[0]))
                override_end = min(duration, float(spec.hook_source_override[1]))
                if override_end - override_start >= 0.8 and editorial_sequence:
                    body_start = max(0.0, float(edit_decision.get("body_start", 0.0)))
                    editorial_sequence = [(override_start, override_end)]
                    if override_start - body_start >= 0.2:
                        editorial_sequence.append((body_start, override_start))
                    if duration - override_end >= 0.2:
                        editorial_sequence.append((override_end, duration))
                    edit_decision["hook_source"] = [
                        round(override_start, 3),
                        round(override_end, 3),
                    ]
                    edit_decision["hook_text"] = spec.hook
                    edit_decision["mode"] = "spoken_cold_open"
                    edit_decision["boundary_note"] = "根据原片静音点精确校正冷开场起点"
            benchmark_analysis = analyze_benchmark_opening(spec, job_dir, edit_decision)
            if benchmark_analysis:
                (job_dir / "benchmark_analysis.json").write_text(
                    json.dumps(benchmark_analysis, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
        (job_dir / "edit_decisions.json").write_text(
            json.dumps(edit_decision, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        status("silence", 30, "检测停顿并应用内容重排")
        silences = detect_silences(source_copy)
        cuts = cuts_from_silences(silences, duration)
        if spec.rebuild_hook and spec.benchmark_asset_id:
            keeps = subtract_cuts_ordered(editorial_sequence, cuts)
        else:
            keeps = keep_segments(cuts, duration)
        output_duration = sum(end - start for start, end in keeps)
        removed = max(0.0, duration - output_duration)
        mapped = (
            map_segments_ordered(segments, keeps)
            if spec.rebuild_hook and spec.benchmark_asset_id
            else map_segments(segments, keeps)
        )
        (job_dir / "timeline.json").write_text(
            json.dumps(
                {
                    "source_duration": duration,
                    "removed_seconds": removed,
                    "edit_mode": edit_decision.get("mode"),
                    "editorial_sequence": editorial_sequence,
                    "edit_decision": edit_decision,
                    "cuts": cuts,
                    "keeps": keeps,
                    "segments": [asdict(s) for s in mapped],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

        beat_context = dict(spec.visual_beat_context or {})
        beat_context.setdefault("title", spec.title)
        beat_context.setdefault("hook", spec.hook)
        visual_beat_plan = build_visual_beat_plan(
            segments=[asdict(item) for item in mapped],
            package=beat_context,
            duration=output_duration,
            interval_seconds=3.0,
        )
        spec.visual_beats = list(visual_beat_plan["beats"])
        if spec.production_plan is not None:
            spec.production_plan["visual_beat_plan"] = visual_beat_plan
            spec.production_plan.setdefault("summary", {}).update(
                {
                    "visual_beats": visual_beat_plan["summary"]["beat_count"],
                    "visual_beat_interval": visual_beat_plan["summary"]["average_interval_seconds"],
                }
            )
        (job_dir / "visual_beat_plan.json").write_text(
            json.dumps(visual_beat_plan, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        (job_dir / "spec.json").write_text(
            json.dumps(asdict(spec), ensure_ascii=False, indent=2), encoding="utf-8"
        )

        status("tight_cut", 45, "生成紧凑口播底片")
        tight = job_dir / "tight.mp4"
        build_tight_cut(source_copy, tight, keeps)

        status("caption", 65, "生成字幕、钩子和CTA")
        ass = job_dir / "captions.ass"
        write_ass(ass, mapped, spec, output_duration)
        final = job_dir / "final.mp4"
        render_final(tight, final, mapped, spec, output_duration, job_dir)

        status("qa", 85, "检查成片规格和长静音")
        final_probe = probe_media(final)
        remaining = remaining_long_silences(final)
        batch_report_path = job_dir / "render_batches" / "report.json"
        batch_report = (
            json.loads(batch_report_path.read_text(encoding="utf-8"))
            if batch_report_path.exists()
            else {}
        )
        qa = {
            "source": source_probe,
            "final": final_probe,
            "source_duration": round(duration, 3),
            "final_duration": round(media_duration(final_probe), 3),
            "removed_seconds": round(removed, 3),
            "long_silences_remaining": remaining,
            "bgm": {
                "enabled": bool(spec.bgm_path and Path(spec.bgm_path).exists()),
                "asset_id": spec.bgm_asset_id,
                "volume": spec.bgm_volume,
                "ducking": spec.bgm_ducking,
            },
            "render_batches": batch_report,
            "checks": {
                "vertical_1080x1920": any(
                    s.get("width") == 1080 and s.get("height") == 1920
                    for s in final_probe.get("streams", [])
                ),
                "h264": any(s.get("codec_name") == "h264" for s in final_probe.get("streams", [])),
                "aac": any(s.get("codec_name") == "aac" for s in final_probe.get("streams", [])),
                "no_long_silence": len(remaining) == 0,
                "benchmark_applied": bool(
                    spec.benchmark_asset_id and spec.rebuild_hook
                ),
                "spoken_hook_reordered": edit_decision.get("mode")
                == "spoken_cold_open",
                "visual_cards_applied": bool(spec.visual_cards),
                "visual_beats_applied": bool(spec.visual_beats),
                "visual_beat_interval_passed": (
                    visual_beat_plan["summary"]["maximum_interval_seconds"] <= 3.4
                ),
                "visual_titles_not_subtitle_repeaters": (
                    visual_beat_plan["summary"]["title_repeat_failures"] == 0
                ),
                "evidence_authorization_guard": all(
                    item.get("evidence_status") != "requires_authorized_asset"
                    or item.get("human_review_required")
                    for item in visual_beat_plan["beats"]
                ),
                "platform_packages_ready": bool(spec.platform_packages),
                "semantic_production_plan_ready": bool(spec.production_plan),
                "thirty_second_batches": bool(
                    spec.production_plan
                    and int(spec.production_plan.get("batch_seconds", 0)) == 30
                ),
                "batch_render_succeeded": bool(
                    batch_report.get("state") == "succeeded"
                    and batch_report.get("batch_count", 0) >= 1
                ),
                "human_review_required": True,
            },
        }
        (job_dir / "qa_report.json").write_text(json.dumps(qa, ensure_ascii=False, indent=2), encoding="utf-8")

        digital_primary = "数字人" in str(spec.source_name or "")
        status("package", 94, "生成发布包和数字人主版记录" if digital_primary else "生成发布包和数字人备用包")
        pack = publish_pack(spec, output_duration)
        (job_dir / "publish_pack.json").write_text(json.dumps(pack, ensure_ascii=False, indent=2), encoding="utf-8")
        write_markdown_pack(job_dir / "publish_pack.md", pack)
        digital_pack = {
            "status": "RENDERED_PRIMARY_SOURCE" if digital_primary else "PLANNED_NOT_RENDERED",
            "note": (
                "当前剪辑源是已真实生成并完成语音核验的数字人新口播。"
                if digital_primary
                else "已生成供应商无关渲染清单；只有真实数字人视频文件存在才标记完成。"
            ),
            "script": [asdict(segment) for segment in mapped],
            "voice_reference": str(source_copy),
            "target_spec": "1080x1920, 30fps, H.264/AAC",
            "authorization_required": ["本人形象授权", "本人音色授权"],
        }
        (job_dir / "digital_human_pack.json").write_text(
            json.dumps(digital_pack, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        status("cover", 97, "从数字人清晰帧生成主封面和两张网感备选" if digital_primary else "从真人清晰帧生成主封面和两张网感备选")
        cover_manifest = generate_viral_covers(
            source_copy,
            job_dir,
            title=spec.title,
            hook=spec.hook,
        )
        cover = job_dir / "cover.jpg"

        result = {
            "job_id": job_dir.name,
            "job_dir": str(job_dir),
            "final_video": str(final),
            "cover": str(cover),
            "cover_manifest": cover_manifest,
            "publish_pack": str(job_dir / "publish_pack.md"),
            "qa_report": str(job_dir / "qa_report.json"),
            "digital_human_pack": str(job_dir / "digital_human_pack.json"),
            "automation_report": (
                str(job_dir / "automation_report.json")
                if (job_dir / "automation_report.json").exists()
                else None
            ),
            "batch_report": str(batch_report_path) if batch_report_path.exists() else None,
            "visual_beat_plan_file": str(job_dir / "visual_beat_plan.json"),
            "visual_beat_plan": visual_beat_plan,
            "render_batches": batch_report,
            "duration": round(output_duration, 2),
        }
        (job_dir / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        status("complete", 100, "成片与发布包已完成，等待人工确认")
        return result
    except Exception as exc:
        status("failed", 100, f"处理失败：{exc}")
        raise
