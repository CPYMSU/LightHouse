# Third-party notices

## OpenAI Codex

The following LightHouse files are translated and materially modified
adaptations of the indicated source files from the OpenAI Codex repository at
commit `61a44880a85d2fd0d8770908dea5733495e571c8` (2026-07-26):

- `src/lighthouse/code_foundry/tool_context.py` from
  `codex-rs/core/src/context/world_state/tools.rs`.
- `src/lighthouse/code_foundry/truncation.py` from
  `codex-rs/utils/string/src/truncate.rs` and
  `codex-rs/utils/output-truncation/src/lib.rs`.
- `src/lighthouse/code_foundry/patch.py` from the file-path accounting in
  `codex-rs/core/src/tools/handlers/apply_patch.rs`.

They are licensed under the Apache License, Version 2.0. A copy appears in
`THIRD_PARTY_LICENSES/Apache-2.0.txt`.

OpenAI Codex
Copyright 2025 OpenAI

## OpenCode

The Windows installer and `lh engine install` download the official OpenCode
v2.5.0 executable and verify the platform archive before installation. The
executable runs as a separate local process. OpenCode is distributed under the
MIT license.

[Source and license](https://github.com/anomalyco/opencode/blob/e6b216fd824d02493c7696e0dd012ddead3e6135/LICENSE) ·
[Pinned upstream release](https://github.com/anomalyco/opencode/releases/tag/v2.5.0)
