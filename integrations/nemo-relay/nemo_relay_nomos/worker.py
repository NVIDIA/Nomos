# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import importlib.metadata
import json
import math
import os
import re
import signal
import stat
import sys
import tempfile
import time
from collections.abc import Callable
from copy import deepcopy
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any, Literal, NoReturn
from uuid import UUID, uuid4

from nemo_relay_plugin import serve_plugin

from .llm_request import nomos_field
from .native_codec import project_claude_tool
from .native_contracts import (
    Activation,
    BrokerPort,
    BrokerRefusal,
    ExcludedToolOffer,
    ExecutionContext,
    NativeError,
    NativeLimits,
    NativeToolBinding,
    RegistrationManifest,
    RelayPolicy,
    RequestBinding,
    RequestHandle,
    SessionBinding,
    claude_child_session,
    valid_guarded_tool_names,
)
from .native_relay import NativeRelayAdapter
from .native_rpc import BrokerClient
from .plugin import NomosPlugin
from .values import checked_excluded_offers, resolve
from .wire import canonical, sha256_hex


def _join_fail(
    code: str = "native_binding_invalid", status: Literal["not_executed", "unknown"] = "not_executed"
) -> NoReturn:
    raise NativeError(code, status, "Native transport binding refused.")


def _join_text(value: Any) -> str:
    if type(value) is not str or not value or not value.strip():
        _join_fail()
    return value


def _join_object(value: Any, keys: tuple[str, ...]) -> dict:
    if type(value) is not dict or set(value) != set(keys):
        _join_fail()
    return value


def _join_json(value: Any) -> bytes:
    """Strict finite JSON before registry mutation; never include input in errors."""
    pending, nodes = [(value, 0)], 0
    while pending:
        item, depth = pending.pop()
        nodes += 1
        if depth > 64 or nodes > 65536:
            _join_fail()
        if type(item) is dict:
            if any(type(key) is not str for key in item):
                _join_fail()
            pending.extend((child, depth + 1) for child in (*item.keys(), *item.values()))
        elif type(item) is list:
            pending.extend((child, depth + 1) for child in item)
        elif type(item) is float:
            if not math.isfinite(item):
                _join_fail()
        elif type(item) is int:
            try:
                if len(str(abs(item))) > 640:
                    _join_fail()
            except ValueError:
                _join_fail()
        elif type(item) is str:
            try:
                item.encode("utf-8")
            except UnicodeError:
                _join_fail()
        elif item is not None and type(item) is not bool:
            _join_fail()
    try:
        return canonical(value)
    except (ValueError, TypeError, UnicodeError, RecursionError):
        _join_fail()


def _join_session(value: Any) -> SessionBinding:
    item = _join_object(value, ("activation_id", "epoch", "subject", "native_session_id", "native_agent_id"))
    return SessionBinding(**{key: _join_text(text) for key, text in item.items()})


def _join_binding(value: Any) -> RequestBinding:
    item = _join_object(value, ("session", "request_id", "attempt_id", "route_id"))
    return RequestBinding(
        _join_session(item["session"]),
        _join_text(item["request_id"]),
        _join_text(item["attempt_id"]),
        _join_text(item["route_id"]),
    )


def _join_handle(value: Any) -> RequestHandle:
    item = _join_object(value, ("binding", "turn_token", "schemas_sha256", "policy_sha256", "context_sha256"))
    token = _join_text(item["turn_token"])
    if not re.fullmatch(r"nt_[0-9a-f]{32}", token):
        _join_fail()
    for key in ("schemas_sha256", "policy_sha256", "context_sha256"):
        if type(item[key]) is not str or not re.fullmatch(r"[0-9a-f]{64}", item[key]):
            _join_fail()
    return RequestHandle(
        _join_binding(item["binding"]),
        token,
        item["schemas_sha256"],
        item["policy_sha256"],
        item["context_sha256"],
    )


def _join_parameters(definition: dict) -> tuple[str, str, dict]:
    if definition.get("type") == "function" and type(definition.get("function")) is dict:
        function = definition["function"]
        api, name, schema = "openai_chat", function.get("name"), function.get("parameters")
    elif definition.get("type") == "function":
        api, name, schema = "openai_responses", definition.get("name"), definition.get("parameters")
    elif "input_schema" in definition and definition.get("type", "custom") == "custom":
        api, name, schema = "anthropic_messages", definition.get("name"), definition.get("input_schema")
    else:
        _join_fail()
    if type(schema) is not dict or schema.get("type") != "object":
        _join_fail()
    props, required = schema.get("properties", {}), schema.get("required", [])
    if (
        type(props) is not dict
        or type(required) is not list
        or any(type(key) is not str for key in required)
        or len(required) != len(set(required))
    ):
        _join_fail()
    return api, _join_text(name), schema


