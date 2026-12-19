<!--
SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
-->

# MCP tools and executor API

Reference for the council's MCP tools and the trusted executor's HTTP API. For a
guided integration, start with [Integrate your own agent](../integrate-your-agent.md).

The gRPC proxy (`nomos/grpc/v1/council.proto`) maps a subset of these tools;
see the proto for the exact list.

## MCP Tools Reference

The council exposes eighteen MCP tools via `nomos.mcp_server` (Streamable-HTTP):
authorization/status operations, explicit v1/v2 aliases for authorize and
propose, signed-ledger reads, and first-class dynamic council management tools.
The client authenticates each HTTP request with its account token. See
[Per-agent HTTP authentication](#per-agent-http-authentication).

```python
import os

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

# Supply the intent fields in review_arguments.
AUTH_TOKEN = os.environ["NOMOS_AUTH_TOKEN"]
async with streamablehttp_client(
    "http://localhost:9900/mcp",
    headers={"Authorization": f"Bearer {AUTH_TOKEN}"},
    timeout=240,
    sse_read_timeout=240,  # response reads must outlast the upstream review
) as (r, w, _):
    async with ClientSession(r, w) as session:
        await session.initialize()
        result = await session.call_tool("council_authorize", arguments=review_arguments)
```

| Tool | Purpose | Key Parameters |
|------|---------|----------------|
| `council_authorize` | **Full authorization flow** — authenticate, evaluate, mint writ | common intent fields plus either `command` + `working_directory`, or structured `tool_call`; optional `certified_evidence` (earlier signed `ExecutionResult`s) and `evidence` (agent-asserted text, shown to reviewers as unverified; refused when `allow_uncertified_evidence` is off) |
| `council_propose_intent` | Submit intent for evaluation (without minting writ) | `agent_id`, `command`, `description`, `target_resource`, `justification` |
| `council_v1_authorize` / `council_v1_propose_intent` | Explicit v1 aliases | Same as `council_authorize` / `council_propose_intent` |
| `council_v2_authorize` / `council_v2_propose_intent` | Explicit multi-council tools | Same as above, with required `council_id` |
| `council_check_status` | Check the status of the account's own intent | `intent_id`, optional `council_id` (omit to use the default Council) |
| `council_get_public_key` | Get council's Ed25519 public key | optional `council_id` |
| `council_check_writ_status` | Check one of the caller's own writs (valid/expired/used) | `writ_id`, optional `council_id` |
| `council_pending_approvals` | List the account's own intents awaiting approval | optional `council_id` (omit to use the default Council) |
| `council_ledger_page` | Page through signed ledger entries, newest first | See [audit ledger authentication](#audit-ledger-access), optional `council_id`, optional `cursor` (highest sequence to include), `limit` (1–200, default 50) |
| `council_ledger_get` | Get one signed ledger entry by sequence | See [audit ledger authentication](#audit-ledger-access), optional `council_id`, `sequence` |
| `council_list_councils` | List configured dynamic council profiles | optional `management_token` |
| `council_show_council` | Describe one council profile | `council_id`, optional `management_token` |
| `council_runtime_readiness` | Select a Council and report its loaded runtime identity | `council_id`, optional `management_token` |
| `council_create_council` | Create a generated profile from a server-side template | `management_token`, `council_id`, optional `template` (default `strict-production`), `enabled` (default `false`) |
| `council_put_council_profile` | Create or replace a full structured profile | `management_token`, `council_id`, `profile`, optional `enabled` |
| `council_set_council_enabled` | Enable or disable a dynamic council | `management_token`, `council_id`, `enabled` |
| `council_validate_catalog` | Validate the catalog, referenced profiles, and effective screening questions for enabled Councils | `management_token` |

Shell authorization accepts optional `target_host`, `target_environment`,
`target_cluster`, `target_namespace`, `target_container`, and
`rollback_plan` fields. Target strings can be up to 255 characters and the
validated rollback plan can serialize to at most 8192 UTF-8 JSON bytes.
An automatic rollback plan requires at least one step.

Council review receives the target fields and the rollback strategy and steps
as requester assertions. OPA receives the target fields and a
`has_rollback_plan` flag. The flag is true whenever the requester supplies a
plan object, including one with `strategy: none`. Rollback feasibility remains
unverified. These fields follow normal Intent and audit retention, so keep
secrets out of the values. Structured tool calls cannot carry these shell fields.

For a host-bound shell authorization, submit the exact deployment ID in
`target_host`. An ID is 1–255 lowercase ASCII characters and starts and ends
with a letter or digit. Interior characters may also include `.`, `_`, and
`-`. Council validates the ID before review and uses that exact value for OPA,
the intent digest, and the signed Writ. IDs are opaque and case-sensitive.
Council performs no DNS lookup, alias expansion, or normalization.

A host-bound shell Writ includes the integer `writ_version: 3` and the approved
`target_host` in its signed JSON. This applies to full Council review and both
fast paths. A request that omits `target_host` or supplies an empty string
receives an unversioned shell Writ, with the same signature and digest format
as earlier releases. `target_environment`, cluster fields, and rollback data
remain review context. See the [executor placement guide](../guides/02-executor-placement.html#shell-host-binding)
for deployment identity and rollout settings.

Application-owned tools use a structured request instead of pretending the
tool call is a shell command. Nomos validates and snapshots `arguments`, derives
their `nomos-json-v1` SHA-256 digest, and returns a signed v2 writ bound to that
digest. The caller does not supply the digest or an API-version switch, but
must name the `council_id`:

```json
{
  "agent_id": "app-service",
  "council_id": "council-prod",
  "description": "Send the requested Slack message",
  "justification": "The user requested this external write",
  "tool_call": {
    "schema_version": 1,
    "tool_name": "slack.send_message",
    "arguments": {"channel": "C123", "message": "hello"},
    "subject": "opaque-host-derived-subject"
  }
}
```

`nomos-json-v1` uses Python's `json.dumps` numeric encoding: integers retain
exact precision up to 640 decimal digits per integer (excluding the sign);
`1` and `1.0` produce different digests; negative float zero
is `-0.0`; and exponent spelling follows Python (for example, `1e-07`). Object
keys are sorted, whitespace is omitted, Unicode is UTF-8, and non-finite numbers
are rejected. This contract currently targets Python clients; clients in other
languages must reproduce these bytes exactly, including numeric types and
formatting. It is not RFC 8785/JCS.

The integer bound is enforced before decimal serialization and is shared with
the companion plugin. It stays within Python's minimum configurable decimal
conversion limit without changing interpreter-wide settings. Positive and
negative 640-digit integers are accepted; 641-digit integers are rejected,
including inside nested objects and arrays. The existing byte, depth, and node
bounds still apply.

Raw JSON passed to `AuthorizeInput.model_validate_json`,
`ToolCallRequest.model_validate_json`, or the gRPC `raw_json` adapter rejects
duplicate object members at every nesting level before dictionary construction.
Already decoded MCP/Relay dictionaries and protobuf `Struct` values cannot
preserve duplicate members; their upstream raw JSON decoders must enforce the
same rule. Nomos cannot recover duplicates discarded before those boundaries.

The v2 signature covers the original bytes decoded from `payload_base64`.
Verify those bytes directly before trusting their contents; do not parse and
reserialize the payload for signature verification. A valid signature alone
does not authorize a dispatch. Before running the held tool call, the
application must also:

1. Match `operation.tool_name` and `operation.subject` to the held call, and
   recompute `operation.arguments_sha256` over its arguments
   (`nomos-json-v1` canonicalization).
2. Check that `target_agent_id` is the calling agent, `council_id` is the
   expected council, and the current time lies between `issued_at` and
   `expires_at`.
3. Claim `nonce` atomically in the shared nonce store, and refuse the call if
   it was already claimed.

The authenticated agent needs the dedicated `tool:write` scope. Existing shell
requests and trusted-executor writs retain their current command contract.

A council that declares a `tools` catalog also requires `tool_name` to match a
catalog entry exactly and `arguments` to satisfy its JSON Schema before OPA or
review. See [Trusted council tools](../guides/trusted-council-tools.md).

The Council Service requires a separate `management_token` for
`council_validate_catalog` and dynamic catalog writes. Configure it with
`COUNCIL_MANAGEMENT_TOKEN` or `NOMOS_COUNCIL_MANAGEMENT_TOKEN`. Catalog validation
checks the token before loading profiles or screening question files.

Listing, showing, and checking Council readiness require the management token by default.
To let an authenticated account use these read operations with just its bearer, set
`COUNCIL_MANAGEMENT_ALLOW_UNAUTHENTICATED_READ=true` or
`server.allow_unauthenticated_management_read: true` in the Council catalog.
Catalog validation still requires the management token. In PostgreSQL mode,
validation remains available and catalog changes go through static configuration.

`council_show_council` reads the configured profile. Call
`council_runtime_readiness` to select the active Council and receive its
`loaded_runtime_identity`. Compare the returned Council ID, first-party
Python source digest, and configuration digest with `loaded_runtime_identity`
on authenticated authorization responses to detect runtime drift.

Readiness can initialize the selected Council.
If the Council or HTTP transport requires authentication and initialization
leaves the authenticator unavailable, readiness fails. The loaded Council
retries Redis in the background after one second, doubling the delay
after each failure up to 30 seconds. Requests do not trigger retries or
wait for them. PostgreSQL workflow maintenance continues during the outage,
and the executor bootstrap endpoint can read an already loaded verification
key. MCP HTTP admission returns 503 until the default Council's authenticator
is available and still requires a valid bearer after recovery.

In a multi-Council catalog, only the default Council publishes its local
verification key to `COUNCIL_PUBLIC_KEY_EXPORT_PATH`. This matches the
executor bootstrap endpoint. Use `council_get_public_key` with an explicit
`council_id` to retrieve another Council's key.

The source digest covers Python files in `nomos`, `nomos_runtime`, and
`trusted_executor_contract`. Council initialization fails if a package is
missing or its source cannot be read. The configuration digest covers
selected authorization settings. Pin the effective management read policy,
Writ signer and key, and external policy contents separately.

### Per-agent HTTP authentication

The Council Gateway verifies the account bearer on every Streamable HTTP
request, including initialization, notifications, and tool calls. It asks
the Council Service to check the credential over an internal route before
forwarding. The Council Service also validates direct requests to its MCP
endpoint and checks permissions for the selected tool and Council profile.

```http
Authorization: Bearer <agent-account-token>
```

Omit the account credential from MCP tool arguments. The Council Service
uses the header identity even if a request supplies `auth_token` in its body.
Send any separate credential a tool requires, such as `management_token`,
in that tool's arguments. For gRPC, use authorization metadata with the same
bearer value. The bridge also accepts the existing per-call gRPC
`auth_token` argument and moves it to the upstream HTTP header.

The native Council Service uses the same catalog for HTTP admission and tool
dispatch. Start it with `nomos-mcp-server --config-file <catalog>` or set
`COUNCIL_CATALOG_PATH`. The default Council's account store verifies the
bearer. The selected Council still checks the tool's permissions. An MCP
HTTP request always needs a valid bearer, including in a development
deployment that permits unauthenticated calls to in-process service methods.

Intent status and pending approvals require membership in the selected
Council (the default Council if omitted). An account sees only its own
intents. Looking up another account's intent returns the same result as
looking up an unknown intent.

A Council with `require_council_membership: false` allows nonmembers to submit
petitions. An operator can grant the submitting account membership while an
intent is pending so the account can poll it with its existing bearer token.

```sh
python scripts/agent_accounts.py grant-council "$AGENT_ID" "$COUNCIL_ID"
```

### Model usage per request

`council_authorize` and `council_propose_intent`, including their v1 and v2
aliases, return `model_usage` in the result JSON. The gRPC proxy forwards it
in `result` and `raw_json`. Counts cover Council members, debate rounds, the
LLM chairman and packaged-file review. They exclude System One inference.

A structured Council denial or error can still include usage. If accounting
starts and the Council rejects the request before inference, the summary
reports zero backend attempts and a complete total of zero.

Treat missing `model_usage` as unknown. A request can fail before accounting
starts, or an exception after inference can prevent a structured response.
For example, if the final workflow flush raises, MCP returns a tool error
(`isError: true`) without a usage summary even if models already ran.

Clients that limit response size should allow room for the summary. Native
NeMo Relay applies `limits.council_bytes` to the entire Council decision and
rejects oversized responses before dispatch. Check the size of representative
approvals, including the signed Writ and `model_usage`, before upgrading.

For example, a primary backend times out without reporting usage and an
approved fallback returns 850 input and 96 output tokens. The response
includes this partial summary.

```json
{
  "model_usage": {
    "backend_attempts": 2,
    "retries": 0,
    "fallback_attempts": 1,
    "known_input_tokens": 850,
    "known_output_tokens": 96,
    "missing_usage_attempts": 1,
    "unresolved_admissions": 0,
    "sdk_retries_possible": false,
    "complete": false,
    "total_tokens": null
  }
}
```

- `backend_attempts` counts calls that entered a backend. Same-route retries
  and approved fallback calls are disjoint subsets of that count. A queued
  cancellation adds no attempt. An admission with neither a terminal outcome
  nor confirmed non-dispatch increments `unresolved_admissions`.
- Input and output subtotals include each reported count once, even when
  parsing fails. Nomos accepts SDK-reported integers from zero through
  2,147,483,647 per field. Values outside this range are treated as missing
  to keep sums within practical transport precision. Each attempt missing either or
  both counts increments `missing_usage_attempts` once.
- Use `total_tokens` only when `complete` is true. It is the sum of both
  subtotals. Missing counts, unresolved admissions or possible SDK retries
  make the total `null`. `sdk_retries_possible` is true when the SDK can retry
  internally or its retry setting is unknown. Backend attempts cannot tell
  you the exact number of HTTP requests.

### Audit ledger access

The Council Service requires an authenticated account with an explicit
`ledger:read` grant and access to the requested Council. Omit `council_id`
to use the default Council. Both ledger tools check the grant, including for
direct calls from inside the deployment. A worker's review permissions do not
grant audit access.

For example, use these `tools/call` parameters to fetch the newest audit record.

Use the reader account token in the [HTTP bearer header](#per-agent-http-authentication).

```json
{
  "name": "council_ledger_page",
  "arguments": {
    "council_id": "council-prod",
    "limit": 1
  }
}
```

The same request with an ordinary worker credential returns a permission error
without ledger metadata or entries.

### Trusted Executor API

Executors conform to the trusted executor contract. The bundled
`executors/docker/` service is a local subprocess example, and
`executors/openshell/` is an OpenShell backend adapter. Production deployments
can replace either with any service that implements the same endpoints.

| Endpoint | Method | Purpose |
|----------|--------|---------|
| `/v1/writs/execute` | POST | Submit a signed writ for execution. Body: `{"writ": "<base64 blob>"}` plus `X-Agent-ID: <agent id>` |
| `/v1/health` | GET | Health check with contract version, capabilities, uptime, and key fingerprint |
| `/.well-known/nomos/trusted-executor.json` | GET | Machine-readable contract descriptor |
| `/execute`, `/health` | POST/GET | Legacy aliases kept for existing clients |

Nomos executors generate an executor-owned Ed25519 key and attach signed
execution evidence to responses. The evidence binds the writ id, exact approved
command, attachment hashes, stdout/stderr hashes, exit code, and verification
stage so clients can detect tampering after the fact.

---
