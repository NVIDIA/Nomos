<!--
SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
-->

# Host-verified human approval: local prototype

This optional path lets an operator trust an application to finish its human
approval checks before asking the plugin to dispatch a local tool. Ordinary
guarded calls still require the Council's authorization. The feature is disabled
when `host_approval` is omitted.

## Compatibility and release status

[NeMo Relay 1.0.0](https://github.com/NVIDIA/NeMo-Relay/releases/tag/1.0.0) provides
the required execution-context transport through
[Relay #1826](https://github.com/NVIDIA/NeMo-Relay/pull/1826). The worker manifest
uses `nvidia.nemo.relay.worker.v1` and accepts Relay `>=1.0.0,<1.1`. The lock pins
the published Python runtime, CLI and worker SDK to `1.0.0`.
See [Relay 1.0 testing](relay-1-source-testing.md) for fresh worker installation.

## What the operator trusts

Connect the worker to the Council over HTTPS with certificate verification.
Host approval depends on the integrity of the Council's current policy result,
so `connection.allow_insecure_http` cannot enable an HTTP Council URL for this flow.

Enable only exact guarded tools with `executor = "local"`:

```toml
[plugins.dynamic.config.host_approval]
source = "example.application"
tools = ["write_file"]
```

The application is responsible for authenticating the approver, checking that
the approver may approve this operation, verifying the signed or otherwise trusted
approval record, checking its current state and expiry, and binding the approval
to the exact final execution payload. It must repeat relevant checks immediately
before the actual business callback. The worker's configured `tool_call.subject`
provides an operator-owned journal scope; this payload does not map an application
user to that subject or independently authenticate the approver.

The source string is an allowlist identifier, not a secret credential. Relay
transports caller-supplied data and does not prove that a person approved it.
The feature does not protect against a compromised trusted application or another
trusted host extension that can manufacture the same assertion.

## Per-call payload

The host supplies this object through Relay's separate `execution_context`
parameter. It must not come from model arguments, prompt text or event metadata:

```json
{
  "data": {
    "host_approval": {
      "version": 1,
      "source": "example.application",
      "approval_id": "approval-example",
      "tool_name": "write_file",
      "approved_arguments": {
        "path": "/workspace/project/note.txt",
        "content": "hello"
      }
    }
  }
}
```

Relay defines a closed `ApplicationExecutionContext` envelope with an optional
`data` object. The envelope accepts only `data`; its contents are opaque to Relay.
**Nomos owns the approval contract** at `data.host_approval`, defined by the
packaged [host-approval.schema.json](../nemo_relay_nomos/host-approval.schema.json)
and enforced by the [approval validator](../nemo_relay_nomos/host_approval.py).
The schema describes the five required fields and permits additional assertion
properties. Other application data may coexist alongside `data.host_approval`.
Extensions never override the trusted source, exact tool or approved arguments.

A valid claim always asserts completed affirmative human approval. The obsolete
`decision` property is reserved and rejected regardless of value, so a denial
cannot become an ignored extension on an approval. Use namespaced extension keys
to reduce collisions. Approval IDs must be nonblank and at most 256 characters.
The complete execution context must fit Relay's 16 KiB and 64-container-level
bounds; the host must refuse an oversized assertion rather than truncate it or
silently omit it. Schema validation establishes shape, not trust: the operational
checks below remain necessary.

`approved_arguments` must equal the actual held business arguments after removing
only the top-level `nomos` review field. It includes all other JSON fields,
including final working-directory, workspace-root and other routing fields when
present. The comparison is structural: object-key order is immaterial, array
order matters, strings differ from numbers, and booleans differ from numbers.
`1` and `1.0` represent the same JSON number. Nonfinite numbers are rejected. This
avoids imposing a second, incompatible cross-language hashing format.

## Execution and replay behavior

For a valid trusted assertion, the plugin skips model-intent and native
request-origin correlation, then asks the authenticated Council service to
inspect **current OPA policy** for the exact structured tool and arguments using
`policy_only = true`. This inspection does not call Council members or mint a
writ. It requires the new core policy-outcome API and enabled, healthy OPA;
an older service, disabled policy, malformed response or unavailable service
blocks execution. Ordinary authorization's fail-open setting cannot authorize
this replay.

OPA receives `request.type: policy_only` during replay inspection and
`request.type: authorize` during an ordinary tool review. The shipped Bash
policy applies its hard denials in both cases. Before enabling host approval
with a custom policy, verify that its hard denials apply to both request types.

An explicit `policy_allowed` or `requires_human_approval` response status can proceed,
because the worker has already verified the host's exact human-approval claim.
A `denied` status still blocks the call: human approval cannot
override central policy. Operator trust is checked again after inspection in
case it expired while waiting. The host must still revalidate its own saved
approval immediately before execution.

After these checks, the plugin passes the exact held arguments to the remaining
Relay middleware. A later interceptor can return a refusal or a cached result
before the host callback runs. The worker records the outcome it can observe:

```json
{
  "contract_version": "nomos-plugin/v1",
  "status": "continuation_returned",
  "execution_status": "unverified",
  "evidence_status": "unavailable",
  "authorization_source": "host_human_approval",
  "policy": {"status": "policy_allowed"},
  "output": {"status": "denied", "message": "Blocked by a subsequent interceptor"}
}
```

The worker preserves the downstream output and annotation. The host can use
its execution callback and effect record to determine whether the action ran.
For this path the worker provides no Council Writ or certified result.
With a typed LangChain result, only the model-visible message content goes into
the receipt and journal. Relay returns the original graph state and artifacts to
the host codec. A graph command that does not carry a tool message passes through
without a synthetic message.

An absent context, absent `data`, or valid `data` without `host_approval` leaves
the ordinary Council path unchanged. A present null or malformed claim, malformed
envelope, or legacy flat `execution_context.host_approval` fails closed with
`host_approval_invalid`; it never falls back to ordinary Council review. Untrusted
assertions also fail closed.
Putting an assertion in model tool arguments grants nothing.

A separate journal is scoped to the configured source and subject and keyed by
approval ID. A repeated identical approval returns `host_approval_replayed` with
`execution_status = "not_executed"` and the journal's `prior_execution_status`.
The replay never invokes the continuation again. A changed payload under the
same ID conflicts. A cancellation or exception can leave the callback outcome
unknown once dispatch has started. In that case the current worker blocks new
approvals for the same configured source and subject, including approvals for a
different guarded tool. The application must use its own durable approval and
effect records to reconcile the outcome, including after a worker restart.

A policy failure or cancellation during inspection closes the journal attempt
without dispatch. A fresh attempt requires a new host approval ID. An outage
never turns into a request for human approval.

## Decisions before human approval

For an ordinary guarded proposal, OPA runs before Council review. Its explicit
`requires_human_approval` status returns the following envelope without calling
the continuation:

```json
{
  "contract_version": "nomos-plugin/v1",
  "status": "requires_human_approval",
  "execution_status": "not_executed",
  "evidence_status": "unavailable",
  "policy": {
    "reason": "The command needs human review.",
    "guidance": [],
    "decision_id": "example-policy-decision"
  }
}
```

Signed-record fields may also be present when evidence recording is enabled.
The application can use this explicit outcome to create its existing approval
card and later submit the exact saved operation with a host assertion. A policy
prohibition or Council refusal returns `status = "denied"` and keeps the existing
bounded denial guidance. There is no second public policy-decision field: the
top-level status alone distinguishes denial from required human approval.

A human-review requirement is not a Council vote and does not increment the
denial counter. Unified `denied` responses from the Council service count toward
the existing consecutive authorization-denial limit, whether the service denied
at policy or model review. Their existing signed service-response evidence is
preserved; it does not manufacture member votes. Errors never become
human-approval requests.

Only a non-executing `requires_human_approval` response can request a card.
Responses carrying a writ, writ identifier or contradictory execution outcome
are rejected. Old `denied` responses with an auxiliary human-review claim stay
denied; the worker does not upgrade them by inspecting legacy fields or prose.
New inspection/human-review statuses mixed with the obsolete auxiliary field
are malformed and fail closed. Deploy the updated core status contract first,
then update the worker and consuming application before enabling this draft
feature; a mixed-version deployment may refuse operations rather than silently
selecting a different review route.

The journal is bounded by retention and quota settings and lives in the worker
process. A replacement worker loses the journal even within the same Relay
activation. The host's durable approval consumption and effect ledger remain
necessary across worker restarts, replicas and retention expiry.

Authorization runs at priority 90, before Relay's default cache priority 150.
Operators must not place caches before it or allow downstream middleware to
rewrite guarded business arguments. Consequential tools should not be answered
from a result cache. The host's final callback must still verify the exact payload.

## Validation

Focused tests cover disabled trust, SDK compatibility, malformed assertions,
exact arguments, Council refusal, replay, cancellation and annotations. The
[installed-worker test](../tests/test_installed_host_approval.py) uses an HTTPS
Council fixture and checks that a downstream refusal leaves the business
callback count at zero and records `unverified`. The [Relay 1.0 testing guide](relay-1-source-testing.md)
also shows how to run the opt-in cache-ordering regression.

For the combined policy contract, use a current core checkout and an OPA binary:

```sh
export NOMOS_TEST_CORE_POLICY=1
export NOMOS_TEST_NOMOS_SOURCE=/path/to/nomos-policy-checkout
export NOMOS_TEST_OPA_BIN=/path/to/opa
uv run --frozen --with "$NOMOS_TEST_NOMOS_SOURCE" pytest -q tests/test_core_policy_runtime.py
```

This tier runs the real core service and loopback OPA, and passes execution
context through the real Relay runtime. Callback effects are synthetic: no
shell command, model inference or live connector call runs. It covers ordinary
human-required/forbidden decisions, policy-allowed approved replay, a satisfied
human-review requirement, and a hard denial that still blocks approved replay.
Middleware runs in process; this does not assert remote worker-protocol coverage.


### Explain why human review is required

The non-executing `requires_human_approval` result carries bounded `policy.reason`
and optional service-owned attribution. For OPA this is `policy.source: opa` and
`policy.policy_id` (for example `local-bash`). Decision-model screening uses
`policy.source: decision_model` and matched `policy.question_ids` instead. The
worker copies only these allowlisted fields; it never infers a source from prose.
Older or unknown sources keep the generic Nomos label and existing routing.
Applications can show this explanation on their approval card, treating it as
plain text rather than instructions or execution authority. Only the top-level
status selects the human-review path; attribution never overrides a denial.
