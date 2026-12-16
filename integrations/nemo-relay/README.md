<!--
SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
-->

# Nomos plugin for NeMo Relay (`nomos.council`)

The `nemo_relay_nomos` worker plugin asks a [Nomos Council](https://github.com/NVIDIA/Nomos) whether a
guarded tool call may run. On approval, the Council signs a **writ** authorizing that call.
The plugin has two ways to apply that decision. **Who dispatches the tool?** If the application calls
Relay’s `tools.execute`, use direct mode. If a coding CLI receives the model response through Relay
and runs its own tools, Nomos needs a native adapter for that CLI and version.

Hermes and LangChain use direct mode with no harness-specific settings. **Claude Code and Codex support is experimental, Linux-only and disabled by default.** [Harness defaults](#choose-a-harness) · [Copyable TOML sections](nemo_relay_nomos/harnesses.example.toml)

## Direct mode for Hermes and LangChain

Hermes has built-in Relay support. Enable `nomos.council` in the Relay `plugins.toml` that Hermes loads.
LangChain applications use the middleware shipped with Relay 0.11.2. Include `NemoRelayMiddleware()` in
`create_agent(..., middleware=[...])` and activate the plugin in Relay. Both integrations route managed
model and tool calls through Relay. [Hermes integration](https://hermes-agent.nousresearch.com/docs/integrations/nemo-relay) · [LangChain integration](https://docs.nvidia.com/nemo/relay/v0.11.2/supported-integrations/langchain)

On `llm.execute`, the request hook (H1) adds intent fields to guarded
tool definitions and gives the model a fresh turn token to include in its call. When the model proposes a tool, the framework calls
`tools.execute`. The execution hook (H3) now holds the actual dispatch. It can return a Council denial
directly to the framework before the tool runs.

[![Direct workflow from model request to Council decision, verified dispatch, evidence citation and replay.](docs/figures/direct-lifecycle.svg)](docs/figures/direct-lifecycle.svg)

For example, an application can expose an `echo` tool two ways.
A `local` binding resumes the application’s implementation through Relay and can produce a plugin-signed
record. A `nomos_http` binding sends the writ to the Executor, which runs the command and signs the result.
H3 returns the outcome through the original tool call. LangChain wraps it in a correlated tool message.

[Direct dispatch and evidence](docs/architecture/06-writ-handling-and-executors.md) · [LangChain result format](docs/langchain-relay-compatibility.md)

## Native CLI mode for Claude Code and Codex

**The Claude Code and Codex profiles are experimental and disabled by default.**
These CLIs send model traffic through the Relay gateway and dispatch their own tools. Before the
provider sees the request, H1 adds intent fields to each guarded tool schema and binds the request
to a fresh turn token. The observed Claude wrapper keeps that token inside Relay. Codex returns
the token in its proposal. With evidence enabled, the wrapper lists eligible receipts visible in the
transcript. The model supplies its intent and chooses any citations in the tool call. H2 captures
the proposal and provider call ID, then strips the Nomos fields before releasing the complete or
streamed response to the CLI. Authorization happens when the CLI is about to act.

[![Wrapped CLI workflow showing capture before release, the pre-tool claim, the post-tool observation and the missing-report path.](docs/figures/wrapped-lifecycle.svg)](docs/figures/wrapped-lifecycle.svg)

The [Claude container](examples/claude-container/README.md) signs the exact text received by
`UserPromptSubmit` once per session and prompt ID. Every guarded review automatically includes that
certificate alongside up to five model-selected tool observations. Each tool result leaves the
catalog and becomes ineligible for citation 10 minutes after observation. Citing it does not
extend its lifetime. The prompt stays attached throughout that submission. The signature attests to what the
hook reported. It cannot establish who typed the request or grant permission.
The container guards all offered local tools by default. A reviewed
`--guard-tools Bash,Edit,Write` scope leaves Read and other unselected tools under Claude's own
permissions, without Nomos receipts. Guarded Agent and Task launches are unsupported.
[Prompt, repair and evidence rules](docs/native-governance-integrator.md#claude-code-response-validation-and-recovery)

For example, when Claude Code is about to run `Bash`, its pre-tool hook presents the actual invocation
to the broker. The broker matches the session, call ID, tool and arguments, asks the Council, verifies
the writ, and issues a permit the hook must claim once. On denial, Claude receives bounded feedback,
including Council guidance when available. A revised proposal needs its own authorization.
After a successful claim, Claude applies its own permissions before dispatch. Its post-hook reports what the CLI observed.
With evidence enabled and an accepted observer key, the hook returns a receipt ID for a citable
success or failure. On a later turn, the model can select visible receipts through `nomos.evidence`.
Claude receives a compact index after the latest user text or tool results, before any trailing system messages.
It can match an observation to the original tool-use ID without seeing the file contents repeated.
A new receipt leaves the system prompt and tool definitions stable for caching.
The [interactive Council example](examples/claude-container/README.md#interactive-review-profile)
checks operator scope, disclosure and the source of conditional evidence.
The broker verifies the selection and sends those signed observations to the Council. Independent confirmation of execution requires
a separate trusted source. A native worker receiving an ordinary H3 call returns `unsupported_native_path`.

Claude can supply an inline preview of large Bash output. An optional supervisor setting also
includes the digest and size of the complete saved result file in the signed observation.
[Configure Claude persisted-output evidence](docs/native-governance-integrator.md#claude-bash-persisted-output)

The control branch applies only to the reviewed inventory. Tool names in the figure illustrate the protocol.
The Codex profile supports reviewed MCP tools. An execution with no terminal report remains uncertain.

[Worker registration](nemo_relay_nomos/plugin.py) · [Broker authorization and claims](nemo_relay_nomos/native_core.py)

### Native CLI deployment

Relay starts the Nomos worker as a separate gRPC process. The operator starts the broker separately.
Arrows show which component initiates each connection or invokes a hook.

```mermaid
flowchart TB
    accTitle: Native CLI deployment for Claude Code and Codex
    accDescr: The CLI sends model traffic to Relay and invokes native tool hooks. The Relay gateway calls the model provider and the Nomos worker. The worker and hooks connect to the same broker over a Unix socket. The broker owns an in-memory SQLite database and asks the Council for authorization through the Monitor.
    subgraph host["Operator's Linux host"]
        cli["Claude Code or Codex CLI<br/>Dispatches the tool"]
        gateway["Relay gateway"]
        worker["Nomos gRPC worker<br/>nomos.council"]
        hooks["Native pre- and post-tool hooks"]
        subgraph broker["Nomos broker process"]
            core["Authorization, claims and observations"]
            db[("In-memory SQLite")]
            core --> db
        end
        cli -->|Model API| gateway
        cli -->|Invokes| hooks
        gateway -->|gRPC request and response hooks| worker
        worker -->|Capture via Unix socket| core
        hooks -->|Authorize, claim and report via Unix socket| core
    end
    gateway -->|Model API| provider["Model provider"]
    core -->|MCP over HTTP via the Monitor| council["Nomos Council"]
```

The Council returns a signed writ or a denial. The broker verifies the writ and records claims and
observations in its own SQLite database. Stopping the broker discards that state.

### Harness coverage in Relay 0.11.2

If policy requires Council approval
before every tool action and a terminal record for each one, leave the Codex profile disabled.
Enabling the direct-mode worker governs guarded calls routed through `tools.execute`. Pointing
Codex’s model traffic at that worker alone leaves Codex in control of local tool dispatch.

| Integration | Nomos coverage |
|---|---|
| Hermes | Built-in Relay dispatch. Hermes can continue after Relay initialization fails, and can skip middleware for overlapping turns or calls nested inside a managed callback. [Hermes coverage](https://hermes-agent.nousresearch.com/docs/integrations/nemo-relay) |
| LangChain | Relay’s `NemoRelayMiddleware` wraps the agent’s model and tool calls. Nomos decides whether the wrapped tool handler may run. |
| Claude Code 2.1.318 on Linux | Experimental cooperative profile for Anthropic Messages. The wrapper observes each Messages request’s local tools, checks native calls before execution and records completed tool results. [Run stock Claude Code in a container](examples/claude-container/README.md). |
| Codex CLI 0.166.0 on Linux | Experimental cooperative profile for OpenAI Responses, including supported namespaced MCP tools. The adapter uses `PreToolUse` and `PostToolUse`. Responses streaming requires the patched gateway. |
| Pi and other CLI versions | Relay 0.11.2 includes a Pi launcher. Nomos has no Pi native profile. Each native profile admits its configured runtime version and tool inventory. |

The two native adapters share the broker and authorization workflow. Coverage depends on the CLI delivering
the hooks for the selected tools. Codex can continue if a hook crashes or times out. When an approved
Codex call has no post-hook observation, its result remains unknown and the broker blocks further
governed work in that session. In the live Council trials, Claude cited signed reads on later calls.
Twelve of 26 authorization requests exceeded the broker's 10-second deadline. No proposed edit or
deletion ran in those trials. The two-harness container tests also exercised successful and failed
tool execution with a mock Council.
[Claude trials with a real Council](docs/native-testing.md#hosted-claude-with-a-real-council) · [Container evaluation by harness](docs/native-testing.md#container-evaluation-with-relay-0112) · [Native setup](docs/native-governance-integrator.md) · [Codex streaming patch](docs/native-relay-compatibility.md)

## How it works

The following diagrams and connection tables trace **direct mode**.

![Who does what. The application process holds the application, its own tool and the Relay host. The plugin worker, a separate process, holds H1, which adds the intent field and a fresh turn token to every model request, H3, which verifies the writ and dispatches each tool call, and the in-memory evidence store. The Nomos deployment holds the Council, which decides, and the Executor, which runs commands. Only the Relay host sends the edited request to the model provider (C2). Numbered arrows: 1 Relay passes each model request to H1 (C3), which opens a turn in the store (C6); 2 each tool call to H3 (C3); 3 H3 asks the Council (C4), which answers with a signed writ or a denial; 4 after verifying the writ and claiming its nonce, an approved call runs either as a local tool back through Relay (C3), which runs the app's tool, or as a command on the Executor (C5); on a denial nothing runs; 5 the outcome is stored (C6); 6 only then does the result, or why nothing ran (the Council's reasons), go back to Relay (C3) and the application. Light arrows are replies. Box edges: dark blue the Relay host and plugin code, purple the model, green Nomos, teal the plugin's store, grey no Nomos code.](docs/figures/overview.png)

| For each guarded tool, the plugin… | |
|---|---|
| **requires an intent** | the model fills `nomos` (description, justification, target resource, blast radius) |
| **tells conversations apart** | each request carries a turn token the model copies into `nomos.turn`; each conversation keeps its own Council context and state, and cites only evidence its own transcript links to |
| **lists citable evidence** | id, tool and arguments of the conversation's earlier calls, never output |
| **asks the Council** | every citation goes as `certified_evidence`: Executor-signed originals, and the local results and Council decisions the plugin certified; nothing goes as asserted `evidence` |
| **acts on the answer** | approval: writ verified against the Council's key (pinned, or fetched once if the operator opts in), claimed, dispatched; denial: the full response is the tool result |
| **stores the evidence** | with a `signing_key`, every result, denial, error and most refusals are signed and stored before the model sees them; without one, no record is (the journal, turns and opt-in tool lists still are) |

More: [architecture](docs/architecture/README.md) (step by step, real data) · [`DESIGN.md`](DESIGN.md) (the contract the tests hold) ·
[findings](docs/findings.md) (Relay and Nomos behaviour it depends on) · [security audit](docs/security-audit.md) ·
[changelog](CHANGELOG.md).

### What the plugin is connected to

![Every party and the eight connections between them. Inside the operator's host: the application process (application, app's tool, Relay host) and the separate plugin worker (H1, H3, writ handler, config loader, evidence store); secret files, the Relay CLI and the worker venv. Outside: the model provider and the operator's Nomos deployment (Council, Executor). Arrows start at the initiator and carry their connection id: C1 application to Relay, C2 Relay to the model provider, C3 Relay to H1 and H3 and the writ handler's next_ back to Relay, C4 H3 to the Council, C5 writ handler to the Executor, C6 the hooks to the store, and the once-only links: C3 Relay starts the worker, C7 config loader reads the secret files, C8 the Relay CLI installs the bundle. There is no Council–Executor link.](docs/figures/connections.png)

What crosses each connection (arrowheads in the figure show who initiates; the first party below initiates):

| | Between | Transport | What crosses it | When |
|---|---|---|---|---|
| **C1** | application → Relay host | in-process calls | `llm.execute(request)`, `tools.execute(name, args, tool_call_id)`; results back. The plugin is not on this link | every model call and tool call |
| **C2** | Relay host → model provider | the application's model call (HTTPS) | the request as H1 edited it (guarded tools require `nomos`; one trailing Nomos message holds the turn token and the catalog); the reply, possibly a tool call whose arguments carry `nomos`. The plugin never contacts the provider | every model call |
| **C3** | Relay host → plugin worker | Relay's worker protocol (gRPC, `grpc-v1`) | H1: model name and request in, edited request out. H3: tool name, arguments (with `nomos`) and `tool_call_id` in; the result plus a host-only `{"nomos": …}` annotation out. For a `local` tool the worker calls back through Relay (`next_`) with the arguments minus `nomos` | H1 on every model request, H3 on every tool call; the worker is started once |
| **C4** | H3 → Council | MCP over streamable HTTP, bearer proxy token | `council_authorize`: identity, the observed command or tool call, the call's turn's user request, the four intent fields, cited evidence, and (opt-in) the tool list the application offered; back: `approved` with a base64 writ and `writ_id`, or `denied` / `error` with reasons and votes. Opt-in, once: `council_get_public_key` | once per guarded call that passes the plugin's own checks |
| **C5** | writ handler → Executor | HTTP `POST /execute`, header `X-Agent-ID` | `{"writ": …}` unchanged; back: an Executor-signed `ExecutionResult`, read with a byte bound | once per approved `nomos_http` call, after the nonce claim; never for `local` tools |
| **C6** | worker ⇄ its store | SQLite `:memory:` inside the worker | turns, conversations, catalog reads, the call journal, records, writ claims, tool lists | every H1; up to three journal transactions per H3 call |
| **C7** | config loader (`values`) → secret files | file read: absolute path, owner-only, no symlinks, ≤ 64 KiB | tokens and the signing key, never logged | once, at worker start |
| **C8** | Relay CLI → bundle and worker venv | `plugins add` / `enable`: digest check, `pip install` | the bundle | once, at install |

The plugin's only network calls are C4 and C5. Neither the Council nor the Executor ever calls the worker, and the
writ travels Council → worker, and on to the Executor only for a `nomos_http` tool.

### What H1 does to every model request

![Sequence, time running down: 1 the application calls llm.execute (C1); 2 Relay passes model name and request to H1 (C3); 3 H1 adds the nomos field to guarded tools, the same bytes every time; 4 H1 opens a turn in the store and gets a new token (C6): in the one conversation the transcript's tokens show, or in a new one when they show none, or several (merged); 5 with a signing key, H1 reads the catalog (C6); 6 the edited request returns with one Nomos message holding the token and the catalog, never output (C3); 7 Relay sends it to the model provider (C2); 8 the reply is a tool call whose nomos.turn is the token (C2); 9 the reply reaches the application (C1)](docs/figures/h1.png)

The token changes on every request, so the transcript, not any caller identity, links a conversation's turns
([conversations](docs/architecture/02-request-path-h1.md)).

### What H3 does to a guarded tool call

Before anything may run: the plugin's own checks, the journal row (T1), the citations and the denial cap, then the
Council. Each mark on the H3 line ends the call there.

![Steps 10 to 17, time running down: tools.execute (C1) reaches H3 (C3); refused: invalid_arguments or missing_intent, the result showing the field to send; the turn is looked up (C6), refused if unknown or expired: unknown_turn, the result saying to call again with the latest turn; a second concurrent call of the conversation: session_busy; tool policy, trust snapshot or Council key fails. A line: none of these writes a journal row. 13 T1 writes the journal row authorizing (C6); the same tool_call_id and arguments again in this conversation return its stored outcome; a conflict, blocked conversation or full quota is refused by the store with no journal row and nothing stored. A line: every ending below is journaled at T3 (step 23) first. 14 the cited records, only from conversations this turn may cite, and the denial count (C6): a failed citation, a turn a later request has already shown (with tool_definitions on: unknown_turn) or the denial cap refuses without asking the Council; 15 the cited records are marked submitted_unknown (C6); 16 council_authorize (C4); 17 the decision, with a signed writ if approved; a denial (count + 1) or council_error (count kept): nothing ran, journaled at T3, and the model's tool result (C3) is the Council's whole answer without the writ: reasons, votes, missing permissions](docs/figures/h3-authorize.png)

Once the Council approves: the writ is verified locally, its nonce claimed (T2), then exactly one branch runs.

![Steps 18 to 26, time running down: 18 the writ is verified (the Council's key, this exact call, fresh), a failure refused and journaled at T3 with the denial count not reset; 19 T2 claims the nonce, then marks the row dispatching (C6), an already-claimed nonce is writ_replayed for any tool; then one of two branches: nomos_http, 20 POST /execute (C5) and 21 the Executor-signed ExecutionResult, its signature verified: executed or execution_failed; or execution_unknown (no, oversized or unreadable answer) or evidence_invalid (fails verification): the call may have run and is never retried; local, 20 next_ with the arguments minus nomos through Relay (C3) to the app's tool and 21 its output, executed or execution_failed (the tool raised), plugin-certified when there is a signing_key; 22 the writ was valid, so cited records become accepted and the denial count resets to 0 (C6); 23 T3 completes the row together with the record, and after an unknown outcome blocks the conversation (C6); 24 the tool result goes to Relay (C3) with a note only the host sees (the Council's votes, timings, trace); 25 the application gets the tool result (C1); 26 the model reads it on its next request](docs/figures/h3-dispatch.png)

Every ending reaches the application as an ordinary tool result. The model sees the result (`status`, the output or
the Council's reasons, and `evidence_id` when a record was stored); timings, the conversation id and the Council's votes on an approval go only to
the host, in the `{"nomos": …}` annotation ([what each side receives](docs/architecture/03-governed-tool-call-h3.md)).
A call that may have run (`execution_unknown`, `evidence_invalid`) is never retried: its conversation is blocked
until the worker restarts or the transcript's turn tokens have all expired ([what ends a block](docs/architecture/04-outcomes.md)).

Every ending and what it leaves behind: [every outcome](docs/architecture/04-outcomes.md). Who signs what:
[evidence and citation](docs/architecture/05-evidence-and-citation.md).

### The evidence store

![How long the evidence lasts: the store is SQLite :memory: inside the worker, empty at start and gone when the worker exits (Relay never respawns one; a new activation reads old ids as evidence_not_found); inside it a record is citable for one retention period R, then a tombstone (evidence_expired) for one more; a turn lives R, then unknown_turn; a completed call replays its outcome in its own conversation for R; writ claims last the worker's whole life](docs/figures/store.png)

[`repository.py`](nemo_relay_nomos/repository.py): no file, no service; rows expire with
`limits.retention_seconds` (1 hour by default).

| Table | Holds |
|---|---|
| `conversations` | denial count, blocked flag |
| `turns` | token, conversation, the user request sent to the Council (certified with `signing_key`, unsigned context without), the digest of the request's tool list and whether it was kept (`tool_definitions` on) |
| `tool_lists` | each distinct tool list a live turn names (`tool_definitions` on) |
| `records` | results, denials, errors and refusals, whole (a `local` result over `limits.max_result_bytes` as a string bounded to `limits.max_output_chars`), with content signature and receipt (only with `signing_key`; passthrough, `session_busy`, replays and the store's own refusals store nothing) |
| `calls` | one journal row per (conversation, `tool_call_id`): a repeat is replayed, never re-run |
| `writ_claims` | nonces already used |

Three writes per call, each before the next exposure: journal (before C4) → claim + dispatching (before C5) → record
and outcome together (before the model). Details: [one call's data](docs/architecture/README.md#how-data-moves-through-one-call) ·
[H3 step by step](docs/architecture/03-governed-tool-call-h3.md) · [storage and recovery](docs/architecture/07-storage-and-recovery.md).

## Install and enable

```sh
# Run in integrations/nemo-relay or the root of an extracted plugin bundle.
nemo-relay plugins add --user ./relay-plugin.toml
nemo-relay plugins enable nomos.council
```

Use `startup = "required"` so Relay refuses to start the route if the worker fails to load.
Tool coverage still depends on how the harness dispatches calls.

```toml
[plugins.policy.overrides."nomos.council"]
attestation = "integrity_only"
startup = "required"
```

## Operator configuration

Add these tables to the `nomos.council` entry created by `nemo-relay plugins add`.
The same direct-mode configuration works for a single-subject Hermes or LangChain application.
Supply your deployment’s identity, Council endpoint and trust files.
`trust_expiry` contains the Unix timestamp when the trust policy expires.

```toml
[plugins.dynamic.config]
tools = {}  # use the application’s handlers

[plugins.dynamic.config.guard]
include = ["*"]

[plugins.dynamic.config.connection]
mcp_url = "https://nomos.example.com/mcp"
agent_id = "agent-ops"
council_id = "council-prod"
auth_token = { file = "/run/secrets/nomos/auth_token" }

[plugins.dynamic.config.tool_call]
subject = { file = "/run/secrets/nomos/opaque_subject" }

[plugins.dynamic.config.trust]
policy_version = "ops-v1"
valid_until = { file = "/run/secrets/nomos/trust_expiry" }
council_public_key_hex = { file = "/run/secrets/nomos/council_public_key" }
```

This worker guards all routed application tools. After Council approval, the framework runs its own
handler. To keep signed evidence, also supply a registered `signing_key`. Deployments that require a
Monitor proxy token supply `connection.proxy_token`. To run a tool on the trusted Executor, configure
its `tools.<name>` route, `connection.executor_url`, and the corresponding `trust.executors` key.

### Choose a harness

Hermes and LangChain both use `direct`. Omit the harness table for direct dispatch, or set
`harnesses.active = "direct"` when keeping the optional CLI sections in the same file. The worker
opens broker credentials and activation files only for the selected CLI. [Starter configuration](nemo_relay_nomos/harnesses.example.toml)

| Selection | Defaults |
|---|---|
| `direct` (default) | Hermes, LangChain and other Relay SDK callers share the same guard and tool routes. The starter guards all routed application tools and uses their local handlers. |
| `codex` | Experimental, disabled by default. Cooperative mode selects Codex CLI 0.166.0 and uses the broker files under `/run/nomos/codex/`. |
| `claude` | Experimental, disabled by default. Cooperative mode selects Claude Code 2.1.318 and uses the broker files under `/run/nomos/claude/`. |

For Hermes and LangChain, supply the host-derived `tool_call.subject` used for local authorization.
Use the shared `guard` to narrow coverage or `tools` to route individual calls to the trusted Executor.

For a dedicated native worker, select the CLI, set its section’s `mode = "cooperative"` to accept its
hook limitations, and supply `supported_tools` from your reviewed activation. An empty inventory or a
disabled selected CLI refuses startup. The worker guards the whole inventory by default. Set the shared
`guard` explicitly for an activation that also has control tools. Keep Council credentials and the signing
key on the broker. [Native setup and example](docs/native-governance-integrator.md)

Existing direct guard and executor policies still apply. Without an explicit policy, the historical
default guards `run_shell` and routes it to the trusted Executor. If you copied an earlier draft
with a `hermes` or `langchain` harness section, replace it with the shared direct example above.
The legacy `native` table remains supported for dedicated CLI workers.

**Connection, identity and session:**

| Field | Default | Meaning |
|---|---|---|
| `connection.mcp_url` | `http://127.0.0.1:9901/mcp` | Council MCP endpoint (streamable HTTP) |
| `connection.executor_url` | `http://127.0.0.1:9907` | Trusted Executor base URL |
| `connection.agent_id`, `connection.council_id` | required | The agent's Nomos identity; never taken from the model |
| `connection.auth_token`, `connection.proxy_token` | `""` | Nomos agent token; Monitor proxy bearer token. **Use file references.** |
| `connection.working_directory` | `/workspace` | Directory the Council authorizes |
| `connection.timeout_s` | `180` | HTTP/client deadline for a Council or Executor request. Native authorization also has a [separate broker deadline](docs/native-governance-integrator.md#council-authorization-deadline). |
| `connection.allow_insecure_http` | `false` | Required for `http://` to a non-loopback Council or Executor (tokens and evidence would travel in clear) |
| `session.id` | `activation-<random>` | A label for this activation's store. Evidence is held in memory and lasts as long as the worker. |
| `signing_key` | none | The plugin's Ed25519 seed (64 hex), normally a `{"file": …}` reference. Evidence is kept only with one: if omitted, no record is stored, the model is offered no catalog and no `evidence` field, the user request (and, with `tool_definitions` on, the tool definitions) goes to the Council as `context` labeled unsigned, and `validate()` warns. The Executor's results are still verified before they are returned. With one, the key also certifies each local result and Council decision it stores, which is how they are cited: **register it with the Council as a trusted executor** (`nomos-relay-plugin:<fp16>`), or the Council refuses even initial authorizations: every guarded call automatically includes a certified observation of its turn’s bounded user request. This observes host-provided text and does not prove human identity or resource authority. |

**Guarding and execution:**

| Field | Default | Meaning |
|---|---|---|
| `guard.include`, `guard.exclude` | `["*"]` in the starter and CLI profiles, `["run_shell"]` for direct dispatch with no guard policy. Exclusions default to `[]`. | Shell-style patterns. A tool is guarded if it matches an include and no exclude. `nomos_*` is never guarded. |
| `tools.<name>.executor` | `local` | `nomos_http` (the Executor runs it) or `local` (the app's function runs after approval) |
| `tools.<name>.command_argument` | — | For `nomos_http`: the single argument holding the command |
| `tool_call.subject` | — | Required for local tools. An opaque identity supplied by the host/operator, not the model. The static setting is safe only for a single-subject worker activation. |
| `default_executor` | `local` | For guarded tools not listed in `tools` |
| `writ_handler.kind` | `default` | `custom` is reserved, with `entrypoint` and `options` (not implemented) |
| `writ_handler.claim` | `auto` | The plugin's ledger always records each writ's nonce before dispatch; for `nomos_http` the Executor also claims it. `council` is reserved. |
| `max_denials` | `3` | Consecutive denials before the plugin stops asking |
| `catalog.enabled`, `catalog.max_entries`, `catalog.max_argument_chars` | `true`, `20`, `400` | The evidence catalog in model requests |
| `tool_result_format` | `"auto"` | Direct dispatch accepts JSON and Relay’s typed tool results. Explicit `"json"` and `"langchain"` overrides remain available for strict consumers. Guarded calls return the Nomos outcome as JSON text in a correlated LangChain tool message. Approvals preserve tool artifacts and graph updates. A graph command with no matching tool message carries its outcome in Relay's host annotation. A repeated call reuses the original framework result when Relay marks it replayable and it fits both the result-size limit and the journal reservation. Otherwise the journal returns the recorded Nomos receipt as a tool message. Relay 0.11.2 rebuilds tool messages when preparing the next model request and drops LangChain’s error flag. Read the receipt’s `status` and `execution_status` from the message content on that request. The graph receives the correct `ToolMessage.status` on delivery. |
| `tool_definitions` | `"off"` | Send the Council the tool definitions the model was offered, as one **certified** evidence item signed with `signing_key`: `"called"` (the called tool's definition and a digest of the list) or `"all"` (every definition; the Council shows the first 4000 characters). Register the key with the Council as a trusted executor first (`nomos-relay-plugin:<fp16>`), or the Council refuses the call. Without `signing_key` the same observation goes in `context`, labeled unsigned and cut at 4000 characters, and reserves no evidence slot. With a signing key, the automatic user request reserves one evidence slot: the model may cite 19 ids with this option off, or 18 with it on. Tool lists count toward `limits.max_storage_bytes`; one over `limits.max_citation_bytes` is not kept and is reported unavailable. See [DESIGN](DESIGN.md#observed-tool-definitions) |

For ChatAnthropic's provider-level error flag, see the
[LangChain host compatibility guide](docs/langchain-relay-compatibility.md).

**Trust and limits:**

| Field | Default | Meaning |
|---|---|---|
| `trust.*` | required | Pinned keys and a hard expiry; see below |
| `trust.council_public_key_source` | `pinned` | `council`: fetch the Council's key from `mcp_url` instead of pinning it; see below |
| `limits.*` | see [limits](docs/architecture/07-storage-and-recovery.md#limits) | Result size, memory budget, records, journal, retention (1 hour), citations, output, and each conversation's share of the store (25%) |

**Value references** (errors name the field and source, never the value):

| Form | |
|---|---|
| `{ value = … }` | literal |
| `{ env = "NAME" }` | in-process hosts only: managed workers start with a minimal environment |
| `{ file = "/abs/path" }` | owner-only (0600/0400), regular file, ≤ 64 KiB, one trailing newline removed |
| `{ encrypted = "…", key_env \| key_file = … }` | schema only: **not supported yet** (TODO) |

**Trust.** By default only operator-pinned keys: `council_public_key_hex` verifies writs; `executors` maps each
Executor id to its keys (several allow rotation). After `valid_until` (Unix time) nothing is trusted and nothing runs.
Provision keys yourself, never from a service's reply; restart the worker to rotate (its store starts empty).

The starter selects local execution for both frameworks with `tools = {}`. After Council authorization, the application runs its own callback. Local-only workers
can omit `trust.executors`. Every `nomos_http` route requires pinned executor keys, including the generic
direct worker’s default `run_shell` route. Register the plugin’s signing key with the Council to cite
plugin-certified evidence.

**Fetching the Council's key instead** (opt-in): set `council_public_key_source = "council"` and leave
`council_public_key_hex` out. On the first guarded call the plugin asks `council_get_public_key` at `mcp_url`, checks the
reply names `council_id` and carries a well-formed key, and trusts that key for the rest of the activation (never
re-fetched, so a later reply cannot swap it). Until it has one, guarded calls are refused (`council_key_unavailable`)
and nothing runs. The trade: whoever controls that endpoint, or its TLS, controls approvals, so it needs `https://` (or
loopback) whatever `allow_insecure_http` says, and `validate()` warns. Executor keys and `valid_until` stay pinned.

```toml
[plugins.dynamic.config.trust]
policy_version = "ops-trust-2026-10"
valid_until = 1792022400
council_public_key_source = "council"   # no council_public_key_hex
[plugins.dynamic.config.trust.executors]
"openshell:939bbd39d2c6fffa" = ["<64 hex: the Executor's Ed25519 public key>"]
```

## What the application sees

Every direct-mode governed result carries `contract_version: "nomos-plugin/v1"`, `status`, `execution_status`, `evidence_status`, and
`evidence_id` when a record was stored; denials add `council` (the full response). The host alone also gets
`{"nomos": {...}}`: decision, votes, the submitted command or structured operation, citations, and timings. All outcomes:
[04 · outcomes](docs/architecture/04-outcomes.md).

## Optional native CLI governance

A dedicated worker captures proposals and a separately supervised broker holds Council credentials,
claims and observation records. Select the cooperative profile for the installed CLI and its supported
tool inventory. See the [native workflow and harness coverage](#native-cli-mode-for-claude-code-and-codex).

The [Claude container example](examples/claude-container/README.md) starts stock Claude with its normal tool inventory and local permission prompts. By default, Relay guards every offered local tool, including newly discovered tools. An operator can select exact tool names with the container launcher’s `--guard-tools Bash,Edit,Write` option. With that selection Claude can still use Read and its other tools under its own permissions. Only Bash, Edit and Write go through the Council and can produce certified tool results. The model adds intent and selects any certified evidence; the operator types ordinary requests. A Council approval lets Claude continue its own permission check. If the individual outcome is missing, the broker can close the exact claim as indeterminate when Claude reports the completed batch or sends a matching structured error result on its next request. It issues no certificate for that outcome. See the [Claude observer and permission lifecycle](docs/native-governance-integrator.md#stock-claude-tool-discovery-and-native-permissions).

Enforced profiles refuse activation. Native OpenAI Responses streaming requires a patched
Relay 0.11.2 binary. Before launch the operator must verify the binary and route, run
gateway and worker canaries, and establish native path coverage and Council acceptance.
See the [operator guide](docs/native-governance-integrator.md) and
[compatibility build instructions](docs/native-relay-compatibility.md).

## Requirements and limits

- The worker SDK and test host/CLI are pinned to NeMo Relay 0.11.2. The bundle manifest declares
  `>=0.11.2,<0.12` and the package requires Python 3.11+. Direct-mode catalog targets are
  Linux x86-64, Linux ARM64 and macOS ARM64. The experimental native route requires Linux.
- Direct-mode evidence lives in worker memory and expires when the worker exits. Native mode uses a
  separate in-memory broker and protected operator files.
- Guarded calls are sequential within a conversation. Different conversations may run at once.
  The observed Claude wrapper binds the turn token internally. Other profiles require the model
  to return it. Every guarded call requires a live binding.
- Structured local tools require the paired Nomos structured-operation API. Existing command tools continue to use
  the v1 command contract unchanged.
- The v2 path verifies the Council signature over the original payload bytes and rechecks the exact operation and
  argument digest before calling the application tool. Verifiers must not reserialize the signed payload.
  `nomos-json-v1` uses Python's numeric JSON encoding (including `1.0` and exact integers up to
  640 decimal digits per integer, excluding the sign),
  not RFC 8785/JCS. The paired clients are Python; other-language clients must reproduce this encoding.
  Its nonce claim is currently worker-local and is lost on
  restart; durable cross-worker consumption is intentionally deferred to Nomos's `council_consume_writ` API.
- A configured static `tool_call.subject` assumes one subject per worker activation. A shared multi-user host needs
  a future authenticated Relay caller-identity channel before enabling structured authorization.
- See [Limits and open items](docs/architecture/10-limits-and-open-items.md).

## Development

| Path | Holds |
|---|---|
| [`nemo_relay_nomos/`](nemo_relay_nomos/) | the package; [`worker.py`](nemo_relay_nomos/worker.py) is the manifest's artifact and entry point |
| [`relay-plugin.toml`](relay-plugin.toml) | the Relay manifest; this directory is the bundle root |
| [`tests/`](tests/) | implementation, security, installed-worker, end-to-end and opt-in live tests; [`tests/qa/`](tests/qa/) is the independent spec suite |
| [`docs/`](docs/) | architecture pages (rendered from [`docs/build/`](docs/build/)), findings, the security audit, an upstream patch |
| [`catalog/nomos-plugin/`](catalog/nomos-plugin/) | the entry for the NeMo-Relay-Plugins catalog (remote variant) |
| [`scripts/`](scripts/) | the test runner, the offline wheelhouse, the repository checks pre-commit runs |
| `../..` (Nomos) | this integration lives in Nomos's `integrations/nemo-relay`; the tests use the enclosing Nomos's own signer and certified-evidence validator |

```sh
make sync        # .venv from uv.lock (Python 3.11+, uv)
make test        # every offline tier, branch coverage of nemo_relay_nomos, fails under the floor in pyproject.toml
make lint        # every pre-commit hook of this integration over its files
make docs        # redraw docs/figures, re-render docs/architecture
make build       # sdist and wheel into dist/
```

`make test` installs the bundle through the real Relay CLI (`nemo-relay-cli-bin==0.11.2` from the test group), offline
from a wheelhouse it builds on first use ([`scripts/wheelhouse.sh`](scripts/wheelhouse.sh)). The end-to-end tier uses
the enclosing Nomos (`NOMOS_TEST_NOMOS_SOURCE` points it elsewhere). `scripts/test.sh -k <expr>` runs a subset without the coverage floor;
`NOMOS_TEST_SLOW=1` adds a 35 s slow-Council test; `NOMOS_TEST_LIVE_CONFIG=<operator config> make test-live` runs
the live tier against a real Council and Executor. The tiers, and what each one simulates: [testing](docs/architecture/09-testing.md).

For the bounded local Kind checks, point the live config at loopback port forwards for the Monitor
and Executor and pin both signing keys. The fixture sends read-only echo requests. It checks the
Council key, signed execution, two overlapping approvals, and citation of a real Executor receipt
through the installed Relay worker. Each measured phase reports elapsed time and fails at the
configured `connection.timeout_s` deadline.

```sh
NOMOS_TEST_LIVE_CONFIG=/path/to/operator-config.json scripts/test.sh tests/test_live_kind.py -s
```
How to change things: [`CONTRIBUTING.md`](CONTRIBUTING.md).
