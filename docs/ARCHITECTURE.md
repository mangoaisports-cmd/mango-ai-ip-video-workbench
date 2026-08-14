# Architecture

## Design Goal

The workbench is a local review-first orchestration layer. It manages state,
inspection, deterministic packaging, and QA while treating external tools as
optional adapters.

```text
input -> analysis -> approved script -> facts and permissions -> style gate
      -> source selection -> local render/package -> QA -> human confirmation
```

## Runtime Boundaries

- Source code stays read-only at runtime.
- `MANGO_DATA_ROOT` owns mutable jobs, uploads, outputs, and diagnostics.
- `MANGO_CONFIG_ROOT` owns local profiles and optional operator configuration.
- The default configuration has no provider credentials and publishing disabled.

## Task States

High-cost work is blocked until prior review gates pass. Typical checkpoints are
content review, frozen script, fact/permission review, style selection, source
verification, package/QA, and final human confirmation. Checkpoints use
idempotency keys and output hashes so a restart can continue without silently
repeating completed paid work.

## Integrity Rules

- The approved script is the only subtitle source; ASR is used for timing and
  diagnostics, not to rewrite the script.
- Every scene has a source sentence and permission route.
- QA reports describe hard failures instead of marking an unverified package as
  delivered.
- Publishing capability is separate from render readiness.
