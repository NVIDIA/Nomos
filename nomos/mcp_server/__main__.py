# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Module execution entrypoint for ``python -m nomos.mcp_server``."""

from __future__ import annotations

import importlib


def _run() -> int:
    # Load main dynamically so __main__ and main can share Lakos Level 12 cleanly.
    main_module = importlib.import_module("nomos.mcp_server.main")
    return int(main_module.main())


if __name__ == "__main__":
    raise SystemExit(_run())
