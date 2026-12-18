<!--
SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
-->

# 1. Deployment and configuration

[← Architecture index](README.md)

Direct mode uses the three components below. The experimental Claude Code and Codex profiles also require a separately supervised broker and native hooks. [Native deployment](../native-governance-integrator.md)

| What | Where |
|---|---|
| the plugin **bundle**: `nemo_relay_nomos`, `pyproject.toml`, `uv.lock`, the manifest `relay-plugin.toml` | registered with the Relay CLI (C8) |
| a `nomos.council` entry in **`plugins.toml`**: Council and Executor, agent identity, guarded tools, trusted keys, optional signing key | read at every start (C3) |
| **secret files**, owner-only; `plugins.toml` only points at them | read at worker start only (validate, then register), never per call (C7) |

[Host-verified human approval](../host-human-approval.md) remains off by default.
It uses the published Relay 1.0 runtime and worker SDK and requires a verified
HTTPS connection to the Council. See [Relay 1.0 testing](../relay-1-source-testing.md)
for installation and test commands.

## Startup, event by event

```mermaid
sequenceDiagram
  actor Op as Operator
  participant CLI as nemo-relay CLI
  participant App as Application<br/>(Relay host in-process)
  participant W as Nomos worker<br/>(separate process)
  participant FS as Secret files

  rect rgb(245,245,245)
  Note over Op,CLI: Install (once per bundle version)
  Op->>CLI: plugins install file:bundle.tar.gz
  Note right of CLI: E1 · verify the bundle archive<br/>then install into a managed Python environment
  Op->>CLI: plugins enable nomos.council
  end

  rect rgb(240,246,255)
  Note over App,W: Every application start
  App->>App: plugin.initialize(PluginConfig(), plugins.toml)
  Note right of App: E2 · policy: startup=required<br/>stop startup if the worker is unavailable
  App->>W: spawn (minimal environment: PATH, TMPDIR, SSL_CERT_*)
  App->>W: Validate(config)
  Note right of W: E3 · diagnostics: schema → references → semantics
  W->>FS: read {"file": …} references (0600, owner-only, no symlinks)
  App->>W: Register(config)
  W->>FS: read the {"file": …} references again (diagnostics, then settings)
  Note right of W: open the in-memory store (no disk),<br/>load signing_key if configured<br/>(no secret file is read per call)
  Note right of W: E4 · register H2 unary/streaming (priority 10) and H3 (priority 90)
  W-->>App: registered
  end
```

### E1 · Install · C8

Relay verifies the archive before installing the worker and checks the manifest's artifact digest:

{{example manifest.json text lang=toml}}

`plugins install` installs the verified bundle into a managed Python environment. The tests install offline from a pinned wheelhouse, [`scripts/wheelhouse.sh`](../../scripts/wheelhouse.sh).

### E2 · Policy

`startup = "required"` stops application startup when the verified worker cannot start.

### E3 · Configuration · C3, C7

The `plugins.toml` a test host wrote for one run (secrets are `{"file": …}` references):

{{example plugins_toml.json text lang=toml}}

Every leaf can be written four ways, resolved by `values.resolve` when the settings are built:

```mermaid
flowchart LR
  leaf["a config value"] --> lit["literal<br/>&quot;agent-demo&quot;"]
  leaf --> env["{&quot;env&quot;: &quot;NOMOS_AUTH_TOKEN&quot;}"]
  leaf --> file["{&quot;file&quot;: &quot;/run/secrets/nomos-token&quot;}"]
  leaf --> enc["{&quot;encrypted&quot;: …, &quot;key_env&quot;: …}"]
  lit --> ok([used as is])
  env -->|"set in the worker's environment?"| ok
  env -->|"Relay strips worker env"| err1([⛔ diagnostic names the variable])
  file -->|"absolute, regular, owner-only, ≤ 64 KiB"| ok
  file --> err2([⛔ diagnostic names the file, never its content])
  enc --> todo([⛔ &quot;not supported yet&quot; · TODO])
```

