# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""One authenticated Unix broker owning one injected native authority/store.

The CLI composition root alone resolves protected files and loads a signing seed.
Hooks connect to this process; they never create another database or broker.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import dataclasses
import hashlib
import hmac
import json
import math
import os
import re
import signal
import socket
import stat
import struct
import sys
import time
import uuid
from collections.abc import AsyncIterator, Callable, Sequence
from pathlib import Path
from typing import Any

from . import native_contracts as c
from .native_core import NativeCore, SubmittedPrompt
from .native_rpc import _decode, _encode, _marshal, _read, _record, require_native_host
from .nomos_client import McpCouncil
from .repository import EvidenceStore
from .settings import Settings
from .signing import PluginSigner
from .values import resolve


def _refuse(code: str = "invalid_broker_protocol", *, uncertain: bool = False) -> c.NativeError:
    return c.NativeError(
        code, "unknown" if uncertain else "not_executed", "Native broker refused this operation"
    )


@contextlib.asynccontextmanager
async def prompt_receiver(
    root: Path,
    session_id: str,
    *,
    signer: PluginSigner,
    agent_id: str,
    council_id: str,
    single_input: bool = False,
) -> AsyncIterator[Callable[[str, str], SubmittedPrompt | None]]:
    """Certify submissions. Only a trusted launcher with one input and closed stdin may pin it."""
    endpoint = root / "prompt.sock"
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise _refuse("invalid_native_configuration")
    # Freeze the predecessor at first submission. Subsequent queued messages
    # and duplicate hooks cannot change which request preceded this one.
    prompts: dict[str, tuple[float, SubmittedPrompt, str | None]] = {}
    expires = c.NativeLimits().retention_seconds
    active: set[asyncio.StreamWriter] = set()
    closed = False
    size = 0

    def lookup(session: str, key: str) -> SubmittedPrompt | None:
        item = prompts.get(key)
        now = time.monotonic()
        if closed or session != session_id or item is None or item[0] <= now:
            return None
        _, submitted, prior_key = item
        if prior_key is None:
            return submitted
        prior = prompts[prior_key]
        if prior[0] <= now:
            return dataclasses.replace(submitted, earlier_omitted=True)
        return dataclasses.replace(submitted, previous=prior[1].text, earlier_omitted=prior[2] is not None)

    async def receive(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal size
        try:
            if len(active) >= 8 or closed:
                return
            active.add(writer)
            async with asyncio.timeout(3):
                peer = writer.get_extra_info("socket")
                if (
                    peer is None
                    or struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1]
                    != os.getuid()
                ):
                    return
                record = _keys(
                    _decode(await reader.readuntil(b"\n"), c.NativeLimits()),
                    ("session_id", "prompt_id", "prompt"),
                )
                key, prompt = record["prompt_id"], record["prompt"]
                if (
                    closed
                    or record["session_id"] != session_id
                    or type(key) is not str
                    or not key.strip()
                    or len(key.encode()) > 256
                    or type(prompt) is not str
                ):
                    return
                if single_input and prompts:
                    # With one CLI input and no stdin, later UserPromptSubmit events are
                    # harness continuations. Claude can reuse the active ID or assign a new
                    # one. Never sign their text, infer authority from markup or extend TTL.
                    source = next(iter(prompts))
                    expires_at, original, _ = prompts[source]
                    if expires_at <= time.monotonic():
                        return
                    if key not in prompts:
                        if len(prompts) >= 4096:
                            return
                        prompts[key] = (
                            expires_at,
                            dataclasses.replace(original, continuation_of=source),
                            None,
                        )
                elif key in prompts:
                    existing = lookup(session_id, key)
                    if existing is None or existing.text != prompt:
                        return
                else:
                    encoded = len(prompt.encode())
                    if len(prompts) >= 4096 or size + encoded > 8 * 1024 * 1024:
                        return
                    submitted = SubmittedPrompt.capture(
                        session_id,
                        key,
                        prompt,
                        signer=signer,
                        agent_id=agent_id,
                        council_id=council_id,
                    )
                    size += encoded
                    prompts[key] = (time.monotonic() + expires, submitted, next(reversed(prompts), None))
                writer.write(b"ok\n")
                await writer.drain()
        except (OSError, ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, c.NativeError):
            pass
        finally:
            active.discard(writer)
            writer.close()

    server = await asyncio.start_unix_server(receive, path=endpoint, limit=1048576, start_serving=False)
    try:
        endpoint.chmod(0o600)
        async with server:
            await server.start_serving()
            yield lookup
    finally:
        closed = True
        server.close()
        for writer in active:
            writer.close()
        prompts.clear()
        endpoint.unlink(missing_ok=True)


