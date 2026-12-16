<!--
SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
-->

# Changelog

What changed for operators and integrators. Interface-level detail: [`DESIGN.md`, change history](DESIGN.md#change-history).

## 0.1.0 (unreleased)

- **Optional host-verified human approval (prototype).** Explicit operator trust
  can accept a host's exact-operation approval through separate execution
  context, retaining the remaining middleware chain without another Council
  review or a fabricated writ. Invalid claims and replay are refused. Disabled
  by default and requires released Relay 1.0 execution context and verified HTTPS
  to the Council. Ordinary proposals still use Council review.
  Exact approved replays recheck current central OPA policy without Council
  votes. Hard denials and unavailable policy block execution. Explicit
  policy-required human review is separate from Council refusal and errors.
  [Contract, trust responsibilities and release dependency](docs/host-human-approval.md).

The first release, from NVIDIA/Nomos. The versions under [development history](#development-history-standalone-repository-unpublished)
were never published.

- **Adds experimental cooperative native CLI governance** for Codex CLI 0.166.0 and Claude Code 2.1.318.
  Both profiles are disabled by default. A dedicated worker and broker correlate supported tool calls, issue single-use claims and record hook
  observations. With evidence enabled, the hooks publish citable receipt IDs for the model to select
  on a later turn. The broker verifies the selection before submitting it to the Council.
  Claude accepts post-hook events up to 1 MiB, signs a bounded excerpt of eligible results and can
  include the digest of a Bash result file under an operator-configured directory.
  [Capture limits](docs/native-governance-integrator.md#claude-bash-persisted-output) · [Live Claude trial results](docs/native-testing.md#hosted-claude-with-a-real-council)
  Enforced profiles refuse activation. Native OpenAI Responses streaming uses the
  [Relay 1.0 gateway](docs/native-relay-compatibility.md). The [operator guide](docs/native-governance-integrator.md)
  lists the gateway, native hook and live Council checks required before launch.
- **Requires NeMo Relay 1.0.** The worker SDK, test bindings and CLI are pinned to published 1.0.0 packages.
  The worker accepts `>=1.0.0,<1.1` and uses `nvidia.nemo.relay.worker.v1`.
- **Direct mode correlates tools to native request origins.** Governed proposals are bound to the Agent UUID
  and provider tool-call ID. The worker keeps a bounded hash of retired IDs so a later proposal cannot
  take over an expired origin. [Correlation and recovery](docs/native-correlation.md).
- **Authorization runs before Relay's caches.** H3 runs at priority 90 (was 10000), below the tool and LLM caches
  (150) and NeMo Guardrails (100): before, a tool-cache hit returned before the Council was asked.
- **Exported traces carry only the annotation's status fields.** `sanitize_exported_annotation` removes the
  submitted command, the Council's votes and the conversation id from the `{"nomos": …}` annotation that
  subscribers and exporters see; the host still receives all of it.
- **Messages up to 64 MiB.** `[load.max_message_bytes]` raises Relay's 4 MiB per-message default, so long
  conversations and results up to `limits.max_result_bytes` fit.
- **Structured calls name their version.** A local tool's authorization request sends `"api_version": "v2"` with
  `tool_call` instead of leaving the Council to infer it.
- **Unencodable structured arguments are refused `invalid_arguments`** (a lone surrogate, say), before the Council
  is asked; the status is a fixed code, never exception text.
- **A denial keeps at most 16 KiB of the Council's response** (`council` in the outcome; reduced and marked
  `truncated` beyond that), and its rendered message at most 4096 characters. The space each call in flight holds
  back (`Limits.reserve_bytes`) now includes that response and, with a `signing_key`, the two stored copies of a
  local call's arguments: allow for it in `limits.max_storage_bytes`.

- **Breaking: remove model-carried `nomos.turn`.** H2 LLM execution interceptors now bind completed provider tool-call
  IDs to immutable request snapshots under Relay's native Agent UUID. The intent schema requires only the four
  business fields (plus optional evidence); token-copy instructions, transcript attribution, supersession and
  legacy mode are removed. Hosts must preserve native Agent identity and call IDs through execution and human
  approval replay. New authorization requires a live origin. Exact repeats can still read a retained journal
  outcome. Requires Relay 1.0 and pins SDK, test bindings, and CLI to 1.0.0. Streaming supports OpenAI chat chunks.
  Callback codecs require the explicit `stream_format` declaration.
  `council_context.include_user_request=false` omits user text from snapshots and Council context.
  [Migration, before/after examples and integration limits](docs/native-correlation.md).

- **Opt-in reconstructed Agent root compatibility.** `correlation.allow_single_agent_root` defaults to false.
  Verified hosts may enable it for exactly one Agent-labelled root while retaining request/call-ID association,
  Council and writ checks. This is an operator assertion, not independently verified ancestry; see the
  [migration guide](docs/native-correlation.md#temporary-compatibility-for-a-reconstructed-agent-root).

- **Every citation is certified evidence; nothing is sent as asserted `evidence`.** With a `signing_key`, the
  plugin certifies each guarded local tool's result and each Council answer that authorized nothing (a denial, or a
  Council error), as a Nomos `ExecutionResult` signed with that key, under the executor id `nomos-relay-plugin:<fp16>`.
  A local result is bound to the tool, the arguments' digest and the verified writ; a decision carries only the
  answer's structured parts (status, guidance, missing permissions, retryable), never the members' or chairman's
  reasoning (which often quotes the agent), and no writ. A citation sends that certified copy in `certified_evidence`, after
  re-checking it against the plugin's key; `evidence` is always empty, so a Council with
  `allow_uncertified_evidence = false` accepts it. **Register the key with the Council as a trusted executor**
  (`scripts/agent_accounts.py trusted-executor register …`), or it refuses calls that cite these records. Refusals
  and unknown outcomes are never cited (`evidence_not_citable`). This certifies what the plugin saw (the
  application's tool output, the Council's answer), not an independent Executor run or a Nomos-signed decision.
  Each call in flight holds back room for a result four times (the record, its certified copy, escaped twice, and
  the replay journal), so `limits.max_storage_bytes` must be larger. A later writ is not bound to a cited
  certificate (Nomos's intent hash does not cover certified evidence). Without a `signing_key` nothing changes: nothing is stored or cited.

- **The user request reaches the Council once.** With `signing_key`, every guarded call carries the bounded user
  request of its turn as one certified `nomos.observed_user_request` item, and `context` no longer repeats it (nor
  the tool-definitions digest); without one it is `context`, labeled `unsigned host observation, latest user
  request: …`. `nomos_http` calls keep `tool=<name>` at the start of `context`; v2 calls, whose operation names the
  tool, do not. See [DESIGN](DESIGN.md#observed-user-request) for how the 4000-character item limit shortens
  non-ASCII text. With `signing_key`, the model may cite 19 evidence ids instead of 20.

- **Opt-in: observed tool definitions for the Council, as certified evidence.** `tool_definitions = "called"`
  sends the Council, with every guarded call, the called tool's definition as the application offered it to the
  model, plus the digest of the whole tool list; `"all"` sends every definition (the Council shows the first 4000
  characters). It travels as one `certified_evidence` item: a Nomos `ExecutionResult` signed with `signing_key`,
  executor id `nomos-relay-plugin:<first 16 hex of the key fingerprint>`, that says no command ran. **Register that
  key with the Council as a trusted executor** (`scripts/agent_accounts.py trusted-executor register …`); a Council
  that has not registered it refuses the call. Nothing is sent as asserted evidence, so a Council with
  `allow_uncertified_evidence = false` accepts it (Nomos's intent hash does not cover certified evidence, so the
  writ is not bound to the item). Without `signing_key` the same observation goes in `context`, labeled unsigned and
  cut at 4000 characters, with a `nomos.config.tool_definitions_unsigned` warning. With `signing_key` and this on, the model may cite 18 evidence ids instead of 20 (one slot each for the user request and the tool definitions). Tool lists count toward the storage quota,
  once store-wide and in the share of each conversation that keeps them; a list over `limits.max_citation_bytes`
  or the quota is not kept for that turn and is reported unavailable (the call goes ahead). The default (`"off"`)
  is unchanged. With it on, a call must name the turn of the request it answers (the definitions certified are that
  turn's): a turn a later request's messages showed is refused `unknown_turn`. Forks and concurrent requests of one
  transcript each keep their own turn.

## Development history (standalone repository, unpublished)

Development versions of the plugin before it moved into NVIDIA/Nomos. None was released.

### 0.5.0 (2026-10-14)

- **Structured local-tool authorization**: local tools send the exact argument object and operator-derived
  `tool_call.subject`; the Council derives the digest. Strict v2 writ verification binds the approved operation
  before callback dispatch. Replay claims remain worker-local; `nomos_http` keeps the command contract.

- **Opt-in: the Council's key from the Council.** `trust.council_public_key_source = "council"` fetches the key from
  `council_get_public_key` at `connection.mcp_url` on the first guarded call, instead of pinning
  `council_public_key_hex`. Fetched once per activation; refused calls (`council_key_unavailable`) until it arrives;
  needs https or loopback; `validate()` warns. The default (`pinned`) is unchanged.
- The standalone plugin, tests and documentation were extracted from the original integration
  test bed at revision `324ae2a`. The test bed retained its agent, dashboard and cluster tests.
- Package metadata: readme, SPDX license (`Apache-2.0`), classifiers and project URLs; the build backend needs
  `setuptools>=77`.
- Tooling: pre-commit (file hygiene, ruff, mypy, codespell, manifest and schema checks, rendered docs current,
  Markdown links), a branch-coverage floor in `make test`, CI on Python 3.11–3.13.
- Tests: Relay's R13 codec limitation is pinned in the installed-worker tier.

### 0.4.0 (2026-10-13)

- **In-memory evidence store**: SQLite `:memory:` inside the worker; no storage directory, no lease, no files.
  `session.storage_dir` is now a configuration error; retention defaults to one hour.
- **Conversations sharing one worker are isolated**: each request carries a turn token the model copies into
  `nomos.turn`; evidence, Council context, denials and quota are per conversation.
- **No signing key, no evidence**: without `signing_key` nothing is stored and the model is offered no catalog and no
  `evidence` field; Executor results are still verified before they are returned.

### 0.3.0 (2026-10-12)

- The evidence catalog in each model request replaces the harness evidence tools; `{"file": …}` value references
  replace `credentials_file`.
- The security audit's findings fixed, each with a regression test, except F12 (upstream: Relay ignores `uv.lock`)
  and F14 (an open question) ([audit](docs/security-audit.md#8-resolution-engineering-2026-10-12)).
