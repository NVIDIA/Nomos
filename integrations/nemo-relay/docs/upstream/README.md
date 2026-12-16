<!--
SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
-->

# Proposed upstream patches (not applied)

The [bundle manifest](../../relay-plugin.toml) accepts Relay hosts in the range
`>=0.11.2,<0.12`. The [Python package](../../pyproject.toml) pins the worker SDK to
`nemo-relay-plugin==0.11.2`. The tests use the 0.11.2 host bindings and CLI.
Direct mode works with the stock host. See the [LangChain error-status patch](../langchain-relay-compatibility.md)
for provider error flags and the [native Responses compatibility build](../native-relay-compatibility.md)
for native streaming.

The archived Relay 0.10 codec patch:

- applies cleanly to the named upstream commit (`git apply --check`);
- was verified in a scratch `git worktree` of the upstream repository, never in a checked-in copy;
- is listed with the exact command and result used to verify it.

| Patch | Fixes | Status for the supported Relay range |
|---|---|---|
| `relay-codec-align-tools-by-name.patch` | Relay codecs refuse to write back more than one edited tool per request ([R13](../findings.md#r13-historical-relays-codecs-could-not-patch-back-more-than-one-edited-tool-per-request)) | obsolete: Relay 0.11 fixes R13 upstream, so no workaround is needed; kept as a record of the 0.10 fix |

## relay-codec-align-tools-by-name.patch

`crates/core/src/codec/mod.rs` gains `encode_changed_tools()`. The OpenAI Chat and Anthropic Messages codecs use it to
write back `tools`. When every function-tool name is unique on both sides and every edited tool has a same-named
original, each edit is patched onto the original entry with that name, so provider-only fields survive. In every other
case (renamed, new, provider-native or duplicate-named tools) it falls back to the existing value-aligned path unchanged,
including its refusal of ambiguous reorder-and-edit cases. Two tests are added in `openai_chat_tests.rs`.

Verification:

```text
$ cargo test -p nemo-relay --lib codec::            # in a worktree at a922697 + patch
test result: ok. 597 passed; 0 failed; 0 ignored; 0 measured; 1152 filtered out
  codec::openai_chat::tests::chat_several_tools_edited_in_place_keep_their_own_provider_fields ... ok   (new)
  codec::openai_chat::tests::chat_reordered_and_edited_tools_align_by_name ... ok                       (new)
  codec::openai_chat::tests::chat_reordered_and_edited_content_parts_are_rejected_without_provenance ... ok (unchanged safeguard)
  codec::openai_chat::tests::chat_tool_edits_preserve_nested_unknown_fields_and_explicit_nulls ... ok      (rename path)

# Python binding built from the patched worktree, same agent code, codec path, two guarded tools:
unpatched: RuntimeError: invalid argument: cannot safely preserve provider fields for multiple edited array items without stable identities
patched:   nemo_relay 0.10.0 | codec path, 2 guarded tools: run_shell requires nomos = True | read_file requires nomos = True | result: executed
```

Formatted with `rustfmt` (edition 2024). Not yet run: `cargo clippy` and the Gemini and Responses codecs, which use
their own tool patchers and are not changed.

Re-verified on 2026-10-12 against the **0.10.0 release tag** (`494018ac`), the version the archived patch targeted. The patch
applies cleanly (`git apply --check`), and:

```text
$ cargo test -p nemo-relay --lib codec::            # in a worktree at 494018ac + patch
test result: ok. 600 passed; 0 failed; 0 ignored; 0 measured; 1324 filtered out
  test codec::openai_chat::tests::chat_reordered_and_edited_tools_align_by_name ... ok
  test codec::openai_chat::tests::chat_several_tools_edited_in_place_keep_their_own_provider_fields ... ok
```

## Reproducing the Relay 0.10 verification

From the Nomos integration directory, set `RELAY_SOURCE` to an unused path for a new checkout.

```sh
: "${RELAY_SOURCE:?Set RELAY_SOURCE to an unused absolute path}"
git clone --branch 0.10.0 --depth 1 https://github.com/NVIDIA/NeMo-Relay.git "$RELAY_SOURCE"
git -C "$RELAY_SOURCE" apply --check "$PWD/docs/upstream/relay-codec-align-tools-by-name.patch"
git -C "$RELAY_SOURCE" apply "$PWD/docs/upstream/relay-codec-align-tools-by-name.patch"
(cd "$RELAY_SOURCE" && cargo test -p nemo-relay --lib codec::)
```
