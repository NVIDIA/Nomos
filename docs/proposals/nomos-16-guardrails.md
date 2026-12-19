<!--
SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
-->

# NOMOS-16: optional Guardrails screening per council

Status: revived implementation and deployment specification. NeMo team alignment
on production profiles, provider selection, and policy effectiveness remains
pending. The initial profile is deliberately model-free.

## Purpose and placement

Screen selected agent-authored prose after OPA permits continuation and before
any downstream code-review, chairman, or member model receives that prose.
Both `authorize` and `propose_intent`, including parallel-chairman mode, follow:

1. Resolve the council and apply its existing route-specific authentication,
   membership, and permission checks.
2. Evaluate OPA. A hard denial stops here.
3. For a full authorization or a proposal, run Guardrails before System One.
   This includes an OPA request for human approval when decision-model
   screening will evaluate it. A standalone `policy_only` inspection skips
   Guardrails and retains the configured decision-model denial checks.
4. Continue through the existing model review, approval, and Writ pipeline
   only if the preceding checks permit it.

A delegated host approval requests execution authority. Council screens the
request after OPA allows it or requires a human, before consuming the approval.
An enforced block leaves the approval unclaimed and returns no Writ. Shadow
mode records the finding on the linked policy check. A hard policy denial
stops before screening. The host asserts the human decision. Only the Council
signature grants execution authority.

This feature preserves each route's existing authorization semantics: it does
not add a permission gate to `propose_intent`. The existing `authorize`
permission gate still runs before OPA and screening.

Guardrails may deny or observe. A clean screen never grants authority, bypasses
later checks, changes thresholds, or rewrites the Intent. Commands, packaged
files, code artifacts, and raw structured tool arguments retain their existing
security boundaries and are not covered by this prose screen.

## Configuration and independent councils

`CouncilSettings.guardrails` defaults to `enabled: false`. Each resolved council
owns its configuration and client; no process-global client changes another
council's profile. The single-council template accepts
`COUNCIL_GUARDRAILS_ENABLED`, `URL`, `CONFIG_ID`, `TIMEOUT_MS`, `FAIL_CLOSED`, and
`MODE` with the same prefix. Explicit catalog values override that template.

The complete catalog example is
[`configs/guardrails_council_catalog.example.yaml`](../../configs/guardrails_council_catalog.example.yaml).
Its relevant per-council overrides are:

```yaml
councils:
  council-a:
    config_file: council.yaml
    council_id: council-a
    guardrails:
      enabled: true
      url: http://guardrails-a:8000
      config_id: council-a
      mode: enforce
      fail_closed: true
  council-b:
    config_file: council.yaml
    council_id: council-b
    guardrails:
      enabled: false
      url: http://guardrails-b:8000
      config_id: council-b
      mode: enforce
      fail_closed: true
```

A separate observation rollout for B changes only B:

```yaml
guardrails:
  enabled: true
  url: http://guardrails-b:8000
  config_id: council-b
  mode: shadow
  fail_closed: true
```

Provision `council-a` and `council-b` profile directories on their respective
sidecars first. A profile ID selects a loaded sidecar profile; it does not create
one. The shipped profile ID is `default-council`. Start with a reviewed copy of
that profile, or explicitly select it, and validate each configured endpoint.

Existing authenticated council profile operations persist these fields. Supply
the complete intended profile when replacing it. The existing registry
fingerprint/reload mechanism rebuilds services for future requests; an in-flight
request retains its original configuration. Updating A must not mutate B.
A replacement atomically updates the profile file when the store manages it
and only this council references it without overrides. Otherwise the store
writes a new profile and switches the index, keeping the old endpoint overrides
paired with the old profile until publication succeeds. Back up the index and
the contents of its referenced profiles together. After an interrupted update,
check the active `config_file`, endpoint and screening mode on each replica
before retrying. See [profile rollback and cleanup](../council-mcp-validation.md)
before removing retired files.

| Setting | Default | Meaning |
| --- | --- | --- |
| `enabled` | `false` | Construct and use a screen only for this council |
| `url` | `http://localhost:8000` | Trusted sidecar base URL; deployment templates use their service address |
| `config_id` | `default-council` | Loaded NeMo profile |
| `mode` | `enforce` | `enforce` or `shadow` |
| `fail_closed` | `true` | Deny screening errors in enforce mode |
| `timeout_ms` | `2000` | Total queue/connect/read deadline, 1–60000 ms |
| `channels` | see below | Nonempty ordered subset of supported prose channels |
| `max_input_bytes` | `262144` | UTF-8 prose budget, at most 1048576 bytes |
| `max_response_bytes` | `1048576` | Streamed response budget, at most 4194304 bytes |
| `max_in_flight` | `4` | Per-client concurrency, 1–64; not a fleet-wide rate limit |

