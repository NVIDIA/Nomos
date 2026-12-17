# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Client and input shaping for OPA-backed intent filtering."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import ssl
import time
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any, Literal
from urllib.parse import urlparse

import anyio
import httpx

from nomos.config.settings import OPAConfig
from nomos.level_0.types import Intent
from nomos.level_0.types.opa_evaluation import OPAEvaluationSummary
from nomos.level_1.policy.paths import opa_path_references
from nomos.level_1.policy.shell import extract_shell_command_words
from nomos.opa.shell_analysis import analyze_shell_command
from nomos_runtime import (
    ClientTLSConfig,
    TLSConfigurationError,
    require_secure_url,
    strict_transport_profile,
)

logger = logging.getLogger(__name__)


class OPAEvaluationError(RuntimeError):
    """Raised when OPA cannot return a usable decision."""


@dataclass(frozen=True)
class OPAPolicyDecision:
    """Normalized OPA policy decision, distinct from authorization API status.

    Only an explicit ``decision="requires_human_approval"`` requests a human.
    Legacy boolean-only policies leave ``decision`` unset and cannot request one.
    """

    allow: bool
    reasons: list[str] = field(default_factory=list)
    guidance: list[str] = field(default_factory=list)
    decision_id: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    decision: Literal["allow", "deny", "requires_human_approval"] | None = None
    # Set by transport/service code, never inferred from policy-owned metadata.
    evaluation_state: Literal["evaluated", "undefined", "error", "local_validation_rejected"] = (
        "evaluated"
    )


def describe_opa_evaluation(
    decision: OPAPolicyDecision | None, *, policy_id: str
) -> OPAEvaluationSummary:
    """Project a completed OPA stage into diagnostics, never execution permission.

    Call only after evaluation returns: ``None`` then means disabled. Before the
    stage is reached, keep the request's summary unset instead of inventing one.
    Policy metadata cannot manufacture this service-owned evaluation state.
    """
    if decision is None:
        return OPAEvaluationSummary(state="disabled", policy_id=policy_id)
    state = decision.evaluation_state
    return OPAEvaluationSummary(
        state=state,
        policy_id=policy_id,
        effective_allow=decision.allow,
        decision=(decision.decision or ("allow" if decision.allow else "deny"))
        if state == "evaluated"
        else None,
        reason="; ".join(decision.reasons),
    )


