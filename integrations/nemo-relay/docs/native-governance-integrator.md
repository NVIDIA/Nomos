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

Before enabling a cooperative profile, check that unsupported tools, PTYs, background shell execution and
unsupported child paths are excluded from the selected runtime. A signature on a native observation identifies the observer
and the bytes it captured. Independent evidence of execution requires another source.

The [native workflow diagram](../README.md#native-cli-mode-for-claude-code-and-codex) follows one call
from the model response to the signed observation. The [harness evaluation](native-testing.md#container-evaluation-with-relay-0112)
shows what each pinned CLI reported when an approved tool failed.

## Configure the broker and worker

The [native deployment diagram](../README.md#native-cli-deployment) shows the processes and their connections.

Configure the broker with an agent account authorized for the target Council. Nomos checks
`tool:write` for structured tool calls, including a read performed through a native tool.
For certified evidence, register the broker's Ed25519 **public** key in that deployment's trusted
executor registry. Set `OBSERVER_EXECUTOR_ID` to `nomos-relay-plugin:` followed by the first 16
hex digits of the SHA-256 of the raw 32-byte public key. From the Nomos checkout, using the
deployment's account-store settings, run:

```sh
python scripts/agent_accounts.py trusted-executor register "$OBSERVER_EXECUTOR_ID" \
  --public-key-file "$OBSERVER_PUBLIC_KEY_FILE"
```

Keep the signing seed on the broker. Registering the public key lets the Council verify a signed
observation when a later request cites it.

Use a short absolute Unix socket path (up to 100 UTF-8 bytes). Its parent must be owned by the
process UID with mode `0700`, and the socket must have mode `0600`. Protected JSON records and
credentials must be regular files owned by that UID with mode `0400` or `0600`. Keep them under
a private directory with no symlinks or group- or other-writable ancestors. A file reference is
a JSON object with one `file` field containing the absolute path.

1. Create three distinct credential files for the `supervisor`, `relay` and `native` roles. Each
   client record has `schema_version: 1`, the broker's `socket_path`, its own `role`, and a
   `credential` file reference. Give the worker only the relay-role credential. Keep the Council
   account token and the signing seed in files accessible to the broker.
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

## Council authorization deadline

The base native profile allows 10 seconds for Council authorization and 15 seconds for the
hook’s broker RPC. The Claude container supervisor selects the Claude profile when it constructs
the broker and the hooks. In this example the broker and its Council client each allow 120 seconds
for authorization, the pre-tool RPC allows 135 seconds, and the Claude hook allows 147 seconds.
These deadlines come from the supervisor. Changing the worker’s `harnesses.claude.limits` or the
connection timeout alone leaves the example’s broker and hook deadlines in place.
If the Council deadline expires before approval, the broker returns `council_unavailable` and
issues no permit. In the pinned Claude trials the pre-hook stopped the invocation. The Council
may still record a decision after the client stops waiting. Use the ledger to check that decision.
If a permit was already claimed and the post-hook goes missing, reconcile the tool's actual
effects before starting a fresh session. [Claude trials with a real Council](native-testing.md#hosted-claude-with-a-real-council)

## Claude Bash persisted output

Claude's `PostToolUse` and `PostToolUseFailure` hooks accept up to 1 MiB of UTF-8 JSON on stdin.
The pre-hook and operator-file limit is 64 KiB. The adapter validates the complete event,
matches the claim and classifies the outcome before retaining a UTF-8 prefix of the result.
The prefix fits both the configured observation limit and the authenticated broker request,
including metadata and base64 encoding. An invalid or oversized event leaves the claim unresolved.

In a signed observation, `claude_capture.cli_preview` identifies Bash output that Claude
persisted and returned as a preview. Separately, `truncated` records whether Nomos shortened
the hook result further. `captured_sha256` covers the exact retained bytes. A truncated JSON
excerpt can end in the middle of a JSON value.

For Claude, signed stdout begins with `nomos.claude_review`. This puts the source and the visible
result within the Council renderer's first 4,000 characters. The broker recomputes the authorized
argument digest including `nomos.cwd` and refuses a mismatch. The view lists tool, source, outcome,
time, finality, completeness, CLI preview and truncation flags. The captured string represents the
hook-visible result. A successful hook alone establishes neither the origin nor freshness of a claim.

If the full source cannot fit, the signed record retains the event and hashes and omits the captured
bytes. A result too large for the readable view is marked omitted. The original capture can remain in
`nomos.native_observation` when the source is visible and the envelope fits. A terminal Claude hook
that cannot certify the envelope reports the missing receipt without echoing output. Never repeat a
mutation just to collect a receipt.

By default the Claude hook observes the inline result. For large Bash output, Claude Code can
provide a preview and save the output in a local file. If evidence policy needs a digest of
that file, the supervisor can add the following optional member to `launch_spec.config.content`
before calculating the effective configuration digest. Set `root` to the private directory
used for this session's saved tool results. Its owner-only directory can be the root itself or
an ancestor. The hook process must own that directory and each intervening directory down to
the file. Those directories must exclude group and other writes. This accommodates the CLI creating
`tool-results` with mode `0755` inside private session storage.

```json
{
  "persisted_artifact": {
    "root": "/run/nomos/claude/session-42/tool-results",
    "max_bytes": 1048576
  }
}
```

With this option enabled, a terminal Bash result that supplies `persistedOutputPath` and
`persistedOutputSize` can carry the byte count and SHA-256 of the saved artifact in its
signed observation. `max_bytes` defaults to 8 MiB and can be lowered. The hook streams an
owned, regular, single-link file beneath the configured directory and checks that its size
matches the reported size and it stayed stable while being read. A missing, inaccessible,
oversized or changed file yields no artifact digest. The signed inline excerpt remains
available under the usual evidence policy. The artifact digest describes the saved file.
It does not establish the completeness of the original command's output.

### Claude Code response validation and recovery

For the experimental observed-inventory profile, Relay retains each original tool definition for binding. It projects a separate model schema for guarded tools, dropping incompatible input examples. Explicit Anthropic custom tools and deferred tools follow the same rule. Unselected definitions retain native inputs. The stock Edit schema requires an explicit boolean `replace_all` on the model side.

The Claude container puts a fresh receipt index after the latest user text or tool results, before
any trailing native system messages. Those messages must stay last. The wrapper preserves native
cache markers. A marker after the index can cover changing data, so only earlier prefixes are stable.
A static system instruction describes this snapshot. The index can include completed
actions from earlier in the same operator turn. It links each ID to the original tool-use ID and
shows outcome, observation time, directory when space permits, and capture limits. It does not repeat
file bodies or tool output. The broker freezes the eligible IDs for each request.

Relay matches the internally augmented schemas and final metadata block before forwarding the request.
The observed Claude provider receives neither a token-copy instruction nor a required `turn` property.
The bound response handler fills in the private token. A supplied conflicting token fails validation.
Other native profiles retain their token requirements.

For both streamed and complete responses, the worker buffers the entire proposal before releasing any
action. On a correctable single call the worker can ask once for oversight details alone. It retains the
original inputs, shows an escaped copy in the wrapper's final metadata block, and lets Claude abstain.
An Edit also requires confirmation of `replace_all`. A mixed batch must match all original calls in order.
The wrapper withholds oversized corrections and repairs that would force a tool instead of permitting
abstention. Each repair shares the original deadline. A successful strict-schema probe allows the
worker to use a closed schema for this model. The repair can change both system text and tool schema.

The worker compares call order, names and business inputs, including native siblings. The only supported default repair is an omitted stock Edit `replace_all` becoming `false`. An explicit `true` must remain `true`. On both attempts Claude may cite only distinct IDs from this request's catalog. At authorization the broker checks the frozen selection against the current session, signature, trust and expiry. No citation is required when the action needs none.

A local refusal before release has no Council decision. Once the broker confirms cancellation and the worker retires the binding, the wrapper can return a text-only status with its stage, reason and request reference. The Messages API renders that wrapper status in the assistant role. It applies only to the identified response. Earlier receipts remain valid under their original policy. A real Council denial arrives through the native hook with decision guidance. An incomplete transport or uncertain cleanup can still interrupt a request. Never retry a claim with uncertain effects until reconciled.

The Claude worker and its transport binding allow 120 seconds for a model response, including a single correction. An integrator can lower this worker deadline with `harnesses.claude.limits.response_seconds`. The supervisor sets the separate [Council authorization deadline](#council-authorization-deadline). The example's provider connection has a 90-second socket timeout, and the client forwarder has a 180-second read timeout. The first applicable deadline governs each request. If an admitted response expires before any provider content, or its buffered result expires at the final binding check, the wrapper discards it. Claude receives a time-limit status only after the wrapper confirms cancellation, transport cleanup and retirement of that exact request. A timeout during a partial stream fails the request; a later request can proceed when cleanup is confirmed. Failed cleanup keeps the activation closed.

Claude Code can expand a relative tool argument before its native hook runs. The broker withholds a mismatched proposal before Council submission. When the only differences match lexical expansion from the hook’s actual working directory, the model receives that directory and can propose the exact native spelling on a fresh call. This applies across the tool inventory and does not authorize either version silently.

Claude Code can change its working directory between tool calls and during a Bash call.
In an observed Claude session, the stock Bash hook can drop an initial `cd <cwd> && ` before
reporting the command. The broker accepts that difference only for a literal, unquoted absolute
path matching the hook directory, a nonempty command and otherwise identical arguments. It
retains the model proposal for audit. The Council, execution claim and signed observation
all use the command Claude actually presented at the hook.

For each authorization the broker sends the Council the final native tool arguments and adds
the absolute directory reported by `PreToolUse` under the reserved `nomos.cwd` field. For
[child calls](#claude-code-subagents) it also binds `nomos.claude_agent_id`.
OPA can still inspect a configured shell command or workspace argument at its original
top-level key. The writ binds the digest of the entire object. The claim must match the same
directory and tool input. A terminal hook joins its pre-hook claim by the session and native
tool-use ID, even when a successful `cd` changes the directory reported by `PostToolUse`.
The signed observation records the starting directory. The next call is reviewed in its own
reported directory. The configured tool directory supplies the launch location.

## Stock Claude tool discovery and native permissions

The [container example](../examples/claude-container/README.md) starts a stock Claude Code 2.1.318 process on Linux with its own permissions and available tools. Its supervisor holds the first Messages request, reads the client’s actual tool offer, binds the session and registers the worker before releasing the request. The observed-inventory protocol is specific to the experimental Claude profile. A launcher that supplies an explicit fixed inventory retains its existing admission rules.

Before the first model request the supervisor opens a private `UserPromptSubmit` receiver. On first
submission it signs a `nomos.observed_user_request` record with the registered Ed25519 observer key.
The record binds the exact hook text, source, native session ID and prompt ID to the target agent and
Council. Identical deliveries reuse the original certificate. Conflicting deliveries cannot replace it.
The signature attests to what the hook submitted. It authenticates neither a human nor their authority.

For each guarded `PreToolUse`, the broker resolves the proposal by tool-use ID and separately looks
up the submission by session and prompt ID. It checks current observer trust, the signature and the
exact signed record before sending it as the first item of `certified_evidence`. Claude cannot omit,
replace or cite this mandatory item. Up to five selected tool results can follow it, subject to the
combined citation byte limit. A new prompt gets a separate record even when its text is identical.
Missing, expired, invalid or untrusted observations block the action before Council submission.

The Council verifies the whole record but renders a 4,000-character stdout preview. The broker also
sends the full current request in `context` from the same verified text. The preceding submission can
appear as unsigned background. The broker drops it first to fit 32,000 characters and refuses a
current request that cannot fit in full. The launcher audit saves the prompt signature, hash and
length separately from selected tool certificates. It omits the prompt body from the evidence log.
Reviewers can quote text in responses. Private launch files and results may still contain sensitive data.

The container enables `prompt_capture` and uses a version 2 manifest referencing an owner-only launch specification by path and SHA-256. The manifest remains bounded to 64 KiB and the referenced specification to 3 MiB. Legacy version 1 configurations remain readable. Observed sessions without the receiver mark the source as `legacy_messages` in the request journal and lack prompt-ID correlation.

For every model request, Relay snapshots the offered local tool definitions, including tools promoted by Claude’s tool search. By default, every offered local tool is guarded. The optional `guarded_tool_names` selection applies exact, case-sensitive names on each request, including when Claude discovers a tool later. The launcher accepts the selection as `--guard-tools Bash,Edit,Write`. Relay adds intent fields to the selected tools’ definitions and supplies the available certified-evidence catalog. The other tools keep their original schemas and run under Claude’s native permissions. For example, an ordinary Read produces no Nomos certificate with this selection. A Bash call that reads a file still goes through Nomos because the selection applies to the tool name. A model response can select only tools from that request. The wrapper removes the private intent before Claude receives the call. `PreToolUse` joins the native tool-use ID to the captured provider response, confirms the tool name, arguments and schema digest, and requests a Council decision for the actual working directory. Council approval consumes a one-use writ and returns a neutral hook response so Claude still applies its native permissions.

Claude sees the cleaned call in its history even when it supplied every required `nomos` field.
The system instructions explain this. Use the captured proposal to check what the model supplied
and the terminal receipt to check what Claude reported running. A missing field in history alone
cannot establish an omission.

| Native event | What the broker records |
|---|---|
| Council review fails, times out or is unavailable | No claim is issued. With prompt capture enabled, repeating the last failed operation under the same operator prompt stops the turn before another review. Changing only a Bash description does not count as a different operation. A new operator prompt permits a fresh review. |
| Council refuses the pre-hook request | The invocation receives a denial and guidance. No execution claim is issued. |
| `PostToolUse` or `PostToolUseFailure` arrives | The wrapper binds the native ID, claim and argument digest. A qualifying terminal observation can become signed evidence and appear in Claude’s subsequent catalog. |
| Claude resolves the batch without an individual terminal callback | `PostToolBatch` supplies the native call IDs, tool names and inputs. Only the exact outstanding claim can close with outcome **unknown**. The broker retains the claim and audit record, issues no evidence and allows the next request. This covers native permission vetoes where Claude omits the individual callback. |
| A manual permission veto interrupts the turn before the batch hook fires | On the next Claude Messages request, Relay pairs the immediately preceding assistant tool-use ID, name and arguments with the following structured error result for that ID. The broker compares that pair with the outstanding claim. It records an indeterminate outcome and admits the new request atomically, without signing evidence. |
| Claude exits before either continuation arrives, or an observation reports interruption or background execution | The broker retains the unresolved outcome for reconciliation. An unrelated batch or call cannot clear it. |

A late matching native batch after cancellation can close an unobserved foreground claim as indeterminate. An already observed interruption or background launch keeps its reconciliation requirement. The batch observer does not interpret tool-result prose or read transcripts. A batch completion reports what Claude’s harness finished processing. It cannot establish downstream effects. Provider-hosted tools have no local hook boundary and their offers are refused. [Claude hook events](https://code.claude.com/docs/en/hooks#posttoolbatch)

## Claude Code subagents

With `--guard-tools Bash,Edit,Write`, Claude controls delegation. Suppose two children both
read a file and then run `wc -w note.txt`. Read uses Claude's permissions. Each Bash call needs
a separate Council decision and an exact one-use claim, even if both commands are identical.
A native-only batch completes without a broker call.

1. In the observed-inventory profile, Relay exposes the Claude Code 2.1.318 Messages headers
   `x-claude-code-session-id` and `x-claude-code-agent-id`. The worker checks the session and
   associates the child ID with the model request before preparing its evidence catalog. Only
   a successful Relay request can create this child scope.
2. The [Claude hooks](https://code.claude.com/docs/en/hooks#common-input-fields) carry
   `session_id`, `agent_id` and `agent_type`. The broker matches the child, native tool-use ID,
   captured proposal and final input. A type such as `general-purpose` cannot identify siblings.
   An unknown child or a mismatched proposal cannot use a parent's claim.
3. The original signed operator prompt follows its exact `prompt_id`. A delegation message
   cannot replace it. The registered Nomos agent and observer key stay the same. Each child
   ID is included in the arguments covered by the writ and the signed observation.
4. Success, failure and batch callbacks resolve within that child's scope. Claims, retry
   state and citable tool results are private to each actor. A parent can read a child's
   summary but cannot cite its receipts. Closing the activation retires every child's requests.

The container's `--print` mode supplies one prompt argument and closes standard input.
Claude can send background task completions through `UserPromptSubmit` while a turn is
active or after it finishes. The supervisor pins the first signed submission for this mode.
A later callback can reuse the prompt ID or introduce a continuation ID. Neither changes
the operator text, creates a new certificate, resets retry limits or extends the expiry.
A subsequent tool call must still reference a delivered ID and obtain its own approval.
Keep `single_input` disabled for interactive sessions and any launcher accepting more
than one operator input.

This is cooperative attribution for local tools that pass through Relay and deliver the matching
hooks. The runtime supplies the child ID. It does not authenticate the child independently. A launcher
acknowledgment cannot prove what the child did. When Agent, Task or Workflow is itself selected,
including by the default all-tools policy, the wrapper refuses that launch before claim. Detached
processes and tools outside these hooks remain outside this coverage.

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
  Responses streaming uses the [Relay 1.0.0 gateway](native-relay-compatibility.md).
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

### How the model discovers and cites observations

The operator gives Claude an ordinary task. The container attaches the signed hook observation
automatically to every review for that submission. The model selects signed tool observations on later calls without the
operator having to name a receipt.

Deploy the worker, broker and hook adapters from the same plugin build. With
`relay_policy.evidence_enabled` enabled, the broker can return a receipt ID for a terminal success
or failure signed by a currently accepted observer. The post-hook includes that ID in the CLI's
`hookSpecificOutput.additionalContext` when the feedback fits. Other successful reports return
`{}`. The broker keeps the audit record independently of what the hook can publish.

On the next model request, the worker looks for the 20 most recently mentioned distinct receipt
IDs in the transcript. The broker filters them to certified observations from the active session,
within its display budget. The catalog shows the ID, tool, bounded arguments and outcome. The
model can leave `nomos.evidence` empty or select up to five distinct IDs for its next guarded call.
The catalog can contain more than five candidates. The wrapper rejects over-limit selections
without silently discarding any citations. The prompt certificate does not count toward the five.
The broker checks the entire selection again, including scope, signature, current trust and the combined
citation size, before sending the selected signed results to the Council as `certified_evidence`.
Claude tool receipts expire exactly 10 minutes after the signed observation time. Reading, citing
or replaying a receipt never extends that time. Each new catalog omits expired receipts, even if
their IDs remain in the transcript. Expiry preserves the original audit record. If a selected result
expires before review, during approval or before the pre-hook claims the permit, the broker refuses
execution. The earliest selected expiry applies. The signed prompt stays attached to its submission.
Use a fresh read when needed. Never repeat a mutation just to refresh a receipt.

A missing post-hook supplies no receipt. A CLI or provider that omits the hook context from later
requests can leave the model without a discoverable ID. Council SDK response materialization
happens before the broker can apply its size bound.
