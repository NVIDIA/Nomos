# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Runtime registry for routing requests to configured councils."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
from collections.abc import Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from pathlib import Path
from time import monotonic
from typing import Any, Literal

import anyio
import yaml  # type: ignore[import-untyped]

from nomos.config.settings import (
    CouncilCatalogSettings,
    _resolve_env_reference,
    load_council_catalog,
)
from nomos.llm.limiter import LimiterPool
from nomos.service.council_service import CouncilService, request_agent_token
from nomos.service.errors import DependencyUnavailableError
from nomos.service.schemas import (
    API_VERSION_V2,
    AuthorizeInput,
    AuthorizeOutput,
    ProposeIntentInput,
)

logger = logging.getLogger(__name__)
_default_load_council_catalog = load_council_catalog
_AUTH_RETRY_SECONDS = 1.0

StatEntry = tuple[str, str, bool, tuple[int, int, int, int, int] | None]
StatSignature = tuple[StatEntry, ...]


def _anchor_path(path: Path) -> Path:
    """Make a path absolute without lexically collapsing '..' across symlinks."""
    return path if path.is_absolute() else Path.cwd() / path


def _entry_stat(path: Path) -> StatEntry:
    """Capture unresolved path, realpath, existence, and POSIX stat fields."""
    unresolved = os.fspath(_anchor_path(path))
    try:
        realpath = os.path.realpath(unresolved)
        st = os.stat(unresolved)
        return (
            unresolved,
            realpath,
            True,
            (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size),
        )
    except OSError:
        return (unresolved, "", False, None)


def _extract_ref_paths(path: Path, raw: Any) -> tuple[Path, ...]:
    """Return sorted referenced profile paths matching load_council_catalog resolution."""
    if not isinstance(raw, dict):
        return ()
    councils = raw.get("councils")
    if not isinstance(councils, dict):
        return ()
    base_dir = path.resolve().parent
    refs: dict[str, Path] = {}
    for entry in councils.values():
        if not isinstance(entry, dict):
            continue
        config_file = entry.get("config_file")
        if not isinstance(config_file, str) or not config_file:
            continue
        ref = Path(config_file)
        if ref.is_absolute():
            refs[config_file] = _anchor_path(ref)
        else:
            refs[config_file] = _anchor_path(base_dir / ref)
    return tuple(ref_path for _, ref_path in sorted(refs.items()))


def _stat_signature(path: Path, ref_paths: tuple[Path, ...] = ()) -> StatSignature:
    """Compute a lock-free stat signature over the catalog and referenced profiles."""
    return (_entry_stat(path), *(_entry_stat(ref_path) for ref_path in ref_paths))


def _fingerprint_from_raw(
    path: Path,
    raw_bytes: bytes,
    raw: Any,
    ref_paths: tuple[Path, ...],
    *,
    base_dir_override: Path | None = None,
) -> str:
    """Compute stable SHA-256 fingerprint from already-read catalog bytes and profiles."""
    hasher = hashlib.sha256()
    # The path as configured, not where its symlinks lead today: a ConfigMap
    # mount moves to a new directory on every update, changed or not.
    hasher.update(str(path).encode())
    hasher.update(raw_bytes)
    if not isinstance(raw, dict) or not isinstance(raw.get("councils"), dict):
        return hasher.hexdigest()

    councils = raw["councils"]
    base_dir = base_dir_override if base_dir_override is not None else path.resolve().parent
    refs: dict[str, Path] = {}
    for entry in councils.values():
        if not isinstance(entry, dict):
            continue
        config_file = entry.get("config_file")
        if not isinstance(config_file, str) or not config_file:
            continue
        ref_path = Path(config_file)
        if not ref_path.is_absolute():
            ref_path = base_dir / ref_path
        refs[config_file] = ref_path

    # Hash in sorted config_file order, matching legacy _catalog_fingerprint.
    for name, ref_path in sorted(refs.items()):
        hasher.update(name.encode())
        if ref_path.exists():
            hasher.update(ref_path.read_bytes())
        else:
            hasher.update(b"<missing>")
    return hasher.hexdigest()


