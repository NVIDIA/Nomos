<!--
SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
-->

# Nomos plugin

## Summary

This plugin puts an application's tool calls under the oversight of a
[Nomos](https://github.com/NVIDIA/Nomos) council. Hermes and LangChain use the default direct mode
for model calls through Relay's `llm.execute` and tool calls through `tools.execute`.
Claude Code and Codex have **experimental Linux profiles, disabled by default**. These CLIs dispatch
their own tools. Their native hooks ask a separate broker to authorize a call and record its result.

In direct mode, the plugin runs as a separate Python program next to Relay, called a worker.
For each guarded tool:

1. It makes the model write a short statement of intent (an "intent") before
   it can call the tool.
2. It asks the council to approve that intent.
3. On approval, it verifies the writ, then resumes the application's tool or sends the call to the
   configured Executor. On denial it returns the Council's response to the application.
4. With a signing key, the worker keeps citable results in memory. On a later call, the model can
   select earlier receipts to send to the Council as certified evidence.

**Load and enable.** The bundled `relay-plugin.toml` registers
`nomos.council`. The manifest starts disabled. Register it, write its
configuration in `plugins.toml`, then enable it:

```sh
# Run in the root of the extracted bundle.
nemo-relay plugins add --user ./relay-plugin.toml
nemo-relay plugins enable nomos.council
```

Hermes and LangChain share the default direct mode. Enable the plugin in the Relay config loaded by
Hermes or by LangChain’s `NemoRelayMiddleware`. The shipped `nemo_relay_nomos/harnesses.example.toml`
guards all routed application tools and runs approved calls in the application. The Codex and Claude
Code profiles are experimental and disabled by default. Each requires cooperative mode and a reviewed
tool inventory.

The configuration names the council and executor, the agent's identity, the
guarded tools, the public keys the plugin trusts, and (optionally) the key the
plugin signs evidence with.
Secrets go in files that only the worker's user can read; the configuration
points at them. Bundles are not signed, so set the plugin's policy to
`attestation = "integrity_only"` for a bundle you trust, and
`startup = "required"` so Relay never runs without it. See the
[upstream plugin documentation](https://github.com/NVIDIA/Nomos/tree/main/integrations/nemo-relay#operator-configuration)
for every field and a complete example.

**Distributed artifacts.** A release has one `.tar.gz` archive for each
direct-mode catalog target (Linux x86_64, Linux ARM64 and macOS ARM64), each with a
`.sha256` checksum and a `.json` build record. The archive holds the Python
package, its locked dependency list, the runtime manifest, the configuration
schema, license notices and Python dependency attributions. The experimental native CLI
route requires Linux, separate broker configuration and operator readiness checks. Bundles include
the native operator guide at `docs/native-governance-integrator.md` and the gateway patches in
`patches/`. [Native operator guide](https://github.com/NVIDIA/Nomos/blob/main/integrations/nemo-relay/docs/native-governance-integrator.md)

## Build and test

This directory supplies the entry for the NeMo Relay Plugins catalog. Before publishing, set
`source.sha` in `release.toml` to the public Nomos commit to package. The all-zero value in
a development checkout is a placeholder.

Run the following command from the catalog repository after adding this entry. To build and
test directly in a Nomos checkout, run `make test` in `integrations/nemo-relay`.

```sh
uv run --locked python -m scripts.plugins run nomos-plugin
```

This command installs the plugin's locked environment and runs its tests. The
tests include an acceptance test that installs the plugin through the Relay
command-line tool and checks a governed tool call from start to finish against
local test services. Then it packages a bundle, extracts and installs it, sends
a model request through Relay, and checks that the guarded tool now requires an
intent. It also checks shutdown and removal, and that Relay rejects changed files.

To use newer plugin code, update `source.sha` to the commit you want. Set
`source.ref` to a branch name or to `refs/tags/<tag>`. Planning checks that a
tag resolves to the pinned commit. The ref records what to track; it does not
update the source on its own. Update `THIRD_PARTY_NOTICES.md` and the root
attribution files whenever you change the source commit.

The release version here can differ from the source package's version. A
`[relay]` setting changes only the Relay host used for tests.