class _NativeCancellationBroker:
    """One route's bounded cancellation attempts, shared by its existing owners."""

    def __init__(self, broker: BrokerPort) -> None:
        self._broker = broker
        self._lock = asyncio.Lock()
        self._cancellations: dict[RequestBinding, tuple[RequestHandle, asyncio.Task]] = {}
        self._opening: set[asyncio.Task] = set()
        self._opens_drained = asyncio.Event()
        self._opens_drained.set()
        self._closed = self._uncertain = False

    async def _cancel_once(self, payload: dict) -> dict:
        try:
            result = await self._broker.call("request.cancel", payload)
            if type(result) is not dict or set(result) != {"cancelled"} or result["cancelled"] is not True:
                raise ValueError("invalid cancellation acknowledgment")
            return {"cancelled": True}
        except BaseException:
            self._uncertain = True
            _join_fail("native_binding_uncertain", "unknown")

    async def _open(self, payload: dict) -> dict:
        # A waiter can disappear while the broker allocates a handle. Keep the
        # original issued binding, and use a late exact reply for cleanup only.
        try:
            result = await self._broker.call("request.open", payload)
            handle = _join_handle(_join_object(result, ("request",))["request"])
            if handle.binding != _join_binding(payload["binding"]):
                _join_fail()
        except BaseException as exc:
            if (
                isinstance(exc, BrokerRefusal)
                and exc.code == "session_requires_reconciliation"
                and exc.execution_status == "unknown"
            ):
                # The broker authenticated this refusal before allocating a new handle.
                # The adapter decides whether its route supports reconciliation.
                raise
            self._uncertain = True
            _join_fail("native_binding_uncertain", "unknown")
        return result

    async def _cancel_undelivered(self, opening: asyncio.Task) -> None:
        result = await opening  # Only _open can produce a validated, exact handle.
        await self.call(
            "request.cancel", {"request": result["request"], "reason": "native_binding_uncertain"}
        )

    def _opened(self, task: asyncio.Task) -> None:
        self._opening.discard(task)
        if not self._opening:
            self._opens_drained.set()
        if task.done() and not task.cancelled():
            task.exception()  # Retrieve failures even when the original waiter was cancelled.

    async def call(self, method: str, payload: dict) -> dict:
        if method == "request.cancel":
            record = _join_object(payload, ("request", "reason"))
            handle = _join_handle(record["request"])
            _join_text(record["reason"])
            async with self._lock:
                held = self._cancellations.get(handle.binding)
                if held is not None and held[0] != handle:
                    _join_fail("native_binding_invalid")
                task = held[1] if held is not None else None
                if task is None:
                    if len(self._cancellations) >= 1024:
                        _join_fail("native_binding_capacity")
                    # Mark attempted before any await; duplicates wait on this
                    # same actual RPC, including an uncertain terminal outcome.
                    task = asyncio.create_task(self._cancel_once(deepcopy(record)))
                    self._cancellations[handle.binding] = (handle, task)
            try:
                return deepcopy(await asyncio.shield(task))
            except asyncio.CancelledError:
                self._uncertain = True
                raise
        if self._closed or self._uncertain:
            _join_fail("native_binding_uncertain", "unknown")
        if method == "request.open":
            if len(self._opening) >= 64:
                _join_fail("native_binding_capacity")
            task = asyncio.create_task(self._open(deepcopy(payload)))
            self._opening.add(task)
            self._opens_drained.clear()
            try:
                result = await asyncio.shield(task)
                if self._closed or self._uncertain:
                    await self._cancel_undelivered(task)
                    _join_fail("native_binding_uncertain", "unknown")
                return result
            except asyncio.CancelledError:
                self._uncertain = True
                # Hand ownership to cleanup even if the exact reply was already
                # ready when the caller lost the shield. The caller can exit now.
                cleanup = asyncio.create_task(self._cancel_undelivered(task))
                self._opening.add(cleanup)
                cleanup.add_done_callback(self._opened)
                raise
            finally:
                self._opened(task)
        result = await self._broker.call(method, payload)
        if self._closed or self._uncertain:
            _join_fail("native_binding_uncertain", "unknown")
        return result

    async def close(self) -> None:
        self._closed = True
        # An opening can transfer its reply to a cleanup task during this wait.
        await self._opens_drained.wait()
        await asyncio.gather(*(item[1] for item in self._cancellations.values()), return_exceptions=True)


@dataclass
class _JoinEntry:
    binding: RequestBinding
    original: bytes
    created: float
    stage: str = "request"
    handle: RequestHandle | None = None
    augmented: bytes = b""