{{code nemo_relay_nomos/values.py _from_file}}

| Relay fact | Consequence |
|---|---|
| managed workers keep only `PATH`, `TMPDIR`, `SSL_CERT_*` | `{"env"}` works in-process, not in a managed worker: use `{"file"}` (pinned by the installed-worker tests) |
| Relay (0.10, 0.11) rejects `writeOnly` under `anyOf` | secrets cannot be masked in Relay's editor; file references keep them out of the TOML |

The schema Relay validates against is `settings.SCHEMA` ([`settings.py`](../../nemo_relay_nomos/settings.py));
a pre-commit hook keeps `config.schema.json` identical. Diagnostics stop at the first failing stage and never quote a
value:

| Stage | Example |
|---|---|
| Schema | `guard.include: 'run_shell' is not of type 'array'` |
| References | `connection.auth_token: environment variable NOMOS_AUTH_TOKEN is not set in this process. Managed Relay workers start with a minimal environment …` |
| Semantics | `writ_handler.kind: custom writ handlers are not implemented yet` · `trust.valid_until: trust snapshot has expired` · `connection.mcp_url: http:// to a non-loopback host …` |
| Warnings | `connection.auth_token: a secret is written inline …` · `signing_key: no signing_key: evidence is disabled …` · `trust.council_public_key_source: the Council's key will be taken from connection.mcp_url …` |

### The trust snapshot

By default the plugin never trusts a key because a service sent it. The operator pins:

| Key | Verifies |
|---|---|
| the Council's Ed25519 public key | writs |
| each trusted Executor's public keys (several allow rotation) | execution evidence |
| `policy_version`, `valid_until` | a label and a hard expiry: after it, nothing is trusted and nothing runs |

Provision it out of band: the Executor keys from the Nomos deployment's executor registry, the Council key from
`council_get_public_key`, and a short `valid_until` (the test bed uses 7 days).

**Opt-in:** `council_public_key_source = "council"` replaces the pinned Council key with one the plugin fetches from
`council_get_public_key` on its first guarded call (C4) and keeps for the activation. It needs an `https://` (or
loopback) `mcp_url`, and `validate()` warns: whoever controls that endpoint controls approvals. Executor keys are always
pinned. Details: [`README.md`](../../README.md#operator-configuration).

### E4 · Registration · C6, C3

`register()` validates the configuration again, opens an empty SQLite `:memory:` store, loads `signing_key` if
configured, and registers the hooks. Relay 1.0 can replace a dead worker in the same activation. The
replacement opens a new store and rejects proposals whose bindings were held by the previous process.
The host must discard pending callbacks from the previous process or renew the Agent UUID before
submitting proposals to a replacement. Fresh proposals can be reviewed after it registers.
See [storage and recovery](07-storage-and-recovery.md).

| Hook | Relay API | Priority | Why |
|---|---|---|---|
| `correlate-request` (H2) | LLM execution intercept | 10 | captures the request and binds completed response tool-call IDs to its snapshot |
| `correlate-stream` (H2) | LLM stream execution intercept | 10 | captures the request and binds tool-call IDs after successful stream completion |
| `authorize-execution` | tool execution intercept | 90 | before Relay caches and guardrails: a cache hit must not skip Council review |

{{code nemo_relay_nomos/plugin.py NomosPlugin.register}}

Next: [model execution (H2)](02-request-path-h1.md).

## Connect to a Council Gateway that requires an agent bearer token

Set `auth_token` in the worker's connection settings to reference its agent
account token. The worker uses it in the HTTP bearer header on each MCP
request, including session initialization.

```toml
[plugins.dynamic.config.connection]
mcp_url = "https://nomos.example.com/mcp"
agent_id = "example-agent"
council_id = "council-prod"
auth_token = { file = "/run/secrets/nomos-agent-token" }
```
