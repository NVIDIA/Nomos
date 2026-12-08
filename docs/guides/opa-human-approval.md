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
After that validation, the integration can inspect current policy without
Council voting. With screening disabled, this is an OPA-only check. Enabled
[decision-model screening](decision-model-screening.md#recheck-only-hard-denial-questions-after-human-approval)
rechecks only questions whose effective action is hard denial; it does not
repeat questions whose human-approval requirement was already satisfied:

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
It evaluates OPA and, when configured, the effective-deny screening questions,
then returns before voting-member Council review or writ minting. An enforced
screening denial or error stops replay. The result is an inspection, never
execution authorization:

| Current policy | Inspection `status` | Host-approved replay |
| --- | --- | --- |
| Allows | `policy_allowed` | May continue only with independently validated human approval. |
| Requires a human | `requires_human_approval` | May continue only when that approval is independently validated for the exact operation. |
| Prohibits | `denied` | Must stop, even if a person approved. |
| Disabled, undefined or unhealthy OPA | `error` | Must stop; ordinary fail-open configuration does not waive this check. |

An inspection never returns `approved` and never grants a writ. Reject an
unexpected `approved` response, including one from an older service that
ignored `policy_only`. Do not treat it as a successful policy recheck.
The integrating worker can call its continuation only after both the saved
approval and current policy satisfy the checks above; an inspection result by
itself is insufficient. Other middleware and host execution checks still apply.

### Relay host-approval integration

The host-approval worker integration is separate in [PR #159](https://github.com/NVIDIA/Nomos/pull/159).
It receives a host assertion through Relay's `execution_context.data.host_approval`
and checks the configured trusted source, exact operation and replay protection.
Relay transports application-owned data; it does not independently authenticate
the approving person. The host remains responsible for verifying its approval
record and revalidating the final operation before the effect occurs.

The raw host-approval assertion is not forwarded to OPA by
`opa.forward_tool_arguments`. That setting controls structured review inputs,
including admitted runtime facts when available. The worker uses the assertion
to select the policy-only replay path. No additional signed human approval or
Council writ is issued on that path.

## Audit and rollout

Policy inspections are recorded in the existing consolidated review ledger,
including installations using the legacy review-audit mode. The opt-in
`local-bash` profile also records pre-review denials and human-approval
requirements in both audit modes. Ordinary requests use `request_type: authorize`;
inspections use `request_type: policy_only`. These records contain the
privacy-minimized operation, policy outcome and reason, not fabricated Council
votes or execution authorization. Model-free policy inspections do not count
as model latency for overload protection. Inspections that run denial-screening
questions remain model work and retain model-overload admission checks.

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