def _keys(value: Any, names: tuple[str, ...]) -> dict:
    if type(value) is not dict or set(value) != set(names):
        raise _refuse()
    return value


def _path(path: str, *, endpoint: bool = False) -> Path:
    if (
        not isinstance(path, str)
        or not Path(path).is_absolute()
        or (endpoint and len(path.encode("utf-8")) > 100)
    ):
        raise _refuse("invalid_native_configuration")
    result = Path(path)
    for parent in [result.parent, *result.parent.parents]:
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o022:
            raise _refuse("unsafe_native_directory")
    parent_info = result.parent.lstat()
    if parent_info.st_uid != os.getuid() or stat.S_IMODE(parent_info.st_mode) != 0o700:
        raise _refuse("unsafe_native_directory")
    return result


def _file_reference(value: Any) -> str:
    ref = _keys(value, ("file",))
    path = ref["file"]
    _path(path)
    return path


def _text_file(path: str) -> str:
    _path(path)
    value = resolve({"file": path}, field="native protected file")
    if not isinstance(value, str) or not value.strip():
        raise _refuse("invalid_native_configuration")
    return value


def _json_file(path: str) -> dict:
    return _decode(_text_file(path).encode("utf-8"), c.NativeLimits())


def _publish(path: str, value: dict) -> None:
    target = _path(path)
    if target.exists() or target.is_symlink():
        raise _refuse("native_listening_file_exists")
    temporary = target.parent / ("." + target.name + "." + uuid.uuid4().hex)
    fd = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(
                json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
            )
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        with contextlib.suppress(FileNotFoundError):
            temporary.unlink()


def _session_scope(session: c.SessionBinding, activation: str, epoch: str) -> None:
    if session.activation_id != activation or session.epoch != epoch:
        raise _refuse("rpc_activation_mismatch")