class _NativeBindingResolver:
    """Private bounded transport join. Broker remains the sole authorization authority."""

    def __init__(
        self,
        broker: BrokerPort,
        *,
        activation: Activation,
        session: SessionBinding,
        route_id: str,
        limits: NativeLimits,
        policy: RelayPolicy,
        clock: Callable[[], float],
        random_id: Callable[[], str],
    ):
        if (
            type(activation) is not Activation
            or type(session) is not SessionBinding
            or activation.guarantee_level != "cooperative"
            or session.activation_id != activation.activation_id
            or session.epoch != activation.epoch
        ):
            _join_fail()
        for text in (*asdict(session).values(), route_id):
            _join_text(text)
        defaults = NativeLimits.for_profile(activation.profile)
        for field in fields(defaults):
            value, maximum = getattr(limits, field.name), getattr(defaults, field.name)
            if (
                type(value) not in (int, float)
                or not math.isfinite(value)
                or not 0 < value <= maximum
                or (type(maximum) is int and type(value) is not int)
            ):
                _join_fail()
        for names in (
            policy.guarded_tools,
            policy.control_tools,
            policy.supported_tools,
            policy.allowed_apis,
        ):
            if (
                type(names) is not tuple
                or any(type(name) is not str or not name for name in names)
                or len(set(names)) != len(names)
            ):
                _join_fail()
        if (
            (not policy.guarded_tools and policy.guarded_tool_names is None)
            or not valid_guarded_tool_names(policy.guarded_tool_names)
            or (policy.guarded_tool_names is not None and not policy.observed_tool_inventory)
            or type(policy.observed_tool_inventory) is not bool
            or (
                policy.observed_tool_inventory
                and (
                    activation.profile != "native-claude-2.1.318-cooperative-v1"
                    or policy.allowed_apis != ("anthropic_messages",)
                    or (policy.guarded_tool_names is None and policy.control_tools)
                    or (
                        policy.guarded_tool_names is not None
                        and set(policy.guarded_tools)
                        != set(policy.supported_tools).intersection(policy.guarded_tool_names)
                    )
                    or policy.excluded_offers
                )
            )
            or set(policy.guarded_tools) & set(policy.control_tools)
            or set(policy.guarded_tools) | set(policy.control_tools) != set(policy.supported_tools)
            or type(policy.evidence_enabled) is not bool
            or not policy.allowed_apis
            or set(policy.allowed_apis) - {"openai_chat", "openai_responses", "anthropic_messages"}
        ):
            _join_fail()
        self._broker, self._activation, self._session, self._route = broker, activation, session, route_id
        self._limits, self._policy, self._clock, self._random_id = limits, deepcopy(policy), clock, random_id
        self._lock = asyncio.Lock()
        self._entries: dict[bytes, _JoinEntry] = {}
        self._tokens: dict[str, bytes] = {}
        self._ids: set[str] = set()
        self._bytes, self._admissions = 0, 0
        self._last_clock: float | None = None
        self._poisoned = False

    def _now(self) -> float:
        if self._poisoned or (
            isinstance(self._broker, _NativeCancellationBroker) and self._broker._uncertain
        ):
            _join_fail("native_binding_uncertain", "unknown")
        try:
            value = self._clock()
            valid = type(value) in (int, float) and math.isfinite(value)
        except Exception:
            valid, value = False, 0.0
        if not valid or (self._last_clock is not None and value < self._last_clock):
            self._poisoned = True
            _join_fail("native_binding_uncertain", "unknown")
        self._last_clock = value
        return value

    def _schemas(self, value: Any, *, augmented: bool) -> tuple[list[dict], bytes]:
        if type(value) is not list or (not value and not self._policy.observed_tool_inventory):
            _join_fail()
        encoded = _join_json(value)
        if len(encoded) > self._limits.schema_bytes:
            _join_fail("native_binding_capacity")
        seen, guarded = set(), False
        for item in value:
            row = _join_object(item, ("tool_name", "definition", "guarded"))
            name = _join_text(row["tool_name"])
            if name in seen or type(row["guarded"]) is not bool or type(row["definition"]) is not dict:
                _join_fail()
            if self._policy.observed_tool_inventory:
                expected_guard = (
                    self._policy.guarded_tool_names is None or name in self._policy.guarded_tool_names
                )
                if row["guarded"] != expected_guard or "input_schema" not in row["definition"]:
                    _join_fail()
            elif name not in self._policy.supported_tools or row["guarded"] != (
                name in self._policy.guarded_tools
            ):
                _join_fail()
            api, encoded_name, schema = _join_parameters(row["definition"])
            if encoded_name != name:
                _join_fail()
            if (
                not augmented
                and row["guarded"]
                and ("nomos" in schema.get("properties", {}) or "nomos" in schema.get("required", []))
            ):
                _join_fail()
            guarded |= row["guarded"]
            seen.add(name)
        if not guarded and not self._policy.observed_tool_inventory:
            _join_fail()
        return deepcopy(value), encoded

    async def close(self) -> None:
        async with self._lock:
            self._poisoned = True
            first_error = None
            for entry in self._entries.values():
                if entry.stage in ("request", "awaiting_execution", "executing"):
                    self._retire(entry, "cancelled")
                    try:
                        await self._cancel(entry, "native_worker_stopped")
                    except NativeError as exc:
                        if first_error is None:
                            first_error = exc
            if first_error is not None:
                raise first_error

    def _scope(self, scope: Any) -> tuple[str, dict]:
        if type(scope) is not dict or type(scope.get("phase")) is not str:
            _join_fail()
        phase = scope["phase"]
        extra = {
            "request": ("original_schemas",),
            "request_bound": ("request", "original_schemas", "augmented_schemas"),
            "complete": ("augmented_schemas",),
            "stream": ("augmented_schemas",),
            "finished": ("request",),
            "cancelled": ("request",),
        }
        if phase not in extra:
            _join_fail()
        tool_free = (
            self._policy.observed_tool_inventory
            and phase in ("complete", "stream")
            and isinstance(scope.get("augmented_schemas"), list)
            and all(
                isinstance(row, dict) and row.get("guarded") is False for row in scope["augmented_schemas"]
            )
        )
        session = self._session
        if phase == "request" and self._policy.observed_tool_inventory and "claude_child" in scope:
            extra[phase] = (*extra[phase], "claude_child")
            child = _join_object(scope["claude_child"], ("session_id", "agent_id"))
            if child["session_id"] != session.native_session_id:
                _join_fail("native_binding_unavailable")
            session = claude_child_session(session, child["agent_id"])
        keys = ("phase", "scope_stack_id", "parent_scope_id", "scopes", *extra[phase])
        _join_object(scope, (*keys, "tool_free_turn") if tool_free else keys)
        for key in ("scope_stack_id", "parent_scope_id"):
            if scope[key] is not None:
                _join_text(scope[key])
        if type(scope["scopes"]) is not list:
            _join_fail()
        for item in scope["scopes"]:
            record = _join_object(item, ("scope_id", "scope_type"))
            _join_text(record["scope_id"])
            _join_text(record["scope_type"])
        _join_json(scope)
        data: dict[str, Any] = {"session": session}
        if tool_free:
            token = _join_text(scope["tool_free_turn"])
            if not re.fullmatch(r"nt_[0-9a-f]{32}", token):
                _join_fail()
            data["tool_free_turn"] = token
        if "original_schemas" in scope:
            data["original"], data["original_bytes"] = self._schemas(
                scope["original_schemas"], augmented=False
            )
        if "augmented_schemas" in scope:
            data["augmented"], data["augmented_bytes"] = self._schemas(
                scope["augmented_schemas"], augmented=True
            )
        if "request" in scope:
            handle = _join_handle(scope["request"])
            actual = handle.binding.session
            if self._policy.observed_tool_inventory and actual != session:
                session = claude_child_session(session, actual.native_agent_id)
            if actual != session or handle.binding.route_id != self._route:
                _join_fail("native_binding_unavailable")
            data["handle"], data["key"] = handle, _join_json(asdict(handle.binding))
        return phase, data

    def _retire(self, entry: _JoinEntry, stage: str) -> None:
        self._bytes -= len(entry.original) + len(entry.augmented)
        entry.original, entry.augmented, entry.stage = b"", b"", stage

    async def _cancel(self, entry: _JoinEntry, reason: str) -> None:
        if entry.handle is None:
            return
        try:
            result = await self._broker.call(
                "request.cancel", {"request": asdict(entry.handle), "reason": reason}
            )
            if type(result) is not dict or set(result) != {"cancelled"} or result["cancelled"] is not True:
                raise ValueError("invalid cancellation acknowledgment")
        except (Exception, asyncio.CancelledError):
            self._poisoned = True
            _join_fail("native_binding_uncertain", "unknown")

    async def _expire(self, arriving_handle: RequestHandle | None) -> float:
        # Entries are inserted in monotonic admission order. Refresh after
        # every wait so later entries cannot use a pre-cancellation deadline.
        now = self._now()
        for entry in self._entries.values():
            if (
                entry.stage in ("request", "awaiting_execution", "executing")
                and now - entry.created >= self._limits.response_seconds
            ):
                # H1 may supply the broker's handle on this very scan. Retain it
                # only for cancellation and the adapter's exact terminal notification.
                if (
                    entry.handle is None
                    and arriving_handle is not None
                    and arriving_handle.binding == entry.binding
                ):
                    entry.handle = arriving_handle
                self._retire(entry, "expired")
                await self._cancel(entry, "native_binding_expired")
                now = self._now()
        return now

    async def abort_unbound(self, binding: RequestBinding) -> bool:
        """Release just the provisional slot on a confirmed refusal. IDs stay spent."""
        async with self._lock:
            entry = self._entries.get(_join_json(asdict(binding)))
            if entry is not None and entry.stage == "request" and entry.handle is None:
                self._retire(entry, "cancelled")
                return True
            return False

    def _expected_augmented(self, original: list[dict], token: str) -> bytes:
        expected = deepcopy(original)
        for row in expected:
            if self._policy.guarded_tool_names is not None and not row["guarded"]:
                continue
            if self._policy.observed_tool_inventory and row["guarded"]:
                row["definition"] = project_claude_tool(
                    row["definition"], token, self._policy.evidence_enabled
                )
                continue
            _, _, schema = _join_parameters(row["definition"])
            schema["properties"] = dict(schema.get("properties", {}))
            schema["required"] = list(schema.get("required", []))
            if row["guarded"]:
                schema["properties"]["nomos"] = deepcopy(
                    nomos_field(self._policy.evidence_enabled, require_turn=True)
                )
                schema["properties"]["nomos"]["properties"]["turn"]["const"] = token
                schema["required"].append("nomos")
        return _join_json(expected)

    async def resolve(self, scope: dict) -> RequestBinding:
        if self._poisoned and (
            type(scope) is not dict or scope.get("phase") not in ("cancelled", "request_bound")
        ):
            _join_fail("native_binding_uncertain", "unknown")
        phase, data = self._scope(scope)
        async with self._lock:
            entry = self._entries.get(data.get("key"))
            if (
                phase == "cancelled"
                and entry is not None
                and entry.handle == data["handle"]
                and entry.stage in ("expired", "cancelled")
            ):
                return entry.binding  # Exact terminal notification, never an admission.
            if (
                phase == "request_bound"
                and entry is not None
                and entry.stage in ("expired", "cancelled")
                and entry.handle is None
            ):
                entry.handle = data["handle"]
                await self._cancel(entry, "native_binding_expired")
                _join_fail("native_binding_expired")
            now = await self._expire(data["handle"] if phase == "request_bound" else None)
            if phase == "request":
                live = sum(
                    entry.stage in ("request", "awaiting_execution", "executing")
                    for entry in self._entries.values()
                )
                if (
                    live >= 64
                    or self._admissions >= 1024
                    or self._bytes + len(data["original_bytes"]) > self._limits.rpc_bytes
                ):
                    _join_fail("native_binding_capacity")
                try:
                    request_id, attempt_id = self._random_id(), self._random_id()
                    if (
                        type(request_id) is not str
                        or type(attempt_id) is not str
                        or str(UUID(request_id)) != request_id
                        or str(UUID(attempt_id)) != attempt_id
                    ):
                        _join_fail()
                except Exception:
                    _join_fail()
                if request_id == attempt_id or request_id in self._ids or attempt_id in self._ids:
                    _join_fail("native_binding_replayed")
                binding = RequestBinding(data["session"], request_id, attempt_id, self._route)
                key = _join_json(asdict(binding))
                self._entries[key] = _JoinEntry(binding, data["original_bytes"], now)
                self._ids.update((request_id, attempt_id))
                self._bytes += len(data["original_bytes"])
                self._admissions += 1
                return binding
            if phase == "request_bound":
                entry = self._entries.get(data["key"])
                if entry is None:
                    _join_fail("native_binding_unavailable")
                if entry.stage == "expired":
                    _join_fail("native_binding_expired")
                if entry.stage != "request":
                    _join_fail("native_binding_replayed")
                handle = data["handle"]
                if (
                    data["original_bytes"] != entry.original
                    or self._expected_augmented(data["original"], handle.turn_token)
                    != data["augmented_bytes"]
                ):
                    _join_fail()
                if handle.turn_token in self._tokens:
                    _join_fail("native_binding_replayed")
                if self._bytes + len(data["augmented_bytes"]) > self._limits.rpc_bytes:
                    entry.handle = handle
                    self._retire(entry, "cancelled")
                    await self._cancel(entry, "native_binding_invalid")
                    _join_fail("native_binding_capacity")
                entry.handle, entry.augmented, entry.stage = (
                    handle,
                    data["augmented_bytes"],
                    "awaiting_execution",
                )
                self._tokens[handle.turn_token] = data["key"]
                self._bytes += len(entry.augmented)
                return entry.binding
            if phase in ("complete", "stream"):
                tokens = {data["tool_free_turn"]} if "tool_free_turn" in data else set()
                for row in data["augmented"]:
                    if row["guarded"]:
                        _, _, schema = _join_parameters(row["definition"])
                        try:
                            token = schema["properties"]["nomos"]["properties"]["turn"]["const"]
                        except (KeyError, TypeError):
                            _join_fail()
                        if type(token) is not str or not re.fullmatch(r"nt_[0-9a-f]{32}", token):
                            _join_fail()
                        tokens.add(token)
                if len(tokens) != 1:
                    _join_fail()
                key = self._tokens.get(next(iter(tokens)))
                if key is None:
                    _join_fail("native_binding_unavailable")
                entry = self._entries[key]
                if entry.stage == "expired":
                    _join_fail("native_binding_expired")
                if entry.stage not in ("awaiting_execution", "executing"):
                    _join_fail("native_binding_replayed")
                if entry.augmented != data["augmented_bytes"]:
                    _join_fail()
                if entry.stage == "executing":
                    self._retire(entry, "cancelled")
                    await self._cancel(entry, "native_binding_invalid")
                    _join_fail("native_binding_replayed")
                entry.stage = "executing"
                return entry.binding
            entry = self._entries.get(data["key"])
            if entry is None or entry.handle != data["handle"]:
                _join_fail("native_binding_unavailable")
            if entry.stage == "expired":
                if phase == "cancelled":
                    return entry.binding
                _join_fail("native_binding_expired")
            if entry.stage not in ("awaiting_execution", "executing"):
                _join_fail("native_binding_replayed")
            if phase == "finished" and entry.stage != "executing":
                _join_fail()
            self._retire(entry, phase)
            # The adapter owns transport cancellation before this notification.
            return entry.binding


