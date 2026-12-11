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

The council exposes eighteen MCP tools via NVIDIA NeMo Agent Toolkit:
authorization/status operations, explicit v1/v2 aliases for authorize and
propose, signed-ledger reads, and first-class dynamic council management tools.
The following client example uses the default shared gateway token. For
a gateway configured to use per-agent tokens, see
[Per-agent HTTP authentication](#per-agent-http-authentication).

```python
from mcp.client.streamable_http import streamablehttp_client
from mcp import ClientSession

# Supply review_arguments with the tool's intent fields and the agent account token.
# PROXY_TOKEN is MONITOR_MCP_PROXY_TOKEN from deploy/.env. Port 9900 is the
# Council Gateway, which returns 401 without the Bearer header.
async with streamablehttp_client(
    "http://localhost:9900/mcp",
    headers={"Authorization": f"Bearer {PROXY_TOKEN}"},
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
| `council_propose_intent` | Submit intent for evaluation (without minting writ) | `auth_token`, `agent_id`, `command`, `description`, `target_resource`, `justification` |
| `council_v1_authorize` / `council_v1_propose_intent` | Explicit v1 aliases | Same as `council_authorize` / `council_propose_intent` |
| `council_v2_authorize` / `council_v2_propose_intent` | Explicit multi-council tools | Same as above, with required `council_id` |
| `council_check_status` | Check intent/workflow status | `intent_id`, optional `council_id` (pass the council the intent was submitted to; the default council is assumed otherwise) |
| `council_get_public_key` | Get council's Ed25519 public key | optional `council_id` |
| `council_check_writ_status` | Check one of the caller's own writs (valid/expired/used) | `writ_id`, `auth_token`, optional `council_id` |
| `council_pending_approvals` | List intents awaiting approval | optional `council_id` |
| `council_ledger_page` | Page through signed ledger entries, newest first | See [audit ledger authentication](#audit-ledger-access), optional `council_id`, optional `cursor` (highest sequence to include), `limit` (1–200, default 50) |
| `council_ledger_get` | Get one signed ledger entry by sequence | See [audit ledger authentication](#audit-ledger-access), optional `council_id`, `sequence` |
| `council_list_councils` | List configured dynamic council profiles | optional `management_token` |
| `council_show_council` | Describe one council profile | `council_id`, optional `management_token` |
| `council_create_council` | Create a generated profile from a server-side template | `management_token`, `council_id`, optional `template` (default `strict-production`), `enabled` (default `false`) |
| `council_put_council_profile` | Create or replace a full structured profile | `management_token`, `council_id`, `profile`, optional `enabled` |
| `council_set_council_enabled` | Enable or disable a dynamic council | `management_token`, `council_id`, `enabled` |
| `council_validate_catalog` | Validate the catalog and referenced profiles | optional `management_token` |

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
secrets out of the values. Executor routing and signed writs retain their
existing contracts. Structured tool calls cannot carry these shell fields.

Application-owned tools use a structured request instead of pretending the
tool call is a shell command. Nomos validates and snapshots `arguments`, derives
their `nomos-json-v1` SHA-256 digest, and returns a signed v2 writ bound to that
digest. The caller does not supply the digest or an API-version switch, but
must name the `council_id`:

```json
{
  "auth_token": "<registered-agent-token>",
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

Mutating dynamic-council tools are fail-closed unless the service environment
sets `COUNCIL_MANAGEMENT_TOKEN` or `NOMOS_COUNCIL_MANAGEMENT_TOKEN`. To require
that token for `council_list_councils`, `council_show_council`, and
`council_validate_catalog`, set `allow_unauthenticated_read: false` on each
corresponding tool configuration. In PostgreSQL storage mode the mutating tools
are refused whatever the token: manage the static catalog instead.

### Per-agent HTTP authentication

The Council Gateway can require the agent's account credential on each
Streamable HTTP request, including session initialization, notifications, and
tool calls. It first makes a private authentication request to the Council
Service. Only an authenticated request is proxied. The Council Service also
validates the bearer header for direct access to its MCP endpoint and controls
permissions for the requested tool.

```http
Authorization: Bearer <agent-account-token>
```

In agent mode, omit `auth_token` from tool arguments that normally carry
the agent credential. If the request includes a payload token, the Council
Service uses the validated header identity. Any separate credential a tool
requires, such as a `management_token` on a Council management tool, still
belongs in that tool's arguments. The shared gateway token is accepted only
in `proxy` mode.

### Audit ledger access

The Council Service requires an authenticated account with an explicit
`ledger:read` grant and access to the requested Council. Omit `council_id`
to use the default Council. Both ledger tools check the grant, including for
direct calls from inside the deployment. A worker's review permissions do not
grant audit access.

For example, use these `tools/call` parameters to fetch the newest audit record.

This example uses the tool argument for the reader credential in shared
gateway mode. In [agent bearer mode](#per-agent-http-authentication), pass the
same reader credential in the HTTP bearer header and omit `auth_token`.

```json
{
  "name": "council_ledger_page",
  "arguments": {
    "council_id": "council-prod",
    "limit": 1,
    "auth_token": "<monitor-agent-token>"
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
