<!--
SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
-->

# Runtime context: review facts and signed execution conditions

An application may show the model a logical workspace while executing a tool
against a different filesystem root. Nomos can accept an explicit, operator-trusted
mapping so reviewers can compare the model's declared target with the actual
operation. When a structured Writ is issued, it also binds the admitted runtime
context as an execution condition. The feature is disabled by default.

## Why a mapping matters

Suppose the model requests a new directory under `/workspace/project`, and the
host resolves that workspace to `/srv/workspaces/project` before review:

```yaml
target_resource: /workspace/project/reports
tool_call:
  tool_name: files.run
  arguments:
    script: mkdir reports
    directory: /srv/workspaces/project
```

Without a mapping, a reviewer sees different target and execution paths. It
should not assume that two similar-looking directories are the same resource.
With admitted runtime context, it can see that the application reports the
logical and execution roots as corresponding:

```yaml
tool_call:
  runtime_context:
    version: 1
    source: example.application
    runtime:
      working_directory: /srv/workspaces/project
      workspace_mappings:
        - logical_root: /workspace/project
          execution_root: /srv/workspaces/project
```

This explains the location without rewriting the model's `target_resource` or
changing the actual tool arguments. It does not require a tool argument named
`cwd`: the application reports the initial working directory explicitly.

## Trust is configured at the Council

Add an issuer to the Council's `council.yaml` only after establishing that the
application validates its runtime facts:

```yaml
require_auth: true
runtime_context:
  trusted_hosts:
    - agent_id: example-agent
      source: example.application
      tools: [files.run]
```

The default trust list is empty; the shipped configuration shows the optional
section as a commented example. Supplying a
`source` string does not establish trust. The service requires all three matches:

| Gate | What must match |
| --- | --- |
| Authenticated account | The request's authenticated agent is `example-agent`; an agent name in the body is not sufficient. |
| Source | The context's `source` is exactly `example.application`. |
| Tool | The structured operation's tool name is exactly `files.run`; wildcards are not accepted. |

The ordinary authentication, Council membership, tool permissions and policy
checks still apply. A supplied but untrusted runtime context is rejected with
`status: error` and `error_code: untrusted_runtime_context`; it is not silently
discarded so review can proceed with fewer facts. Requests without runtime
context retain their existing behavior.

## Core request shape

Runtime context belongs to a structured v2 `tool_call` request. This example
shows the full location-bearing portion of an authorization request; supply the
normal authentication and intent fields as well:

```json
{
  "api_version": "v2",
  "agent_id": "example-agent",
  "council_id": "example-council",
  "target_resource": "/workspace/project/reports",
  "tool_call": {
    "schema_version": 1,
    "tool_name": "files.run",
    "subject": "example-user",
    "arguments": {
      "script": "mkdir reports",
      "directory": "/srv/workspaces/project"
    },
    "runtime_context": {
      "version": 1,
      "source": "example.application",
      "runtime": {
        "working_directory": "/srv/workspaces/project",
        "workspace_mappings": [
          {
            "logical_root": "/workspace/project",
            "execution_root": "/srv/workspaces/project"
          }
        ]
      }
    }
  }
}
```

The core receives only `{version, source, runtime}` as runtime context. The
`version` field is required and must be the integer `1`; omission, strings,
booleans and other versions are rejected. When
using the Relay worker, the host's transport assertion additionally contains the
exact tool name, tool-call ID and full business-argument snapshot. The worker
checks those bindings before stripping them from the forwarded context. They
are not additional fields accepted by the core's context model.

The schema requires an initial working directory, workspace mappings, or both.
Paths must be absolute, contain no control characters or dot segments, and fit
the field bounds. There may be at most 16 mappings; duplicate or overlapping
logical roots are rejected. The core validates remote path spelling without
inspecting its own filesystem. The context has a 16 KiB JSON byte limit.

## What reviewers and policy receive

Accepted facts are held separately from model-authored intent text. Council
members see an **Operator-Trusted Host Runtime Resolution** section that explains
their provenance and limits. OPA receives the facts at `input.intent.runtime_context`;
the reported working directory also supplies `input.intent.working_directory`.
These expanded OPA inputs require `opa.forward_tool_arguments: true` and verified
HTTPS; with forwarding off, OPA retains its existing metadata-only projection.
If the decision-model stage is enabled, it receives the admitted runtime context
and working directory too, within its normal redaction and request-size checks.

