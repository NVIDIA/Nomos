<!--
SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
-->

# Workflow state and read-cache retention

The deployed CouncilService owns all workflow/reservation/quorum mutations on
its event loop. Policy preflight, submit, voting, finalization, expiry and abort
are synchronous transitions with no await or storage I/O. A snapshot serializes
and detaches its JSON before entering the bounded outbox. One dedicated writer
orders snapshots per intent and coalesces only updates that have not started.
Requests await the final snapshot attempt before releasing their service lease;
cache failures preserve local status and do not stand in for audit receipts.
The authoritative consolidated audit must still commit before writ mint.

The writer and status-reader lanes are separate from the default executor.
Status reads have one active worker and a finite active-plus-waiting limit equal
to the combined workflow capacity. Saturation returns a temporary-status error.
Cancellation drains the actual operation, including repeated cancellation.
`CouncilService.aclose_workflows()` stops maintenance and drains both lanes;
the registry/service lifecycle must invoke it after request leases drain and
before closing the shared PostgreSQL pool.

`max_pending_intents` bounds active reviews plus preflight reservations.
`max_retained_workflows` (default 1000) targets inactive local status history.
The absolute local workflow/reservation bound is their sum. Retained entries
can leave memory early only when their latest exact snapshot is acknowledged
by the shared store. A cache outage or a memory/file-only service preserves
unexpired status and backpressures admission at that combined bound. The
outbox and its receipt indexes use the same bound. Quorum records are evicted
with their inactive workflows. Cleanup processes at most
`workflow_cleanup_batch` (default 128) local entries and durable rows per pass.
Maintenance runs every second after the service's first review.

`workflow_retention_seconds` defaults to `default_token_ttl_seconds` (300).
Approvals expire at the actual writ deadline (30/60/120/300 seconds according
to risk), persisted together with writ ID. The fallback decision deadline is
used before mint. Denied/failed status has an explicit deadline derived from
its decision/completion time. A workflow's retirement horizon never decreases:
shortening the approval lifetime after mint cannot let an older snapshot
outlive the final row and reinsert it after deletion. Status can therefore be
retained longer than the minimum interval. The immutable audit ledger is never
reaped by this mechanism.

## Rollout gate

Apply migrations 0005 and 0006 before using versioned snapshots; 0007 and
0008 build the two indexes that serve expiry and retirement sweeps. All four
run with the existing startup migration step. Durable
**deletion is disabled by default** (`workflow_durable_cleanup_enabled=false`).
Expiry updates continue; storage grows until deletion is enabled. The database
trigger fences versioned rows against unversioned updates, terminal reversal,
shorter retention and old-reaper deletion. Only the new maintenance operation
sets its transaction-local delete permission, and only with explicit opt-in.

Keep deletion disabled throughout the mixed-version rollout. Drain and retire
all old council processes/background writers, then enable
`workflow_durable_cleanup_enabled=true`. An arbitrarily delayed old writer can
still INSERT after a deleted row because its old payload carries no retirement
horizon; this is why default deletion is gated rather than claiming indefinite
mixed-version safety. All new writers use monotonic horizons and reject
snapshots after their retirement deadline, including after row deletion.

Deletion does not wait for an audit record. A review that expires while it
awaits approval, after the request that opened it has ended, is recorded by the
process that holds it, and that process tries again until the record is
written. Until then the review keeps its place in that process's workflow map
and counts against its limit, so reviews waiting for a record during a ledger
outage cannot grow past the configured capacity; a full map refuses new
reviews.

No other process writes that record. If the holding process ends before the
record is written, whether before the deadline or after it, the stored row is
marked expired (by the holder itself or by another process) and the ledger
gets no review record for it. With deletion disabled that row remains as the
evidence of the review; with deletion enabled it is removed after its
retention time.

The synchronous SecurityCouncil API retains its legacy behavior. A
CouncilService switched to legacy intermediate audits supports only the exact
built-in in-memory ledger and built-in local signers; file, PostgreSQL and
custom signer configurations fail before request mutation. Use the synchronous
API for such legacy integrations. Normal configured CouncilService always
uses consolidated audits. Custom policy engines with synchronous I/O are not
part of the deployed pure-policy contract.

