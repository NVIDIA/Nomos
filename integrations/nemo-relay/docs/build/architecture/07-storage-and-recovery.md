<!--
SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
-->

# 7. The evidence store and recovery

[← Architecture index](README.md) · previous: [Writ handling and executors](06-writ-handling-and-executors.md)

The plugin's memory and audit trail: **one SQLite `:memory:` database in the worker**
([`repository.py`](../../nemo_relay_nomos/repository.py) `EvidenceStore`). The store lives in the worker
process. Relay 1.0 can replace that process within the same activation. A replacement starts with an
empty store and rejects proposals bound by the previous process. Fresh proposals can go through review
when the replacement is ready. The nonce ledger and optional tool lists can be shared across
conversations in one worker process. Every local store access is **C6**.

[Host-approved execution](../host-human-approval.md) also uses a process-local journal scoped
to the configured source and subject. Council Service persists a separate approval claim in shared
storage before issuing a Writ. The claim prevents another Writ for the same host approval after a
restart. The host's durable approval and effect records are still needed to reconcile an uncertain outcome.

## Where it lives, and who touches what

The worker owns one in-memory store. Snapshot content and its live call associations
expire together. A bounded digest reservation for each provider ID stays in the
worker until it exits. Evidence content and other tombstones have separate
retention windows.

Created when the plugin registers; two activations never share records.

{{code nemo_relay_nomos/repository.py EvidenceStore.__init__}}

