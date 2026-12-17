<!--
SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
-->

# Test the worker with published Relay 1.0.0

The worker uses the `nvidia.nemo.relay.worker.v1` protocol. The lock pins
the Python runtime, worker SDK, and CLI to
[NeMo Relay 1.0.0](https://github.com/NVIDIA/NeMo-Relay/releases/tag/1.0.0).
This release includes the tool execution context from
[Relay #1826](https://github.com/NVIDIA/NeMo-Relay/pull/1826) and the
identity-preserving Agent scope forks from
[Relay #1731](https://github.com/NVIDIA/NeMo-Relay/pull/1731).

## Install and test the worker

Run from `integrations/nemo-relay`:

```bash
uv sync --locked
make lint
make test
```

The installed-worker tests package the current source, approve the exact
temporary archive digest, and use the Relay CLI to install it into a fresh
configuration directory. The worker then runs as a separate process with
the installed SDK. Test fixtures provide Council decisions and harmless
callbacks. Keep the installed environment intact after Relay verifies it.

The signed replay test verifies that a matching grant can reach the callback,
a missing grant blocks it, and an explicit policy denial stays in force.
The separate in-process Core test verifies that the current Council issues
a signed grant and rejects duplicate approval IDs. These tests use a
claim-store double. PostgreSQL atomicity is covered in Council storage tests.

## Test the real Relay runtime and OPA

The Core tests require a current Nomos checkout and an OPA executable.
The fixture starts OPA on loopback with a temporary certificate, and the
Council verifies that certificate before sending structured arguments.
Use the [host approval validation commands](host-human-approval.md#validation)
with `NOMOS_TEST_HOST_APPROVED_CORE=1` and `NOMOS_TEST_CORE_POLICY=1` to
run both Core tests against the current Council.

The Response Cache moved out of Relay's built-in adaptive component. To
check ordering against the signed 1.0.0 cache plugin, enable this opt-in
test with an authenticated GitHub CLI session. Set `GH_CONFIG_DIR` to
your GH CLI config directory if it relies on a default XDG path. The
test isolates Relay's configuration while using that GitHub session to
download the public plugin release.

```bash
export NOMOS_TEST_RELAY_BIN="$PWD/.venv/bin/nemo-relay"
NOMOS_TEST_RELAY_RESPONSE_CACHE=1 uv run --locked pytest -q tests/test_host_approval_runtime.py
```
