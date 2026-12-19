<!--
SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
-->

# `nemo_relay_nomos`: physical design

The ordinary authorization path below uses Council and native request
correlation. An optional, default-off
[host-verified human-approval prototype](docs/host-human-approval.md) instead
accepts an explicitly trusted host assertion for exact local operations. It
requires a verified Council-signed Writ before downstream middleware. Council
authenticates the attesting account, requires `host_approval:attest` and rechecks
current policy. The execution-context transport comes from Relay #1826; the
matching core and worker versions are required. When runtime facts are supplied,
the Writ signs the full normalized context and the worker must compare it with
the context held for execution before nonce consumption or dispatch.

An application's saved host approval may refer to a Nomos review that requested
human approval. The worker must forward the exact decision ID and approval
origin with that assertion, include those fields in replay matching, and
verify their equality in the signed Council authorization basis. All host
approval proofs use version 2 and name the approval origin. See
[Carry the approval request into replay](docs/host-human-approval.md#carry-the-approval-request-into-replay).

The contract the implementation and the QA suite are both held to. **must**, **never** and **always** mark a
promise, and every promise has a test. Code: [`nemo_relay_nomos/`](nemo_relay_nomos/).

## Requirements

**Hook shorthand:** H1 is the retired request-only interceptor. **H2: LLM execution interceptor** captures
an immutable snapshot before invoking the model, then binds completed response tool-call IDs. H3 retrieves
that snapshot when authorizing tool execution. H2 comprises `correlate-request` (unary) and `correlate-stream`
(streaming); these are documentation labels, not renamed Relay APIs or callback registrations.

An operator installs this worker plugin in NeMo Relay and adds a `nomos.council` entry to `plugins.toml`.
Applications route model execution and tool execution through Relay and preserve native Agent ownership
and provider tool-call IDs. The worker governs a configurable set of those tools:

1. A configurable set of **guarded** tools: all (`*`), an allow-list, or everything except a deny-list.
2. On each model request, guarded tool schemas gain a required `nomos` intent object. The request also
   carries an optional **catalog** of evidence the model may cite when evidence is kept (requirement 6):
   tool name and arguments only, never output. No correlation token is sent to the model.
3. On each guarded tool call, the plugin strips `nomos` and builds a Council intent. Cited evidence goes to
   the Council only as `certified_evidence`: Executor-signed originals, and results and Council decisions the
   plugin certified ([certified plugin records](#certified-council-decisions)). Nothing is asserted `evidence`.
   The plugin then submits the intent.
4. On a **writ**, the default handler validates it, claims it, and dispatches to the tool's configured
   executor. A custom handler can be configured: the fields and interface exist, but no loader yet.
5. On a **denial**, the full Council response is returned from `tools.execute`.
6. With an operator-configured `signing_key`, **every** response is stored as evidence with signer identity,
   timestamp and a signed content hash. Evidence must be signed, and the plugin never generates a key: without
   `signing_key` it keeps **no evidence**. No record is stored (the turn bookkeeping is, and with
   [`tool_definitions`](#observed-tool-definitions) on so are tool lists), model requests offer no catalog and no
   `evidence` field, and observations go to the Council as labeled unsigned `context`. Evidence lives in the worker's memory and lasts as long as the worker: no storage is
   presumed.
7. Every configuration string can be a literal, an environment reference or a file reference. Encrypted
   values are accepted by the schema and rejected at resolution with a TODO diagnostic.
8. One worker serves multiple native Agent scopes. Agent UUIDs isolate evidence, request context and state.
   Each completed provider response binds its call IDs to its own immutable request snapshot; H3 resolves
   `(Agent UUID, tool_call_id)`. Missing, expired or ambiguous association must refuse rather than guess.
9. Streaming supports OpenAI chat chunks only: a built-in codec identity or an explicit operator format declaration
   is required. Bindings publish only after terminal tool-call completion, normal exhaustion and source cleanup.

This design describes direct mode. Claude Code and Codex have experimental native profiles,
disabled by default. Each uses a dedicated worker and a broker that owns permits and signed observations.
The worker binds the evidence policy at request open. A claimed tool's post-hook can publish a receipt ID
after the broker certifies the observation. A later catalog lookup filters transcript-visible IDs to eligible
records from that session. Authorization revalidates the model's explicit selections before submitting them.
See the [operator guide](docs/native-governance-integrator.md#how-the-model-discovers-and-cites-observations)
for the protocol and its limits.

**Constraints:** Relay worker SDK `nemo-relay-plugin==1.0.0` (`nvidia.nemo.relay.worker.v1`) · Nomos command-v1 and structured-tool-v2
wire contracts (writ, `ExecutionResult`, `council_authorize`) · guarded calls sequential within a conversation, concurrent across
conversations · POSIX only (`O_NOFOLLOW`) · no disk and no external service (SQLite `:memory:` in the worker).

## Components and levels

A component depends only on strictly lower levels; the graph is acyclic.

| Level | Module | Responsibility | Depends on | Sole adapter to |
|---|---|---|---|---|
| 1 | [`wire`](nemo_relay_nomos/wire.py) | canonical JSON, SHA-256, bounded text | — | — |
| 1 | [`values`](nemo_relay_nomos/values.py) | resolve config value references | — | process env, secret files |
| 1 | [`llm_request`](nemo_relay_nomos/llm_request.py) | intent schema, visible evidence IDs and optional catalog | — | — |
| 1 | [`native_context`](nemo_relay_nomos/native_context.py) | validate native scope identity and bounded provider call IDs | — | — |
| 2 | [`settings`](nemo_relay_nomos/settings.py) | typed, validated settings and the config JSON Schema | `values` | — |
| 2 | [`tool_call`](nemo_relay_nomos/tool_call.py) | canonical structured request plus the derived operation binding | `wire` | — |
| 2 | [`verify`](nemo_relay_nomos/verify.py) | strict writ and executor-evidence verification against pinned trust | `wire` | — |
| 2 | [`signing`](nemo_relay_nomos/signing.py) | the plugin's Ed25519 identity | `wire` | — |
| 3 | [`nomos_client`](nemo_relay_nomos/nomos_client.py) | `council_authorize` and, opt-in, `council_get_public_key` (MCP), `POST /execute` (HTTP) | `settings`, `wire` | Council, Executor |
| 3 | [`records`](nemo_relay_nomos/records.py) | build records; decide how each is cited | `wire`, `signing`, `verify` | — |
| 4 | [`repository`](nemo_relay_nomos/repository.py) | conversations, turns, journal, records, writ claims | `wire`, `records`, `settings` | SQLite `:memory:` |
| 5 | [`writs`](nemo_relay_nomos/writs.py) | writ handler, claimers, executors | `verify`, `repository`, `nomos_client`, `settings`, `records` | — |
| 6 | [`plugin`](nemo_relay_nomos/plugin.py) | the Relay worker: H2 and H3 | all of the above | Relay worker SDK |
| 7 | [`worker`](nemo_relay_nomos/worker.py) | process entrypoint (`serve_plugin`) | `plugin` | Relay worker SDK |

## Connections and the data that crosses them

Six of the [eight connections](docs/architecture/README.md#the-picture-five-places-eight-connections), each
owned by exactly one module (see Insulation).

![Connection map C1–C8](docs/figures/connections.png)

| | Owning module | In | Out |
|---|---|---|---|
| **C3** Relay host ⇄ worker | `plugin` (`worker` starts it) | H2: request, native scope, codecs and continuation; H3: `ctx.tool_name`, `ctx.args` (with `nomos`), `ctx.tool_call_id`, and `next_` | H2: schema/catalog edit and unchanged response; H3: the model-visible response dict plus annotation `{"nomos": …}` |
| **C4** worker ⇄ Council | `nomos_client.McpCouncil` | an `AuthorizeOutput` dict: `status`, `decision_id`, `council_members`, `chairman`; on approval also `writ` (base64) and `writ_id`; otherwise `error`, `guidance`, `missing_permissions`, `retryable` | `council_authorize(**fields)`, fields below |
| **C5** worker ⇄ Executor | `nomos_client.HttpExecutor` | an `ExecutionResult` with Ed25519 `evidence`, read with a byte bound | `POST /execute {"writ": <base64, unchanged>}`, header `X-Agent-ID` |
| **C6** worker ⇄ its in-memory store | `repository.EvidenceStore` | records, journal rows, claims, turns, conversations | the same |
| **C7** worker ⇄ secret files | `values` | the file's text (≤ 64 KiB, UTF-8) | — |
| **C8** Relay CLI ⇄ bundle | (Relay) | — | — |

**Where each `council_authorize` field comes from.** Observed and asserted fields never mix: the model's intent
cannot change what is authorized.

| Field | Source | Kind |
|---|---|---|
| `agent_id`, `council_id` | `settings.connection` (configuration) | observed |
| `command`, `working_directory` | `nomos_http` only: configured working directory plus the configured command argument | observed |
| `tool_call` | local tools only: schema version, observed tool name, exact business-argument object and configured opaque subject; Nomos derives the digest | observed except operator-supplied subject |
| `context` | `tool=<name>` for `nomos_http` calls; without a signer, the bounded user request of the call's own turn, labeled unsigned (a truncation marker says when H1 shortened it), and with [`tool_definitions`](#observed-tool-definitions) on the unsigned tool-definitions observation. With a signer both travel only as certified evidence | observed |
| `description`, `justification`, `target_resource`, `blast_radius` | `ctx.args["nomos"]` | asserted |
| `certified_evidence` | cited records, each as `records.citation()` gives it (C6): a certified `executor_result`'s `content`, whole; a `local_result`'s, `council_denial`'s or `council_error`'s `certified_result` | signed by the Executor, or certified by the plugin with `signing_key` |
| `evidence` | always `[]`: nothing is sent as asserted | — |
| `certified_evidence` (after selected citations) | the call’s own bounded user request, automatically with `signing_key` | host-provided observation signed by the plugin; not human identity or resource authority |
| `certified_evidence` (last item, only with a signer and [`tool_definitions`](#observed-tool-definitions) on) | the tool definitions H2 captured for the originating request (`tool_lists`), as an `ExecutionResult` | observed by the plugin, signed with `signing_key`; certified once the operator registers that key as a trusted executor |

Captured data at every step: [How data moves through one call](docs/architecture/README.md#how-data-moves-through-one-call).

## The evidence store

One SQLite `:memory:` database lives inside each worker process. Relay 1.0 can replace a dead worker
within the same activation. The replacement starts with an empty store. Old model proposals lose their
request bindings, and older evidence IDs read `evidence_not_found`. Fresh model proposals can be
reviewed normally when the replacement is ready.

The worker loses its local journal and nonce claims on restart. The Council Service keeps its
durable host-approval claims in shared storage, so the same approval cannot get a second Writ.
If Council reports that an approval was consumed, the worker returns
`host_approval_replayed` without dispatching. This attempt is `not_executed`.
The original outcome is `unknown` unless known from the local journal. When
Council provides a usable audit reference, the worker preserves it as
`prior_decision_id` for reconciliation.

Records are kept only with a [`signing_key`](#the-plugins-signing-key). Every table except
`writ_claims` and `tool_lists` is per [conversation](#conversations-sharing-one-worker).
A tool list is stored once and charged to each conversation whose turns keep it.

| Table | Columns | Written by | Read by |
|---|---|---|---|
| `conversations` | `id` (native Agent UUID, host only), `created`, `denials`, `blocked` | `open_native_turn`, `set_denials`, `finish` | `begin` (blocked), `denials` |
| `turns` | `token` (`rq_…`, internal only), `conversation`, `citable` (JSON list of conversation ids), `user_request` (≤ 800 chars), `user_request_truncated`, `created`, `expires`, `tools_sha256` (NULL unless `tool_definitions` is on), `tools_kept` | `open_native_turn` | `turn` (H3) |
| `tool_lists` | `sha256` (of `tools`), `tools` (the request's canonical `tools` array): one row per distinct list, kept only within `max_citation_bytes` and the storage quota, removed when no live turn keeps it | `open_native_turn` | `tool_list` (H3), `_check_quota` |
| `records` | `seq` (catalog order), `id` (`ev_…`), `conversation` (NULL for a refusal before the call named a live turn), `kind`, `status` (= `evidence_status`), `created`, `expires` (`created + retention_seconds`), `record` (canonical JSON), `digest` (SHA-256 of `record`), `citation` | `put` (refusals before the journal), `finish` (every other outcome), `mark_citations` | `get` (citations), `catalog` (H2) |
| `calls` | `conversation` and `id` (= `tool_call_id`) together are the key, `request_hash` (SHA-256 of the tool, arguments and validated runtime context when supplied), `state`, `outcome` (the returned response), `digest`, `created` | `begin`, `dispatch`, `finish` | `completed_outcome` and `begin` |
| `native_calls` | `(conversation, id)` primary key, internal snapshot `token`, proposed `name`, `ambiguous` | `bind_native_calls` | `native_turn` |
| `writ_claims` | `nonce`, `writ_id`, `claimed` | `claim_writ` | `claim_writ` |

**Retention** (the worker may live for weeks; nothing grows without bound):

| Row | Dropped |
|---|---|
| request snapshot / native binding | after `retention_seconds`. The worker rejects new snapshots above the Agent's share or the worker-wide cap and preserves admitted snapshots until expiry |
| record | content at expiry; the id tombstone one retention period later |
| completed call | one retention period after it began (so `max_invocations` is per retention window) |
| conversation | when no live turn names it and it has no unfinished call |
| writ claim | never (worker lifetime) |

**Transactions.** A call that reaches the Council writes three, each before the next network call or exposure
(atomic within the worker, not beyond it):

| | Call | State after | Before |
|---|---|---|---|
| T1 | `begin` | `calls.state = authorizing`, quota reserved | C4 |
| T2 | `claim_writ`, then `dispatch` | nonce claimed; `calls.state = dispatching` | C5 (or `next_` for `local`) |
| T3 | `finish` | record inserted; `calls.state = complete` with the outcome; the conversation `blocked` if the outcome is unknown | the response returns over C3 |

A refusal before T1 uses `put` alone; a denial, Council error or later refusal skips T2. Recovery: `begin` below.
Captured rows and crash points: [07 · storage and recovery](docs/architecture/07-storage-and-recovery.md).

## Conversations sharing one worker

A conversation is a host-owned native Agent UUID, not an identity inferred from messages. The nearest application
Agent scope (excluding the implicit root alone) must be present in authenticated worker callbacks. A UUID is not
an authenticated user account or a durable chat identity. Copying another Agent's transcript cannot import its
history, citable evidence, denial count or blocked state.

Each H2 LLM execution interceptor captures its own request before awaiting `next_.call`. The unary callback uses the
host response codec to extract completed proposal IDs; the streaming callback collects bounded OpenAI-chat
ID/name fragments. Only a successfully completed response publishes bindings. No callback uses a process-wide
"latest request" pointer. Several calls from one response share one snapshot, and out-of-order responses remain
separate.

`(Agent UUID, tool_call_id)` resolves to exactly one live request snapshot. A reused ID from another response in
the same Agent invalidates the old binding and fails publication. Different Agents may reuse the same ID. H3
reviews its actual operation: a stored model-facing wrapper name is provenance, not authorization of a leaf tool.
An exact retry by the same authenticated Agent can recover a completed result within journal retention even if
the origin expired or became ambiguous. An unfinished entry still reports whether authorization was interrupted
or the execution outcome is unknown. New authorization requires a live origin. Journal recovery makes no Council
request and invokes no tool.

Text-only responses publish no bindings and do not fail because their snapshot expired or evidence capacity
is full. Nonempty binding publication enforces its own global/per-Agent count caps and shared storage-byte
budgets, retaining reservations for already in-flight results. It does not apply evidence/journal admission
count limits or reserve a future guarded result. H3 still checks those admission limits before asking Council.

An ordinary retry of a model proposal needs its original Agent UUID, tool-call ID, and live request binding.
A new Agent or a replacement worker refuses an old proposal whose binding it cannot recover.
The separate host-approval path uses the host's verified approval assertion and the Council Service's
durable claim. Separate Agent lifetimes keep separate evidence, even for the same human or chat.
Static `tool_call.subject` retains its single-subject assumption.

The model intent schema contains four required business fields, optional evidence with a signing key, and no
`turn`. Extra fields are refused. No legacy model-turn mode, token-copy note, transcript-token merge or token
supersession remains. `Turn` and the `turns` table retain their internal storage names; their `rq_` keys never
cross the model boundary.

See [the migration guide](docs/native-correlation.md) for before/after examples, the streaming format declaration,
privacy and replay limits. Tests: `test_native_correlation.py`, `test_native_context.py`,
`test_native_installed_worker.py`, plus the native-Agent QA repository and orchestration suite.

## The plugin's signing key

Evidence is worth keeping only if signed, and the plugin signs only with an operator-configured `signing_key`
(normally a `{"file": …}` reference). It never generates one: nobody could verify a per-activation key. So the key
decides whether evidence exists at all:

| | `signing_key` set | not set (the default) |
|---|---|---|
| Records | every response is stored, signed (receipt; plugin records also carry the plugin's signature) | **none**: no record is stored |
| `tool_definitions` on | the item is certified with the key; tool lists are kept in memory | sent as labeled unsigned `context`, cut at 4000 characters (`nomos.config.tool_definitions_unsigned` warning); tool lists are kept in memory |
| H1: the `nomos` schema | `NOMOS_FIELD`, with `evidence` | `NOMOS_FIELD_WITHOUT_EVIDENCE`: no `evidence` property |
| H1: the Nomos message | the turn line, then the catalog | the turn line only |
| H3: an intent with `evidence` | citations resolved and sent to the Council | `missing_intent` ("unexpected field 'evidence'"); the Council is not called |
| H3: responses | `evidence_id` and the record's `evidence_status` | no `evidence_id`; `evidence_status` is `locally_verified` for a verified Executor result, `invalid` for one that failed, `unavailable` otherwise |
| Executor results | verified against the pinned keys, then stored as certified | verified the same way before any output is returned; a failure is still withheld (`evidence_invalid`) and blocks the conversation |
| `validate()` | — | a WARNING, `nomos.config.evidence_disabled` |

Unchanged by the key: turns and conversations, the call journal, writ verification and claims, quotas.

Tests: every `test_without_a_signing_key_*` in [`tests/`](tests/) and [`tests/qa/`](tests/qa/) (installed worker
included), plus the `llm_request` tests of `nomos_field(False)`.

## Public interfaces

### `wire`
- `canonical(obj: Any) -> bytes`: sorted keys, `(",", ":")` separators, `allow_nan=False`, UTF-8. It must
  raise `ValueError` on NaN or infinity.
- `sha256_hex(data: str | bytes) -> str`: a string is encoded as UTF-8 first.
- `bounded(text: str, limit: int) -> str`: returns `text` unchanged if `len(text) <= limit`. Otherwise
  returns the first `limit` characters plus `"…[truncated N chars]"`.

### `values`
- `class ConfigReferenceError(ValueError)` with attributes `field: str` and `message: str`.
- `is_reference(value: Any) -> bool`: true only for a dict with exactly one of these key sets:
  `{"value"}`, `{"env"}`, `{"file"}`, `{"encrypted", "key_env"}`, `{"encrypted", "key_file"}`.
- `resolve(value: Any, *, field: str, environ: Mapping[str, str] | None = None) -> Any`:
  - A non-reference is returned unchanged.
  - `{"value": x}` → `x`.
  - `{"env": "NAME"}` → `environ["NAME"]`. A missing or empty variable must raise `ConfigReferenceError` whose
    message names the variable. The message must say that managed Relay workers start with a minimal
    environment.
  - `{"file": "/abs"}` → the file's text with one trailing newline stripped. The path must be absolute and a
    regular file, never a symlink. It must be owned by the current uid with no group or other permission
    bits (`0600` or `0400`) and must be at most 64 KiB. Otherwise raise `ConfigReferenceError`.
  - `{"encrypted": …, "key_env"|"key_file": …}` must always raise `ConfigReferenceError` with a message
    containing `"not supported yet"`.
  - The message of `ConfigReferenceError` must never contain a resolved secret value.
- `resolve_tree(config: Any, *, environ=None, path: str = "") -> Any`: resolves every reference anywhere in
  a JSON tree. `field` is the dotted path, e.g. `connection.auth_token`. It never mutates its input.

### `llm_request`

- `INTENT_FIELDS`: description, justification, target_resource, blast_radius; nonblank strings, at most 4096 chars.
- `NOMOS_FIELD` requires those four fields; optional `evidence` allows up to 20 unique `ev_` IDs. Additional
  properties, including `turn`, are refused. Without a signing key, `NOMOS_FIELD_WITHOUT_EVIDENCE` omits evidence.
- `nomos_field(evidence, citations=MAX_CITATIONS)` lowers the citation limit to 19 with observed definitions.
- `inject_intent(tools, guarded, field)` copies guarded function schemas, appends required `nomos`, is idempotent,
  and never mutates inputs. Schemas contain no per-request identity and remain cache-stable.
- `intent_problems` validates the intent; `teach_nomos` explains business fields without a tracking instruction.
- `visible_evidence_ids(messages)` reads unique candidate evidence IDs in appearance order. Native Agent
  ownership, not text, decides whether they are citable.
- `render_message(entries)` returns an empty string without entries. Otherwise it emits `CATALOG_HEADER` and one
  line per entry: ID, tool, outcome, trust label and escaped compact business arguments; never tool output.
- `append_message(request, annotated, text)` never mutates inputs. It appends catalog text to Anthropic
  instructions, OpenAI Responses developer messages, or chat system messages as selected by the host codec.

### `native_context`

- Validate 1–128 unique canonical scope UUIDs and require an application Agent after the implicit root by default.
  The opt-in `correlation.allow_single_agent_root` accepts exactly one Agent-labelled root as an operator assertion
  that the host preserved the genuine application UUID. The worker cannot distinguish synthetic non-Agent
  provenance in that shape. See [compatibility contract](docs/native-correlation.md#temporary-compatibility-for-a-reconstructed-agent-root).
- Unary proposals use the host response codec. IDs are unique per response, 1–256 characters; names 1–128.
- `ChatStreamCalls` supports OpenAI chat chunks, including fragmented names, argument fragments and usage-only
  chunks. It retains only bounded IDs/names. Each tool-call choice must terminate with `finish_reason=tool_calls`.
- Duplicate IDs, changing IDs, deltas after terminal completion, malformed shapes and excess calls refuse.
  Cancellation, source failure or cleanup failure must publish no bindings for that response.

### `settings`
- `SCHEMA: dict`: the JSON Schema of the raw config. Every string, number and boolean leaf (and every array item) also accepts a
  value reference. The file `config.schema.json` must equal `json.dumps(SCHEMA, indent=2) + "\n"`.
- `diagnostics(raw: dict, *, environ=None) -> list[Diagnostic]`: schema errors on the raw config, then
  resolution errors, then semantic errors. `Diagnostic` is a `(field: str, message: str)` named tuple. Empty
  means valid.
- `Settings.from_config(raw: dict, *, environ=None) -> Settings`: raises `SettingsError(diagnostics)` when
  `diagnostics` is non-empty.

**Settings fields** (defaults in parentheses):
- `connection: Connection`:
  - `mcp_url` ("http://127.0.0.1:9900/mcp"), `executor_url` ("http://127.0.0.1:9907")
  - `agent_id` (required), `council_id` (required)
  - `auth_token` ("") for the HTTP bearer header
  - `working_directory` ("/workspace"), `timeout_s` (180.0)
- `guard: Guard(include=("run_shell",), exclude=())`. `Guard.matches(name) -> bool` is true when `name`
  matches an include glob (`fnmatchcase`) and no exclude glob. The reserved prefix `nomos_` is never guarded.
- `tools: dict[str, ToolPolicy]`; `ToolPolicy(executor: "nomos_http"|"local", command_argument: str|None)`.
  Default `{"run_shell": ToolPolicy("nomos_http", "command")}`. `Settings.policy(name) -> ToolPolicy`
  returns the configured policy, or `ToolPolicy(default_executor, None)`.
- `default_executor` ("local")
- `tool_call: ToolCallSettings(subject=None)`: an operator-derived opaque subject required by local tools;
  static configuration is suitable only for one subject per activation. Control characters (C0/DEL) and
  Unicode line/paragraph separators are rejected.
- `writ_handler: WritHandlerSettings(kind="default", claim="auto", entrypoint=None, options={})`.
  `kind ∈ {"default","custom"}`; `claim ∈ {"auto","executor","local_ledger","council"}`.
- `max_denials` (3)
- `catalog: CatalogSettings(enabled=True, max_entries=20, max_argument_chars=400)`
- `tool_definitions` ("off"; `"off"|"called"|"all"`): see [Observed tool definitions](#observed-tool-definitions)
- `session: Session(id)`: the `session` object and its `id` are optional; a missing id becomes
  `"activation-" + 12 random hex`
- `signing_key: str | None` (64 hex characters, a raw Ed25519 seed; None means the plugin keeps no evidence; no
  key is ever generated)
- `trust: Trust(policy_version, valid_until, executors: dict[str, list[str]], council_public_key_hex: str | None,
  council_public_key_source: "pinned"|"council" = "pinned")`. With `"council"` the key is None until the first
  guarded call fetches it (H3 step 5). The `executors` map is required but may be empty for local-only
  execution. It must be nonempty if any configured tool or `default_executor` uses `"nomos_http"`.
  Omitting `tools` retains the built-in HTTP `run_shell` policy, so it also requires Executor trust keys.
  For local-only execution, explicitly configure local tool policies (or `tools = {}` with the local
  default) and supply an empty executor trust map. Each configured Executor still requires a nonempty
  list of valid public keys; an empty map does not trust any remote Executor evidence or relax Council
  authorization checks for local calls.
- `limits: Limits(max_result_bytes=2 MiB, max_storage_bytes=64 MiB, max_records=1000,
  max_invocations=10000, retention_seconds=3600, max_citation_bytes=4 MiB, max_output_chars=65536,
  conversation_share_percent=25)`. Each conversation may use at most `conversation_share_percent` of each of
  `max_records`, `max_invocations` and `max_storage_bytes`, inside the store-wide caps.

**Semantic errors** (diagnostics):
- an empty `trust.executors` map when any configured tool or `default_executor` uses `"nomos_http"`,
  including the built-in HTTP `run_shell` policy when `tools` is omitted;
- a `nomos_http` tool without `command_argument`;
- a configured local tool without `tool_call.subject` or with `command_argument`; a guarded tool that can
  fall back to `default_executor="local"` also requires the subject. Glob includes conservatively require
  it unless the same glob (or `*`) is excluded, because the tool map cannot enumerate future matching tools;
- `writ_handler.kind == "custom"`, with the message "custom writ handlers are not implemented yet";
- `writ_handler.claim == "council"`, with a message that the pinned Nomos has no claim API;
- `claim == "executor"` for a `local` tool;
- an expired `trust.valid_until`;
- `council_public_key_source = "pinned"` without `council_public_key_hex`, or `"council"` with it;
- `council_public_key_source = "council"` when `connection.mcp_url` is plain `http://` to a non-loopback host,
  whatever `allow_insecure_http` says (a key fetched in clear can be supplied by anyone on the path);
- `max_storage_bytes` too small for one result within one conversation's share. Direct mode also reserves
  space for one live tool-call binding before applying the share percentage.

### `verify`
- `EvidenceError(ValueError)`
- `check_trust(trust: dict, now=None) -> None`
- `decode_writ(encoded: str) -> dict`
- `decode_tool_call_writ(encoded: str) -> dict`: strict v2 envelope decoding; duplicate and unknown fields fail.
- `verify_writ(writ, trust, *, agent_id, council_id, command, working_directory, writ_id, dispatch=False,
  now=None) -> None`
- `verify_tool_call_writ(...) -> dict`: verifies the signature over the original decoded payload bytes, then
  parses and binds agent, Council, response writ id, exact operation, validity interval and freshness.
- `verify_executor_evidence(result, writ, trust, *, agent_id, council_id, now=None) -> None`

Each raises `EvidenceError` with a stable reason code. They never trust a key that is not in `trust`.

### `signing`
- `class PluginSigner`:
  - `__init__(seed: bytes)` (32 bytes)
  - `identity -> dict`: `{"type":"plugin","id":"nomos.council","public_key_hex","key_fingerprint"}`, where
    the fingerprint is the SHA-256 of the raw public key.
  - `sign(content_sha256: str, *, evidence_id: str, created_at: float, record_sha256: str | None = None) -> dict`:
    returns
    `{"algorithm":"ed25519","signed":{"evidence_id","content_sha256","created_at"},"value": hex}`, signed over
    `canonical(signed)`.
  - `executor_id -> str`: `nomos-relay-plugin:<first 16 hex of the fingerprint>`, the trusted-executor id the
    operator registers the key under.
  - `certify(stdout: str, *, command: str, agent_id: str, council_id: str, request_id: str, success: bool = True,
    error: str | None = None, writ: dict | None = None) -> dict`: a Nomos `ExecutionResult` with `stdout` and an
    `evidence` payload this key signs, field for field Nomos's `ExecutionEvidencePayload` (same canonical bytes),
    `verification_stage: "observed"`. `writ` (a verified v2 writ payload) fills `writ_id`, `intent_hash` and
    `nonce`; without one they are empty. Used for the [observed tool definitions](#observed-tool-definitions) (not
    stored), [local results](#certified-local-results) and [Council decisions](#certified-council-decisions)
    (stored as the record's `certified_result`).
- `verify_plugin_signature(public_key_hex: str, signature: dict) -> bool`: never raises.
- `generate_seed() -> bytes`

### `nomos_client`
- `Council` Protocol: `async authorize(**fields) -> dict`; `async public_key(council_id) -> dict` (Nomos
  `PublicKeyOutput`: `council_id`, `public_key_hex`, `fingerprint`, `key_id`, `error`), used only with
  `council_public_key_source = "council"`. `McpCouncil(connection)` implements both over MCP
  (`council_authorize`, `council_get_public_key`).
- `Executor` Protocol: `async execute(writ: str, agent_id: str) -> dict`. `HttpExecutor(connection,
  max_response_bytes)` implements it.
- These are the only code that performs network I/O to Nomos.

### `records`
- `KINDS = ("executor_result","local_result","council_denial","council_error","execution_unknown","plugin_refusal")`
- `response(status, *, execution="not_executed", evidence="unavailable", **fields) -> dict` — the model-visible result envelope (`contract_version`, `status`, `execution_status`, `evidence_status`, fields).
- `executor_record(*, evidence_id, tool_name, tool_call_id, arguments, result, writ, verified: bool,
  verification_error: str|None, receipt_signer: PluginSigner, policy_version, now) -> dict`
- `plugin_record(*, evidence_id, kind, tool_name, tool_call_id, arguments, content: dict, signer:
  PluginSigner, decision_id=None, writ_id=None, certified_result=None, now) -> dict`: with `certified_result`
  (only for `local_result`, `council_denial` and `council_error`; `ValueError` for another kind) the record is
  certified and carries it; without one it is plugin-signed and not certified. The plugin always passes one for
  those three kinds.
- `executor_signer(result) -> dict`: the Executor's `{type, id, key_fingerprint, public_key_hex}` from its evidence.

**Every record has these keys:**
- `evidence_id`, `kind`, `tool_name`, `tool_call_id`
- `arguments` (without `nomos`), `arguments_sha256`
- `created_at`
- `content`, `content_sha256` = `sha256_hex(canonical(content))`
- `signer`: `{type, id, key_fingerprint, public_key_hex}`
- `signature`
- `receipt`: the plugin signature over `content_sha256`
- `certified: bool`
- `evidence_status`: `locally_verified` | `invalid` | `plugin_signed` | `plugin_certified` (a certified local
  result or Council decision, which also carries `certified_result`: see
  [Certified local results](#certified-local-results) and [Certified Council decisions](#certified-council-decisions))
- `writ_id`, `decision_id`, `policy_version`

**Executor records:**
- `content` is the original `ExecutionResult`.
- `signer.type == "executor"`, with the executor's id and key.
- `signature` is the executor's evidence signature.
- `certified` is true only when `verified`.

**Plugin records:**
- `signer` is the plugin identity.
- `signature` equals `receipt` without its `signer` field (the receipt is `{signer, algorithm, signed, value}`).
- `local_result`, `council_denial` and `council_error` records are certified: `certified` is true,
  `evidence_status` is `plugin_certified`, and the record carries the `certified_result`.
- `plugin_refusal` and `execution_unknown` records are not: `certified` is false, `evidence_status` is
  `plugin_signed`, and they can never be cited.

**Functions:**
- `catalog_entry(record, max_argument_chars) -> CatalogEntry`
- `citation(record) -> dict | None`: what a citation of the record sends as `certified_evidence`:
  - the original `ExecutionResult` for a certified executor record;
  - the `certified_result` for a certified plugin record;
  - otherwise `None`: the record cannot be cited.
- `integrity_ok(record, expected_public_key_hex=None) -> bool`: recomputes `content_sha256` and checks the receipt, and when a key is given, that the receipt is signed by the plugin's own key. Never raises.

### `repository`
- `EvidenceStore(owner: tuple[str,str,str], limits: Limits)`: a new, empty in-memory database. It touches no
  file.
  - `db`: its `sqlite3.Connection` to `:memory:`, the only copy of the data (exposed for inspection and tests).
- `Turn` (frozen dataclass): `token`, `conversation`, `citable: frozenset[str]` (conversations whose evidence
  this turn may cite), `user_request`, `user_request_truncated: bool`, `tools_sha256: str | None` (the request's tool list, with
  `tool_definitions` on), `tools_kept: bool` (whether that list was admitted for this conversation).
- `open_native_turn(agent, user_request, tools=None, *, user_request_truncated=False)` captures one immutable
  request in the native Agent's conversation. It may cite only that Agent's evidence. It never merges transcripts.
- `bind_native_calls(snapshot, calls)` atomically publishes completed provider IDs; collisions mark the previous
  binding ambiguous and refuse. Count and byte quotas are enforced globally and per Agent.
- `native_turn(agent, call_id)` resolves a live origin, returns None when missing/expired, raises on ambiguity.
- `recover_outcome(conversation, call_id, request_hash)` checks the exact request hash before reading a retained
  completed result (with its digest) or reporting an unfinished attempt. It never opens a journal entry.
- `turn(token)` reads an internal snapshot by its `rq_` database key, never a value supplied by the model.
- `tool_list(sha256: str) -> list | None`: a kept tool list by its digest; None when none is kept.
- `denials(conversation) -> int`, `set_denials(conversation, count) -> None`.
- `begin(conversation, call_id: str, request_hash: str) -> dict | None`: reserves capacity.
  - Returns the stored outcome for a repeated id with the same hash in the same conversation. The same id in
    another conversation is a different call.
  - Raises `StoreError` for a conflict (`tool_call_id_conflict`), an unfinished id (`execution_unknown` or
    `authorization_interrupted`), a blocked conversation or one with a dispatching call
    (`session_requires_reconciliation`), or quota (`storage_quota_exceeded`, store-wide or the conversation's
    share).
- `dispatch(conversation, call_id) -> None`
- `finish(conversation, call_id, outcome: dict, record: dict | None = None) -> None`: stores the outcome and the
  record atomically. An outcome with `execution_status == "unknown"` blocks the Agent for the worker lifetime,
  including after its snapshots and completed journal entries expire.
- `put(record: dict, conversation: str | None = None) -> None`: stores a record outside a journaled call (H2
  never does this; H3 does it for refusals).
- `get(evidence_id, citable: frozenset[str] | None = None) -> dict`: raises `StoreError("evidence_not_found" |
  "evidence_expired" | "evidence_integrity_failure")`. With `citable`, a record of any other conversation is
  `evidence_not_found`, indistinguishable from an unknown id.
- `catalog(visible: list[str], citable: frozenset[str], limit: int) -> list[dict]`: only records whose id is in
  `visible` and whose conversation is in `citable`; newest first, unexpired, excluding `plugin_refusal`,
  `execution_unknown` and `evidence_status == "invalid"`.
- `claim_writ(writ_id: str, nonce: str) -> bool`: true the first time for a nonce, false afterwards.
  The claim lasts as long as the store.
- `mark_citations(ids, status)`: never downgrades `accepted`.
- `close() -> None`

### `writs`
- `WritCall` dataclass: `tool_name`, `tool_call_id`, `arguments` (without `nomos`), `command: str | None` (exactly
  what a v1 Council authorized), `policy`, `decision_writ_id: str | None` (the `writ_id` the Council reported),
  `conversation` (the journal the call belongs to), `next_: ToolCall | None = None` (runs the application's tool, for
  the local executor), `requested_at: float | None = None` (when the Council was asked; an older writ is a replayed
  approval), and `structured: StructuredToolCall | None = None` (the exact held v2 operation and its canonical
  argument bytes).
- `HandlerResult` dataclass: `response: dict` (model-visible), `record: dict | None` (None when the plugin has
  no signing key), `annotation: dict | None`.
- `WritHandler` Protocol: `async handle(call: WritCall, encoded_writ: str, writ: dict) -> HandlerResult`.
- `DefaultWritHandler(settings, store, executor: Executor, signer: PluginSigner)`. Its `handle` must:
  1. Command-v1 calls use `verify_writ(..., dispatch=True)`. Tool-call-v2 verifies the original signed payload
     against the held operation and re-canonicalizes callback arguments immediately before dispatch.
  2. Claim the writ. The plugin's own ledger (`store.claim_writ`) **always** records the nonce before dispatch,
     whatever `claim` says; for `nomos_http` the Executor also claims it. The writ must have been issued no more
     than 30 s before the Council was asked (`writ_not_fresh`).
     `local_ledger` uses `store.claim_writ`. A replayed nonce must be refused with status `writ_replayed`,
     and nothing runs.
  3. Dispatch:
     - `nomos_http` → `executor.execute`, then `verify_executor_evidence`. An unverifiable result is
       quarantined: an `invalid` record, `execution_status = "unknown"`, no output to the model.
     - `local` → `next_(arguments)`. The output goes into a `local_result` record.
- `load_writ_handler(settings, **deps) -> WritHandler`: returns `DefaultWritHandler` for `kind="default"`.
  For `kind="custom"` it must raise `NotImplementedError("custom writ handlers are not implemented yet")`.

### `plugin`
`NomosPlugin(council: Council | None = None, executor: Executor | None = None, store: EvidenceStore | None
= None, environ: Mapping | None = None)`. `plugin_id = "nomos.council"`.
- `validate(config) -> list[ConfigDiagnostic]`: errors from `settings.diagnostics`, plus non-blocking WARNING diagnostics from `settings.warnings` (secrets written inline instead of as file references). A valid config has no ERROR diagnostics.
- `register(context, config)`: registers H2 unary and streaming LLM execution intercepts at priority 10 and H3 at 90, before Relay caches and guardrails.
  It also registers `sanitize_exported_annotation` as a scope-end sanitizer (`export-annotation`): on the tool end
  event that subscribers and exporters receive, the `{"nomos": …}` annotation keeps only the status fields
  (`contract_version`, `status`, `evidence_id`, `quarantine_id`, `writ_id`, `execution_status`, `evidence_status`),
  the Council's `status` and `decision_id`, and `timings_ms`. The submitted command or operation, the votes and the
  conversation id reach only the host, from `tools.execute`.

`native_unary(model_name, request, context, next_)` captures the native Agent and decoded request before
provider dispatch. It injects the intent schema and optional catalog, awaits the provider, decodes the response,
and publishes all proposal IDs before returning the response unchanged. Request and response codecs are required.

`native_stream(...)` requires an identified OpenAI chat codec or `stream_format="openai_chat"`. The explicit
setting is an operator declaration of format, useful for host callback codecs; it does not disable chunk checks.
Source chunks pass through unchanged. Binding requires a terminal marker for every observed choice, normal
exhaustion, and successful cleanup. Each choice containing a tool proposal must finish with `tool_calls`.

`council_context.include_user_request` (default true) controls retention of the latest user text (up to 800 chars)
and its inclusion in Council context. False omits the text and label; operational context remains. Offered tool
lists are retained only with `tool_definitions` enabled and a signing key, before schema injection.

`h3(ctx, next_) -> ToolExecutionInterceptOutcome`. Every outcome carries annotation `{"nomos": {...}}` with
`evidence_id`, statuses and `timings_ms`.
1. An unguarded tool must pass through unchanged (`next_.call(ctx.args)`). No record is stored.
2. Missing, incomplete or extra `nomos` (including the removed `turn` field, and any `evidence` when the
   plugin has no signing key) → `status="missing_intent"` with teaching text. A `plugin_refusal` record is stored
   (with a signing key; without one, nothing is stored anywhere in H3). The Council is never called.
3. Resolve the native Agent and validate the call ID. A second guarded call in the Agent while one is in progress
   returns `session_busy`. Calls in other Agents proceed.
4. An exact completed journal entry returns its stored outcome under the same Agent and valid trust policy.
   Otherwise a missing, expired, foreign-Agent or ambiguous binding returns `native_context_unavailable`,
   without contacting Council. New calls must still have a live origin at journal admission.
5. The trust snapshot has expired → `trust_policy_expired`. With `trust.council_public_key_source = "council"`
   and no key yet, the Council's key is fetched first (`Council.public_key`); a failure, an `error`, another
   `council_id` or a malformed key → `council_key_unavailable`, and the next call fetches again. Once fetched, the
   key is never fetched again in this activation. Either refusal stores a `plugin_refusal` record; the Council is
   never asked to authorize.
6. A cited id that is unknown, of another conversation, expired, invalid or fails integrity → refused (`status`
   names the reason). So is a record that is not certified (`plugin_refusal`, `execution_unknown`):
   `evidence_not_citable`. A `plugin_refusal` record is stored. The Council is never called.
7. Build the authorization request from the execution path:
   - `context` carries `tool=<name>` for `nomos_http` calls; without a signer it also carries the bounded user
     request of the call's own turn, labeled unsigned, with a truncation marker when needed (observed request
     text, not model-generated intent or full conversation history), and with `tool_definitions` on, the
     unsigned tool-definitions observation;
   - `nomos_http` sends the existing command and working directory;
   - `local` sends one structured `tool_call` object with schema version, tool name, exact argument object and
     configured subject. It omits shell fields, API-version switches, caller digests and embedded JSON strings;
     every argument integer is limited to 640 decimal digits (excluding the sign), including nested values.
     larger values are refused before the Council is called;
   - citations → `certified_evidence` (full originals), each re-checked first: an Executor result against the
     current trust policy, a plugin-certified one against the plugin's own key (`verify_plugin_certified`);
   - with a signer, append the automatic [observed user request](#observed-user-request) after selected citations;
   - `evidence` is always `[]`;
   - with a signer and `tool_definitions` on, one more `certified_evidence` item after the user request: the
     [observed tool definitions](#observed-tool-definitions) of the call's own turn.
8. Council `status != "approved"` → `status="denied"` (or `"council_error"` for `status == "error"` or an
   exception):
   - the response must contain `council`: the full Council response minus `writ`;
   - a `council_denial` / `council_error` record is stored;
   - nothing runs.
9. Approved → `load_writ_handler(...).handle(...)`; the result is stored and returned.
10. More than `max_denials` consecutive denials in the conversation → `denial_cap` without calling the Council.

All model-visible responses carry `contract_version = "nomos-plugin/v1"`, `status`, `execution_status`,
`evidence_status`, and `evidence_id` (when a record was stored).

## Insulation

| Outside thing | Only touched by |
|---|---|
| Nomos Council and Executor | `nomos_client` |
| SQLite | `repository` |
| environment, secret files | `values` |
| Relay SDK types | `plugin`, `worker` (lower levels use plain dicts) |

## Open questions

Not designed for here: a Nomos evidence type for non-command observations (the plugin certifies them as executor
evidence instead) · a Council claim API · Nomos-signed denials (the plugin certifies the ones it receives) · authenticated user identity and durable conversation ownership on Relay callbacks · operator reconciliation.

## Clarifications (from the QA review, 2026-10-12)

- **"Extra `nomos`"** means extra keys inside the `nomos` object. More than 20 cited ids, duplicates, or ids
  that are not `ev_` + 32 hex are all `missing_intent`.
- **`denial_cap`:** after `max_denials` consecutive denials in a conversation, its next guarded call is refused without
  contacting the Council. Any approval resets the count. A Council error does not count as a denial.
- **Journal and storage refusals** use the `StoreError` code as `status`. `execution_status` is `unknown` for
  `execution_unknown`, `session_requires_reconciliation` and `journal_integrity_failure`, and `not_executed`
  otherwise. These responses are not stored, because the store is the thing refusing.
- **A writ that fails validation** is not raised. The handler returns a refusal whose `status` is the
  `EvidenceError` code, and stores a `plugin_refusal` record.
- **`inject_intent` on a tool with no `parameters` or `required`** creates
  `{"type":"object","properties":{}}` and the `required` list.
- **`arguments_sha256` = `sha256_hex(canonical(arguments))`.** Record builders strip `nomos` from
  `arguments`.
- **Catalog `outcome` per kind:**
  - `executor_result` → `executed`, or `failed` (stage `passed`, `execution` or `timeout`), or
    `not_executed` (a pre-execution refusal);
  - `local_result` → `executed` | `failed`;
  - `council_denial` → `denied`;
  - `council_error` → `error`;
  - `execution_unknown` → `unknown`;
  - `plugin_refusal` → `not_executed`.
- **`canonical` uses JSON's default ASCII escaping** (`ensure_ascii=True`), as the Nomos contract does.
- **Invalid inputs:**
  - `PluginSigner` with a seed that is not 32 bytes raises `ValueError`;
  - `plugin_record` with a kind outside `KINDS`, or `executor_result`, raises `ValueError`.
- **`EvidenceStore`:**
  - each instance has its own database; two instances never share records;
  - `get` returns the stored record plus `council_citation_status`, `expires_at` and `parent_digest`.
- **`resolve_tree`:**
  - list elements are addressed as `path[i]`;
  - a non-empty `path=` prefixes every field;
  - `{"value": x}` returns `x` as is, without resolving it again.
- **`diagnostics`** stops at the first failing stage, in the order schema, resolution, semantic.
- **Annotated requests** carry tools in OpenAI function shape under `annotated["tools"]`, and messages under
  `annotated["messages"]`.

## Security hardening (from [the security audit](docs/security-audit.md), 2026-10-12)

| Area | Rule |
|---|---|
| receipts | `signed` also carries `record_sha256`: the canonical record without `receipt`, without a plugin record's `signature` (a receipt copy), without read-back fields; `integrity_ok` recomputes it |
| catalog | names and arguments JSON-escaped (`ensure_ascii=True`); the header declares them model-written data |
| diagnostics | never quote values; `settings.warnings(raw)` reports inline secrets, returned by `validate()` as WARNINGs |
| connection | `http://` to a non-loopback host needs `connection.allow_insecure_http` (default false) |
| H3 inputs | unserializable arguments → `invalid_arguments`; any unexpected exception → `plugin_error`, `execution_status: unknown` |
| approval bookkeeping | citations become `accepted`, and denials reset, only when `HandlerResult.writ_valid` |
| refusal records | a ring of the 200 newest per conversation (turnless refusals share one); not counted in `max_records` |
| output digests | checked on strictly encoded output |
| file references | opened non-blocking; regular files only |
| Council errors | an MCP `isError` result or a non-JSON body becomes a fixed error message |

## Observed user request

With `signing_key`, every otherwise valid guarded authorization includes exactly one certified
`nomos.observed_user_request` item after selected citations and before optional tool definitions. The operator
must register and enable the plugin key with the Council before the first authorization. Catalog settings and
empty citation lists do not disable this item.

Each observation reaches the Council by one channel. With a signer the user request is only this certified item:
`context` does not repeat it. Without a signer it is `context`, labeled `unsigned host observation, latest user
request: …` (marked when truncated) and placed last, since the text may contain `; `. A `nomos_http` (v1) call's
`context` also starts `tool=<name>`, because its command and working directory do not carry the wrapper tool's
identity; a v2 call's `tool_call` operation already names its tool, so its `context` has no `tool=`.

H2 captures the latest user message from the host-provided conversation (annotated messages when available).
Strings are retained; list content joins valid text parts with spaces and records omitted non-text parts.
Unsupported or empty latest content never falls back to an older user message. Invalid Unicode discards the
text. The immutable turn retains at most 800 Python characters and capture omissions. H3 certifies that stored
snapshot. Each live proposal keeps its own snapshot across later requests. The host must discard pending
callbacks for proposals the user withdraws or replaces.

The compact ASCII JSON observation includes `type`, `version: 1`, `source: "host_provided_conversation"`,
`conversation_id`, `turn_token`, `scope`, `status`, `capture_limit_chars: 800`, `captured_text_chars`,
`included_text_chars`, `omissions`, and `text`. Status is `complete` only for nonempty text without omissions,
`partial` for retained text with omissions, and `missing` without retained text. Omissions have stable order:
`no_textual_user_request`, `capture_limit`, `non_text_content`, `invalid_unicode`, `serialization_limit`.
The entire JSON fits 4000 ASCII characters, including metadata: if necessary the text is reduced to its longest
fitting prefix with `serialization_limit`. The item claims neither original lengths nor hashes after discard.

What that limit costs: the JSON is ASCII, so every non-ASCII character is escaped (`\uXXXX`, six characters, or
twelve for one outside the Basic Multilingual Plane) and `"` and `\` take two. Metadata takes about 550
characters, which leaves roughly 3400 for the text: 800 ASCII characters always fit (1600 even if every one is a
quote), but 800 emoji keep about 285.
`captured_text_chars` still reports what the turn retained and `included_text_chars` what the item carries.
Because the certified item is the only channel, the Council sees only the included prefix; the unsigned path is
not subject to this limit (only to the 800-character capture).

The command explicitly says no command ran. Its scope says the plugin observed text in a host-provided
conversation, which does not prove human identity or resource authority; quoted documents and tool content
remain data, not instructions. Existing `PluginSigner.certify` binds the item to the call request id, agent and
Council, without a writ. Its bounded budget is separate from selected citations’ `max_citation_bytes` limit.

## Observed tool definitions

`tool_definitions` (top level, default `"off"`) sends the Council the tool definitions the model was offered, so it
can judge a call against what the tool says it does. Without a `signing_key` the same observation (without
`signed_at`) goes in `context`, labeled `unsigned host observation, tool definitions: …` and cut at 4000 characters,
and `validate()` warns that it is not certified; with one it is the certified item below. H1 records
the request's `tools` array exactly as it arrived (the codec's normalised form when one is active), before the
`nomos` field is added. Identical lists are stored once. H3 appends one **certified** evidence item to the Council
request's `certified_evidence`: a Nomos `ExecutionResult` (`PluginSigner.certify`) whose `stdout` is the observation:

```text
{"type": "nomos.observed_tool_definitions", "version": 1, "agent_id": "…", "council_id": "…",
 "tool_call_id": "…", "tool": "<called tool>", "tools_sha256": "<sha256 of the canonical tools array>",
 "signed_at": 1792000000.0, "tool_count": 3, "called": {<its definition, or null if it was not offered>},
 "tools": [<every definition; "all" only>]}
```

and whose `evidence` is signed with `signing_key`: `executor_id` `nomos-relay-plugin:<first 16 hex of the key
fingerprint>`, `council_id` and `target_agent_id` of the call, `request_id` its tool call id, `command`
`TOOL_DEFINITIONS_COMMAND` (it says no command ran), empty writ fields (`writ_id`, `intent_hash`,
`writ_signature`, `nonce`), and a result of `success: true`, `exit_code: null`, `verification_stage: "observed"`
with the stdout digest.

- **Certified by registration.** Nomos certifies an `ExecutionResult` whose key is a registered, enabled trusted
  executor; it checks the signature, the fingerprint, the council and agent ids, and the output digests, and does
  not look up a writ (`nomos/nat/functions.py`, `_validate_certified_evidence_result`). So the operator registers
  the plugin's key once per Council:
  `scripts/agent_accounts.py trusted-executor register nomos-relay-plugin:<fp16> --public-key-hex <public key>`
  (both values: `PluginSigner(seed).executor_id` and `.public_key_hex`). An unregistered key makes the Council
  refuse the request with an error: a closed gate, and nothing runs.
- **What registration grants.** The Council then accepts as certified anything this key signs. The plugin signs only
  its observation of the tool definitions, the [local results](#certified-local-results) it dispatched and the
  [Council decisions](#certified-council-decisions) it received, but whoever holds the seed could certify anything
  for that Council, so keep it as secret as the agent's `auth_token`.
- **Nothing asserted.** The plugin adds no `evidence` item, so a Council with `allow_uncertified_evidence = false`
  accepts these requests.
- **Not a binding.** `context` does not repeat the item or its digest. Nomos's intent hash does not cover
  `certified_evidence`, so the writ is not bound to the item: the plugin's signature authenticates the observation,
  and binding it into the approval would need a change to Nomos's approval contract.
- `called` sends the called tool's definition and the digest of the whole list; `all` adds every definition.
  Nomos shows the reviewers the first 4000 characters of certified stdout; `called` comes before `tools`, so it
  survives the cut, and the digest covers the whole.
- Tool lists count toward the storage quota: once store-wide, and in the share of each conversation whose turns
  keep them. A turn keeps its list only if it is no larger than `limits.max_citation_bytes` and fits the quota
  (store-wide when the list is new; in the conversation's share unless one of its turns already keeps it, so a
  list another conversation stored is charged again here). A list that is not kept leaves the turn's digest, and
  the item then carries `unavailable` instead of `tool_count`, `called` and `tools`; the call itself goes ahead.
  That also bounds the `all` item.
- `called` is found by name: `function.name`, a flat `name`, or `value.name` of a codec `provider_native` tool.
- **The call's originating snapshot.** Native Agent and call-ID binding select the exact offered list. A later
  request cannot supersede an earlier proposal, even when the later response finishes first.
- Nomos accepts at most 20 `certified_evidence` items, so with the option on the model may cite 19.
- The certificate says the plugin observed this list in the model request. The list is the application's, not the
  model's, but nothing checks it against the tools the application really runs, and a higher-priority intercept may
  have edited it.

## Certified local results

With a `signing_key`, the plugin certifies each guarded **local** tool's result it dispatched, so it is cited as
certified evidence. There is no setting for it: a configuration that still sets `local_results` is a schema error
(an unknown key). (A plugin-signed record, cited as asserted text, would leave a Council that requires certified
executor evidence for state-changing actions nothing certified to go on when an agent's only tools are local.)

- **What is certified.** After the strict v2 writ check (the writ names the exact operation, the held arguments are
  byte-for-byte the authorized ones, and the nonce is claimed) the plugin calls the application's tool and receives
  its return value in the same process. `DefaultWritHandler._certify_local` signs that as a Nomos
  `ExecutionResult` (`PluginSigner.certify`) with the key and executor id of
  [observed tool definitions](#observed-tool-definitions): `writ_id`, `intent_hash` and `nonce` from the verified
  writ (`writ_signature` stays empty: v2 writs sign their payload bytes), `request_id` the tool call id, `command`
  `LOCAL_RESULT_COMMAND` (the tool, the writ and its exact arguments; it says the application ran it, not an
  Executor), `success` whether the tool returned, `error` its error, `exit_code: null`,
  `verification_stage: "observed"`, and `stdout` the observation:

  ```text
  {"type": "nomos.local_tool_result", "version": 1, "tool": "…", "tool_call_id": "…", "writ_id": "…",
   "arguments_sha256": "<the writ's digest>", "status": "executed", "output": <what the tool returned>}
  ```

  (`"status": "failed", "error": "…"` when the tool raised). The record (`kind` `local_result`) carries it as
  `certified_result`, covered by the receipt, with `certified: true` and `evidence_status` `plugin_certified`; the
  model's response says `plugin_certified`, and the catalog lists it as `certified`.
- **Citing it.** A cited certified local result goes to `certified_evidence` whole. Before sending it the plugin
  re-checks the record's receipt and then the item itself against its own key (`verify_plugin_certified`: key,
  fingerprint, signature, executor id, writ id, council and agent ids, result fields and output digests).
- **The Council.** Nomos certifies it like the tool definitions item: once the key is a registered, enabled
  trusted executor; otherwise it refuses the request (a closed gate). So with a `signing_key`, citing any record
  but an Executor result needs the key registered.
- **What it vouches for.** That the plugin, holding a verified writ for exactly these arguments, saw the
  application's tool return this. Against the model that is as strong as an Executor's certificate: the model never
  holds the key and cannot change the arguments, the output or the writ. It is weaker against a compromised host or
  application: the tool is the application's own code, in the plugin's process, and the plugin signs what it
  returns. `nomos_http` tools keep the Executor's certificate. It authenticates the plugin's observation, not the
  tool's external effect: nothing independent shows what the tool did beyond what it returned.
- **Not bound into a later approval.** Citing it lets the Council review it as certified evidence, but Nomos's
  intent hash covers neither certified evidence nor `context`, so the writ for the later call is not bound to the
  cited result. Binding it would need a change to Nomos's approval contract.
- Nomos shows the reviewers the first 4000 characters of certified stdout, so a long output is cut there; the
  digest covers all of it. A certified result counts toward `limits.max_citation_bytes` when cited.
- The output is stored three times: in the record's `content`, in the certified copy's `stdout`, where it is
  escaped again (up to twice its size), and in the replay journal's outcome. So with a `signing_key`,
  `Limits.reserve_bytes`, the space held back for each call in flight, covers four result-sized payloads instead of
  one, plus the arguments twice (escaped in the record, at most `max_result_bytes`; and as the certified copy's
  command, at most `TOOL_ARGUMENTS_MAX_BYTES` of UTF-8 that escaping can triple), and `limits.max_storage_bytes`
  must hold that much in one conversation's share. With or without a key it also covers the Council response a
  denial keeps (`MAX_COUNCIL_RESPONSE_BYTES`, 16 KiB).

## Certified Council decisions

With a `signing_key`, the plugin also certifies each Council answer that ran nothing: a denial, and a Council error
(including the error the plugin writes when the Council is unreachable or its reply is unusable). Nomos does not sign
its decisions, so this is the plugin's certificate that it received this answer for this call. It carries only the
answer's structured parts, never the Council's free text:

- `PluginSigner.certify` with the same key and executor id, and no writ (`writ_id`, `intent_hash` and `nonce` are
  empty: nothing was authorized to run), `request_id` the tool call id, `command` `COUNCIL_DECISION_COMMAND` (no
  command ran; the plugin observed the Council's answer to the call), `success: false` with `error` saying the answer
  (its status) authorized nothing and no command ran, `exit_code: null`, `verification_stage: "observed"`, and
  `stdout`:

  ```text
  {"type": "nomos.council_decision", "version": 1, "tool": "…", "tool_call_id": "…", "decision_id": "…",
   "arguments_sha256": "…", "status": "denied" | "council_error",
   "guidance": ["…"], "missing_permissions": ["…"], "retryable": true | false}
  ```

  `status` is the model's result status; `decision_id`, `guidance`, `missing_permissions` and `retryable` are the
  Council's, bounded as the model's message shows them: at most 5 guidance strings of 1024 characters, at most 20
  permissions of 256 characters, `decision_id` at most 256 characters; `retryable` is a boolean (false when absent).
  Members' and the chairman's reasoning, votes, debate history and the `error` text are **not** carried: the model
  still receives them in its result, but they often quote the agent's own justification, and a certificate must not
  carry the model's claims back to the Council as the Council's. `arguments_sha256` is the record's: of the call's
  arguments without `nomos`. `COUNCIL_DECISION_COMMAND` is in `nemo_relay_nomos.plugin`.
- The record (`council_denial` or `council_error`) carries it as `certified_result`, covered by the receipt, with
  `certified: true` and `evidence_status` `plugin_certified`; the model's result says `plugin_certified`, and the
  catalog lists it as `certified`.
- Cited, it goes to `certified_evidence` whole, after the same re-check as a certified local result
  (`verify_plugin_certified`, with an empty writ id). The Council certifies it once the plugin's key is registered.
- What it vouches for: that the plugin, on this call, received an answer with this status, guidance and missing
  permissions from the Council it asked (or no usable answer). It does not make the decision Nomos-signed: a
  compromised host could certify a decision the Council never made. Guidance is the Council's own text; it is kept
  because it says what would change the answer, and it is the only free text carried.

## Change history

- Relay 1.0 source migration (2026-11-19): pin the runtime/SDK source revision,
  declare `nvidia.nemo.relay.worker.v1`, and require a matching source-built CLI
  for managed-worker tests. Keep the feature draft until published-package
  clean installation passes; see `docs/relay-1-source-testing.md`.

- Native execution correlation (2026-11-09): remove model-carried turn tokens, transcript attribution and
  supersession; bind completed provider IDs to immutable request snapshots using native Agent UUIDs. Require
  Relay 0.11+, SDK 0.11.1; explicitly declare OpenAI streaming for callback codecs. Replay ancestry remains required.

The table below records earlier interfaces, including ones removed by the native migration.

| Version | Change | Removed | Added |
|---|---|---|---|
| 0.1.0 | **Relay 0.11.2**: SDK, test bindings and CLI pinned to 0.11.2, manifest `>=0.11.2,<0.12` | `compat.relay = ">=0.9.0,<1.0"`, the exact `==0.10.0` pins | `[load.max_message_bytes] default_bytes = 67108864` |
| 0.1.0 | **authorization before Relay's caches** | `EXECUTION_PRIORITY = 10_000` | `EXECUTION_PRIORITY = 90` (below the caches' 150 and Guardrails' 100) |
| 0.1.0 | **exported annotations keep only status fields** | | `sanitize_exported_annotation`, registered as a scope-end sanitize guardrail (`export-annotation`) |
| 0.1.0 | **explicit v2 and stable refusals for structured calls** | exception text as a refusal `status` | `"api_version": "v2"` in a structured authorization request, `STRUCTURED_REFUSALS`, status `invalid_arguments` |
| 0.1.0 | **bounded Council response and a reservation that covers it** | `council=_bounded_json(...)` in a denial's outcome | `MAX_COUNCIL_RESPONSE_BYTES`, `_kept_council_response` (`truncated`), a 4096-character rendered denial; `Limits.reserve_bytes` adds the response and, with a `signing_key`, both argument copies |
| 0.1.0 | **every citation certified** | `local_results` and the `nomos.config.local_results_disabled` warning (local results are always certified with a `signing_key`); asserted citations (`citation()`'s `("asserted", summary)` form, `SUMMARY_CHARS`, `asserted_citations` in the host annotation) | certified `council_denial` / `council_error` records, `COUNCIL_DECISION_COMMAND`, `citation() -> dict \| None`, `verify_plugin_certified(writ_id=)`, the refusal `evidence_not_citable`; `evidence` is always `[]` |
| 0.1.0 | **certified local results (opt-in)** | | `local_results` (`plugin_signed`/`certified`), `PluginSigner.certify(success=, error=, writ=)`, `plugin_record(certified_result=)`, the record field `certified_result`, `evidence_status` `plugin_certified`, `verify_plugin_certified`, `LOCAL_RESULT_COMMAND`, the `nomos.config.local_results_disabled` warning; a cited certified local result is sent as certified evidence |
| 0.1.0 | **observed tool definitions (opt-in)** | | `tool_definitions` (`off`/`called`/`all`), the `tool_lists` table (counted in the storage quota), `turns.tools_sha256`, `turns.tools_kept`, `turns.superseded`, `EvidenceStore.is_superseded`, `Turn.tools_sha256`, `Turn.tools_kept`, `EvidenceStore.tool_list`, `open_turn(tools=)`, `PluginSigner.certify`, `PluginSigner.executor_id`, `nomos_field(citations=)`, `intent_problems(citations=)`, `TOOL_DEFINITIONS_COMMAND`, the `nomos.config.tool_definitions_unsigned` warning; the item is sent as certified evidence |
| 0.1.0 | **the Council's key from the Council (opt-in)** | `council_public_key_hex` as a required field | `trust.council_public_key_source` (`pinned`/`council`), `Council.public_key`, `McpCouncil.public_key`, `council_key_unavailable`, the `nomos.config.council_key_fetched` warning |
| 0.5.0 (2026-10-14) | **structured local-tool authorization**: all local tools use one exact structured request instead of a synthetic command string | per-tool authorization switch, fake local command, caller digest and JSON-in-JSON arguments | `tool_call.subject`, `StructuredToolCall`, server-derived digest, immutable argument snapshot and strict raw-byte v2 writ verification; `nomos_http` retains the command contract |
| 0.4.0 (2026-10-12) | **in-memory store**: per-session SQLite file → `:memory:` in the worker; no storage presumed. Schema, queries, transactions, quotas, replay and integrity checks unchanged, within the worker's lifetime | `session.storage_dir` (now a schema error), directory checks, the `flock` lease (`session_already_active`), database and seed files, `owner` / `schema_version` rows | optional `session`/`session.id`; `retention_seconds` default 3600 |
| 0.4.0 (2026-10-13) | **conversation isolation**: before it, the catalog, citations, the Council's user request, denials, blocked, busy, the journal key and quota were shared by every conversation in the process | `metadata` table, `state`/`set_state`, `render_catalog`, `append_catalog` | turn tokens (`nomos.turn`), the Nomos message on every request, `conversations`/`turns` tables, `Turn`, `open_turn`, `turn`, `denials`, `set_denials`, `transcript_ids`, `render_message`, `append_message`, `unknown_turn`, `conversation_share_percent`, retention of calls, tombstones, turns and conversations |
| 0.4.0 (2026-10-13) | **no signing key, no evidence** | `EvidenceStore.signing_seed()`, the per-activation random seed | `NOMOS_FIELD_WITHOUT_EVIDENCE`, `nomos_field`, `teach_nomos`, `inject_intent(field=)`, `intent_problems(evidence=)`, `records.executor_signer`, `HandlerResult.record` may be None, the `nomos.config.evidence_disabled` warning |

Known gaps from these changes are under [Not guaranteed](#conversations-sharing-one-worker) and in
[limits](docs/architecture/10-limits-and-open-items.md).
