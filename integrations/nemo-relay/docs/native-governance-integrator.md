<!-- SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Native CLI governance

Native mode is an experimental Linux integration for Codex CLI 0.166.0 and Claude Code 2.1.318.
A dedicated Relay worker captures provider calls. Native pre-hooks request authorization and claim
an approved call once. Post-hooks report what the CLI observed. One long-lived broker owns the
Council connection, signing key, in-memory evidence and claim state. Relay starts the worker
from the usual plugin bundle. The operator supplies a supervisor and starts the broker separately.

**For deployments that require mandatory enforcement or a complete audit trail, leave the native
Codex harness disabled.** Both native harness sections default to `mode = "disabled"`. An explicit
`mode = "cooperative"` accepts the hook limitations of the selected CLI. Nomos pins its profile and
verifies its executable version at launch.

Codex owns dispatch and can continue after a hook crashes or times out. The hook also cannot control
a later change to stdin. An approved call can finish without delivering its result to Nomos. The broker
then blocks further governed work in that session with the outcome still unknown. Disabling the native
profile controls Nomos participation. Codex can still run independently.

Before enabling a cooperative profile, check that unsupported tools, PTYs, background execution and
child paths are excluded from the selected runtime. A signature on a native observation identifies the observer
and the bytes it captured. Independent evidence of execution requires another source.

