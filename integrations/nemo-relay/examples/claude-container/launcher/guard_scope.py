# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Canonical reviewed tool selection shared by host inspection and container admission."""

import re


def exact_guard_scope(names):
    if names is None:
        return None
    if (
        not isinstance(names, list)
        or not names
        or any(not isinstance(n, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", n) for n in names)
        or len(names) != len(set(names))
    ):
        raise ValueError("guard scope requires a nonempty list of distinct exact Claude tool names")
    return sorted(names)
