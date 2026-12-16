<!--
SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
-->

# Test the worker with published Relay 1.0.0

The lock pins the Python runtime, worker SDK, and CLI to
[NeMo Relay 1.0.0](https://github.com/NVIDIA/NeMo-Relay/releases/tag/1.0.0).
This release provides the application execution context through
[Relay #1826](https://github.com/NVIDIA/NeMo-Relay/pull/1826).

From `integrations/nemo-relay`, run:

```bash
uv sync --locked
make lint
make test
```

The test runner builds a wheelhouse from the lock. The installed-worker test
packages the current source and approves the exact archive digest before Relay
installs it into a fresh environment. The worker connects to a loopback HTTPS
Council fixture and checks approved replay, an untrusted certificate, current
policy refusal, and a downstream interceptor that returns without executing
the tool. Business effects are synthetic.

For current Council and OPA integration, follow the
[host approval validation steps](host-human-approval.md#validation).

## Check ordering with the published Response Cache

This opt-in test installs Relay's signed Response Cache plugin from GitHub.
Use an authenticated GitHub CLI session. Set `GH_CONFIG_DIR` to your GitHub
CLI configuration directory if it uses the default path under `XDG_CONFIG_HOME`.
The test isolates Relay's own configuration.

```bash
NOMOS_TEST_RELAY_RESPONSE_CACHE=1 scripts/test.sh tests/test_host_approval_runtime.py
```

The installed cache can return values before later middleware runs. The test
verifies that an untrusted or malformed approval still reaches the worker's
authorization checks first.