def _catalog_fingerprint(path: Path) -> str:
    """Return a stable hash of the catalog and referenced profile files."""
    raw_bytes = path.read_bytes()
    try:
        raw = yaml.safe_load(raw_bytes)
    except Exception:
        hasher = hashlib.sha256()
        hasher.update(str(path).encode())
        hasher.update(raw_bytes)
        return hasher.hexdigest()
    ref_paths = _extract_ref_paths(path, raw)
    return _fingerprint_from_raw(path, raw_bytes, raw, ref_paths)


_default_catalog_fingerprint = _catalog_fingerprint


def _read_candidate_state(
    path: Path,
    *,
    strict_yaml: bool = False,
    read_path: Path | None = None,
) -> tuple[StatSignature, tuple[Path, ...], str]:
    """Stat first, then read raw bytes once and compute ref_paths + fingerprint."""
    target = read_path or path
    cat_stat = _entry_stat(path)
    raw_bytes = target.read_bytes()
    try:
        raw = yaml.safe_load(raw_bytes)
    except Exception:
        if strict_yaml:
            raise
        hasher = hashlib.sha256()
        hasher.update(str(path).encode())
        hasher.update(raw_bytes)
        return (cat_stat,), (), hasher.hexdigest()
    ref_paths = _extract_ref_paths(target, raw)
    ref_stats = tuple(_entry_stat(ref_path) for ref_path in ref_paths)
    stat_sig: StatSignature = (cat_stat, *ref_stats)
    if _catalog_fingerprint is _default_catalog_fingerprint:
        fingerprint = _fingerprint_from_raw(
            path,
            raw_bytes,
            raw,
            ref_paths,
            base_dir_override=target.resolve().parent,
        )
    else:
        fingerprint = _catalog_fingerprint(target)
    return stat_sig, ref_paths, fingerprint


class _RequestScope:
    def __init__(self):
        self.active = True
        self.owner = asyncio.current_task()
        self.leases: set[tuple[CouncilRegistry, CouncilService]] = set()

    def acquire(self, registry: CouncilRegistry, service: CouncilService) -> None:
        if not self.active:
            raise RuntimeError("Council request scope has already closed")
        if self.owner is not asyncio.current_task():
            raise RuntimeError("Child tasks must enter their own council request scope")
        key = (registry, service)
        if key not in self.leases:
            self.leases.add(key)
            registry._lease_counts[service] = registry._lease_counts.get(service, 0) + 1
            registry._changed.clear()

    def release(self) -> None:
        self.active = False
        for registry, service in self.leases:
            registry._lease_counts[service] -= 1
            if not registry._lease_counts[service]:
                del registry._lease_counts[service]
                if service in registry._retired:
                    registry._schedule_close(service)
            registry._changed.set()
        self.leases.clear()


_request_scope: ContextVar[_RequestScope | None] = ContextVar("council_request_scope", default=None)


@asynccontextmanager
async def request_scope():
    """Scope service leases across a callback, including nested registry calls."""
    existing = _request_scope.get()
    if existing is not None and existing.active and existing.owner is asyncio.current_task():
        yield
        return
    scope = _RequestScope()
    token = _request_scope.set(scope)
    try:
        yield
    finally:
        scope.release()
        _request_scope.reset(token)


