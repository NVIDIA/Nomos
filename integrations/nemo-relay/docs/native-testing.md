<!-- SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Running the native tests

From `integrations/nemo-relay`, run `make test-native-modules` for the paired module tests
or `make test` for the full suite. Native tests use generated keys, private fixtures and
Unix sockets. Unit tests can run without a model, a live Council, Codex or Claude Code.
Linux is required for the broker and native runtime tests that exercise Linux peer credentials.

The [directory fixture](../tests/native_test_paths.py) creates a unique private directory for
each use and removes it afterwards. It tries `XDG_RUNTIME_DIR` first, then the current user's
home. The base directory must be writable, and its existing ancestors must be real directories
owned by the user or root, with no group or other write permissions. Paths must leave room for
a generated socket name within the 100-byte limit.

If neither default qualifies, set `NOMOS_NATIVE_TEST_ROOT` to a short absolute path under
a trusted parent. The fixture can create the base. An explicit override must itself meet
the ownership, permission and length requirements. A private child of a shared writable
directory still has an untrusted ancestor. The repository checkout can remain in a shared
development tree when the fixture base is elsewhere.

## Container evaluation with Relay 0.11.2

These observations come from real CLI binaries in a Linux container using a loopback model provider,
a mock Council and generated signing keys. The tests checked the tool’s filesystem side effect alongside
the broker’s claim and observation. The [direct-mode live worker test](../tests/test_live_worker.py)
exercises a different boundary by sending a writ to the real Executor.

| Guarded scenario | Codex CLI 0.166.0 · namespaced MCP tool | Claude Code 2.1.318 · Bash |
|---|---|---|
| Council approved, tool succeeded | Tool ran once and the broker recorded a signed observation. | Tool ran once and the broker recorded a signed observation. |
| Council denied or was unavailable | No marker, claim or terminal observation. | No marker, claim or terminal observation. |
| Council approved, tool failed | Two runs ended at `CLAIMED` without a signed outcome. The follow-up was refused. | `PostToolUseFailure` delivered the error. The broker recorded a signed failure. |

A claim records that the pre-hook consumed permission. Only a terminal observation records what the
CLI reported afterward. In these tests the observer key had unverified trust, so the signed observations
remained `UNACCEPTED`. Codex 0.172.0 and Claude Code 2.1.333 could complete a model turn, but Nomos
refused native activation for both with `unsupported_runtime_capability`.

### Receipt discovery and selection

A second container evaluation ran the pinned clients against a scripted model provider and a mock
Council. With a registered observer, both CLIs returned the post-hook receipt to the next model
request. A selected receipt reached the Council as a verifiable signed observation. The Council
denied the follow-up and the tool ran only once. With unverified observer trust, the broker kept a
signed audit record and neither CLI exposed a citable ID. In a separate Claude run, the model
selected the older of two visible receipts and the Council received exactly that certificate.
Claude also received guidance after a denial, revised the command, and cited the signed
`PostToolUseFailure` observation when the revised command failed.

The [wrapped workflow regression](../tests/test_wrapped_receipt_workflow.py) follows both selection
and omission through each harness's hooks, Relay and the mock Council. The
[broker tests](../tests/test_native_core.py) also cover stale receipts, changed trust, foreign
sessions and invalid signatures.

[Codex adapter tests](../tests/test_native_codex.py) · [Claude adapter tests](../tests/test_native_claude.py) · [Broker tests](../tests/test_native_core.py)
