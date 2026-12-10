# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

__all__ = ["NomosPlugin"]


def __getattr__(name: str) -> type:
    """Load the Relay plugin only when its public export is requested."""
    if name == "NomosPlugin":
        from .plugin import NomosPlugin

        return NomosPlugin
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
