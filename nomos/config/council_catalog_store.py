# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""File-backed management helpers for dynamic council catalogs."""

from __future__ import annotations

import copy
import fcntl
import os
import re
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

import yaml  # type: ignore[import-untyped]

from nomos.config.settings import (
    CouncilCatalogSettings,
    CouncilSettings,
    ScreeningConfigurationError,
    load_council_catalog,
    load_council_yaml_mapping,
    resolve_catalog_council_settings,
    validate_council_deployment_preflight,
)
from nomos.system_one.client import SystemOneEvaluationError, load_effective_catalog
from nomos_runtime import DeploymentPreflightError, TLSConfigurationError

COUNCIL_ID_RE = re.compile(r"^[A-Za-z0-9_-](?:[A-Za-z0-9_-]|\.(?=[A-Za-z0-9_-]))*$")
DEFAULT_CATALOG_PATH = "configs/local_council_catalog.yaml"
DEFAULT_DYNAMIC_LEDGER_DIR = "/app/ledger"

_CATALOG_LOCK_GUARD = threading.Lock()
_CATALOG_THREAD_LOCKS: dict[Path, threading.Lock] = {}


def _catalog_thread_lock(catalog_path: Path) -> threading.Lock:
    key = catalog_path.resolve()
    with _CATALOG_LOCK_GUARD:
        lock = _CATALOG_THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _CATALOG_THREAD_LOCKS[key] = lock
        return lock


TEMPLATE_CONFIGS: dict[str, str] = {
    "strict-production": "configs/council.yaml",
    "default": "configs/council.yaml",
    "git-workflow-local": "configs/git_workflow_council.yaml",
}


class CouncilCatalogStoreError(Exception):
    """Expected operator-facing catalog management failure."""


def _read_council_mapping(path: Path) -> dict[str, Any]:
    try:
        return load_council_yaml_mapping(path)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise CouncilCatalogStoreError(str(exc)) from exc


def _validate_screening_profile(settings: CouncilSettings) -> None:
    """Check screening readiness without initializing a model client."""
    if not settings.system_one.screening.enabled:
        return
    try:
        load_effective_catalog(settings.system_one)
        settings.validate_screening_readiness()
    except ScreeningConfigurationError as exc:
        raise CouncilCatalogStoreError(str(exc)) from exc
    except (OSError, SystemOneEvaluationError, yaml.YAMLError) as exc:
        raise CouncilCatalogStoreError(
            f"Council {settings.council_id!r}: "
            "Could not load the decision-model screening question catalog"
        ) from exc
    except ValueError as exc:
        raise CouncilCatalogStoreError(f"Council {settings.council_id!r}: {exc}") from exc


def _profile_ref_uses_entry(ref: Path, entry: Path) -> bool:
    """Check whether reading a profile uses the directory entry replaced by a write."""
    visited: set[Path] = set()
    while True:
        ref = ref.parent.resolve() / ref.name
        if ref == entry:
            return True
        if ref in visited or not ref.is_symlink():
            return False
        visited.add(ref)
        ref = ref.parent / ref.readlink()


