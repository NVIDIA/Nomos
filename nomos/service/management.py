# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Dynamic council catalog management authorization and service."""

from __future__ import annotations

import hmac
import os
from pathlib import Path

from nomos.config.council_catalog_store import CouncilCatalogStore, CouncilCatalogStoreError
from nomos.config.settings import _resolve_env_reference
from nomos.service.schemas import (
    CouncilCatalogValidateInput,
    CouncilCreateInput,
    CouncilListInput,
    CouncilManagementOutput,
    CouncilPutProfileInput,
    CouncilSetEnabledInput,
    CouncilShowInput,
)

MANAGEMENT_ALLOW_UNAUTHENTICATED_READ_ENV = "COUNCIL_MANAGEMENT_ALLOW_UNAUTHENTICATED_READ"
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})


def resolve_allow_unauthenticated_read(override: bool | None, *, default: bool = True) -> bool:
    raw = os.environ.get(MANAGEMENT_ALLOW_UNAUTHENTICATED_READ_ENV, "").strip().lower()
    env_allowed = True if not raw else raw in _TRUE_VALUES
    if not env_allowed:
        return False
    if override is not None:
        return bool(override)
    return env_allowed if raw else default


def store_for_config(config_file: str) -> CouncilCatalogStore:
    """Build a file-backed dynamic council store for a catalog config path."""
    catalog_path = Path(str(_resolve_env_reference(config_file, default=config_file))).resolve()
    profile_dir = Path(
        os.environ.get("COUNCIL_DYNAMIC_PROFILE_DIR")
        or os.environ.get("NOMOS_COUNCIL_PROFILE_DIR")
        or str(catalog_path.parent / "councils")
    )
    return CouncilCatalogStore(catalog_path=catalog_path, profile_dir=profile_dir)


def authorize_management_call(
    provided_token: str,
    *,
    mutating: bool,
    management_token_env: str = "COUNCIL_MANAGEMENT_TOKEN",  # noqa: S107
    allow_unauthenticated_read: bool | None = None,
) -> str:
    """Return an error string when a catalog management call is not authorized."""
    if mutating and os.environ.get("COUNCIL_STORAGE_MODE", "redis").strip().lower() == "postgres":
        # Profile mutations write replica-local YAML files; with multiple
        # council replicas they would silently diverge. Until a shared
        # (PostgreSQL-backed) catalog store lands, postgres mode supports the
        # static read-only catalog only.
        return (
            "dynamic council management is disabled in postgres storage mode: "
            "profile mutations write replica-local files and would diverge "
            "across council replicas; manage the static catalog instead"
        )

    if not mutating and resolve_allow_unauthenticated_read(allow_unauthenticated_read):
        return ""

    expected = os.environ.get(management_token_env) or os.environ.get(
        "NOMOS_COUNCIL_MANAGEMENT_TOKEN"
    )
    if not expected:
        return (
            f"Council management token is not configured; set {management_token_env} "
            "or NOMOS_COUNCIL_MANAGEMENT_TOKEN"
        )
    if not provided_token or not hmac.compare_digest(provided_token.encode(), expected.encode()):
        return "Invalid or missing council management token"
    return ""


def _management_error(error: str, *, council_id: str = "") -> CouncilManagementOutput:
    return CouncilManagementOutput(
        success=False,
        council_id=council_id,
        error=error,
    )


