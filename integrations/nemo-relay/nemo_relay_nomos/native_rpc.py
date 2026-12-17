# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Strict, stateless native broker framing and detached record codecs.

Clients never construct a store, discover another broker, load a signing key or
retry uncertain permission requests. One connection carries one request/reply.
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import json
import math
import re
import socket
import struct
import sys
import types
import uuid
from pathlib import Path
from typing import Any, ForwardRef, Literal, Union, get_args, get_origin, get_type_hints

from . import native_contracts as c

_VERSION = "nomos-native-rpc/v1"


def _refuse(
    code: str = "invalid_broker_protocol", execution: Literal["not_executed", "unknown"] = "not_executed"
) -> c.NativeError:
    return c.NativeError(code, execution, "Native broker request or response was refused")


def require_native_host() -> None:
    """The supported native profiles use Linux SO_PEERCRED on a Unix socket."""
    if sys.platform != "linux" or not hasattr(socket, "SO_PEERCRED"):
        raise c.NativeError(
            "unsupported_runtime_capability", "not_executed", "Native governance requires Linux SO_PEERCRED."
        )


def _json(value: Any, *, depth: int = 0, budget: list[int] | None = None) -> None:
    if budget is None:
        budget = [10000]
    budget[0] -= 1
    if budget[0] < 0 or depth > 32:
        raise _refuse()
    if value is None or type(value) in (bool, str):
        if isinstance(value, str):
            value.encode("utf-8", "strict")
        return
    if type(value) is int:
        if not -(10**640) < value < 10**640:
            raise _refuse()
        return
    if type(value) is float:
        if not math.isfinite(value):
            raise _refuse()
        return
    if type(value) not in (dict, list) or len(value) > 1024:
        raise _refuse()
    if isinstance(value, dict):
        for key, item in value.items():
            if type(key) is not str:
                raise _refuse()
            key.encode("utf-8", "strict")
            _json(item, depth=depth + 1, budget=budget)
    else:
        for item in value:
            _json(item, depth=depth + 1, budget=budget)


def _pairs(pairs: list[tuple[str, Any]]) -> dict:
    result: dict = {}
    for key, value in pairs:
        if key in result:
            raise _refuse()
        result[key] = value
    return result


def _nonfinite(value: str) -> None:
    raise _refuse()


def _decode(raw: bytes, limits: c.NativeLimits) -> c.JsonObject:
    try:
        if not raw or len(raw) > min(limits.rpc_bytes, 1048576):
            raise _refuse()
        value = json.loads(raw.decode("utf-8", "strict"), object_pairs_hook=_pairs, parse_constant=_nonfinite)
        _json(value)
        if not isinstance(value, dict):
            raise _refuse()
        return value
    except (ValueError, UnicodeError, RecursionError, TypeError) as exc:
        raise _refuse() from exc


def _encode_body(value: c.JsonObject) -> bytes:
    try:
        _json(value)
        if not isinstance(value, dict):
            raise _refuse()
        return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    except (ValueError, TypeError, UnicodeError, RecursionError) as exc:
        raise _refuse() from exc


def _encode(value: c.JsonObject, limits: c.NativeLimits) -> bytes:
    raw = _encode_body(value)
    if len(raw) > min(limits.rpc_bytes, 1048576):
        raise _refuse("rpc_frame_too_large")
    return struct.pack("!I", len(raw)) + raw


async def _read(reader: asyncio.StreamReader, limits: c.NativeLimits) -> c.JsonObject:
    size = struct.unpack("!I", await reader.readexactly(4))[0]
    if size == 0 or size > min(limits.rpc_bytes, 1048576):
        raise _refuse("rpc_frame_too_large")
    value = _decode(await reader.readexactly(size), limits)
    if await reader.read(1):
        raise _refuse()
    return value