| Table | Written by | Read by |
|---|---|---|
| `conversations` | H2: `open_native_turn` (a new conversation); H3: `set_denials`; `finish`: `blocked` | H3: `begin` (blocked), `denials` (denial cap) |
| `native_calls` | H2: `bind_native_calls` after response completion | H3: `native_turn` resolves the originating snapshot |
| `turns` | H2: `open_native_turn`, one per model request | H2: `open_native_turn` (the authenticated native Agent owner); H3: `turn` (the call's conversation and user request) |
| `tool_lists` | H2: `open_native_turn`, only with `tool_definitions` on; one row per distinct tool list | H3: `tool_list` (the [observed tool definitions](../../DESIGN.md#observed-tool-definitions) of the call's turn) |
| `records` | H3: refusals and denials (`put`, `finish`); writ handler: results (`finish`); citations update `citation` (`mark_citations`) | H2: the catalog (`catalog`); H3: cited records (`get`) |
| `calls` | H3: `begin` (T1, `authorizing`); writ handler: `dispatch` (T2, `dispatching`); `finish` (T3, `complete` + outcome) | H3: `begin` (replay, conflict, blocked checks) |
| `writ_claims` | writ handler: `claim_writ` (T2), before any dispatch | `claim_writ` (a nonce already present = `writ_replayed`) |

## The tables and their ownership

```mermaid
erDiagram
  conversations {
    TEXT id PK "native Agent UUID (host only)"
    REAL created
    INTEGER denials "consecutive Council denials"
    INTEGER blocked "1 after an unknown outcome"
  }
  turns {
    TEXT token PK "rq_ + 32 hex (internal only)"
    TEXT conversation FK
    TEXT citable "conversations whose evidence it may cite (JSON)"
    TEXT user_request "latest user text, at most 800 chars"
    TEXT user_request_omissions "JSON capture omissions"
    REAL created
    REAL expires "created + retention"
    TEXT tools_sha256 FK "NULL unless tool_definitions is on"
    INTEGER tools_kept "1 when the list is admitted for this conversation"
  }
  native_calls {
    TEXT conversation PK "native Agent UUID"
    TEXT id_sha256 PK "hash of provider tool_call_id"
    TEXT token FK "originating request snapshot"
    TEXT name "model-facing tool name"
    INTEGER ambiguous "1 when an ID is reused"
  }
  tool_lists {
    TEXT sha256 PK "of the canonical tools array"
    BLOB tools "the tools as the application offered them"
  }
  records {
    INTEGER seq PK "catalog order"
    TEXT id UK "ev_ + 32 hex"
    TEXT conversation FK "NULL for a refusal with no resolved origin"
    TEXT kind "executor_result · local_result · council_denial · …"
    TEXT status "locally_verified · plugin_signed · plugin_certified · invalid"
    REAL created
    REAL expires "created + retention"
    BLOB record "the whole record (canonical JSON); erased at expiry"
    TEXT digest "sha256 of record"
    TEXT citation "not_submitted · submitted_unknown · accepted"
  }
  calls {
    TEXT conversation PK
    TEXT id PK "tool_call_id"
    TEXT request_hash "sha256(tool + args)"
    TEXT state "authorizing · dispatching · complete"
    BLOB outcome "the response returned (replayed on repeat)"
    TEXT digest
    REAL created
  }
  writ_claims {
    TEXT nonce PK
    TEXT writ_id
    REAL claimed
  }
  conversations ||--o{ turns : "owns request snapshots"
  conversations ||--o{ native_calls : "owns bindings"
  turns ||--o{ native_calls : "originates"
  tool_lists |o--o{ turns : "offered in"
  conversations ||--o{ calls : "journal"
  conversations ||--o{ records : "evidence"
  calls ||--o| records : "outcome names evidence_id"
```

Evidence and journal examples below are captured response data (times in UTC). The schema and request-association
methods describe the current implementation.

### `conversations`, `turns` and `native_calls`: request ownership

A conversation is keyed by the native Agent UUID. Each `turns` row is an immutable request snapshot with an
internal `rq_` key. `native_calls` binds `(conversation, provider tool_call_id)` to that snapshot; its `name`
column records the model-facing tool name, and `ambiguous` invalidates reused IDs within the same Agent.
On expiry the worker keeps the Agent and ID hash, and clears the snapshot reference and tool name.
This reuse history is charged to the storage budget for the life of the worker process.

{{code nemo_relay_nomos/repository.py EvidenceStore.open_native_turn}}

{{code nemo_relay_nomos/repository.py EvidenceStore.native_turn}}

### `records`: one row per response

{{table store_snapshot.json records cols=seq,id,conversation,kind,status,citation,bytes,created,expires trim=18}}

| Column | |
|---|---|
| `seq` | catalog order (newest first) |
| `conversation` | the owner; a citation from any other reads `evidence_not_found` (row 5, a missing intent, has none) |
| `record`, `digest` | the whole record as canonical JSON (not shown) and its SHA-256, re-checked on every read ([anatomy](05-evidence-and-citation.md#anatomy-of-a-record)) |
| `expires` | `created` + `retention_seconds` (1 h): content erased, id kept as a tombstone (`evidence_expired`) |
| `citation` | `not_submitted` → `submitted_unknown` (in flight or failed) → `accepted` (valid writ; never downgraded). Rows 1 and 3 were cited and accepted |

Refusals are a ring of the latest 200 per conversation, so they can never exhaust the quota.

{{code nemo_relay_nomos/repository.py EvidenceStore.put}}

### `calls`: the journal, one row per guarded tool call

{{table store_snapshot.json calls cols=conversation,id,request_hash,state,outcome_bytes,created trim=22}}

Keyed by (conversation, `tool_call_id`), so numbered ids (`call_0`) never replay across conversations.
`request_hash` (tool + arguments) detects `tool_call_id_conflict`; `outcome` is the exact response, replayed for a
repeat. Four rows for five calls: the missing-intent call was refused before the journal.

### `writ_claims`: the plugin's nonce ledger

{{table store_snapshot.json writ_claims cols=nonce,writ_id,claimed trim=28}}

Three approvals, three claims; every writ is claimed here before dispatch (and by the Executor for `nomos_http`).

{{code nemo_relay_nomos/repository.py EvidenceStore.claim_writ}}

## Reading: the catalog and a citation

The catalog takes the newest valid records among the ids the messages show and the turn's citable conversations;
each passes `get` (expiry, row digest) and the receipt check. A citation reads through the same `get`.

{{code nemo_relay_nomos/repository.py EvidenceStore.catalog}}

{{code nemo_relay_nomos/repository.py EvidenceStore.get}}

## A record's life

![One evidence record, from build to expiry, only with a signing key: 1 build and seal (plugin-signed or Executor-signed, plus a plugin receipt on all); 2 persist, before the model sees it (at T3, or alone if refused early); 3 offer in the catalog (results, denials and errors only: id, tool and arguments, never output); 4 the model cites the id in a later call's nomos; 5 re-check (receipt re-checked, certified re-verified on the current keys); 6 mark submitted_unknown, then send to the Council; 7 settle (a valid writ marks it accepted; never downgraded); 8 expire (content erased, then the id). Refusals, unknown outcomes and quarantined results are stored but never offered](../figures/record-lifecycle.png)

1–3 inside the producing call, before the model sees anything; 4–7 on later turns
([with data](05-evidence-and-citation.md)); 8 after retention. A refusal before T1 (`invalid_arguments`,
`missing_intent`, `native_context_unavailable`, tool-policy and trust refusals) is stored by `put` with no journal row. Only
`executor_result`, `local_result`, `council_denial` and `council_error` records that are not quarantined are ever
offered in a catalog. A `plugin_refusal` or `execution_unknown` record is never offered, but its id (which the
tool result showed) can still be cited from a turn that may cite its conversation; a quarantined record cannot.

## The journal: authorizing, dispatching, complete

T1, T2 (two writes: the nonce claim, then `dispatching`) and T3, the network only between them; marking cited
records and counting denials are separate writes of their own. While the worker lives, any failure leaves a state
the next call can act on: a lost answer after dispatch blocks the conversation rather than risk running twice. If the
worker dies, Relay can replace it with a process that starts empty.

![When the call journal is written, time running left to right: T1 (step 13) checks, then writes the row authorizing; the Council is asked (16) and answers (17); a denial or Council error skips T2 from the decision (17), straight to T3; the writ is verified (18), and a refused writ also skips T2; T2 (19) claims the nonce, then moves the row to dispatching; the Executor is called (20) and answers (21), or for a local tool next_ runs through Relay; T3 (23) writes record and row complete at once; then the result is returned (24). Shaded: window 1, after T1 and before T2, and window 2, after T2 and before T3; what a failure in each leaves behind is in the table under the figure](../figures/journal.png)

| A failure in… | What it leaves behind |
|---|---|
| window 1 (after T1, before T2): the Council errs, times out or is unreachable | ✕ `council_error`, journaled at T3 (with a key, a 🔏 record); nothing ran; the denial count is unchanged |
| window 1: the call is cut off before T3 | ⊘ the row stays `authorizing`; the same id again reads `authorization_interrupted`; other calls proceed |
| window 2 (after T2, before T3): no, oversized or unreadable Executor answer | ? `execution_unknown`, journaled at T3; the conversation is blocked; the action may have run, so nothing retries it |
| window 2: the call is cut off before T3 | ? the row stays `dispatching`; the conversation stays blocked while that unfinished journal entry exists; operator reconciliation is required |

**T1** before C4: `begin` ([shown in H3, E3](03-governed-tool-call-h3.md#e3--the-journal-entry--c6-transaction-t1)).
**T2** before C5: claim, then `dispatching`:

{{code nemo_relay_nomos/repository.py EvidenceStore.dispatch}}

**T3** before the model sees anything: record + outcome together (an unknown outcome also sets `blocked`):

{{code nemo_relay_nomos/repository.py EvidenceStore.finish}}

| What happens next | Result |
|---|---|
| Same `tool_call_id`, same arguments, journal `complete` | the stored outcome, replayed; nothing is re-sent |
| Same id, different arguments | `tool_call_id_conflict` |
| Same id, journal `authorizing` (an earlier attempt ended before deciding) | `authorization_interrupted` for that id; other calls proceed |
| Same id, journal `dispatching` (the answer was lost after dispatch) | `execution_unknown` for that id |
| Any new call id that reaches T1 in a conversation with a `dispatching` entry, or after an `unknown` outcome or a quarantine in it | `session_requires_reconciliation` (checks before T1 still answer first; other conversations proceed) |
| SQLite failure (for example, out of memory) | `storage_unavailable`, `execution_status: unknown`; no detail is exposed |
| The worker dies | Relay can replace it in the same activation. The replacement rejects old proposals and evidence IDs. Fresh proposals can be reviewed after recovery. |

A worker restart clears the local reconciliation block. If dispatch was interrupted, determine
the original operation's outcome before requesting fresh authorization. A new Writ for an ordinary
proposal can execute the operation again. For host-approved calls, Council Service's durable
claim still prevents issuing another Writ for the same approval. See [limits](10-limits-and-open-items.md).
Before resuming dispatch after replacement, discard pending callbacks from the previous worker or
give the Agent a new UUID.

## Retention

Snapshot and journal retention use separate clocks. With one-hour retention, a snapshot opened at 12:00
expires at 13:00. A call admitted at 12:30 can still return an exact completed outcome until 13:30.
During that window the same Agent can recover the result without a live snapshot, including when the
binding became ambiguous. An exact retry can also read an unfinished entry after its snapshot has expired.
An entry in `dispatching` reports `execution_unknown` until the worker is replaced or stopped. Reading the
journal makes no Council request and dispatches no tool.

Retention cleanup removes an unblocked Agent conversation once it has no live request snapshot and no
unfinished journal entry. A blocked Agent stays blocked for the worker's lifetime. Restarting the worker
clears the whole store. Trimming a transcript leaves Agent state in place.

| Row | Removed |
|---|---|
| a record's content | at its expiry (`created + retention_seconds`); the id stays as a tombstone |
| a record's tombstone | one more retention period later |
| a completed journal entry | one retention period after the call began |
| a request snapshot (`turns`) | at its expiry. New snapshots are refused when they would exceed the Agent's share or the worker cap |
| a native call-ID binding | the origin is removed with its request snapshot. The retired ID remains reserved for the worker's lifetime. |
| an Agent conversation | when unblocked, with no live request snapshot and no unfinished call |
| a writ claim | never, while the worker lives |

{{code nemo_relay_nomos/repository.py EvidenceStore._purge}}

## Limits

Store-wide, and per conversation at most `conversation_share_percent` of request snapshots, records, journal entries and storage:

| Limit | Default | Enforced |
|---|---:|---|
| `max_result_bytes` | 2 MiB | Executor response read (streamed, bounded), result size, tool arguments |
| `max_storage_bytes` | 64 MiB | memory: logical bytes of records + journal; capacity for one more result per call in flight is reserved before dispatch |
| `max_records` | 1,000 | live records |
| `max_invocations` | 10,000 | journal entries within one retention period; also the most live turns |
| `retention_seconds` | 1 hour | record content erased at expiry; the id tombstone stays one more period |
| `conversation_share_percent` | 25 | each conversation's share of snapshots, live bindings, records, journal entries and storage. The per-Agent invocation limit allows at least one snapshot, binding, and journal entry, subject to the global and storage caps. |
| `max_citation_bytes` | 4 MiB | total size of certified originals in one request |
| `max_output_chars` | 65,536 | stdout / stderr / local output in the model-visible result (the stored record is whole, except a `local` result whose encoding exceeds `max_result_bytes`: it is stored as a string bounded to this) |

Next: [components](08-components.md).