class OPAHttpClient:
    """Bounded reusable async transport for OPA's REST Data API.

    Admission has its own finite queue and deadline. Network read/write/pool
    deadlines retain timeout_ms each and connect uses connect_timeout_ms when set.
    One exchange as a whole, through the last byte of the response, is allowed
    the connect deadline plus timeout_ms.
    Redirects fail closed: a policy POST is never silently replayed elsewhere.
    """

    def __init__(self, config: OPAConfig):
        self._url = config.url
        self._decision_path = config.decision_path
        self._timeout_seconds = config.timeout_ms / 1000
        self._tls = ClientTLSConfig.from_env("COUNCIL_OPA")
        require_secure_url(
            self._url,
            tls=self._tls,
            label="COUNCIL_OPA_URL",
            strict=strict_transport_profile(os.environ.get("NOMOS_DEPLOY_PROFILE")),
        )
        target = urlparse(self._url)
        if config.forward_tool_arguments and (
            target.scheme.lower() != "https" or not self._tls.verify_hostname
        ):
            raise TLSConfigurationError(
                "OPA forward_tool_arguments requires https:// with certificate "
                "and hostname verification"
            )
        if target.scheme.lower() != "https" and (target.username or target.password):
            # The HTTP client sends credentials found in the URL as Basic
            # authentication with every request.
            raise TLSConfigurationError(
                "COUNCIL_OPA_URL must not carry credentials over plaintext HTTP"
            )
        self._connect_seconds = (config.connect_timeout_ms or config.timeout_ms) / 1000
        self._keepalive_expiry_seconds = config.keepalive_expiry_seconds
        self._admission_seconds = config.admission_timeout_ms / 1000
        self._max_connections = config.max_connections
        self._capacity = config.max_connections + config.max_queued_requests
        self._slots = asyncio.Semaphore(config.max_connections)
        self._reservations = 0
        self._idle = asyncio.Event()
        self._idle.set()
        self._client: httpx.AsyncClient | None = None
        self._close_task: asyncio.Task[None] | None = None

    def _http_client(self) -> httpx.AsyncClient:
        if self._client is None:
            # Default transport has retries=0. Supplying no custom transport is
            # also necessary for httpx to honor environment proxy configuration.
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self._timeout_seconds, connect=self._connect_seconds),
                limits=httpx.Limits(
                    max_connections=self._max_connections,
                    max_keepalive_connections=self._max_connections,
                    keepalive_expiry=self._keepalive_expiry_seconds,
                ),
                # With COUNCIL_OPA_TLS_* set, verify against that CA and present
                # the client certificate. Otherwise preserve urllib's OS and
                # enterprise trust and SSL_CERT_FILE/DIR.
                verify=self._tls.ssl_context()
                if self._tls.enabled
                else ssl.create_default_context(),
                trust_env=True,
                follow_redirects=False,
            )
        return self._client

    async def evaluate(self, input_doc: Mapping[str, Any]) -> OPAPolicyDecision:
        """Evaluate once, preserving fail-closed errors and bounded ownership."""
        started = time.perf_counter()
        intent_id = _timing_intent_id(input_doc)
        outcome = "error"
        phase = "admission"
        error: BaseException | None = None
        reserved = acquired = False
        queue_ms = request_ms = 0.0
        try:
            if self._close_task is not None:
                raise OPAEvaluationError("OPA client is closed")
            if self._reservations >= self._capacity:
                raise OPAEvaluationError("OPA request admission queue is full")
            self._reservations += 1
            self._idle.clear()
            reserved = True
            try:
                async with asyncio.timeout(self._admission_seconds):
                    await self._slots.acquire()
            except TimeoutError as exc:
                raise OPAEvaluationError("OPA request admission timed out") from exc
            acquired = True
            queue_ms = (time.perf_counter() - started) * 1000
            phase = "http"
            request_started = time.perf_counter()
            try:
                # The network deadlines apply to each read, so a response that
                # arrives a little at a time meets every one of them.
                async with asyncio.timeout(self._connect_seconds + self._timeout_seconds):
                    payload = await self._post(input_doc)
            except TimeoutError as exc:
                phase = "deadline"
                raise OPAEvaluationError("OPA request exceeded its deadline") from exc
            finally:
                request_ms = (time.perf_counter() - request_started) * 1000
            phase = "decision"
            decision = parse_opa_decision(payload)
            outcome = "allow" if decision.allow else "deny"
            return decision
        except asyncio.CancelledError as exc:
            outcome = "cancelled"
            error = exc
            raise
        except Exception as exc:
            error = exc
            raise
        finally:
            if acquired:
                self._slots.release()
            if reserved:
                self._reservations -= 1
                if self._reservations == 0:
                    self._idle.set()
            if phase == "admission":
                queue_ms = (time.perf_counter() - started) * 1000
            details = {
                "event": "evaluate",
                "transport": "async_httpx",
                "intent_id": intent_id,
                "outcome": outcome,
                "total_ms": (time.perf_counter() - started) * 1000,
                "queue_ms": queue_ms,
                "request_ms": request_ms,
                **_timing_error_details(error, phase),
            }
            logger.info(
                "opa_evaluate_timing transport=async_httpx intent=%s outcome=%s "
                "total_ms=%.1f queue_ms=%.1f request_ms=%.1f "
                "error_class=%s cause_class=%s error_origin=%s network_phase=%s",
                intent_id,
                outcome,
                details["total_ms"],
                queue_ms,
                request_ms,
                details["error_class"],
                details["cause_class"],
                details["error_origin"],
                details["network_phase"],
                extra={"opa_timing": details},
            )

    async def _post(self, input_doc: Mapping[str, Any]) -> dict[str, Any]:
        request_body = json.dumps({"input": input_doc}, separators=(",", ":")).encode("utf-8")
        try:
            async with self._http_client().stream(
                "POST",
                f"{self._url}{self._decision_path}",
                content=request_body,
                headers={"Content-Type": "application/json", "Accept": "application/json"},
            ) as response:
                if response.status_code >= 300:
                    # The body is OPA's own error text. This message becomes a
                    # denial reason the requesting agent reads, so only the
                    # status goes in it, and the body is not read: an error
                    # whose body is cut short still reports its status.
                    raise OPAEvaluationError(f"OPA returned HTTP {response.status_code}")
                raw = await response.aread()
        except (httpx.RequestError, OSError) as exc:
            # OSError covers ssl.SSLError: a TLS alert that arrives after the
            # handshake, such as a refused client certificate under TLS 1.3,
            # comes off the stream unwrapped by httpx.
            raise OPAEvaluationError(f"OPA request failed: {type(exc).__name__}") from exc
        try:
            decoded = json.loads(raw.decode("utf-8") or "{}")
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise OPAEvaluationError("OPA returned invalid JSON") from exc
        if not isinstance(decoded, dict):
            raise OPAEvaluationError("OPA response must be a JSON object")
        return decoded

    async def aclose(self) -> None:
        """Reject new evaluations and drain admitted calls before closing sockets."""
        if self._close_task is None or (
            self._close_task.done()
            and (self._close_task.cancelled() or self._close_task.exception() is not None)
        ):
            self._close_task = asyncio.create_task(self._close())
        cancellation: asyncio.CancelledError | None = None
        while True:
            try:
                # Shielded once cancelled: an anyio scope would otherwise
                # raise at every await and spin this loop until the close ends.
                with anyio.CancelScope(shield=cancellation is not None):
                    await asyncio.shield(self._close_task)
                break
            except asyncio.CancelledError as exc:
                cancellation = exc
                if self._close_task.done():
                    # Consume errors, but cancellation remains the caller's outcome.
                    if not self._close_task.cancelled():
                        self._close_task.exception()
                    break
            except Exception:
                if cancellation is None:
                    raise
                # The close failed after the caller was cancelled. The failure
                # has been retrieved; cancellation remains the caller's outcome.
                break
        if cancellation is not None:
            # The caller's own cancellation, so the scope that issued it
            # still recognises it.
            raise cancellation

    async def _close(self) -> None:
        # aclose() retries this task when it was cancelled or failed, which
        # covers a close interrupted while still waiting for admitted calls.
        # A failure inside the client's own close is not retryable from here:
        # httpx marks the client closed first, and httpcore drops its
        # connection list before closing the connections, so a second attempt
        # has nothing left to release. That failure is reported once.
        await self._idle.wait()
        if self._client is not None:
            await self._client.aclose()