Foreign status reads remain detached from the local active owner. If local
state changes while a read is in flight, local state wins. Legacy synchronous
status helpers remain available for local state; MCP callbacks use async
shared-store status methods. List reads are bounded by configured admission
capacity (up to 10000 remote rows), with `has_more=true` when that read is truncated. Service reload safety additionally relies on the service leases and
close lifecycle of the council registry.

### Retiring a legacy workflow in a synchronous integration

After an upgrade, a synchronous `SecurityCouncil` can load a stored shell
workflow whose command uses unsupported line syntax. If its state is
`TOKEN_MINTED`, an execution refusal preserves the record. Ordinary expiry
skips this state, so the workflow still occupies a pending slot.

Once the owning application has confirmed that execution will not proceed,
it can close the workflow using its existing Python API. On the owning
council instance, call `get_workflow(intent_id)` to load and inspect the
record, then `abort_intent_review(intent_id, reason)` to mark it `FAILED` in
that instance and release its local pending slot. The reason appears in the
workflow's `error` field. Any previously issued capability retains its own
expiry and revocation rules.

If the application uses a shared workflow store, verify retirement by reading
the snapshot directly from the store and checking its state and reason. The
synchronous writer is best-effort. A successful abort and a cached status
read can both report local success during a write outage. Repeating the abort
on that instance skips the write because the workflow is already terminal.

If the store is unavailable, keep durable retirement pending. After recovery,
read the authoritative snapshot again. If it still shows `TOKEN_MINTED`,
the integration must first establish a single owner for recovery and quiesce
the old instance. A fresh synchronous council using the same store can then
load the stale record, verify that it still needs retirement, and repeat the
explicit abort. Confirm `FAILED` in the store before marking recovery complete.

## Roll back after Council human-approval votes

An older Council image cannot read a saved workflow whose state is
`requires_human_approval`. This affects direct workflow status lookups for
those rows. Their audit records remain readable through the ledger, and the
separate host-approved replay does not use those workflow snapshots.

If the deployment shares a PostgreSQL workflow store, drain the affected
rows before switching status traffic to an older Council image.

1. Pause new structured authorization requests and let in-flight reviews
   finish. Keep the upgraded Council available for status lookups and workflow
   maintenance. For a shared store, keep all active Council replicas on the
   upgraded version while they drain.
2. Let the built-in workflow cleanup retire the rows after their retention
   deadlines. Durable cleanup is disabled by default. If it is disabled,
   follow the [rollout gate](#rollout-gate) before enabling it on the upgraded
   deployment. If you cannot enable cleanup, keep status traffic on the
   upgraded version until you have a separate migration plan.
3. Run this read-only query against the workflow database to identify the affected
   Councils. After a reload, a dynamically loaded Council starts maintenance when
   it first receives a request. Call `council_check_status` on the upgraded image
   with each listed `council_id` and `sample_intent_id` to start maintenance
   without admitting new authorizations. Repeat the query as the rows retire.

   ```sql
   SELECT council_id, count(*) AS retained_workflows,
          min(intent_id) AS sample_intent_id,
          max(retire_after) AS latest_retirement
   FROM council_workflows
   WHERE state = 'requires_human_approval'
   GROUP BY council_id;
   ```

4. Once the query returns no rows, disable durable cleanup before starting a
   mixed-version deployment and confirm the query still returns no rows after
   draining the upgraded writers. Then roll back the Council image and resume
   new requests. Use the ledger for the history of retired reviews.

## Configuration and validation

These are CouncilSettings YAML keys. For a single council, put them beside
`max_pending_intents`; for a catalog, use `shared` or the individual council
mapping. The packaged profile and Helm profile explicitly default deletion to
false. Helm exposes the complete profile through
`--set-file council.configOverride=PATH`; update that YAML to set
`workflow_durable_cleanup_enabled: true` only after verifying all running images
contain this change and old request/service leases have drained. There is no
automatic environment-variable override for this key. Restart/reload the
services with the updated profile; the database trigger remains installed.

For an all-new isolated retention validation, explicitly enable that key and
run beyond the largest captured retirement horizon (normally 600 seconds with
the fallback 300 plus retention 300). Confirm EXPIRED updates at actual writ
expiry, bounded cache deletion after retirement and bounded local
workflow/quorum/outbox indexes. Take the immutable audit count once every
review in the run has its record: a review that expires undecided gets one
from the process that holds it, so the count rises by one for each. From that
point retirement and deletion must leave the count unchanged. A default-off run can
validate expiry and memory bounds, but cannot establish bounded durable rows.
