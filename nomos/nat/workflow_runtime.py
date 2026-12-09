# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Thin delegation wrapper to nomos.service.workflow_runtime (Wave 1 compatibility)."""

from nomos.service.workflow_runtime import WorkflowRuntime, drain

__all__ = ["WorkflowRuntime", "drain"]
