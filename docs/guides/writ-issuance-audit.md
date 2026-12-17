<!--
SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
-->

# Trace Writ issuance in the audit ledger

When the Council Service approves a request, the review entry explains the
decision. The service can still encounter a signing or storage error while
minting the Writ. Look up the request's `decision_id` as `intent_id` in the
ledger to see what the service observed during minting.

| Ledger entry | What it records |
| --- | --- |
| `intent_review_recorded` | The policy and review decision. |
| `writ_issuance_recorded` with `outcome: started` | The service allocated a Writ ID and reached the start of signing. |
| `writ_issuance_recorded` with `outcome: completed` or `failed` | The minting result and the latest signing and storage acknowledgments. |

The Council Service records mint attempts for both Council-voted and fast-path
authorizations. Policy-only inspections do not mint a Writ. Each attempt gets
its own `writ_id`. The audit entries contain IDs and stage metadata, without
the signed Writ, command, or arguments.

## Read a mint result

For example, the service received the signature and the Writ-store
acknowledgment, then timed out while linking the Writ to the intent:

```yaml
entry_type: writ_issuance_recorded
payload:
  intent_id: intent-example
  writ_id: writ-example
  event_id: writ-example:completed
  threshold_used: quorum
  outcome: completed
  stage: link_intent
  signature_confirmed: true
  writ_storage: acknowledged
  intent_link: uncertain
```

| Observation | Interpretation |
| --- | --- |
| `outcome: failed`, `stage: signing` | The service obtained no usable signature and did not attempt either storage write. |
| `writ_storage: uncertain` | The service could not confirm the Writ write. It may have committed. |
| `writ_storage: acknowledged`, `intent_link: uncertain` | The service confirmed the Writ write. It could not confirm the intent link. |
| Both writes `acknowledged` | Both operations returned success under the configured store's durability settings. |
| Both writes `not_attempted`, `outcome: completed` | The service minted a signed Writ with no Writ store configured. |
| A start has no completion or failure entry | The outcome is unknown. The process may have stopped or lost an audit acknowledgment. |

`completed` describes minting inside the service. When a Writ store is configured,
Council withholds the Writ if the store does not acknowledge its write. The audit
records a failed mint with uncertain storage because the write may have committed.
Once storage is confirmed, an unavailable secondary intent index or optional
issuance audit does not by itself prevent ordinary issuance. Delegated host
approvals also require a confirmed intent link and issuance audit.
After auditing, the service still checks the authorization's validity before
returning the Writ. Use [delivery tracing](../delivery-tracing.md) for
response-delivery diagnostics and the executor's records for execution.

## Look up an attempt

With existing ledger access, page through `council_ledger_page` and match
`payload.intent_id` to the `decision_id` returned by authorization. Group
matching issuance entries by `payload.writ_id`. For a durable history, use a
PostgreSQL-backed Council ledger or a persistent file ledger. An in-memory
ledger only retains these events for the life of the process.

`council_check_writ_status` returns the stored shell command only to the
authenticated account named as the Writ's recipient. In a development setup
that permits anonymous status checks, callers can see the status and timestamps,
and the `command` field is empty. Control access to the ledger separately
because review entries can contain the original intent.

For PostgreSQL, operators can query their Council chain directly:

```sql
SELECT sequence, entry_type, payload_json
FROM ledger_entries
WHERE chain_id = 'ledger-example'
  AND entry_type IN ('intent_review_recorded', 'writ_issuance_recorded')
  AND payload_json->>'intent_id' = 'intent-example'
ORDER BY sequence;
```

Use the selected Council's actual chain ID and the request's actual decision
ID. A recorded uncertainty is historical evidence of what the service knew
at the time. Reconcile it against the current store using the recorded Writ
ID before deciding whether to take further action.

## Upgrade and rollback

Older Council Service builds and other readers that validate ledger entry types
cannot read `writ_issuance_recorded`. On PostgreSQL, this can break reads of
pages containing both old and new entries. An older Council Service also cannot
reopen a file ledger containing the new type.

1. Before an upgraded Council Service can mint Writs against a shared ledger,
   upgrade or stop every incompatible Council instance and typed ledger reader
   using it.
2. Before the first issuance event is written, check every `council_check_writ_status`
   endpoint that can read the same Writ store, including Councils that use a
   different ledger chain. PostgreSQL looks up a stored Writ by ID across the
   store. Upgrade older endpoints or take them out of service. If an older
   endpoint must stay online, set `require_auth: true` and verify that requests
   without a valid token are rejected.
3. If a ledger already contains `writ_issuance_recorded`, use a rollback build
   that can read those entries. The PostgreSQL index does not
   change which entry types a build can read. Keep the status endpoint
   safeguards in step 2 in place for any service that can still read the Writ
   store, including services rolled back to an older build.

### PostgreSQL retry protection

Each new observation has a stable `event_id` built from the Writ ID and its
outcome. Migration `0010_writ_issuance_event_idem.sql` enforces uniqueness per
ledger chain. If a write commits and the service loses the acknowledgment,
the retry can confirm the matching entry without adding another row. Historical
observations stay unchanged.

Council applies database migrations at startup by default. If your deployment
manages migrations separately, apply this migration before upgrading the
Council Service.
