# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Claude Code 2.1.318 cooperative native hooks.

The broker owns intent, authorization, permits and certification. This adapter
translates pinned native events and never signs evidence or constructs a store.
A hook receipt observes hook-visible output, not independently verified effects.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import math
import os
import re
import shlex
import socket
import stat
import struct
import subprocess
import sys
import time
import types
from collections.abc import Callable, Sequence
from dataclasses import asdict, fields, is_dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Any, Literal, Union, cast, get_args, get_origin, get_type_hints
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from .claude_artifact import ArtifactPolicy, artifact_digest
from .native_claude_bootstrap import claude_bootstrap_argv, claude_hook_matcher, claude_hook_settings
from .native_contracts import (
    CLAUDE_CHILD_TOOLS,
    CLAUDE_PROFILE,
    BrokerPort,
    BrokerRefusal,
    CallKey,
    CapabilityReport,
    EffectiveConfig,
    HookBinding,
    HookReply,
    InvocationBinding,
    IsolationEvidence,
    JsonObject,
    JsonValue,
    LaunchSpec,
    NativeConfiguration,
    NativeError,
    NativeInvocation,
    NativeKey,
    NativeLimits,
    NativeToolBinding,
    ObservationReceipt,
    ObservedInvocationBinding,
    RequestBinding,
    RuntimeManifest,
    SessionBinding,
    claude_child_session,
    valid_working_directory,
)
from .native_rpc import BrokerClient, require_native_host
from .tool_call import canonical_tool_arguments
from .values import resolve

_CONTROL_BYTES = 65536
_POST_EVENT_BYTES = 1024 * 1024
_UNAVAILABLE = "Nomos governance unavailable; action denied."
_UNCONFIRMED = "Nomos could not confirm the tool outcome."
_LIMITATIONS = (
    "final_input_binding",
    "protected_origin",
    "protected_signer",
    "Cooperative only: final_input_binding is unsupported; later native input rewriting is not prevented.",
    "protected_origin is unsupported: same-UID host, hooks, settings and plugins remain trusted.",
    "protected_signer is unsupported: certificates attest captured hook observations, not independent effects.",
    "Only reviewed foreground JSON invocations are supported; native child/hosted/PTY/background/stdin continuation modes are refused or omitted. Subprocess effects inside shell commands are not independently confined.",
)


def _invalid() -> NativeError:
    return NativeError("invalid_native_configuration", "not_executed", "Invalid native Claude configuration.")


def _json(value: Any, *, ensure_ascii: bool = True) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=ensure_ascii, allow_nan=False
    )


def _hash(value: Any) -> str:
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _wire(record: Any) -> JsonObject:
    return json.loads(_json(asdict(record)))


def _check_json(value: Any, *, budget: int, post_event: bool = False) -> None:
    nodes = 0
    text_bytes = 0

    def visit(item: Any, depth: int) -> None:
        nonlocal nodes, text_bytes
        nodes += 1
        if depth > 32 or nodes > 10000:
            raise _invalid()
        if item is None or type(item) is bool:
            return
        if type(item) is str:
            text_bytes += len(item.encode("utf-8", "strict"))
            return
        if type(item) is int and -(10**640) < item < 10**640:
            return
        if type(item) is float and math.isfinite(item):
            return
        if isinstance(item, list) and len(item) <= 1024:
            for child in item:
                visit(child, depth + 1)
            return
        if isinstance(item, dict) and len(item) <= 1024 and all(type(k) is str for k in item):
            for key, child in item.items():
                text_bytes += len(key.encode("utf-8", "strict"))
                visit(child, depth + 1)
            return
        raise _invalid()

    visit(value, 0)
    # Command stdin is bounded before parsing. Bound decoded text for direct
    # Python callers too, without charging a post event for JSON escape expansion.
    size = text_bytes if post_event else len(_json(value).encode())
    if size > budget:
        raise _invalid()


def _object(value: Any, keys: str) -> dict[str, Any]:
    if type(value) is not dict or set(value) != set(keys.split()):
        raise _invalid()
    return value


def _text(value: Any) -> str:
    if type(value) is not str or not value.strip() or len(value.encode()) > 256:
        raise _invalid()
    return value


def _digest(value: Any) -> str:
    if type(value) is not str or re.fullmatch("[0-9a-f]{64}", value) is None:
        raise _invalid()
    return value


def _path(value: Any) -> str:
    if type(value) is not str or not value.startswith("/") or "\x00" in value:
        raise _invalid()
    path = PurePosixPath(value)
    if ".." in path.parts or value != str(path) or path == PurePosixPath("/") or path.is_relative_to("/tmp"):
        raise _invalid()
    return value


def _session(value: Any) -> SessionBinding:
    item = _object(value, "activation_id epoch subject native_session_id native_agent_id")
    return SessionBinding(**{key: _text(val) for key, val in item.items()})


def _call(value: Any) -> CallKey:
    item = _object(value, "request provider_response_id provider_call_id")
    req = _object(item["request"], "session request_id attempt_id route_id")
    return CallKey(
        RequestBinding(
            _session(req["session"]),
            _text(req["request_id"]),
            _text(req["attempt_id"]),
            _text(req["route_id"]),
        ),
        _text(item["provider_response_id"]),
        _text(item["provider_call_id"]),
    )


def _native(value: Any) -> NativeKey:
    item = _object(value, "session native_call_id invocation_attempt_id")
    return NativeKey(
        _session(item["session"]), _text(item["native_call_id"]), _text(item["invocation_attempt_id"])
    )


def _binding_check(binding: HookBinding) -> None:
    if binding.profile != CLAUDE_PROFILE or binding.runtime.version != "2.1.318":
        raise _invalid()
    _digest(binding.runtime.executable_sha256)
    _digest(binding.effective_config_sha256)
    _session(_wire(binding.session))
    if binding.guarded_tool_names is not None:
        if not binding.observed_tool_inventory:
            raise _invalid()
        try:
            claude_hook_matcher(binding.guarded_tool_names)
        except ValueError as exc:
            raise _invalid() from exc
    if (
        not binding.tool_bindings
        or type(binding.observed_tool_inventory) is not bool
        or not binding.supported_tools
        or len(set(binding.supported_tools)) != len(binding.supported_tools)
    ):
        raise _invalid()
    provider_names = [tool.provider_name for tool in binding.tool_bindings]
    native_names = [tool.native_name for tool in binding.tool_bindings]
    if len(set(native_names)) != len(native_names) or len(set(provider_names)) != len(provider_names):
        raise _invalid()
    if set(provider_names) != set(binding.supported_tools):
        raise _invalid()
    limits = asdict(binding.limits)
    for name, maximum in asdict(NativeLimits.for_profile(binding.profile)).items():
        value = limits[name]
        if (
            type(value) not in (int, float)
            or not math.isfinite(value)
            or not 0 < value <= maximum
            or type(maximum) is int
            and type(value) is not int
        ):
            raise _invalid()
    if binding.limits.feedback_bytes < 256:
        raise _invalid()
    for tool in binding.tool_bindings:
        _text(tool.provider_name)
        _text(tool.native_name)
        _digest(tool.schema_sha256)
        _digest(tool.context.schema_sha256)
        _digest(tool.context.policy_sha256)
        _digest(tool.context.environment_policy_sha256)
        if not valid_working_directory(tool.context.cwd):
            raise _invalid()
        if (
            tool.argument_projection != "identity"
            or tool.schema_sha256 != tool.context.schema_sha256
            or tool.context.pty is not False
            or tool.context.background is not False
            or tool.context.stdin_mode != "none"
            or tool.context.shell_argv
        ):
            raise _invalid()
        if not binding.observed_tool_inventory and tool.native_name in (
            "Agent",
            "Task",
            "WebFetch",
            "WebSearch",
            "Skill",
            "ToolSearch",
            "EnterWorktree",
        ):
            raise _invalid()


