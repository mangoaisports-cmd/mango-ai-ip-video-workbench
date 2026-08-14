from __future__ import annotations

import argparse
import json
from pathlib import Path

from .pipeline import JobSpec, create_job_dir, process_video


def main() -> int:
    parser = argparse.ArgumentParser(description="本地 IP 口播编辑器")
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--title", required=True)
    parser.add_argument("--hook", required=True)
    parser.add_argument("--content-line", choices=["education", "business"], default="education")
    parser.add_argument("--objective", default="认知")
    parser.add_argument("--transcript-json", type=Path)
    parser.add_argument("--job-id")
    parser.add_argument("--model", default="tiny")
    args = parser.parse_args()

    override = None
    if args.transcript_json:
        payload = json.loads(args.transcript_json.read_text(encoding="utf-8"))
        override = payload.get("segments", payload)
    spec = JobSpec(
        title=args.title,
        hook=args.hook,
        content_line=args.content_line,
        objective=args.objective,
        transcript_override=override,
        source_name=args.source.name,
    )
    result = process_video(args.source, spec, create_job_dir(args.job_id), model=args.model)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
