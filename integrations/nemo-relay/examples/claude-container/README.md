<!--
SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
-->

# Claude Code with a local Nomos Council

Run the stock Claude Code terminal inside a network-isolated container. A second container runs NeMo Relay, the Nomos native broker and the connection to your Council. Interact with Claude normally, including its directory trust and tool permission prompts. The wrapper learns tool definitions from the actual Anthropic Messages requests in each session. Print mode, interactive mode and deferred tool discovery can offer different tools. The first Messages request must offer at least one local tool to establish the activation. Later requests may be tool-free.

The example uses Linux x86-64, Docker, Python 3.11 or newer on the host, NeMo Relay 1.0.0 and Claude Code 2.1.318. Claude support is experimental. Synchronous hooks mediate cooperative execution by the configured Claude process. A signed post-tool receipt records Claude's reported result. See the [native governance contract](../../docs/native-governance-integrator.md) for the trust model.

## Interactive review profile

The [example profile](interactive-council.yaml) is for a dedicated Claude Council. Replace the
`members` and `chairman` sections of your Council configuration and merge the two `system_one`
flags into the existing settings. Map the example backend names `intent`, `access` and `integrity`
to your configured models, including the chairman. Keep authentication, executor registration,
keys, policy and model credentials in the deployment. Leave other Councils unchanged.

The three reviewers check operator intent, access and data integrity. All three must approve.
Relay submits one action at a time. Each action must be safe on its own and respect any ordering
or atomicity constraints. Later steps get their own reviews.
Native tools outside the selected scope can run without returning signed evidence. A routine
sequence of steps, such as reading a file and counting words, does not require a receipt for
every step. A narrow requested edit need not be preceded by a signed read. A conditional write needs
evidence that addresses the actual condition. A successful read of a different file is insufficient.
The wrapper sends current and, when available, previous operator text to the configured reviewers.
Account for that when choosing endpoints and retention policies.

