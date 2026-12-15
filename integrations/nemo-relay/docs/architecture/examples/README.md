<!--
SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
-->

# Recorded examples

The JSON files hold payloads captured from an application using the direct-mode plugin through the Relay host.

| Mark | Recorded from |
|---|---|
| 🧪 offline | the agent, the real Relay host and the packaged worker, against loopback Nomos services that speak the real wire contract; a capture-only worker entry dumps the plugin's in-memory tables after every call |
| 🌐 live | the same scripted calls against a Nomos deployment (an Astra Council and an OpenShell Executor): what a host can see, including real member votes |

Tokens are replaced by `<redacted>`, and the recording host's file paths by `/opt/relay/…` and
`/run/secrets/nomos/…`; the keys are test keys. [`../../build/architecture.py`](../../build/architecture.py)
renders the pages in [`docs/architecture/`](../README.md) from these files and from the current source, and fails on
any missing path, symbol or column. If the wire format or store tables change, capture new payloads through
the installed worker, redact credentials and host paths, and run `make docs` from the integration directory.