class CouncilRegistry:
    """Lazy service registry for one or more configured councils."""

    def __init__(
        self,
        catalog: CouncilCatalogSettings,
        catalog_path: Path | None = None,
        fingerprint: str | None = None,
        stat_signature: StatSignature | None = None,
        ref_paths: tuple[Path, ...] | None = None,
        on_authorize_output: Callable[[AuthorizeOutput], None] | None = None,
    ):
        self._catalog = catalog
        self._catalog_path = catalog_path
        self._on_authorize_output = on_authorize_output
        if catalog_path is None:
            self._fingerprint = fingerprint or ""
            self._stat_signature: StatSignature | None = None
            self._ref_paths: tuple[Path, ...] = ()
        elif fingerprint is not None:
            self._fingerprint = fingerprint
            self._stat_signature = stat_signature
            self._ref_paths = ref_paths or ()
        else:
            sig, refs, fp = _read_candidate_state(catalog_path)
            self._stat_signature = sig
            self._ref_paths = refs
            self._fingerprint = fp
        self._services: dict[str, CouncilService] = {}
        self._auth_retry_at: dict[str, float] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._reload_lock = asyncio.Lock()
        self._generation = 0
        self._closed = False
        self._owners = 0
        self._lease_counts: dict[CouncilService, int] = {}
        self._retired: set[CouncilService] = set()
        self._initializing: set[CouncilService] = set()
        self._close_tasks: dict[CouncilService, asyncio.Task[None]] = {}
        self._close_failed = False
        self._changed = asyncio.Event()
        self._changed.set()
        self._shutdown_task: asyncio.Task[None] | None = None
        # One pool per registry: every council in this process shares the
        # in-flight budget of each inference endpoint, and the pool survives
        # catalog reloads so rebuilt services keep the same limiters as
        # in-flight requests.
        self._limiter_pool = LimiterPool()

    def request_scope(self):
        """Hold selected services until the complete callback leaves this scope."""
        return request_scope()

    def retain_owner(self) -> None:
        if self._closed:
            raise RuntimeError("Council registry is closed")
        self._owners += 1

    async def release_owner(self) -> None:
        if self._owners <= 0:
            raise RuntimeError("Council registry owner released twice")
        self._owners -= 1
        if self._owners == 0:
            await self.aclose()

    def _retire(self, service: CouncilService) -> None:
        self._retired.add(service)
        if not self._lease_counts.get(service) and service not in self._initializing:
            self._schedule_close(service)

    def _schedule_close(self, service: CouncilService) -> None:
        if service in self._close_tasks:
            return

        async def close() -> None:
            try:
                await service.aclose()
            except Exception as exc:
                logger.error("Council service close failed: %s", type(exc).__name__)
                raise
            else:
                self._retired.discard(service)
            finally:
                self._changed.set()

        task = asyncio.create_task(close())
        self._close_tasks[service] = task

        def completed(done: asyncio.Task[None]) -> None:
            self._close_tasks.pop(service, None)
            if done.cancelled() or done.exception() is not None:
                self._close_failed = True
            self._changed.set()

        task.add_done_callback(completed)

    async def aclose(self) -> None:
        if self._shutdown_task is None or (
            self._shutdown_task.done()
            and (self._shutdown_task.cancelled() or self._shutdown_task.exception() is not None)
        ):
            self._close_failed = False
            self._closed = True
            self._generation += 1
            for service in list(self._services.values()):
                self._retire(service)
            self._services.clear()
            self._shutdown_task = asyncio.create_task(self._drain())
        cancellation: asyncio.CancelledError | None = None
        while True:
            try:
                # Shielded once cancelled: an anyio scope would otherwise
                # raise at every await and spin this loop until the drain ends.
                with anyio.CancelScope(shield=cancellation is not None):
                    await asyncio.shield(self._shutdown_task)
                break
            except asyncio.CancelledError as exc:
                cancellation = exc
                if self._shutdown_task.done():
                    self._shutdown_task.result()
                    break
        if cancellation is not None:
            # The caller's own cancellation, so the scope that issued it
            # still recognises it.
            raise cancellation

    async def _drain(self) -> None:
        while self._lease_counts or self._initializing:
            self._changed.clear()
            await self._changed.wait()
        # Initialization/lease release schedules the final retired services.
        for service in list(self._retired):
            self._schedule_close(service)
        while self._close_tasks:
            await asyncio.gather(*tuple(self._close_tasks.values()), return_exceptions=True)
            # gather may already be done before its queued completion callbacks
            # remove entries; yield so the drain cannot spin on finished tasks.
            await asyncio.sleep(0)
        if self._close_failed:
            raise RuntimeError("One or more council services failed to close")

    @property
    def default_council_id(self) -> str:
        return self._catalog.default_council_id

    @property
    def council_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._catalog.councils))

    def resolve_council_id(self, requested: str = "", *, require_explicit: bool = False) -> str:
        """Resolve and validate a requested council id."""
        if require_explicit and not requested:
            raise ValueError("council_id is required for v2 council API calls")
        council_id = requested or self.default_council_id
        if council_id not in self._catalog.councils:
            raise ValueError(
                f"Unknown council_id {council_id!r}. Known councils: {list(self.council_ids)}"
            )
        if not self._catalog.get(council_id).enabled:
            raise ValueError(f"Council {council_id!r} is disabled")
        return council_id

    def _load_candidate_snapshot(
        self,
    ) -> tuple[StatSignature, tuple[Path, ...], str, CouncilCatalogSettings | None]:
        assert self._catalog_path is not None
        stat_sig, ref_paths, fingerprint, catalog = _read_pinned_catalog_snapshot(
            self._catalog_path,
            strict_yaml=True,
            current_fingerprint=self._fingerprint,
        )
        assert stat_sig is not None
        return stat_sig, ref_paths, fingerprint, catalog

    async def reload_if_changed(self) -> bool:
        """Reload the catalog when stat metadata and content changed."""
        if self._closed:
            raise RuntimeError("Council registry is closed")
        if self._catalog_path is None:
            return False

        # Lock-free steady-state stat check: avoids lock contention and YAML/SHA-256 work.
        if (
            self._stat_signature is not None
            and _stat_signature(self._catalog_path, self._ref_paths) == self._stat_signature
        ):
            return False

        async with self._reload_lock:
            if self._closed:
                raise RuntimeError("Council registry is closed")
            if (
                self._stat_signature is not None
                and _stat_signature(self._catalog_path, self._ref_paths) == self._stat_signature
            ):
                return False

            stat_sig, ref_paths, fingerprint, catalog = await asyncio.to_thread(
                self._load_candidate_snapshot
            )
            if self._closed:
                raise RuntimeError("Council registry is closed")
            if catalog is None:
                # Identical remount (stat/realpath changed, content identical):
                # refresh stat signature only.
                self._stat_signature = stat_sig
                self._ref_paths = ref_paths
                return False

            self._catalog = catalog
            self._fingerprint = fingerprint
            self._stat_signature = stat_sig
            self._ref_paths = ref_paths
            # Future requests should use fresh CouncilService instances. In-flight
            # requests retain their existing object references.
            self._generation += 1
            for service in list(self._services.values()):
                self._retire(service)
            self._services.clear()
            self._auth_retry_at.clear()
            self._locks.clear()
            return True

    def describe(self) -> dict[str, Any]:
        """Return lightweight registry metadata for operator tooling."""
        return {
            "default_council_id": self.default_council_id,
            "councils": [
                {
                    "council_id": council_id,
                    "enabled": settings.enabled,
                    "opa_policy_id": settings.opa.policy_id,
                    "members": [member.id for member in settings.members],
                    "ledger_path": settings.ledger_path,
                    "metadata": settings.metadata,
                    "loaded": council_id in self._services,
                }
                for council_id, settings in sorted(self._catalog.councils.items())
            ],
        }

    async def get(
        self,
        council_id: str = "",
        *,
        purpose: Literal["read", "readiness", "managed_readiness"] = "read",
    ) -> CouncilService:
        """Select a current service; request_scope supplies its operation lifetime."""
        await self.reload_if_changed()
        return await self._get_current(council_id, purpose=purpose)

    async def get_transport_auth_service(self) -> CouncilService:
        """Use the default profile's account store even when its review tools are disabled."""
        await self.reload_if_changed()
        return await self._get_current("", purpose="transport")

    def set_authorize_observer(
        self,
        observer: Callable[[AuthorizeOutput], None] | None,
    ) -> None:
        if observer is not None and self._on_authorize_output is None:
            self._on_authorize_output = observer
            for service in (*self._services.values(), *self._initializing):
                service._on_authorize_output = self._dispatch_authorize_output

    def _dispatch_authorize_output(self, output: AuthorizeOutput) -> None:
        observer = self._on_authorize_output
        if observer is not None:
            observer(output)

    async def _retry_authentication(self, selected: str, service: CouncilService) -> None:
        """Retry Redis under the selection lock without retiring a live Council."""
        # Admission runs before bearer verification. Limit attempts even when
        # multiple requests are already waiting on the same lock.
        now = monotonic()
        if now < self._auth_retry_at.setdefault(selected, now + _AUTH_RETRY_SECONDS):
            return
        # Reload or shutdown can retire the service while Redis is connecting.
        lease = _RequestScope()
        lease.acquire(self, service)
        try:
            await service.retry_authentication()
        finally:
            lease.release()
            if self._services.get(selected) is service:
                if service.auth_available:
                    self._auth_retry_at.pop(selected, None)
                else:
                    self._auth_retry_at[selected] = monotonic() + _AUTH_RETRY_SECONDS

    def _lease(self, service: CouncilService) -> CouncilService:
        scope = _request_scope.get()
        if scope is not None:
            scope.acquire(self, service)
        return service

    async def _get_current(
        self,
        council_id: str,
        *,
        purpose: Literal["read", "readiness", "managed_readiness", "transport", "review"],
    ) -> CouncilService:
        """Select after the caller's reload check, rechecking generations on awaits."""
        while True:
            if self._closed:
                raise RuntimeError("Council registry is closed")
            generation = self._generation
            selected = (
                self.default_council_id
                if purpose == "transport"
                else self.resolve_council_id(council_id)
            )
            # Loaded reads (including the executor bootstrap key) neither start
            # nor wait for a Redis retry. Selection and leasing have no await.
            if purpose == "read" and selected in self._services:
                return self._lease(self._services[selected])
            lock = self._locks.setdefault(selected, asyncio.Lock())
            async with lock:
                if generation != self._generation:
                    continue
                settings = self._catalog.get(selected)
                needs_auth = purpose == "transport" or (
                    purpose in ("readiness", "managed_readiness")
                    and (settings.require_auth or bool(request_agent_token.get()))
                )
                service = self._services.get(selected)
                if service is None:
                    service_kwargs: dict[str, Any] = {"limiter_pool": self._limiter_pool}
                    # The shared executor key file represents the same default
                    # signer as the HTTP bootstrap endpoint.
                    if selected != self.default_council_id:
                        service_kwargs["export_public_key"] = False
                    if self._on_authorize_output is not None:
                        service_kwargs["on_authorize_output"] = self._dispatch_authorize_output
                    service = CouncilService(settings, **service_kwargs)
                    self._initializing.add(service)
                    try:
                        await service.init_redis()
                    except BaseException:
                        self._retire(service)
                        raise
                    finally:
                        self._initializing.discard(service)
                        if service in self._retired:
                            self._schedule_close(service)
                        self._changed.set()
                    if self._closed or generation != self._generation:
                        self._retire(service)
                        continue
                    self._services[selected] = service
                    if not service.auth_available:
                        self._auth_retry_at[selected] = monotonic() + _AUTH_RETRY_SECONDS
                if (purpose == "review" or needs_auth) and not service.auth_available:
                    if purpose == "readiness":
                        raise DependencyUnavailableError("Authentication")
                    await self._retry_authentication(selected, service)
                    if self._closed or generation != self._generation:
                        continue
                    if needs_auth and not service.auth_available:
                        raise DependencyUnavailableError("Authentication")
                return self._lease(service)

    async def service_for_propose(
        self,
        input_data: ProposeIntentInput,
        *,
        require_explicit: bool = False,
    ) -> tuple[CouncilService, ProposeIntentInput]:
        """Resolve a propose request to a service and normalized input."""
        await self.reload_if_changed()
        selected = self.resolve_council_id(
            input_data.council_id,
            require_explicit=require_explicit,
        )
        api_version = API_VERSION_V2 if require_explicit else input_data.api_version
        normalized = input_data.model_copy(
            update={"council_id": selected, "api_version": api_version}
        )
        return await self._get_current(selected, purpose="review"), normalized

    async def service_for_authorize(
        self,
        input_data: AuthorizeInput,
        *,
        require_explicit: bool = False,
    ) -> tuple[CouncilService, AuthorizeInput]:
        """Resolve an authorize request to a service and normalized input."""
        await self.reload_if_changed()
        selected = self.resolve_council_id(
            input_data.council_id,
            require_explicit=require_explicit,
        )
        api_version = API_VERSION_V2 if require_explicit else input_data.api_version
        normalized = input_data.model_copy(
            update={"council_id": selected, "api_version": api_version}
        )
        return await self._get_current(selected, purpose="review"), normalized