def _worker_ref_path(reference: Any, *, output: bool = False) -> Path:
    record = _join_object(reference, ("file",))
    text = _join_text(record["file"])
    if not text.startswith("/") or "\x00" in text or any(part in (".", "..") for part in text.split("/")):
        _join_fail("invalid_native_configuration")
    path = Path(text)
    try:
        for parent in (*reversed(path.parents),):
            info = parent.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o022:
                _join_fail("invalid_native_configuration")
        parent_info = path.parent.stat()
        if parent_info.st_uid != os.getuid() or stat.S_IMODE(parent_info.st_mode) != 0o700:
            _join_fail("invalid_native_configuration")
        if not output or path.exists() or path.is_symlink():
            info = path.lstat()
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) not in (0o400, 0o600)
            ):
                _join_fail("invalid_native_configuration")
    except (OSError, ValueError):
        _join_fail("invalid_native_configuration")
    return path


def _worker_text(reference: Any) -> str:
    _worker_ref_path(reference)
    try:
        text = resolve(reference, field="native.operator")
        if type(text) is not str or not text.strip():
            _join_fail("invalid_native_configuration")
        return text
    except (OSError, ValueError, UnicodeError):
        _join_fail("invalid_native_configuration")


def _worker_record(
    text: str, keys: tuple[str, ...], kind: str | None, *, optional: tuple[str, ...] = ()
) -> dict:
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                _join_fail("invalid_native_configuration")
            result[key] = value
        return result

    def integer(raw):
        if len(raw.lstrip("-")) > 640:
            _join_fail("invalid_native_configuration")
        return int(raw)

    try:
        if type(text) is not str or len(text.encode("utf-8")) > 65536:
            _join_fail("invalid_native_configuration")
        value = json.loads(
            text,
            object_pairs_hook=pairs,
            parse_int=integer,
            parse_constant=lambda _: _join_fail("invalid_native_configuration"),
        )
        _join_json(value)
        if type(value) is not dict or set(value) - set(keys) - set(optional):
            _join_fail("invalid_native_configuration")
        record = _join_object(value, (*keys, *(name for name in optional if name in value)))
        if (
            type(record["schema_version"]) is not int
            or record["schema_version"] != 1
            or (kind is not None and record["kind"] != kind)
        ):
            _join_fail("invalid_native_configuration")
        return record
    except (ValueError, TypeError, UnicodeError, RecursionError):
        _join_fail("invalid_native_configuration")


