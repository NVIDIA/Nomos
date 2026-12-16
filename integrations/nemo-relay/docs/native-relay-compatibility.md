<!-- SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Relay compatibility for native Responses streaming

Use the published Relay 1.0.0 gateway and worker SDK. The Responses codec in that
release tracks the terminal event as it forwards source frames, so native middleware
can buffer frames through end of stream before the collector sees them. The operator
still records the installed artifacts and verifies the gateway, worker canaries,
and coverage before enabling a native profile.

[Relay 1.0.0 Responses codec](https://github.com/NVIDIA/NeMo-Relay/blob/1.0.0/crates/codecs/src/openai_responses.rs) · [Operator readiness checks](native-governance-integrator.md)

## Historical Relay 0.11.2 compatibility build

The experimental Codex CLI profile uses OpenAI Responses. On Relay 0.11.2, that streaming path required the patch below.
Claude Code uses Anthropic Messages. Both profiles are disabled by default.

The native response hook buffers frames through end of stream before releasing them. Stock Relay
0.11.2 consults its downstream collector for the terminal event before that collector can see the
buffered frames. Apply the production patch to the Rust core and build the gateway CLI against it.
The Python SDK stays at 0.11.2.

## Verify the sources

Use fresh copies of the published crates in a build directory outside any existing checkout. The
recorded build used Rust/Cargo 1.96.0 and GCC 13.3. It also requires a C++ compiler, CMake,
pkg-config and protoc. Verify each SHA-256 before building.

| Artifact | SHA-256 |
|---|---|
| [nemo-relay 0.11.2 crate](https://crates.io/api/v1/crates/nemo-relay/0.11.2/download) | `56eb70dabdd64f8b51b58edc7a7708ff21bef3e4d9803c02b82c278133ab6ff1` |
| [nemo-relay-cli 0.11.2 crate](https://crates.io/api/v1/crates/nemo-relay-cli/0.11.2/download) | `dd3178d63dde2b35c06e02a6e5dc8d5d73e32e9e589c4773f3db169de6dd19a0` |
| [nemo-relay-types 0.11.2 crate](https://crates.io/api/v1/crates/nemo-relay-types/0.11.2/download) | `4c32a7682f245f615f2024910ed0f436687154c89c9171545732563a7627c0e9` |
| [Production patch](../patches/relay-0.11.2-responses-eof.patch) | `2c331f8a7d839865ce6b9c22546cc37f34ad39611831e2dc448bea4eba746ddc` |
| [Regression tests](../patches/relay-0.11.2-responses-eof-tests.patch) | `12a2fc4019e23b1912a467742a55f90d9f903a8545289f62d2f8c43673d85d7a` |

Extract each archive into its own directory, accepting only directories and regular files inside
the expected package root. Set `RELAY_CORE` and `RELAY_CLI` to the absolute paths of the two
extracted crates and `PATCHES` to this integration's absolute `patches` directory. The source
patches apply relative to the root of the core crate.

## Verify the regression

The core crate's tests include a fixture from the upstream workspace. From the verified types
crate, extract `tests/fixtures/diagnostics/read-queries.json` into a sibling `types` directory so
it is available at `$RELAY_CORE/../types/tests/fixtures/diagnostics/read-queries.json`.

```sh
git -C "$RELAY_CORE" apply --check "$PATCHES/relay-0.11.2-responses-eof-tests.patch"
git -C "$RELAY_CORE" apply "$PATCHES/relay-0.11.2-responses-eof-tests.patch"
cargo test --manifest-path "$RELAY_CORE/Cargo.toml" --locked --lib responses_completion_validation_
```

Two cases should fail on stock code and the two controls should pass. Apply the production patch
and rerun exactly those tests. All four should pass.

```sh
git -C "$RELAY_CORE" apply --check "$PATCHES/relay-0.11.2-responses-eof.patch"
git -C "$RELAY_CORE" apply "$PATCHES/relay-0.11.2-responses-eof.patch"
cargo test --manifest-path "$RELAY_CORE/Cargo.toml" --locked --lib responses_completion_validation_
```

The patched `src/codec/openai_responses.rs` must hash to
`412daaede86ebf3e6e63c650472d7d72fbdb8ab0954d3f20f95fe2548e7ffcbd`.

## Build the gateway

Verify the CLI crate's original `Cargo.lock` SHA-256 is
`59e74a6937e4151d25813c0989d84dd9c23424bb9d7cfd59d98f3c973a77fe3e`. Save a copy. In the
working lock, remove the `source` and `checksum` fields only from the `nemo-relay` 0.11.2 package
entry, which will resolve locally. Compare the parsed lock to the original and verify all other
package entries and fields are identical. Retain the lock and source digests with the build.

From the build directory, generate the Cargo override from the absolute path. Python handles
quoting, including spaces in directory names.

```sh
relay_override=$(python3 -c 'import json, sys; print("patch.crates-io.nemo-relay.path=" + json.dumps(sys.argv[1], ensure_ascii=False))' "$RELAY_CORE")
export CARGO_TARGET_DIR="$PWD/target"
cargo metadata --manifest-path "$RELAY_CLI/Cargo.toml" --locked --format-version 1 --config "$relay_override" > metadata.json
cargo build --manifest-path "$RELAY_CLI/Cargo.toml" --locked --release --config "$relay_override"
```

In `metadata.json`, require exactly one `nemo-relay` package at version 0.11.2 with `source: null`
and `manifest_path` equal to the patched core's Cargo.toml. Record the SHA-256 of
`$CARGO_TARGET_DIR/release/nemo-relay` on the deployment platform. Binary hashes vary by toolchain
and platform. Run the [operator readiness checks](native-governance-integrator.md) with that exact
gateway before using the native Responses route.

The earlier 0.11.1 comparison exercised 2,337 core tests with CLI features in isolated processes. Stock
had four failures, patched had two, and both had one ignored test. The remaining two failures
referenced fixtures missing from both published builds.