_registries: dict[Path, CouncilRegistry] = {}
_registry_lock: asyncio.Lock | None = None


def _get_registry_lock() -> asyncio.Lock:
    global _registry_lock
    if _registry_lock is None:
        _registry_lock = asyncio.Lock()
    return _registry_lock


def _read_pinned_catalog_snapshot(
    path: Path,
    *,
    strict_yaml: bool,
    current_fingerprint: str | None = None,
) -> tuple[StatSignature | None, tuple[Path, ...], str, CouncilCatalogSettings | None]:
    """Pin symlink target and retry transient OSError across ConfigMap rotations."""
    if load_council_catalog is not _default_load_council_catalog:
        if current_fingerprint is None:
            stat_sig, ref_paths, fingerprint = _read_candidate_state(path, strict_yaml=strict_yaml)
            return stat_sig, ref_paths, fingerprint, load_council_catalog(str(path))
        for _ in range(3):
            stat_sig, ref_paths, fingerprint = _read_candidate_state(path, strict_yaml=strict_yaml)
            if fingerprint == current_fingerprint:
                if _stat_signature(path, ref_paths) == stat_sig:
                    return stat_sig, ref_paths, fingerprint, None
                continue
            catalog = load_council_catalog(str(path))
            if _stat_signature(path, ref_paths) == stat_sig:
                return stat_sig, ref_paths, fingerprint, catalog
        raise RuntimeError("Catalog changed concurrently during reload")

    last_catalog: CouncilCatalogSettings | None = None
    for attempt in range(3):
        cat_stat = _entry_stat(path)
        pinned = Path(cat_stat[1]) if cat_stat[2] and cat_stat[1] else path
        try:
            stat_sig, ref_paths, fingerprint = _read_candidate_state(
                path,
                strict_yaml=strict_yaml,
                read_path=pinned,
            )
            if current_fingerprint is not None and fingerprint == current_fingerprint:
                if stat_sig[0] == cat_stat and _stat_signature(path, ref_paths) == stat_sig:
                    return stat_sig, ref_paths, fingerprint, None
                continue
            catalog = load_council_catalog(str(pinned))
            last_catalog = catalog
        except OSError:
            if attempt == 2:
                raise
            continue
        if stat_sig[0] == cat_stat and _stat_signature(path, ref_paths) == stat_sig:
            return stat_sig, ref_paths, fingerprint, catalog

    if current_fingerprint is None and last_catalog is not None:
        return None, (), "", last_catalog
    raise RuntimeError("Catalog changed concurrently during reload")