def _worker_digest(value: Any) -> str:
    if type(value) is not str or not re.fullmatch(r"[0-9a-f]{64}", value):
        _join_fail("invalid_native_configuration")
    return value


def _worker_activation(value: Any) -> Activation:
    record = _join_object(value, ("activation_id", "epoch", "profile", "guarantee_level"))
    for text in record.values():
        _join_text(text)
    if record["guarantee_level"] != "cooperative":
        _join_fail("unsupported_runtime_capability")
    return Activation(**record)


def _worker_tool_binding(value: Any) -> NativeToolBinding:
    record = _join_object(
        value, ("provider_name", "native_name", "schema_sha256", "argument_projection", "context")
    )
    context = _join_object(
        record["context"],
        (
            "cwd",
            "shell_argv",
            "environment_policy_sha256",
            "pty",
            "stdin_mode",
            "background",
            "schema_sha256",
            "policy_sha256",
        ),
    )
    if (
        type(context["cwd"]) is not str
        or not context["cwd"].startswith("/")
        or type(context["shell_argv"]) is not list
        or any(type(arg) is not str for arg in context["shell_argv"])
        or context["pty"] is not False
        or context["background"] is not False
        or context["stdin_mode"] != "none"
    ):
        _join_fail("invalid_native_configuration")
    for key in ("environment_policy_sha256", "schema_sha256", "policy_sha256"):
        _worker_digest(context[key])
    _worker_digest(record["schema_sha256"])
    if record["schema_sha256"] != context["schema_sha256"] or record["argument_projection"] != "identity":
        _join_fail("invalid_native_configuration")
    _join_text(record["provider_name"])
    _join_text(record["native_name"])
    return NativeToolBinding(
        **{**record, "context": ExecutionContext(**{**context, "shell_argv": tuple(context["shell_argv"])})}
    )


