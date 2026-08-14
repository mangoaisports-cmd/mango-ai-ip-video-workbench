from __future__ import annotations

import json
import importlib.util
import os
import shutil
import sys
from pathlib import Path

try:
    from app.transcript_normalization import normalize_chinese
except ModuleNotFoundError:
    from transcript_normalization import normalize_chinese


def whisper_installation_status() -> dict[str, str]:
    if importlib.util.find_spec("whisper") is None:
        return {
            "status": "optional_unavailable",
            "message": "本地 Whisper 未安装；需要转写时再安装 openai-whisper。",
        }
    return {"status": "available", "message": "本地 Whisper 已安装"}


def _load_whisper():
    status = whisper_installation_status()
    if status["status"] != "available":
        raise RuntimeError(status["message"])
    import whisper

    return whisper


def main() -> int:
    source = Path(sys.argv[1])
    destination = Path(sys.argv[2])
    model_name = sys.argv[3] if len(sys.argv) > 3 else "tiny"
    ffmpeg = os.environ.get("MANGO_FFMPEG") or shutil.which("ffmpeg")
    if not ffmpeg or not Path(ffmpeg).is_file():
        raise RuntimeError("Whisper 转写所需的 FFmpeg 不可用")
    ffmpeg_directory = str(Path(ffmpeg).resolve().parent)
    path_entries = [entry for entry in os.environ.get("PATH", "").split(os.pathsep) if entry]
    if ffmpeg_directory not in path_entries:
        path_entries.insert(0, ffmpeg_directory)
    os.environ["PATH"] = os.pathsep.join(path_entries)
    whisper = _load_whisper()
    model = whisper.load_model(model_name)
    result = model.transcribe(str(source), language="zh", fp16=False, verbose=False)
    payload = {
        "language": result.get("language", "zh"),
        "text": normalize_chinese(str(result.get("text", "")).strip()),
        "segments": [
            {
                "start": round(float(segment["start"]), 3),
                "end": round(float(segment["end"]), 3),
                "text": normalize_chinese(str(segment["text"]).strip()),
            }
            for segment in result.get("segments", [])
        ],
    }
    destination.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