def _load_initial_catalog_state(
    path: Path,
) -> tuple[CouncilCatalogSettings, StatSignature | None, tuple[Path, ...], str]:
    """Load initial catalog and matching stat/fingerprint without A->B->A symlink skew."""
    stat_sig, ref_paths, fingerprint, catalog = _read_pinned_catalog_snapshot(
        path,
        strict_yaml=False,
        current_fingerprint=None,
    )
    assert catalog is not None
    return catalog, stat_sig, ref_paths, fingerprint


async def get_registry(
    config_file: str,
    *,
    on_authorize_output: Callable[[AuthorizeOutput], None] | None = None,
) -> CouncilRegistry:
    """Load and cache a registry for a council config path."""
    config_file = str(_resolve_env_reference(config_file, default=config_file))
    # Kept unresolved. On a Kubernetes ConfigMap mount the file is reached
    # through a `..data` symlink that an update repoints before deleting the
    # directory it named; a path resolved once names that deleted directory
    # for the rest of the process's life. Each read resolves it afresh.
    path = _anchor_path(Path(config_file))
    async with _get_registry_lock():
        if path not in _registries or _registries[path]._closed:
            catalog, stat_sig, ref_paths, fingerprint = _load_initial_catalog_state(path)
            _registries[path] = CouncilRegistry(
                catalog,
                path,
                fingerprint=fingerprint,
                stat_signature=stat_sig,
                ref_paths=ref_paths,
                on_authorize_output=on_authorize_output,
            )
        else:
            _registries[path].set_authorize_observer(on_authorize_output)
        return _registries[path]