def _marshal(value: Any) -> Any:
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        value = dataclasses.asdict(value)
    if isinstance(value, dict):
        return {
            ("captured_base64" if key == "captured" and isinstance(item, bytes) else key): (
                base64.b64encode(item).decode("ascii")
                if key == "captured" and isinstance(item, bytes)
                else _marshal(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, (tuple, list)):
        return [_marshal(item) for item in value]
    return value


def _typed(value: Any, hint: Any) -> Any:
    if hint == c.JsonValue or isinstance(hint, ForwardRef):
        _json(value)
        return value
    origin, args = get_origin(hint), get_args(hint)
    if origin in (Union, types.UnionType):
        for member in args:
            try:
                return _typed(value, member)
            except c.NativeError:
                pass
        raise _refuse()
    if origin is Literal:
        if any(type(value) is type(item) and value == item for item in args):
            return value
        raise _refuse()
    if origin in (tuple, list):
        if not isinstance(value, list):
            raise _refuse()
        return (
            tuple(_typed(item, args[0]) for item in value)
            if origin is tuple
            else [_typed(item, args[0]) for item in value]
        )
    if origin is dict:
        if not isinstance(value, dict):
            raise _refuse()
        return {_typed(key, args[0]): _typed(item, args[1]) for key, item in value.items()}
    if isinstance(hint, type) and dataclasses.is_dataclass(hint):
        return _record(hint, value)
    if hint is type(None) and value is None:
        return value
    if hint in (str, bool, int, float) and type(value) is hint:
        return value
    # A JSON integer is also a valid real-valued timestamp/deadline, never a bool.
    if hint is float and type(value) is int:
        return float(value)
    if hint is bytes and isinstance(value, str):
        try:
            return base64.b64decode(value, validate=True)
        except ValueError as exc:
            raise _refuse() from exc
    raise _refuse()


def _record(cls: Any, value: Any) -> Any:
    if not isinstance(value, dict):
        raise _refuse()
    _json(value)
    value = dict(value)
    if cls is c.NativeObservation:
        if "captured" in value or "captured_base64" not in value:
            raise _refuse()
        value["captured"] = value.pop("captured_base64")
        value.setdefault("claude_capture", None)
    if cls is c.InvocationBinding and "observed_schema_sha256" in value:
        cls = c.ObservedInvocationBinding
    expected = {field.name for field in dataclasses.fields(cls)}
    if cls in (c.NativeSettings, c.RelayPolicy) and "excluded_offers" not in value:
        value["excluded_offers"] = []
    if cls in (c.NativeSettings, c.RelayPolicy):
        value.setdefault("observed_tool_inventory", False)
    if cls in (c.NativeSettings, c.RelayPolicy, c.HookBinding):
        value.setdefault("guarded_tool_names", None)
    if cls is c.StoreLimits:
        # Existing native broker manifests predate the LangChain replay reservation.
        value.setdefault("langchain_results", False)
    if set(value) != expected:
        raise _refuse()
    hints = get_type_hints(cls)
    return cls(**{name: _typed(item, hints[name]) for name, item in value.items()})


def _result(method: str, value: Any) -> c.JsonObject:
    records = {
        "activation.open": ("activation", c.Activation),
        "session.bind": ("binding", c.SessionBinding),
        "request.open": ("request", c.RequestHandle),
        "intent.capture_batch": ("receipts", c.CaptureReceipt),
        "native.resolve": ("binding", c.InvocationBinding),
        "call.authorize": ("decision", c.GateDecision),
        "call.claim": ("claim", c.ClaimReceipt),
        "result.observe": ("receipt", c.ObservationReceipt),
        "evidence.catalog": ("entries", c.EvidenceEntry),
    }
    keys = {"request.cancel": "cancelled", "activation.close": "closed", "batch.complete": "recorded"}
    if method in keys:
        key = keys[method]
        if not isinstance(value, dict) or set(value) != {key} or value[key] is not True:
            raise _refuse()
        return value
    if method not in records or not isinstance(value, dict):
        raise _refuse()
    key, cls = records[method]
    if set(value) != {key}:
        raise _refuse()
    values = value[key]
    if method in ("intent.capture_batch", "evidence.catalog"):
        if not isinstance(values, list):
            raise _refuse()
        for item in values:
            record = _record(cls, item)
            if isinstance(record, c.CaptureReceipt) and record.committed is not True:
                raise _refuse()
    else:
        record = _record(cls, values)
        if isinstance(record, c.GateDecision) and (
            (
                record.status == "authorized"
                and (not record.permit_id or not re.fullmatch("[0-9a-f]{64}", record.writ_sha256 or ""))
            )
            or (
                record.status == "denied" and (record.permit_id is not None or record.writ_sha256 is not None)
            )
        ):
            raise _refuse()
        if (
            isinstance(record, c.ObservationReceipt)
            and record.citable
            and (record.evidence_status != "plugin_certified" or not record.evidence_id)
        ):
            raise _refuse()
    return value


class BrokerClient:
    """One-shot RPC client with explicit activation and private role credentials."""

    def __init__(
        self,
        socket_path: str,
        role: str,
        credential: bytes,
        activation: c.Activation | None,
        limits: c.NativeLimits,
    ) -> None:
        if (
            not Path(socket_path).is_absolute()
            or len(socket_path.encode("utf-8")) > 100
            or role not in ("supervisor", "relay", "native")
            or not credential
            or not 0 < limits.rpc_seconds <= 15
            or type(limits.council_seconds) not in (int, float)
            or not 0
            < limits.council_seconds
            <= c.NativeLimits.for_profile(activation.profile if activation else "").council_seconds
            or not 0 < limits.rpc_bytes <= 1048576
        ):
            raise _refuse("invalid_native_configuration")
        self.socket_path, self.role = socket_path, role
        self._credential, self.activation, self.limits = credential, activation, limits

    def _envelope(self, method: str, payload: c.JsonObject, request_id: str) -> c.JsonObject:
        return {
            "v": _VERSION,
            "id": request_id,
            "method": method,
            "activation": self.activation.activation_id if self.activation else "",
            "epoch": self.activation.epoch if self.activation else "",
            "role": self.role,
            "payload": payload,
            "auth": base64.b64encode(self._credential).decode("ascii"),
        }

    def remaining_request_bytes(self, method: str, payload: c.JsonObject) -> int:
        """Available body bytes in an authenticated frame, including its complete envelope."""
        return self.limits.rpc_bytes - len(_encode_body(self._envelope(method, payload, "0" * 32)))

    async def call(self, method: str, payload: c.JsonObject) -> c.JsonObject:
        role_methods = {
            "supervisor": ("activation.open", "session.bind", "activation.close"),
            "relay": ("request.open", "request.cancel", "intent.capture_batch", "evidence.catalog"),
            "native": ("native.resolve", "call.authorize", "call.claim", "result.observe", "batch.complete"),
        }
        if method not in role_methods[self.role] or (self.activation is None and method != "activation.open"):
            raise _refuse("rpc_role_denied")
        request_id = uuid.uuid4().hex
        request = self._envelope(method, payload, request_id)
        writer = None
        sent = False
        broker_refusal = None
        may_commit = method in ("call.authorize", "call.claim", "result.observe", "batch.complete")
        deadline = asyncio.get_running_loop().time() + self.limits.rpc_timeout(method)
        try:
            async with asyncio.timeout_at(deadline):
                reader, writer = await asyncio.open_unix_connection(self.socket_path)
                writer.write(_encode(request, self.limits))
                sent = True
                await writer.drain()
                writer.write_eof()
                response = await _read(reader, self.limits)
                if (
                    set(response) != {"v", "id", "ok", "result", "error"}
                    or response["v"] != _VERSION
                    or response["id"] != request_id
                    or type(response["ok"]) is not bool
                ):
                    raise _refuse()
                if response["ok"]:
                    if response["error"] is not None:
                        raise _refuse()
                    if method == "activation.open":
                        # Transport success is not an activation grant. The
                        # supervisor consumes/validates its owned typed result.
                        if not isinstance(response["result"], dict):
                            raise _refuse()
                        return response["result"]
                    return _result(method, response["result"])
                error = response["error"]
                if (
                    response["result"] is not None
                    or not isinstance(error, dict)
                    or set(error) != {"code", "execution_status", "message"}
                ):
                    raise _refuse()
                if (
                    not isinstance(error["code"], str)
                    or not 0 < len(error["code"]) <= 256
                    or not isinstance(error["message"], str)
                    or len(error["message"].encode("utf-8")) > 1024
                    or error["execution_status"] not in ("not_executed", "unknown")
                ):
                    raise _refuse()
                broker_refusal = c.BrokerRefusal(
                    error["code"],
                    "unknown" if error["execution_status"] == "unknown" else "not_executed",
                    error["message"],
                )
        except c.NativeError as exc:
            if sent and may_commit:
                raise _refuse(exc.code, "unknown") from exc
            raise
        except (
            OSError,
            TimeoutError,
            asyncio.IncompleteReadError,
            ValueError,
            TypeError,
            UnicodeError,
        ) as exc:
            raise _refuse("broker_unavailable", "unknown" if may_commit and sent else "not_executed") from exc
        finally:
            if writer is not None:
                try:
                    writer.close()
                    async with asyncio.timeout_at(deadline):
                        await writer.wait_closed()
                except OSError:
                    writer.transport.abort()
        assert broker_refusal is not None
        raise broker_refusal