A reasoning model can consume its response budget before it returns a vote. For a Council
using Gemini 4 Neon through `nv_inference`, set `reasoning_effort: low` and `max_tokens: 2048`
on each reviewer backend as a starting point. Omit `reasoning_effort` for providers or models
that do not support it. These settings affect Council reviews only. A failed review grants no
permission. The [hook event table](../../docs/native-governance-integrator.md#stock-claude-tool-discovery-and-native-permissions)
explains when a repeated failure stops the turn.

## Choose whether to enable System 1

Ask the operator whether to enable System 1 prefiltering. It is off by default. If enabled,
configure a separate endpoint, model and credential on the **Council**. For this profile use
`system_one.enabled: true` with both fast paths disabled. This evaluates risk while preserving
member review. A read-only classification alone cannot tell whether the operator asked for an
explanation without execution. Keep Helm or environment overrides consistent with the profile.

| Council setting | NVIDIA-hosted example |
| --- | --- |
| `system_one.provider` | `nemotron` |
| `system_one.base_url` | `https://inference-api.nvidia.com` |
| `system_one.endpoint_path` | `/v1/systemone` |
| `system_one.model_version` | `nvidia/nemotron-deciffusion/nemotron-deciffusion-8b` |
| Council credential | `NVIDIA_API_KEY` in the deployment secret |

Verify the signed ledger shows ordinary member review. A `chairman.threshold` of `fast_path` would indicate that shortcut approval is still enabled. If the endpoint fails or the read misses the thresholds, the Council can deliberate normally. For other endpoints, credentials, and the attestation catalog, see the [System 1 deployment guide](../../../../docs/system-one.md).

## Connect an existing deployment

Run as an unprivileged Linux user with Docker access. Set `NOMOS_REPO` to this checkout and `RUN_DIR` to a private directory outside it. Use the Council MCP loopback endpoint. The supervisor uses the enrolled agent account token for every request, including initialization and public key lookup. Enroll an agent with the necessary permissions and register the broker's Ed25519 public key using the [account and broker instructions](../../docs/native-governance-integrator.md#configure-the-broker-and-worker). Store these assignments in an owner-only regular file at `$RUN_DIR/private/nomos.env`.

| Variable | Value |
| --- | --- |
| `NOMOS_BASE_URL` | Loopback Council origin such as `http://127.0.0.1:9900`. The launcher appends `/mcp` and preserves the configured host and port in the HTTP `Host` header. If the Council restricts allowed hosts, include that exact host and port. |
| `NOMOS_COUNCIL_ID`, `NOMOS_AGENT_ID` | Council and enrolled agent identities |
| `NOMOS_COUNCIL_PUBLIC_KEY_HEX` | Hex-encoded pinned Ed25519 Council public key |
| `NOMOS_EXECUTOR_ID`, `NOMOS_OBSERVER_PUBLIC_KEY_HEX` | Registered trusted executor ID and public key |
| `NOMOS_AGENT_TOKEN_FILE` | Absolute path to the agent account token file |
| `NOMOS_TE_SEED_FILE` | Absolute path to the broker's 32-byte Ed25519 secret seed, stored as hex |
| `NOMOS_TE_RECORD_FILE` | Absolute path to the JSON object for this executor from the live trusted-executor listing |

Secret files must be regular, owned by the current user and mode 0600 or 0400. Set `CLAUDE_GATEWAY_KEY_FILE` to an owner-only file holding your Anthropic-compatible provider key. For a compatible gateway, set `CLAUDE_UPSTREAM_URL`, `CLAUDE_MODEL` and, if needed, `CLAUDE_UPSTREAM_AUTH=bearer`. Defaults use Anthropic, `claude-sonnet-4-6` and `x-api-key`. The supervisor contacts the configured origin. The Claude container receives a loopback address and placeholder.

## Choose which Claude tools go to the Council

The default scope guards every supported local tool offered by Claude. To guard only Bash, Edit, and Write, inspect the container with `./guarded-claude --case inspect --inspect --guard-tools Bash,Edit,Write`. The reviewer copies the resulting `"guarded_tool_names": ["Bash", "Edit", "Write"]` into the image acceptance record described below. Subsequent launches automatically use that reviewed scope. An explicit `--guard-tools` on launch must match the acceptance record. Changing scope requires a new review and a new session.

Claude retains its full tool inventory and native permission prompts. In this example Bash, Edit, and Write receive Nomos oversight metadata, Council review and eligible signed results. Read, ToolSearch and NotebookEdit stay available with their stock tool definitions. Their output can inform the conversation and does not produce a Nomos evidence certificate. Tool names are exact and case-sensitive. A selected tool discovered later receives the same oversight when it becomes available. The per-tool hooks match only the selected names. Claude also sends a batch-completion event with every batch. The adapter reports only selected calls from that event and skips the broker for an entirely native-only batch.

## Build and inspect

From this directory, build the image and inspect a candidate instance.

```sh
./guarded-claude build
./guarded-claude --case inspect --inspect
```

Review the image, supervisor and isolation record at `$RUN_DIR/cases/inspect/audit/isolation.json`. The workload has no external network, a read-only root filesystem, dropped capabilities, a private writable workspace and no agent, provider or signing key mount. A reviewer records their decision in the mode-0600 file `$RUN_DIR/private/launcher-acceptance.json` with `accepted` set to true, the inspected `image_id`, a `reviewer` identifier, the scope `local-cooperative-claude` and a future numeric Unix timestamp in `expires_at`. Each different image ID requires its own acceptance.

## Start a session

```sh
./guarded-claude --case session-01
```

Each case name identifies one fresh session. Its workspace is `$RUN_DIR/cases/session-01/work` on the host. To choose the workspace path inside the container, supply `--workdir '/your/project'`. Claude can change directories within an active session. For unattended testing, pass a natural-language request with `--print`. To use another enrolled account, pass its environment file with `--agent-env`.

Claude submits the operator prompt to the supervisor before inference. The broker checks the native
prompt ID and tool-use ID independently. The supervisor signs the exact hook text once with the
registered observer key. Every guarded call for that submission automatically includes the same
certificate. Claude can separately cite up to five signed tool results per call. Each result
disappears from the catalog 10 minutes after observation and can no longer support a new call.
Older IDs may remain in conversation history. The prompt certificate records what the
hook reported and grants no permissions. The broker also supplies the full current text in context
because the Council previews only the first 4,000 characters of a signed result. A previous request
is unsigned background only. Missing, mismatched, expired or oversized requests block the review.
The prompt stays outside the compact tool receipt index that follows the most recent results. The broker holds the turn ID
privately. A single-call correction asks for missing oversight details and preserves the exact action.
A labeled status in the assistant transcript describes a withheld proposal. A Council denial arrives
through the native pre-hook. Claude can respond to the reason without following a prescribed sequence.

With `--guard-tools Bash,Edit,Write`, Claude can launch a subagent under its own permissions.
A child's Bash, Edit and Write calls go through the same review as the parent's. Check
`audit/council.jsonl` for `tool_call.arguments.nomos.claude_agent_id` on those calls. Each child
has its own citable results. The parent can read the child's report as conversation text.
The launch and report supply no signed proof of completion. A local Claude permission veto
can still stop an approved action.

The default all-tools policy guards Agent, Task and Workflow themselves and refuses these
launches. See [subagent coverage](../../docs/native-governance-integrator.md#claude-code-subagents)
for the required hooks and matching rules.

The supervisor also tests a synthetic tool with the provider’s strict schema option. It enables strict proposal recovery only when the provider receives that option and returns a complete, valid test proposal. The synthetic tool has no executor. A session with only native tools can start with guarded verification pending. Before forwarding a newly guarded offer, the supervisor verifies complete and streamed capture and stripping. It cancels diagnostic proposals without claiming them. See `audit/gateway-canaries.json` for the verification state.

The launcher validates the live Council key, installs native hooks before starting Claude and holds the first inference request until Relay registration and full/stream transport checks succeed. Before that point, a token-count request receives HTTP 503 with a retry interval. After admission, token counts use the configured provider. When the model proposes a supported call, the worker captures its arguments and correlation IDs and removes model-only oversight metadata. The pre-tool hook asks the broker for a Council writ. Claude then applies its own permission policy. The broker records terminal success or failure events and signs eligible observations. Inspect local decisions and the native journal in the case's owner-only `audit/` directory. These artifacts can contain prompts and tool results.

### Check a session

From a second terminal with the same environment, run `./guarded-claude --case session-01 --status`.
This reads the retained broker journal without making a model or Council call. It reports withheld
proposals, Council denials, outstanding claims and observed success or failure. A certified failure
is still a failure. Startup checks cancelled before authorization are omitted. The journal is a
snapshot, so an absent entry cannot prove that nothing happened.

A local permission refusal may appear only in Claude's UI. If a claim lacks a definitive result,
the status remains unconfirmed or unknown. Check the actual effects before retrying.

Use `/exit` in Claude to shut down the session's containers. A session expires at the earlier of its acceptance deadline and one hour after launch. Changing the mounted approval or executor record withdraws readiness. The host launcher watches both original paths for replacement and holds a private per-case Linux file lock while doing so. The supervisor checks that owner before forwarding each Messages or token-count request and before renewing readiness. If the launcher exits or the lock file disappears or is replaced, the listener refuses new requests with HTTP 503 while it shuts down. The supervisor withdraws readiness before it waits for gateway and broker shutdown. Start a fresh case to continue. A graceful shutdown closes the activation in the journal. After an abrupt supervisor exit the host can record interrupted activations in `audit/interrupted.json`. A failed session keeps its audit files. Read `audit/supervisor.log` for the failing stage.