class CatalogManagementService:
    """Transport-neutral service for dynamic council catalog management."""

    def __init__(
        self,
        config_file: str,
        *,
        management_token_env: str = "COUNCIL_MANAGEMENT_TOKEN",  # noqa: S107
        allow_unauthenticated_read: bool | None = None,
    ):
        self._store = store_for_config(config_file)
        self._management_token_env = management_token_env
        self._allow_unauthenticated_read = allow_unauthenticated_read

    def _authorize(
        self, provided_token: str, *, mutating: bool, require_token: bool = False
    ) -> str:
        return authorize_management_call(
            provided_token,
            mutating=mutating,
            management_token_env=self._management_token_env,
            allow_unauthenticated_read=False if require_token else self._allow_unauthenticated_read,
        )

    def list_councils(self, input_data: CouncilListInput) -> CouncilManagementOutput:
        auth_error = self._authorize(input_data.management_token, mutating=False)
        if auth_error:
            return _management_error(auth_error)
        try:
            catalog = self._store.load_catalog()
            return CouncilManagementOutput(
                success=True,
                default_council_id=catalog.default_council_id,
                councils=self._store.list_councils(catalog=catalog),
            )
        except CouncilCatalogStoreError as exc:
            return _management_error(str(exc))

    def show_council(self, input_data: CouncilShowInput) -> CouncilManagementOutput:
        auth_error = self._authorize(input_data.management_token, mutating=False)
        if auth_error:
            return _management_error(auth_error, council_id=input_data.council_id)
        try:
            catalog = self._store.load_catalog()
            return CouncilManagementOutput(
                success=True,
                default_council_id=catalog.default_council_id,
                council_id=input_data.council_id,
                council=self._store.show_council(input_data.council_id, catalog=catalog),
            )
        except CouncilCatalogStoreError as exc:
            return _management_error(str(exc), council_id=input_data.council_id)

    def create_council(self, input_data: CouncilCreateInput) -> CouncilManagementOutput:
        auth_error = self._authorize(input_data.management_token, mutating=True)
        if auth_error:
            return _management_error(auth_error, council_id=input_data.council_id)
        try:
            self._store.create_council(
                input_data.council_id,
                template=input_data.template,
                description=input_data.description,
                use_case=input_data.use_case,
                enabled=input_data.enabled,
                force=input_data.force,
            )
            return CouncilManagementOutput(
                success=True,
                council_id=input_data.council_id,
                council=self._store.show_council(input_data.council_id),
            )
        except CouncilCatalogStoreError as exc:
            return _management_error(str(exc), council_id=input_data.council_id)

    def put_council_profile(self, input_data: CouncilPutProfileInput) -> CouncilManagementOutput:
        auth_error = self._authorize(input_data.management_token, mutating=True)
        if auth_error:
            return _management_error(auth_error, council_id=input_data.council_id)
        try:
            self._store.update_council_profile(
                input_data.council_id,
                input_data.profile,
                enabled=input_data.enabled,
                metadata_updates={"source": "mcp"},
            )
            return CouncilManagementOutput(
                success=True,
                council_id=input_data.council_id,
                council=self._store.show_council(input_data.council_id),
            )
        except (CouncilCatalogStoreError, ValueError) as exc:
            return _management_error(str(exc), council_id=input_data.council_id)

    def set_council_enabled(self, input_data: CouncilSetEnabledInput) -> CouncilManagementOutput:
        auth_error = self._authorize(input_data.management_token, mutating=True)
        if auth_error:
            return _management_error(auth_error, council_id=input_data.council_id)
        try:
            self._store.set_enabled(input_data.council_id, input_data.enabled)
            return CouncilManagementOutput(
                success=True,
                council_id=input_data.council_id,
                council=self._store.show_council(input_data.council_id),
            )
        except CouncilCatalogStoreError as exc:
            return _management_error(str(exc), council_id=input_data.council_id)

    def validate_catalog(self, input_data: CouncilCatalogValidateInput) -> CouncilManagementOutput:
        # Validation can load every enabled screening catalog and return detailed diagnostics.
        auth_error = self._authorize(
            input_data.management_token, mutating=False, require_token=True
        )
        if auth_error:
            return _management_error(auth_error)
        try:
            catalog = self._store.validate()
            return CouncilManagementOutput(
                success=True,
                default_council_id=catalog.default_council_id,
                councils=self._store.list_councils(catalog=catalog),
            )
        except (CouncilCatalogStoreError, ValueError) as exc:
            return _management_error(str(exc))
