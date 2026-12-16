<!--
SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
-->

# OPA human approval and policy inspection

An application can retain its existing human-approval interface while Nomos
checks whether policy permits the action. OPA can explicitly distinguish an
action that requires a person from one that is prohibited. A hard denial always
wins; a human approval cannot override it.

This guide covers the additional human-approval outcome and the policy-only
inspection API. See [structured tool policy](structured-tool-policy.md) for
argument forwarding, HTTPS configuration, shell analysis and hard-denial rules.

## Before and after: deletion needs a human

An allow/deny policy can block an operation or send it onward to normal Council
review. Neither result expresses that the host must obtain a person's approval.
This feature adds an explicit third policy outcome. For example, a non-recursive
deletion under the opt-in `local-bash` profile is represented as follows:

**Before — an ordinary allow continues model review:**

```json
{
  "nomos_result_version": 1,
  "allow": true,
  "decision": "allow",
  "reasons": []
}
```

**After — the deletion rule requests human approval:**

```json
{
  "nomos_result_version": 1,
  "allow": false,
  "decision": "requires_human_approval",
  "reasons": ["Deletion requires human approval."]
}
```

These are selected fields from OPA responses, not public authorization results.
For an ordinary `council_authorize` request, the second response produces:

```json
{
  "status": "requires_human_approval",
  "writ": null,
  "policy": {
    "source": "opa",
    "policy_id": "local-bash",
    "reason": "Human approval required by OPA policy: Deletion requires human approval."
  },
  "guidance": [
    "This operation requires human approval. Do not execute before approval."
  ],
  "error": "Human approval required by OPA policy: Deletion requires human approval."
}
```

The application can display its existing approval UI using the policy reason.
`policy_id` names the configured policy, not an individual Rego rule. This
metadata explains the result; only the top-level `status` controls routing.

## Rule precedence and scope

The bundled [`local-bash` rules](../../policies/intent_filter.rego) request a
human for identified `rm` and `su` invocations. Existing hard prohibitions take
precedence, including recursive forced deletion and login-shell user switching.

| Proposed command | Normal authorization outcome |
| --- | --- |
| `echo hello` | OPA allows; continue normal model review. |
| `rm note.txt` or `rm "$TARGET"` | `requires_human_approval`; no execution writ. |
| `su another-user` | `requires_human_approval`; no execution writ. |
| `rm -rf "$TARGET"` or `sudo id` | `denied`; human approval cannot override it. |
| An unsupported or dynamic expression with no matching explicit rule | Continue normal model review, rather than automatically requiring a human. |

A failed or undefined policy evaluation is not a human-approval requirement.
Only an explicit `decision: requires_human_approval` in a response declaring
`nomos_result_version: 1` can request one. The bundled policy includes that
version marker. Unversioned boolean policies retain their original verdict,
including when they have an application-specific `decision` field, but cannot
express the new outcome. In the versioned format, optional `allow`/`allowed`
booleans must agree with the decision (`false` for a human requirement).
Invalid or contradictory versioned responses are evaluation errors.

There is no `git push`-specific rule in this profile. Parsing does not resolve
script contents, executable identity or arbitrary effects; host confinement and
runtime controls remain required. The policy does not promise complete coverage
of every deployment's ask/deny list.

## Recheck current policy after the person approves

A human may approve after the original model turn has ended. The application
must authenticate the person and validate its saved approval, expiry and exact
final operation. Nomos's inspection API does not do that work for the host.
After that validation, the integration can inspect current policy with
`policy_only`.

```python
# An application-owned client wrapper around the council_authorize MCP tool.
result = await council.authorize(
    api_version="v2",
    council_id="operations",
    agent_id="example-application",
    auth_token=agent_token,
    tool_call=exact_tool_call,
    policy_only=True,
)
```