The signed operation still binds the exact actual tool arguments through their
existing digest. Runtime context does not replace those arguments, change their
digest, or become an execution permission. Policy and Council still decide
whether the proposed operation may run.

These are host assertions, not certified executor evidence. They do not prove
that a file exists, that execution occurred, that a person approved anything,
or that a command is confined to its initial working directory. They do not
override a denial or mandatory human approval.

## Bind the reviewed runtime to the execution grant

Reviewing a reported directory is insufficient if a Writ can later authorize
execution elsewhere. The structured v2 Writ now includes an optional
`runtime_context` inside its signed payload. The existing Council Ed25519
signature covers that field together with the exact operation, recipient,
Council, expiry and nonce. No host JWT or separate signature format is added.

**Before — operation binding only (selected decoded payload fields):**

```json
{
  "writ_version": 2,
  "operation": {
    "tool_name": "files.run",
    "arguments_sha256": "<existing argument digest>"
  }
}
```

**After — the same operation plus signed runtime conditions (selected fields):**

```json
{
  "writ_version": 2,
  "operation": {
    "tool_name": "files.run",
    "arguments_sha256": "<same argument digest>"
  },
  "runtime_context": {
    "version": 1,
    "source": "example.application",
    "runtime": {
      "working_directory": "/srv/workspaces/project",
      "workspace_mappings": [
        {
          "logical_root": "/workspace/project",
          "execution_root": "/srv/workspaces/project"
        }
      ]
    }
  }
}
```

The outer envelope still carries `payload_base64` and the Council's `signature`.
Base64 is encoding, not encryption. These abbreviated examples illustrate the
new binding; all other required authorization fields remain present on the wire.
The factory uses a fresh validated copy of the admitted context, never a
`runtime_context` value hidden inside model-authored tool arguments.

### Verification before continuation

An updated local worker must:

1. Verify the Council signature over the original payload bytes.
2. Check the existing exact tool-argument, recipient, Council, expiry and nonce bindings.
3. Require the signed runtime context to match the fresh host-admitted context
   for the held call, including its source, directory and workspace mappings.
4. Reject a missing binding when runtime-bound approval was requested, a changed
   binding, or an unexpected binding for a call without runtime context.
5. Only then claim the Writ and call the continuation.

For example, a Writ approved for `/srv/workspaces/project` cannot authorize a
held call resolved to `/srv/workspaces/other-project`. Omitting optional runtime
fields uses the same defined defaults in the core and worker; it does not waive
the comparison.

The host execution boundary must still enforce the directory and mappings it
actually uses immediately before the effect. The worker compares the signed
conditions with host-admitted facts; it does not independently observe a remote
filesystem or prove command confinement. Signing an assertion establishes the
Council-approved conditions, not independent certification of the host's report.

### Optional context and compatibility

| Call | Writ behavior |
| --- | --- |
| Structured call without admitted runtime context | Omit the field entirely, retaining the previous v2 payload bytes. |
| Structured call with admitted runtime context | Include the full context in the signed v2 payload; require an updated verifier. |
| Runtime-bound request receives an older Writ without the binding | Updated worker refuses before continuation. |
| Older strict v2 verifier receives a runtime-bearing Writ | Rejects the unknown field instead of ignoring its conditions. |
| Legacy command-v1 call | Existing command/cwd signing is unchanged. |

Upgrade the Council and local worker together before enabling runtime-bearing
calls. Do not strip the context or retry with a weaker Writ to accommodate an
older component. Worker transport and dispatch enforcement are implemented in
[the separate Relay worker integration, PR #159](https://github.com/NVIDIA/Nomos/pull/159).

This change applies when a Writ is minted. It does not make an inspection status
an execution grant or add a Writ to the separate host-approved policy-inspection
flow. Signed authority for human-approved replay remains a separate contract.

## Privacy and integration limits

Runtime facts remain outside ordinary serialized `Intent` data and the tool's
`operation`/argument digest. They are now deliberately included in a signed
structured Writ when supplied and admitted. Any component storing, transmitting
or logging that Writ can therefore receive the full paths and mappings.
Reviewers may also quote them in durable reasons or guidance. Protect Writs and
review records according to the deployment's data-handling requirements.

Relay transport and worker support are separate integration requirements. Its
complete per-call `execution_context.data` envelope, including the duplicate
argument snapshot and any human-approval assertion, must fit the combined 16 KiB
transport budget. Do not truncate or silently drop context to make it fit. This
core API addition does not by itself configure or activate a Relay worker.
