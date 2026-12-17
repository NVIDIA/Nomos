<!--
SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
-->

# Runtime context from a trusted application

The worker can carry an application's runtime-location facts to Nomos for one
guarded local tool call. This lets Council compare a logical target such as
`/workspace/project/reports` with an actual execution root such as
`/srv/workspaces/project`, without asking the model to guess the host's paths.
Supplying these facts does not authorize execution or assert human approval.
After Council approves, the v2 writ signs the admitted facts as an execution
condition alongside the exact operation.

## Before and after

Without runtime context, Council might see a declared target under
`/workspace/project` and a tool operating in `/srv/workspaces/project`. It has
no reason to assume those roots correspond.

With context admitted by both the worker and Council, the review includes:

```yaml
source: example.application
runtime:
  working_directory: /srv/workspaces/project
  workspace_mappings:
    - logical_root: /workspace/project
      execution_root: /srv/workspaces/project
```

The application owns and validates this mapping. The model's review fields and
the exact executable arguments are left unchanged. Runtime facts come from
host/backend state, not from a guess based on a tool argument's name.

## Enable both trust gates

### Worker configuration

The worker rejects supplied runtime context unless its operator enables the
exact source and tools in Relay's `plugins.toml`, inside the existing Nomos
plugin entry:

```toml
[plugins.dynamic.config.runtime_context]
source = "example.application"
tools = ["files.run"]
```

Merge this into the existing entry; do not duplicate TOML table headers. Each
listed tool must already be guarded and use `executor = "local"`. Omit the
`runtime_context` table to keep the feature disabled. This is distinct from
the [host human-approval configuration](host-human-approval.md).

### Council account permission

Keep authentication required in `council.yaml`:

```yaml
require_auth: true
```

Grant `runtime_context:attest` to the account the worker uses to authenticate
to Council. For a new account, grant it explicitly alongside `tool:write`:

```sh
umask 077
(
  set -C
  python scripts/agent_accounts.py create example-agent \
    --council example-council \
    --permission tool:write \
    --permission runtime_context:attest \
    --json > example-agent.account.json
)
```

