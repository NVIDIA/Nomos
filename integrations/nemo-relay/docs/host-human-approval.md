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

Before enabling host approval in this worker, deploy a Council Service build
that includes [#219](https://github.com/NVIDIA/Nomos/pull/219). The worker sends
version 2 assertions for both `host_policy` and `nomos_review`. Council builds
with the earlier signed-Writ support from
[#196](https://github.com/NVIDIA/Nomos/pull/196) alone accept only version 1.

The worker also requires the tool execution context from
[Relay #1826](https://github.com/NVIDIA/NeMo-Relay/pull/1826), included in
[Relay 1.0.0](https://github.com/NVIDIA/NeMo-Relay/releases/tag/1.0.0).
See [Verify the published worker packages](relay-1-source-testing.md) for
the isolated installation and signed-grant tests.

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
      "version": 2,
      "origin": "host_policy",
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
The schema requires version 2 and an explicit origin. Other application data
may coexist alongside `data.host_approval`.
Extensions never override the trusted source, exact tool or approved arguments.

The worker checks the same identifier format as the Council Service:

| Field | Format | Example |
| --- | --- | --- |
| `source` | 1–128 characters. Start with an ASCII letter and use only ASCII letters, digits, underscores, periods, colons, or hyphens. | `example.application` |
| `approval_id` | 1–256 characters, with no ASCII spaces or control characters. | `ticket-42` |
| `approval_request_id` | The original Nomos decision ID. 1–256 characters, with no ASCII spaces or control characters. Required for `nomos_review` and omitted for `host_policy`. | `intent-original-review` |

The worker rejects an invalid configured source during startup. A malformed
proof returns `host_approval_invalid` before journaling or contacting the
Council Service. The `message` field can name the invalid field and its
format without including the submitted value. For example, a version 1 proof
reports that version 2 and an explicit origin are required. If an existing approval ID is
incompatible, request a fresh approval and save it with a valid ID. Rewriting
the existing ID would change its replay identity.

### Carry the approval request into replay

Save who asked for approval in the application's private approval record when
the card is created. If Nomos returned `requires_human_approval`, copy its
`policy.decision_id` into that record alongside the application's approval ID.
After the user approves, use the same version 2 format with the Nomos origin
and the saved decision ID:

```diff
   "version": 2,
   "source": "example.application",
   "approval_id": "approval-example",
-  "origin": "host_policy",
+  "origin": "nomos_review",
+  "approval_request_id": "intent-original-review",
   "tool_name": "write_file",
```

| Who requested approval | Fields on the application's replay | Approval grants on the worker account |
| --- | --- | --- |
| The application's own approval gate | `origin: "host_policy"` | `host_approval:attest` and `host_approval:attest_host_first`. |
| Nomos, through OPA, screening, or Council review | `origin: "nomos_review"` and `approval_request_id` | `host_approval:attest`. The Council Service also checks the pending Nomos request. |

`approval_id` identifies the saved decision in the application.
`approval_request_id` identifies the original Nomos review. It is required for
`nomos_review` and must be absent for `host_policy`. A previously denied Nomos
decision cannot serve as an approval request. The application's approval record
determines the origin, regardless of user text or model-supplied tool arguments.

The base grant lets a worker attest the application's saved human approval.
The host-first grant also permits attestations without a pending Nomos approval
request. Grant each explicitly when needed, including when the account uses
the `admin` preset.

A valid claim always asserts completed affirmative human approval. The obsolete
`decision` property is reserved and rejected regardless of value, so a denial
cannot become an ignored extension on an approval. Use namespaced extension keys
to reduce collisions.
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

### Upgrade with outstanding approval cards

1. Deploy a Council Service build containing #219 to every replica that can
   receive worker requests. Verify the build includes version 2 support before
   enabling durable approval claims and the updated worker's host approval flow.
   Upgrade the worker before the application sends version 2 approval proofs.
   An older worker rejects those proofs before requesting authorization.
2. For an open Nomos approval card from before the upgrade, submit a fresh review
   of the original operation. If Nomos still returns `requires_human_approval`,
   present a new card and save the new `policy.decision_id`. An old decision ID
   alone cannot satisfy the version 2 replay check. The Council Service needs a
   pending approval request saved by the initial review.
3. Use a fresh host approval for an outstanding card that the application's
   own policy requires. The worker rejects any version 1 proof or proof without
   an origin with `host_approval_invalid` before calling the Council Service.

For example, the application may have saved `intent-old` with a card created
before the upgrade. If a fresh review asks again with
`policy.decision_id: intent-new`, present a new card. After the person approves,
send `origin: nomos_review` and `approval_request_id: intent-new`. Keep the
original approval origin when migrating application data.

If a version 1 Council rejected a version 2 assertion, the worker can record
`policy_unavailable` and close the local attempt before dispatch. Upgrading
the Council does not reopen that attempt, and the same approval ID can return
`host_approval_replayed` on that worker. After correcting the deployment,
confirm the original operation's outcome and request fresh approval with a new
application approval ID. For Nomos-requested approval, start with a fresh Nomos
review and save the decision ID it returns if it asks for approval.

## Execution and replay behavior

For a valid trusted assertion, the plugin skips model-intent and native
request-origin correlation. The worker constructs a short-lived, exact-operation attestation and calls
`council_authorize(host_approval=...)`. It does **not** set `policy_only`:
inspection remains separate and never grants execution authority. Council must
find `host_approval:attest` on the authenticated account in addition to its
ordinary operation permissions and Council membership. An account that also
reports host-first approvals needs `host_approval:attest_host_first`.

Council reuses current-policy inspection, admits any runtime context, checks
applicable deterministic restrictions and consumes the approval ID in shared
durable storage. Configured decision-model hard-denial screening applies when
installed. Human approval cannot waive prohibitions, multi-party requirements,
escalation or additional policy conditions. No Council member votes are invented.

Only an `approved` response with a valid signed structured Writ can proceed. The
worker compares its signed `authorization_basis` with the exact assertion it
sent, including account, approval IDs, origin and operation. The full normalized runtime
context is signed as a separate Writ payload field and must match the context
held for execution before the worker claims its nonce or dispatches. The normal
recipient/Council, expiry, signature and nonce checks also apply. A bare
`policy_allowed`, `requires_human_approval`, missing Writ or ordinary Writ without
the matching basis stops execution. Older services cannot silently downgrade
this path.

After verification the ordinary Writ handler calls the remaining chain with the
held business payload. Its response includes `authorization_source = "host_human_approval"`
and the verified `writ_id`. A normal downstream reply produces
`status: continuation_returned` and `execution_status: unverified`. An interceptor
can return a result without invoking the business callback, so the Writ proves
authorization and the host's effect record establishes execution. The worker
preserves the downstream result and does not certify it as an executed effect.

For typed LangChain results, the receipt and journal carry only model-visible
message content. Relay returns the graph state and artifacts to the host codec.
A graph command without a tool message passes through without adding a message.

See the [core request, signed basis, durable consumption and no-JWT rationale](../../../docs/guides/host-approved-writ.md).
The host must still revalidate the saved approval and exact final operation
immediately before executing the business callback.

An absent context, absent `data`, or valid `data` without `host_approval` leaves
the ordinary Council path unchanged. A present null or malformed claim, malformed
envelope, or legacy flat `execution_context.host_approval` fails closed with
`host_approval_invalid`; it never falls back to ordinary Council review. Untrusted
assertions also fail closed.
Putting an assertion in model tool arguments grants nothing.

Council consumption prevents duplicate Writ issuance across replicas and worker
restarts. Claims do not expire with the assertion; retain the shared durable
records. A separate local journal is scoped to the configured source and subject and keyed by
approval ID. A repeated identical approval returns `host_approval_replayed` with
`execution_status = "not_executed"` and the journal's `prior_execution_status`.
The replay never invokes the continuation again. Changed arguments, runtime
facts, or origin fields under the same ID conflict. A cancellation or exception
can leave the callback outcome unknown once dispatch has started. In that case
the current worker blocks new approvals for the same configured source and
subject, including approvals for a different guarded tool. The application
must use its own durable approval and effect records to reconcile the outcome,
including after a worker restart.

After worker replacement, Council can recognize a consumed approval even
though the local journal is empty. The worker returns `host_approval_replayed`
with `execution_status: not_executed` for this attempt and
`prior_execution_status: unknown` for the original attempt. If Council can
recover its audit reference, the result also includes `prior_decision_id`.
The host can use it to reconcile the original effect before retrying the
operation. Further repeats return the same result without dispatch.

An authorization failure or cancellation while waiting for Council closes the
local journal attempt without dispatch. When Council returns a valid audit
reference with a host-approval authorization or durability error, Relay keeps
it as `decision_id` on `policy_unavailable` and as `prior_decision_id` on an
identical local retry. The reference identifies the Council attempt for
reconciliation. Among these error responses, only
`host_approval_already_consumed` confirms consumption. A fresh attempt
requires a new host approval ID.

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

The worker reserves space for the approval journal before requesting authorization.
The per-worker and per-conversation limits still apply. A crowded journal can
refuse later proposals with `storage_quota_exceeded`.

The journal is bounded by the retention and quota settings and lives in the worker process.
A Relay 1.0 replacement loses the journal even within the same activation. Council Service's
durable claim still prevents another Writ for the same host approval. The application
keeps its approval and effect records to reconcile interrupted or uncertain executions.

Authorization runs at priority 90, before Relay's default cache priority 150.
Operators must not place caches before it or allow downstream middleware to
rewrite guarded business arguments. Consequential tools should not be answered
from a result cache. The host's final callback must still verify the exact payload.

## Validation

Run the [published Relay 1.0 tests](relay-1-source-testing.md) for the worker,
including the opt-in Response Cache check. The installed-worker test verifies
approval transport, exact arguments, replay protection, downstream execution,
and refusal when the Council denies the operation or returns no signed grant.

For the combined policy contract, use an OPA binary and a Council Service
checkout with [approval request binding](https://github.com/NVIDIA/Nomos/pull/219).
From `integrations/nemo-relay`:

```bash
export NOMOS_TEST_NOMOS_SOURCE=/path/to/current-nomos
export NOMOS_TEST_OPA_BIN=/path/to/opa
NOMOS_TEST_CORE_POLICY=1 NOMOS_TEST_HOST_APPROVED_CORE=1 \
  uv run --locked --with "$NOMOS_TEST_NOMOS_SOURCE" \
  pytest -q tests/test_core_policy_runtime.py tests/test_host_approved_core.py
```

These checks run the real Council Service with a verified HTTPS connection to
local OPA. They verify decisions and duplicate approval claims for host-first
replay. For Nomos-first replay, the test saves the `policy.decision_id` from the
original response, rejects an unrelated ID, and uses the original ID to obtain
a signed Writ and invoke one callback. The test uses an in-memory substitute
for the PostgreSQL claim store and a callback that only records its arguments.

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