async def _dispatch(
    core: NativeCore,
    method: str,
    payload: dict,
    activation: str,
    epoch: str,
    *,
    reserved_rpc: tuple | None = None,
) -> dict:
    if method == "activation.open":
        _keys(payload, ("spec", "capabilities"))
        if activation or epoch:
            raise _refuse("rpc_activation_mismatch")
        return {
            "activation": _marshal(
                core.open_activation(
                    _record(c.ActivationSpec, payload["spec"]),
                    _record(c.CapabilityReport, payload["capabilities"]),
                )
            )
        }
    core._activation(activation, cleanup=method in ("request.cancel", "activation.close"))
    if epoch != core.epoch:
        raise _refuse(
            "rpc_activation_mismatch",
            uncertain=method
            in ("native.resolve", "call.authorize", "call.claim", "result.observe", "batch.complete"),
        )
    if method == "session.bind":
        _keys(payload, ("activation_id", "native_session_id", "native_agent_id", "route_id"))
        if payload["activation_id"] != activation:
            raise _refuse("rpc_activation_mismatch")
        return {"binding": _marshal(core.bind_session(**payload))}
    if method == "activation.close":
        _keys(payload, ("activation_id", "reason"))
        if payload["activation_id"] != activation or not isinstance(payload["reason"], str):
            raise _refuse("rpc_activation_mismatch")
        core.close_activation(**payload, reserved_rpc=reserved_rpc)
        return {"closed": True}
    if method == "request.open":
        fields = ("binding", "schemas", "user_context")
        optional = tuple(name for name in ("evidence_enabled", "previous_tool_errors") if name in payload)
        _keys(payload, (*fields, *optional))
        binding = _record(c.RequestBinding, payload["binding"])
        _session_scope(binding.session, activation, epoch)
        if not isinstance(payload["schemas"], list) or not isinstance(payload["user_context"], str):
            raise _refuse()
        return {
            "request": _marshal(
                core.open_request(
                    binding,
                    tuple(_record(c.ToolSchema, item) for item in payload["schemas"]),
                    payload["user_context"],
                    evidence_enabled=payload.get("evidence_enabled", False),
                    previous_tool_errors=payload.get("previous_tool_errors"),
                )
            )
        }
    if method == "request.cancel":
        _keys(payload, ("request", "reason"))
        request = _record(c.RequestHandle, payload["request"])
        _session_scope(request.binding.session, activation, epoch)
        if not isinstance(payload["reason"], str):
            raise _refuse()
        core.cancel_request(request, payload["reason"], reserved_rpc=reserved_rpc)
        return {"cancelled": True}
    if method == "intent.capture_batch":
        _keys(payload, ("captures",))
        if not isinstance(payload["captures"], list):
            raise _refuse()
        captures = tuple(_record(c.CapturedCall, item) for item in payload["captures"])
        for capture in captures:
            _session_scope(capture.key.request.session, activation, epoch)
        return {"receipts": _marshal(core.capture_batch(captures))}
    if method == "native.resolve":
        _keys(payload, ("binding", "native_call_id"))
        binding = _record(c.SessionBinding, payload["binding"])
        _session_scope(binding, activation, epoch)
        resolved = core.resolve_native(binding, payload["native_call_id"], reserved_rpc=reserved_rpc)
        return {"binding": _marshal(resolved)}
    if method in ("call.authorize", "call.claim"):
        authorization = ("invocation", "prompt_id") if "prompt_id" in payload else ("invocation",)
        _keys(payload, authorization if method == "call.authorize" else ("permit_id", "invocation"))
        invocation = _record(c.NativeInvocation, payload["invocation"])
        _session_scope(invocation.native.session, activation, epoch)
        _session_scope(invocation.call.request.session, activation, epoch)
        if method == "call.authorize":
            if "prompt_id" in payload:
                if not core._s.observed_tool_inventory or type(payload["prompt_id"]) is not str:
                    raise _refuse()
                return {
                    "decision": _marshal(await core.authorize(invocation, prompt_id=payload["prompt_id"]))
                }
            return {"decision": _marshal(await core.authorize(invocation))}
        if not isinstance(payload["permit_id"], str):
            raise _refuse()
        return {"claim": _marshal(core.claim(payload["permit_id"], invocation))}
    if method == "batch.complete":
        _keys(payload, ("binding", "calls", "deadline"))
        binding = _record(c.SessionBinding, payload["binding"])
        _session_scope(binding, activation, epoch)
        deadline = payload["deadline"]
        if type(deadline) not in (int, float) or not 0 < deadline < math.inf:
            raise _refuse("invalid_observation_deadline", uncertain=True)
        core.complete_claude_batch(binding, payload["calls"], deadline=deadline, reserved_rpc=reserved_rpc)
        return {"recorded": True}
    if method == "result.observe":
        _keys(payload, ("observation", "deadline") if "deadline" in payload else ("observation",))
        deadline = payload.get("deadline")
        if "deadline" in payload and (type(deadline) not in (int, float) or not 0 < deadline < math.inf):
            raise _refuse("invalid_observation_deadline", uncertain=True)
        observation = _record(c.NativeObservation, payload["observation"])
        _session_scope(observation.native.session, activation, epoch)
        _session_scope(observation.call.request.session, activation, epoch)
        return {
            "receipt": _marshal(
                core.observe_for_hook(observation, deadline=deadline, reserved_rpc=reserved_rpc)
            )
        }
    if method == "evidence.catalog":
        catalog_fields = ("binding", "visible_ids")
        _keys(payload, (*catalog_fields, "request") if "request" in payload else catalog_fields)
        binding = _record(c.SessionBinding, payload["binding"])
        _session_scope(binding, activation, epoch)
        if not isinstance(payload["visible_ids"], list) or not all(
            isinstance(item, str) for item in payload["visible_ids"]
        ):
            raise _refuse()
        if "request" in payload:
            request = _record(c.RequestHandle, payload["request"])
            return {
                "entries": _marshal(core.catalog(binding, tuple(payload["visible_ids"]), request=request))
            }
        return {"entries": _marshal(core.catalog(binding, tuple(payload["visible_ids"])))}
    raise _refuse("rpc_method_denied")


