<!--
SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
-->

# Signed authorization after host-verified human approval

An application may already own human sign-in, approval cards and saved approval
records. Nomos can delegate verification of those records to a separately
permissioned account, recheck current policy and issue a Council-signed Writ for
the exact operation. The host does not need to issue a second signed token in
this trust model. Ordinary authorization and policy-only inspection keep their
existing behavior.

## Before and after

| Policy inspection only | Host-approved authorization |
| --- | --- |
| `policy_only: true` checks current policy and never issues a Writ. | An explicit `host_approval` assertion requests an execution grant. It cannot be combined with `policy_only`. |
| `policy_allowed` and `requires_human_approval` describe policy; neither authorizes dispatch. | Only `approved` with a matching, verified Writ can permit the continuation. |
| The application still needs a valid basis to execute. | A separately permissioned caller attests its host checks; Council binds that basis, operation and runtime into its signed grant. |

```mermaid
sequenceDiagram
    participant Host as Host application
    participant Worker as Relay worker
    participant Council as Nomos Council
    Host->>Host: Validate saved human approval and exact final operation
    Host->>Worker: Tool call + private execution_context
    Worker->>Worker: Validate host assertion, call binding and configured source
    Worker->>Council: Authenticate + attest approval for exact operation/runtime
    Council->>Council: Check attestation permission and current policy
    Council->>Council: Consume approval ID in shared durable storage
    Council-->>Worker: Signed Writ with host-approval authorization basis
    Worker->>Worker: Verify signature, basis, operation, runtime, expiry and replay
    Worker->>Host: Continue through remaining middleware
    Host->>Host: Revalidate approval and execution conditions before effect
```

The callback runs only if every applicable check permits it. The diagram does
not imply Council independently authenticated the human or observed the host's
filesystem.

## Permission: reuse the existing account system

Add the `host_approval:attest` permission to the account used by the worker,
retaining its existing operation permissions and Council memberships. For example:

```sh
python scripts/agent_accounts.py set-permissions example-worker \
  --permission tool:write \
  --permission host_approval:attest
```

`set-permissions` replaces the set; retain every permission the account still
needs. No new trusted-worker registry, tool allowlist or Council setting is
introduced for this delegation. Existing tool permissions still apply. The
preset developer/operator/demo/readonly roles do not grant the new permission;
newly provisioning or refreshing the existing all-permissions admin role does.
Existing stored accounts are not automatically changed.

The grant relies on the identity resolved from the authentication token, not a
caller-supplied `agent_id` string or `source` label. Possession of a normal
operation permission does not grant attestation authority.

## Why a separate host signature or JWT is not required here

This is **delegated authorization**, not independent certification of a human
approval. The operator explicitly authorizes an authenticated account to vouch
for the application's approval checks. Council authenticates that account,
requires the attestation permission and still applies current policy.

The supported trust boundary requires:

1. The application owns a trustworthy approval record, authenticates the person,
   checks the person's authority and validates the record, validity/expiry and
   exact operation before entering Relay. It repeats relevant checks immediately
   before the business callback, including if middleware waited or changed args.
2. Host approval/runtime context is supplied through the protected application
   interface, not model arguments, model-generated text or arbitrary event data.
   The Relay host-to-worker channel must prevent unauthorized callers from
   manufacturing application execution context. A source string is not a credential.
3. The account credential is available only to components trusted to attest
   approval. Council authenticates an account, **not a worker binary**. Another
   process holding the same credential has the same account authority.
4. Worker-to-Council requests use an authenticated, confidential channel:
   verified HTTPS for remote services, or an appropriately protected local
   development boundary. A plaintext remote bearer token is not an acceptable
   substitute for protected transport.
5. The consumer verifies Council's signature and exact grant bindings before
   dispatch. Council signing records its delegated authorization; it does not
   make the original host assertion independently observed evidence.

Within these assumptions, a second token signed by the same already-trusted
component does not establish an additional independent approval authority.
It adds key provisioning, rotation and verification without proving what the
person saw or whether the filesystem facts are accurate. The existing account
permission expresses the delegation, and the Council Writ is the signed
execution authority.

This is not a claim that signatures are never useful. A separate trusted approval
service, untrusted intermediaries, independently verifiable approval provenance,
or a requirement to resist misuse of the worker credential would need a stronger
proof mechanism, such as an independent issuer's signature or stronger client
authentication. This feature does not implement that trust model. It does not
protect against an application/account that the operator deliberately trusted
making a false assertion.

Runtime admission remains separate: supplied runtime facts must also pass the
existing authenticated agent/source/tool checks from the
[runtime-context contract](tool-runtime-context.md). Attestation permission does
not waive them. No new runtime or approval signing key is introduced.

