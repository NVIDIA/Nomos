// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

//! Request-only OpenShell middleware for isolated decision-model experiments.
//!
//! The service never forwards workload traffic or grants network permissions.
//! OpenShell owns enforcement; this crate returns decisions without mutations.
pub mod config;
pub mod context_budget;
pub mod context_reader;
pub mod extension_auth;
pub mod provider;
pub mod service;
pub mod strict_json;
pub mod timeouts;

pub(crate) fn sha256_hex(bytes: &[u8]) -> String {
    use sha2::{Digest, Sha256};

    const HEX: &[u8; 16] = b"0123456789abcdef";
    let digest = Sha256::digest(bytes);
    let mut encoded = String::with_capacity(digest.len() * 2);
    for byte in digest {
        encoded.push(char::from(HEX[usize::from(byte >> 4)]));
        encoded.push(char::from(HEX[usize::from(byte & 0x0f)]));
    }
    encoded
}

#[cfg(test)]
mod tests {
    #[test]
    fn sha256_hex_preserves_fixed_width_lowercase() {
        assert_eq!(
            super::sha256_hex(b"abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
    }
}

/// Vendored OpenShell wire types; see `proto/UPSTREAM.md` for provenance.
// Preserve upstream generated message layout; these variants are not used by
// the request-only implementation. Do not suppress lints on handwritten code.
#[allow(missing_docs, clippy::large_enum_variant)]
pub mod openshell {
    pub mod extension {
        pub mod v1 {
            tonic::include_proto!("openshell.extension.v1");
        }
    }
    pub mod middleware {
        pub mod v1 {
            tonic::include_proto!("openshell.middleware.v1");
        }
    }
}

/// Default accepted original request body size; independent of model token limits.
pub const DEFAULT_MAX_BODY_BYTES: u32 = 256 * 1024;
/// Default cap on each incoming and outgoing protobuf message.
pub const DEFAULT_MAX_GRPC_MESSAGE_BYTES: u32 = 512 * 1024;