The default channels are `description`, `justification`, `context`,
`blast_radius`, `evidence`, `preceding_commands`, and `rollback_steps`.
`preceding_commands` and rollback steps are caller-provided descriptive prose;
the command being authorized is excluded. Selected nonempty fields are joined
with stable channel labels. Avoid putting secrets in any selected field.

## Decision and audit contract

| Screen result | Enforce | Shadow | Recorded raw status |
| --- | --- | --- | --- |
| Disabled | Continue without HTTP | Continue without HTTP | Guardrails record is absent/`null` |
| Valid clean | Continue existing checks | Continue existing checks | `clean`, `blocked: false` |
| Detected block | Deny | Continue existing checks | `blocked`, `blocked: true` |
| Evaluation error, fail closed | Deny | Continue existing checks | `error`, `blocked: false` |
| Evaluation error, fail open | Continue existing checks | Continue existing checks | `error`, `blocked: false` |
| No selected prose | Continue without HTTP | Continue without HTTP | `skipped`, `no_prose_content` |

An evaluation error is not evidence of a detected attack. Audit records include
`status`, normalized `reason_code`, effective `allow`, raw `blocked`, `mode`,
`config_id`, selected `channels`, and a fixed local reason. Shadow retains a raw
block/error while setting effective allow true. The optional `guardrails`
review field is `null` when disabled or never reached, including OPA denials.
Older records lacking it remain valid. Cancellation propagates to the caller.

Enable consolidated review audit when screening decisions must be recorded.
The deployed Council enables it by default. Legacy in-memory integrations can
enforce a block without writing a screening decision row. A pre-workflow veto or an aborted
chairman evaluation after screening waits for the consolidated append.
Cancellation propagates after the append attempt. If storage fails, the request returns an
error and this pre-workflow path has no pending workflow to retry the append.

On reload the replacement handles new requests and shared workflow cleanup.
The retiring service stops scheduling store-wide maintenance. A cleanup already
submitted can finish under the old settings. The retiring service retains
screened proposals awaiting approval until their deadline and checks for a
recorded decision before recording expiry. It also retries unconfirmed terminal
writes against the original ledger. Long deadlines or an unresolved outage
can keep old services and their connections alive. Restore ledger access
before repeating a rollout. Pending screens and failed writes are in memory.
Final shutdown logs outstanding work and can lose it.

## Sidecar protocol and deployment

The native Council already includes HTTPX for the screening client. The
`guardrails` install extra also selects HTTPX. The NeMo SDK runs in the
separate sidecar image, which pins
`nemoguardrails[server]==0.24.0` and the tested `yara-python==4.5.4`.
The `python:3.12-slim` base tag remains floating, so image rebuilds are not
fully reproducible; production deployments should review and pin an approved
base-image digest. The adapter sends a screen-only input-rails
request to `/v1/chat/completions` with the selected `config_id`.
The bundled image disables NeMo's implicit multi-turn cache because each screen
is an independent request. The adapter never sends a thread identifier.
The bundled server disables verbose tracing and Python logging process-wide
to keep submitted prose out of container logs. This also suppresses server
diagnostics. Use health probes and Council screening outcomes to monitor the
sidecar. The HTTP response still includes structured rail evidence.
A clean response must contain typed executed-input evidence and exactly echo
the submitted prose. Transformations, invalid responses, transport failures,
and budget overruns are normalized errors. The adapter does not follow
redirects or use ambient HTTP credentials. Findings never quote remote bodies.

Compose, Helm, and Kind defaults leave both screening and sidecar provisioning
off. Starting a sidecar does not enable any council:

```bash
docker compose -f deploy/docker-compose.yml --profile guardrails up -d guardrails
```

Enable screening separately in a selected council profile or its single-council
template. Compose's `GUARDRAILS_CONFIG_DIR` selects the mounted profile root.
For local Kind image preparation, opt in with `NOMOS_BUILD_GUARDRAILS=true` when
running `deploy/kubernetes/scripts/build-kind-images.sh`; this builds an image,
without enabling the service or council screen.

Helm's `guardrails.enabled` provisions the optional service. Independently,
`council.guardrails.enabled` enables the single-council template. Set
`council.guardrails.url` to an external trusted endpoint even when
`guardrails.enabled=false`; an empty URL selects the internal service address.
`guardrails.configId` selects the chart's bundled sidecar config;
`council.guardrails.configId` selects the council's requested profile. Keep them
aligned for the internal sidecar. Multi-council catalogs still supply explicit
per-council profiles and endpoints. The bundled service renders a Council-only
ingress policy even when chart-wide network policies are disabled. Verify that
the cluster enforces NetworkPolicy and that no other policy opens access.
Chart-wide policies also disable outbound traffic from the bundled screen.
Before enabling enforcement, run a clean input and a known block through the
selected profile from the Council network. Pod readiness and the profile list
alone do not exercise that path. For an external sidecar, allow Council egress
to its destination and authenticate its HTTPS endpoint across trust boundaries.

