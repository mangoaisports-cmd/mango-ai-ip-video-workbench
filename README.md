# Mango AI IP Video Workbench

Mango AI IP Video Workbench is a local-only, review-first short-video editor for
turning authorized source material into an auditable production package. It is
not a promise of virality, a platform scraper, or an unattended publishing bot.

The core workflow is:

```text
source or direction -> benchmark review -> original script review ->
fact and permission checks -> style selection -> render plan ->
local packaging -> QA -> per-platform confirmation
```

Every expensive or identity-sensitive action remains behind a review gate. The
default installation never sends a video to a social platform.

## What Is Included

- Reviewable benchmark transcripts, script comparisons, timestamps, and fact ledgers.
- A required style-selection gate before final rendering.
- Local packaging with HyperFrames, FFmpeg, MoviePy, or JianYing adapters when
  the user explicitly installs and configures them.
- Runtime diagnostics through `scripts/run_doctor.py`.
- Safe pause, recovery checkpoints, QA reports, cover/package generation, and
  explicit per-platform confirmation when publishing is deliberately enabled.

## Quick Start

Requirements: Python 3.11 and a local checkout. FFmpeg is optional for the
review interface and required only for media operations that need it.

```bash
python3.11 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.lock

export MANGO_DATA_ROOT="$(pwd)/data"
export MANGO_CONFIG_ROOT="$(pwd)/data/config"
export MANGO_ENABLE_PUBLISH=false

python scripts/run_doctor.py --json
python -m uvicorn app.main:app --host 127.0.0.1 --port 8765
```

Open `http://127.0.0.1:8765`. The doctor report distinguishes ready local tools,
disabled integrations, missing optional adapters, and misconfiguration without
calling a remote provider.

To use the public synthetic fixture, inspect:

```text
samples/synthetic/demo_input.json
samples/synthetic/demo_transcript.srt
samples/synthetic/demo_task_manifest.json
```

These files are fictional test data. They do not represent a real account,
person, video, performance result, or publishing receipt.

## Local Data And Configuration

Mutable state belongs outside source control. Set `MANGO_DATA_ROOT` and
`MANGO_CONFIG_ROOT` before running the workbench. Copy
`config/examples/brand_profile.json` into the configuration root and replace
only values that you can confirm and authorize.

The editor uses built-in public defaults when no performance profile is present.
To customize timing, positive signals, and local risk phrases, copy
`config/examples/editor_performance_profile.json` outside the repository and
set `MANGO_EDITOR_PERFORMANCE_PROFILE` to that local file. Do not put account
metrics or personal identifiers into the public checkout.

Start from `.env.example`. All provider fields are empty and all optional
adapters are disabled until a local operator configures them. Do not commit
keys, browser profiles, cookies, people, assets, or output media.

## Publishing Boundary

Publishing is off by default: `MANGO_ENABLE_PUBLISH=false`.

Even after a local operator explicitly enables a supported publisher adapter,
the application requires the selected targets, the exact title/description,
and per-platform confirmation. The default Docker image and Compose file also
keep publishing disabled. See [docs/ADAPTERS.md](docs/ADAPTERS.md) and
[docs/PRIVACY.md](docs/PRIVACY.md).

## Optional Adapters

The workbench does not bundle provider CLIs, browser sessions, models, media,
or publisher tools. Configure optional local adapters only after reading their
terms, pricing, authorization requirements, and applicable rights restrictions.

- FFmpeg for deterministic local media processing.
- Whisper-compatible local transcription where installed.
- HyperFrames, MoviePy, or JianYing for editing handoff.
- A digital-human provider only with the owner-authorized identity assets.
- A publishing adapter only after the operator opts in and confirms each target.

Run the doctor after any configuration change:

```bash
python scripts/run_doctor.py --json
```

## Docker

The Compose configuration only binds the service to localhost and mounts runtime
data at `/data` inside the container:

```bash
docker compose up --build
curl http://127.0.0.1:8765/api/doctor
```

The returned publisher status should be `disabled` until a local operator makes
an explicit configuration change.

## Development

```bash
python -m unittest discover -s tests -p 'test_*.py' -q
python -m compileall app tests
node --check app/static/app.js
```

For public-release validation, use the allow-list exporter rather than copying
the working tree:

```bash
python scripts/export_open_source.py --source . --destination ../public-export --version v0.1.0
python scripts/check_public_export.py ../public-export --json
```

The exporter rejects mutable runtime data, media, databases, cookies, local
paths, credentials, provider IDs, and known profile content. See
[docs/RELEASE.md](docs/RELEASE.md).

## License And Security

Released under [Apache-2.0](LICENSE). Read [NOTICE](NOTICE),
[SECURITY.md](SECURITY.md), and [CONTRIBUTING.md](CONTRIBUTING.md) before using
or contributing adapters.