@dataclass(frozen=True)
class CouncilCatalogStore:
    """Manage a writable council catalog and generated profile files."""

    catalog_path: Path
    profile_dir: Path

    @classmethod
    def from_env(cls) -> CouncilCatalogStore:
        catalog_path = Path(
            os.environ.get("COUNCIL_CATALOG_PATH")
            or os.environ.get("NOMOS_COUNCIL_CATALOG_PATH")
            or DEFAULT_CATALOG_PATH
        )
        profile_dir = Path(
            os.environ.get("COUNCIL_DYNAMIC_PROFILE_DIR")
            or os.environ.get("NOMOS_COUNCIL_PROFILE_DIR")
            or str(catalog_path.parent / "councils")
        )
        return cls(catalog_path=catalog_path, profile_dir=profile_dir)

    @property
    def catalog_dir(self) -> Path:
        return self.catalog_path.parent

    def validate_council_id(self, council_id: str) -> str:
        if not COUNCIL_ID_RE.fullmatch(council_id):
            raise CouncilCatalogStoreError(
                "council_id must start with a letter, number, hyphen, or underscore, "
                "contain only letters, numbers, hyphen, underscore, or single non-trailing "
                "dots, and never use '..'"
            )
        return council_id

    @contextmanager
    def _mutation_lock(self) -> Iterator[None]:
        thread_lock = _catalog_thread_lock(self.catalog_path)
        with thread_lock:
            self.catalog_dir.mkdir(parents=True, exist_ok=True)
            lock_path = self.catalog_dir / f".{self.catalog_path.name}.lock"
            flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(lock_path, flags, 0o660)
            try:
                try:
                    # Shared across operator/council UIDs via COUNCIL_CONFIG_GID; no world access.
                    os.fchmod(fd, 0o660)  # nosec B103
                except PermissionError:
                    # Another UID in the shared config group may already own the lockfile.
                    pass
                lock_file = os.fdopen(fd, "a+", encoding="utf-8")
            except BaseException:
                os.close(fd)
                raise
            with lock_file:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def profile_path(self, council_id: str) -> Path:
        council_id = self.validate_council_id(council_id)
        path = (self.profile_dir / f"{council_id}.yaml").resolve()
        profile_root = self.profile_dir.resolve()
        if profile_root not in path.parents:
            raise CouncilCatalogStoreError("resolved profile path escaped profile directory")
        return path

    def load_catalog(self) -> CouncilCatalogSettings:
        return load_council_catalog(str(self.catalog_path))

    def load_raw_catalog(self) -> dict[str, Any]:
        if not self.catalog_path.exists():
            raise CouncilCatalogStoreError(f"catalog file not found: {self.catalog_path}")
        raw = _read_council_mapping(self.catalog_path)
        if "councils" not in raw or not isinstance(raw["councils"], dict):
            raise CouncilCatalogStoreError("catalog file must contain a councils mapping")
        return raw

    def _read_template(self, template: str) -> dict[str, Any]:
        try:
            template_path = TEMPLATE_CONFIGS[template]
        except KeyError as exc:
            known = ", ".join(sorted(TEMPLATE_CONFIGS))
            raise CouncilCatalogStoreError(
                f"unknown template {template!r}; known: {known}"
            ) from exc

        path = Path(template_path)
        if not path.is_absolute():
            candidate = self.catalog_dir / path
            path = candidate if candidate.exists() else Path.cwd() / path
        if not path.exists():
            raise CouncilCatalogStoreError(f"template config not found: {template_path}")
        return _read_council_mapping(path)

    def _relative_profile_ref(self, path: Path) -> str:
        try:
            return path.relative_to(self.catalog_dir.resolve()).as_posix()
        except ValueError:
            return str(path)

    @staticmethod
    def _profile_header(council_id: str) -> str:
        return f"# Nomos-managed Council profile: {council_id}\n"

    def _has_profile_header(self, path: Path, council_id: str) -> bool:
        header = self._profile_header(council_id).encode()
        try:
            with path.open("rb") as profile:
                return profile.read(len(header)) == header
        except FileNotFoundError:
            return False

    def _atomic_write_yaml(self, path: Path, data: dict[str, Any], *, header: str = "") -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        encoded = header + yaml.safe_dump(data, sort_keys=False)
        tmp = tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False)
        tmp_path = Path(tmp.name)
        try:
            with tmp:
                tmp.write(encoded)
            tmp_path.replace(path)
        finally:
            tmp_path.unlink(missing_ok=True)

    def _profile_references(self, councils: dict[str, Any]) -> dict[str, Path]:
        return {
            key: (self.catalog_dir / ref).resolve()
            for key, entry in councils.items()
            if isinstance(entry, dict) and isinstance(ref := entry.get("config_file"), str) and ref
        }

    def _publish_profile(
        self, council_id: str, profile: dict[str, Any], raw_catalog: dict[str, Any]
    ) -> None:
        """Replace an exclusively managed profile, or publish a fresh one through the index."""
        councils = raw_catalog["councils"]
        refs = self._profile_references(councils)
        active = refs.get(council_id)
        directory = self.profile_dir.resolve()
        canonical = directory / f"{council_id}.yaml"
        header = self._profile_header(council_id)
        try:
            if (
                active is not None
                and active.parent == directory
                and (
                    active == canonical
                    or re.fullmatch(r"\.nomos-managed-[0-9a-f]{32}\.yaml", active.name)
                )
                and councils[council_id] == {"config_file": self._relative_profile_ref(active)}
                and sum(path == active for path in refs.values()) == 1
                and self._has_profile_header(active, council_id)
            ):
                self._atomic_write_yaml(active, profile, header=header)
                return

            # Never overwrite an operator file, an alias, or a missing file named
            # by the current index. Exclusive creation also protects canonical
            # names when separate catalogs use the same profile directory.
            directory.mkdir(parents=True, exist_ok=True)
            candidate = canonical
            while True:
                if candidate not in refs.values():
                    try:
                        fd = os.open(candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                    except FileExistsError:
                        pass
                    else:
                        break
                candidate = directory / f".nomos-managed-{uuid4().hex}.yaml"
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    stream.write(header)
                    yaml.safe_dump(profile, stream, sort_keys=False)
            except BaseException:
                candidate.unlink(missing_ok=True)
                raise
        except OSError as exc:
            raise CouncilCatalogStoreError(
                f"Could not write the profile for {council_id!r}"
            ) from exc

        entry = {"config_file": self._relative_profile_ref(candidate)}
        try:
            self._atomic_write_yaml(
                self.catalog_path, {**raw_catalog, "councils": {**councils, council_id: entry}}
            )
        except OSError as exc:
            # A filesystem can report an ambiguous rename result. Remove only
            # this call's candidate, and only if the live index still excludes it.
            try:
                live_refs = self._profile_references(self.load_raw_catalog()["councils"])
            except (OSError, ValueError, CouncilCatalogStoreError):
                pass
            else:
                if candidate not in live_refs.values():
                    candidate.unlink(missing_ok=True)
            raise CouncilCatalogStoreError(
                f"Could not publish the profile for {council_id!r} in the Council index"
            ) from exc

    def _dynamic_ledger_path(self, council_id: str) -> str:
        ledger_dir = os.environ.get("COUNCIL_DYNAMIC_LEDGER_DIR", DEFAULT_DYNAMIC_LEDGER_DIR)
        if not ledger_dir:
            return ""
        return str(Path(ledger_dir) / f"{council_id}-ledger.jsonl")

    def _validate_profile_before_write(
        self,
        profile: dict[str, Any],
        *,
        raw_catalog: dict[str, Any] | None = None,
        council_id: str | None = None,
        entry_overrides: dict[str, Any] | None = None,
        run_preflight: bool = True,
    ) -> CouncilSettings:
        try:
            if raw_catalog is not None:
                effective_id = council_id or str(profile.get("council_id") or "")
                settings = resolve_catalog_council_settings(
                    raw_catalog,
                    effective_id,
                    profile,
                    entry_overrides=entry_overrides,
                    run_preflight=run_preflight,
                )
            else:
                settings = CouncilSettings.model_validate(profile)
                if run_preflight:
                    validate_council_deployment_preflight(settings)
        except (DeploymentPreflightError, TLSConfigurationError) as exc:
            raise CouncilCatalogStoreError(str(exc)) from exc
        if run_preflight:
            _validate_screening_profile(settings)
        return settings

    def create_council(
        self,
        council_id: str,
        *,
        template: str = "strict-production",
        description: str = "",
        use_case: str = "",
        enabled: bool = False,
        force: bool = False,
    ) -> CouncilSettings:
        """Create a profile file and add it to the catalog."""
        council_id = self.validate_council_id(council_id)
        with self._mutation_lock():
            raw_catalog = self.load_raw_catalog()
            if council_id in raw_catalog["councils"] and not force:
                raise CouncilCatalogStoreError(f"council {council_id!r} already exists")

            profile = copy.deepcopy(self._read_template(template))
            profile["council_id"] = council_id
            profile["enabled"] = enabled
            profile["require_auth"] = True
            profile["require_council_membership"] = True
            profile["ledger_path"] = self._dynamic_ledger_path(council_id)
            metadata = dict(profile.get("metadata") or {})
            metadata.update(
                {
                    "created_at": str(time.time()),
                    "template": template,
                    "description": description,
                    "use_case": use_case,
                }
            )
            profile["metadata"] = metadata

            # Validate schema + deployment preflight against resolved catalog settings before write.
            settings = self._validate_profile_before_write(
                profile,
                raw_catalog=raw_catalog,
                council_id=council_id,
            )
            self._publish_profile(council_id, profile, raw_catalog)
            return settings

    def update_council_from_file(
        self,
        council_id: str,
        source_path: Path,
        *,
        enabled: bool | None = None,
    ) -> CouncilSettings:
        """Replace a council profile with a validated YAML profile file."""
        council_id = self.validate_council_id(council_id)
        with self._mutation_lock():
            raw_catalog = self.load_raw_catalog()
            if not source_path.exists():
                raise CouncilCatalogStoreError(f"profile file not found: {source_path}")
            profile = _read_council_mapping(source_path)
            return self._update_council_profile_locked(
                council_id,
                profile,
                enabled=enabled,
                metadata_updates={"source": "file", "source_file": str(source_path)},
                raw_catalog=raw_catalog,
            )

    def _update_council_profile_locked(
        self,
        council_id: str,
        profile: dict[str, Any],
        *,
        enabled: bool | None = None,
        metadata_updates: dict[str, Any] | None = None,
        raw_catalog: dict[str, Any] | None = None,
    ) -> CouncilSettings:
        raw_catalog = raw_catalog if raw_catalog is not None else self.load_raw_catalog()
        profile = copy.deepcopy(profile)
        profile["council_id"] = council_id
        if enabled is not None:
            profile["enabled"] = enabled
        profile.setdefault("require_auth", True)
        profile.setdefault("require_council_membership", True)
        metadata = dict(profile.get("metadata") or {})
        metadata.update({"updated_at": str(time.time()), "source": "mcp"})
        if metadata_updates:
            metadata.update(metadata_updates)
        profile["metadata"] = metadata

        settings = self._validate_profile_before_write(
            profile,
            raw_catalog=raw_catalog,
            council_id=council_id,
        )
        self._publish_profile(council_id, profile, raw_catalog)
        return settings

    def update_council_profile(
        self,
        council_id: str,
        profile: dict[str, Any],
        *,
        enabled: bool | None = None,
        metadata_updates: dict[str, Any] | None = None,
        raw_catalog: dict[str, Any] | None = None,
    ) -> CouncilSettings:
        """Replace a council profile with a validated profile mapping."""
        council_id = self.validate_council_id(council_id)
        with self._mutation_lock():
            current = self.load_raw_catalog()
            if raw_catalog is not None and raw_catalog != current:
                raise CouncilCatalogStoreError(
                    "catalog changed since it was read; reload and retry"
                )
            return self._update_council_profile_locked(
                council_id,
                profile,
                enabled=enabled,
                metadata_updates=metadata_updates,
                raw_catalog=current,
            )

    def set_enabled(self, council_id: str, enabled: bool) -> CouncilSettings:
        council_id = self.validate_council_id(council_id)
        with self._mutation_lock():
            raw_catalog = self.load_raw_catalog()
            try:
                entry = raw_catalog["councils"][council_id]
            except KeyError as exc:
                raise CouncilCatalogStoreError(f"unknown council {council_id!r}") from exc
            if not isinstance(entry, dict) or not entry.get("config_file"):
                raise CouncilCatalogStoreError(
                    f"council {council_id!r} is not file-backed and cannot be toggled"
                )

            profile_ref = Path(str(entry["config_file"]))
            if not profile_ref.is_absolute():
                profile_ref = self.catalog_dir / profile_ref
            # Atomic replacement follows directory symlinks and replaces the
            # final entry itself, including a symlink at that position.
            profile_entry = profile_ref.parent.resolve() / profile_ref.name
            profile = _read_council_mapping(profile_entry)
            profile["enabled"] = enabled
            entry_overrides = {k: v for k, v in entry.items() if k != "config_file"}
            settings = self._validate_profile_before_write(
                profile,
                raw_catalog=raw_catalog,
                council_id=council_id,
                entry_overrides=entry_overrides or None,
                run_preflight=enabled,
            )
            if settings.enabled != enabled:
                raise CouncilCatalogStoreError(
                    f"cannot set enabled={enabled} for council {council_id!r}: "
                    f"catalog entry in {self.catalog_path} overrides enabled={settings.enabled!r}; "
                    "update the catalog entry directly"
                )
            if enabled:
                # A shared profile's flag also enables entries that inherit it.
                # Check those entries with their own overrides before publication.
                for other_id, other in raw_catalog["councils"].items():
                    if other_id == council_id or not isinstance(other, dict) or "enabled" in other:
                        continue
                    other_ref = other.get("config_file")
                    if not isinstance(other_ref, str) or not other_ref:
                        continue
                    if not _profile_ref_uses_entry(self.catalog_dir / other_ref, profile_entry):
                        continue
                    self._validate_profile_before_write(
                        profile,
                        raw_catalog=raw_catalog,
                        council_id=other_id,
                        entry_overrides={k: v for k, v in other.items() if k != "config_file"},
                    )
            header = (
                self._profile_header(council_id)
                if self._has_profile_header(profile_entry, council_id)
                else ""
            )
            self._atomic_write_yaml(profile_entry, profile, header=header)
            return settings

    def validate(self) -> CouncilCatalogSettings:
        """Check profiles and screening readiness for enabled Councils."""
        catalog = self.load_catalog()
        for settings in catalog.councils.values():
            if settings.enabled:
                _validate_screening_profile(settings)
        return catalog

    def list_councils(
        self, *, catalog: CouncilCatalogSettings | None = None
    ) -> list[dict[str, Any]]:
        loaded = catalog if catalog is not None else self.load_catalog()
        return [
            {
                "council_id": council_id,
                "default": council_id == loaded.default_council_id,
                "enabled": settings.enabled,
                "opa_policy_id": settings.opa.policy_id,
                "members": [member.id for member in settings.members],
                "ledger_path": settings.ledger_path,
                "metadata": settings.metadata,
            }
            for council_id, settings in sorted(loaded.councils.items())
        ]

    def show_council(
        self, council_id: str, *, catalog: CouncilCatalogSettings | None = None
    ) -> dict[str, Any]:
        council_id = self.validate_council_id(council_id)
        loaded = catalog if catalog is not None else self.load_catalog()
        try:
            settings = loaded.get(council_id)
        except KeyError as exc:
            raise CouncilCatalogStoreError(f"unknown council {council_id!r}") from exc
        return {
            **(
                {"tools": [tool.to_public_dict() for tool in settings.tools]}
                if settings.tools is not None
                else {}
            ),
            "council_id": council_id,
            "default": council_id == loaded.default_council_id,
            "enabled": settings.enabled,
            "opa_policy_id": settings.opa.policy_id,
            "guardrails": settings.guardrails.model_dump(),
            "members": [member.model_dump() for member in settings.members],
            "chairman": settings.chairman.model_dump(),
            "code_review": settings.code_review.model_dump(),
            "ledger_path": settings.ledger_path,
            "metadata": settings.metadata,
        }
