# Release Procedure

## Dependency Lock

Use a clean Python 3.11 environment. Update `requirements.in`, resolve pinned
versions, and record the resolver output in `requirements.lock`. Do not copy a
workstation-wide package listing, a virtual environment, or editable local paths.

## Public Export

Build from a disposable sanitized staging tree:

```bash
python scripts/export_open_source.py --source . --destination ../public-export --version v0.1.0
python scripts/check_public_export.py ../public-export --json
```

The scanner must pass before a Git repository is initialized, tagged, pushed, or
uploaded. It rejects private paths, credentials, cookies, provider IDs, runtime
data, databases, media, binary payloads, known profile content, and unlisted
files.

## Clean-Room Verification

In a fresh copy of the exported source:

```bash
python -m pip install -r requirements.lock
python -m compileall app tests
python -m unittest discover -s tests -p 'test_*.py' -q
node --check app/static/app.js
docker compose config
```

Start with a new data root, request `/api/doctor`, and verify publishing remains
disabled. Any GitHub repository creation, push, tag, or release upload requires
an action-time human confirmation after this audit.

## Offline Automation

The repository keeps two intentionally local-only workflows:

- `.github/workflows/ci.yml` runs on pull requests and `main`. It installs the
  lockfile, compiles the source, runs the test suite, validates Docker Compose,
  exports the allow-listed source, scans it, and stores a verified source archive.
- `.github/workflows/release-verify.yml` can run for a manually triggered check
  or an already-created version tag. It validates and stores an archive; it does
  not create tags, create releases, log in to any provider, submit video, or
  read provider secrets.

Run the same gate locally with an empty runtime root:

```bash
MANGO_PUBLIC_VERSION=v0.1.0 bash scripts/run_public_checks.sh \
  --artifact-dir ./public-artifacts
```

The command creates a sanitized ZIP, `SHA256SUMS`, and a small verification
report. The output directory must not already contain artifacts for the same
version. Review the scanner result and archive checksum before any external
repository action.