The shipped NeMo listener serves HTTP for local development. In the Alpha
profile, an enabled screen (including shadow mode) requires an HTTPS URL,
an explicit CA, a Council client certificate and key, and verification of the
hostname in that URL. The Council refuses an incompatible configuration before
sending any prose. Catalog updates validate the endpoint and load the local TLS
material before publishing an active profile. The mTLS Helm chart requires an
explicit HTTPS URL when Council screening is enabled. Keep screening disabled
until the endpoint is ready.

For Compose with the mTLS overlay, set `COUNCIL_GUARDRAILS_URL` to the URL of a
Guardrails endpoint that requires and validates the Council client certificate.
For Helm with mTLS enabled, set `council.guardrails.url` to that URL. A
deployment-managed mTLS gateway can front the local listener, with its upstream
restricted to the same protected boundary. The chart admits the Council pod,
so a gateway inside that pod can reach the listener. For a separate gateway,
supply an additional NetworkPolicy selecting the Guardrails pods by Helm
release and component. Allow inbound TCP on the named `http` port only from
the gateway pod labels in its specific namespace. Put the namespace and pod
selectors in the same peer. If egress is restricted, permit the Council to
reach the gateway TLS port and the gateway to reach the listener. Test the
complete path from a Council pod before enabling enforcement.

Both deployment templates provide the Council identity and CA to the client. For a custom deployment, set
`COUNCIL_GUARDRAILS_TLS_ENABLED=true` and the corresponding `_TLS_CA_FILE`,
`_TLS_CERT_FILE`, and `_TLS_KEY_FILE` variables. The certificate presented by
the endpoint must cover the hostname in the configured URL. Restart the Council
after rotating these certificates so new screening clients load the new files.
Disabled councils do not depend on sidecar health for startup or requests.
The read-only sidecar filesystem uses a writable runtime volume for temporary
files, home, and caches. On plain Kubernetes set an allowed writable volume
group, for example `guardrails.podSecurityContext.fsGroup=10001`; OpenShift
operators should use the namespace-approved group or SCC assignment instead.

The chart's initial sidecar requests 50m CPU/256Mi memory and limits it to
1 CPU/512Mi. Measure throughput, cold startup, and memory with representative
input before production sizing. Every replica/client has its own concurrency
budget. Treat these resources as starting values, not performance guarantees.

## Assumptions, limitations, and privacy

The bundled `models: []` profile uses local code-injection and context-bloat
rails. It is not general natural-language prompt-injection protection and makes
no detection-rate or false-positive claim. Legitimate prose that contains code
can be blocked. Model-backed profiles require separately reviewed provider,
credential, resource, policy, and data-handling decisions.

The configured sidecar and its profile administrators are trusted. Activated
rail logs are reported structural evidence, not cryptographic attestation of
profile identity or policy effectiveness. Correct rule compilation and loading
must be validated against the pinned server. Screening cannot establish that
all injections were found or all upstream policy actions ran correctly.

Selected prose leaves the council process and reaches the sidecar. Nomos stores
fixed screening reasons rather than raw remote error bodies in this audit
block; this does not make upstream traces, access logs, exception logging, or
other existing audit fields free of prose or sensitive content. Configure
sidecar/provider access controls, encrypted transport where required, log
redaction, retention/deletion, and incident handling for the actual deployment.
Avoid publicly exposing the sidecar. No authentication or provider secret is
embedded in these example URLs or profiles.

The council profile read exposes the configured endpoint, mode, and failure
policy. Deployments that restrict this information should configure the management
token and set `allow_unauthenticated_read: false` on the profile read tools.
[Council management authentication](../reference/mcp-api.md)

## Recovery and verification

This revival selectively recovers feature commit `a06b9d4` and review follow-up
`93b4e8c` onto public develop `5ab4fc89`. Existing dirty worktrees were preserved;
old enabled Kind defaults and unverified benchmark claims were not imported.
Source and profile mirrors follow the current Apache-2.0 project convention.

Runtime regressions cover both routes, OPA short-circuit/order, enforced denial,
shadow/fail-open status handling, empty-prose skips, and legacy audit calls.
The client suite covers protocol validation, bounded transport, channel
selection, and configuration. Offline Compose and Helm renders validate the
default and enabled/external-endpoint variants. Opt-in live tests require
`NOMOS_GUARDRAILS_LIVE_URL`; a skipped live test is not a passed deployment test.
Production profile/team alignment and deployment-specific privacy review remain
open rollout work.