def _worker_policy(value: Any) -> RelayPolicy:
    if type(value) is dict and "excluded_offers" not in value:
        value = {**value, "excluded_offers": []}
    record = _join_object(
        value,
        (
            "guarded_tools",
            "control_tools",
            "supported_tools",
            "evidence_enabled",
            "allowed_apis",
            "excluded_offers",
        ),
    )
    if type(record["excluded_offers"]) is not list:
        _join_fail("invalid_native_configuration")
    try:
        exclusions = checked_excluded_offers(
            tuple(
                ExcludedToolOffer(**_join_object(row, ("api", "name", "definition_sha256")))
                for row in record["excluded_offers"]
            )
        )
    except (ValueError, TypeError, UnicodeError):
        _join_fail("invalid_native_configuration")
    for key in ("guarded_tools", "control_tools", "supported_tools", "allowed_apis"):
        if (
            type(record[key]) is not list
            or any(type(name) is not str or not name for name in record[key])
            or len(record[key]) != len(set(record[key]))
        ):
            _join_fail("invalid_native_configuration")
    if type(record["evidence_enabled"]) is not bool:
        _join_fail("invalid_native_configuration")
    if {item.name for item in exclusions} & set(
        record["guarded_tools"] + record["control_tools"] + record["supported_tools"]
    ):
        _join_fail("invalid_native_configuration")
    return RelayPolicy(
        **{
            **record,
            "excluded_offers": exclusions,
            **{
                key: tuple(record[key])
                for key in ("guarded_tools", "control_tools", "supported_tools", "allowed_apis")
            },
        }
    )


