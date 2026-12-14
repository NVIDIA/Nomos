#!/bin/sh
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

set -eu

# Run before the NGINX image's 20-envsubst-on-templates.sh. This alphabet is
# safe to substitute verbatim into a quoted NGINX value.
export LC_ALL=C
case "${MCP_PROXY_TOKEN:-}" in
    ''|*[!A-Za-z0-9_-]*)
        printf '%s\n' 'Set MONITOR_MCP_PROXY_TOKEN to a nonempty value containing only ASCII letters, digits, hyphens, or underscores. Generate a value with openssl rand -hex 32.' >&2
        exit 1
        ;;
esac
