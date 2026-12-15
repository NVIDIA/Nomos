<!-- SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Configuring the Codex tool inventory

The Codex CLI profile is experimental and disabled by default. This inventory applies to an
operator-enabled cooperative session. [Profile setup and limits](native-governance-integrator.md)

For a Codex 0.166.0 MCP tool, use its fully qualified identity in the tool
binding and Relay policy. For example, a Responses namespace named
`mcp__markers` containing the function `marker` binds to
`mcp__markers__marker`. The worker keeps the namespace and member name in
the provider request and verifies both when the response returns. Each
offered member needs a policy entry. The cooperative profile supports the
default MCP name prefix.

When the MCP tool is required for the session, set `required = true` in
its `mcp_servers.<server>` table so the first request waits for discovery.
Codex also applies its own tool permission settings after the native hook.
The [Responses streaming gateway](native-relay-compatibility.md) is required
for this route with Relay 0.11.2.

## Excluding individual offers

By default, native mode rejects unknown provider tool offers. The cooperative Codex profile can
remove up to 16 specific OpenAI Responses offers before sending a request to the provider. Use
an exclusion when the upstream CLI offers a tool that the native session must never invoke.
Claude and enforced profiles reject nonempty exclusions.

Each entry in `harnesses.codex.excluded_offers` (legacy `native.excluded_offers`) contains exactly three fields:

| Field | Value |
|---|---|
| `api` | `openai_responses` |
| `name` | The exact provider name, unique and disjoint from supported, guarded and control tools |
| `definition_sha256` | SHA-256 of the canonical JSON of the complete original offer, including its description, schema, grammar and all sibling fields |

Use the package's [canonical encoder](../nemo_relay_nomos/wire.py) and the
[`ExcludedToolOffer` record](../nemo_relay_nomos/native_contracts.py). Preserve order when
hashing the array of records. Set the same selection in the worker options, activation's
Relay policy and broker settings. For a nonempty selection, provide the array digest in the
activation's `excluded_offers_sha256` and both the array and its digest in the effective
Codex configuration metadata outside the native TOML. Omit the optional digest and metadata
fields for an empty selection.

Before granting readiness, compare the held selections and digests across the broker, worker,
activation and frontend. The request hook removes only a complete matching offer. Changed or
duplicate definitions, forced selection of an excluded offer, unexpected wrappers, or loss of
the final guarded offer cause refusal. The response hook rejects excluded and unknown calls
before capture or release. Exclusion grants no execution permission.