class _NativeWorkerFactory:
    """One dedicated worker; operator evidence is a prerequisite, never minted here."""

    def __init__(self) -> None:
        self._resolver: _NativeBindingResolver | None = None
        self._broker: _NativeCancellationBroker | None = None
        self._settings: Any = None
        self._record: dict = {}
        self._registration_path: Path | None = None
        self._registered = False

    def create(self, settings: Any) -> NativeRelayAdapter:
        if self._settings is not None:
            _join_fail("native_binding_replayed")
        options = settings.native
        reference = {"file": options.activation_manifest_file}
        text = _worker_text(reference)
        if text != options.activation_manifest:
            _join_fail("invalid_native_configuration")
        record = _worker_record(
            text,
            (
                "schema_version",
                "kind",
                "activation",
                "session",
                "route_id",
                "config_sha256",
                "tool_bindings",
                "relay_policy",
                "broker_client_file",
                "registration_file",
                "readiness_file",
                "binding_mode",
                "binding_evidence_file",
            ),
            "native-relay-activation",
            optional=(
                "excluded_offers_sha256",
                "observed_tool_inventory",
                "guarded_tool_names",
                "claude_strict_recovery",
                "claude_strict_recovery_model",
            ),
        )
        if record["binding_mode"] != "h1-token-v1":
            _join_fail("native_binding_unavailable")
        activation, session = _worker_activation(record["activation"]), _join_session(record["session"])
        route = _join_text(record["route_id"])
        _worker_digest(record["config_sha256"])
        observed = record.get("observed_tool_inventory", False)
        strict_recovery = record.get("claude_strict_recovery", False)
        strict_model = record.get("claude_strict_recovery_model")
        if (
            type(strict_recovery) is not bool
            or (strict_recovery and observed is not True)
            or ("claude_strict_recovery_model" in record) != strict_recovery
        ):
            _join_fail("invalid_native_configuration")
        if strict_recovery:
            strict_model = _join_text(strict_model)
        scope_names = record.get("guarded_tool_names")
        if scope_names is not None and (type(scope_names) is not list or not observed):
            _join_fail("invalid_native_configuration")
        selected = tuple(scope_names) if scope_names is not None else None
        if not valid_guarded_tool_names(selected):
            _join_fail("invalid_native_configuration")
        policy_record = record["relay_policy"]
        if isinstance(policy_record, dict):
            policy_record = dict(policy_record)
            if policy_record.pop("observed_tool_inventory", observed) is not observed:
                _join_fail("invalid_native_configuration")
            if policy_record.pop("guarded_tool_names", scope_names) != scope_names:
                _join_fail("invalid_native_configuration")
        policy = _worker_policy(policy_record)
        if type(observed) is not bool or (
            observed
            and (
                activation.profile != "native-claude-2.1.318-cooperative-v1"
                or policy.allowed_apis != ("anthropic_messages",)
                or (selected is None and policy.control_tools)
                or (
                    selected is not None
                    and (
                        settings.guard.exclude
                        or set(settings.guard.include) != set(selected)
                        or not all(settings.guard.matches(name) for name in selected)
                    )
                )
                or policy.excluded_offers
            )
        ):
            _join_fail("invalid_native_configuration")
        if observed:
            from dataclasses import replace

            policy = replace(policy, observed_tool_inventory=True, guarded_tool_names=selected)
        if type(record["tool_bindings"]) is not list or not record["tool_bindings"]:
            _join_fail("invalid_native_configuration")
        bindings = tuple(_worker_tool_binding(row) for row in record["tool_bindings"])
        providers = {row.provider_name for row in bindings}
        excluded_names = {row.name for row in policy.excluded_offers}
        if (
            policy.excluded_offers != options.excluded_offers
            or bool(policy.excluded_offers) != ("excluded_offers_sha256" in record)
            or (
                policy.excluded_offers
                and (
                    activation.profile != "native-codex-0.166-cooperative-v1"
                    or _worker_digest(record["excluded_offers_sha256"])
                    != sha256_hex(canonical([asdict(row) for row in policy.excluded_offers]))
                    or excluded_names & (providers | {row.native_name for row in bindings})
                )
            )
        ):
            _join_fail("invalid_native_configuration")
        if (
            not options.enabled
            or not options.acknowledge_cooperative_limits
            or activation.profile != options.profile
            or activation.profile
            not in ("native-codex-0.166-cooperative-v1", "native-claude-2.1.318-cooperative-v1")
            or session.activation_id != activation.activation_id
            or session.epoch != activation.epoch
            or session.subject != settings.tool_call.subject
            or providers != set(policy.supported_tools)
            or providers != set(options.supported_tools)
            or len(providers) != len(bindings)
            or len({row.native_name for row in bindings}) != len(bindings)
            or {name for name in policy.supported_tools if settings.guard.matches(name)}
            != set(policy.guarded_tools)
        ):
            _join_fail("invalid_native_configuration")
        evidence = _worker_record(
            _worker_text(record["binding_evidence_file"]),
            (
                "schema_version",
                "kind",
                "mode",
                "sdk_version",
                "sdk_artifact_sha256",
                "gateway_artifact_sha256",
                "configuration_sha256",
                "complete_canary_sha256",
                "stream_canary_sha256",
                "adverse_canary_sha256",
                "security_acceptance_sha256",
            ),
            "native-binding-evidence",
        )
        if evidence["mode"] != "h1-token-v1" or evidence["sdk_version"] != "1.0.0":
            _join_fail("native_binding_unavailable")
        for key, value in evidence.items():
            if key.endswith("_sha256"):
                _worker_digest(value)
        try:
            if importlib.metadata.version("nemo-relay-plugin") != "1.0.0":
                _join_fail("unsupported_runtime_capability")
        except importlib.metadata.PackageNotFoundError:
            _join_fail("unsupported_runtime_capability")
        client = _worker_record(
            _worker_text(record["broker_client_file"]),
            (
                "schema_version",
                "socket_path",
                "role",
                "credential",
            ),
            None,
        )
        credential_path = _worker_ref_path(client["credential"])
        credential = _worker_text(client["credential"])
        if (
            client["role"] != "relay"
            or client["socket_path"] != options.broker_socket
            or str(credential_path) != options.broker_auth_file
            or credential != options.broker_auth
        ):
            _join_fail("invalid_native_configuration")
        socket_path = Path(_join_text(client["socket_path"]))
        # Apply the same ancestor/parent checks as protected files, then require an actual socket.
        _worker_ref_path({"file": str(socket_path.parent / ".native-path-check")}, output=True)
        try:
            info = socket_path.lstat()
            if (
                not socket_path.is_absolute()
                or len(str(socket_path).encode("utf-8")) > 100
                or not stat.S_ISSOCK(info.st_mode)
                or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600
            ):
                _join_fail("invalid_native_configuration")
        except OSError:
            _join_fail("invalid_native_configuration")
        registration = _worker_ref_path(record["registration_file"], output=True)
        readiness = _worker_ref_path(record["readiness_file"], output=True)
        protected = [
            str(_worker_ref_path(record[key])) for key in ("broker_client_file", "binding_evidence_file")
        ]
        protected.extend((str(_worker_ref_path(reference)), str(credential_path), str(socket_path)))
        if (
            str(registration) == str(readiness)
            or str(registration) in protected
            or str(readiness) in protected
        ):
            _join_fail("invalid_native_configuration")
        limits = NativeLimits(**(asdict(NativeLimits.for_profile(activation.profile)) | options.limits))
        broker = _NativeCancellationBroker(
            BrokerClient(str(socket_path), "relay", credential.encode("utf-8"), activation, limits)
        )
        resolver = _NativeBindingResolver(
            broker,
            activation=activation,
            session=session,
            route_id=route,
            limits=limits,
            policy=policy,
            clock=time.monotonic,
            random_id=lambda: str(uuid4()),
        )
        adapter = NativeRelayAdapter(
            broker,
            resolver,
            limits,
            policy,
            time.monotonic,
            profile=activation.profile,
            claude_strict_recovery_model=strict_model,
        )
        # Deny-only durable restart fence: never reconstruct authority from a prior worker.
        fence = registration.parent / (
            ".native-worker-"
            + sha256_hex(
                canonical(
                    {"activation_id": activation.activation_id, "epoch": activation.epoch, "route_id": route}
                )
            )
            + ".started"
        )
        try:
            fd = os.open(fence, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            os.close(fd)
        except OSError:
            _join_fail("native_binding_unavailable")
        self._settings, self._record, self._registration_path, self._resolver, self._broker = (
            settings,
            record,
            registration,
            resolver,
            broker,
        )
        return adapter

    def registered(self, settings: Any, manifest: RegistrationManifest) -> None:
        if (
            settings is not self._settings
            or self._registered
            or self._registration_path is None
            or type(manifest) is not RegistrationManifest
            or manifest.names != ("native-intent-h1", "native-intent-h2", "native-intent-stream-h2")
            or manifest.surfaces != ("llm.request", "llm.execute", "llm.stream.execute")
            or manifest.sdk_version != "1.0.0"
            or manifest.capture_registered is not True
        ):
            _join_fail("native_registration_unavailable")
        record = self._record
        output = {
            "schema_version": 1,
            "kind": "native-relay-registration",
            "activation_id": record["activation"]["activation_id"],
            "epoch": record["activation"]["epoch"],
            "route_id": record["route_id"],
            "registration": asdict(manifest),
        }
        path = _worker_ref_path({"file": str(self._registration_path)}, output=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=path.parent, prefix=".native-registration-", delete=False
            ) as stream:
                temporary = Path(stream.name)
                stream.write(canonical(output))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            self._registered = True
        except OSError:
            _join_fail("native_registration_unavailable")
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    async def close(self) -> None:
        try:
            if self._resolver is not None:
                await self._resolver.close()
        finally:
            if self._broker is not None:
                await self._broker.close()


async def main():
    previous = None
    if sys.platform == "win32":
        previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
    factory = _NativeWorkerFactory()
    plugin = NomosPlugin(
        environ=dict(os.environ),
        native_adapter_factory=factory.create,
        native_registration_callback=factory.registered,
    )
    try:
        await serve_plugin(plugin)
    finally:
        try:
            await factory.close()
        finally:
            plugin.close()
            if previous is not None:
                signal.signal(signal.SIGINT, previous)


if __name__ == "__main__":
    asyncio.run(main())