async def _serve(
    core: NativeCore, config: c.BrokerConfig, stop: asyncio.Event, listening: Callable[[], None] | None
) -> None:
    require_native_host()
    path = _path(config.socket_path, endpoint=True)
    if path.exists() or path.is_symlink():
        raise _refuse("native_socket_exists")
    if (
        type(config.expected_uid) is not int
        or config.expected_uid != os.getuid()
        or set(config.role_credentials) != {"supervisor", "relay", "native"}
        or any(
            type(value) is not bytes or not value or len(value) > 65536
            for value in config.role_credentials.values()
        )
        or len(set(config.role_credentials.values())) != 3
        or config.limits != core._s.limits
    ):
        raise _refuse("invalid_native_configuration")
    active: dict[asyncio.Task, asyncio.StreamWriter] = {}
    closing = False

    async def exchange(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> c.JsonObject:
        request_id = ""
        method = ""
        response: c.JsonObject
        started = asyncio.get_running_loop().time()
        try:
            async with asyncio.timeout_at(started + config.limits.rpc_seconds) as timeout:
                peer = writer.get_extra_info("socket")
                if peer is None:
                    raise _refuse("rpc_peer_denied")
                _, uid, _ = struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                if uid != config.expected_uid:
                    raise _refuse("rpc_peer_denied")
                request = await _read(reader, config.limits)
                _keys(request, ("v", "id", "method", "activation", "epoch", "role", "payload", "auth"))
                if (
                    request["v"] != "nomos-native-rpc/v1"
                    or not isinstance(request["id"], str)
                    or not re.fullmatch("[0-9a-f]{32}", request["id"])
                ):
                    raise _refuse()
                request_id = request["id"]
                role, request_method = request["role"], request["method"]
                if not isinstance(request_method, str):
                    raise _refuse()
                method = request_method
                roles = {
                    "supervisor": ("activation.open", "session.bind", "activation.close"),
                    "relay": ("request.open", "request.cancel", "intent.capture_batch", "evidence.catalog"),
                    "native": (
                        "native.resolve",
                        "call.authorize",
                        "call.claim",
                        "result.observe",
                        "batch.complete",
                    ),
                }
                if not isinstance(role, str) or role not in roles or method not in roles[role]:
                    raise _refuse("rpc_role_denied")
                if not isinstance(request["auth"], str):
                    raise _refuse("rpc_auth_denied")
                try:
                    credential = base64.b64decode(request["auth"], validate=True)
                except ValueError as exc:
                    raise _refuse("rpc_auth_denied") from exc
                if not hmac.compare_digest(credential, config.role_credentials[role]):
                    raise _refuse("rpc_auth_denied")
                if (
                    not isinstance(request["activation"], str)
                    or not isinstance(request["epoch"], str)
                    or not isinstance(request["payload"], dict)
                ):
                    raise _refuse()
                # Lifetime replay fence, containing neither credentials nor executable results.
                replay_key = hashlib.sha256((role + ":" + request_id).encode()).hexdigest()
                if core._get("rpc", replay_key, required=False) is not None:
                    raise _refuse("rpc_replay_denied", uncertain=True)
                fence = core._change(
                    "rpc",
                    replay_key,
                    request["activation"] or core.epoch,
                    {"method": method, "request_id": request_id},
                    "CONSUMED",
                )
                reserved_rpc = None
                try:
                    core._commit([fence])
                except c.NativeError as exc:
                    if exc.code != "storage_quota_exceeded" or method not in (
                        "activation.close",
                        "request.cancel",
                        "native.resolve",
                        "result.observe",
                        "batch.complete",
                    ):
                        raise
                    # Under pressure only the exact outstanding operation can use
                    # its reserve, committing the fence and state change together.
                    reserved_rpc = fence
                # Reading and authenticating incoming RPCs always uses the short transport deadline.
                if method == "call.authorize":
                    timeout.reschedule(started + config.limits.rpc_timeout(method))
                result = await _dispatch(
                    core,
                    method,
                    request["payload"],
                    request["activation"],
                    request["epoch"],
                    reserved_rpc=reserved_rpc,
                )
                response = {
                    "v": "nomos-native-rpc/v1",
                    "id": request_id,
                    "ok": True,
                    "result": result,
                    "error": None,
                }
                if method == "evidence.catalog":
                    # Hints arrive newest first. Fit the actual reply including RPC overhead
                    # and the aggregate JSON complexity limit before writing it to the client.
                    entries = result["entries"]
                    included: list = []
                    result["entries"] = included
                    for entry in entries:
                        included.append(entry)
                        try:
                            _encode(response, config.limits)
                        except c.NativeError:
                            included.pop()
        except asyncio.CancelledError:
            raise
        except c.NativeError as exc:
            response = {
                "v": "nomos-native-rpc/v1",
                "id": request_id,
                "ok": False,
                "result": None,
                "error": {
                    "code": exc.code,
                    "execution_status": "unknown"
                    if method in ("result.observe", "batch.complete")
                    else exc.execution_status,
                    "message": exc.message,
                },
            }
        except Exception:
            response = {
                "v": "nomos-native-rpc/v1",
                "id": request_id,
                "ok": False,
                "result": None,
                "error": {
                    "code": "internal_error",
                    "execution_status": "unknown"
                    if method
                    in ("native.resolve", "call.authorize", "call.claim", "result.observe", "batch.complete")
                    else "not_executed",
                    "message": "Native broker operation failed",
                },
            }
        return response

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            response = await exchange(reader, writer)
            async with asyncio.timeout(config.limits.rpc_seconds):
                writer.write(_encode(response, config.limits))
                await writer.drain()
        except (OSError, c.NativeError):
            # A claim already blocks its session until a correctly bound terminal
            # observation; losing this reply can never regenerate permission.
            pass
        finally:
            writer.close()
            try:
                async with asyncio.timeout(config.limits.rpc_seconds):
                    await writer.wait_closed()
            except OSError:
                writer.transport.abort()

    def connected(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        # At most eight request/reply frame pairs (16 MiB at hard caps).
        # Repository native quota permanently reserves this buffer allowance.
        if closing or stop.is_set():
            writer.transport.abort()
            return
        if len(active) >= 8:
            writer.close()
            return
        task = asyncio.create_task(handle(reader, writer))
        active[task] = writer
        task.add_done_callback(active.pop)

    server = await asyncio.start_unix_server(connected, str(path), start_serving=False)
    inode = path.lstat().st_ino
    try:
        path.chmod(0o600)
        await server.start_serving()
        if listening is not None:
            listening()
        await stop.wait()
    finally:
        closing = True
        server.close()
        for task, writer in tuple(active.items()):
            writer.transport.abort()
            task.cancel()
        await asyncio.gather(*active, return_exceptions=True)
        await server.wait_closed()
        if path.exists() and path.lstat().st_ino == inode:
            path.unlink()


async def serve_broker(core: NativeCore, config: c.BrokerConfig, stop: asyncio.Event) -> None:
    await _serve(core, config, stop, None)


class _CredentialCouncil:
    """Attach protected agent auth at composition; all transport stays McpCouncil."""

    def __init__(self, council: McpCouncil, auth_token: str) -> None:
        self._council, self._auth_token = council, auth_token

    async def authorize(self, **fields: Any) -> dict:
        fields["auth_token"] = self._auth_token
        return await self._council.authorize(**fields)

    async def public_key(self, council_id: str) -> dict:
        return await self._council.public_key(council_id)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run one private native governance broker")
    parser.add_argument("--config")
    args = parser.parse_args(argv)
    store = None
    listening_path = None
    published_inode = None
    try:
        environment_path = os.environ.get("NOMOS_NATIVE_BROKER_CONFIG")
        if bool(args.config) == bool(environment_path):
            raise _refuse("invalid_native_configuration")
        config = _json_file(args.config or environment_path)
        _keys(
            config,
            (
                "schema_version",
                "kind",
                "native_settings",
                "council_settings_file",
                "socket_path",
                "expected_uid",
                "role_credentials",
                "listening_file",
            ),
        )
        if (
            type(config["schema_version"]) is not int
            or config["schema_version"] != 1
            or config["kind"] != "native-broker"
        ):
            raise _refuse("invalid_native_configuration")
        settings = _record(c.NativeSettings, config["native_settings"])
        raw = _json_file(_file_reference(config["council_settings_file"]))
        if (raw.get("native") or {}).get("enabled", False):
            raise _refuse("invalid_native_configuration")
        _file_reference(raw["connection"]["auth_token"])
        _file_reference(raw["signing_key"])
        council_settings = Settings.from_config(raw, environ={})
        if (
            council_settings.connection.agent_id != settings.agent_id
            or council_settings.connection.council_id != settings.council_id
            or council_settings.tool_call.subject != settings.subject
            or council_settings.limits != settings.store_limits
            or council_settings.trust.as_dict() != settings.trust
        ):
            raise _refuse("native_broker_settings_mismatch")
        refs = _keys(config["role_credentials"], ("supervisor", "relay", "native"))
        credentials = {role: _text_file(_file_reference(ref)).encode("utf-8") for role, ref in refs.items()}
        seed = council_settings.signing_key
        signer = PluginSigner(bytes.fromhex(seed)) if seed else None
        instance = "broker_" + uuid.uuid4().hex
        store = EvidenceStore((settings.agent_id, settings.council_id, instance), settings.store_limits)
        secrets = [
            council_settings.connection.auth_token,
            seed or "",
        ]
        secrets.extend(value.decode("utf-8") for value in credentials.values())
        core = NativeCore(
            settings,
            store,
            _CredentialCouncil(
                McpCouncil(council_settings.connection), council_settings.connection.auth_token
            ),
            signer,
            time.time,
            lambda: uuid.uuid4().hex,
            tuple(secrets),
        )
        broker_config = c.BrokerConfig(
            config["socket_path"], config["expected_uid"], credentials, settings.limits
        )
        listening_path = _file_reference(config["listening_file"])
        if Path(listening_path).exists() or Path(listening_path).is_symlink():
            raise _refuse("native_listening_file_exists")

        def notify() -> None:
            nonlocal published_inode
            _publish(
                listening_path,
                {
                    "schema_version": 1,
                    "kind": "native-broker-listening",
                    "broker_instance_id": instance,
                    "socket_path": broker_config.socket_path,
                    "pid": os.getpid(),
                },
            )
            published_inode = Path(listening_path).lstat().st_ino

        async def run() -> None:
            stop = asyncio.Event()
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGTERM, signal.SIGINT):
                loop.add_signal_handler(sig, stop.set)
            try:
                await _serve(core, broker_config, stop, notify)
            finally:
                for sig in (signal.SIGTERM, signal.SIGINT):
                    loop.remove_signal_handler(sig)

        asyncio.run(run())
        return 0
    except KeyboardInterrupt:
        return 130
    except Exception:
        # No raw config, credentials, filenames, Council bodies or exception text.
        sys.stderr.write(
            '{"status":"denied","code":"native_broker_startup_refused","execution_status":"not_executed"}\n'
        )
        return 2
    finally:
        if store is not None:
            store.close()
        if listening_path and published_inode is not None:
            with contextlib.suppress(FileNotFoundError):
                target = Path(listening_path)
                if target.lstat().st_ino == published_inode:
                    target.unlink()


if __name__ == "__main__":
    raise SystemExit(main())