Run this from the Nomos repository root with the Council account store configured.
The output file contains the account token. Existing accounts can update their
grants through `set-permissions`, which replaces their entire permission set.
See the [Council runtime context guide](../../../docs/guides/tool-runtime-context.md#grant-runtime-reporting-through-the-account-cli)
for the existing-account command and migration instructions.

Council checks the grant on the authenticated account for any structured tool
that account is otherwise allowed to request. The source and exact-tool
allowlist belongs in the worker's TOML. Remove any earlier Council-side
`runtime_context.trusted_hosts` block, which current Council configuration
rejects. Council still checks account permissions, membership and policy.
Relay carries the source label as application data. Grant this permission
only to accounts used by applications trusted to report their runtime facts.

## Host-to-worker payload

Pass runtime facts through Relay's separate application execution context,
never through tool arguments, prompt text or telemetry metadata. In the Node
typed API this is the final options object's `executionContext`; Python callers
use the `execution_context` keyword. The worker receives `ctx.execution_context`.

```json
{
  "data": {
    "runtime_context": {
      "version": 1,
      "source": "example.application",
      "tool_name": "files.run",
      "tool_call_id": "call-example",
      "arguments": {
        "script": "mkdir reports",
        "directory": "/srv/workspaces/project"
      },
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

`arguments` must be a snapshot of the **full actual business arguments** passed
to the worker, excluding only the added `nomos` review object. Include any
host-injected execution fields that are present in that payload; this example's
tool happens to have only `script` and `directory`. It is not enough to copy
only the path or command that seems relevant. The host must use the same
tool-call ID passed to Relay for this invocation.

The worker checks source and exact tool, validates the version and runtime
shape, and compares the tool-call ID and complete arguments. Argument equality
uses Nomos canonical argument bytes, including integer-versus-float spelling;
it does not coerce values or accept a host-provided digest instead of the
snapshot. Changing facts for an already-used call ID also changes the worker's
request binding, so a previous outcome cannot be reused as if nothing changed.
Malformed, mismatched or untrusted supplied context blocks the call; it is not
silently dropped to continue without it.

The complete execution context must fit Relay's 16 KiB JSON and 64-container-level
limits. The duplicate arguments, runtime context, any separate `host_approval`
and other application data share that budget. Reject an oversized payload;
never truncate the snapshot or omit context as a fallback. Runtime paths are
absolute, bounded and free of control characters or dot segments. At most 16
workspace mappings are accepted, with no duplicate or overlapping logical roots.

## Worker-to-Council payload

After validating the per-call binding, the worker forwards only this context
inside the structured authorization request's `tool_call.runtime_context`:

```json
{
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
```

The duplicate `arguments`, `tool_name` and `tool_call_id` binding fields do not
become fields in the core context. The normal structured request still carries
its actual tool name and arguments. The core verifies the authenticated
account's `runtime_context:attest` permission before admitting facts to Council
and the optional decision-model stage. If the permission is missing, the
request returns `untrusted_runtime_context`. OPA receives the expanded context
only with `opa.forward_tool_arguments: true` and verified HTTPS.

## The approved writ binds the reviewed runtime

**Core dependency:** the [signed-runtime core contract](../../../docs/guides/tool-runtime-context.md)
supplies the optional `runtime_context` field in the existing v2 tool-call writ
payload. Deploy the matching core and worker before enabling
runtime context. The existing Council Ed25519 signature covers the original
payload bytes, including these facts; no additional JWT or signing key is used.

For example, selected fields from the **decoded signed payload** are:

```json
{
  "writ_version": 2,
  "operation": {
    "kind": "tool_call",
    "tool_name": "files.run",
    "arguments_sha256": "<digest of the exact business arguments>"
  },
  "runtime_context": {
    "version": 1,
    "source": "example.application",
    "runtime": {
      "working_directory": "/srv/workspaces/project",
      "workspace_mappings": [
        {"logical_root": "/workspace/project", "execution_root": "/srv/workspaces/project"}
      ]
    }
  }
}
```

This is an abbreviated illustration, not a complete executable writ. The worker
first verifies the signature over the unchanged wire bytes, then validates the
payload and compares its runtime condition with the snapshot admitted for this
call. A missing, changed or unexpected runtime condition stops the call before
claiming the writ or invoking the application's continuation. Changing only the
runtime location cannot reuse an approval for identical business arguments.
Optional empty mappings and an absent working directory are normalized
consistently for comparison; supplied paths are never rewritten or resolved.

Runtime-free requests keep the earlier v2 payload shape: the optional field is
omitted, not emitted as `null`. Updated workers accept those writs when no
runtime context is expected. Older strict verifiers reject runtime-bearing
payloads rather than silently ignore their execution condition. A runtime-aware
worker rejects a response from an older core that omits the expected condition;
it never falls back to running without it.

The signature establishes what Council approved. The trusted application must
still verify the reported runtime and folder grants immediately before execution.
For a host-approved replay, the worker sends the approval assertion and runtime
facts to Council. Council rechecks policy and issues a signed Writ that binds the
runtime context when supplied. The worker verifies that binding before it
continues. The separate `policy_only` inspection does not grant execution.

## Boundaries and privacy

Runtime context follows normal authorization. It does not skip OPA or Council,
invoke the continuation, replace signed argument checks, or make an unresolved
denial into human approval. A separate valid `host_approval` assertion can coexist
with it, but that assertion must pass its own independent checks.

The host remains responsible for validating its folder/resource grant,
resolving paths safely, and rechecking relevant state immediately before an
effect. Neither the worker nor Council verifies the remote filesystem merely by
accepting a path. A working directory is an initial location, not a confinement
mechanism, proof of file existence, execution evidence or a completed approval.

The core holds admitted facts outside serialized `Intent` data and the
argument-digest operation. On approval, the facts become part of the signed v2
writ payload and may be persisted with the writ. Reviewers can also quote
physical paths in reasons or guidance, and those outputs may be persisted. Do not claim that this feature guarantees path secrecy, or put
credentials in runtime facts. Apply the deployment's data-handling requirements
to the configured review services and their outputs.

This requires Relay 1.0 execution context and the updated worker and core
implementations. See [Relay 1.0 testing](relay-1-source-testing.md).

## Verify core/worker Writ compatibility

The optional interoperability test uses the selected core's actual Writ factory,
wire serializer and Ed25519 signatures with this worker's verifier. It covers
working-directory-only, mappings-only and combined runtime facts, including
mismatched, missing, unexpected and tampered conditions. No tool effect, OPA,
Relay host or network request runs:

```sh
NOMOS_TEST_NOMOS_SOURCE=/path/to/matching/Nomos \
  python -m pytest -q tests/test_core_runtime_writ.py
```

Run from this integration in a test environment containing the matching worker
SDK and selected core's Python dependencies. The integration does not add the
core project as a runtime dependency. Without the environment variable, this
tier is explicitly skipped; the ordinary worker tests use isolated test issuers.
