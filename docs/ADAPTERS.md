# Optional Adapters

All adapters are opt-in. A missing adapter is reported by the runtime doctor as
optional/unavailable or disabled; it is never silently substituted with an
unrelated asset or provider.

| Adapter | Intended use | Public default |
| --- | --- | --- |
| FFmpeg | Local media probing and deterministic composition | Discovered on `PATH` or configured locally |
| Whisper-compatible engine | Local transcript timing | Optional, not downloaded automatically |
| HyperFrames | Editable motion/render projects | Optional local runtime |
| MoviePy | Deterministic Python composition | Installed with the Python environment when needed |
| JianYing | Local draft handoff | Optional local skill root |
| Digital-human provider | Authorized avatar and voice generation | Disabled until explicit local configuration |
| Publisher adapter | Per-platform upload preparation | Disabled by default |

Before enabling an adapter, verify its local path, account authorization,
license, cost/credit model, output watermark behavior, and privacy terms. The
doctor command only checks local configuration and availability; it does not
log in, spend credits, download models, or publish media.

Publisher adapters require `MANGO_ENABLE_PUBLISH=true` plus exact selected
platform confirmation in the UI/API. This public package does not ship an
account session or turn that setting on automatically.

## Local Editing Profile

The core editor has built-in generic timing and safety defaults, so a public
checkout does not require account analytics. A local operator may copy
`config/examples/editor_performance_profile.json` to a private location and
set `MANGO_EDITOR_PERFORMANCE_PROFILE` to opt into their own rules. Keep that
file outside source control and do not use it as a substitute for factual or
rights review.