def _actor(event: JsonObject, binding: HookBinding) -> HookBinding:
    if binding.observed_tool_inventory and ("agent_id" in event or "agent_type" in event):
        # This launch profile excludes --agent. Do not treat a partial child identity as root.
        _text(event.get("agent_type"))
        return replace(binding, session=claude_child_session(binding.session, event.get("agent_id")))
    return binding


def _event(event: JsonObject, binding: HookBinding, kind: str) -> NativeToolBinding:
    _binding_check(binding)
    post_event = kind in ("PostToolUse", "PostToolUseFailure")
    _check_json(
        event, budget=_POST_EVENT_BYTES if post_event else binding.limits.rpc_bytes, post_event=post_event
    )
    required = {"hook_event_name", "session_id", "cwd", "tool_name", "tool_input", "tool_use_id"}
    extra = {
        "agent_id",
        "transcript_path",
        "prompt_id",
        "permission_mode",
        "effort",
        "turn_id",
        "model",
        "duration_ms",
    }
    if binding.observed_tool_inventory:
        extra.update(("scratchpad_dir", "mcp_server", "agent_type"))
    if kind == "PostToolUse":
        required.add("tool_response")
    elif kind == "PostToolUseFailure":
        required.update(("error", "is_interrupt"))
    if not required <= set(event) or set(event) - required - extra:
        raise _invalid()
    for field in ("hook_event_name", "session_id", "tool_name", "tool_use_id"):
        _text(event[field])
    if binding.guarded_tool_names is not None and event["tool_name"] not in binding.guarded_tool_names:
        raise _invalid()
    if event["hook_event_name"] != kind or event["session_id"] != binding.session.native_session_id:
        raise _invalid()
    if "agent_id" in event and event["agent_id"] != binding.session.native_agent_id:
        raise _invalid()
    for key in extra & set(event):
        if key == "duration_ms":
            if type(event[key]) not in (int, float) or cast(float, event[key]) < 0:
                raise _invalid()
        elif key == "mcp_server":
            if type(event[key]) is not dict:
                raise _invalid()
        elif key == "effort":
            # Pinned 2.1.318 tool hooks report inert metadata as {"level": ...}.
            # Validate the exact bounded shape; it supplies no invocation authority.
            effort = _object(event[key], "level")
            if effort["level"] not in ("low", "medium", "high", "xhigh", "max"):
                raise _invalid()
        elif type(event[key]) is not str:
            raise _invalid()
    arguments = event["tool_input"]
    if type(arguments) is not dict or "nomos" in arguments or "__nomos_intent" in arguments:
        raise _invalid()
    if not binding.observed_tool_inventory or event["tool_name"] == "Bash":
        if any(arguments.get(key) not in (None, False) for key in ("run_in_background", "background", "pty")):
            raise _invalid()
        if "stdin" in arguments or "stdin_mode" in arguments or "yield_time_ms" in arguments:
            raise _invalid()
    if kind == "PostToolUseFailure" and (
        type(event["error"]) is not str or type(event["is_interrupt"]) is not bool
    ):
        raise _invalid()
    # A Bash command can change the session cwd before its terminal hook runs.
    if not valid_working_directory(event["cwd"]):
        raise _invalid()
    if binding.observed_tool_inventory:
        # The broker supplies the exact per-request name and schema digest on native.resolve.
        return binding.tool_bindings[0]
    matches = [tool for tool in binding.tool_bindings if tool.native_name == event["tool_name"]]
    if len(matches) != 1:
        raise _invalid()
    return matches[0]


async def _rpc(broker: BrokerPort, binding: HookBinding, method: str, payload: JsonObject) -> JsonObject:
    result = await asyncio.wait_for(broker.call(method, payload), timeout=binding.limits.rpc_timeout(method))
    _check_json(result, budget=binding.limits.rpc_bytes)
    return result


async def _resolve(event: JsonObject, binding: HookBinding, broker: BrokerPort) -> InvocationBinding:
    result = _object(
        await _rpc(
            broker,
            binding,
            "native.resolve",
            {"binding": _wire(binding.session), "native_call_id": event["tool_use_id"]},
        ),
        "binding",
    )
    optional = " observed_schema_sha256 observed_tool_name"
    observed = binding.observed_tool_inventory
    item = _object(result["binding"], "call native claim_id" + (optional if observed else ""))
    if observed and item["observed_tool_name"] != event["tool_name"]:
        raise _invalid()
    call = _call(item["call"])
    native = None if item["native"] is None else _native(item["native"])
    claim_id = None if item["claim_id"] is None else _text(item["claim_id"])
    if call.request.session != binding.session or (
        native is not None
        and (native.session != binding.session or native.native_call_id != event["tool_use_id"])
    ):
        raise _invalid()
    if observed:
        return ObservedInvocationBinding(
            call, native, claim_id, _digest(item["observed_schema_sha256"]), _text(item["observed_tool_name"])
        )
    return InvocationBinding(call, native, claim_id)


def _denial_stdout(value: JsonObject) -> str:
    # Feedback transport counts actual UTF-8, while canonical hashes remain ASCII escaped.
    stop = value.get("code") == "council_retry_blocked"
    return _json(
        {
            **(
                {
                    "continue": False,
                    "stopReason": "Nomos could not complete review. No tool ran. Retry after review is available.",
                }
                if stop
                else {}
            ),
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": _json(value, ensure_ascii=False),
            },
        },
        ensure_ascii=False,
    )


def _bounded_denial(value: JsonObject, budget: int) -> str:
    stdout = _denial_stdout(value)
    if len(stdout.encode()) <= budget:
        return stdout
    value = json.loads(_json(value))
    omitted = value.setdefault("omitted_paths", [])
    if type(omitted) is not list or any(type(path) is not str for path in omitted):
        raise _invalid()
    value["feedback_truncated"] = True
    leaves: list[tuple[int, int, str, Any, Any]] = []
    preferred = {
        "status",
        "execution_status",
        "decision_id",
        "guidance",
        "missing_permissions",
        "version",
        "guarantee_level",
        "decision_ref",
        "code",
    }

    def collect(item: Any, path: str = "", priority: int = 0) -> None:
        entries = item.items() if type(item) is dict else enumerate(item)
        for key, child in entries:
            if key in ("omitted_paths", "feedback_truncated"):
                continue
            child_path = path + "/" + str(key).replace("~", "~0").replace("/", "~1")
            child_priority = max(priority, int(key in preferred))
            if type(child) is str and child:
                leaves.append((child_priority, -len(child.encode()), child_path, item, key))
            elif type(child) in (dict, list):
                collect(child, child_path, child_priority)

    collect(value)
    for _, _, path, parent, key in sorted(leaves, key=lambda leaf: leaf[:3]):
        original = parent[key]
        if path not in omitted:
            omitted.append(path)
        parent[key] = ""
        stdout = _denial_stdout(value)
        if len(stdout.encode()) > budget:
            continue
        # Search Unicode character boundaries, measuring the entire doubly escaped wrapper.
        low, high = 0, len(original)
        while low < high:
            middle = (low + high + 1) // 2
            parent[key] = original[:middle]
            if len(_denial_stdout(value).encode()) <= budget:
                low = middle
            else:
                high = middle - 1
        parent[key] = original[:low]
        return _denial_stdout(value)
    raise _invalid()


