# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Thin delegation wrapper to nomos.service.telemetry (Wave 1 compatibility)."""

from nomos.service.telemetry import RedisTelemetrySink

__all__ = ["RedisTelemetrySink"]
