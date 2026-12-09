# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Thin delegation wrapper to nomos.service.errors (Wave 1 compatibility)."""

from nomos.service.errors import DEPENDENCY_TRANSPORT_ERRORS, DependencyUnavailableError

__all__ = ["DEPENDENCY_TRANSPORT_ERRORS", "DependencyUnavailableError"]
