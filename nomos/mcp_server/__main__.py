# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Module execution entrypoint for ``python -m nomos.mcp_server``."""

from __future__ import annotations

from nomos.mcp_server.main import main

if __name__ == "__main__":
    raise SystemExit(main())