## Request: assert approval for the exact structured operation

The worker validates the host's `execution_context.data.host_approval` locally,
then calls the existing `council_authorize` API with a **separate top-level**
`host_approval`. It constructs that short-lived assertion; the model does not.
The raw Relay envelope and full saved approval record are not forwarded.

Selected request fields, with explanatory digest/time placeholders:

```json
{
  "api_version": "v2",
  "agent_id": "example-worker",
  "council_id": "operations",
  "tool_call": {
    "schema_version": 1,
    "tool_name": "shell.run",
    "subject": "example-user",
    "arguments": {
      "command": "rm note.txt",
      "cwd": "/Users/example/project"
    }
  },
  "host_approval": {
    "version": 1,
    "source": "example.application",
    "approval_id": "approval-123",
    "operation": {
      "kind": "tool_call",
      "schema_version": 1,
      "tool_name": "shell.run",
      "subject": "example-user",
      "arguments_sha256": "<nomos-json-v1 digest of those exact arguments>",
      "canonicalization": "nomos-json-v1"
    },
    "runtime_context_sha256": null,
    "attested_at": "<current numeric Unix time>",
    "expires_at": "<numeric Unix time at most 120 seconds later>"
  }
}
```

Supply the normal authentication credential and review fields as well.
Placeholders illustrate the contract; real digests are 64 lowercase hex
characters and times are finite numbers. `runtime_context_sha256` is null only
when no runtime context is supplied. Otherwise it hashes the normalized
`tool_call.runtime_context` using sorted-key compact UTF-8 JSON, including the
runtime model's explicit defaults. The worker uses a 60-second assertion window;
Council accepts at most 120 seconds, allowing up to five seconds of future clock
skew. These are assertion times, not a claim about when the user clicked Approve.
The host still owns the saved approval's actual expiry.

Council rejects mismatched operation/runtime, stale assertions, unauthenticated
callers and accounts missing `host_approval:attest`. It reauthenticates after
inspection so revoked attestation authority cannot proceed to consumption.

## Policy, consumption and signing

Council reuses `policy_only` inspection internally; it does not change the
public meaning of that flag. OPA must be enabled and return a real usable
verdict. A fail-open error, undefined result or disabled OPA cannot authorize
this path. The additional hard-denial screening from the separate screening
feature applies when that feature is installed; it is not a prerequisite.
Human-review-only questions are not asked again.

An OPA `requires_human_approval` requirement can be satisfied by the admitted
assertion. A hard deny still stops the operation. Existing deterministic Council
hard denials, multi-party/quorum requirements, escalation requirements and
additional policy conditions also cannot be waived by a single host approval.

Before signing, Council atomically consumes an approval key scoped to the
authenticated account, source and approval ID. PostgreSQL uses a unique row;
Redis uses `SET NX` without expiry. Claims deliberately outlive the short
assertion window: refreshing timestamps, restarting a process or using another
Council replica does not permit the same approval to mint another grant.
Changing the command under a consumed approval ID also fails. New approvals
must use new IDs; normal account credential rotation does not reset consumption.

These claims require durable storage shared by the Council replicas. Configure
Redis persistence/no-eviction appropriately when Redis is the durable backend;
losing or deleting consumption records loses this issuance protection. Do not
prune them merely because the assertion or Writ expired. PostgreSQL deployments
must apply migration `0009_host_approval_claims.sql` before enabling the feature.

Consumption is conservative. If signing, audit or delivery fails after a claim,
Nomos does not automatically release it or issue a second grant. Reconcile the
uncertain outcome and obtain a fresh approval when necessary. No automatic
retry is added.

The Writ retains the existing signed operation and admitted runtime context and
adds `authorization_basis` with `kind: host_human_approval`, the authenticated
attesting account, the assertion and its policy-inspection decision ID/outcome.
`threshold_used` is `host_human_approval`, with no fabricated member votes or
chairman assessment. The grant lasts at most 30 seconds and never beyond the
assertion expiry. Audit records link the separate policy inspection to the
host-approved authorization.

## Compatibility and deployment

Update Council and the worker together for this opt-in path. The worker requires
`approved` **and** a valid signed Writ carrying the matching approval basis;
inspection statuses, an old ordinary Writ or an older service that ignores the
new field cannot dispatch the tool. The normal signature, recipient, Council,
operation, runtime, expiry and replay checks remain in force.

The new signed basis is optional for ordinary structured grants. Without it,
the existing v2 payload shape/bytes remain unchanged; legacy command grants are
unchanged. Older strict verifiers reject new host-approved grants, with no silent
fallback. `policy_only: true` still never mints a Writ. The application remains
responsible for final execution and approval checks.
