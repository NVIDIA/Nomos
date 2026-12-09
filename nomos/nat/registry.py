# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Thin delegation wrapper to nomos.service.registry (Wave 1 compatibility)."""

from nomos.config.settings import load_council_catalog
from nomos.service.council_service import CouncilService
from nomos.service.registry import (
    CouncilRegistry,
    _catalog_fingerprint,
    _get_registry_lock,
    _registries,
    _request_scope,
    _RequestScope,
    get_registry,
    request_scope,
)

__all__ = [
    "CouncilRegistry",
    "CouncilService",
    "_RequestScope",
    "_catalog_fingerprint",
    "_get_registry_lock",
    "_registries",
    "_request_scope",
    "get_registry",
    "load_council_catalog",
    "request_scope",
]