def _timing_intent_id(input_doc: Mapping[str, Any]) -> str:
    intent = input_doc.get("intent")
    value = intent.get("intent_id") if isinstance(intent, Mapping) else None
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value):
        return value
    return "-"


def _timing_error_details(error: BaseException | None, phase: str) -> dict[str, str]:
    """Report transport exception phases without exposing URLs or response text."""
    cause = error.__cause__ if error is not None else None
    origin = "none" if error is None else phase
    network_phase = "unknown"
    if isinstance(cause, httpx.ConnectTimeout | httpx.ConnectError):
        network_phase = "connect"
    elif isinstance(cause, httpx.ReadTimeout | httpx.ReadError):
        network_phase = "read"
    elif isinstance(cause, httpx.WriteTimeout | httpx.WriteError):
        network_phase = "write"
    elif isinstance(cause, httpx.PoolTimeout):
        network_phase = "pool"
    elif isinstance(cause, json.JSONDecodeError | UnicodeDecodeError):
        origin = "json_decode"
    return {
        "error_class": type(error).__name__ if error is not None else "none",
        "cause_class": type(cause).__name__ if cause is not None else "none",
        "error_origin": origin,
        "network_phase": network_phase,
    }


def parse_opa_decision(payload: Mapping[str, Any]) -> OPAPolicyDecision:
    """Normalize legacy booleans or explicitly versioned Nomos policy results.

    Unversioned objects use ``allow`` (or ``allowed`` when absent), preserving
    custom fields without interpreting them. ``nomos_result_version: 1`` opts
    into a required decision and strict consistency checks on optional booleans.
    """
    decision_id = _string_or_empty(payload.get("decision_id"))
    result = payload.get("result")

    if result is None:
        return OPAPolicyDecision(
            allow=False,
            reasons=["OPA decision was undefined"],
            guidance=["Check that the configured OPA decision path returns a result object."],
            decision_id=decision_id,
            metadata={"undefined": True},
            evaluation_state="undefined",
        )

    if isinstance(result, bool):
        return OPAPolicyDecision(
            allow=result,
            reasons=[] if result else ["OPA policy returned false"],
            decision_id=decision_id,
        )

    if not isinstance(result, Mapping):
        raise OPAEvaluationError("OPA result must be a boolean or object")

    # Unversioned custom policies retain the original boolean contract. Extra
    # fields may have application-specific meanings and are not discriminators.
    decision = None
    allow = result.get("allow", result.get("allowed"))
    if "nomos_result_version" not in result:
        if not isinstance(allow, bool):
            raise OPAEvaluationError("OPA result object must include boolean 'allow'")
    else:
        # Only an explicit opt-in gives Nomos ownership of the decision field.
        # Reject unknown versions rather than interpreting a newer schema as v1.
        version = result["nomos_result_version"]
        if type(version) is not int or version != 1:
            raise OPAEvaluationError("Unsupported OPA nomos_result_version")
        if "policy_decision" in result:
            raise OPAEvaluationError("OPA policy_decision is obsolete; use decision")
        decision = result.get("decision")
        if decision not in ("allow", "deny", "requires_human_approval"):
            raise OPAEvaluationError("OPA decision is invalid")
        for key in ("allow", "allowed"):
            if key in result:
                if not isinstance(result[key], bool):
                    raise OPAEvaluationError(f"OPA {key} must be boolean")
                if result[key] != (decision == "allow"):
                    raise OPAEvaluationError(f"OPA {key} contradicts decision")
        allow = decision == "allow"

    reasons = _string_list(result.get("reasons"))
    reason = result.get("reason")
    if isinstance(reason, str) and reason.strip():
        reasons.append(reason.strip())
    if not allow and not reasons:
        reasons.append(
            "OPA policy requires human approval"
            if decision == "requires_human_approval"
            else "OPA policy denied the intent"
        )

    guidance = _string_list(result.get("guidance"))
    metadata = result.get("metadata", {})
    if not isinstance(metadata, dict):
        metadata = {}

    return OPAPolicyDecision(
        allow=allow,
        reasons=reasons,
        guidance=guidance,
        decision_id=decision_id,
        metadata=metadata,
        decision=decision,
    )