The [native workflow diagram](../README.md#native-cli-mode-for-claude-code-and-codex) follows one call
from the model response to the signed observation. The [harness evaluation](native-testing.md#container-evaluation-with-relay-0112)
shows what each pinned CLI reported when an approved tool failed.

## Configure the broker and worker

The [native deployment diagram](../README.md#native-cli-deployment) shows the processes and their connections.

Use a short absolute Unix socket path (up to 100 UTF-8 bytes). Its parent must be owned by the
process UID with mode `0700`, and the socket must have mode `0600`. Protected JSON records and
credentials must be regular files owned by that UID with mode `0400` or `0600`. Keep them under
a private directory with no symlinks or group- or other-writable ancestors. A file reference is
a JSON object with one `file` field containing the absolute path.

1. Create three distinct credential files for the `supervisor`, `relay` and `native` roles. Each
   client record has `schema_version: 1`, the broker's `socket_path`, its own `role`, and a
   `credential` file reference. Give the worker only the relay-role credential. Keep the Council
   and proxy tokens and the signing seed in files accessible to the broker.
2. Write a broker JSON config with `schema_version: 1`, `kind: "native-broker"`, a `native_settings`
   record, `council_settings_file`, `socket_path`, `expected_uid`, `role_credentials` and
   `listening_file`. Both fields ending in `_file` take file references. The three keys of
   `role_credentials` each take the corresponding credential file reference. The Council settings use
   the ordinary plugin configuration with native mode disabled. Match agent, Council, subject, trust
   and store limits across both settings records. The broker takes its signing key and authentication
   tokens from protected file references in the Council settings.
3. Set `BROKER_CONFIG` to the absolute config path and run `nomos-native-broker --config "$BROKER_CONFIG"`.
   The broker writes its listening record after opening the socket. The supervisor uses
   `activation.open` and `session.bind` to obtain the activation and session. Use the returned
   records directly. The [Python records](../nemo_relay_nomos/native_contracts.py) define the fields
   of `NativeSettings`, `ActivationSpec`, `NativeToolBinding`, `RelayPolicy` and `LaunchSpec`.
   The [broker client](../nemo_relay_nomos/native_rpc.py) implements the role-scoped RPC.
4. Select a harness in the dedicated worker’s `plugins.toml` entry. For example, a reviewed
   Codex activation offering only the MCP marker tool uses these settings alongside its common
   connection, trust and subject settings:

   ```toml
   [plugins.dynamic.config.harnesses]
   active = "codex"

   [plugins.dynamic.config.harnesses.codex]
   mode = "cooperative"
   supported_tools = ["mcp__markers__marker"]
   ```

   For Claude Code, select `claude` and use `[plugins.dynamic.config.harnesses.claude]` with that
   activation’s reviewed tool names. Configure the broker and supervisor to create the socket,
   role credential and activation manifest at the [section’s default paths](../nemo_relay_nomos/harnesses.example.toml)
   or override those paths in the section. Protected file references are required for the credential
   and manifest. With no explicit guard the worker guards every reviewed tool. If the activation
   includes control tools, configure the shared guard to match only the guarded subset. Codex also
   supports [exact offered-tool exclusions](native-governance.md).

The [worker activation record](../nemo_relay_nomos/worker.py) has `schema_version: 1` and
`kind: "native-relay-activation"`. Supply the broker's `activation` and `session`, the
supervisor's `route_id` and effective `config_sha256`, the complete `tool_bindings` and
`relay_policy`, and `binding_mode: "h1-token-v1"`. Supply distinct file references for
`broker_client_file`, `binding_evidence_file`, `registration_file` and `readiness_file`.
The client file must specify the same socket and credential file as the worker settings. The
binding-evidence record identifies the reviewed SDK, gateway and configuration plus the complete,
stream and adverse canary evidence and security acceptance. The worker writes the registration
record only after the SDK registrations return.

## Prepare and launch a test session

Set `NATIVE_MANIFEST` to the absolute path of `native-manifest.json` in the session's private
scratch directory. Its `kind` is `native-launch` and its `schema_version` is 1. Supply the
`launch_spec` and file references to `broker-native-client.json` and `native-readiness.json`
in that directory as `broker_client_file` and `readiness_file`. The two frontend commands take
the same manifest throughout a session. For example:

```sh
nomos-native-codex configuration --manifest "$NATIVE_MANIFEST"
```

Use `nomos-native-claude` for Claude Code. `configuration` prepares the local files. Before
writing readiness, the operator must:

- Verify the actual executable, SDK and configuration, and compare the supervisor's route with
  the activation setup, session, worker registration and readiness record. The frontend checks
  its activation, epoch and config digest. A separate operator check must reject a swapped route.
- Exercise complete, streaming and adverse responses through the managed gateway and worker. Verify
  real broker capture receipts before release, response privacy, cleanup and recovery. Native OpenAI
  Responses streaming requires the [patched Relay 0.11.2 binary](native-relay-compatibility.md).
  Closing an iterator alone does not demonstrate cancellation of the upstream transport.
- Obtain independent security acceptance, verify that the Council accepts the observer key and
  certificates, and verify path confinement for the selected native CLI. Codex launches in its
  scratch directory. Every supported Codex binding must name that same working directory.

Only the trusted operator writes the `native-readiness` record. Include the activation ID, epoch,
route, configuration and registration digests, binding evidence, gateway canary and isolation trace
digests, check and expiry times, and `ready: true`. Record actual observations for those checks.
After readiness, run `nomos-native-codex launch --manifest "$NATIVE_MANIFEST"` or its Claude
equivalent. The generated hooks invoke `pre` and `post`. Claude also uses `failure`. Codex
reports supported failure observations through `PostToolUse`.

Codex accepts up to 2 MiB (2,097,152 bytes) of UTF-8 JSON on its post-hook input. The tool
result can contain up to 10,000 JSON values, with a maximum nesting depth of 32 (the root is
depth 0) and up to 1,024 entries in each object or array. For a valid MCP result within these
limits, the hook classifies the full result before trimming captured bytes to the observation
and RPC frame limits. MCP resource links require MCP SDK 1.10.0 or later.

If only the tool result exceeds a structural limit, a hook that can identify the claimed call
reports an unknown outcome with an empty capture. The claim stays blocked for reconciliation.
A missing hook, invalid JSON, an invalid identity, expired readiness or an event over 2 MiB
can leave the broker without an observation.

The terminal observation and its receipt must arrive before readiness expires, within 60 seconds of
the check. A missing post-hook leaves the claim uncertain. A new session after uncertainty requires
a fresh activation and readiness checks. Leave the worker's startup marker in place. A graceful
worker shutdown cancels open requests, and the supervisor closes the activation. Broker shutdown
discards its in-memory state.

A broker retains consumed RPC IDs for its lifetime. Authenticated requests share that budget
across activations, including requests that later fail payload or activation validation.
When ordinary storage reaches its limit, the broker refuses new admissions. Live activations
and requests reserve space for closing and cancellation. A claimed call also reserves space
for its post-hook lookup and first observation, including the evidence record. Further lookups
or reports with fresh RPC IDs need ordinary capacity. If the reserved lookup succeeds and
its reply is lost, the hook can no longer recover that claim at saturation. A correctly
bound terminal observation can settle its own uncertain claim. A quarantined session remains
blocked. Before replacing a broker, reconcile any outstanding claims with the application that
owns tool execution.

The first stored observation spends the call's reserved storage even when the session remains
blocked. The journal retains the capture's SHA-256, byte length and hook metadata. When a signed
result exceeds the output, result or citation limit, its receipt has no evidence ID. A verified
terminal outcome can still release its session. An interrupted or unknown outcome keeps it blocked.

A successful post-hook writes `{}` to stdout. Autonomous first use of a native evidence ID requires an independent,
permitted way to expose it to the model. The broker limits retained state and returned outputs.
Council SDK response materialization happens before the broker can apply its size bound.
