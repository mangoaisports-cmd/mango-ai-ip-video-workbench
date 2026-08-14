# Contributing

## Before Opening A Change

1. Keep all runtime data, test media, provider IDs, cookies, and credentials out
   of the repository.
2. Add or update a focused test before changing behavior.
3. Preserve the review-first and per-platform confirmation boundaries.
4. Use synthetic fixtures only. Do not add personal likenesses, voices,
   benchmark media, account data, or platform metrics.

## Local Checks

```bash
python -m compileall app tests
python -m unittest discover -s tests -p 'test_*.py' -q
node --check app/static/app.js
python scripts/export_open_source.py --source . --destination ../public-export-check --version candidate
python scripts/check_public_export.py ../public-export-check --json
```

Changes to adapters must document their local prerequisites, authorization
boundary, cost/credit implications, and disabled default behavior.