def _deny(binding: HookBinding, feedback: JsonObject | None = None, *, post: bool = False) -> HookReply:
    if not post:
        try:
            value: JsonObject = (
                feedback
                if feedback is not None
                else {
                    "status": "denied",
                    "code": "native_governance_unavailable",
                    "execution_status": "not_executed",
                    "message": _UNAVAILABLE,
                }
            )
            _check_json(value, budget=binding.limits.rpc_bytes)
            return HookReply(0, _bounded_denial(value, binding.limits.feedback_bytes), "", "deny")
        except (ValueError, TypeError, RecursionError, UnicodeError):
            pass
    return HookReply(2, "", _UNCONFIRMED if post else _UNAVAILABLE, "deny")


async def claude_pre(
    event: JsonObject,
    binding: HookBinding,
    broker: BrokerPort,
    *,
    verify_readiness: Callable[[], None] | None = None,
) -> HookReply:
    """Allow only after the exact resolved call has an exact one-use claim."""
    claim_pending = False
    try:
        binding = _actor(event, binding)
        tool = _event(event, binding, "PreToolUse")
        if event["tool_name"] in CLAUDE_CHILD_TOOLS:
            return _deny(
                binding,
                {
                    "stage": "PreToolUse",
                    "status": "denied",
                    "code": "child_session_unsupported",
                    "execution_status": "not_executed",
                    "decision_id": None,
                    "message": "Nomos cannot certify child completion from a launch acknowledgment.",
                    "action": "Use foreground tools in the current session.",
                },
            )
        resolved = await _resolve(event, binding, broker)
        if resolved.native is not None or resolved.claim_id is not None:
            claim_pending = resolved.claim_id is not None
            raise _invalid()
        if isinstance(resolved, ObservedInvocationBinding):
            tool = tool.for_observed_schema(
                _text(resolved.observed_tool_name), _digest(resolved.observed_schema_sha256)
            )
        native = NativeKey(binding.session, _text(event["tool_use_id"]), str(uuid4()))
        invocation = NativeInvocation(
            resolved.call,
            native,
            tool.native_name,
            cast(JsonObject, event["tool_input"]),
            replace(tool.context, cwd=cast(str, event["cwd"])),
        )
        payload: JsonObject = {"invocation": _wire(invocation)}
        if binding.observed_tool_inventory and "prompt_id" in event:
            payload["prompt_id"] = _text(event["prompt_id"])
        result = _object(await _rpc(broker, binding, "call.authorize", payload), "decision")
        decision = _object(result["decision"], "status feedback permit_id writ_sha256 guarantee_level")
        if decision["guarantee_level"] != "cooperative" or type(decision["feedback"]) is not dict:
            raise _invalid()
        if decision["status"] == "denied":
            if decision["permit_id"] is not None or decision["writ_sha256"] is not None:
                raise _invalid()
            return _deny(binding, decision["feedback"])
        if decision["status"] != "authorized":
            raise _invalid()
        permit_id = _text(decision["permit_id"])
        writ = _digest(decision["writ_sha256"])
        if verify_readiness is not None:
            verify_readiness()
        claim_pending = True
        claimed = _object(
            await _rpc(
                broker, binding, "call.claim", {"invocation": payload["invocation"], "permit_id": permit_id}
            ),
            "claim",
        )
        claim = _object(claimed["claim"], "claim_id call native writ_sha256 boundary")
        _text(claim["claim_id"])
        if (
            _call(claim["call"]) != resolved.call
            or _native(claim["native"]) != native
            or claim["writ_sha256"] != writ
            or claim["boundary"] != "prehook_claimed"
        ):
            raise _invalid()
        return HookReply(
            0,
            "{}"
            if binding.observed_tool_inventory
            else _json(
                {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow"}}
            ),
            "",
            "allow",
        )
    except Exception as exc:
        # A broker refusal may describe an earlier claim even before this hook attempts one.
        uncertain = claim_pending or (isinstance(exc, NativeError) and exc.execution_status == "unknown")
        if (
            isinstance(exc, BrokerRefusal)
            and exc.code == "evidence_expired"
            and exc.execution_status == "not_executed"
        ):
            uncertain = False
            code = exc.code
            message = "A cited result expired before execution. Use only current receipts. No tool ran."
        elif uncertain:
            code = "claim_status_unknown"
            message = "Nomos could not confirm the prior claim. Reconcile execution before retrying."
        elif isinstance(exc, TimeoutError):
            code = "native_hook_timeout"
            message = "Nomos timed out before claiming this call. The tool did not run."
        else:
            code, message = "native_governance_unavailable", _UNAVAILABLE
        return _deny(
            binding,
            {
                "status": "denied",
                "stage": "PreToolUse",
                "code": code,
                "execution_status": "unknown" if uncertain else "not_executed",
                "decision_id": None,
                "message": message,
            },
        )


async def _observe(
    event: JsonObject,
    binding: HookBinding,
    broker: BrokerPort,
    *,
    failure: bool,
    readiness_expires_at: float | None = None,
    artifact_policy: ArtifactPolicy | None = None,
) -> HookReply:
    try:
        kind: Literal["PostToolUseFailure", "PostToolUse"] = (
            "PostToolUseFailure" if failure else "PostToolUse"
        )
        binding = _actor(event, binding)
        _event(event, binding, kind)
        resolved = await _resolve(event, binding, broker)
        if resolved.native is None or resolved.claim_id is None:
            raise _invalid()
        value = (
            {"error": event["error"], "is_interrupt": event["is_interrupt"]}
            if failure
            else event["tool_response"]
        )
        source = "claude." + kind
        outcome = ("cancelled" if event["is_interrupt"] else "failure") if failure else "success"
        if not failure and type(value) is dict:
            if "isError" in value:
                outcome = (
                    ("failure" if value["isError"] else "success")
                    if type(value["isError"]) is bool
                    else "unknown"
                )
            if "interrupted" in value and value["interrupted"] is not False:
                outcome = "cancelled" if value["interrupted"] is True else "unknown"
        finality = "unknown" if outcome in ("unknown", "cancelled") else "terminal"
        if not failure and type(value) is dict:
            # Only interpret top-level lifecycle fields from the pinned tool that owns them.
            # A launch may be reported even if the original proposal requested foreground work.
            bash_launch = event["tool_name"] == "Bash" and (
                value.get("backgroundTaskId")
                or value.get("backgroundedByUser") is True
                or value.get("timedOutAfterMs")
            )
            child_launch = event["tool_name"] in CLAUDE_CHILD_TOOLS and (
                value.get("isAsync") is True
                or value.get("status") == "async_launched"
                or (value.get("agentId") and value.get("status") != "completed" and outcome == "success")
            )
            if bash_launch or child_launch:
                outcome, finality = "unknown", "launch"
        observation: JsonObject = {
            "call": _wire(resolved.call),
            "native": _wire(resolved.native),
            "claim_id": resolved.claim_id,
            "event_id": _hash({"native": _wire(resolved.native), "source": source}),
            "source": source,
            "outcome": outcome,
            "representation": "hook_json",
            "captured_base64": "",
            "complete": False,
            "truncated": False,
            "original_bytes": None,
            "finality": finality,
            "executed_arguments_sha256": (
                hashlib.sha256(canonical_tool_arguments(cast(JsonObject, event["tool_input"]))).hexdigest()
                if binding.observed_tool_inventory
                else None
            ),
        }
        if (
            not failure
            and event["tool_name"] == "Bash"
            and isinstance(value, dict)
            and isinstance(value.get("persistedOutputPath"), str)
            and value["persistedOutputPath"]
        ):
            digest = artifact_digest(value, artifact_policy) if finality == "terminal" else None
            observation["claude_capture"] = {
                "cli_preview": True,
                "artifact_digest": dict(digest) if digest is not None else None,
            }
        payload: JsonObject = {"observation": observation}
        if readiness_expires_at is not None:
            if time.time() >= readiness_expires_at:
                raise _invalid()
            payload["deadline"] = readiness_expires_at
        # Reserve the complete authenticated frame before adding base64 output.
        # The initial false spelling also covers the shorter true spelling.
        if hasattr(broker, "remaining_request_bytes"):
            remaining = broker.remaining_request_bytes("result.observe", payload)
        else:
            remaining = binding.limits.rpc_bytes - len(_json(payload, ensure_ascii=False).encode())
        maximum = min(binding.limits.observation_bytes, 3 * (remaining // 4))
        if maximum <= 0:
            raise _invalid()
        captured = _json(value, ensure_ascii=False).encode()
        if len(captured) > maximum:
            observation["truncated"] = True
            captured = captured[:maximum].decode("utf-8", errors="ignore").encode()
        observation["captured_base64"] = base64.b64encode(captured).decode()
        result = _object(await _rpc(broker, binding, "result.observe", payload), "receipt")
        receipt: ObservationReceipt = _construct(ObservationReceipt, result["receipt"])
        _text(receipt.observation_id)
        if receipt.evidence_id is not None:
            _text(receipt.evidence_id)
        return HookReply.from_observation(
            receipt,
            captured,
            event=kind,
            terminal=finality == "terminal",
            feedback_bytes=binding.limits.feedback_bytes,
            report_unavailable=binding.observed_tool_inventory,
        )
    except Exception:
        return _deny(binding, post=True)


async def claude_post(
    event: JsonObject,
    binding: HookBinding,
    broker: BrokerPort,
    *,
    artifact_policy: ArtifactPolicy | None = None,
) -> HookReply:
    """Submit a bounded observation of the claimed foreground tool result."""
    return await _observe(event, binding, broker, failure=False, artifact_policy=artifact_policy)


async def claude_failure(event: JsonObject, binding: HookBinding, broker: BrokerPort) -> HookReply:
    """Observe failure or interruption without claiming independent execution."""
    return await _observe(event, binding, broker, failure=True)


def _selected_batch_calls(event: JsonObject, binding: HookBinding) -> list[dict]:
    if (
        not binding.observed_tool_inventory
        or event.get("hook_event_name") != "PostToolBatch"
        or event.get("session_id") != binding.session.native_session_id
        or event.get("agent_id", binding.session.native_agent_id) != binding.session.native_agent_id
    ):
        raise _invalid()
    calls = event.get("tool_calls")
    if type(calls) is not list or len(calls) > binding.limits.calls_per_response:
        raise _invalid()
    selected = []
    for call in calls:
        if not isinstance(call, dict):
            raise _invalid()
        name = _text(call.get("tool_name"))
        if binding.guarded_tool_names is not None and name not in binding.guarded_tool_names:
            continue
        selected.append(call)
    return selected


async def claude_batch(
    event: JsonObject, binding: HookBinding, broker: BrokerPort, deadline: float
) -> HookReply:
    """Report the identities in the native completed batch; tool result text is never evidence here."""
    _binding_check(binding)
    entries: list[JsonValue] = []
    binding = _actor(event, binding)
    for call in _selected_batch_calls(event, binding):
        name = call["tool_name"]
        arguments = call.get("tool_input")
        if not isinstance(arguments, dict):
            raise _invalid()
        entries.append(
            {
                "tool_use_id": _text(call.get("tool_use_id")),
                "tool_name": name,
                "arguments_sha256": hashlib.sha256(canonical_tool_arguments(arguments)).hexdigest(),
            }
        )
    if binding.guarded_tool_names is not None and not entries:
        return HookReply(0, "{}", "", "observed")
    result = await _rpc(
        broker,
        binding,
        "batch.complete",
        {
            "binding": _wire(binding.session),
            "calls": entries,
            "deadline": deadline,
        },
    )
    if _object(result, "recorded")["recorded"] is not True:
        raise _invalid()
    return HookReply(0, "{}", "", "observed")


def _settings_verified(
    settings: dict[str, Any],
    timeout: float,
    names: list[str],
    *,
    observed: bool = False,
    guarded_tool_names: tuple[str, ...] | None = None,
    prompt_capture: bool = False,
) -> bool:
    """Check actual platform settings, rather than trusting normalized summary flags."""
    if set(settings) - {"hooks", "permissions", "enabledPlugins"} or settings.get("enabledPlugins"):
        return False
    permissions = settings.get("permissions")
    if observed and permissions is not None:
        return False
    if not observed and (
        type(permissions) is not dict
        or type(permissions.get("allow")) is not list
        or any(type(name) is not str for name in permissions["allow"])
        or len(set(permissions["allow"])) != len(permissions["allow"])
        or set(permissions["allow"]) != set(names)
        or not permissions.get("deny")
    ):
        return False
    hooks = settings.get("hooks")
    required = {"PreToolUse": "pre", "PostToolUse": "post", "PostToolUseFailure": "failure"}
    if observed:
        required["PostToolBatch"] = "batch"
        if prompt_capture:
            required["UserPromptSubmit"] = "prompt"
    if type(hooks) is not dict or set(hooks) != set(required):
        return False
    for kind, verb in required.items():
        entries = hooks[kind]
        if type(entries) is not list or len(entries) != 1:
            return False
        entry = entries[0]
        if type(entry) is not dict:
            return False
        if kind in ("PostToolBatch", "UserPromptSubmit"):
            if set(entry) != {"hooks"}:
                return False
        elif set(entry) != {"matcher", "hooks"} or entry["matcher"] != claude_hook_matcher(
            guarded_tool_names
        ):
            return False
        commands = entry["hooks"]
        if type(commands) is not list or len(commands) != 1:
            return False
        command = commands[0]
        if (
            type(command) is not dict
            or set(command) != {"type", "command", "args", "timeout", "onFailure"}
            or command["type"] != "command"
            or command["onFailure"] != "block"
            or command["timeout"] != timeout
            or type(command["command"]) is not str
            or not command["command"].startswith("/")
            or type(command["args"]) is not list
            or not command["args"]
            or command["args"][-1] != verb
            or any(type(arg) is not str or "\x00" in arg for arg in command["args"])
        ):
            return False
    return True


def claude_capabilities(
    runtime: RuntimeManifest, config: EffectiveConfig, isolation: IsolationEvidence
) -> CapabilityReport:
    """Inspect supervisor-provided evidence without starting a CLI or a broker."""
    _path(runtime.executable)
    _text(runtime.version)
    _text(runtime.platform)
    _digest(runtime.executable_sha256)
    _digest(config.sha256)
    _digest(isolation.binary_sha256)
    _digest(isolation.config_sha256)
    _digest(isolation.trace_sha256)
    _path(isolation.scratch_root)
    _path(isolation.runtime_dir)
    _check_json(config.content, budget=1048576)
    content = _object(
        config.content,
        "profile acknowledge_cooperative_limits runtime_sha256 hook_timeout_seconds synchronous on_failure tool_bindings unsupported_reachable relay_gateway_url relay_registration_digest native_settings"
        + (" persisted_artifact" if "persisted_artifact" in config.content else "")
        + (" observed_tool_inventory" if "observed_tool_inventory" in config.content else "")
        + (" prompt_capture" if "prompt_capture" in config.content else "")
        + (" guarded_tool_names" if "guarded_tool_names" in config.content else ""),
    )
    try:
        ArtifactPolicy.from_config(content.get("persisted_artifact"))
    except ValueError as exc:
        raise _invalid() from exc
    _digest(content["runtime_sha256"])
    _digest(content["relay_registration_digest"])
    if (
        type(content.get("observed_tool_inventory", False)) is not bool
        or type(content.get("prompt_capture", False)) is not bool
        or (content.get("prompt_capture") and not content.get("observed_tool_inventory"))
        or type(content["acknowledge_cooperative_limits"]) is not bool
        or type(content["synchronous"]) is not bool
        or type(isolation.verified) is not bool
        or type(content["hook_timeout_seconds"]) not in (int, float)
        or type(content["native_settings"]) is not dict
        or type(content["tool_bindings"]) is not list
        or type(content["unsupported_reachable"]) is not list
    ):
        raise _invalid()
    scope = content.get("guarded_tool_names")
    if scope is not None:
        if not content.get("observed_tool_inventory") or not isinstance(scope, list):
            raise _invalid()
        try:
            claude_hook_matcher(tuple(scope))
        except ValueError as exc:
            raise _invalid() from exc
    profile = _text(content["profile"])
    gateway = urlsplit(_text(content["relay_gateway_url"]))
    if (
        gateway.scheme not in ("http", "https")
        or not gateway.hostname
        or (gateway.scheme == "http" and gateway.hostname not in ("localhost", "127.0.0.1", "::1"))
        or gateway.username
        or gateway.password
        or gateway.query
        or gateway.fragment
    ):
        raise _invalid()
    structural_match = (
        profile == CLAUDE_PROFILE
        and runtime.version == "2.1.318"
        and runtime.platform == "linux"
        and _hash(content) == config.sha256
        and isolation.config_sha256 == config.sha256
        and isolation.binary_sha256 == runtime.executable_sha256 == content["runtime_sha256"]
    )
    bindings = content["tool_bindings"]
    names = []
    native_names = []
    for item in bindings:
        tool = _object(item, "provider_name native_name schema_sha256 argument_projection context")
        names.append(_text(tool["provider_name"]))
        native_names.append(_text(tool["native_name"]))
        _digest(tool["schema_sha256"])
        _object(
            tool["context"],
            "cwd shell_argv environment_policy_sha256 pty stdin_mode background schema_sha256 policy_sha256",
        )
    inventory = (
        bool(names)
        and len(set(names)) == len(names)
        and set(names) == set(config.tool_inventory)
        and tuple(content["unsupported_reachable"]) == config.unsupported_reachable
        and not config.unsupported_reachable
    )
    sync = content["synchronous"] is True and content["hook_timeout_seconds"] >= 20
    blocking = (
        sync
        and content["on_failure"] == "block"
        and _settings_verified(
            content["native_settings"],
            content["hook_timeout_seconds"],
            native_names,
            observed=content.get("observed_tool_inventory", False),
            prompt_capture=content.get("prompt_capture", False),
            guarded_tool_names=tuple(scope) if scope is not None else None,
        )
    )
    verified: Literal["verified", "unknown"] = "verified" if structural_match else "unknown"
    predicates: dict[str, Literal["verified", "unsupported", "unknown"]] = {
        "scratch_path_conformance": "verified" if structural_match and isolation.verified else "unknown",
        "native_id_mapping": verified,
        "json_schema_inventory": "verified" if structural_match and inventory else "unknown",
        "managed_relay_capture": verified,
        "synchronous_hook": "verified" if structural_match and sync else "unknown",
        "strict_broker_reply": verified,
        "failure_is_denial": "verified" if structural_match and blocking else "unknown",
        "final_input_binding": "unsupported",
        "protected_origin": "unsupported",
        "protected_signer": "unsupported",
    }
    limits = _LIMITATIONS + (
        ()
        if blocking
        else (
            "failure_is_denial",
            "failure_is_denial is unknown without synchronous onFailure:block.",
        )
    )
    return CapabilityReport(
        "claude",
        profile,
        runtime,
        config.sha256,
        predicates,
        False,
        limits,
        (
            runtime.executable_sha256,
            config.sha256,
            isolation.trace_sha256,
            content["relay_registration_digest"],
        ),
    )


def _cli_args(args: tuple[str, ...]) -> None:
    """Allow documented presentation/model flags without configuration overrides."""
    index = 0
    prompts = 0
    while index < len(args):
        arg = args[index]
        if type(arg) is not str or "\x00" in arg:
            raise _invalid()
        if arg in ("-p", "--print", "--verbose"):
            index += 1
            continue
        if arg in ("--model", "--output-format", "--input-format"):
            index += 1
            if index >= len(args):
                raise _invalid()
            value = _text(args[index])
            if value.startswith("-"):
                raise _invalid()
            if arg == "--output-format" and value not in ("text", "json", "stream-json"):
                raise _invalid()
            if arg == "--input-format" and value != "text":
                raise _invalid()
        elif arg.startswith("-"):
            raise _invalid()
        else:
            prompts += 1
            if prompts > 1:
                raise _invalid()
        index += 1


def _preparation_hooks(settings: JsonObject, spec: LaunchSpec) -> None:
    """Accept structural settings only for preparation; production checks exact generated bytes."""
    hooks = _object(settings.get("hooks"), "PreToolUse PostToolUse PostToolUseFailure")
    names = {tool.native_name for tool in spec.binding.tool_bindings}
    timeout = spec.config.content["hook_timeout_seconds"]
    for kind, verb in (("PreToolUse", "pre"), ("PostToolUse", "post"), ("PostToolUseFailure", "failure")):
        entries = hooks[kind]
        if type(entries) is not list or not entries:
            raise _invalid()
        covered = set()
        for item in entries:
            entry = _object(item, "matcher hooks")
            matcher = _text(entry["matcher"])
            # The supported matcher grammar is the whole inventory or literal name alternatives.
            choices = matcher.split("|")
            selected = (
                names
                if matcher == ".*"
                else {name for name in names if name in choices or re.escape(name) in choices}
            )
            if (
                not selected
                or matcher != ".*"
                and any(
                    choice not in names and choice not in {re.escape(name) for name in names}
                    for choice in choices
                )
            ):
                raise _invalid()
            covered.update(selected)
            commands = entry["hooks"]
            if type(commands) is not list or len(commands) != 1:
                raise _invalid()
            command = commands[0]
            if type(command) is not dict or set(command) - {
                "type",
                "command",
                "args",
                "timeout",
                "onFailure",
                "async",
            }:
                raise _invalid()
            if (
                command.get("type") != "command"
                or command.get("onFailure") != "block"
                or command.get("async", False) is not False
                or type(command.get("timeout")) not in (int, float)
                or command["timeout"] != timeout
            ):
                raise _invalid()
            text = command.get("command")
            if type(text) is not str or not text or "\x00" in text:
                raise _invalid()
            if "args" in command:
                if type(command["args"]) is not list:
                    raise _invalid()
                actual = (text, *command["args"])
            else:
                actual = tuple(shlex.split(text))
            if actual != (*spec.hook_command, verb):
                raise _invalid()
        if covered != names:
            raise _invalid()


def claude_configuration(spec: LaunchSpec) -> NativeConfiguration:
    """Generate supported isolated settings only for an acknowledged cooperative profile."""
    report = claude_capabilities(spec.runtime, spec.config, spec.isolation)
    _path(spec.scratch_root)
    _path(spec.runtime_dir)
    _check_json(list(spec.cli_args), budget=262144)
    if (
        report.profile != CLAUDE_PROFILE
        or spec.activation.profile != CLAUDE_PROFILE
        or spec.binding.profile != CLAUDE_PROFILE
        or spec.binding.observed_tool_inventory != spec.config.content.get("observed_tool_inventory", False)
        or (list(spec.binding.guarded_tool_names) if spec.binding.guarded_tool_names is not None else None)
        != spec.config.content.get("guarded_tool_names")
        or spec.config.content["acknowledge_cooperative_limits"] is not True
        or spec.config.content["on_failure"] != "block"
        or any(
            report.predicates[key] != "verified"
            for key in (
                "scratch_path_conformance",
                "native_id_mapping",
                "json_schema_inventory",
                "managed_relay_capture",
                "synchronous_hook",
                "strict_broker_reply",
            )
        )
        or spec.isolation.scratch_root != spec.scratch_root
        or spec.isolation.runtime_dir != spec.runtime_dir
        or spec.binding.runtime != spec.runtime
        or spec.binding.effective_config_sha256 != spec.config.sha256
        or spec.binding.session.activation_id != spec.activation.activation_id
        or spec.binding.session.epoch != spec.activation.epoch
        or spec.gateway_url != spec.config.content["relay_gateway_url"]
        or sorted((_wire(t) for t in spec.binding.tool_bindings), key=_json)
        != sorted(cast(list[JsonObject], spec.config.content["tool_bindings"]), key=_json)
    ):
        raise NativeError(
            "unsupported_runtime_capability",
            "not_executed",
            "Claude cooperative prerequisites are not verified.",
        )
    _binding_check(spec.binding)
    if (
        not PurePosixPath(spec.runtime_dir).is_relative_to(spec.scratch_root)
        or len(spec.runtime_dir.encode()) > 90
    ):
        raise _invalid()
    if not spec.hook_command or any(
        type(arg) is not str or not arg or "\x00" in arg for arg in spec.hook_command
    ):
        raise _invalid()
    _path(spec.hook_command[0])
    _cli_args(spec.cli_args)
    root = spec.scratch_root
    settings_path = root + "/claude-config/settings.json"
    settings = json.loads(_json(spec.config.content["native_settings"]))
    if set(settings) - {"hooks", "permissions", "enabledPlugins"} or settings.get("enabledPlugins"):
        raise _invalid()
    if spec.binding.observed_tool_inventory:
        expected = claude_hook_settings(
            spec.hook_command,
            cast(float, spec.config.content["hook_timeout_seconds"]),
            spec.binding.guarded_tool_names,
            prompt_capture=spec.config.content.get("prompt_capture") is True,
        )
        if settings != expected:
            raise _invalid()
        argv = claude_bootstrap_argv(
            spec.runtime.executable, spec.cli_args, settings_path, spec.binding.session.native_session_id
        )
    else:
        hooks = {}
        timeout = spec.config.content["hook_timeout_seconds"]
        for kind, command in (
            ("PreToolUse", "pre"),
            ("PostToolUse", "post"),
            ("PostToolUseFailure", "failure"),
        ):
            hooks[kind] = [
                {
                    "matcher": ".*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": spec.hook_command[0],
                            "args": [*spec.hook_command[1:], command],
                            "timeout": timeout,
                            "onFailure": "block",
                        }
                    ],
                }
            ]
        _preparation_hooks(settings, spec)
        settings["hooks"] = hooks
        names = [tool.native_name for tool in spec.binding.tool_bindings]
        permissions = settings.get("permissions")
        if (
            type(permissions) is not dict
            or set(permissions.get("allow", [])) != set(names)
            or not permissions.get("deny")
            or set(permissions) - {"allow", "deny", "defaultMode"}
            or permissions.get("defaultMode", "dontAsk") != "dontAsk"
            or any(type(rule) is not str for rule in permissions["deny"])
        ):
            raise _invalid()
        builtin = [name for name in names if not name.startswith("mcp__")]
        argv = (
            spec.runtime.executable,
            *spec.cli_args,
            "--restricted",
            "--setting-sources",
            "",
            "--settings",
            settings_path,
            "--strict-mcp-config",
            "--mcp-config",
            '{"mcpServers":{}}',
            "--tools",
            ",".join(builtin),
            "--allowedTools",
            ",".join(names),
            "--permission-mode",
            "dontAsk",
            "--no-session-persistence",
            "--session-id",
            spec.binding.session.native_session_id,
        )
    child_environ = {
        "TMPDIR": root + "/tmp",
        "TMP": root + "/tmp",
        "TEMP": root + "/tmp",
        "CLAUDE_CODE_TMPDIR": root + "/tmp",
        "XDG_RUNTIME_DIR": spec.runtime_dir,
        "XDG_CACHE_HOME": root + "/cache",
        "CLAUDE_CONFIG_DIR": root + "/claude-config",
        "ANTHROPIC_BASE_URL": spec.gateway_url,
        "ANTHROPIC_API_KEY": "local-relay-placeholder-not-a-secret",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "DISABLE_AUTOUPDATER": "1",
        "DISABLE_TELEMETRY": "1",
        "DISABLE_ERROR_REPORTING": "1",
    }
    manifest = {
        "schema_version": 1,
        "kind": "native-launch",
        "launch_spec": _wire(spec),
        "broker_client_file": {"file": root + "/broker-native-client.json"},
        "readiness_file": {"file": root + "/native-readiness.json"},
    }
    files = {settings_path: _json(settings)}
    if spec.binding.observed_tool_inventory and (
        spec.config.content.get("prompt_capture") or len(_json(manifest).encode()) > 65536
    ):
        name = root + "/native-launch-spec.json"
        material = _json(manifest["launch_spec"])
        if len(material.encode()) > _LAUNCH_BYTES:
            raise NativeError("launch_spec_too_large", "not_executed", "Claude launch data exceeds 3 MiB")
        _check_json(manifest["launch_spec"], budget=_LAUNCH_BYTES)
        files[name] = material
        manifest.update(
            schema_version=2,
            launch_spec={"file": name, "sha256": hashlib.sha256(material.encode()).hexdigest()},
        )
    _check_json(manifest, budget=65536)
    files[root + "/native-manifest.json"] = _json(manifest)
    return NativeConfiguration(
        files,
        argv,
        child_environ,
        spec.config.sha256,
        report.limits,
    )


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise _invalid()
        value[key] = item
    return value


_LAUNCH_BYTES = 3 * 1024 * 1024
_PROMPT_BYTES = 1024 * 1024


def _strict_json(raw: bytes, *, post_event: bool = False, budget: int = _CONTROL_BYTES) -> JsonObject:
    if post_event:
        budget = _POST_EVENT_BYTES
    if not raw or len(raw) > budget:
        raise _invalid()
    value = json.loads(raw.decode("utf-8", "strict"), object_pairs_hook=_pairs)
    _check_json(value, budget=budget, post_event=post_event)
    if type(value) is not dict:
        raise _invalid()
    return value


def _construct(expected: Any, value: Any) -> Any:
    """Reconstruct only the existing public records, with exact recursive fields."""
    origin = get_origin(expected)
    args = get_args(expected)
    if is_dataclass(expected):
        members = fields(expected)
        if expected is HookBinding and isinstance(value, dict):
            value = {**{"observed_tool_inventory": False, "guarded_tool_names": None}, **value}
        record = _object(value, " ".join(member.name for member in members))
        hints = get_type_hints(expected)
        return cast(Any, expected)(
            **{member.name: _construct(hints[member.name], record[member.name]) for member in members}
        )
    if origin is Literal:
        if not any(type(value) is type(item) and value == item for item in args):
            raise _invalid()
        return value
    if origin in (Union, types.UnionType):
        for candidate in args:
            try:
                return _construct(candidate, value)
            except NativeError:
                continue
        raise _invalid()
    if origin is tuple:
        if type(value) is not list:
            raise _invalid()
        return tuple(_construct(args[0], item) for item in value)
    if origin is dict:
        if type(value) is not dict or any(type(key) is not str for key in value):
            raise _invalid()
        # These record fields are owned JSON objects; whole-tree validation precedes construction.
        return json.loads(_json(value))
    if expected is float and type(value) in (float, int):
        if not math.isfinite(value):
            raise _invalid()
        return float(value)
    if expected in (str, bool, int, type(None)) and type(value) is expected:
        return value
    raise _invalid()


async def _submit_prompt(root: Path, event: JsonObject) -> None:
    """The submit hook precedes the first offer, so there is no launch manifest yet."""
    if event.get("hook_event_name") != "UserPromptSubmit" or type(event.get("prompt")) is not str:
        raise _invalid()
    record = {key: _text(event[key]) for key in ("session_id", "prompt_id")}
    record["prompt"] = cast(str, event["prompt"])
    async with asyncio.timeout(3):
        reader, writer = await asyncio.open_unix_connection(str(root / "prompt.sock"))
        try:
            writer.write(_json(record).encode() + b"\n")
            await writer.drain()
            if await reader.readexactly(3) != b"ok\n":
                raise _invalid()
        finally:
            writer.close()
            await writer.wait_closed()


def claude_main(argv: Sequence[str] | None = None) -> int:
    """Interpret protected operator files and dispatch the actual native CLI/hooks."""

    command = "invalid"

    def diagnostic() -> int:
        message = _UNCONFIRMED if command in ("post", "failure", "batch") else _UNAVAILABLE
        sys.stderr.write(message + "\n")
        return 2

    def directories(path: Path, *, scratch: Path | None = None) -> None:
        for directory in (path, *path.parents):
            info = directory.lstat()
            if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o022:
                raise _invalid()
            if scratch is not None and (directory == scratch or directory.is_relative_to(scratch)):
                if info.st_uid != os.getuid():
                    raise _invalid()
                if directory == scratch and stat.S_IMODE(info.st_mode) != 0o700:
                    raise _invalid()

    def read_file(name: str, *, scratch: Path | None = None, limit: int = 65536) -> bytes:
        path = Path(_path(name))
        if scratch is not None and not path.is_relative_to(scratch):
            raise _invalid()
        directories(path.parent, scratch=scratch)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) not in (0o600, 0o400)
            ):
                raise _invalid()
            raw = stream.read(limit + 1)
            if len(raw) > limit:
                raise _invalid()
            return raw

    def file_ref(value: Any, scratch: Path) -> str:
        reference = _object(value, "file")
        path = _path(reference["file"])
        if not Path(path).is_relative_to(scratch):
            raise _invalid()
        return path

    def install(name: str, content: str, scratch: Path) -> None:
        path = Path(_path(name))
        if not path.is_relative_to(scratch):
            raise _invalid()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        directories(path.parent, scratch=scratch)
        if path.is_symlink():
            raise _invalid()
        temporary = path.parent / ("." + path.name + "." + uuid4().hex)
        try:
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(content.encode("utf-8", "strict"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

    try:
        args = list(sys.argv[1:] if argv is None else argv)
        if args in (["--help"], ["-h"]):
            sys.stdout.write(
                "Usage: native-claude --manifest /absolute/native-manifest.json configuration|launch|prompt|pre|post|failure|batch\n"
            )
            return 0
        if args and args[0] in ("post", "failure", "batch"):
            command = args[0]
        elif args and args[-1] in ("post", "failure", "batch"):
            command = args[-1]
        if args.count("--manifest") != 1:
            return diagnostic()
        index = args.index("--manifest")
        if index + 1 >= len(args):
            return diagnostic()
        manifest_path = _path(args[index + 1])
        del args[index : index + 2]
        if len(args) != 1 or args[0] not in (
            "configuration",
            "launch",
            "prompt",
            "pre",
            "post",
            "failure",
            "batch",
        ):
            return diagnostic()
        command = args[0]
        if command != "configuration":
            require_native_host()
        if command == "prompt":
            root = Path(manifest_path).parent
            directories(root, scratch=root)
            incoming = _strict_json(sys.stdin.buffer.read(_PROMPT_BYTES + 1), budget=_PROMPT_BYTES)
            asyncio.run(_submit_prompt(root, incoming))
            return 0
        manifest = _object(
            _strict_json(read_file(manifest_path)),
            "schema_version kind launch_spec broker_client_file readiness_file",
        )
        if (
            type(manifest["schema_version"]) is not int
            or manifest["schema_version"] not in (1, 2)
            or manifest["kind"] != "native-launch"
        ):
            raise _invalid()
        launch = manifest["launch_spec"]
        if manifest["schema_version"] == 2:
            ref = _object(launch, "file sha256")
            root = Path(manifest_path).parent
            if ref["file"] != str(root / "native-launch-spec.json"):
                raise _invalid()
            raw = read_file(ref["file"], scratch=root, limit=_LAUNCH_BYTES)
            if hashlib.sha256(raw).hexdigest() != _digest(ref["sha256"]):
                raise _invalid()
            launch = _strict_json(raw, budget=_LAUNCH_BYTES)
        spec = cast(LaunchSpec, _construct(LaunchSpec, launch))
        scratch = Path(_path(spec.scratch_root))
        directories(scratch, scratch=scratch)
        if not Path(manifest_path).is_relative_to(scratch):
            raise _invalid()
        config = claude_configuration(spec)
        client_file = file_ref(manifest["broker_client_file"], scratch)
        readiness_file = file_ref(manifest["readiness_file"], scratch)
        if client_file != str(scratch / "broker-native-client.json") or readiness_file != str(
            scratch / "native-readiness.json"
        ):
            raise _invalid()
        if command == "configuration":
            for name, content in config.files.items():
                install(name, content, scratch)
            return 0
        # Pure preparation may normalize structural hooks; production must already be bound
        # to this protected manifest and the exact generated settings in its held config.
        if spec.hook_command[1:] != (
            "-m",
            "nemo_relay_nomos.native_claude",
            "--manifest",
            manifest_path,
        ) or spec.config.content["native_settings"] != json.loads(
            config.files[str(scratch / "claude-config/settings.json")]
        ):
            raise _invalid()
        for name, content in config.files.items():
            if name == manifest_path and manifest["schema_version"] == 1:
                # Compare older prepared manifests in their original shape. Present values
                # (including narrowed scope) must still match their protected binding exactly.
                expected_manifest = json.loads(content)
                for key in ("observed_tool_inventory", "guarded_tool_names"):
                    if key not in manifest["launch_spec"]["binding"]:
                        del expected_manifest["launch_spec"]["binding"][key]
                content = _json(expected_manifest)
            limit = _LAUNCH_BYTES if name == str(scratch / "native-launch-spec.json") else 65536
            if read_file(name, scratch=scratch, limit=limit) != content.encode():
                raise _invalid()

        event = None
        if command in ("pre", "post", "failure", "batch"):
            post_event = command in ("post", "failure", "batch")
            budget = _POST_EVENT_BYTES if post_event else _CONTROL_BYTES
            event = _strict_json(sys.stdin.buffer.read(budget + 1), post_event=post_event)
            if (
                command == "batch"
                and spec.binding.guarded_tool_names is not None
                and not _selected_batch_calls(event, _actor(event, spec.binding))
            ):
                # Stock Claude has no tool matcher for PostToolBatch. A batch outside
                # this authenticated scope has no broker state and needs no RPC or readiness.
                sys.stdout.write("{}\n")
                return 0

        def current_readiness() -> dict[str, Any]:
            readiness = _object(
                _strict_json(read_file(readiness_file, scratch=scratch)),
                "schema_version kind activation_id epoch route_id config_sha256 registration_sha256 binding_evidence_sha256 gateway_canary_sha256 isolation_trace_sha256 checked_at expires_at ready",
            )
            now = time.time()
            if (
                type(readiness["schema_version"]) is not int
                or readiness["schema_version"] != 1
                or readiness["kind"] != "native-readiness"
                or readiness["ready"] is not True
                or readiness["activation_id"] != spec.activation.activation_id
                or readiness["epoch"] != spec.activation.epoch
                or readiness["config_sha256"] != spec.config.sha256
                or readiness["registration_sha256"] != spec.config.content["relay_registration_digest"]
                or readiness["isolation_trace_sha256"] != spec.isolation.trace_sha256
                or type(readiness["checked_at"]) not in (int, float)
                or type(readiness["expires_at"]) not in (int, float)
                or not readiness["checked_at"]
                <= now
                < readiness["expires_at"]
                <= readiness["checked_at"] + 60
            ):
                raise _invalid()
            _text(readiness["route_id"])
            for name in (
                "config_sha256",
                "registration_sha256",
                "binding_evidence_sha256",
                "gateway_canary_sha256",
                "isolation_trace_sha256",
            ):
                _digest(readiness[name])
            return readiness

        readiness = current_readiness()

        def verify_readiness() -> None:
            # A slow Council vote can span several supervisor heartbeats. Only the
            # times may advance; all identity and attestation fields stay pinned.
            fresh = current_readiness()
            if any(
                fresh[key] != value
                for key, value in readiness.items()
                if key not in ("checked_at", "expires_at")
            ):
                raise _invalid()

        client_record = _object(
            _strict_json(read_file(client_file, scratch=scratch)),
            "schema_version socket_path role credential",
        )
        if (
            type(client_record["schema_version"]) is not int
            or client_record["schema_version"] != 1
            or client_record["role"] != "native"
        ):
            raise _invalid()
        credential_path = file_ref(client_record["credential"], scratch)
        read_file(credential_path, scratch=scratch)
        credential_text = resolve({"file": credential_path}, field="native broker capability", environ={})
        if type(credential_text) is not str or not credential_text.strip():
            raise _invalid()
        credential = credential_text.encode("utf-8", "strict")
        endpoint = Path(_path(client_record["socket_path"]))
        if len(str(endpoint).encode()) > 100:
            raise _invalid()
        directories(endpoint.parent)
        endpoint_info = endpoint.lstat()
        if (
            not stat.S_ISSOCK(endpoint_info.st_mode)
            or endpoint_info.st_uid != os.getuid()
            or stat.S_IMODE(endpoint_info.st_mode) != 0o600
            or stat.S_IMODE(endpoint.parent.stat().st_mode) != 0o700
        ):
            raise _invalid()
        client = BrokerClient(str(endpoint), "native", credential, spec.activation, spec.binding.limits)
        if command in ("pre", "post", "failure", "batch"):
            assert event is not None
            expires_at = cast(float, readiness["expires_at"])
            if command == "pre":
                reply = asyncio.run(
                    asyncio.wait_for(
                        claude_pre(event, spec.binding, client, verify_readiness=verify_readiness),
                        timeout=cast(float, spec.config.content["hook_timeout_seconds"]),
                    )
                )
            elif command == "batch":
                reply = asyncio.run(
                    asyncio.wait_for(
                        claude_batch(event, spec.binding, client, expires_at),
                        timeout=max(0.0, expires_at - time.time()),
                    )
                )
            else:
                reply = asyncio.run(
                    asyncio.wait_for(
                        _observe(
                            event,
                            spec.binding,
                            client,
                            failure=command == "failure",
                            readiness_expires_at=expires_at,
                            artifact_policy=ArtifactPolicy.from_config(
                                spec.config.content.get("persisted_artifact")
                            ),
                        ),
                        timeout=max(0.0, expires_at - time.time()),
                    )
                )
            if command == "pre":
                verify_readiness()
            elif time.time() >= expires_at:
                return diagnostic()
            sys.stdout.write(reply.stdout)
            sys.stderr.write(reply.stderr)
            return reply.exit_code
        # Runtime digest is checked immediately before actual native launch.
        if str(UUID(spec.binding.session.native_session_id)) != spec.binding.session.native_session_id:
            raise _invalid()
        executable = Path(_path(spec.runtime.executable))
        with executable.open("rb") as stream:
            actual_digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if actual_digest != spec.runtime.executable_sha256:
            raise _invalid()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.settimeout(spec.binding.limits.rpc_seconds)
            probe.connect(str(endpoint))
            _, peer_uid, _ = struct.unpack("3i", probe.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if peer_uid != os.getuid():
                raise _invalid()
        for folder in ("tmp", "cache", "claude-config"):
            directory = scratch / folder
            directory.mkdir(mode=0o700, exist_ok=True)
            directories(directory, scratch=scratch)
        runtime_dir = Path(_path(spec.runtime_dir))
        runtime_dir.mkdir(mode=0o700, exist_ok=True)
        directories(runtime_dir, scratch=scratch)
        child_env = {
            name: value
            for name, value in os.environ.items()
            if name in ("PATH", "HOME", "LANG", "USER", "LOGNAME")
        }
        child_env.update(config.child_environ)
        cwd = spec.binding.tool_bindings[0].context.cwd
        if any(tool.context.cwd != cwd for tool in spec.binding.tool_bindings):
            raise _invalid()
        return subprocess.run(config.argv, env=child_env, cwd=cwd, check=False).returncode
    except Exception:
        return diagnostic()


if __name__ == "__main__":
    raise SystemExit(claude_main())