`policy_only` defaults to `False` and requires a boolean. With `True`, Nomos
still validates the request, authenticates the caller and checks permissions.
A valid Council account token is required even when `require_auth: false`
allows ordinary development requests without authentication. Inspections are
recorded under the account identified by that token, not a caller-supplied identity.
It evaluates OPA and, when screening is configured, selects only questions
whose effective action is `deny`. An enforced screening denial or error stops
the request.
Inspection returns before Council voting or Writ issuance. Each status
describes the current policy check. See
[denial-only screening on replay](decision-model-screening.md#recheck-only-hard-denial-questions-after-human-approval).

| Current policy | Inspection `status` | What the application learns |
| --- | --- | --- |
| Allows | `policy_allowed` | The inspection passed. Dispatch still needs separate authorization for the exact operation. |
| Requires a human | `requires_human_approval` | Policy requires human approval for the exact operation. The application must verify that the saved approval satisfies this requirement. |
| Prohibits | `denied` | Policy blocks replay even after human approval. |
| Input exceeds local path validation limits | `denied` | `opa_evaluation.state` is `local_validation_rejected`. Follow the guidance and submit a smaller request. |
| Disabled, undefined or unhealthy OPA | `error` | Current policy could not be confirmed. Stop replay even if ordinary authorization is configured to fail open. |

Standalone inspection provides a policy result and issues no Writ. Reject an
unexpected `approved` response, including one from an older service that
ignored `policy_only`.

### Replay with a signed Council Writ

1. The application authenticates the person and verifies the saved approval for
   the exact operation. The Relay worker validates the host's assertion and
   submits it in a separate `council_authorize` request with `host_approval`.
2. Council rechecks policy as an execution authorization request
   (`request.type: authorize`). If the authorization checks pass, Council
   issues a signed Writ scoped to the exact operation.
   [Writ issuance in PR #196](https://github.com/NVIDIA/Nomos/pull/196)
3. The Relay worker verifies the Writ, including its signature, operation and
   signed authorization basis, before dispatch. The Writ supplies the signed
   execution grant. [Worker verification in PR #197](https://github.com/NVIDIA/Nomos/pull/197)

For example, if a person approves deleting `note.txt`, a favorable inspection
only reports current policy. In the signed flow, the worker still needs a
valid Writ for that exact deletion before dispatch.

### Transitional host-owned replay

In the transitional worker path, the application authorizes replay through
its own approval and execution controls. The worker receives the application's
approval assertion through Relay's `execution_context.data.host_approval`,
checks the configured trusted source, exact operation and replay protection,
and uses standalone policy inspection as an additional check. The application
verifies the saved approval and revalidates the final operation before
execution. Council returns a policy result on this path.
[Transitional worker integration in PR #159](https://github.com/NVIDIA/Nomos/pull/159)

Both replay paths remain subject to the application's execution checks and
any later middleware.

`opa.forward_tool_arguments` forwards structured review inputs, including
admitted runtime facts when available. The raw host-approval assertion stays
outside OPA input.

## Audit and rollout

Policy inspections are recorded in the existing consolidated review ledger,
including installations using the legacy review-audit mode. The opt-in
`local-bash` profile also records pre-review denials and human-approval
requirements in both audit modes. Ordinary requests use `request_type: authorize`;
inspections use `request_type: policy_only`. These records contain the
privacy-minimized operation, policy outcome and reason, not fabricated Council
votes or execution authorization. Policy inspections are excluded from the
ordinary Council latency average. An inspection that needs a denial-screening
answer checks current model queue pressure after OPA permits further review.

Update consumers to recognize `requires_human_approval` before enabling this
flow. Ordinary authorization clients must execute only explicit `approved`
responses with valid writs. Never translate an old `denied` response or a former
`policy_decision` field into a human override. Update the OPA document and parser
together; obsolete discriminators are rejected while legacy boolean policies
remain supported. The separate proposal/workflow API retains its existing
workflow states and does not implement this host-approval protocol.

## Validation

Run the Python contracts and actual Rego policy together:

```sh
NOMOS_TEST_OPA_BINARY=/path/to/opa python -m pytest \
  tests/test_opa_tool_policy.py tests/test_opa_human_approval.py \
  tests/test_opa_workspace_context.py
opa test policies/intent_filter.rego policies/intent_filter_test.rego
```

Without `NOMOS_TEST_OPA_BINARY`, Python cases requiring the Rego engine are
explicitly skipped. The bundled policy and its Kubernetes chart copy must remain
identical. Worker-specific host-approval tests live with that integration.
