# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Thin delegation wrapper to nomos.service.cli (Wave 1 compatibility)."""

from nomos.service.cli import interactive_session, main

__all__ = ["interactive_session", "main"]

if __name__ == "__main__":
    main()