def _workspace_root(value: Any) -> str | None:
    """Accept a literal absolute host path without probing or rewriting it.

    The Council service may run on a different machine or operating system.
    Accept POSIX and Windows roots, but do not expand variables, resolve symlinks
    or claim containment. Null means a configured argument is missing/invalid;
    a policy requiring workspace context must handle that explicitly.
    """
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or any(unicodedata.category(char) == "Cc" for char in value)
    ):
        return None
    if PurePosixPath(value).is_absolute() or PureWindowsPath(value).is_absolute():
        return value
    return None


def build_intent_filter_input(
    intent: Intent,
    *,
    request_type: str,
    authenticated: bool,
    opa_config: OPAConfig | None = None,
    agent_permissions: Iterable[str] = (),
    agent_councils: Iterable[str] = (),
    required_permissions: Iterable[str] = (),
    stages: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Build metadata input, expanding private review material only on operator opt-in.

    This projection does not change the held material used by Council or System
    One. Argument bindings and the local-bash profile require forwarding rather
    than silently losing inputs their policies need. If supplied, stages records
    the shell analysis duration in milliseconds for the Council timing record.
    """
    if opa_config is None:
        opa_config = OPAConfig()
    material = getattr(intent, "_tool_review_material", None)
    runtime_context = intent._trusted_runtime_context if opa_config.forward_tool_arguments else None
    working_directory = (
        runtime_context.runtime.working_directory
        if runtime_context is not None and runtime_context.runtime.working_directory is not None
        else intent.working_directory
    )
    tool_input: dict[str, Any] = {}
    if runtime_context is not None:
        tool_input["runtime_context"] = runtime_context.model_dump(mode="json")
    if opa_config.forward_tool_arguments and material is not None and intent.operation is not None:
        # Use the held, validated request, never a model description or digest lookup.
        # Keep this live input out of Intent serialization and the signed operation.
        tool_input["tool_arguments"] = json.loads(material.canonical_arguments())
        workspace_key = opa_config.workspace_arguments.get(material.tool_name)
        if workspace_key is not None:
            tool_input["workspace"] = _workspace_root(
                tool_input["tool_arguments"].get(workspace_key)
            )
        command_key = opa_config.shell_command_arguments.get(material.tool_name)
        if command_key is not None:
            start = time.perf_counter()
            tool_input["shell_analysis"] = analyze_shell_command(
                tool_input["tool_arguments"].get(command_key)
            )
            if stages is not None:
                stages["shell_analysis"] = (time.perf_counter() - start) * 1000
    is_shell = intent.command_type == "shell"
    legacy_refs, literal_refs, glob_refs = opa_path_references(
        intent.command,
        working_directory=working_directory,
        target_resource=intent.target_resource,
        is_shell=is_shell,
    )
    input_doc: dict[str, Any] = {
        "request": {
            "type": request_type,
            "authenticated": authenticated,
        },
        "council": {
            "id": intent.council_id,
            "opa_policy_id": opa_config.policy_id,
            # Only local-bash adds these fields; existing policies keep their
            # legacy council input shape, even when argument forwarding is on.
            **(
                {
                    # Compatibility metadata, not authentication: older producers
                    # must not silently omit bound-command checks during rollout.
                    "opa_tool_input_version": 1,
                    # Operator-owned prohibitions cannot come from tool arguments.
                    "opa_denied_shell_commands": sorted(set(opa_config.denied_shell_commands)),
                }
                if opa_config.policy_id == "local-bash"
                else {}
            ),
            "opa_relaxed_bare_command_words": sorted(set(opa_config.relaxed_bare_command_words)),
            "opa_relaxed_working_dir_prefixes": sorted(
                set(opa_config.relaxed_working_dir_prefixes)
            ),
        },
        "agent": {
            "id": intent.agent_id,
            "permissions": sorted(set(agent_permissions)),
            "councils": sorted(set(agent_councils)),
        },
        "required_permissions": sorted(set(required_permissions)),
        "intent": {
            **tool_input,
            "intent_id": intent.intent_id,
            "agent_id": intent.agent_id,
            "council_id": intent.council_id,
            "action_type": intent.action_type,
            "description": intent.description,
            "target_resource": intent.target_resource,
            "command": intent.command,
            "command_type": str(intent.command_type),
            "shell_command_words": extract_shell_command_words(intent.command)
            if is_shell and intent.command
            else [],
            # Preserve the original projection for policies that only read this field.
            "normalized_path_refs": legacy_refs,
            "normalized_literal_path_refs": literal_refs,
            "normalized_glob_refs": glob_refs,
            "working_directory": working_directory,
            "target_host": intent.target_host,
            "target_environment": str(intent.target_environment or ""),
            "target_cluster": intent.target_cluster,
            "target_namespace": intent.target_namespace,
            "target_container": intent.target_container,
            "context": intent.context,
            "operation": intent.operation.model_dump(mode="json")
            if intent.operation is not None
            else None,
            "justification": intent.justification,
            "blast_radius": intent.blast_radius,
            "evidence_count": len(intent.evidence),
            "has_rollback_plan": intent.rollback_plan is not None,
            "packaged_files": [
                {
                    "path": packaged_file.path,
                    "sha256": packaged_file.sha256,
                    "mode": packaged_file.mode,
                    "description": packaged_file.description,
                    "size_bytes": len(packaged_file.decoded_bytes()),
                }
                for packaged_file in intent.packaged_files
            ],
        },
    }

    context = intent.trusted_tool_context_for_review()
    if context is not None:
        trusted = context.to_public_dict()
        input_doc["council"]["tools"] = trusted["tools"]
        input_doc["intent"]["tool_definition"] = trusted["matched_tool"]
    return input_doc


def _string_list(value: Any) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    return [item.strip() for item in value if isinstance(item, str) and item.strip()]


def _string_or_empty(value: Any) -> str:
    return value if isinstance(value, str) else ""
