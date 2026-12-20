<!--
SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
-->

# Signed authorization after host-verified human approval

An application can keep its existing human-approval interface and still require an
execution grant signed by the Nomos Council service before a tool runs. After the
application validates a saved approval, the Nomos Relay worker asks the Nomos Council
service to recheck current policy and issue that grant. The worker verifies the returned
grant before allowing the application to execute the tool.

Start with [v2 approval fields and origins](#bind-the-approval-to-its-origin)
for the two replay paths. Today, the Council Service checks the pending Nomos
request when applicable and rechecks policy for both origins. The
[intended replay semantics](#intended-replay-semantics) describe how a later
implementation can reuse the original Nomos review until it expires.

**The Council service owns the database transaction and Writ signing. The Relay worker
calls Council's API; it does not connect to Council's PostgreSQL database.**

## Who does what, and what the terms mean

| Name | Meaning in this guide |
| --- | --- |
| **Host application** | The application that authenticates the person, displays the approval UI, saves the approval and ultimately runs the tool. "Host" means this application, not necessarily a particular computer. |
| **Nomos Relay worker** | The Nomos middleware plugin. It checks the application's approval assertion, calls Council and verifies the returned grant before calling the remaining middleware and the application's tool-execution callback. |
| **Nomos Council service** | The API service that authenticates the worker's account, checks permissions and policy, records consumed approvals in PostgreSQL, and signs Writs. This host-approved path does not repeat full Council-member voting. |
| **OPA** (Open Policy Agent) | The policy engine Council consults for configured rules, including hard denials and requirements for human approval. |
| **Writ** | A Council-signed execution grant for an exact operation, recipient, runtime context when supplied, and validity window. A Writ is permission to execute, not proof that execution happened. |
| **Approval assertion / attestation** | The worker's short-lived statement that the host application verified human approval for the exact operation. Council accepts it only from an authenticated account with delegated authority. |
| **Runtime context** | Host-reported execution facts, such as the initial working directory and mappings between logical and execution-side workspace paths. These facts do not prove filesystem confinement. |
| **Approval claim** | A permanent database row recording that one approval has been consumed. It prevents issuing another Writ from the same approval. |
| **Deployment administrator / operator** | The person or team configuring Council, account permissions and the database deployment. |

To configure the feature, start with [account
permissions](#permission-reuse-the-existing-account-system) and [approval-claim
storage](#enable-durable-approval-claims). For database replication examples, see
[Examples A–D](#postgresql-terms-and-configuration-examples).

## Before and after

**Policy-only inspection** checks current policy without issuing a signed execution
grant. This feature adds a separate host-approved authorization path:

| Policy inspection only | Host-approved authorization |
| --- | --- |
| `policy_only: true` checks current policy and never issues a Writ. | An explicit `host_approval` assertion requests an execution grant. It cannot be combined with `policy_only`. |
| `policy_allowed` and `requires_human_approval` describe policy; neither grants permission to execute a tool. | Only `approved` with a matching, verified Writ can let the worker continue to the application's tool-execution callback. |
| The application still needs a valid basis to execute. | The worker uses an account allowed to attest the application's approval checks; Council binds that basis, operation and runtime into its signed grant. |

**Figure 1 — From a saved human approval to a verified execution grant.**

```mermaid
sequenceDiagram
    participant Host as Host application
    participant Worker as Relay worker
    participant Council as Nomos Council service
    Host->>Host: Validate saved human approval and exact final operation
    Host->>Worker: Tool call + private execution_context
    Worker->>Worker: Validate host assertion, call binding and configured source
    Worker->>Council: Authenticate + attest approval for exact operation/runtime
    Council->>Council: Check attestation permission and current policy
    Council->>Council: Consume approval ID in shared durable storage
    Council->>Council: Audit the approval and mint attempt
    Council->>Council: Sign, persist and audit the mint result
    Council-->>Worker: Signed Writ with host-approval authorization basis
    Worker->>Worker: Verify signature, basis, operation, runtime, expiry and replay
    Worker->>Host: Continue through remaining middleware
    Host->>Host: Revalidate approval and execution conditions before effect
```

The tool-execution callback runs only if every applicable check permits it. The Council
service relies on the trusted application's approval assertion; it does not
independently observe the human approval or the host filesystem.

## Bind the approval to its origin

A host application can ask a person before it submits an operation to Nomos.
Nomos can also ask after its own review. The application saves which path
created the prompt and passes that origin through the worker after approval.
Both paths send a `host_approval` assertion with `version: 2`.

| Who asks first | Fields in `host_approval` | Current checks in the Council Service |
| --- | --- | --- |
| Host application | `origin: host_policy` and the host's `approval_id` | The worker account has both `host_approval:attest` and `host_approval:attest_host_first`. The service rechecks OPA, hard-denial screening, and deterministic Council policy before issuing a Writ. |
| Nomos | `origin: nomos_review`, the host's `approval_id`, and `approval_request_id` | The worker account has `host_approval:attest`. OPA, decision-model screening, or the Council vote asked for approval for this account, Council, operation, and admitted runtime context. The service then performs the same policy rechecks. |

The Council Service returns a `decision_id` on the first review. If it returns
`requires_human_approval` for an authenticated structured request eligible for
this feature, it saves a matching approval request in PostgreSQL before replying.
The pending request lasts 3,600 seconds (1 hour) by default. The Council operator can
[set a different lifetime](#set-the-pending-approval-request-lifetime), and the
application can enforce an earlier deadline on its approval card. A policy-only
inspection or a denial creates no pending request.

Open the approval card after a successful `council_authorize` response with
`status: requires_human_approval`. Use `council_check_status` to inspect the
recorded review state. The authorization response confirms the pending request
was saved.

For example, the initial Nomos response can be:

```yaml
status: requires_human_approval
decision_id: intent-initial-review
policy:
  source: opa
  reason: "Removing the fixture requires human approval."
```

After the person approves, the worker includes the original `decision_id`
as `host_approval.approval_request_id`. The separate `approval_id` identifies
the saved human response in the host application:

```yaml
host_approval:
  version: 2
  source: example.application
  origin: nomos_review
  approval_id: approval-123
  approval_request_id: intent-initial-review
  # Include operation, attested_at, and expires_at as in the full request below.
```

For a host-first prompt, set `origin: host_policy` and omit
`approval_request_id`. The host application and its worker are the trusted
source of that origin. When the same worker account can attest both origins,
it has the authority to attest a host-first prompt. Grant that additional
authority only to accounts that need it.

Before signing, the Council Service consumes the original Nomos request and
claims the application's approval ID in **one PostgreSQL transaction**. A
missing, expired, mismatched or previously consumed Nomos request cannot
authorize execution. The original request and the new policy inspection are
separate records. In the signed authorization basis, `approval_request_id`
names the first review and `policy_check_id` names the replay check.
If the transaction commits and the review audit is still unavailable on retry,
the service can report that the authenticated account's approval ID was
consumed. It supplies a decision reference only when it can verify the
matching audit record. A consumption response grants no execution authority.

## When Council reviewers ask for human approval

For a structured tool call, any Council reviewer can vote `approve`, `deny`,
or `requires_human_approval`. The third vote means the reviewer is willing
to let the exact operation proceed once a person approves it. A reviewer
who believes consent would leave a concern unresolved should vote `deny`.
Each reviewer still supplies their reasoning. Legacy command reviews and
the separate packaged-file Code Review member keep their two-vote format.

The built-in reviewer prompt lists all three votes for structured tool calls.
If you supply a full `system_prompt_override`, include the third vote in your
own response instructions when you want that reviewer to request consent.

### How the Council counts the votes

The Council uses the required vote weight already selected for the review.
With three equally weighted reviewers, majority normally requires two votes and
unanimity requires three. A stricter configured minimum still applies.

1. If the **approve** votes alone reach the required weight, approve.
2. Otherwise, if **approve + require human approval** reach the weight,
   ask for human approval.
3. If the votes cannot reach either threshold, the review grants no authorization.
   A completed ballot without enough support is denied.

| Final votes from three equal reviewers | Majority | Unanimity |
| --- | --- | --- |
| Approve, approve, require human approval | Approve | Ask for approval |
| Require human approval, require human approval, deny | Ask for approval | Deny |
| Approve, require human approval, deny | Ask for approval | Deny |
| Approve, approve, deny | Approve | Deny |

An enforced OPA or decision-model hard denial can stop a request before
the vote. A dissenting reviewer vote is counted under the Council's voting
rule, so two unconditional approvals can still outweigh one reviewer who
identifies a credential concern. Use a hard-deny rule when an independently
confirmed condition must always block execution.

A native `REQUIRE_APPROVAL` rule with one required approver and no extra
conditions or quorum requirement can be satisfied by one verified host approval.
If the request goes to Council and conditional votes reach the threshold,
Council can ask the host to prompt the user. If the host already obtained
approval, the signed-replay request goes directly through current policy
checks without another Council vote.

An explicit `REQUIRE_QUORUM` rule still requires Council votes. If the tally
reaches its threshold only by counting conditional votes, the service returns
`denied` with no Writ. The audit preserves the ballots and explains the
native policy requirement. Enough outright approvals can authorize the
operation through the ordinary Council flow.

For `council_authorize` to return a Council-originated approval request, the
caller needs an authenticated `host_approval:attest` grant, the current proposal
needs an evaluated OPA `allow`, and the Council needs a signer and PostgreSQL
with [durable approval claims enabled](#enable-durable-approval-claims). If a
prerequisite is missing, Council records the conditional votes and returns a
denial explaining what blocks signed replay. If the Bash parser fallback is
unavailable or reaches a limit, Council explains that before the host asks for
approval. Retry when the parser is available, or submit a simpler operation if
it reached a limit. An outright Council approval still follows the ordinary
authorization path. Existing OPA and screening approvals retain their own
continuation rules.

If the conditional review is decided but its ledger append fails, the service
withholds the authorization response and retries the original audit payload
while the process is running. The retry uses the same decision ID, votes and
review context. If the ledger already holds a conflicting record for that
decision, the service stops retrying and reports an audit conflict to the
request owner. The conflicting local ballot stays out of durable workflow status.

### When a reviewer times out

While reviewers are still responding, a conditional majority stays open.
An outstanding reviewer might supply enough outright approval weight for the
Council to approve the operation without asking a person.

When the round ends, `council_authorize` tallies the valid votes received in that
round. A timeout contributes zero weight. With three equally weighted reviewers,
one `approve`, one `requires_human_approval`, and one timeout meet a two-vote
majority for human approval. If unanimity is required, those two votes fall short
and the service reports an incomplete review. Independently enforced policy
denials still stop execution.

Python callers that manage their own round through `SecurityCouncil` can use
`finalize_intent_review()` after their reviewers respond or the round ends.
Call it explicitly to close a conditional outcome after revising ballots.
For an incomplete round, pass the IDs of the reviewers who voted in that round
as `partial_voters`. This excludes ballots left over from an earlier debate
round. Once an end-of-round tally closes the vote, a later ballot cannot change it.

The Council Service commits the consolidated vote audit before returning a
conditional outcome or publishing it to the shared workflow store. If the
append fails, the service retries the original audit while the process is alive.
If the append is delayed or the process stops before commit, the shared
workflow cache can continue to show the earlier pending state or expire it.
Use the Council response or consolidated ledger record for the review outcome.
The service returns a human-approval handoff only after the audit commits.

### Walkthrough for a package install

1. An application proposes installing dependencies from its project's
   lockfile. Its decision-model screening does not detect the installation
   with enough confidence to ask for approval, so the Council reviews the
   proposal. The application's review instructions say to ask before installing.
2. Two reviewers vote `requires_human_approval` and the third votes `approve`.
   When the required weight is three, the Council reaches it only by counting
   the two conditional votes. The service returns the following fields from
   `council_authorize` and records the votes in the review audit.

   ```json
   {
     "status": "requires_human_approval",
     "decision_id": "<council-decision-id>",
     "error": "Council review requires human approval before this tool call can run.",
     "writ": null
   }
   ```

3. A compatible host displays an approval request for the exact operation.
   If the person approves, the host verifies the saved approval. The worker
   submits the [host approval assertion](#request-assert-approval-for-the-exact-structured-operation)
   with `origin: nomos_review` and the original `decision_id` as `approval_request_id`.
   The Council rechecks current OPA policy and enforced deny-only screening
   before it can issue a Writ. A denial at either check stops execution.
   The full Council ballot is not repeated during this replay.

To run an operation through this flow, the host and any Relay worker must support
the `requires_human_approval` response and the host-approved replay described
in this guide. Signed replay also requires an evaluated OPA result, a worker
account with `host_approval:attest`, and PostgreSQL approval claims. Upgrade
Council replicas that share workflow storage together before serving reviews
that can produce the new `requires_human_approval` workflow state.
For an older-image rollback with shared PostgreSQL workflow storage, follow the
[rollback steps for retained status](../workflow-state-retention.md#roll-back-after-council-human-approval-votes).

## Request: assert approval for the exact structured operation

The Nomos Relay worker validates the host's `execution_context.data.host_approval`
locally, then calls the existing `council_authorize` API with a **separate top-level**
`host_approval`. It constructs that short-lived assertion; the model does not. The raw
Relay envelope and full saved approval record are not forwarded.

The following example shows selected fields in the **worker-to-Council API request**. It
uses illustrative placeholders for the argument hash and times:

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
    },
    "runtime_context": {
      "version": 1,
      "source": "example.application",
      "runtime": {
        "working_directory": "/Users/example/project",
        "workspace_mappings": []
      }
    }
  },
  "host_approval": {
    "version": 2,
    "source": "example.application",
    "origin": "nomos_review",
    "approval_id": "approval-123",
    "approval_request_id": "intent-initial-review",
    "operation": {
      "kind": "tool_call",
      "schema_version": 1,
      "tool_name": "shell.run",
      "subject": "example-user",
      "arguments_sha256": "<nomos-json-v1 digest of those exact arguments>",
      "canonicalization": "nomos-json-v1"
    },
    "attested_at": "<current numeric Unix time>",
    "expires_at": "<numeric Unix time at most 120 seconds later>"
  }
}
```

Supply the normal authentication credential and review fields as well. Placeholders
illustrate the contract; real digests are 64 lowercase hex characters and times are
finite numbers. The `runtime_context.version` field belongs to the separate
runtime schema. When supplied, `tool_call.runtime_context` carries the full runtime
facts separately from the approval assertion. Council admits those facts and includes
them in the signed Writ; the worker compares the signed context with the context held
for execution. The worker uses a 60-second assertion window. The Council service accepts
at most 120 seconds, allowing up to five seconds of future clock skew. These are
assertion times, not a claim about when the user clicked Approve. The host still owns
the saved approval's actual expiry.

The Council service rejects mismatched operations, untrusted runtime context, stale
assertions, unauthenticated callers and accounts missing `host_approval:attest`. It
reauthenticates after inspection and rechecks runtime-reporting authority when runtime
context is present. A revocation observed at that check stops the request before it
consumes the approval. A request that has already passed the check may finish.

## What Council returns, and what the worker verifies

After all checks pass, the Council service returns a response like this (selected fields
with illustrative IDs):

```yaml
status: approved
decision_id: intent-456  # The host-approved authorization request.
writ_id: writ-789       # The resulting execution grant.
writ: "<serialized Council-signed Writ>"
```

Inside that signed Writ, `authorization_basis` records why this operation was
authorized. If the request supplied accepted runtime facts, the full normalized
`runtime_context` is a separate signed field:

```yaml
# Selected fields inside the signed Writ payload:
threshold_used: host_human_approval
runtime_context:  # Omitted when no runtime context was supplied.
  version: 1
  source: example.application
  runtime:
    working_directory: /Users/example/project
    workspace_mappings: []
authorization_basis:
  kind: host_human_approval
  version: 2
  origin: nomos_review
  approval_request_id: intent-initial-review
  authenticated_agent_id: example-worker
  approval_id: approval-123
  policy_check_id: intent-100  # Council-generated ID of this request's policy recheck.
  policy_decision: requires_human_approval
  # Also contains the assertion's source, exact operation and validity times.
```

`policy_check_id` identifies the **internal policy recheck the Council service
performs during this same `council_authorize` request**, before issuing the Writ.
Council generates that check's ID and includes it in the signed approval basis
so the grant can be traced to its policy-check audit record. The application and
Relay worker do not supply it or make an extra API call to obtain it. It is not
the ID of the human's approval.

The example uses different IDs for these different records:

| Field | Example | What it identifies |
| --- | --- | --- |
| `approval_id` | `approval-123` | The host application's saved human approval, reported by the worker. |
| `approval_request_id` | `intent-initial-review` | The initial Nomos decision that asked for human approval. The worker copies its `decision_id` for the Nomos-first path. |
| `authorization_basis.policy_check_id` | `intent-100` | Council's internal policy-recheck record for this request. |
| Response `decision_id` / claim row `intent_id` | `intent-456` | The host-approved authorization request that consumes the approval and can produce a Writ. |
| `writ_id` | `writ-789` | The resulting signed execution grant. |

Here, `policy_decision: requires_human_approval` records what OPA required.
The accepted host approval satisfies that requirement; `status: approved` in the
API response means Council issued the execution grant after all checks passed.

The worker verifies the signature, authenticated account, approval basis, exact
operation, expected runtime, recipient, Council, expiry and replay protection before
proceeding. The approval basis and runtime facts are both covered by the Council
signature. No Council-member votes or chairman assessment are invented. The grant lasts
at most 30 seconds and cannot outlive the assertion.

## Intended replay semantics

For `origin: nomos_review`, the intended contract is to honor the original
Nomos review until its pending approval request expires. The Council Service
can complete that review after verified human approval for the exact operation
and admitted runtime context. It still checks the worker account's current
permissions and consumes the approval request and host approval ID together
before signing. An expired request requires a fresh review.

For `origin: host_policy`, the host asked before the first Nomos review. The
Council Service evaluates OPA, configured deny screening, and deterministic
Council policy during replay before it can sign a Writ.

The implementation described below validates and consumes the pending request.
It currently rechecks policy for both origins. Reusing the original
`nomos_review` result requires a separate implementation change.

## Policy, consumption and signing

A saved human approval does not bypass current policy. For this path, the **Council
service asks OPA for an execution-authorization decision**. The public policy-inspection
API still cannot issue a Writ:

| Council request | OPA `request.type` | Can this flow issue a Writ? |
| --- | --- | --- |
| Standalone `policy_only: true` | `policy_only` | No. |
| Authorization with an accepted `host_approval` | `authorize` | Yes, after all remaining checks pass. |

Internally, the Council service reuses the inspection stages to avoid repeating full
Council voting. That implementation detail does not change the OPA request type shown
above.

This distinction matters for custom policies that allow inspection but prohibit
execution. For example, a deletion denied for `request.type: authorize` must not receive
a Writ just because inspecting that deletion is permitted.

The Council Service runs the same replay checks for both approval origins.
It evaluates the exact operation against current policy without reopening
Council voting.

| Check | What passes and what stops replay |
| --- | --- |
| **OPA execution policy** | OPA must evaluate the operation and return `allow` or `requires_human_approval`. The verified approval satisfies the latter. An OPA denial, an undefined decision, or an unavailable or disabled OPA check prevents Writ issuance. |
| **Decision-model screening** | Once OPA allows or asks for approval, enabled screening asks only the questions under `system_one.screening.rules` whose effective action is `deny`. An omitted rule action inherits `default_action`, which defaults to `deny`. In enforce mode, a score at or above the rule's threshold denies replay, and a missing or invalid required answer stops it with an error. Shadow mode records the result and leaves enforcement to the other checks. Questions whose action is `requires_human_approval` are skipped on replay. |
| **Native Council policy** | A single verified host approval can satisfy a single-approver rule with no additional conditions. A native denial, explicit quorum, escalation, requirement for multiple approvers or more than one unit of quorum weight, or an additional policy condition prevents Writ issuance. |

For example, if a credential-disclosure question is configured with
`action: deny` and a package-installation question with
`action: requires_human_approval`, replay evaluates the credential-disclosure
question using its current threshold. That question can still deny an operation
the user approved.

Before signing, the Council service must also commit an approval claim, as explained in
[approval-claim storage](#enable-durable-approval-claims). Policy acceptance alone is
not proof that a Writ was signed, stored or delivered.

## Permission: reuse the existing account system

Run the account command from a Nomos checkout in the operator environment, with
`COUNCIL_DATABASE_URL` pointing to the same PostgreSQL account store that Council
uses. Add `host_approval:attest` to the worker's registered account, retaining its
existing operation permissions and Council memberships. This is the worker's
service account, not the human user's sign-in account. If that worker also reports runtime
context, it independently needs
[`runtime_context:attest`](tool-runtime-context.md#grant-runtime-reporting-through-the-account-cli).
Both approval paths require `host_approval:attest`. The additional
`host_approval:attest_host_first` grant lets the worker attest a host-requested
approval without a pending Nomos request. Account presets, including
`admin`, omit both approval grants.

**Example A — The worker completes approvals requested by Nomos.** This
worker also invokes the tool and reports runtime context. Its only approval
grant is `host_approval:attest`.

```sh
python scripts/agent_accounts.py set-permissions example-worker \
  --permission tool:write \
  --permission host_approval:attest \
  --permission runtime_context:attest
```

**Example B — The worker also attests approvals requested by the host.**
The account needs both approval grants. The payload for this path still uses
`origin: host_policy`.

```sh
python scripts/agent_accounts.py set-permissions example-worker \
  --permission tool:write \
  --permission host_approval:attest \
  --permission host_approval:attest_host_first \
  --permission runtime_context:attest
```

`set-permissions` replaces the set. Retain every permission the account still needs.
Council uses the existing account store and permissions for this delegation; there is no
separate Council-side trusted-worker registry. Enable approval-claim storage separately
below, and configure the [worker's trusted application source and
tools](https://github.com/NVIDIA/Nomos/blob/feat/relay-host-approved-writ/integrations/nemo-relay/docs/host-human-approval.md).
Existing tool permissions still apply. The separate runtime grant applies when
the worker supplies runtime context.
Grant each permission explicitly to the accounts that need it. The preset
change applies when provisioning or resetting a role, and existing account grants persist.

The grant relies on the identity resolved from the authentication token, not a
caller-supplied `agent_id` string or `source` label. Possession of a normal operation
permission does not grant attestation authority.

## Enable durable approval claims

The same human approval must not produce two Writs, even when two Council instances receive it
concurrently. The database therefore records **a claim**: a permanent row saying that
this account/source/approval ID has been consumed. A unique key allows only one request
to insert that row. The additional requirement is **durability**: the claim must survive
recovery, including any supported failover, after the Council service has acknowledged
it and issued a Writ. Refreshing assertion times, restarting a process or using another
Council instance must not permit reuse. Use a new ID for a new approval; rotating an
account's credential does not reset consumed approvals.

Host-approved issuance is **disabled by default**. Enable it in the **Council YAML
configuration** (not Relay's `plugins.toml`):

```yaml
storage:
  mode: postgres
  dsn: "${COUNCIL_DATABASE_URL}"  # PostgreSQL connection string / writer endpoint.
  host_approval_claims: enabled
```

Enabling claims with `storage.mode: redis` is a startup configuration error:

```text
storage.host_approval_claims=enabled requires storage.mode=postgres; received redis
```

Redis also refuses claims at runtime, so it cannot issue a host-approved Writ through a
configuration bypass. Ordinary Redis-backed authorization is unchanged. Redis support
would require its own persistence and recovery implementation; atomic `SET NX` alone
does not ensure that a claim survives failover.

**Database migrations run automatically by default.** With PostgreSQL storage, Council
initialization applies pending migrations, including
[`0009_host_approval_claims.sql`](../../nomos/store/migrations/0009_host_approval_claims.sql),
which adds the **`host_approval_claims` database table** used when
`storage.host_approval_claims: enabled`. The configuration setting enables host-approved
issuance; the migration creates the database schema that stores consumed approvals:

| Column in `host_approval_claims` | Purpose |
| --- | --- |
| `approval_key` (`TEXT PRIMARY KEY`) | Unique key derived from the authenticated account, source and approval ID; prevents consuming that approval twice. |
| `intent_id` (`TEXT NOT NULL`) | Council-generated ID of the host-approved authorization request that consumed this approval. Also returned as that response's `decision_id`; distinct from the human `approval_id` and the `writ_id`. |
| `consumed_at` (`TIMESTAMPTZ NOT NULL DEFAULT now()`) | Records when the claim was inserted. |

For example, the application supplies human approval ID `approval-123`. Council creates
authorization request `intent-456` and claims the approval with a row like this (IDs and
hash are illustrative):

```yaml
# One row in the host_approval_claims table:
approval_key: "<hash of authenticated account + source + approval-123>"
intent_id: intent-456
consumed_at: "<database insertion timestamp>"
```

The unique `approval_key` prevents reuse. `intent_id` links the claim to the Council
request that consumed it; it is not the ID of the earlier policy inspection. If issuance
succeeds, the response identifies that request with `decision_id: intent-456` and
identifies the resulting Writ separately with `writ_id`.

Startup migrations create this table even while `storage.host_approval_claims` is
`disabled`; creating the table does not enable issuance. The existing setting
`storage.run_migrations_on_startup` defaults to `true`, so you normally do not need to
run this SQL manually. The database account must have the required schema creation
permissions. Applied migrations are recorded and skipped on later starts; database locks
coordinate concurrent Council instances.

If your deployment disables startup migrations, an operator must apply pending
migrations before starting Council with host-approved issuance enabled:

```bash
# Uses the PostgreSQL connection string in COUNCIL_DATABASE_URL.
python -m nomos.store.migrate --dry-run  # Preview pending migrations.
python -m nomos.store.migrate            # Apply them.
```

Several Council instances may share the same PostgreSQL writer endpoint. Before changing
stores, stop older Council instances from accepting new writes and preserve their
consumed-approval history. An empty database or an old backup must not make a consumed
approval usable again. This feature does not automatically migrate Redis claims or
change running deployments.

### Set the pending approval request lifetime

To let a newly issued Nomos approval request be replayed for 10 minutes, add
this field to the existing `storage` block in the Council's `council.yaml`.

```yaml
storage:
  host_approval_request_ttl_seconds: 600
```

The field accepts whole seconds from 1 to 86,400 seconds (24 hours). If omitted,
new requests expire after 3,600 seconds (1 hour). Each pending row keeps
the deadline it was saved with when the configuration changes. After that
deadline, the host must submit the operation for a fresh review. This setting
applies to the Council's pending request. The host's approval-card deadline
and signed Writ expiry are independent.

### Who guarantees what?

| Component | Responsibility |
| --- | --- |
| **Nomos Council service / `PostgresStore`** | Insert the unique claim in an independent transaction; set `synchronous_commit = on`; wait for successful COMMIT before signing; withhold the Writ on an error, cancellation or uncertain commit. |
| **Nomos Relay worker** | Call Council's API and verify its returned Writ before continuing. The worker does not run Council's SQL or connect to its PostgreSQL database. |
| **PostgreSQL deployment** | Keep the claims table logged and storage durable (`fsync=on`, `full_page_writes=on`). Preserve acknowledged commits across recovery. If failover is supported, configure synchronous standbys and safe promotion. |
| **Database HA operator or managed service** | Select a standby containing acknowledged claims, prevent the old primary accepting writes, route the writer endpoint to the new primary, and maintain synchronous replication after promotion. |

**Figure 2 — The approval claim must commit before Writ signing.**

```mermaid
sequenceDiagram
    participant N as Nomos Council service
    participant P as PostgreSQL primary
    participant S as Required synchronous standby
    N->>P: BEGIN
    N->>P: SET LOCAL synchronous_commit = on
    N->>P: INSERT unique claim
    N->>P: COMMIT
    P->>P: Flush claim WAL to durable storage
    P->>S: Replicate WAL (when synchronous replication is configured)
    S-->>P: Confirm durable WAL flush
    P-->>N: COMMIT succeeded (new claim)
    N->>N: Continue audit, signing and Writ persistence
```

If a synchronous standby is not configured, PostgreSQL waits only for the primary's
local flush. **`synchronous_commit = on` alone does not guarantee survival of
failover.** The figure's standby acknowledgment applies only when synchronous
replication is configured. The Council service does not configure or certify the
database topology and does not implement a failover manager.

### PostgreSQL terms and configuration examples

| Term / setting | Meaning | Where it is set |
| --- | --- | --- |
| **WAL** (write-ahead log) | PostgreSQL's durable record of changes, used for crash recovery and replication. | Managed internally by PostgreSQL. |
| **Primary / standby** | The primary accepts writes; a standby receives WAL and can be promoted to replace it. | PostgreSQL deployment and HA management. |
| `synchronous_commit` | Controls what a transaction waits for before COMMIT succeeds. With `on`, wait for local WAL flush and, when configured, the required synchronous standbys' WAL flush. | The Council service's `PostgresStore` sets it for each claim transaction using `SET LOCAL`. |
| `synchronous_standby_names` | Names eligible synchronous standbys and specifies how many must acknowledge. It does not create replicas or elect a primary. Names match standby replication connections' `application_name`. | Database administrator: `postgresql.conf`, managed-service equivalent, or HA manager configuration on servers that can become primary. |
| **Failover / fencing** | Promote a suitable standby and prevent the old primary from continuing to accept writes. | External HA management / managed database service. |

#### Example A — Record an approval as consumed before signing a Writ

Suppose Council receives an authorization request using human approval `approval-123`.
Before signing a Writ, the Council service must record that this approval has been
consumed, so a concurrent or later request cannot use it for another Writ.
**The Nomos Council service runs this SQL automatically**, through its PostgreSQL
storage component (`PostgresStore`). Operators do not run it for individual
approvals, and it is not an extra Council API parameter. The example key and
intent ID are illustrative.

```sql
BEGIN;
-- Require durable commit even if this connection normally uses async commits.
SET LOCAL synchronous_commit = 'on';

-- Only one request can insert the unique key for this approval.
INSERT INTO host_approval_claims (approval_key, intent_id)
VALUES ('example-approval-key', 'example-intent-id')
ON CONFLICT (approval_key) DO NOTHING
RETURNING approval_key;

-- The Council service must wait for successful commit before proceeding to Writ signing.
COMMIT;
```

| Database outcome | What the Council service does next |
| --- | --- |
| INSERT returns a row **and COMMIT succeeds**. | The request owns the new claim. Council may proceed with audit, signing and Writ persistence; those checks must also succeed before returning a Writ. |
| INSERT returns no row. | The approval was already consumed. Stop without issuing another Writ. |
| The transaction fails, is cancelled, or its COMMIT acknowledgment is lost. | Withhold the Writ. The claim may have committed despite a lost acknowledgment; do not automatically release it or retry issuance. |
| PostgreSQL sends a warning during a successful claim transaction. | Withhold the Writ. PostgreSQL can commit locally when it abandons the synchronous standby wait. Reconcile the claim before retrying. |

`SET LOCAL` changes only this transaction, so unrelated uses of the pooled connection
retain their normal commit settings. The durability achieved by `on` depends on the
PostgreSQL deployment: local primary storage alone, or local storage plus the required
synchronous standbys configured in Example B or C.

Examples B–D are **alternative PostgreSQL deployments**, not settings to apply together.
The database administrator chooses and operates the deployment; the Relay worker always
uses the Council API.

#### Example B — Require both standbys before acknowledging a claim

Start with primary A and standbys B and C, with streaming replication and authentication
already configured. Give each standby a distinct replication `application_name`
(`standby_b` and `standby_c`). PostgreSQL does not enforce that those names are unique.
The database administrator can then set:

```conf
# postgresql.conf on A (or the managed-service / HA-manager equivalent):
# Require durable acknowledgment from BOTH named standbys.
synchronous_standby_names = 'ANY 2 (standby_b, standby_c)'
```

For a directly administered server, reload the configuration after the edit:

```sql
SELECT pg_reload_conf();
SHOW synchronous_standby_names;
SELECT application_name, state, sync_state, flush_lsn
FROM pg_stat_replication;
```

These observations help verify the live configuration; they do not prove future
promotion safety. With `ANY 2`, a successfully acknowledged claim is durable on both B
and C. If either required standby is unavailable, the claim commit waits (or the request
fails/times out); it does not silently fall back to local-only durability. After
promoting B, the HA deployment must redirect C to B and configure B's required standby
appropriately, for example `ANY 1 (standby_c)`. Keeping the old two-standby requirement
would block new commits until two eligible standbys were available.

#### Example C — Require one of two standbys before acknowledging a claim

```conf
# Alternative to Example B, configured on primary A:
synchronous_standby_names = 'ANY 1 (standby_b, standby_c)'
```

Either standby may acknowledge each commit, so claims can continue when one standby is
unavailable. If neither can acknowledge, the claim commit waits. After primary failure,
however, the failover system must identify a candidate containing **all acknowledged
claims**; it must not promote an arbitrary lagging replica. Choosing and testing that
promotion policy belongs to the database deployment.

#### Example D — Standalone PostgreSQL without failover

```conf
# Standalone server's postgresql.conf: durable local commits, no standby wait.
fsync = on
full_page_writes = on
synchronous_standby_names = ''
```

The Council service still sets `synchronous_commit = on` for each approval claim.
PostgreSQL waits for its local WAL flush, without a replica acknowledgment. Claims can
survive a primary restart using the same durable data. This example does not provide
protection against loss of that storage or promotion of another server lacking the
claims.

For every deployment, preserve consumed claims. Restoring older state, deleting claims,
or losing all copies can invalidate replay protection. Do not prune claims when a Writ
expires. A failover-capable deployment must preserve acknowledged claims through
synchronous replication and safe promotion without silently switching to asynchronous
commits.

See PostgreSQL's authoritative references for
[`synchronous_commit`](https://www.postgresql.org/docs/18/runtime-config-wal.html#GUC-SYNCHRONOUS-COMMIT),
[`synchronous_standby_names`](https://www.postgresql.org/docs/18/runtime-config-replication.html#GUC-SYNCHRONOUS-STANDBY-NAMES),
[synchronous
replication](https://www.postgresql.org/docs/18/warm-standby.html#SYNCHRONOUS-REPLICATION),
and [failover
responsibilities](https://www.postgresql.org/docs/18/warm-standby-failover.html).

Consumption is conservative. If signing, audit or delivery fails after a claim, the
Council service does not automatically release it or issue a second grant. Reconcile the
uncertain outcome and obtain a fresh approval when necessary. No automatic retry is
added.

To investigate, look up the response's `decision_id` as the host-approved review's
`intent_id`. The review records the approval ID, while the linked
`writ_issuance_recorded` entries show the allocated Writ ID, signing result, and
whether the Writ and its intent link were acknowledged. Council withholds the Writ
unless the start and completion entries and both storage writes are acknowledged
while the grant is still valid. A start without a result leaves the outcome
unknown. See [Writ issuance audit](writ-issuance-audit.md) for a query and examples.

### Recover the audit reference after a lost response

Suppose the first request consumed the approval and stored a signed Writ, but
the caller never received the response. An authenticated retry with the same
current approval can return the original decision ID for audit lookup, even
if OPA is unavailable. The Council Service checks the committed claim and
review before starting a new policy inspection.

```json
{
  "status": "error",
  "error_code": "host_approval_already_consumed",
  "decision_id": "intent-123",
  "writ": null,
  "writ_id": ""
}
```

Look up `intent-123` as the prior host-approved authorization's `intent_id` in
the review and Writ-issuance audit records.
The duplicate response does not report whether signing or storage succeeded.
Check the audit events for that outcome. Council returns the reference only if
the committed review matches the authenticated account, Council, approval and
tool operation. If the original review is unavailable or the scope cannot be
verified, `decision_id` is empty. The original claim remains consumed in either
case, and the retry cannot mint or retrieve a Writ.

Approval IDs are consumed under the attesting account and approval source.
When moving a worker to a different account, retire its outstanding approvals
and obtain new approvals. Rotating the token on the same account preserves its
claim history.

## Why a separate host signature or JWT is not required here

This is **delegated authorization**, not independent certification of a human approval.
The operator explicitly authorizes an authenticated account to vouch for the
application's approval checks. Council authenticates that account, requires the
attestation permission and still applies current policy.

The supported trust boundary requires:

1. The application owns a trustworthy approval record, authenticates the person,
   checks the person's authority and validates the record, validity/expiry and
   exact operation before entering Relay. It repeats relevant checks immediately
   before the tool-execution callback, including if middleware waited or changed
   arguments.
2. The application supplies approval and runtime context through the protected application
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
5. The Relay worker verifies Council's signature and exact grant bindings
   before allowing the application to execute the tool. Council signing records
   its delegated authorization; it does not make the original host assertion
   independently observed evidence.

Within these assumptions, a second token signed by the same already-trusted component
does not establish an additional independent approval authority. It adds key
provisioning, rotation and verification without proving what the person saw or whether
the filesystem facts are accurate. The existing account permission expresses the
delegation, and the Council Writ is the signed execution authority.

This is not a claim that signatures are never useful. A separate trusted approval
service, untrusted intermediaries, independently verifiable approval provenance, or a
requirement to resist misuse of the worker credential would need a stronger proof
mechanism, such as an independent issuer's signature or stronger client authentication.
This feature does not implement that trust model. It does not protect against an
application/account that the operator deliberately trusted making a false assertion.

Runtime reporting remains separate. The Relay worker checks its configured application
source and tools. The Council service independently requires the authenticated account's
`runtime_context:attest` permission and validates the runtime fields; it does not
maintain a source/tool allowlist for that permission. A `source` string is a provenance
label, not an identity credential. See the [runtime-context
contract](tool-runtime-context.md). No new application runtime or approval signing key
is introduced.

## Compatibility and deployment

Apply migration `0011_host_approval_requests.sql` using the existing startup
migration mechanism. It adds the pending approval request records. The
`host_approval_claims` setting enables this storage alongside migration 0009's
existing consumption records.

Start with a fresh deployment or replace every Council Service replica before
enabling host-approved issuance. Upgrade the Relay worker and host application
in the same rollout. If you roll back to an older Council Service, set
`storage.host_approval_claims` to `disabled` before routing worker traffic
to it. A fresh approval store has no earlier claims to reconcile.

**Ask for approval again for cards from before the upgrade.** The worker
and Council Service reject older host approval proofs. For a
Nomos-requested card, submit the original operation for a fresh Nomos review.
If it still requires human approval, present a new card and use its
`decision_id` as `host_approval.approval_request_id`. The Council Service
returns `host_approval_request_invalid` when a referenced decision has no
matching pending request. For an approval required by the host's own policy,
follow the host approval flow again and send `origin: host_policy`.

The worker requires
`approved` **and** a valid signed Writ carrying the matching approval basis; inspection
statuses, an old ordinary Writ or an older service that ignores the new field cannot
dispatch the tool. The normal signature, recipient, Council, operation, runtime, expiry
and replay checks remain in force.

The new signed basis is optional for ordinary structured grants. Without it, the
existing v2 payload shape/bytes remain unchanged; legacy command grants are unchanged.
Older strict verifiers reject new host-approved grants, with no silent fallback.
`policy_only: true` still never issues a Writ. The application remains responsible for
final execution and approval checks.
