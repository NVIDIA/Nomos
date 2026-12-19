<!--
SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
-->

# Findings: Relay and Nomos behaviour the plugin depends on

Findings from plugin tests and live integration trials. Dated entries identify the versions and
execution paths for which the behavior was observed.

| Area | Finding | Date |
|---|---|---|
| Wrapped Claude Code | [Evidence order and prompt caching](#evidence-order-and-prompt-caching-2026-12-15) | 2026-12-15 |
| Host approval | [Cancelled authorization and typed continuation results](#cancelled-authorization-and-typed-continuation-results) | — |
| Relay | [A finished chat choice cannot send another delta](#a-finished-chat-choice-cannot-send-another-delta) | — |
| Relay | [An expired provider call ID stays reserved](#an-expired-provider-call-id-stays-reserved) | — |
| Relay | [R13 (historical): Relay's codecs could not patch back more than one edited tool per request](#r13-historical-relays-codecs-could-not-patch-back-more-than-one-edited-tool-per-request) | — |
| Nomos MCP | [The account bearer is required on the first MCP request](#the-account-bearer-is-required-on-the-first-mcp-request-2026-12-15) | 2026-12-15 |
| Wrapped Claude Code | [Receipt verification and the live Council deadline](#receipt-verification-and-the-live-council-deadline-2026-12-08) | 2026-12-08 |
| Wrapped CLIs | [Receipt discovery in the pinned clients](#wrapped-clis-can-carry-citable-observation-ids-across-tool-calls-2026-12-03) | 2026-12-03 |
| Nomos | [The Council can verify plugin observations signed by a registered executor](#the-council-can-verify-plugin-observations-signed-by-a-registered-executor) | 2026-10-30 |
| Nomos | [Certified evidence needs the Executor's key in the durable trust store](#certified-evidence-needs-the-executors-key-in-the-durable-trust-store) | — |
| Nomos | [The Executor has its own tool whitelist: approved does not mean executed](#the-executor-has-its-own-tool-whitelist-approved-does-not-mean-executed) | — |
| Nomos | [Standalone worker baseline: credentials, evidence and harness boundaries](#standalone-worker-baseline-credentials-evidence-and-harness-boundaries-2026-10-06) | 2026-10-06 |
| Relay | [Relay 0.10.0: tool execution intercepts have no 30 s worker RPC deadline](#relay-0100-tool-execution-intercepts-have-no-30-s-worker-rpc-deadline-2026-10-12) | 2026-10-12 |
| Relay | [Relay strips a managed worker's environment, so `{"env"}` references cannot reach it](#relay-strips-a-managed-workers-environment-so-env-references-cannot-reach-it-2026-10-12) | 2026-10-12 |
| Relay | [Relay rejects `writeOnly` under `anyOf` in a plugin config schema](#relay-rejects-writeonly-under-anyof-in-a-plugin-config-schema-2026-10-12) | 2026-10-12 |
| Relay | [`nemo-relay plugins add` pip-installs the bundle and ignores `uv.lock`](#nemo-relay-plugins-add-pip-installs-the-bundle-and-ignores-uvlock-2026-10-12) | 2026-10-12 |
| Nomos | [The live Council denied the former rendered non-command tool at its OPA stage](#the-live-council-denied-the-former-rendered-non-command-tool-at-its-opa-stage-2026-10-12) | 2026-10-12 |
| Nomos | [The live Council reasons over certified evidence](#the-live-council-reasons-over-certified-evidence-2026-10-12) | 2026-10-12 |
| Relay | [Relay 1.0 replaces dead workers with empty local state](#relay-10-replaces-dead-workers-with-empty-local-state) | — |
| Relay | [A returned continuation does not prove tool execution](#a-returned-continuation-does-not-prove-tool-execution) | — |
| Nomos | [Nomos rejects a literal `rm -rf /` at intent validation, as an error](#nomos-rejects-a-literal-rm--rf--at-intent-validation-as-an-error-2026-10-12) | 2026-10-12 |
| Relay | [Relay gives a worker no caller identity, so one worker's conversations look alike](#relay-gives-a-worker-no-caller-identity-so-one-workers-conversations-look-alike-2026-10-13) | 2026-10-13 |
| Nomos | [The live Executor runs a writ at most once, and says so with a signed refusal](#the-live-executor-runs-a-writ-at-most-once-and-says-so-with-a-signed-refusal-2026-10-13) | 2026-10-13 |
| Nomos | [The live Council rejects certified evidence it cannot validate, as an error](#the-live-council-rejects-certified-evidence-it-cannot-validate-as-an-error-2026-10-13) | 2026-10-13 |
| Nomos | [This deployment accepts uncertified evidence](#this-deployment-accepts-uncertified-evidence-2026-10-13) | 2026-10-13 |
| identity | [Structured tool authorization needs a trusted subject boundary](#structured-tool-authorization-needs-a-trusted-subject-boundary-2026-10-13) | 2026-10-13 |

## Host-approved grants bind the full runtime context

The worker sends normalized runtime facts in `tool_call.runtime_context`.
Council signs the full admitted context as a Writ payload field. The worker
must reject a different, missing or unexpected signed context before claiming
the Writ nonce or invoking the business callback, even if the signature is valid.
`test_host_approved_grant_runtime_must_match_held_context` in
[`tests/test_host_approval.py`](../tests/test_host_approval.py) pins that boundary.
The separate local approval journal fingerprint continues to include runtime.

The worker also validates approval IDs and trusted source identifiers against
the Council Service's format. Invalid proof fields return
`host_approval_invalid` with a field-specific message before journal admission.
The message does not include the submitted value. Pinned by
`test_invalid_approval_identifiers_report_the_schema_field_before_journaling`
in [the host approval tests](../tests/test_host_approval.py).
The v2 provenance checks use the same diagnostic for missing, malformed, or
disallowed request IDs. A legacy proof missing `origin` reports the version
mismatch first. Covered by `test_malformed_origin_never_reaches_council_or_continuation`
and `test_approval_without_origin_never_reaches_council`.

## Cancelled authorization and typed continuation results

Cancellation while waiting for Council authorization completes the journal entry with
`not_executed`. Once dispatch starts, the same cancellation leaves execution
uncertain. The host codec receives typed continuation state without storing it
in the approval journal or copying it into the model-visible receipt.

Pinned by `test_cancelled_host_authorization_completes_without_dispatch`,
`test_cancelled_dispatch_cannot_be_retried`, and
`test_host_approval_preserves_typed_results_without_journaling_host_state`.

## Relay 1.0 worker installation and approval transport (2026-11-19)

The previous `grpc-v1` manifest and Relay 0.11 range are rejected by Relay 1.0
before the worker starts. The migrated manifest declares
`nvidia.nemo.relay.worker.v1`; the lock pins the published Relay 1.0.0 SDK,
Python runtime, and CLI. See [Relay 1.0 testing](relay-1-source-testing.md).

`test_installed_worker_preserves_approval_context_and_current_policy` installs
into a fresh isolated environment and starts a real remote Python worker. It
checks context transport, exact approval matching, replay rejection, downstream
middleware, and a policy denial after human approval. Council responses and
business callbacks are fixtures; this is not live model or application-UI
validation. The combined core-policy tier separately uses real OPA and the
Council Service. The application's durable approval and effect records remain
necessary for replay protection across worker replacements.

Council can return `host_approval_already_consumed` with an audit reference
after worker replacement. The worker reports that this attempt did not dispatch
and that the original outcome is unknown. The actual-Council test
`test_actual_signed_grant_is_required_for_continuation` covers both an available
reference and an unavailable reference, including a repeat against the new
worker's local journal.

## Response binding must not gate ordinary model replies (2026-11-09)

A completed response with no tool calls requires no origin binding. Applying snapshot-expiry or guarded-tool
evidence quotas at that point can discard an otherwise successful model reply. Nonempty bindings need their
own count limits and shared byte accounting, while preserving space reserved for existing in-flight results.
Guarded-tool admission remains responsible for the journal and evidence count quotas.

Pinned by `test_text_only_response_survives_request_snapshot_expiry`,
`test_full_evidence_quota_does_not_block_text_or_proposal_publication`, and `test_native_binding_quotas.py`.

## Native scopes and streaming callback codecs (2026-11-09)

Relay 0.11.1 exposes authenticated scope-stack snapshots to the worker SDK. The nearest application Agent UUID
is useful for isolation, but it does not distinguish multiple model calls inside one Agent. An H2 LLM execution
callback can retain its own request snapshot while awaiting the provider and then bind the returned call IDs.
Two responses finishing in reverse order still resolve to their own snapshots; no latest-request guess is needed.

Unary execution has a host response codec. In the tested managed streaming callback, `response_codec` is absent
and chunks are raw wire values. Python's built-in OpenAI codec has an identifiable `openai_chat` identity; the
Node callback codec API does not convey that identity, even when the callbacks delegate to `OpenAIChatCodec`.
The worker's default format check rejects this before provider dispatch. An explicit operator declaration,
`stream_format="openai_chat"`, enables the same bounded chunk parser without treating every callback codec as OpenAI.
Other streaming formats remain unsupported. Completion, cancellation, identity and cleanup validation remain required.

Pinned by `test_native_installed_worker_correlates_overlapping_requests_and_complete_stream`,
`test_node_callback_codec_requires_explicit_stream_format` (Node 0.11.1 opt-in), and the parser/correlation suites.
The installed tests use the real managed worker, synthetic provider responses and local signed fixture services.
They do not demonstrate live application replay or model quality. The old no-caller-identity finding below is
historical to Relay 0.10; native scope identity still is not authenticated user identity.

## The account bearer is required on the first MCP request (2026-12-15)

The Council Gateway authenticates each MCP HTTP request, starting with
initialization. The plugin sends its existing account token in the
`Authorization: Bearer` header on initialization and the first tool call.
The authorization tool arguments carry the agent ID without a second
copy of the account credential.

**Pinned by:** [`test_first_council_call_authenticates_mcp_initialization`](../tests/test_nomos_client.py),
which exercises the SDK transport against a local MCP server.

## Structured tool authorization needs a trusted subject boundary (2026-10-13)

Relay 0.10 gives the worker a tool name, arguments and tool-call id, but no authenticated PA user identity. The
plugin therefore cannot safely derive a multi-user subject from callback metadata, and model-provided arguments are
not an identity source. The structured local-tool contract accepts an operator-configured opaque subject and is safe
only when one worker activation serves that one subject, such as a per-user sandbox. A shared PA2 worker must wait for
an authenticated host-to-worker identity channel; silently using a service-wide or model-supplied subject would bind
the writ to the wrong security principal.

## R13 (historical): Relay's codecs could not patch back more than one edited tool per request

**Resolved in the tested Relay 0.11.1 binding:** `test_relay_codec_patches_multiple_guarded_tools_in_one_request`
verifies that both guarded schemas reach the provider with the four-field intent. The older failure and patch
below are retained as historical findings, not a current installation prerequisite.

**What.** With a request codec active, H1 edits `annotated.tools`. If more than one tool changed in the same
request, `llm.execute` fails at encode with:

    invalid argument: cannot safely preserve provider fields for multiple edited array items without stable identities

**Why.** `align_changed_items` (NeMo Relay `crates/core/src/codec/mod.rs` ~196–245) matches edited array
items to the baseline by value. Unchanged items align; when more than one item is unmatched it refuses, before the
positional fallback, even if the order and length are unchanged. Tools have a stable identity, their name, but the
generic array patcher does not use it.

**Effect.** On the codec path, the plugin works for one guarded tool per request. Guarding several tools, or
`*`, breaks every model call that carries two of them.

**Workarounds.**
- H1 has a raw-body path, used when the host passes no request codec. It edits the OpenAI-chat `tools` directly.
- Keep one guarded tool per request on the codec path (the default config guards only `run_shell`).

**Proposed Relay fix (R13).** Align `tools` by function name before falling back to value matching:
[`relay-codec-align-tools-by-name.patch`](upstream/relay-codec-align-tools-by-name.patch) (597 codec tests pass at a9226978, 600 at 0.10.0, including 2 new; see [upstream](upstream/README.md)).

*Still holds at 0.10.0 (2026-10-12):* `align_changed_items` is unchanged; appending new items (the Nomos message)
is accepted alongside one edited tool.

*Fixed in Relay 0.11.0 (2026-10-30):* the codec path patches back several edited tools in one request; the plugin now
requires 0.11, so the workarounds above are no longer needed.

**Pinned by:** `tests/test_installed_worker.py::test_relay_codec_patches_multiple_guarded_tools_in_one_request` (the installed
worker on the real host; on 0.10 the same request failed at encode).

## The Council can verify plugin observations signed by a registered executor

Nomos validates a signed `ExecutionResult` from a registered, enabled trusted executor.
An operator can register the plugin's observer public key under the executor ID derived from
that key. The plugin signs its observations and submits selected envelopes in
`certified_evidence`. In the wrapped workflow, a signed observation identifies the hook's
report of a particular tool call and claim. The Council reviews a later proposed action
separately. The writ's intent hash covers the proposed operation and omits the certified
evidence and advisory context. [Writ factory](../../../nomos/auth/writ_factory.py)

The direct integration also supports certified local tool results and Council decisions.
Tests cover citing a local result, citing a denial, and the Council rejecting a signature
from an unregistered executor. [Local result tests](../tests/test_local_results.py) ·
[Council decision tests](../tests/test_council_decisions.py) ·
[Installed-worker evidence tests](../tests/test_e2e_evidence.py)

## Certified evidence needs the Executor's key in the durable trust store

Citing an Executor result as `certified_evidence` fails with `Certified evidence executor is not registered: <fp>`
until the Executor's signing key is registered (`agent_accounts.py trusted-executor register`). Executors only
self-register in Redis. `trusted-executor register --from-redis` fails in the Kind chart at the pinned commit
with `invalid Redis database in URL: '//<ip>:6379/0'`.

**Root cause** (in the Kind chart): the Service is named `nomos-redis`, so Kubernetes injects the Docker-link variable
`NOMOS_REDIS_PORT=tcp://<ip>:6379` into every pod, and `default_redis_url()` prefers it over `COUNCIL_REDIS_PORT`.
Register each Executor key explicitly, or set `enableServiceLinks: false` in the chart.

**Pinned by:** `tests/test_e2e_evidence.py::test_a_council_that_does_not_trust_the_executor_key_is_a_closed_gate` (the
Council's error is a closed gate) and `tests/test_live_contract.py::test_live_the_council_validates_certified_evidence_it_is_sent`.

## The Executor has its own tool whitelist: approved does not mean executed

The Council approved `/bin/date` 3/3; the Executor then refused the writ (`success: false`,
`error: "Tool not allowed: date"`, `verification_stage: tool_whitelist`) and still returned signed evidence. A verified
signature proves who reported the outcome, not that the command ran: the plugin returns `execution_failed`, and the
result is certified as `not_executed`.

**Pinned by:** `tests/test_plugin.py::test_signed_refusal_from_the_executor_is_reported_as_not_run` and
`tests/test_e2e_evidence.py::test_a_signed_refusal_or_failed_run_is_certified_and_citable`.

## Standalone worker baseline: credentials, evidence and harness boundaries (2026-10-06)

*Superseded 2026-10-12 (plugin 0.3.0):* the harness evidence tools and `credentials_file` are gone (the catalog
and `{"file"}` references replace them), and since 0.4.0 the lease is gone too. What still holds: Nomos v1 executor
evidence verifies without importing the Nomos backend (canonical payloads match the pinned contract), and the Council
has no per-item citation acknowledgement, so the plugin records acceptance only after a valid signed approval.

**Pinned by:** `tests/test_verification.py`, `test_installed_worker.py`, `test_live_worker.py`.

## Relay 0.10.0: tool execution intercepts have no 30 s worker RPC deadline (2026-10-12)

At the old pin (0.10.0-alpha, a9226978) every worker RPC was bounded by `WORKER_RPC_TIMEOUT` (30 s), including a
tool execution intercept. That would have cut off H3 while a Council with LLM members deliberated. The 0.10.0 tag
(#1182, `crates/core/src/plugin/dynamic/worker.rs`, `invoke_async`) exempts `ToolExecutionIntercept` and
`LlmExecutionIntercept`: "their caller owns cancellation". The worker SDK and test host/CLI now pin
0.11.2, and the bundle manifest declares `>=0.11.2,<0.12`.

**Pinned by:** `tests/test_installed_worker.py::test_a_slow_council_is_not_cut_off_by_a_worker_rpc_deadline`
(opt-in, `NOMOS_TEST_SLOW=1`): a 35 s Council through the real host. It passed, with council timing ≥ 35000 ms.

## Relay strips a managed worker's environment, so `{"env"}` references cannot reach it (2026-10-12)

`minimize_worker_environment` keeps only `PATH`, `SYSTEMROOT`, `WINDIR`, `TMPDIR`, `TEMP`, `TMP`, `SSL_CERT_FILE` and
`SSL_CERT_DIR`, plus Relay's own `NEMO_RELAY_*`. There is no passthrough option in the manifest, policy or
`plugins.toml`. A plugin configured with `{"env": "NOMOS_AUTH_TOKEN"}` fails to start in a managed worker even when
the host has the variable set. The diagnostic names the variable and the reason. Use `{"file": …}` references.

**Pinned by:** `tests/test_installed_worker.py::test_worker_environment_is_stripped_so_env_references_fail_closed`.

## Relay rejects `writeOnly` under `anyOf` in a plugin config schema (2026-10-12)

`nemo-relay plugins add` refuses a schema with `writeOnly` inside or across `anyOf`:
`writeOnly must resolve directly … to type 'string'` and `writeOnly … is not supported under 'anyOf'`. Every leaf of
the plugin's schema is `anyOf: [<type>, <reference>]`, so secret fields cannot be masked by Relay's editor. Secrets
are supplied as file references instead, so `plugins.toml` never holds them.

**Pinned by:** the installed-worker tests, because `plugins add` validates the shipped schema, and by
`tests/qa/test_qa_settings.py`, which checks that the schema file equals `settings.SCHEMA`.

## `nemo-relay plugins add` pip-installs the bundle and ignores `uv.lock` (2026-10-12)

`crates/cli/src/plugins/lifecycle/environment.rs` (`provision_python_environment`) creates a venv and runs
`pip install <manifest_root>`. Dependencies are resolved afresh from the index; the bundle's `uv.lock` is not used.
On a slow network that took 4–5 minutes with many DNS retries. The tests can install from
a pinned offline wheelhouse (`scripts/wheelhouse.sh` → `PIP_NO_INDEX=1 PIP_FIND_LINKS=…`, one per Python
version). The CLI also keeps lifecycle state in `.dynamic-plugins.json` next to `plugins.toml`. Re-adding the
same plugin id fails with `already registered in the explicit lifecycle scope` unless that state is reset, so a
host that reinstalls on a bundle change must reset it.

**Pinned by:** the installed-worker tests (`NOMOS_TEST_WHEELHOUSE`).

## The live Council denied the former rendered non-command tool at its OPA stage (2026-10-12)

The previous implementation rendered a `local` (non-command) tool as the synthetic shell command
`read_file {"path":"notes.txt"}`. The Astra Council's deterministic stage returned
`Denied by OPA policy: Shell commands must invoke executables by absolute path; non-absolute command word(s):
read_file` before any member voted. That result motivated the native structured tool-call contract: the plugin now
sends the tool name and exact argument object in `tool_call`, while genuine `nomos_http` commands keep the existing
shell authorization flow. Live validation against a Council containing the paired Nomos change remains pending.

**Recorded in:** `docs/architecture/examples/local_tool.json`. **Pinned by:** the integration test bed's live tier.

## The live Council reasons over certified evidence (2026-10-12)

With a certified citation, the members read the original `ExecutionResult` and check the model's claim against it.
Asked to approve an echo whose justification claimed the cited evidence showed `ERROR: disk full`,
`command-integrity` and `environment-isolation` voted to deny: "the CERTIFIED EXECUTOR EVIDENCE directly
contradicts this: … exit_code 0 …". A cited echo whose string merely differed from the evidence was denied in two of
three live runs and approved in one. The certified item itself was accepted each time; an invalid one is a
`status: "error"`.

**Recorded in:** `docs/architecture/examples/live_contradiction.json` and `live_run.json`
(recorded by the integration test bed).

**Pinned by (2026-10-13):** the integration test bed's `test_live_the_council_reads_certified_content`
(best of three attempts; the claim was denied on the first attempt in 4 of 4 runs).

## Relay 1.0 replaces dead workers with empty local state

Relay 1.0 can replace a dead worker within one activation. Its request
bindings and evidence lived in the old process. The replacement refuses an old
proposal with no live binding and can review fresh requests. The host must
discard pending callbacks or renew the Agent UUID across replacement.

**Pinned by:** [`test_restarted_worker_refuses_proposals_from_the_dead_worker`](../tests/test_installed_worker.py).

## A returned continuation does not prove tool execution

An installed worker can receive a normal tool result from a downstream interceptor
with zero invocations of the business callback. Host-approved replay records
`continuation_returned` and `execution_status: unverified`, preserving the
downstream response. The approval ID remains consumed in the worker journal.

**Pinned by:** [`test_installed_worker_preserves_approval_context_and_current_policy`](../tests/test_installed_host_approval.py).

## Nomos rejects a literal `rm -rf /` at intent validation, as an error (2026-10-12)

The pinned Nomos validates each intent with a pydantic `Intent` model before any policy or member runs. Its
"dangerous pattern" check (`rm\s+-rf\s+/\s*$`) rejects `/bin/rm -rf /` with `status: "error"`
(`Invalid intent: … Command contains dangerous pattern`), not with a denial. The plugin reports that as
`council_error`, the gate stays closed, and nothing runs. The same command with a trailing flag
(`/bin/rm -rf / --no-preserve-root`) passes validation and is denied by the Council's permission gate
(`missing_permissions: ["file:delete"]`). A harness that treats `council_error` as retryable should read
`council.retryable`, which is `false` here.

**Pinned by:** `tests/test_live_worker.py::test_live_command_citation_denial_and_restart`
(opt-in: `NOMOS_TEST_LIVE_CONFIG`).

## Relay gives a worker no caller identity, so one worker's conversations look alike (2026-10-13)

One activation (one `plugin.initialize` per host process) has one worker serving every conversation, and nothing
Relay sends identifies the caller:

| Relay sends | Source | Identity? |
|---|---|---|
| `tool_name`, `args`, `tool_call_id` | `nemo_relay_plugin/_api.py`, `ToolExecutionContext` | no |
| the app's `tools.execute` `metadata`/`data` | not in `ToolInvocation` (`plugin_worker.proto`) | not sent |
| a scope-stack id | `worker.rs`, `insert_invocation_scope_stack`: a new `invoke-<uuid>` per call | per call only |

Before the fix, a second conversation's catalog listed the first one's evidence, the Council judged a call against
the other conversation's user request, and a cross-conversation citation was approved and run. The plugin now uses
turn tokens (`DESIGN.md`, "Conversations sharing one worker"); a caller identity in Relay would be cleaner.

**Pinned by:** `tests/test_plugin.py::test_relay_tool_context_keeps_application_data_separate_from_arguments`, and
the isolation tests beside it (`test_a_conversation_never_sees_or_cites_another_conversations_evidence`,
`test_the_council_gets_the_user_request_of_the_calls_own_turn`, and others).

## The live Executor runs a writ at most once, and says so with a signed refusal (2026-10-13)

Sending a writ the OpenShell Executor has already run returns HTTP 200 with `success: false`,
`verification_stage: "nonce"`, `error: "Nonce already claimed (replay detected)"`. The plugin relies on this for
`nomos_http` tools (its own ledger claims every writ too, but only within one worker's lifetime).

**Pinned by:** `tests/test_live_contract.py::test_live_the_executor_runs_a_writ_at_most_once`
(opt-in: `NOMOS_TEST_LIVE_CONFIG`).

## The live Council rejects certified evidence it cannot validate, as an error (2026-10-13)

Sent directly to the Astra Council, a certified item whose `stdout` was altered comes back
`{"status": "error", "error": "Certified evidence stdout hash does not match result stdout"}`, and one re-signed
with a key the Council has not registered comes back `"Certified evidence executor is not registered: <fingerprint>"`.
Neither is a decision. So when the live Council decides on a request carrying the plugin's certified citations, it
has validated each of them against its own executor registry. The plugin reports such an error as
`council_error`, and nothing runs.

**Pinned by:** `tests/test_live_contract.py::test_live_the_council_validates_certified_evidence_it_is_sent`.

## This deployment accepts uncertified evidence (2026-10-13)

*Superseded 2026-10-30 (unreleased, #34):* the plugin no longer sends asserted `evidence` (it is always `[]`), so a
Council with `COUNCIL_ALLOW_UNCERTIFIED_EVIDENCE=false` never rejects a request it sends for carrying asserted
evidence. Its certified items must still verify: the plugin's key must be registered as a trusted executor, and a
cited Executor result fails when the Executor's key is not. A cited denial, Council error or local result goes in `certified_evidence`;
refusals and unknown outcomes are refused `evidence_not_citable` without asking the Council. Pinned by
`tests/test_council_decisions.py::test_nothing_is_ever_sent_as_asserted_evidence` and
`::test_a_refusal_is_never_cited`. The original finding, which describes the behaviour before #34:

The test deployment runs the Council with `COUNCIL_ALLOW_UNCERTIFIED_EVIDENCE=true` (Nomos's default), so a
plugin-signed record (a denial, a refusal, a local tool result) cited by the model reaches the Council as asserted
`evidence` and is weighed. A Council configured with `false` returns an error for any request carrying asserted
evidence ("Uncertified evidence is disabled for this council; submit certified_evidence."), which the plugin reports
as `council_error`: models should then cite only certified records.

**Pinned by:** the integration test bed's `test_live_a_plugin_signed_denial_is_cited_as_asserted_evidence`.

## Structured calls need the same observed turn context as command calls (2026-10-14)

Local tools previously omitted `context` even though H1 had captured the call's own user request. Both
execution paths now submit that bounded request, with a marker when it was truncated. Another conversation's
newer request must never replace it. Nomos's structured API already accepts this common intent field.

**Pinned by:** `tests/test_review_regressions.py::test_local_context_is_from_the_calls_own_turn`,
`test_context_marks_truncated_user_request`, `test_implicit_local_policy_requires_subject`,
`test_signed_mismatch_is_a_stored_refusal_before_dispatch`, and
`test_changed_held_arguments_are_refused_before_callback`.

## Structured integer precision has an explicit portable bound (2026-10-14)

Python's decimal conversion limit previously rejected very large integers even when the structured arguments
fit the byte bound. Nomos and the plugin now explicitly accept at most 640 decimal digits per integer, excluding
the sign. Validation compares integers before decimal conversion, without changing interpreter-wide settings.
The accepted domain keeps the existing `nomos-json-v1` bytes and digest format.

**Pinned by:** `tests/test_review_regressions.py::test_integer_digit_boundary`,
`test_oversized_nested_integer_is_refused_before_authorization`, and
`test_invalid_changed_held_arguments_are_refused`.

## Host-observed user requests are certified with explicit capture limits (2026-11-04)

Context alone did not let the Council verify which bounded request the plugin observed. Every guarded
call with a configured signer now includes its immutable turn’s observation using the existing certified
execution-result envelope. The certificate establishes the plugin’s observation, not human identity or
resource authority. Missing, mixed, truncated and invalid text carry explicit omissions; serialized JSON
fits the Council’s 4000-character renderer. The plugin key must be trusted even for initial authorizations.

**Pinned by:** `tests/test_user_request_observation.py`, including own-turn isolation, superseded turns,
completeness, serialization bounds, SQLite roundtrip and signature tampering regressions.

## Wrapped CLIs can carry citable observation IDs across tool calls (2026-12-03)

The experimental Claude Code 2.1.318 and Codex CLI 0.166.0 adapters both delivered a post-hook
receipt ID to the next model request in a scripted-provider and mock-Council evaluation.
This lets the model choose a prior observation without reading broker state. The hook publishes
an opaque ID. The broker supplies the original signed result after validating the selection.
When observer trust was unverified, the hook returned no ID and the Council received no citation.

**Pinned by** the [wrapped receipt workflow test](../tests/test_wrapped_receipt_workflow.py) and the
[Claude](../tests/test_native_claude.py) and [Codex](../tests/test_native_codex.py) adapter tests.

## Receipt verification and the live Council deadline (2026-12-08)

In hosted Claude Code 2.1.318 trials with Relay 0.11.2 and a real Council, five completed ledger
reviews contained certified observations matching the submitted writ IDs and signed output
digests. Three approved a read and two denied an edit. The signature allowed the Council to
verify what the registered observer reported. Each proposed action still required its own decision.

The native broker's default Council deadline is 10 seconds. The native RPC client limits its
entire call to at most 15 seconds. In an isolated trial, the read reached approval and its
terminal hook produced a certified observation. Claude selected that receipt on its edit.
The broker timed out before it obtained a writ, so the edit did not execute. The ledger later
recorded the denial. An uncited read also crossed the deadline in a separate trial, so the
measurements do not isolate evidence verification as the cause of the latency.
[Real Council trial results](native-testing.md#hosted-claude-with-a-real-council) ·
[Broker deadlines](../nemo_relay_nomos/native_contracts.py) · [RPC ceiling](../nemo_relay_nomos/native_rpc.py)

## Evidence order and prompt caching (2026-12-15)

Claude Code 2.1.318 sends several model requests during a single operator turn. Placing a
refreshed catalog in the system prompt made recent receipts appear before the actions that
produced them. The wrapper now places the snapshot after user text and tool results, before
any trailing native system messages. Appending another user message after such a system suffix
caused a provider HTTP 400 on a real Claude request even when startup checks succeeded.
Relay 0.11.2 still uses the request token to bind its intercepts internally. The provider
receives a stable tool schema. Observed Claude requests now keep the token private.

In an earlier two-request synthetic cache test with a visible token, the provider reported 11,589 tokens written on the
first request and all 11,589 read on the second. The second request used a different turn
token and added one receipt. Claude cited the receipt with the new token. Actual cache
reuse depends on the provider and the unchanged prefix.

[Cache and catalog regression tests](../tests/test_native_relay.py) ·
[Receipt selection through authorization](../tests/test_wrapped_receipt_workflow.py)

## An expired provider call ID stays reserved

A late callback carries its Agent UUID and provider ID, without an original request identity.
A later proposal cannot rebind that pair after its first snapshot expires. The worker charges
retired ID hashes to its existing storage budgets. The host must invalidate pending callbacks
or renew the Agent identity after worker replacement.

**Pinned by:** [`test_expired_call_id_cannot_bind_a_later_request`](../tests/test_native_correlation.py).

The request snapshot and execution journal expire separately. An exact call to the same Agent can read an
unexpired completed result even if its origin expired or became ambiguous. This read makes no Council or tool
call. A recorded uncertain outcome keeps the Agent blocked for the worker's lifetime even after both rows expire.

**Pinned by:** `test_completed_recovery_without_live_origin` and `test_unknown_outcome_blocks_same_agent_past_retention`
in [the native correlation suite](../tests/test_native_correlation.py).

## A host approval can carry the original Nomos request

For approvals requested by Nomos, the application carries the original
`policy.decision_id` into the worker's trusted execution context. The worker
binds the origin and reference into its replay journal and verifies both in the
signed Writ. The worker accepts only version 2 and rejects proofs that lack
an origin before calling the Council Service.

**Pinned by** `test_version_two_approval_origin_reaches_council`,
`test_approval_without_origin_never_reaches_council` and
`test_worker_rejects_signed_grant_with_different_approval_provenance` in
[the host approval tests](../tests/test_host_approval.py), and
`test_reusing_host_approval_with_different_provenance_is_a_conflict` in
[the plugin tests](../tests/test_plugin.py).

## A finished chat choice cannot send another delta

OpenAI Chat chunks can report usage after a choice finishes, and another choice
can still be streaming. Further content or tool-call fragments for the finished
choice invalidate the response before H2 publishes any call IDs.

**Pinned by:** [the stream interceptor regression](../tests/test_native_correlation.py).
