# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
NAT function registrations for the Nomos council.

These functions are exposed as MCP tools via `nat mcp serve`.
Each function wraps a council operation with Pydantic I/O schemas.
"""

import asyncio
import hashlib
import json
import logging
import os
import ssl
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, Literal, TypeVar, cast

import anyio
import httpx
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
    model_validator,
)

from nomos.auth.authenticator import AgentAuthenticator, AgentIdentity
from nomos.auth.permissions import PermissionScope, categorize_intent
from nomos.auth.signing_executor import (
    SigningCapacityError,
    WritSigningExecutor,
    drain_signing,
)
from nomos.auth.writ_factory import WritFactory, WritSigningExpiredError
from nomos.config.settings import (
    CouncilSettings,
    LLMBackendConfig,
    validate_council_deployment_preflight,
)
from nomos.crypto.key_manager import CouncilKeyManager
from nomos.crypto.signer_provider import (
    InMemorySigner,
    SignerProvider,
    VaultTransitSigner,
)
from nomos.level_0.crypto import ContentHasher, Signer
from nomos.level_0.types import (
    AgentRole,
    AttestationVector,
    CouncilMember,
    Intent,
    ToolCallRequest,
)
from nomos.level_0.types.intent import (
    INTENT_BLAST_RADIUS_MAX_LENGTH,
    INTENT_CONTEXT_MAX_LENGTH,
    INTENT_DESCRIPTION_MAX_LENGTH,
    INTENT_JUSTIFICATION_MAX_LENGTH,
    RollbackPlan,
    RollbackStrategy,
    TargetEnvironment,
)
from nomos.level_0.types.opa_evaluation import OPAEvaluationSummary
from nomos.level_0.types.packaged_file import PackagedFile
from nomos.level_0.types.runtime_context import ToolRuntimeContext
from nomos.level_0.types.writ import VoteSummary
from nomos.level_1.ledger import (
    FileLedgerStorage,
    LedgerAppendError,
    LedgerChain,
    LedgerEntry,
    LedgerEntryType,
)
from nomos.level_1.policy import DecisionType
from nomos.level_2.quorum import VoteType
from nomos.level_4.council import (
    CouncilConfig,
    IntentSubmissionPreflight,
    PreflightResult,
    SecurityCouncil,
)
from nomos.level_4.council.workflow import IntentWorkflow, WorkflowState
from nomos.llm.base import LLMBackend, LLMCallCandidate, LLMExecution
from nomos.llm.council_agent import (
    ChairmanAgent,
    ChairmanPreAuthDecision,
    CodeReviewAgent,
    CouncilMemberAgent,
    IntentEvaluation,
    ReviewFailure,
    _deterministic_threshold_floor,
    create_backend,
    format_code_review_analysis,
    format_code_review_result_json,
    format_debate_context,
)
from nomos.llm.limiter import EndpointLimiter, LimitedBackend, LimiterPool
from nomos.nat.dependency_errors import DEPENDENCY_TRANSPORT_ERRORS, DependencyUnavailableError
from nomos.nat.review_audit import build_intent_review_ledger_payload
from nomos.nat.telemetry_sink import RedisTelemetrySink
from nomos.nat.workflow_runtime import WorkflowRuntime, drain
from nomos.opa import (
    OPAEvaluationError,
    OPAHttpClient,
    OPAPolicyDecision,
    build_intent_filter_input,
)
from nomos.opa.client import describe_opa_evaluation
from nomos.store.base import DurableStore
from nomos.store.postgres_store import PostgresStore
from nomos.store.redis_store import RedisStore
from nomos.strict_json import DuplicateSafeJsonModel
from nomos.system_one import (
    FastPathResult,
    SystemOneChairmanAgent,
    SystemOneClient,
    evaluate_fast_path,
    evaluate_mutation_fast_path,
)
from nomos.system_one.screening import (
    ScreeningResult,
    evaluate_screening,
    human_approval_reason,
    selected_screening_rules,
)
from nomos_runtime import (
    ClientTLSConfig,
    require_secure_url,
    strict_transport_profile,
)
from trusted_executor_contract import ExecutionEvidence, ExecutionResult

logger = logging.getLogger(__name__)

API_VERSION_V1 = "v1"
API_VERSION_V2 = "v2"
SUPPORTED_API_VERSIONS = {API_VERSION_V1, API_VERSION_V2}

# Hard ceiling on debate rounds. ``max_debate_rounds`` can originate from
# request input, so it is clamped to this bound before being used as a loop
# limit to prevent an unbounded loop on hostile input (sonar S6680).
_MAX_DEBATE_ROUNDS = 25
_REVIEW_FAILED_MESSAGE = "Council review could not complete"

# The decision recorded for each state a collected review can end in. A review
# that expired reached no quorum, so it is recorded as "aborted", the value a
# review that ended without a decision already carries: it reports neither an
# approval nor a denial.
_REVIEW_DECISIONS = {
    WorkflowState.APPROVED: "approve",
    WorkflowState.DENIED: "deny",
    WorkflowState.EXPIRED: "aborted",
    WorkflowState.FAILED: "aborted",
}
_EXPIRED_REVIEW_REASON = "Review expired before decision"

_TaskResultT = TypeVar("_TaskResultT")


@dataclass(frozen=True)
class PendingMemberEvaluation:
    """A member inference result that has not mutated council state."""

    agent: CouncilMemberAgent
    evaluation: IntentEvaluation | None


@dataclass(frozen=True)
class MemberReviewRound:
    votes: list["MemberVote"]
    complete: bool = True


@dataclass(frozen=True)
class PendingReviewAudit:
    workflow: IntentWorkflow
    request_type: str
    payload: dict[str, Any] | None = None


_workflow_request: ContextVar[dict[str, Intent] | None] = ContextVar(
    "workflow_request", default=None
)


def _elapsed_ms(start: float) -> float:
    return (time.perf_counter() - start) * 1000


class _ReviewRecordedDifferentlyError(LedgerAppendError):
    """The ledger holds an intact review record for the intent, and it is another one."""


def _is_duplicate_review_violation(exc: BaseException) -> bool:
    """Recognize only the review idempotency constraint, including wrapped errors."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if (
            getattr(cur, "sqlstate", None) == "23505"
            and getattr(getattr(cur, "diag", None), "constraint_name", None)
            == "ledger_entries_review_idem_idx"
        ):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def _log_latency(tool: str, stage: str, start: float, *, intent_id: str = "") -> float:
    duration_ms = _elapsed_ms(start)
    logger.info(
        "council_latency tool=%s stage=%s intent=%s ms=%.1f",
        tool,
        stage,
        intent_id or "-",
        duration_ms,
    )
    return duration_ms


def _stage(
    stages: dict[str, float], tool: str, name: str, start: float, *, intent_id: str = ""
) -> float:
    duration_ms = _log_latency(tool, name, start, intent_id=intent_id)
    stages[name] = duration_ms
    return duration_ms


def _truncate_block(value: str, max_chars: int) -> str:
    if len(value) <= max_chars:
        return value
    return value[:max_chars] + f"\n... truncated {len(value) - max_chars} chars ..."


class CouncilTelemetryPublisher:
    """Independent bounded best-effort HTTP and Redis telemetry lanes."""

    def __init__(self, settings: CouncilSettings):
        cfg = settings.telemetry
        self._enabled = bool(cfg.enabled and cfg.url and cfg.token)
        self._url = cfg.url
        self._token = cfg.token
        self._timeout_seconds = cfg.timeout_ms / 1000
        self._tls = ClientTLSConfig.from_env("COUNCIL_TELEMETRY")
        if self._enabled:
            require_secure_url(
                self._url,
                tls=self._tls,
                label="COUNCIL_TELEMETRY_URL",
                strict=strict_transport_profile(os.environ.get("NOMOS_DEPLOY_PROFILE")),
            )
        self._tasks: set[asyncio.Task[None]] = set()
        self._lane_tasks: dict[str, set[asyncio.Task[None]]] = {"http": set(), "redis": set()}
        self._capacity = {"http": cfg.http_capacity, "redis": cfg.redis_capacity}
        self._slots = {
            "http": asyncio.Semaphore(cfg.http_concurrency),
            "redis": asyncio.Semaphore(cfg.redis_concurrency),
        }
        self._http_concurrency = cfg.http_concurrency
        self._dropped = 0
        self._dropped_by_sink = {"http": 0, "redis": 0}
        self._closed = False
        self._close_task: asyncio.Task[None] | None = None
        self._http_client: httpx.AsyncClient | None = None
        self._http_close_task: asyncio.Task[None] | None = None
        self._http_closed = False
        prefix = settings.redis.key_prefix
        self._redis_sink = RedisTelemetrySink(
            stream=f"{prefix}{cfg.redis_stream}",
            maxlen=cfg.redis_maxlen,
            enabled=bool(cfg.redis_enabled),
        )

    def attach_redis(self, client: Any) -> None:
        """Borrow the service Redis client; the publisher never closes it."""
        self._redis_sink.attach(client)

    @property
    def dropped_by_sink(self) -> dict[str, int]:
        """Admission drops; shutdown cancellations are reported separately."""
        return dict(self._dropped_by_sink)

    def publish_later(self, payload: dict[str, Any]) -> None:
        if self._closed:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            logger.debug("telemetry publish skipped: no running event loop")
            return
        for name, enabled in (("redis", self._redis_sink.active), ("http", self._enabled)):
            if not enabled:
                continue
            tasks = self._lane_tasks[name]
            if len(tasks) >= self._capacity[name]:
                self._dropped += 1
                self._dropped_by_sink[name] += 1
                count = self._dropped_by_sink[name]
                if count == 1 or count % 1000 == 0:
                    logger.warning("telemetry %s lane dropped %d record(s)", name, count)
                continue
            task = loop.create_task(self._deliver(name, payload))
            self._tasks.add(task)
            tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            task.add_done_callback(tasks.discard)

    async def _deliver(self, name: str, payload: dict[str, Any]) -> None:
        try:
            async with self._slots[name]:
                if name == "redis":
                    await self._redis_sink.publish(payload)
                else:
                    await self._post(payload)
        except Exception as exc:
            logger.debug("telemetry %s delivery failed: %s", name, type(exc).__name__)

    async def _post(self, payload: dict[str, Any]) -> None:
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(
                # COUNCIL_TELEMETRY_TLS_*: that CA and client certificate when
                # set, the default trust store otherwise.
                verify=self._tls.ssl_context()
                if self._tls.enabled
                else ssl.create_default_context(),
                trust_env=True,
                follow_redirects=False,
                timeout=httpx.Timeout(self._timeout_seconds),
                limits=httpx.Limits(
                    max_connections=self._http_concurrency,
                    max_keepalive_connections=self._http_concurrency,
                ),
            )
        response = await self._http_client.post(
            self._url,
            content=json.dumps(payload, separators=(",", ":")).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Council-Internal-Token": self._token},
        )
        # Telemetry redirects fail closed: a credential-bearing POST is never
        # replayed against a redirected endpoint.
        if response.status_code >= 300:
            raise RuntimeError(f"Telemetry returned HTTP {response.status_code}")

    async def aclose(self, timeout_s: float = 5.0) -> None:
        """Stop admission; bound best-effort draining without touching shared Redis."""
        if self._close_task is None or (
            self._close_task.done()
            and (
                self._close_task.cancelled()
                or self._close_task.exception() is not None
                or (self._http_client is not None and not self._http_closed)
            )
        ):
            self._closed = True
            self._close_task = asyncio.create_task(self._close(timeout_s))
        await drain_signing(self._close_task)

    async def _close(self, timeout_s: float) -> None:
        tasks = tuple(self._tasks)
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=timeout_s)
            if pending:
                logger.warning("telemetry shutdown dropped %d pending record(s)", len(pending))
                for task in pending:
                    task.cancel()
                _, surviving = await asyncio.wait(pending, timeout=min(timeout_s, 0.1))
                if surviving:
                    logger.warning(
                        "telemetry shutdown left %d cancellation-resistant task(s)", len(surviving)
                    )
        self._redis_sink.attach(None)
        if self._http_client is not None and not self._http_closed:

            async def close_http() -> None:
                await cast(httpx.AsyncClient, self._http_client).aclose()
                self._http_closed = True

            if self._http_close_task is None or (
                self._http_close_task.done()
                and (
                    self._http_close_task.cancelled()
                    or self._http_close_task.exception() is not None
                )
            ):
                self._http_close_task = asyncio.create_task(close_http())
            closing = self._http_close_task
            _, pending = await asyncio.wait({closing}, timeout=min(timeout_s, 0.1))
            if pending:
                # Close is still owned by its task, even if a custom transport
                # resists cancellation. Do not indefinitely hold service teardown.
                logger.warning("telemetry HTTP transport close exceeded shutdown budget")
                closing.add_done_callback(self._consume_close_error)
                raise RuntimeError("Telemetry HTTP transport close is still pending")
            self._consume_close_error(closing)
            # Record delivery is best-effort; leaking an owned transport is a
            # lifecycle failure. Propagate it so service/registry retain retry.
            closing.result()

    @staticmethod
    def _consume_close_error(task: asyncio.Task[None]) -> None:
        if not task.cancelled() and task.exception() is not None:
            logger.warning("telemetry HTTP transport close failed")


# ── Pydantic I/O schemas for NAT functions ──────────────────────────────


class ProposeIntentInput(BaseModel):
    """Input schema for proposing an intent to the council."""

    api_version: str = Field(default=API_VERSION_V1, description="Council API version")
    auth_token: str = Field(
        default="", description="Agent authentication token (required when Redis is configured)"
    )
    agent_id: str = Field(..., description="ID of the requesting agent")
    council_id: str = Field(
        default="",
        description=(
            "Council to petition. Optional on v1 compatibility tools; required on v2 tools."
        ),
    )
    description: str = Field(
        ...,
        min_length=10,
        max_length=INTENT_DESCRIPTION_MAX_LENGTH,
        description="What you want to do",
    )
    target_resource: str = Field(..., description="The resource to act upon")
    command: str = Field(default="", description="Exact command to execute")
    command_type: str = Field(
        default="shell", description="Type of command: shell, api, sql, python, kubectl, script"
    )
    working_directory: str = Field(default="", description="Directory where command runs")
    target_host: str = Field(default="", description="Target host machine")
    target_environment: str = Field(
        default="", description="Environment: development, staging, production, dr"
    )
    target_cluster: str = Field(default="", description="Kubernetes cluster name")
    target_namespace: str = Field(default="", description="Kubernetes namespace")
    justification: str = Field(
        default="",
        max_length=INTENT_JUSTIFICATION_MAX_LENGTH,
        description="Why this action is needed",
    )
    blast_radius: str = Field(
        default="",
        max_length=INTENT_BLAST_RADIUS_MAX_LENGTH,
        description="Scope of potential impact",
    )
    context: str = Field(
        default="",
        max_length=INTENT_CONTEXT_MAX_LENGTH,
        description="What the agent was doing before this request",
    )
    evidence: list[str] = Field(
        default_factory=list,
        max_length=20,
        description="Supporting evidence (log snippets, command outputs, observed state) "
        "rendered in a dedicated Evidence section of the council review prompt",
    )
    certified_evidence: list[ExecutionResult] = Field(
        default_factory=list,
        max_length=20,
        description=(
            "Executor ExecutionResult objects with signed evidence. The council verifies each "
            "signature against a trusted executor registered in Redis before rendering it."
        ),
    )
    packaged_files: list[PackagedFile] = Field(
        default_factory=list,
        max_length=5,
        description="Files to review and package into an execution writ",
    )


class MemberVote(BaseModel):
    """A single council member's vote on an intent."""

    execution: LLMExecution | None = Field(default=None, exclude=True)
    timing: dict[str, float] = Field(default_factory=dict, exclude=True)
    member_id: str = ""
    display_name: str = ""
    decision: str = ""
    reasoning: str = ""
    risk_concerns: list[str] = Field(default_factory=list)
    conditions: list[str] = Field(default_factory=list)
    guidance: str = Field(default="", description="How the request could be improved if denied")
    changed_vote: bool = Field(
        default=False, description="Whether this member changed position during debate"
    )


class ChairmanInfo(BaseModel):
    """Chairman's threshold decision included in output."""

    threshold: str = Field(default="unanimous", description="'quorum' or 'unanimous'")
    reasoning: str = Field(default="", description="Why this threshold was chosen")
    risk_level: str = Field(default="medium", description="'low', 'medium', 'high', or 'critical'")


class DebateRound(BaseModel):
    """Snapshot of member votes for one round of council debate."""

    round_number: int = Field(description="0 = initial vote, 1+ = debate round number")
    votes: list[MemberVote] = Field(
        default_factory=list, description="Each member's vote in this round"
    )


class _LoadSheddingOutput(BaseModel):
    """Keep the Python default while publishing only an affirmative retry hint."""

    retryable: bool = Field(
        default=False,
        description=(
            "True when temporary load shedding or a dependency outage allows retrying "
            "the unchanged request. "
            "Otherwise omitted from serialized responses; absence is not authorization."
        ),
    )
    error_code: str | None = Field(default=None, description="Machine-readable failure category")

    @model_serializer(mode="wrap")
    def serialize_retry_hint(self, handler: SerializerFunctionWrapHandler):
        # No return annotation: preserve the model's field-level JSON schema
        # instead of replacing it with an unstructured dict serialization schema.
        data: dict[str, Any] = handler(self)
        if not self.retryable:
            data.pop("retryable", None)
        if self.error_code is None:
            data.pop("error_code", None)
        return data


class ProposeIntentOutput(_LoadSheddingOutput):
    """Output schema for propose_intent."""

    opa_evaluation: OPAEvaluationSummary | None = Field(
        default=None, description="OPA-stage diagnostics; null when no evaluation was recorded"
    )
    api_version: str = API_VERSION_V1
    council_id: str = ""
    success: bool
    intent_id: str = ""
    state: str = ""
    requires_approval: bool = False
    error: str = ""
    council_members: list[MemberVote] = Field(
        default_factory=list, description="Final member votes (after all debate rounds)"
    )
    chairman: ChairmanInfo | None = Field(default=None, description="Chairman's threshold decision")
    code_review: MemberVote | None = Field(
        default=None, description="Advisory review of packaged file contents"
    )
    debate_rounds: int = Field(default=0, description="Number of debate rounds that occurred")
    debate_history: list[DebateRound] = Field(
        default_factory=list,
        description="Per-round vote snapshots: index 0 = initial votes, 1+ = debate rounds",
    )


class IntentStatusInput(BaseModel):
    """Input schema for checking intent status."""

    api_version: str = Field(default=API_VERSION_V1, description="Council API version")
    council_id: str = Field(default="", description="Council that owns the intent")
    intent_id: str = Field(..., description="ID of the intent to check")


class IntentStatusOutput(BaseModel):
    """Output schema for check_intent_status."""

    found: bool
    intent_id: str = ""
    state: str = ""
    decision: str = ""
    error: str = ""


class PendingApprovalsOutput(BaseModel):
    """Output schema for get_pending_approvals."""

    council_id: str = ""
    count: int = 0
    intents: list[dict[str, str]] = Field(default_factory=list)
    has_more: bool = False
    error: str = ""


class PendingApprovalsInput(BaseModel):
    """Input schema for get_pending_approvals."""

    api_version: str = Field(default=API_VERSION_V1, description="Council API version")
    council_id: str = Field(default="", description="Council whose pending queue to inspect")


class LedgerPageInput(BaseModel):
    """Input schema for council_ledger_page."""

    api_version: str = Field(default=API_VERSION_V1, description="Council API version")
    council_id: str = Field(default="", description="Council whose ledger to read")
    cursor: int | None = Field(
        default=None,
        description="Highest sequence to include (None = chain head); page descends from here",
    )
    limit: int = Field(default=50, ge=1, le=200, description="Maximum entries per page")


class LedgerPageOutput(BaseModel):
    """Output schema for council_ledger_page."""

    council_id: str = ""
    chain_id: str = ""
    head_sequence: int = -1
    entries: list[dict[str, Any]] = Field(
        default_factory=list,
        description="LedgerEntry.to_dict() records, newest first",
    )
    next_cursor: int | None = Field(
        default=None, description="Cursor for the next (older) page; None when exhausted"
    )
    error: str = ""


class LedgerEntryInput(BaseModel):
    """Input schema for council_ledger_get."""

    api_version: str = Field(default=API_VERSION_V1, description="Council API version")
    council_id: str = Field(default="", description="Council whose ledger to read")
    sequence: int = Field(..., ge=0, description="Entry sequence number")


class LedgerEntryOutput(BaseModel):
    """Output schema for council_ledger_get."""

    council_id: str = ""
    chain_id: str = ""
    found: bool = False
    entry: dict[str, Any] | None = None
    error: str = ""


class PublicKeyInput(BaseModel):
    """Input schema for get_council_public_key."""

    api_version: str = Field(default=API_VERSION_V1, description="Council API version")
    council_id: str = Field(default="", description="Council whose public key to retrieve")


class PublicKeyOutput(BaseModel):
    """Output schema for get_council_public_key."""

    council_id: str = ""
    public_key_hex: str = Field(default="", description="Raw 32-byte public key as hex")
    fingerprint: str = Field(default="", description="SHA-256 fingerprint of the public key")
    key_id: str = Field(default="", description="Key identifier")
    error: str = ""


class AuthorizeInput(DuplicateSafeJsonModel):
    """Input for council_authorize: authenticate → evaluate → mint writ."""

    model_config: ClassVar[ConfigDict] = {
        "json_schema_extra": {
            "oneOf": [
                {
                    "required": ["command", "working_directory"],
                    "properties": {
                        "command": {"minLength": 1},
                        "working_directory": {"minLength": 1},
                        "tool_call": {"type": "null"},
                    },
                },
                {
                    "required": ["tool_call"],
                    "properties": {
                        "tool_call": {"type": "object"},
                        "api_version": {"const": "v2"},
                        "command": {"const": ""},
                        "working_directory": {"const": ""},
                        "env": {"maxProperties": 0},
                        "packaged_files": {"maxItems": 0},
                        "target_host": {"const": ""},
                        "target_environment": {"type": "null"},
                        "target_cluster": {"const": ""},
                        "target_namespace": {"const": ""},
                        "target_container": {"const": ""},
                        "rollback_plan": {"type": "null"},
                    },
                },
            ]
        }
    }

    # Empty, not v1: NAT's MCP wrapper passes every omitted field's default
    # explicitly, so a v1 default would be indistinguishable from a caller's v1.
    api_version: str = Field(
        default="",
        description="Council API version. Omitted: v2 with tool_call, otherwise v1.",
    )
    auth_token: str = Field(default="", description="Agent authentication token")
    agent_id: str = Field(..., description="ID of the requesting agent")
    council_id: str = Field(
        default="",
        description=(
            "Council to petition. Optional on v1 compatibility tools; required on v2 tools."
        ),
    )
    policy_only: bool = Field(
        default=False,
        strict=True,
        description=(
            "Inspect authenticated policy without voting-member review or a writ. "
            "Enabled screening rechecks only hard-denial questions. "
            "A policy_allowed result is not execution authorization."
        ),
    )
    command: str = Field(default="", description="Exact shell command to authorize")
    working_directory: str = Field(
        default="", description="Directory where a shell command will run"
    )
    tool_call: ToolCallRequest | None = Field(
        default=None,
        description="Structured application tool call to authorize",
    )
    env: dict[str, str] = Field(
        default_factory=dict, description="Environment variables for execution"
    )
    description: str = Field(default="", description="What the agent wants to do")
    target_resource: str = Field(default="", description="The resource to act upon")
    target_host: str = Field(
        default="", max_length=255, description="Requester-declared shell host"
    )
    target_environment: TargetEnvironment | None = Field(
        default=None, description="Requester-declared shell environment tier"
    )
    target_cluster: str = Field(
        default="", max_length=255, description="Requester-declared shell cluster"
    )
    target_namespace: str = Field(
        default="", max_length=255, description="Requester-declared shell namespace"
    )
    target_container: str = Field(
        default="", max_length=255, description="Requester-declared shell container"
    )
    rollback_plan: RollbackPlan | None = Field(
        default=None, description="Requester-declared shell rollback plan (up to 8192 JSON bytes)"
    )
    justification: str = Field(default="", description="Why this action is needed")
    blast_radius: str = Field(default="", description="Scope of potential impact")
    context: str = Field(default="", description="What the agent was doing before this request")
    evidence: list[str] = Field(
        default_factory=list,
        max_length=20,
        description="Supporting evidence (log snippets, command outputs, observed state) "
        "rendered in a dedicated Evidence section of the council review prompt",
    )
    certified_evidence: list[ExecutionResult] = Field(
        default_factory=list,
        max_length=20,
        description=(
            "Executor ExecutionResult objects with signed evidence. The council verifies each "
            "signature against a trusted executor registered in Redis before rendering it."
        ),
    )
    packaged_files: list[PackagedFile] = Field(
        default_factory=list,
        max_length=5,
        description="Files to review and package into the execution writ",
    )

    @field_validator("rollback_plan")
    @classmethod
    def validate_rollback_plan(cls, plan: RollbackPlan | None) -> RollbackPlan | None:
        if plan is None:
            return None
        # RollbackPlan's step validator does not run when steps are omitted.
        if plan.strategy == RollbackStrategy.AUTOMATIC and not plan.steps:
            raise ValueError("Automatic rollback requires at least one step")
        if len(plan.model_dump_json().encode("utf-8")) > 8192:
            raise ValueError("rollback_plan must serialize to at most 8192 bytes")
        return plan

    @model_validator(mode="before")
    @classmethod
    def infer_structured_api_version(cls, value: object) -> object:
        """Select v2 when the request carries the structured discriminator, else v1."""

        if isinstance(value, dict) and not value.get("api_version"):
            value = dict(value)
            structured = value.get("tool_call") is not None
            value["api_version"] = API_VERSION_V2 if structured else API_VERSION_V1
        return value

    @model_validator(mode="after")
    def validate_operation_shape(self) -> "AuthorizeInput":
        """Require exactly one of the shell and structured operation shapes."""

        if self.tool_call is None:
            if not self.command or not self.working_directory:
                raise ValueError("shell authorization requires command and working_directory")
            return self
        if self.api_version != API_VERSION_V2:
            raise ValueError("structured tool-call authorization uses api_version v2")
        if (
            self.command
            or self.working_directory
            or self.env
            or self.packaged_files
            or self.target_host
            or self.target_environment is not None
            or self.target_cluster
            or self.target_namespace
            or self.target_container
            or self.rollback_plan is not None
        ):
            raise ValueError(
                "structured tool-call authorization cannot include shell execution "
                "or packaged-file fields, including deployment context"
            )
        return self


_DENIAL_RETRY_GUIDANCE = (
    "Safer revisions within the user's authorized goal require fresh authorization. "
    "Do not invent permissions or justification, or repeat unchanged policy-denied requests. "
    "If no compliant alternative exists, stop and ask for clarification."
)


class PolicyFeedback(BaseModel):
    """Service-owned explanation for a policy outcome, never execution authority.

    OPA names its configured policy; decision-model screening names the matched
    questions. Consumers must not infer either source by parsing reason text.
    """

    source: Literal["opa", "decision_model"]
    reason: str
    policy_id: str | None = None
    question_ids: list[str] = Field(default_factory=list)


class AuthorizeOutput(_LoadSheddingOutput):
    """Output for council_authorize."""

    opa_evaluation: OPAEvaluationSummary | None = Field(
        default=None, description="OPA-stage diagnostics; null when no evaluation was recorded"
    )
    api_version: str = API_VERSION_V1
    council_id: str = ""
    status: Literal["approved", "denied", "requires_human_approval", "policy_allowed", "error"] = (
        Field(
            default="denied",
            description=(
                "'approved', 'denied', 'requires_human_approval', 'error', "
                "or inspection-only 'policy_allowed'"
            ),
        )
    )
    writ: str | None = Field(
        default=None, description="Base64-encoded writ blob (only if approved)"
    )
    writ_id: str = Field(default="", description="Writ ID for status checking")
    decision_id: str = Field(default="", description="Intent/decision ID")
    policy: PolicyFeedback | None = Field(
        default=None, description="Informational attribution for a policy outcome"
    )
    guidance: list[str] = Field(
        default_factory=list,
        description="Council or policy guidance when authorization does not approve",
    )
    error: str = Field(
        default="", description="Reason for a denial, human-approval requirement, or error"
    )
    council_members: list[MemberVote] = Field(default_factory=list, description="Member votes")
    chairman: ChairmanInfo | None = Field(default=None, description="Chairman decision")
    code_review: MemberVote | None = Field(
        default=None, description="Advisory review of packaged file contents"
    )
    missing_permissions: list[str] = Field(
        default_factory=list, description="Permissions the agent lacks"
    )
    debate_rounds: int = Field(default=0, description="Number of debate rounds that occurred")
    debate_history: list[DebateRound] = Field(
        default_factory=list,
        description="Per-round vote snapshots: index 0 = initial votes, 1+ = debate rounds",
    )

    @model_validator(mode="after")
    def clarify_denial_retry_semantics(self) -> "AuthorizeOutput":
        # Existing agents render guidance, not necessarily the output schema.
        # Put the protocol note first so bounded renderers retain it, without
        # replacing member/OPA advice or changing the authorization decision.
        opa_blocked_without_verdict = (
            self.opa_evaluation is not None
            and self.opa_evaluation.state in {"error", "undefined"}
            and self.opa_evaluation.effective_allow is False
        )
        if self.status == "denied" and not opa_blocked_without_verdict:
            self.guidance = [
                _DENIAL_RETRY_GUIDANCE,
                *[item for item in self.guidance if item != _DENIAL_RETRY_GUIDANCE],
            ]
        return self


class WritStatusInput(BaseModel):
    """Input for check_writ_status."""

    api_version: str = Field(default=API_VERSION_V1, description="Council API version")
    council_id: str = Field(default="", description="Council that issued the writ")
    writ_id: str = Field(..., description="Writ ID to check")
    auth_token: str = Field(default="", description="Agent authentication token")


class WritStatusOutput(BaseModel):
    """Output for check_writ_status."""

    writ_id: str = ""
    status: str = Field(default="unknown", description="'valid', 'expired', 'used', 'not_found'")
    expires_at: float = 0.0
    issued_at: float = 0.0
    command: str = ""
    error: str = ""


class CouncilListInput(BaseModel):
    """Input for listing dynamic council profiles."""

    management_token: str = Field(
        default="", description="Optional management token for deployments that require read auth"
    )


class CouncilShowInput(BaseModel):
    """Input for describing one dynamic council profile."""

    council_id: str = Field(..., min_length=1, description="Council profile to describe")
    management_token: str = Field(
        default="", description="Optional management token for deployments that require read auth"
    )


class CouncilCreateInput(BaseModel):
    """Input for creating a dynamic council from a server-side template."""

    council_id: str = Field(..., min_length=1, description="New council profile id")
    management_token: str = Field(..., min_length=1, description="Council management token")
    template: str = Field(
        default="strict-production",
        description="Server-side profile template to copy",
    )
    description: str = Field(default="", description="Operator-facing description")
    use_case: str = Field(default="", description="Intended use case for this council")
    enabled: bool = Field(
        default=False,
        description="Whether the new council is immediately usable",
    )
    force: bool = Field(default=False, description="Replace an existing generated profile")


class CouncilPutProfileInput(BaseModel):
    """Input for replacing a dynamic council profile with a profile mapping."""

    council_id: str = Field(..., min_length=1, description="Council profile id to create/update")
    management_token: str = Field(..., min_length=1, description="Council management token")
    profile: dict[str, Any] = Field(..., description="Full council profile mapping")
    enabled: bool | None = Field(default=None, description="Optional enabled override")


class CouncilSetEnabledInput(BaseModel):
    """Input for enabling or disabling a dynamic council profile."""

    council_id: str = Field(..., min_length=1, description="Council profile id to toggle")
    management_token: str = Field(..., min_length=1, description="Council management token")
    enabled: bool = Field(..., description="Desired enabled state")


class CouncilCatalogValidateInput(BaseModel):
    """Input for validating the dynamic council catalog."""

    management_token: str = Field(
        default="", description="Optional management token for deployments that require read auth"
    )


class CouncilManagementOutput(BaseModel):
    """Generic output for first-class dynamic council management tools."""

    success: bool
    error: str = ""
    default_council_id: str = ""
    council_id: str = ""
    council: dict[str, Any] | None = None
    councils: list[dict[str, Any]] = Field(default_factory=list)


RequestEvidenceInputT = TypeVar(
    "RequestEvidenceInputT",
    ProposeIntentInput,
    AuthorizeInput,
)


# ── Council Service (holds state, used by NAT functions) ────────────────


def build_denial_guidance(votes: list[MemberVote]) -> list[str]:
    """Assemble the guidance returned with a denial.

    Lives here, and is called by `authorize`, so that a test can exercise the
    real thing. It was previously inline, and the regression test kept its own
    copy of the same logic -- so a change here would not have failed that test.

    A denial with no guidance and no error tells the caller nothing: they are
    refused and given nothing to act on. That happens when every denying member
    failed to evaluate rather than objecting -- a member that times out produces
    no guidance, so the list is empty. Say so explicitly, and name it as an
    infrastructure failure rather than a judgement about the request, because
    the remedy is completely different.
    """
    parts = [v.guidance for v in votes if v.guidance]
    if parts:
        return parts

    denials = [v for v in votes if v.decision == "deny"]
    unevaluated = [
        v for v in denials if any("evaluation failure" in c.lower() for c in v.risk_concerns)
    ]
    if not unevaluated:
        return parts

    names = ", ".join(v.member_id for v in unevaluated if v.member_id) or "a council member"
    detail = "; ".join(v.reasoning for v in unevaluated if v.reasoning)

    # Only claim the denial is purely infrastructural when EVERY denying member
    # failed to evaluate. A member can deny on the merits and still leave
    # `guidance` empty, and in that mixed case telling the caller it was "not
    # because of anything in the request" sends them to check model availability
    # when the request is in fact the problem.
    if len(unevaluated) == len(denials):
        return [
            f"Denied because {names} could not be evaluated, not because of "
            "anything in the request. The council fails closed when a member is "
            "unreachable. Retry; if it persists, check the configured model's "
            f"availability and request_timeout_seconds. Member detail: {detail}"
        ]

    substantive = [v for v in denials if v not in unevaluated]
    others = ", ".join(v.member_id for v in substantive if v.member_id) or "another member"
    reasons = "; ".join(v.reasoning for v in substantive if v.reasoning)
    return [
        f"Denied for two different reasons. {names} could not be evaluated "
        f"(infrastructure, not your request): {detail}. Separately, {others} "
        f"denied on the merits{': ' + reasons if reasons else ''}. Address the "
        "substantive objection; retrying alone will not clear this."
    ]


class CouncilService:
    """
    Manages the SecurityCouncil instance and LLM-backed council members.

    This is the runtime that NAT functions call into. It:
    1. Holds the SecurityCouncil and council member agents
    2. Orchestrates LLM-based intent evaluation
    3. Translates between Pydantic I/O and council operations
    """

    def __init__(self, settings: CouncilSettings, limiter_pool: LimiterPool | None = None):
        if settings.llm_fallbacks:
            validate_council_deployment_preflight(settings)
        self._settings = settings
        self._limiter_pool = limiter_pool if limiter_pool is not None else LimiterPool()
        self._limiters: list[EndpointLimiter] = []
        # EWMA of measured end-to-end intent durations (seconds), updated from
        # the telemetry 'total' stage. None until the first intent completes;
        # used by _overload_rejection to project a NEW intent's response time.
        self._intent_latency_ewma_s: float | None = None
        self._loop_lag_task: asyncio.Task[None] | None = None
        self._close_task: asyncio.Task[None] | None = None
        self._writ_signing = WritSigningExecutor(
            workers=settings.signing.writ_workers, capacity=settings.signing.writ_capacity
        )
        # One thread, so appends from this process queue here instead of
        # contending with each other for the chain row lock or a pool connection.
        self._ledger_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ledger")
        self._limiter_routes: list[tuple[EndpointLimiter, ...]] = []
        self._agents: list[CouncilMemberAgent] = []
        self._chairman: ChairmanAgent | None = None
        self._code_reviewer: CodeReviewAgent | None = None
        self._key_manager: CouncilKeyManager | None = None
        self._signer_provider: SignerProvider | None = None
        self._ledger_pool: Any | None = None
        self._workflow_store: Any | None = None
        self._redis_store: RedisStore | None = None
        self._durable_store: DurableStore | None = None
        self._authenticator: AgentAuthenticator | None = None
        self._opa_client: OPAHttpClient | None = (
            OPAHttpClient(settings.opa) if settings.opa.enabled else None
        )
        # System one attestation filter runs after OPA, before council deliberation.
        # Construction loads the question catalog from disk; a bad path or missing
        # key may disable informational attestation; selected screening policy
        # must instead fail startup rather than silently removing enforcement.
        self._system_one_client: SystemOneClient | None = None
        if settings.system_one.enabled:
            try:
                self._system_one_client = SystemOneClient(settings.system_one)
            except Exception as exc:
                if settings.system_one.screening.enabled:
                    # A configured policy must never disappear on a bad catalog.
                    raise ValueError("Could not initialize decision-model screening") from exc
                logger.warning("system one filter disabled: could not initialize (%s)", exc)
        self._telemetry = CouncilTelemetryPublisher(settings)
        self._redis_configured: bool = bool(settings.redis.host)
        self._init_signer()

        signer = self._active_signer()
        ledger = self._build_ledger(signer)
        # _build_ledger sets self._ledger_pool as a side effect in postgres mode;
        # reuse that pool for the replica-shared workflow status cache.
        self._workflow_store = self._build_workflow_store()

        self._council = SecurityCouncil(
            config=CouncilConfig(
                council_id=settings.council_id,
                require_justification=settings.require_justification,
                default_token_ttl_seconds=settings.default_token_ttl_seconds,
                max_pending_intents=settings.max_pending_intents,
                # Tier-1b: the deployed council writes one consolidated audit record
                # per review instead of ~7 intermediate ledger entries.
                consolidated_review_audit=True,
                loop_owned_workflows=True,
                max_retained_workflows=settings.max_retained_workflows,
                workflow_retention_seconds=settings.workflow_retention_seconds,
                workflow_cleanup_batch=settings.workflow_cleanup_batch,
            ),
            ledger=ledger,
            signer=signer,
            workflow_store=None,
        )
        self._workflow_runtime = WorkflowRuntime(
            self._workflow_store,
            capacity=settings.max_pending_intents + settings.max_retained_workflows,
        )
        self._council._snapshot_sink = self._workflow_runtime.enqueue
        self._council._snapshot_is_durable = self._workflow_runtime.is_durable
        self._council._snapshot_pending = self._workflow_runtime.pending
        self._council._snapshot_forget = self._workflow_runtime.forget
        self._workflow_janitor: asyncio.Task | None = None
        # Reviews left awaiting approval and aborted audits that still owe a record.
        self._undecided_reviews: dict[str, PendingReviewAudit] = {}
        self._init_agents()
        self._init_code_reviewer()

    def _build_ledger(self, signer: SignerProvider | None) -> LedgerChain | None:
        """Build persistent ledger storage when configured."""
        chain_id = f"ledger-{self._settings.council_id}"
        if self._settings.storage.mode == "postgres":
            return LedgerChain(
                storage=self._build_postgres_ledger_storage(chain_id),
                signer=signer,
                chain_id=chain_id,
            )
        if not self._settings.ledger_path:
            return None
        return LedgerChain(
            storage=FileLedgerStorage(Path(self._settings.ledger_path)),
            signer=signer,
            chain_id=chain_id,
        )

    async def aclose(self) -> None:
        """Close this service after registry request leases have drained."""
        if self._close_task is None or (
            self._close_task.done()
            and (self._close_task.cancelled() or self._close_task.exception() is not None)
        ):
            self._close_task = asyncio.create_task(self._close_resources())
        _, cancelled = await self._shield_and_drain(self._close_task)
        if cancelled:
            raise asyncio.CancelledError

    async def _close_resources(self) -> None:
        errors: list[Exception] = []

        async def attempt(name: str, close: Any) -> bool:
            try:
                await close()
                return True
            except BaseException as exc:
                if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                    raise
                logger.error("Council resource close failed: %s (%s)", name, type(exc).__name__)
                failure = RuntimeError(f"Council resource close failed: {name}")
                failure.__cause__ = exc
                errors.append(failure)
                return False

        if self._loop_lag_task is not None:
            self._loop_lag_task.cancel()
            await asyncio.gather(self._loop_lag_task, return_exceptions=True)
        close_workflows = getattr(self, "aclose_workflows", None)
        workflows_drained = (
            await attempt("workflows", close_workflows) if close_workflows is not None else True
        )
        await attempt("writ signing", self._writ_signing.aclose)
        await attempt("telemetry", self._telemetry.aclose)
        if self._opa_client is not None:
            await attempt("OPA", self._opa_client.aclose)
        if self._system_one_client is not None:
            await attempt("system one", self._system_one_client.aclose)

        # Join the independent audit executor even after another close failed.
        # Workflow reads/writes share the synchronous pool: keep that pool open
        # if their drain failed, and allow a later aclose() to retry cleanup.
        async def close_ledger_executor() -> None:
            await asyncio.to_thread(self._ledger_executor.shutdown, wait=True)

        ledger_drained = await attempt("ledger executor", close_ledger_executor)
        if self._ledger_pool is not None and workflows_drained and ledger_drained:

            async def close_pool() -> None:
                await asyncio.to_thread(cast(Any, self._ledger_pool).close)

            await attempt("ledger pool", close_pool)
        elif self._ledger_pool is not None:
            logger.error("Council ledger pool retained because worker drain failed")

        closed: set[int] = set()
        for store in (self._durable_store, self._redis_store):
            if store is not None and id(store) not in closed:
                closed.add(id(store))
                await attempt("store", store.close)
        # The registry's limiter pool and potentially shared signers are not ours.
        if errors:
            raise ExceptionGroup("Council resource cleanup failed", errors)

    def _build_postgres_ledger_storage(self, chain_id: str):
        """Create the distributed ledger backend (and apply schema migrations).

        Runs synchronously in the constructor: a council must not come up
        with a half-initialized ledger, and construction happens once per
        council behind the registry lock.
        """
        from psycopg_pool import ConnectionPool

        from nomos.level_1.ledger.postgres_storage import (
            LedgerRetryPolicy,
            PostgresLedgerStorage,
        )

        storage_cfg = self._settings.storage
        if storage_cfg.run_migrations_on_startup:
            from nomos.store.migrate import run_migrations

            run_migrations(storage_cfg.dsn)
        pool = ConnectionPool(
            storage_cfg.dsn,
            min_size=storage_cfg.ledger_pool_min_size,
            max_size=storage_cfg.ledger_pool_max_size,
            timeout=storage_cfg.connect_timeout_s,
            open=True,
        )
        self._ledger_pool = pool
        return PostgresLedgerStorage(
            pool,
            chain_id,
            council_id=self._settings.council_id,
            lock_timeout_ms=storage_cfg.lock_timeout_ms,
            statement_timeout_ms=storage_cfg.statement_timeout_ms,
            retry=LedgerRetryPolicy(max_attempts=max(1, storage_cfg.append_max_retries)),
        )

    def _build_workflow_store(self):
        """Build the replica-shared workflow status cache, if any.

        Returns ``None`` outside postgres mode (file/redis dev mode keeps the
        council's in-memory-only behavior). Reuses the synchronous ledger pool
        built by ``_build_postgres_ledger_storage``.
        """
        if self._settings.storage.mode != "postgres" or self._ledger_pool is None:
            return None

        from nomos.store.workflow_store import PostgresWorkflowStore

        storage_cfg = self._settings.storage
        return PostgresWorkflowStore(
            self._ledger_pool,
            council_id=self._settings.council_id,
            lock_timeout_ms=storage_cfg.lock_timeout_ms,
            statement_timeout_ms=storage_cfg.statement_timeout_ms,
        )

    def _create_limited_backend(self, backend_cfg: LLMBackendConfig) -> LLMBackend:
        """Create a backend behind the shared endpoint limiter and track it."""
        backend = create_backend(backend_cfg, limiter_pool=self._limiter_pool)
        if isinstance(backend, LimitedBackend) and backend.limiter not in self._limiters:
            self._limiters.append(backend.limiter)
        return backend

    def _create_backend_candidates(self, backend_id: str) -> tuple[LLMCallCandidate, ...]:
        """Resolve direct approvals using the registry's shared endpoint pool."""
        candidates = []
        limiters = []
        for name in (backend_id, *self._settings.llm_fallbacks.get(backend_id, ())):
            config = self._settings.llm_backends[name]
            backend = self._create_limited_backend(config)
            candidates.append(
                LLMCallCandidate(
                    backend_id=name,
                    provider=config.provider.value,
                    model=config.model,
                    request_timeout_seconds=config.request_timeout_seconds,
                    backend=backend,
                )
            )
            if isinstance(backend, LimitedBackend):
                limiters.append(backend.limiter)
        if limiters:
            self._limiter_routes.append(tuple(limiters))
        return tuple(candidates)

    def _agent_retry_kwargs(self) -> dict[str, Any]:
        return {
            "max_retries": self._settings.llm_max_retries,
            "retry_budget_seconds": self._settings.llm_retry_budget_seconds,
            "max_retry_after_seconds": self._settings.llm_max_retry_after_seconds,
        }

    def _init_agents(self) -> None:
        """Initialize LLM-backed council member agents from config."""
        for member_cfg in self._settings.members:
            backend_cfg = self._settings.llm_backends.get(member_cfg.backend)
            if backend_cfg is None:
                logger.warning(
                    "Skipping member %s: backend %s not found",
                    member_cfg.id,
                    member_cfg.backend,
                )
                continue

            candidates = self._create_backend_candidates(member_cfg.backend)
            backend = candidates[0].backend
            agent = CouncilMemberAgent(
                member_config=member_cfg,
                call_candidates=(
                    candidates if member_cfg.backend in self._settings.llm_fallbacks else None
                ),
                backend=backend,
                temperature=backend_cfg.temperature,
                max_tokens=backend_cfg.max_tokens,
                **self._agent_retry_kwargs(),
            )
            self._agents.append(agent)

            council_member = CouncilMember(
                member_id=member_cfg.id,
                public_key_hex="",
                display_name=member_cfg.display_name or member_cfg.id,
                weight=member_cfg.weight,
            )
            self._council.register_council_member(council_member)

        # Initialize chairman if configured
        chairman_cfg = self._settings.chairman
        if chairman_cfg.enabled and chairman_cfg.provider == "system_one":
            self._chairman = SystemOneChairmanAgent(
                chairman_cfg.system_one,
                model_version=self._settings.system_one.model_version,
                allow_quorum=chairman_cfg.allow_quorum,
            )
            logger.info("Chairman initialized (provider=%s)", self._chairman.provider_name)
        elif chairman_cfg.enabled and chairman_cfg.backend:
            backend_cfg = self._settings.llm_backends.get(chairman_cfg.backend)
            if backend_cfg:
                candidates = self._create_backend_candidates(chairman_cfg.backend)
                backend = candidates[0].backend
                self._chairman = ChairmanAgent(
                    backend=backend,
                    call_candidates=(
                        candidates if chairman_cfg.backend in self._settings.llm_fallbacks else None
                    ),
                    system_prompt=chairman_cfg.system_prompt_override,
                    allow_quorum=chairman_cfg.allow_quorum,
                    temperature=backend_cfg.temperature,
                    max_tokens=backend_cfg.max_tokens,
                    **self._agent_retry_kwargs(),
                )
                logger.info("Chairman initialized (backend=%s)", chairman_cfg.backend)
            else:
                logger.warning(
                    "Chairman backend %s not found — chairman disabled", chairman_cfg.backend
                )

        logger.info("Initialized %d council member agents", len(self._agents))

    def _init_code_reviewer(self) -> None:
        """Initialize the packaged-file code reviewer if configured."""
        cfg = self._settings.code_review
        if not cfg.enabled:
            return
        if not cfg.backend:
            logger.warning("Code review enabled without a backend — skipping")
            return
        backend_cfg = self._settings.llm_backends.get(cfg.backend)
        if backend_cfg is None:
            logger.warning("Code review backend %s not found — skipping", cfg.backend)
            return
        candidates = self._create_backend_candidates(cfg.backend)
        self._code_reviewer = CodeReviewAgent(
            backend=candidates[0].backend,
            call_candidates=(candidates if cfg.backend in self._settings.llm_fallbacks else None),
            display_name=cfg.display_name,
            system_prompt=cfg.system_prompt_override,
            max_file_bytes=cfg.max_file_bytes,
            temperature=backend_cfg.temperature,
            max_tokens=max(backend_cfg.max_tokens, 2048),
            **self._agent_retry_kwargs(),
        )
        logger.info("Code reviewer initialized (backend=%s)", cfg.backend)

    def _init_signer(self) -> None:
        """Initialize the council signer (local key files or Vault transit)."""
        signing = self._settings.signing
        if signing.provider == "vault":
            # Private key bytes never reach this process; signing happens in
            # Vault transit. No key manager, no key files, no public export.
            self._signer_provider = VaultTransitSigner(signing, signing.council_key_id)
            return

        # Local provider: preserve the historical on-disk key behavior.
        key_path = self._settings.council_key_path
        if key_path:
            try:
                self._key_manager = CouncilKeyManager(key_path)
                self._key_manager.load_or_generate()
                public_export_path = os.environ.get("COUNCIL_PUBLIC_KEY_EXPORT_PATH", "")
                if public_export_path:
                    self._key_manager.export_public_key(public_export_path)
            except Exception as e:
                logger.warning("Failed to initialize council key manager: %s", e)
                self._key_manager = None

    def _active_signer(self) -> SignerProvider | None:
        """Return the signer for the current configuration.

        Vault mode uses the provider built at init. Local mode derives a
        signer from the key manager on each call — tests inject
        `_key_manager` directly, and deriving fresh keeps signing consistent
        with whatever key pair is currently installed.
        """
        if self._signer_provider is not None:
            return self._signer_provider
        if self._key_manager is not None:
            return InMemorySigner(self._key_manager.key_pair)
        return None

    def _durable(self) -> DurableStore | None:
        """Durable store with redis-mode fallback.

        In redis mode (and in tests that inject `_redis_store` directly) the
        Redis store IS the durable store.
        """
        return self._durable_store if self._durable_store is not None else self._redis_store

    async def init_stores(self) -> None:
        """Initialize stores and the authenticator (call after __init__).

        Redis is connected in every mode — nonces and rate counters live
        there and keep their fail-closed contract. In postgres mode the
        durable store (accounts/writs/intents/executors) is PostgreSQL;
        in redis mode the same RedisStore fills both roles.
        """
        redis_cfg = self._settings.redis
        try:
            self._redis_store = RedisStore(redis_cfg)
            await self._redis_store.connect()
            if await self._redis_store.health_check():
                logger.info("Redis connected at %s:%d", redis_cfg.host, redis_cfg.port)
                # Stats sink shares the council's redis client (fail-soft).
                self._telemetry.attach_redis(self._redis_store.client)
            else:
                logger.warning("Redis health check failed — authentication disabled")
                await self._redis_store.close()
                self._redis_store = None
        except BaseException as e:
            if self._redis_store is not None:
                await self._redis_store.close()
                self._redis_store = None
            self._authenticator = None
            if not isinstance(e, Exception):
                raise
            logger.warning("Redis not available — authentication disabled: %s", type(e).__name__)

        storage_cfg = self._settings.storage
        if storage_cfg.mode == "postgres":
            store = PostgresStore(
                storage_cfg.dsn,
                pool_min_size=storage_cfg.pool_min_size,
                pool_max_size=storage_cfg.pool_max_size,
                connect_timeout_s=storage_cfg.connect_timeout_s,
                account_integrity_key=redis_cfg.account_integrity_key,
            )
            if not await store.connect_with_retry():
                # Fail closed: a postgres-mode council without its durable
                # store must not silently fall back to Redis.
                raise RuntimeError(
                    "storage.mode=postgres but PostgreSQL is unreachable; refusing to start"
                )
            self._durable_store = store
        else:
            self._durable_store = self._redis_store

        if self._redis_store is not None and self._durable_store is not None:
            self._authenticator = AgentAuthenticator(self._durable_store, self._redis_store)
            logger.info(
                "authentication enabled (durable=%s)",
                type(self._durable_store).__name__,
            )
        if self._durable_store is not None:
            # Expire rows left by replicas that stopped, without waiting for
            # this replica's first propose/authorize.
            self.start_workflow_maintenance()

    async def init_redis(self) -> None:
        """Deprecated alias for init_stores()."""
        await self.init_stores()

    @property
    def auth_required(self) -> bool:
        """True when the deployment is configured to fail closed on auth issues."""
        return self._settings.require_auth

    @property
    def auth_available(self) -> bool:
        """True when the authenticator is connected and can validate tokens."""
        return self._authenticator is not None

    @property
    def council_id(self) -> str:
        """Configured council id for this service instance."""
        return self._settings.council_id

    async def _authenticate(self, auth_token: str) -> AgentIdentity | None:
        """Authenticate an agent token. Returns None if auth is disabled or fails."""
        if self._authenticator is None:
            return None
        if not auth_token:
            return None
        identity = await self._authenticator.authenticate(auth_token)
        if identity is None:
            logger.warning(
                "Authentication failed for token %s...",
                auth_token[:8] if len(auth_token) > 8 else "***",
            )
        return identity

    async def _resolve_request_agent(
        self,
        requested_agent_id: str,
        auth_token: str,
    ) -> tuple[AgentIdentity | None, str | None]:
        """Resolve the effective agent identity for an incoming request.

        Both an available authenticator and a valid token are mandatory when
        the deployment is using the default fail-closed authentication posture.
        A valid token always wins over the caller-supplied agent_id so
        authenticated callers cannot spoof another identity by passing a
        different string in the payload.
        """
        if self.auth_required and not self.auth_available:
            return None, "Authentication service unavailable (fail-closed: require_auth is enabled)"

        identity = await self._authenticate(auth_token)
        if self.auth_required and identity is None:
            return None, "Authentication failed or missing token (require_auth is enabled)"

        if (
            identity is not None
            and self.auth_required
            and self._settings.require_council_membership
            and not AgentAuthenticator.can_petition_council(identity, self.council_id)
        ):
            return (
                None,
                f"Agent {identity.agent_id!r} is not a member of council {self.council_id!r}",
            )

        return identity, None

    async def _resolve_pre_intent_agent(
        self, requested_agent_id: str, auth_token: str
    ) -> tuple[AgentIdentity | None, str | None]:
        """Turn store transport failures during authentication into a typed error.

        Only valid before an intent exists: nothing has been recorded or signed.
        Invalid identity, integrity and cancellation outcomes are not transport
        failures and keep their existing behaviour.
        """
        try:
            return await self._resolve_request_agent(requested_agent_id, auth_token)
        except DEPENDENCY_TRANSPORT_ERRORS as exc:
            # Driver messages can carry DSNs or hosts; log the class only.
            logger.warning(
                "authentication store unavailable before intent creation: %s",
                type(exc).__name__,
            )
            raise DependencyUnavailableError("Authentication") from exc

    def _trusted_runtime_context(
        self, request: AuthorizeInput, identity: AgentIdentity | None
    ) -> tuple[ToolRuntimeContext | None, str | None]:
        """Admit host facts only from an account permitted to attest runtime context.

        The operator grants the permission in the authenticated account store;
        request names, source labels and business arguments cannot grant it.
        Snapshot accepted facts before asynchronous review. This permission
        vouches for reported runtime facts, not human approval or execution.
        """
        material = request.tool_call
        context = material.runtime_context if material is not None else None
        if context is None:
            return None, None
        assert material is not None
        if (
            identity is None
            or PermissionScope.RUNTIME_CONTEXT_ATTEST.value not in identity.permissions
        ):
            return None, "Authenticated runtime_context:attest permission required"
        try:
            # Frozen models can still contain mutable lists. Revalidate a fresh
            # JSON-shaped snapshot rather than trusting an already-built model.
            admitted = ToolRuntimeContext.model_validate(context.model_dump(mode="json"))
        except (ValueError, TypeError, RecursionError):
            return None, "Runtime context is malformed or exceeds the review limits"
        return admitted, None

    def _validate_request_metadata(self, api_version: str, council_id: str) -> str | None:
        """Validate API/council routing metadata for this service."""
        if api_version not in SUPPORTED_API_VERSIONS:
            return (
                f"Unsupported api_version {api_version!r}. Supported versions: "
                f"{sorted(SUPPORTED_API_VERSIONS)}"
            )
        if council_id and council_id != self.council_id:
            return (
                f"Request council_id {council_id!r} does not match selected council "
                f"{self.council_id!r}"
            )
        return None

    async def _evaluate_opa_filter(
        self,
        intent: Intent,
        *,
        request_type: str,
        authenticated: bool,
        agent_permissions: set[str],
        agent_councils: set[str],
        required_permissions: set[str],
    ) -> OPAPolicyDecision | None:
        """Evaluate OPA and retain service-derived shell completeness for routing.

        An evaluated allow can cover only a parsed prefix. Keep completeness
        from our own input projection, independently of OPA response fields or
        agent metadata, so it cannot accidentally qualify for a Writ fast path.
        """
        intent._opa_shell_analysis_complete = None
        if self._opa_client is None:
            return None

        input_doc = build_intent_filter_input(
            intent,
            request_type=request_type,
            authenticated=authenticated,
            opa_config=self._settings.opa,
            agent_permissions=agent_permissions,
            agent_councils=agent_councils,
            required_permissions=required_permissions,
        )
        analysis = input_doc["intent"].get("shell_analysis")
        if isinstance(analysis, dict):
            intent._opa_shell_analysis_complete = analysis.get("fully_parsed") is True
        try:
            return await self._opa_client.evaluate(input_doc)
        except OPAEvaluationError:
            if self._settings.opa.fail_closed:
                return OPAPolicyDecision(
                    allow=False,
                    reasons=["OPA evaluation failed"],
                    guidance=[
                        "Retry after OPA is healthy, or disable OPA fail-closed only through "
                        "deployment configuration if that is intentional.",
                    ],
                    metadata={"fail_closed": True, "evaluation_error": True},
                    evaluation_state="error",
                )
            logger.warning("OPA evaluation failed; allowing due to fail_open config")
            return OPAPolicyDecision(
                allow=True,
                reasons=["OPA unavailable; fail-open allowed by deployment config"],
                metadata={"fail_closed": False, "evaluation_error": True},
                evaluation_state="error",
            )

    @staticmethod
    def _opa_denial_error(decision: OPAPolicyDecision) -> str:
        if decision.evaluation_state == "error":
            return "OPA evaluation failed; blocked by fail-closed configuration."
        if decision.evaluation_state == "undefined":
            return "OPA returned no policy decision; authorization remains blocked."
        reasons = "; ".join(decision.reasons) if decision.reasons else "policy denied the intent"
        return f"Denied by OPA policy: {reasons}"

    @staticmethod
    def _opa_denial_guidance(decision: OPAPolicyDecision) -> list[str]:
        return decision.guidance or decision.reasons

    async def _prepare_request_evidence(
        self,
        input_data: RequestEvidenceInputT,
        *,
        agent_id: str | None = None,
        council_id: str | None = None,
    ) -> tuple[RequestEvidenceInputT, list[dict[str, Any]], list[str], str]:
        """Validate certified evidence and render it for review.

        Returns ``(input_data, certified_summaries, certified_rendered, error)``.
        Raw agent ``evidence`` is left untouched on ``input_data``; verified
        executor-certified evidence is rendered into ``certified_rendered`` — a
        separate channel — so the council never has to infer provenance from
        string content.
        """
        if input_data.evidence and not self._settings.allow_uncertified_evidence:
            return (
                input_data,
                [],
                [],
                "Uncertified evidence is disabled for this council; submit certified_evidence.",
            )

        certified_summaries: list[dict[str, Any]] = []
        certified_rendered: list[str] = []
        evidence_agent_id = agent_id or input_data.agent_id
        evidence_council_id = council_id or input_data.council_id or self.council_id
        for result in input_data.certified_evidence:
            error = await self._validate_certified_evidence_result(
                result,
                agent_id=evidence_agent_id,
                council_id=evidence_council_id,
            )
            if error:
                return input_data, certified_summaries, certified_rendered, error
            evidence = result.evidence
            if evidence is None:
                return (
                    input_data,
                    certified_summaries,
                    certified_rendered,
                    "Certified evidence is missing signature",
                )
            certified_rendered.append(self._render_certified_evidence(result, evidence))
            certified_summaries.append(
                {
                    "executor_id": evidence.payload.executor_id,
                    "executor_key_fingerprint": evidence.key_fingerprint,
                    "writ_id": evidence.payload.writ_id,
                    "command": evidence.payload.command.command,
                    "success": result.success,
                    "exit_code": result.exit_code,
                    "stdout_sha256": evidence.payload.result.stdout_sha256,
                    "stderr_sha256": evidence.payload.result.stderr_sha256,
                }
            )

        return (input_data, certified_summaries, certified_rendered, "")

    async def _validate_certified_evidence_result(
        self,
        result: ExecutionResult,
        *,
        agent_id: str,
        council_id: str,
    ) -> str:
        """Return an error string if executor-certified evidence is not trusted."""
        evidence = result.evidence
        if evidence is None:
            return "Certified evidence item is missing executor evidence"
        if evidence.algorithm.lower() != "ed25519":
            return f"Unsupported evidence signature algorithm: {evidence.algorithm}"
        if not evidence.public_key_hex:
            return "Certified evidence is missing executor public key"
        try:
            public_key_bytes = bytes.fromhex(evidence.public_key_hex)
        except ValueError:
            return "Certified evidence executor public key is not valid hex"
        if len(public_key_bytes) != 32:
            return "Certified evidence executor public key must be 32 bytes"
        expected_fingerprint = hashlib.sha256(public_key_bytes).hexdigest()
        if evidence.key_fingerprint != expected_fingerprint:
            return "Certified evidence key fingerprint does not match public key"
        if evidence.payload.executor_key_fingerprint != evidence.key_fingerprint:
            return "Certified evidence payload key fingerprint mismatch"
        if evidence.payload.council_id != council_id:
            return "Certified evidence council_id does not match request council_id"
        if evidence.payload.target_agent_id != agent_id:
            return "Certified evidence target_agent_id does not match request agent_id"
        if not evidence.verify():
            return "Certified evidence signature verification failed"
        durable = self._durable()
        if durable is None:
            return "Cannot verify certified evidence because Redis is unavailable"
        trusted = await durable.get_trusted_executor(evidence.key_fingerprint)
        if not trusted:
            return f"Certified evidence executor is not registered: {evidence.key_fingerprint}"
        if trusted.get("enabled") != "1":
            return f"Certified evidence executor is disabled: {evidence.key_fingerprint}"
        if trusted.get("public_key_hex", "").lower() != evidence.public_key_hex.lower():
            return "Certified evidence public key does not match registered executor key"
        return self._validate_evidence_payload_matches_result(result, evidence)

    @staticmethod
    def _validate_evidence_payload_matches_result(
        result: ExecutionResult,
        evidence: ExecutionEvidence,
    ) -> str:
        payload = evidence.payload
        if result.executor_id and payload.executor_id and result.executor_id != payload.executor_id:
            return "Certified evidence executor_id does not match result executor_id"
        if result.writ_id and payload.writ_id and result.writ_id != payload.writ_id:
            return "Certified evidence writ_id does not match result writ_id"
        stdout_hash = hashlib.sha256(result.stdout.encode("utf-8", errors="replace")).hexdigest()
        stderr_hash = hashlib.sha256(result.stderr.encode("utf-8", errors="replace")).hexdigest()
        if stdout_hash != payload.result.stdout_sha256:
            return "Certified evidence stdout hash does not match result stdout"
        if stderr_hash != payload.result.stderr_sha256:
            return "Certified evidence stderr hash does not match result stderr"
        if result.success != payload.result.success:
            return "Certified evidence success flag does not match result"
        if result.exit_code != payload.result.exit_code:
            return "Certified evidence exit_code does not match result"
        if result.error != payload.result.error:
            return "Certified evidence error does not match result"
        if result.verification_stage != payload.result.verification_stage:
            return "Certified evidence verification_stage does not match result"
        return ""

    @staticmethod
    def _render_certified_evidence(
        result: ExecutionResult,
        evidence: ExecutionEvidence,
    ) -> str:
        """Render verified executor evidence for the LLM council prompt."""
        payload = evidence.payload
        stdout = _truncate_block(result.stdout, 4000)
        stderr = _truncate_block(result.stderr, 2000)
        attachments = ", ".join(
            f"{item.path} sha256={item.sha256} mode={item.mode}" for item in payload.attachments
        )
        return (
            "CERTIFIED EXECUTOR EVIDENCE "
            f"(signature verified, executor_key={evidence.key_fingerprint[:16]}):\n"
            "verified_by_council: executor Ed25519 signature, registered public key, "
            "signed command/result payload, and stdout/stderr hashes matched\n"
            "trust_assumption: this certifies the named trusted executor returned this "
            "result; it relies on the executor private key remaining secure\n"
            f"executor_id: {payload.executor_id}\n"
            f"writ_id: {payload.writ_id}\n"
            f"council_id: {payload.council_id}\n"
            f"command: {payload.command.command}\n"
            f"working_directory: {payload.command.working_directory}\n"
            f"attachments: {attachments or '(none)'}\n"
            f"success: {result.success}\n"
            f"exit_code: {result.exit_code}\n"
            f"verification_stage: {result.verification_stage}\n"
            f"stdout_sha256: {payload.result.stdout_sha256}\n"
            f"stderr_sha256: {payload.result.stderr_sha256}\n"
            f"stdout:\n{stdout or '(empty)'}\n"
            f"stderr:\n{stderr or '(empty)'}"
        )

    @staticmethod
    def _build_propose_intent_kwargs(
        input_data: ProposeIntentInput, agent_id: str
    ) -> dict[str, Any]:
        """Translate propose_intent input into Intent.create kwargs."""
        intent_kwargs: dict[str, Any] = {
            "agent_id": agent_id,
            "council_id": input_data.council_id,
            "description": input_data.description,
            "target_resource": input_data.target_resource,
            "justification": input_data.justification,
            "blast_radius": input_data.blast_radius,
            "context": input_data.context,
        }
        if input_data.command:
            intent_kwargs["command"] = input_data.command
        if input_data.command_type:
            intent_kwargs["command_type"] = input_data.command_type
        if input_data.working_directory:
            intent_kwargs["working_directory"] = input_data.working_directory
        if input_data.target_host:
            intent_kwargs["target_host"] = input_data.target_host
        if input_data.target_environment:
            intent_kwargs["target_environment"] = input_data.target_environment
        if input_data.target_cluster:
            intent_kwargs["target_cluster"] = input_data.target_cluster
        if input_data.target_namespace:
            intent_kwargs["target_namespace"] = input_data.target_namespace
        if input_data.evidence:
            intent_kwargs["evidence"] = input_data.evidence
        if input_data.packaged_files:
            intent_kwargs["packaged_files"] = input_data.packaged_files
        return intent_kwargs

    @staticmethod
    def _build_authorize_intent_kwargs(input_data: AuthorizeInput, agent_id: str) -> dict[str, Any]:
        """Translate authorize input into Intent.create kwargs."""
        if input_data.tool_call is not None:
            operation = input_data.tool_call.to_operation()
            structured_kwargs: dict[str, Any] = {
                "agent_id": agent_id,
                "council_id": input_data.council_id,
                "description": input_data.description
                or f"Authorize structured tool call: {operation.tool_name}",
                "target_resource": input_data.target_resource or operation.tool_name,
                "command": "",
                "command_type": "api",
                "operation": operation.model_dump(mode="json"),
                "justification": input_data.justification,
                "blast_radius": input_data.blast_radius,
                "context": input_data.context,
            }
            if input_data.evidence:
                structured_kwargs["evidence"] = input_data.evidence
            return structured_kwargs

        description = input_data.description or f"Execute: {input_data.command[:80]}"
        if len(description) < 10:
            # Pad to the 10-char minimum without deriving a repeat count from
            # user-controlled data (sonar S6680).
            description = description.ljust(10)

        intent_kwargs: dict[str, Any] = {
            "agent_id": agent_id,
            "council_id": input_data.council_id,
            "description": description,
            "target_resource": input_data.target_resource
            or input_data.working_directory
            or "localhost",
            "command": input_data.command,
            "target_host": input_data.target_host,
            "target_environment": input_data.target_environment,
            "target_cluster": input_data.target_cluster,
            "target_namespace": input_data.target_namespace,
            "target_container": input_data.target_container,
            "rollback_plan": input_data.rollback_plan,
            "justification": input_data.justification,
            "blast_radius": input_data.blast_radius,
            "context": input_data.context,
        }
        if input_data.working_directory:
            intent_kwargs["working_directory"] = input_data.working_directory
        if input_data.evidence:
            intent_kwargs["evidence"] = input_data.evidence
        if input_data.packaged_files:
            intent_kwargs["packaged_files"] = input_data.packaged_files
        return intent_kwargs

    def _member_vote_from_code_review(self, review: IntentEvaluation) -> MemberVote:
        return MemberVote(
            member_id="code-review",
            display_name=self._code_reviewer.display_name if self._code_reviewer else "Code Review",
            decision=review.decision,
            reasoning=format_code_review_result_json(review),
            risk_concerns=review.risk_concerns,
            conditions=review.conditions,
            guidance=review.guidance,
            timing=review.timing,
            execution=review.execution,
        )

    @staticmethod
    def _intent_with_code_review(intent: Intent, review: IntentEvaluation) -> Intent:
        analysis = format_code_review_analysis(review)
        context_parts = [intent.context] if intent.context else []
        context_parts.append(analysis)
        metadata = dict(intent.metadata)
        metadata["code_review"] = review.model_dump(mode="json")
        return intent.model_copy(
            update={
                "context": "\n\n".join(context_parts),
                "metadata": metadata,
            }
        )

    async def _run_code_review(
        self, intent: Intent
    ) -> tuple[Intent, MemberVote | ReviewFailure | None]:
        """Run the configured Code Review before voting members."""
        if not intent.packaged_files or self._code_reviewer is None:
            return intent, None
        try:
            review = await self._code_reviewer.review_intent_files(intent)
        except Exception:
            return intent, ReviewFailure("Code Review failed", {}, None)
        if isinstance(review, ReviewFailure):
            return intent, review
        return self._intent_with_code_review(intent, review), self._member_vote_from_code_review(
            review
        )

    @staticmethod
    def _intent_with_attestation(intent: Intent, vector: AttestationVector) -> Intent:
        metadata = dict(intent.metadata)
        metadata["attestation"] = vector.to_dict()
        annotated = intent.model_copy(update={"metadata": metadata})
        # The trusted copy the chairman and fast path read; metadata is for display.
        annotated._attestation = vector
        return annotated

    @staticmethod
    def _intent_with_fast_path(
        intent: Intent, result: FastPathResult, mutation: FastPathResult
    ) -> Intent:
        metadata = dict(intent.metadata)
        metadata["attestation"] = {
            **metadata.get("attestation", {}),
            "fast_path": result.to_dict(),
            "mutation_fast_path": mutation.to_dict(),
        }
        return intent.model_copy(update={"metadata": metadata})

    async def _run_pre_council_filter(
        self, intent: Intent
    ) -> tuple[Intent, AttestationVector | None]:
        """System one (member zero): runs after OPA, before council review.

        Generates the attestation vector and attaches it to the intent, which
        carries it into the council prompt, the system one chairman, the fast-path
        check, and the ledger. Failure returns no vector. Informational callers
        continue to Council with unanimous/high fallback for a System One chairman;
        enforced-screening callers treat the missing vector as an error and stop.
        """
        if self._system_one_client is None:
            return intent, None
        try:
            vector = await self._system_one_client.evaluate(intent)
        except Exception as exc:
            logger.warning("system one attestation skipped for %s: %s", intent.intent_id, exc)
            return intent, None
        return self._intent_with_attestation(intent, vector), vector

    async def _run_system_one_screening(
        self, intent: Intent, *, policy_only: bool = False, skip_overloaded_shadow: bool = False
    ) -> tuple[Intent, AttestationVector | None, ScreeningResult]:
        """Screen an operation, selecting only effective deny rules on replay.

        A host approval satisfies human-review rules, not hard denials. Replay
        therefore asks a request-local subset without an original conversation
        snapshot. Ordinary authorization reuses the same vector as the council
        and fast paths; a screening error never becomes a human approval request.
        """
        config = self._settings.system_one.screening
        vector = None
        selected = selected_screening_rules(config, policy_only=policy_only)
        if selected and not skip_overloaded_shadow:
            if policy_only:
                try:
                    if self._system_one_client is not None:
                        vector = await self._system_one_client.evaluate(
                            intent, question_ids=set(selected)
                        )
                        intent = self._intent_with_attestation(intent, vector)
                except Exception:
                    # Record a safe failure, not a provider body or credentials.
                    logger.warning(
                        "Decision-model replay screening failed for %s", intent.intent_id
                    )
            else:
                intent, vector = await self._run_pre_council_filter(intent)
        result = (
            ScreeningResult(decision="error", mode="shadow", error="model_overloaded")
            if skip_overloaded_shadow
            else evaluate_screening(vector, config, policy_only=policy_only)
        )
        metadata = dict(intent.metadata)
        metadata["attestation"] = {
            **metadata.get("attestation", {}),
            "screening": {
                **result.to_dict(),
                "selected_rules": {
                    question_id: {"threshold": rule.threshold, "action": rule.action}
                    for question_id, rule in selected.items()
                },
                "requested_model": self._settings.system_one.model_version,
                "catalog_version": (
                    self._system_one_client.catalog.version
                    if self._system_one_client is not None
                    else None
                ),
            },
        }
        return intent.model_copy(update={"metadata": metadata}), vector, result

    async def _record_screening_outcome(
        self,
        intent: Intent,
        result: ScreeningResult,
        *,
        request_type: str,
        opa_decision: Any,
        stages: dict[str, Any],
    ) -> str:
        """Commit a terminal screening outcome before exposing it to callers."""
        decision = result.enforced_decision
        if decision == "error":
            reason = (
                "Decision-model screening unavailable or invalid; operation was not authorized."
            )
        elif decision == "requires_human_approval":
            reason = human_approval_reason(item.question_id for item in result.matched)
        else:
            questions = ", ".join(item.question_id for item in result.matched)
            reason = f"Decision-model screening {decision}: {questions}."
        await self._record_consolidated_review(
            intent,
            stages=stages,
            request_type=request_type,
            final_state=decision,
            decision=decision,
            opa_decision=opa_decision,
            force_record=True,
            denial_reason=reason,
        )
        return reason

    async def _evaluate_fast_path(
        self, intent: Intent, opa_decision: Any | None, *, authenticated: bool
    ) -> tuple[FastPathResult, FastPathResult]:
        """Check the read-only and low-risk mutation fast paths.

        Both are recorded in the ledger even when disabled, and share one policy
        preflight and the same deterministic conditions.
        """
        preflight_result = await self._preflight_intent(intent)
        policy_allows = False
        if preflight_result.success and preflight_result.preflight is not None:
            policy = preflight_result.preflight.policy_evaluation.decision
            # A named rule asking for review (secrets, production) wins; only an
            # explicit ALLOW or the catch-all default leaves room for the fast path.
            # The catch-all is the rule set's answer when no rule matched. A
            # configured rule may carry the same id, and its decision stands.
            policy_allows = policy.decision == DecisionType.ALLOW or (
                policy.rule_id == "default"
                and self._council._policy_engine.rules.get("default") is None
            )
            await self._release_preflight_safely(preflight_result.preflight)
        conditions = {
            "authenticated": authenticated,
            # A fail-open allow means OPA could not be reached. It lets the
            # intent on to the council; it is not "OPA ran and allowed".
            "opa_allowed": (
                opa_decision is not None
                and bool(opa_decision.allow)
                and opa_decision.evaluation_state == "evaluated"
                and opa_decision.metadata.get("fail_closed") is not False
            ),
            # A configured shell binding requires complete service-derived
            # analysis, even if OPA allowed the known prefix. Unbound tools and
            # legacy shell requests keep their existing fast-path conditions.
            "shell_analysis_ready": (
                intent.operation is None
                or intent.operation.tool_name not in self._settings.opa.shell_command_arguments
                or intent._opa_shell_analysis_complete is True
            ),
            "policy_allows": policy_allows,
            "floor_fired": _deterministic_threshold_floor(intent) is not None,
            "has_packaged_files": bool(intent.packaged_files),
        }
        return (
            evaluate_fast_path(
                intent._attestation, self._settings.system_one.fast_path, **conditions
            ),
            evaluate_mutation_fast_path(
                intent._attestation,
                self._settings.system_one.mutation_fast_path,
                self._settings.system_one.fast_path,
                **conditions,
            ),
        )

    async def _deny_system_one_refusal(
        self,
        input_data: AuthorizeInput,
        intent: Intent,
        mutation_path: FastPathResult,
        *,
        council_id: str,
        opa_decision: Any | None,
        stages: dict[str, float],
        actors: list[dict[str, Any]],
        total_start: float,
    ) -> AuthorizeOutput:
        """Deny without the council: System one's refusal is final when escalation is off.

        Reached only when system one answered, neither fast path passed, and nothing
        outside system one (policy rule, floor, packaged files) requires review.
        """
        tool = "council_authorize"
        reason = "system one refused and escalation to the council is disabled: " + "; ".join(
            mutation_path.failed
        )
        chairman_info = ChairmanInfo(
            threshold="system_one_refusal", risk_level="high", reasoning=reason
        )
        await self._record_consolidated_review(
            intent,
            stages=stages,
            request_type="authorize",
            final_state=WorkflowState.DENIED.value,
            decision="deny",
            opa_decision=opa_decision,
            chairman=chairman_info,
            denial_reason=reason,
            timing=self._review_timing(stages, actors, [], None),
        )
        _stage(stages, tool, "total", total_start, intent_id=intent.intent_id)
        self._publish_latency(
            tool=tool, intent_id=intent.intent_id, outcome="denied", stages=stages, actors=actors
        )
        return AuthorizeOutput(
            opa_evaluation=intent._opa_evaluation,
            api_version=input_data.api_version,
            council_id=council_id,
            status="denied",
            decision_id=intent.intent_id,
            error=reason,
            chairman=chairman_info,
        )

    async def _authorize_fast_path(
        self,
        input_data: AuthorizeInput,
        intent: Intent,
        *,
        agent_id: str,
        council_id: str,
        opa_decision: Any | None,
        stages: dict[str, float],
        actors: list[dict[str, Any]],
        total_start: float,
        mutation: bool = False,
    ) -> AuthorizeOutput:
        """Mint a writ for a fast-path intent without convening the council.

        Same ordering as the council path: the consolidated review is committed
        to the ledger before the writ is minted, and the writ is signed on the
        service's bounded signing lane. A mutation writ carries risk level
        medium, system one's answer for it, so it gets the shorter TTL.
        """
        tool = "council_authorize"
        threshold = "fast_path_mutation" if mutation else "fast_path"
        risk_level = "medium" if mutation else "low"
        chairman_info = ChairmanInfo(
            threshold=threshold,
            risk_level=risk_level,
            reasoning=(
                "Low-risk mutation fast path: every deterministic and system one condition held."
                if mutation
                else "Read-only fast path: every deterministic and system one condition held."
            ),
        )
        await self._record_consolidated_review(
            intent,
            stages=stages,
            request_type="authorize",
            final_state=WorkflowState.APPROVED.value,
            decision="approve",
            opa_decision=opa_decision,
            chairman=chairman_info,
            timing=self._review_timing(stages, actors, [], None),
        )
        signer = self._active_signer()
        if signer is None:
            _stage(stages, tool, "total", total_start, intent_id=intent.intent_id)
            self._publish_latency(
                tool=tool, intent_id=intent.intent_id, outcome="error", stages=stages, actors=actors
            )
            return AuthorizeOutput(
                opa_evaluation=intent._opa_evaluation,
                api_version=input_data.api_version,
                council_id=council_id,
                status="error",
                decision_id=intent.intent_id,
                error="Council signer not initialized — cannot mint writ",
                chairman=chairman_info,
            )

        stage_start = time.perf_counter()
        factory = WritFactory(
            signer=signer,
            council_id=self._settings.council_id,
            store=self._durable(),
            sign_async=self._writ_signing.sign,
        )
        try:
            writ = await factory.mint_writ(
                intent=intent,
                target_agent_id=agent_id,
                threshold_used=threshold,
                member_votes=[],
                chairman_risk_level=risk_level,
                working_directory=input_data.working_directory,
            )
        except (SigningCapacityError, WritSigningExpiredError) as exc:
            _stage(stages, tool, "mint_writ", stage_start, intent_id=intent.intent_id)
            _stage(stages, tool, "total", total_start, intent_id=intent.intent_id)
            self._publish_latency(
                tool=tool, intent_id=intent.intent_id, outcome="error", stages=stages, actors=actors
            )
            return AuthorizeOutput(
                opa_evaluation=intent._opa_evaluation,
                api_version=input_data.api_version,
                council_id=council_id,
                status="error",
                decision_id=intent.intent_id,
                error=str(exc),
                retryable=isinstance(exc, SigningCapacityError),
                chairman=chairman_info,
            )
        writ_blob = WritFactory.serialize_writ(writ)
        _stage(stages, tool, "mint_writ", stage_start, intent_id=intent.intent_id)
        _stage(stages, tool, "total", total_start, intent_id=intent.intent_id)
        self._publish_latency(
            tool=tool, intent_id=intent.intent_id, outcome="approved", stages=stages, actors=actors
        )
        return AuthorizeOutput(
            opa_evaluation=intent._opa_evaluation,
            api_version=input_data.api_version,
            council_id=council_id,
            status="approved",
            writ=writ_blob,
            writ_id=writ.writ_id,
            decision_id=intent.intent_id,
            chairman=chairman_info,
        )

    async def _preflight_intent(self, intent: Intent) -> PreflightResult:
        """Pure loop-owned policy evaluation and reservation; no persistence I/O."""
        scope = _workflow_request.get()
        if scope is not None:
            scope[intent.intent_id] = intent
        return self._council.preflight_intent(intent)

    def _submit_intent(self, intent: Intent, **kwargs: Any) -> Any:
        scope = _workflow_request.get()
        if scope is not None:
            scope[intent.intent_id] = intent
        result = self._council.submit_intent(intent, **kwargs)
        if result.workflow is not None:
            self._council._active_reviews.add(intent.intent_id)
        return result

    def start_workflow_maintenance(self) -> None:
        """Start the service's one workflow janitor; a no-op once started or closed."""
        if self._close_task is not None or self._workflow_runtime._closed:
            return
        if self._workflow_janitor is None:
            self._workflow_janitor = asyncio.create_task(self._maintain_workflows())

    async def _run_workflow_request(
        self, call: Coroutine[Any, Any, _TaskResultT], request_type: str
    ) -> _TaskResultT:
        if not self._council.config.consolidated_review_audit:
            from nomos.level_1.ledger import InMemoryLedgerStorage

            ledger = self._council.ledger
            if type(ledger._storage) is not InMemoryLedgerStorage or (
                ledger._signer is not None and type(ledger._signer) not in (InMemorySigner, Signer)
            ):
                call.close()
                raise RuntimeError(
                    "CouncilService requires consolidated audit for I/O-backed ledgers; "
                    "use synchronous SecurityCouncil for legacy integrations"
                )
        owned: dict[str, Intent] = {}
        token = _workflow_request.set(owned)
        self.start_workflow_maintenance()
        interrupted = False
        try:
            return await call
        except BaseException:
            interrupted = True
            raise
        finally:

            async def finish() -> None:
                for key, intent in owned.items():
                    workflow = self._council._workflows.get(key)
                    if workflow is None:
                        continue
                    # A review that expired before the request was interrupted is
                    # already terminal and its vote already aborted, so it is not
                    # aborted again; it still gets its one record.
                    expired = interrupted and workflow.state == WorkflowState.EXPIRED
                    aborted = interrupted and workflow.state == WorkflowState.AWAITING_APPROVAL
                    if aborted:
                        self._council.abort_intent_review(
                            key, "Review request ended before decision"
                        )
                    if (aborted or expired) and not workflow.metadata.get("audit_committed"):
                        try:
                            await self._record_consolidated_review(
                                intent,
                                request_type=request_type,
                                final_state="expired" if expired else "failed",
                                decision="aborted",
                                workflow=workflow,
                                denial_reason=(
                                    _EXPIRED_REVIEW_REASON
                                    if expired
                                    else workflow.error or "Review aborted"
                                ),
                            )
                        except Exception:
                            logger.exception("Aborted review audit failed")
                    # Listed for the maintenance pass: a review still open, and
                    # one that expired here whose record could not be written.
                    unrecorded = expired and not workflow.metadata.get("audit_committed")
                    if workflow.metadata.get("audit_committed") and key in self._undecided_reviews:
                        self._forget_undecided_review(key)
                    elif workflow.state == WorkflowState.AWAITING_APPROVAL or unrecorded:
                        self._undecided_reviews.setdefault(
                            key, PendingReviewAudit(workflow, request_type)
                        )
                        self._council._record_owed.add(key)
                    try:
                        await self._workflow_runtime.flush(key, workflow.logical_version)
                    finally:
                        self._council._active_reviews.discard(key)
                self._council.maintain_local_workflows()

            try:
                await drain(asyncio.create_task(finish()))
            finally:
                _workflow_request.reset(token)

    async def _maintain_workflows(self) -> None:
        while True:
            await asyncio.sleep(1)
            self._council.maintain_local_workflows()
            await self._record_expired_reviews()
            self._council._reap_expired_preflights()
            if self._workflow_store is not None:
                try:
                    await self._workflow_runtime.read(
                        "maintain_workflows",
                        self._council._clock.now(),
                        retention_seconds=(
                            self._settings.workflow_retention_seconds
                            or self._settings.default_token_ttl_seconds
                        ),
                        limit=self._settings.workflow_cleanup_batch,
                        retire=self._settings.workflow_durable_cleanup_enabled,
                    )
                except Exception:
                    logger.warning("Workflow cache maintenance failed")

    async def _record_expired_reviews(self) -> None:
        """Record expired reviews and retry failed appends of aborted audits.

        Such a review has no request left to record it. A review is listed here
        only by the process that holds it, and stays listed until its record is
        written, so a failed append is tried again on a later pass. While it is
        listed it also keeps its place in the workflow map, so the reviews held
        here count against the workflow limit and cannot outgrow it.

        The copy held here is not the only one where a workflow store is shared.
        A decision another process stored and recorded for the review stands:
        the review is then not recorded as expired.
        """
        for key, pending in list(self._undecided_reviews.items()):
            if key in self._council._active_reviews:
                continue
            workflow = pending.workflow
            self._council.expire_workflow(workflow)
            if workflow.state == WorkflowState.AWAITING_APPROVAL:
                continue
            expired = workflow.state == WorkflowState.EXPIRED
            if workflow.metadata.get("audit_committed") or (
                not expired and pending.payload is None
            ):
                self._forget_undecided_review(key)
                continue
            if expired and self._workflow_store is not None:
                try:
                    stored = await self._workflow_runtime.read("get_workflow", key)
                except Exception:
                    # Unread, the store rules nothing out; the ledger still
                    # refuses a second record for one review.
                    logger.warning("Workflow status read failed")
                    stored = None
                if stored is not None and stored.get("state") not in (
                    WorkflowState.AWAITING_APPROVAL.value,
                    WorkflowState.EXPIRED.value,
                ):
                    # A stored state is a status, not a receipt: the decision
                    # settles this review only if the ledger holds its record.
                    try:
                        recorded = await asyncio.get_running_loop().run_in_executor(
                            self._ledger_executor,
                            self._intact_review_record,
                            workflow.intent.intent_id,
                        )
                    except Exception:
                        logger.warning("Review record read failed")
                        recorded = None
                    if recorded is not None:
                        self._forget_undecided_review(key)
                        continue
            try:
                await self._record_consolidated_review(
                    workflow.intent,
                    request_type=pending.request_type,
                    final_state=workflow.state.value,
                    decision="aborted",
                    workflow=workflow,
                    denial_reason=_EXPIRED_REVIEW_REASON
                    if expired
                    else workflow.error or _REVIEW_FAILED_MESSAGE,
                )
            except _ReviewRecordedDifferentlyError:
                # The ledger holds a different record for this review, read and
                # checked: another process decided it. That record stands and no
                # retry can change it.
                logger.exception("%s review audit failed", "Expired" if expired else "Aborted")
            except Exception:
                logger.exception("%s review audit failed", "Expired" if expired else "Aborted")
                # Kept for a later pass, behind the others. The pass ends here:
                # with the ledger unavailable, every other attempt would fail too.
                self._undecided_reviews[key] = self._undecided_reviews.pop(key)
                break
            self._forget_undecided_review(key)

    def _forget_undecided_review(self, key: str) -> None:
        del self._undecided_reviews[key]
        self._council._record_owed.discard(key)

    async def aclose_workflows(self) -> None:
        """Drain the entire hook even when shutdown receives cancellation."""
        await drain(asyncio.create_task(self._close_workflows()))

    async def _close_workflows(self) -> None:
        if self._workflow_janitor is not None:
            self._workflow_janitor.cancel()
            try:
                await drain(self._workflow_janitor)
            except asyncio.CancelledError:
                pass
        await self._workflow_runtime.aclose()

    def _ensure_loop_lag_monitor(self) -> None:
        """Start the event-loop lag monitor on first use (needs a running loop).

        Off unless COUNCIL_LOOP_LAG_MONITOR=1: it is a diagnostic, and a
        process-lifetime task is not something a library object should start
        uninvited.
        """
        if os.environ.get("COUNCIL_LOOP_LAG_MONITOR", "").strip() != "1":
            return
        if self._loop_lag_task is None or self._loop_lag_task.done():
            self._loop_lag_task = asyncio.get_running_loop().create_task(
                self._monitor_loop_lag(), name="council-loop-lag"
            )

    @staticmethod
    async def _monitor_loop_lag(interval_s: float = 0.1, report_every_s: float = 10.0) -> None:
        """Log how late the loop wakes a timer.

        Every request in this process shares one loop, so anything that blocks it
        delays all of them. Stage timers cannot show that: they stretch together.
        This reports the delay directly.
        """
        worst = total = 0.0
        samples = 0
        window_started = time.monotonic()
        while True:
            before = time.monotonic()
            await asyncio.sleep(interval_s)
            lag = max(0.0, time.monotonic() - before - interval_s)
            worst = max(worst, lag)
            total += lag
            samples += 1
            if time.monotonic() - window_started >= report_every_s:
                logger.info(
                    "event_loop_lag max_ms=%.1f mean_ms=%.1f samples=%d",
                    worst * 1000,
                    total / samples * 1000,
                    samples,
                )
                worst = total = 0.0
                samples = 0
                window_started = time.monotonic()

    async def _check_native_policy_after_review_failure(
        self, intent: Intent
    ) -> tuple[tuple[IntentWorkflow | None, str | None], bool]:
        """Resolve admission and commit a native denial on the owning loop."""

        def check_and_commit() -> tuple[IntentWorkflow | None, str | None]:
            result = self._council.preflight_intent(intent)
            preflight = result.preflight
            if not result.success or preflight is None:
                return None, result.error or "Council preflight failed"
            try:
                if preflight.policy_evaluation.decision.decision != DecisionType.DENY:
                    return None, None
                submission = self._submit_intent(intent, preflight=preflight)
                if (
                    submission.workflow is not None
                    and submission.workflow.state == WorkflowState.DENIED
                ):
                    return submission.workflow, None
                return None, submission.error or "Council submission failed"
            finally:
                self._council.release_preflight(preflight)

        return check_and_commit(), False

    @staticmethod
    async def _shield_and_drain(
        task: asyncio.Future[_TaskResultT],
    ) -> tuple[_TaskResultT, bool]:
        """Wait for critical work to finish despite repeated caller cancellation."""
        cancelled = False
        while True:
            try:
                # MCP request handlers run inside anyio cancel scopes, and a
                # cancelled scope raises again at every await. Left unshielded
                # after the first cancellation, this loop would spin a core
                # until the work finished.
                with anyio.CancelScope(shield=cancelled):
                    return await asyncio.shield(task), cancelled
            except asyncio.CancelledError:
                cancelled = True
                if task.done():
                    return task.result(), cancelled

    def _approval_still_stands(self, intent_id: str) -> bool:
        workflow = self._council.get_workflow(intent_id)
        return workflow is not None and workflow.state == WorkflowState.APPROVED

    async def _release_preflight_safely(
        self,
        preflight: IntentSubmissionPreflight,
    ) -> None:
        """No await: cancellation cannot split the owner transition."""
        self._council.release_preflight(preflight)

    @staticmethod
    def _stage_interval(
        *,
        name: str,
        start: float,
        total_start: float,
        duration_ms: float,
        overlap_group: str | None = None,
        status: str | None = None,
    ) -> dict[str, Any]:
        interval: dict[str, Any] = {
            "name": name,
            "start_offset_ms": round((start - total_start) * 1000, 1),
            "duration_ms": round(duration_ms, 1),
        }
        if overlap_group is not None:
            interval["overlap_group"] = overlap_group
        if status is not None:
            interval["status"] = status
        return interval

    @staticmethod
    def _review_timing(
        stages: dict[str, float],
        actors: list[dict[str, Any]],
        stage_intervals: list[dict[str, Any]],
        timing_model: str | None,
    ) -> dict[str, Any]:
        timing: dict[str, Any] = {
            "stages_ms": dict(stages),
            "actors": list(actors),
        }
        if stage_intervals:
            timing["stage_intervals"] = list(stage_intervals)
        if timing_model is not None:
            timing["timing_model"] = timing_model
        return timing

    async def _run_parallel_initial_calls(
        self,
        intent: Intent,
        chairman_call: Callable[[], Awaitable[Any]],
        chairman_authorizes: Callable[[Any], bool],
        *,
        total_start: float,
        stages: dict[str, float],
        stage_intervals: list[dict[str, Any]],
        actors: list[dict[str, Any]],
    ) -> tuple[Any, list[PendingMemberEvaluation] | None]:
        """Run chairman and member inference together with explicit sibling cleanup."""
        parallel_start = time.perf_counter()

        async def _chairman() -> tuple[Any, float]:
            started = time.perf_counter()
            try:
                result = await chairman_call()
            except asyncio.CancelledError as exc:
                duration_ms = _elapsed_ms(started)
                actors.append(
                    self._actor_latency(
                        role="chairman",
                        member_id="chairman",
                        provider=self._chairman.provider_name if self._chairman else "",
                        duration_ms=duration_ms,
                        status="cancelled",
                        execution=getattr(exc, "llm_execution", None),
                    )
                )
                raise
            except Exception:
                duration_ms = _elapsed_ms(started)
                actors.append(
                    self._actor_latency(
                        role="chairman",
                        member_id="chairman",
                        provider=self._chairman.provider_name if self._chairman else "",
                        duration_ms=duration_ms,
                        decision="error",
                        status="error",
                    )
                )
                raise

            duration_ms = _elapsed_ms(started)
            actors.append(
                self._actor_latency(
                    role="chairman",
                    member_id="chairman",
                    provider=self._chairman.provider_name if self._chairman else "",
                    duration_ms=duration_ms,
                    decision=getattr(result, "threshold", "") or "denied",
                    timing=getattr(result, "timing", None),
                    execution=getattr(result, "execution", None),
                    status="completed",
                )
            )
            return result, duration_ms

        member_elapsed_ms: float | None = None

        async def _members() -> tuple[list[PendingMemberEvaluation], float]:
            nonlocal member_elapsed_ms
            started = time.perf_counter()
            try:
                evaluations = await self._evaluate_agents(intent, actor_timings=actors)
            finally:
                member_elapsed_ms = _elapsed_ms(started)
            return evaluations, member_elapsed_ms

        chairman_task = asyncio.create_task(_chairman())
        member_task = asyncio.create_task(_members())

        async def _discard_or_cancel_members() -> tuple[float, str]:
            if not member_task.done():
                member_task.cancel()
            member_outcome = (await asyncio.gather(member_task, return_exceptions=True))[0]
            if isinstance(member_outcome, tuple):
                _, completed_ms = member_outcome
                return completed_ms, "discarded"
            if isinstance(member_outcome, asyncio.CancelledError):
                return member_elapsed_ms or _elapsed_ms(parallel_start), "cancelled"
            return member_elapsed_ms or _elapsed_ms(parallel_start), "error"

        try:
            chairman_result, chairman_ms = await chairman_task
            stages["chairman"] = chairman_ms
            stage_intervals.append(
                self._stage_interval(
                    name="chairman",
                    start=parallel_start,
                    total_start=total_start,
                    duration_ms=chairman_ms,
                    overlap_group="initial_review",
                    status="completed",
                )
            )

            if not chairman_authorizes(chairman_result):
                member_ms, member_status = await _discard_or_cancel_members()
                stages["member_evaluation"] = member_ms
                stage_intervals.append(
                    self._stage_interval(
                        name="member_evaluation",
                        start=parallel_start,
                        total_start=total_start,
                        duration_ms=member_ms,
                        overlap_group="initial_review",
                        status=member_status,
                    )
                )
                stages["parallel_review_wall"] = _elapsed_ms(parallel_start)
                return chairman_result, None

            evaluations, member_ms = await member_task
            stages["member_evaluation"] = member_ms
            stage_intervals.append(
                self._stage_interval(
                    name="member_evaluation",
                    start=parallel_start,
                    total_start=total_start,
                    duration_ms=member_ms,
                    overlap_group="initial_review",
                    status="completed",
                )
            )
            stages["parallel_review_wall"] = _elapsed_ms(parallel_start)
            return chairman_result, evaluations
        except asyncio.CancelledError:
            chairman_task.cancel()
            member_task.cancel()
            await asyncio.gather(chairman_task, member_task, return_exceptions=True)
            raise
        except Exception:
            member_ms, member_status = await _discard_or_cancel_members()
            await asyncio.gather(chairman_task, return_exceptions=True)
            wall_ms = _elapsed_ms(parallel_start)
            if "chairman" not in stages:
                chairman_ms = next(
                    (
                        float(actor["duration_ms"])
                        for actor in reversed(actors)
                        if actor.get("role") == "chairman"
                    ),
                    wall_ms,
                )
                stages["chairman"] = chairman_ms
                stage_intervals.append(
                    self._stage_interval(
                        name="chairman",
                        start=parallel_start,
                        total_start=total_start,
                        duration_ms=chairman_ms,
                        overlap_group="initial_review",
                        status="error",
                    )
                )
            stages["member_evaluation"] = member_ms
            stage_intervals.append(
                self._stage_interval(
                    name="member_evaluation",
                    start=parallel_start,
                    total_start=total_start,
                    duration_ms=member_ms,
                    overlap_group="initial_review",
                    status=member_status,
                )
            )
            stages["parallel_review_wall"] = wall_ms
            raise

    async def _commit_parallel_initial_review(
        self,
        intent: Intent,
        preflight: IntentSubmissionPreflight,
        evaluations: list[PendingMemberEvaluation],
        *,
        review_threshold: str | None,
        enable_debate: bool,
        request_type: str,
    ) -> tuple[Any, MemberReviewRound, IntentWorkflow | None, bool, float, float, bool]:
        """Consume a preflight and atomically record the buffered initial round."""

        async def _commit() -> tuple[
            Any, MemberReviewRound, IntentWorkflow | None, bool, float, float
        ]:
            submit_started = time.perf_counter()
            result = self._submit_intent(
                intent,
                review_threshold=review_threshold,
                preflight=preflight,
            )
            submit_ms = _elapsed_ms(submit_started)

            initial_round = MemberReviewRound([])
            review_succeeded = True
            workflow = result.workflow
            tally_ms = 0.0
            if result.success:
                tally_started = time.perf_counter()
                try:
                    initial_round = self._record_agent_votes(intent, evaluations)
                    workflow, review_succeeded = self._finalize_review_round(
                        intent, initial_round, workflow, allow_debate=enable_debate
                    )
                except BaseException as exc:
                    # BaseException, not Exception: once submit_intent has
                    # consumed the preflight, created the workflow and opened
                    # the vote, every exit has to clean up. The callers'
                    # preflight release is a no-op by this point, so anything
                    # that skipped this would leave the partially voted
                    # workflow non-terminal, holding an admission slot with no
                    # decision.
                    reason = f"initial review commit failed: {type(exc).__name__}"
                    aborted = self._council.get_workflow(intent.intent_id)
                    # Cleanup failures are logged, never raised: the caller
                    # must see why the commit failed, not why the tidy-up
                    # afterwards did. abort_intent_review terminalizes the
                    # workflow in its own finally, so capacity is released
                    # even when its audit append is what failed here.
                    try:
                        self._council.abort_intent_review(intent.intent_id, reason)
                    except Exception:
                        logger.exception(
                            "Intent %s: aborting the failed review did not complete",
                            intent.intent_id,
                        )
                    except BaseException:
                        # Deliberately not swallowed. Discarding an interrupt to
                        # re-raise the commit error would ignore an operator's
                        # Ctrl-C and let the process carry on. The commit failure
                        # is not lost either way: Python chains it as __context__
                        # of whatever propagates. The workflow is still terminal,
                        # because abort_intent_review does that in its own finally.
                        logger.exception(
                            "Intent %s: abort interrupted; commit failure is chained",
                            intent.intent_id,
                        )
                        raise
                    # The submission and any cast ballots are already on the
                    # ledger (legacy mode) or awaiting the single consolidated
                    # row (Tier-1b). Either way the review must not end without
                    # a terminal record: abort_vote writes the legacy
                    # DECISION_MADE, and this writes the consolidated one.
                    try:
                        await self._record_consolidated_review(
                            intent,
                            request_type=request_type,
                            final_state=WorkflowState.FAILED.value,
                            decision="aborted",
                            workflow=aborted,
                            votes=initial_round.votes,
                            denial_reason=reason,
                        )
                    except Exception:
                        logger.exception(
                            "Intent %s: consolidated abort audit was not recorded",
                            intent.intent_id,
                        )
                    except BaseException:
                        # Same rule as above: an interrupt propagates rather than
                        # being traded for the commit error, which stays chained.
                        logger.exception(
                            "Intent %s: abort audit interrupted; commit failure is chained",
                            intent.intent_id,
                        )
                        raise
                    raise
                tally_ms = _elapsed_ms(tally_started)

            return result, initial_round, workflow, review_succeeded, submit_ms, tally_ms

        committed, cancelled = await self._shield_and_drain(asyncio.create_task(_commit()))
        return (*committed, cancelled)

    async def _collect_review_outcome(
        self,
        intent: Intent,
        *,
        workflow: IntentWorkflow | None,
        enable_debate: bool,
        max_debate_rounds: int,
        actor_timings: list[dict[str, Any]] | None = None,
    ) -> tuple[list[MemberVote], list[DebateRound], int, IntentWorkflow | None, bool]:
        """Collect member votes and run any configured debate rounds."""
        evaluations = await self._evaluate_agents(intent, actor_timings=actor_timings)
        initial_round = self._record_agent_votes(intent, evaluations)
        workflow, review_succeeded = self._finalize_review_round(
            intent, initial_round, workflow, allow_debate=enable_debate
        )

        return await self._continue_review_outcome(
            intent,
            initial_round,
            workflow,
            review_succeeded=review_succeeded,
            enable_debate=enable_debate,
            max_debate_rounds=max_debate_rounds,
            actor_timings=actor_timings,
        )

    def _finalize_review_round(
        self,
        intent: Intent,
        review_round: MemberReviewRound,
        workflow: IntentWorkflow | None,
        *,
        allow_debate: bool,
    ) -> tuple[IntentWorkflow | None, bool]:
        """Commit a complete round or a decision supported by a partial quorum."""
        result = self._council.finalize_intent_review(
            intent.intent_id,
            allow_pending=review_round.complete
            and allow_debate
            and not self._all_agree(review_round.votes),
            partial_voters=None
            if review_round.complete
            else {vote.member_id for vote in review_round.votes},
        )
        if result.workflow is not None:
            workflow = result.workflow
            state = workflow.state
            if result.success and (
                state in (WorkflowState.APPROVED, WorkflowState.DENIED)
                or (review_round.complete and state == WorkflowState.AWAITING_APPROVAL)
            ):
                return workflow, True

        self._council.abort_intent_review(intent.intent_id, _REVIEW_FAILED_MESSAGE)
        return workflow, False

    def _review_expired_before_decision(self, workflow: IntentWorkflow | None) -> bool:
        if workflow is None:
            return False
        if workflow.state == WorkflowState.AWAITING_APPROVAL:
            self._council.expire_workflow(workflow)
        return workflow.state == WorkflowState.EXPIRED and workflow.approved_at is None

    async def _continue_review_outcome(
        self,
        intent: Intent,
        initial_round: MemberReviewRound,
        workflow: IntentWorkflow | None,
        *,
        review_succeeded: bool,
        enable_debate: bool,
        max_debate_rounds: int,
        actor_timings: list[dict[str, Any]] | None = None,
    ) -> tuple[list[MemberVote], list[DebateRound], int, IntentWorkflow | None, bool]:
        """Continue from an already-recorded initial round into dependent debate rounds."""

        votes = initial_round.votes
        debate_history = [DebateRound(round_number=0, votes=list(votes))]
        debate_rounds_completed = 0
        review_succeeded = review_succeeded and not self._review_expired_before_decision(workflow)

        # Clamp the (potentially request-supplied) round count to a safe ceiling
        # before using it as a loop bound (sonar S6680).
        bounded_rounds = max(0, min(int(max_debate_rounds), _MAX_DEBATE_ROUNDS))

        if (
            enable_debate
            and review_succeeded
            and initial_round.complete
            and votes
            and workflow is not None
            and workflow.state == WorkflowState.AWAITING_APPROVAL
        ):
            for round_num in range(1, bounded_rounds + 1):
                logger.info(
                    "Intent %s: starting debate round %d (votes: %s)",
                    intent.intent_id,
                    round_num,
                    {v.member_id: v.decision for v in votes},
                )
                debate_round = await self._run_debate_round(
                    intent,
                    votes,
                    round_num,
                    actor_timings=actor_timings,
                )
                votes = debate_round.votes
                debate_history.append(DebateRound(round_number=round_num, votes=list(votes)))
                workflow, review_succeeded = self._finalize_review_round(
                    intent, debate_round, workflow, allow_debate=round_num < bounded_rounds
                )
                if not review_succeeded or not debate_round.complete:
                    break
                debate_rounds_completed += 1
                if workflow is None or workflow.state != WorkflowState.AWAITING_APPROVAL:
                    logger.info(
                        "Intent %s: review resolved after debate round %d (%s)",
                        intent.intent_id,
                        round_num,
                        workflow.state.value if workflow is not None else "unknown",
                    )
                    break

        # Keep the result of this request even if terminal cache entries are evicted.
        return votes, debate_history, debate_rounds_completed, workflow, review_succeeded

    async def _record_consolidated_review(
        self,
        intent: Intent,
        *,
        request_type: str,
        final_state: str,
        decision: str,
        workflow: IntentWorkflow | None = None,
        opa_decision: Any | None = None,
        votes: list[MemberVote] | None = None,
        chairman: ChairmanInfo | None = None,
        code_review: Any | None = None,
        debate_history: list[DebateRound] | None = None,
        denial_reason: str = "",
        timing: dict[str, Any] | None = None,
        force_record: bool = False,
        stages: dict[str, float] | None = None,
    ) -> None:
        """Append a final review record through the dedicated ledger thread.

        Policy inspections are always recorded.

        Ordinary reviews remain no-ops in legacy audit mode. Policy inspection
        creates no workflow/intermediate events, so it needs this record in both
        audit modes and labels it explicitly rather than implying authorization.
        The opt-in local-bash profile also records pre-review policy outcomes
        without changing ordinary legacy-profile audit behavior.

        Writes one entry per accepted intent that reaches a final outcome. The
        intermediate review entries were suppressed in the council/quorum (gated by
        the same ``consolidated_review_audit`` flag), so this is the lone audit row
        for the review. Failures propagate like the legacy DECISION_MADE append —
        this record is the authoritative audit trail, not a best-effort cache.

        The payload is built here, on the event loop, because it reads workflow
        state the loop owns. The append itself (chain row lock, signing, commit)
        runs on the dedicated ledger thread so it cannot stall every other request
        in the process, and is awaited: callers still see the entry committed
        before they go on to mint. A caller cancelled mid-append waits for the
        append to finish and is then cancelled, so no review ends half-recorded.
        A failed append for a managed aborted review keeps its payload for retry.
        """
        if (
            not self._council.config.consolidated_review_audit
            and request_type != "policy_only"
            and not force_record
        ):
            return
        key = intent.intent_id
        pending = self._undecided_reviews.get(key)
        payload = pending.payload if pending is not None and decision == "aborted" else None
        if payload is None:
            payload = self._consolidated_review_payload(
                intent,
                request_type=request_type,
                final_state=final_state,
                decision=decision,
                workflow=workflow,
                opa_decision=opa_decision,
                votes=votes,
                chairman=chairman,
                code_review=code_review,
                debate_history=debate_history,
                denial_reason=denial_reason,
                timing=timing,
            )
        append_started = time.perf_counter()
        try:
            append: asyncio.Future[int | None] = asyncio.get_running_loop().run_in_executor(
                self._ledger_executor, self._append_review_entry, payload, key
            )
            sequence, cancelled = await self._shield_and_drain(append)
        except _ReviewRecordedDifferentlyError:
            raise
        except Exception:
            if (
                decision == "aborted"
                and workflow is not None
                and self._council._workflows.get(key) is workflow
            ):
                self._undecided_reviews[key] = PendingReviewAudit(workflow, request_type, payload)
                self._council._record_owed.add(key)
            raise
        duration_ms = _log_latency(
            f"council_{request_type}", "ledger_append", append_started, intent_id=intent.intent_id
        )
        if stages is not None:
            stages["ledger_append"] = duration_ms
        if workflow is not None and sequence is not None:
            workflow.record_ledger_sequence(sequence)
            workflow.metadata["audit_committed"] = True
            self._council._persist_workflow(workflow)
        if cancelled:
            raise asyncio.CancelledError

    def _intact_review_record(self, intent_id: str) -> LedgerEntry | None:
        """The ledger's review record for an intent, or None unless it reads back intact.

        Intact means a review record for this intent whose content hash matches
        its content. Runs on the ledger thread.
        """
        existing = self._council.ledger.get_review_by_intent(intent_id)
        if (
            existing is None
            or existing.entry_type != LedgerEntryType.INTENT_REVIEW_RECORDED
            or existing.payload.get("intent_id") != intent_id
            or existing.content_hash != ContentHasher().hash_json(existing.content_for_hashing())
        ):
            return None
        return existing

    def _append_review_entry(self, payload: dict[str, Any], intent_id: str) -> int | None:
        """Append one review record; runs on the ledger thread, touches no shared state."""
        try:
            entry = self._council.ledger.append(
                entry_type=LedgerEntryType.INTENT_REVIEW_RECORDED,
                payload=payload,
            )
        except Exception as exc:
            if not _is_duplicate_review_violation(exc):
                raise
            # A constraint name alone is not an audit receipt. Read the committed
            # row and require the exact review, including its decision, before
            # allowing the caller to mint. Unknown commit outcomes can reach here.
            existing = self._intact_review_record(intent_id)
            hasher = ContentHasher()
            message = f"duplicate review for {intent_id} has no matching committed audit record"
            if existing is None:
                raise LedgerAppendError(message) from exc
            if hasher.hash_json(existing.payload) != hasher.hash_json(payload):
                raise _ReviewRecordedDifferentlyError(message) from exc
            logger.info("matching consolidated review already recorded for %s", intent_id)
            return existing.sequence
        return getattr(entry, "sequence", None)

    def _consolidated_review_payload(
        self,
        intent: Intent,
        *,
        request_type: str,
        final_state: str,
        decision: str,
        workflow: Any | None,
        opa_decision: Any | None,
        votes: list[MemberVote] | None,
        chairman: ChairmanInfo | None,
        code_review: Any | None,
        debate_history: list[DebateRound] | None,
        denial_reason: str,
        timing: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Build the consolidated review payload from loop-owned workflow state."""

        def _dump(obj: Any) -> dict[str, Any] | None:
            if obj is None:
                return None
            return obj.model_dump() if hasattr(obj, "model_dump") else None

        # A missing snapshot means no evaluation was recorded, not disabled.
        # It remains attached to this Intent during asynchronous abort cleanup.
        summary = intent._opa_evaluation
        if summary is None and opa_decision is not None:
            summary = describe_opa_evaluation(opa_decision, policy_id=self._settings.opa.policy_id)
        opa_block = summary.audit_fields() if summary is not None else None

        policy_evaluation: dict[str, Any] = {}
        quorum: dict[str, Any] = {}
        approved_at = denied_at = None
        if workflow is not None:
            if workflow.evaluation_result is not None:
                policy_evaluation = {
                    "decision": workflow.evaluation_result.decision.decision.value,
                    "explanation": workflow.evaluation_result.explanation,
                }
            if workflow.vote_record is not None:
                quorum = workflow.vote_record.to_dict()
            approved_at = workflow.approved_at.isoformat() if workflow.approved_at else None
            denied_at = workflow.denied_at.isoformat() if workflow.denied_at else None
            if not denial_reason:
                denial_reason = workflow.denial_reason
        if votes:
            quorum = {**quorum, "member_votes": [v.model_dump() for v in votes]}

        # First-class ledger slot for the system one attestation vector, read off the
        # (already-annotated) intent so every terminal path records it without
        # threading the vector through each call site.
        attestation_block: dict[str, Any] | None = None
        if isinstance(intent.metadata, dict):
            attestation_candidate = intent.metadata.get("attestation")
            if isinstance(attestation_candidate, dict):
                attestation_block = attestation_candidate

        payload: dict[str, Any] = build_intent_review_ledger_payload(
            request_type=request_type,
            intent_dict=intent.to_dict(),
            council_id=self._settings.council_id,
            agent_id=intent.agent_id,
            final_state=final_state,
            decision=decision,
            denial_reason=denial_reason,
            approved_at=approved_at,
            denied_at=denied_at,
            opa=opa_block,
            policy_evaluation=policy_evaluation,
            chairman=_dump(chairman),
            code_review=_dump(code_review),
            attestation=attestation_block,
            quorum=quorum,
            debate_rounds=[d.model_dump() for d in debate_history] if debate_history else None,
            timing=timing,
        )

        return payload

    @property
    def council(self) -> SecurityCouncil:
        return self._council

    @property
    def agents(self) -> list[CouncilMemberAgent]:
        return self._agents

    @property
    def key_manager(self) -> CouncilKeyManager | None:
        return self._key_manager

    @property
    def redis_store(self) -> RedisStore | None:
        return self._redis_store

    @property
    def authenticator(self) -> AgentAuthenticator | None:
        return self._authenticator

    def _update_intent_latency_ewma(self, total_seconds: float) -> None:
        if self._intent_latency_ewma_s is None:
            self._intent_latency_ewma_s = total_seconds
        else:
            self._intent_latency_ewma_s += 0.2 * (total_seconds - self._intent_latency_ewma_s)

    def _publish_latency(
        self,
        *,
        tool: str,
        intent_id: str,
        outcome: str,
        stages: dict[str, float],
        actors: list[dict[str, Any]],
        stage_intervals: list[dict[str, Any]] | None = None,
        timing_model: str | None = None,
        include_in_model_latency: bool = True,
    ) -> None:
        """Publish timing telemetry, optionally sampling model-overload latency.

        Model-free policy inspections set ``include_in_model_latency=False``:
        their timings remain visible without diluting model latency or seeding
        its cold-start average. Replay that runs denial screening is model work.
        Ordinary review requests retain existing sampling.
        """
        if not intent_id:
            return
        total_ms = stages.get("total")
        if total_ms is not None and include_in_model_latency:
            self._update_intent_latency_ewma(total_ms / 1000.0)
        payload: dict[str, Any] = {
            "tool": tool,
            "council_id": self.council_id,
            "intent_id": intent_id,
            "outcome": outcome,
            "stages": {k: round(v, 1) for k, v in stages.items()},
            "actors": actors,
            "limiters": [limiter.gauge() for limiter in self._limiters],
        }
        if stage_intervals is not None:
            payload["stage_intervals"] = stage_intervals
        if timing_model is not None:
            payload["timing_model"] = timing_model
        self._telemetry.publish_later(payload)

    @asynccontextmanager
    async def _record_cancelled_actor(
        self,
        actors: list[dict[str, Any]],
        *,
        role: str,
        member_id: str,
        provider: str,
    ) -> AsyncIterator[None]:
        """Record trusted call metadata when a serial review is cancelled."""
        started = time.perf_counter()
        try:
            yield
        except asyncio.CancelledError as exc:
            actors.append(
                self._actor_latency(
                    role=role,
                    member_id=member_id,
                    provider=provider,
                    duration_ms=_elapsed_ms(started),
                    status="cancelled",
                    execution=getattr(exc, "llm_execution", None),
                )
            )
            raise

    @staticmethod
    def _actor_latency(
        *,
        role: str,
        member_id: str,
        provider: str,
        duration_ms: float,
        decision: str = "",
        timing: dict[str, float] | None = None,
        status: str | None = None,
        execution: LLMExecution | None = None,
    ) -> dict[str, Any]:
        entry = {
            "role": role,
            "member_id": member_id,
            "provider": provider,
            "duration_ms": round(duration_ms, 1),
            "decision": decision,
        }
        if execution is not None:
            entry["llm_attempts"] = [attempt.model_dump() for attempt in execution.attempts]
            if execution.attempts:
                last = execution.attempts[-1]
                entry.update(
                    provider=last.provider,
                    backend=last.backend_id,
                    configured_model=last.configured_model,
                    returned_model=last.returned_model,
                )
        if timing:
            for key in (
                "queue_wait_ms",
                "inference_ms",
                "attempts",
                "input_tokens",
                "output_tokens",
            ):
                if key in timing:
                    entry[key] = timing[key]
        if status is not None:
            entry["status"] = status
        return entry

    def _overload_rejection(self) -> tuple[str, list[str]] | None:
        """Shed new council work when projected INTENT response time is past the threshold.

        Queue depth never gates by itself. An intent runs several sequential
        LLM stages, each of which is stretched by the endpoint queue factor
        (1 + waiting/max_concurrent), so a new arrival's response time is
        projected as measured intent-e2e EWMA x queue factor. Until the first
        intent completes (cold start) the per-call projection is used instead.
        The measured EWMA already includes whatever queueing existed when its
        samples ran, which makes the projection conservative under sustained
        load and self-correcting as conditions change.
        """
        routes = getattr(self, "_limiter_routes", ())
        checks = []
        if routes:
            for route in routes:
                if len(route) > 1:
                    if all(limiter.overloaded for limiter in route):
                        checks.append((route[0], True))
                else:
                    checks.append((route[0], False))
        else:
            checks = [(limiter, False) for limiter in self._limiters]
        for limiter, fallback_route in checks:
            threshold = limiter.overload_latency_threshold
            if threshold <= 0:
                continue
            intent_ewma = self._intent_latency_ewma_s
            if intent_ewma is not None and not fallback_route:
                # The measured average already reflects whatever queueing its
                # samples experienced (and most queued calls are PARALLEL
                # member fan-out, not work ahead of a new arrival), so it is
                # used as-is: never scaled by queue depth. Scaling by the
                # queue factor double-counted and shed at ~8x real latency.
                projected = intent_ewma
                basis = f"measured_intent_ewma={intent_ewma:.1f}s"
            else:
                # Cold start: no completed intent yet — fall back to the
                # single-call projection, which only trips on a pathological
                # queue (one call alone projecting past the threshold).
                projected = limiter.projected_response_seconds()
                basis = "per-call cold start"
            if projected < threshold:
                continue
            logger.warning(
                "council_overloaded council=%s waiting=%d max_concurrent=%d "
                "intent_response=%.1fs threshold=%.1fs basis=%s",
                self.council_id,
                limiter.waiting,
                limiter.max_concurrent,
                projected,
                threshold,
                basis,
            )
            error = (
                "council_overloaded: average intent response time "
                f"~{projected:.0f}s exceeds the latency threshold "
                f"({threshold:.0f}s)"
            )
            wait_seconds = max(1, round(limiter.estimated_wait_seconds()))
            return error, [
                "Authorization is temporarily unavailable. "
                f"Wait approximately {wait_seconds} seconds, then retry the same "
                "authorization request."
            ]
        return None

    def get_ledger_page(self, input_data: LedgerPageInput) -> LedgerPageOutput:
        """Return a page of ledger entries, newest first.

        This is the monitor's credential-free read path: the monitor calls
        this tool over HTTP instead of mounting ledger files or holding
        database credentials.
        """
        ledger = self._council.ledger
        chain_id = ledger.chain_id
        head_sequence = ledger.length() - 1
        if head_sequence < 0:
            return LedgerPageOutput(council_id=self.council_id, chain_id=chain_id)

        start = (
            head_sequence if input_data.cursor is None else min(input_data.cursor, head_sequence)
        )
        # One read for the page. Fetching entry by entry cost a query each, and
        # a dashboard page is a hundred or more.
        page = ledger.get_descending(start, input_data.limit)
        next_sequence = page[-1].sequence - 1 if page else -1
        return LedgerPageOutput(
            council_id=self.council_id,
            chain_id=chain_id,
            head_sequence=head_sequence,
            entries=[entry.to_dict() for entry in page],
            next_cursor=next_sequence if next_sequence >= 0 else None,
        )

    def get_ledger_entry(self, input_data: LedgerEntryInput) -> LedgerEntryOutput:
        """Return one ledger entry by sequence."""
        ledger = self._council.ledger
        entry = ledger.get(input_data.sequence)
        return LedgerEntryOutput(
            council_id=self.council_id,
            chain_id=ledger.chain_id,
            found=entry is not None,
            entry=entry.to_dict() if entry is not None else None,
        )

    def get_public_key(self) -> PublicKeyOutput:
        """Return the council's public key info."""
        signer = self._active_signer()
        if signer is None:
            return PublicKeyOutput(error="Council signer not initialized")
        try:
            return PublicKeyOutput(
                council_id=self.council_id,
                public_key_hex=signer.public_key_bytes().hex(),
                fingerprint=signer.fingerprint(),
                key_id=signer.key_id,
            )
        except Exception as e:
            return PublicKeyOutput(error=str(e))

    async def propose_intent(
        self,
        input_data: ProposeIntentInput,
        enable_debate: bool = False,
        max_debate_rounds: int = 1,
    ) -> ProposeIntentOutput:
        return await self._run_workflow_request(
            self._propose_intent(input_data, enable_debate, max_debate_rounds), "propose"
        )

    async def authorize(
        self,
        input_data: AuthorizeInput,
        enable_debate: bool = False,
        max_debate_rounds: int = 1,
    ) -> AuthorizeOutput:
        result = await self._run_workflow_request(
            self._authorize(input_data, enable_debate, max_debate_rounds), "authorize"
        )
        if result.writ and WritFactory.writ_expired(result.writ):
            # The mint checked the window before the request's final snapshot
            # flush, and that flush can outlast what was left of it. The review
            # stays recorded; the writ, already expired, is withheld.
            result = AuthorizeOutput(
                api_version=result.api_version,
                council_id=result.council_id,
                status="error",
                decision_id=result.decision_id,
                opa_evaluation=result.opa_evaluation,
                error=(
                    "Writ expired while the request was being completed; "
                    "no writ issued. Retry the request."
                ),
                council_members=result.council_members,
                chairman=result.chairman,
                code_review=result.code_review,
            )
        from nomos.nat.delivery_trace import observe_authorize_output

        observe_authorize_output(result)
        return result

    async def _propose_intent(
        self,
        input_data: ProposeIntentInput,
        enable_debate: bool = False,
        max_debate_rounds: int = 1,
    ) -> ProposeIntentOutput:
        """Submit an intent, run LLM evaluations, and collect votes."""
        tool = "council_propose_intent"
        self._ensure_loop_lag_monitor()
        stages: dict[str, float] = {}
        actors: list[dict[str, Any]] = []
        stage_intervals: list[dict[str, Any]] = []
        timing_model: str | None = None
        total_start = time.perf_counter()
        stage_start = time.perf_counter()
        if input_data.api_version == API_VERSION_V2 and not input_data.council_id:
            _stage(stages, tool, "total", total_start)
            return ProposeIntentOutput(
                api_version=input_data.api_version,
                council_id="",
                success=False,
                error="council_id is required for v2 council API calls",
            )
        effective_council_id = input_data.council_id or self.council_id
        metadata_error = self._validate_request_metadata(
            input_data.api_version,
            effective_council_id,
        )
        if metadata_error:
            _stage(stages, tool, "total", total_start)
            return ProposeIntentOutput(
                api_version=input_data.api_version,
                council_id=effective_council_id,
                success=False,
                error=metadata_error,
            )
        input_data = input_data.model_copy(update={"council_id": effective_council_id})
        try:
            agent_identity, auth_error = await self._resolve_pre_intent_agent(
                input_data.agent_id,
                input_data.auth_token,
            )
        except DependencyUnavailableError as exc:
            _stage(stages, tool, "auth", stage_start)
            _stage(stages, tool, "total", total_start)
            return ProposeIntentOutput(
                api_version=input_data.api_version,
                council_id=effective_council_id,
                success=False,
                error=str(exc),
                error_code="dependency_unavailable",
                retryable=True,
            )
        _stage(stages, tool, "auth", stage_start)
        if auth_error:
            _stage(stages, tool, "total", total_start)
            return ProposeIntentOutput(
                api_version=input_data.api_version,
                council_id=effective_council_id,
                success=False,
                error=auth_error,
            )

        overload = self._overload_rejection()
        if overload is not None:
            error, _guidance = overload
            _stage(stages, tool, "total", total_start)
            return ProposeIntentOutput(
                api_version=input_data.api_version,
                council_id=effective_council_id,
                success=False,
                error=error,
                retryable=True,
            )

        agent_id = agent_identity.agent_id if agent_identity else input_data.agent_id

        stage_start = time.perf_counter()
        (
            input_data,
            certified_evidence_metadata,
            certified_evidence_rendered,
            evidence_error,
        ) = await self._prepare_request_evidence(
            input_data,
            agent_id=agent_id,
            council_id=effective_council_id,
        )
        _stage(stages, tool, "evidence", stage_start)
        if evidence_error:
            _stage(stages, tool, "total", total_start)
            return ProposeIntentOutput(
                api_version=input_data.api_version,
                council_id=effective_council_id,
                success=False,
                error=evidence_error,
            )

        stage_start = time.perf_counter()
        # Register agent if not already known
        self._council.register_agent(agent_id, AgentRole.APPLICATION)

        # Build intent kwargs. action_type is no longer agent-supplied — the
        # Intent model defaults it, and the command-based categorizer is the
        # primary signal for required permissions.
        intent_kwargs = self._build_propose_intent_kwargs(input_data, agent_id)
        if certified_evidence_metadata:
            intent_kwargs["metadata"] = {"certified_evidence": certified_evidence_metadata}
        if certified_evidence_rendered:
            intent_kwargs["certified_evidence_rendered"] = certified_evidence_rendered

        try:
            intent = Intent.create(**intent_kwargs)
        except Exception as e:
            _stage(stages, tool, "intent_build", stage_start)
            _stage(stages, tool, "total", total_start)
            return ProposeIntentOutput(
                api_version=input_data.api_version,
                council_id=effective_council_id,
                success=False,
                error=f"Invalid intent: {e}",
            )
        _stage(stages, tool, "intent_build", stage_start, intent_id=intent.intent_id)

        stage_start = time.perf_counter()
        agent_permissions = agent_identity.permissions if agent_identity else set()
        agent_councils = agent_identity.councils if agent_identity else set()
        required_perms = {p.value for p in categorize_intent(intent)}
        opa_decision = await self._evaluate_opa_filter(
            intent,
            request_type="propose_intent",
            authenticated=agent_identity is not None,
            agent_permissions=agent_permissions,
            agent_councils=agent_councils,
            required_permissions=required_perms,
        )
        _stage(stages, tool, "opa", stage_start, intent_id=intent.intent_id)
        intent._opa_evaluation = describe_opa_evaluation(
            opa_decision, policy_id=self._settings.opa.policy_id
        )
        screening_config = self._settings.system_one.screening
        opa_asks = (
            opa_decision is not None
            and opa_decision.decision == "requires_human_approval"
            and opa_decision.evaluation_state == "evaluated"
        )
        if screening_config.enabled and (opa_decision is None or opa_decision.allow or opa_asks):
            intent, _, screening = await self._run_system_one_screening(intent)
            if screening.enforced_decision != "continue":
                reason = await self._record_screening_outcome(
                    intent,
                    screening,
                    request_type="propose",
                    opa_decision=opa_decision,
                    stages=stages,
                )
                _stage(stages, tool, "total", total_start, intent_id=intent.intent_id)
                self._publish_latency(
                    tool=tool,
                    intent_id=intent.intent_id,
                    outcome=screening.enforced_decision,
                    stages=stages,
                    actors=actors,
                )
                return ProposeIntentOutput(
                    opa_evaluation=intent._opa_evaluation,
                    api_version=input_data.api_version,
                    council_id=effective_council_id,
                    success=False,
                    intent_id=intent.intent_id,
                    state=screening.enforced_decision,
                    error=reason,
                    requires_approval=screening.enforced_decision == "requires_human_approval",
                )
        if opa_decision is not None and not opa_decision.allow:
            await self._record_consolidated_review(
                intent,
                stages=stages,
                request_type="propose",
                final_state=WorkflowState.DENIED.value,
                decision="deny",
                opa_decision=opa_decision,
                denial_reason=self._opa_denial_error(opa_decision),
            )
            _stage(stages, tool, "total", total_start, intent_id=intent.intent_id)
            self._publish_latency(
                tool=tool,
                intent_id=intent.intent_id,
                outcome="denied",
                stages=stages,
                actors=actors,
            )
            return ProposeIntentOutput(
                opa_evaluation=intent._opa_evaluation,
                api_version=input_data.api_version,
                council_id=effective_council_id,
                success=True,
                intent_id=intent.intent_id,
                state=WorkflowState.DENIED.value,
                error=self._opa_denial_error(opa_decision),
            )

        # System one (member zero): after OPA, before council. propose_intent mints no
        # writ, so there is no fast path here; the vector feeds the chairman.
        if not screening_config.enabled:
            intent, _attestation_vector = await self._run_pre_council_filter(intent)

        stage_start = time.perf_counter()
        code_review_was_run = bool(intent.packaged_files and self._code_reviewer is not None)
        async with self._record_cancelled_actor(
            actors,
            role="code_review",
            member_id="code-review",
            provider=self._code_reviewer.provider_name if self._code_reviewer else "",
        ):
            intent, code_review_vote = await self._run_code_review(intent)
        code_review_ms = _stage(
            stages, tool, "code_review", stage_start, intent_id=intent.intent_id
        )
        if code_review_was_run and code_review_vote is not None and self._code_reviewer is not None:
            actors.append(
                self._actor_latency(
                    role="code_review",
                    member_id=self._code_reviewer.member_id,
                    provider=self._code_reviewer.provider_name,
                    duration_ms=code_review_ms,
                    decision=""
                    if isinstance(code_review_vote, ReviewFailure)
                    else code_review_vote.decision,
                    status="error" if isinstance(code_review_vote, ReviewFailure) else None,
                    timing=getattr(code_review_vote, "timing", None),
                    execution=getattr(code_review_vote, "execution", None),
                )
            )
        if isinstance(code_review_vote, ReviewFailure):
            (
                (denied_workflow, submission_error),
                cancelled,
            ) = await self._check_native_policy_after_review_failure(intent)
            final_state = (
                WorkflowState.DENIED if denied_workflow is not None else WorkflowState.FAILED
            )
            if submission_error is None:
                await self._record_consolidated_review(
                    intent,
                    request_type="propose",
                    final_state=final_state.value,
                    decision="deny" if denied_workflow is not None else "aborted",
                    workflow=denied_workflow,
                    opa_decision=opa_decision,
                    denial_reason="" if denied_workflow is not None else _REVIEW_FAILED_MESSAGE,
                    timing=self._review_timing(stages, actors, stage_intervals, timing_model),
                )
            _stage(stages, tool, "total", total_start, intent_id=intent.intent_id)
            self._publish_latency(
                tool=tool,
                intent_id=intent.intent_id,
                outcome="denied" if denied_workflow is not None else "error",
                stages=stages,
                actors=actors,
            )
            if cancelled:
                raise asyncio.CancelledError
            return ProposeIntentOutput(
                opa_evaluation=intent._opa_evaluation,
                api_version=input_data.api_version,
                council_id=effective_council_id,
                success=False,
                intent_id=intent.intent_id,
                state=final_state.value if submission_error is None else "",
                error_code="review_failed"
                if denied_workflow is None and submission_error is None
                else None,
                error=(
                    f"Intent denied: {denied_workflow.denial_reason}"
                    if denied_workflow is not None
                    else submission_error or _REVIEW_FAILED_MESSAGE
                ),
            )

        parallel_enabled = bool(
            self._chairman and self._settings.chairman.parallel_member_evaluation
        )
        initial_round = MemberReviewRound([])
        initial_workflow: IntentWorkflow | None = None
        initial_review_succeeded = True
        deferred_cancellation = False

        # Chairman decides threshold (if configured)
        chairman_decision = None
        chairman_info = None
        if parallel_enabled:
            timing_model = "overlapping"
            preflight_started = time.perf_counter()
            preflight_result = await self._preflight_intent(intent)
            preflight_ms = _stage(
                stages, tool, "preflight", preflight_started, intent_id=intent.intent_id
            )
            stage_intervals.append(
                self._stage_interval(
                    name="preflight",
                    start=preflight_started,
                    total_start=total_start,
                    duration_ms=preflight_ms,
                )
            )
            if not preflight_result.success or preflight_result.preflight is None:
                _stage(stages, tool, "total", total_start, intent_id=intent.intent_id)
                self._publish_latency(
                    tool=tool,
                    intent_id=intent.intent_id,
                    outcome="error",
                    stages=stages,
                    actors=actors,
                    stage_intervals=stage_intervals,
                    timing_model=timing_model,
                )
                return ProposeIntentOutput(
                    opa_evaluation=intent._opa_evaluation,
                    api_version=input_data.api_version,
                    council_id=effective_council_id,
                    success=False,
                    intent_id=intent.intent_id,
                    error=preflight_result.error or "Council preflight failed",
                    code_review=code_review_vote,
                )

            preflight = preflight_result.preflight
            if preflight.policy_evaluation.decision.decision == DecisionType.DENY:
                commit_started = time.perf_counter()
                try:
                    (
                        result,
                        _,
                        _,
                        _,
                        submit_ms,
                        tally_ms,
                        deferred_cancellation,
                    ) = await self._commit_parallel_initial_review(
                        intent,
                        preflight,
                        [],
                        review_threshold=None,
                        enable_debate=False,
                        request_type="propose",
                    )
                except BaseException:
                    # Any exit before submit_intent consumes the reservation must
                    # give the pending slot back, including BaseException kinds
                    # that are neither CancelledError nor Exception.
                    await self._release_preflight_safely(preflight)
                    raise
                stages["submit"] = submit_ms
                stages["tally"] = tally_ms
                stage_intervals.append(
                    self._stage_interval(
                        name="submit",
                        start=commit_started,
                        total_start=total_start,
                        duration_ms=submit_ms,
                    )
                )
            else:
                try:
                    chairman_decision, evaluations = await self._run_parallel_initial_calls(
                        intent,
                        lambda: self._chairman.decide_threshold(intent),  # type: ignore[union-attr]
                        lambda _decision: True,
                        total_start=total_start,
                        stages=stages,
                        stage_intervals=stage_intervals,
                        actors=actors,
                    )
                except asyncio.CancelledError:
                    await self._release_preflight_safely(preflight)
                    raise
                except Exception:
                    await self._release_preflight_safely(preflight)
                    _stage(stages, tool, "total", total_start, intent_id=intent.intent_id)
                    self._publish_latency(
                        tool=tool,
                        intent_id=intent.intent_id,
                        outcome="error",
                        stages=stages,
                        actors=actors,
                        stage_intervals=stage_intervals,
                        timing_model=timing_model,
                    )
                    return ProposeIntentOutput(
                        opa_evaluation=intent._opa_evaluation,
                        api_version=input_data.api_version,
                        council_id=effective_council_id,
                        success=False,
                        intent_id=intent.intent_id,
                        error="Chairman evaluation failed",
                        code_review=code_review_vote,
                    )

                if evaluations is None:
                    await self._release_preflight_safely(preflight)
                    _stage(stages, tool, "total", total_start, intent_id=intent.intent_id)
                    self._publish_latency(
                        tool=tool,
                        intent_id=intent.intent_id,
                        outcome="error",
                        stages=stages,
                        actors=actors,
                        stage_intervals=stage_intervals,
                        timing_model=timing_model,
                    )
                    return ProposeIntentOutput(
                        opa_evaluation=intent._opa_evaluation,
                        api_version=input_data.api_version,
                        council_id=effective_council_id,
                        success=False,
                        intent_id=intent.intent_id,
                        error="Council review produced no member evaluations",
                        code_review=code_review_vote,
                    )
                chairman_info = ChairmanInfo(
                    threshold=chairman_decision.threshold,
                    reasoning=chairman_decision.reasoning,
                    risk_level=chairman_decision.risk_level,
                )
                commit_started = time.perf_counter()
                try:
                    (
                        result,
                        initial_round,
                        initial_workflow,
                        initial_review_succeeded,
                        submit_ms,
                        tally_ms,
                        deferred_cancellation,
                    ) = await self._commit_parallel_initial_review(
                        intent,
                        preflight,
                        evaluations,
                        review_threshold=chairman_decision.threshold,
                        enable_debate=enable_debate,
                        request_type="propose",
                    )
                except BaseException:
                    # Any exit before submit_intent consumes the reservation must
                    # give the pending slot back, including BaseException kinds
                    # that are neither CancelledError nor Exception.
                    await self._release_preflight_safely(preflight)
                    raise
                stages["submit"] = submit_ms
                stages["tally"] = tally_ms
                stage_intervals.extend(
                    [
                        self._stage_interval(
                            name="submit",
                            start=commit_started,
                            total_start=total_start,
                            duration_ms=submit_ms,
                        ),
                        self._stage_interval(
                            name="tally",
                            start=commit_started + (submit_ms / 1000),
                            total_start=total_start,
                            duration_ms=tally_ms,
                        ),
                    ]
                )
        elif self._chairman:
            stage_start = time.perf_counter()
            async with self._record_cancelled_actor(
                actors,
                role="chairman",
                member_id="chairman",
                provider=self._chairman.provider_name,
            ):
                chairman_decision = await self._chairman.decide_threshold(intent)
            chairman_ms = _stage(stages, tool, "chairman", stage_start, intent_id=intent.intent_id)
            actors.append(
                self._actor_latency(
                    role="chairman",
                    member_id="chairman",
                    provider=self._chairman.provider_name,
                    duration_ms=chairman_ms,
                    decision=chairman_decision.threshold,
                    timing=getattr(chairman_decision, "timing", None),
                    execution=getattr(chairman_decision, "execution", None),
                )
            )
            chairman_info = ChairmanInfo(
                threshold=chairman_decision.threshold,
                reasoning=chairman_decision.reasoning,
                risk_level=chairman_decision.risk_level,
            )

        if not parallel_enabled:
            stage_start = time.perf_counter()
            # Pure policy/state transition; durable snapshots run separately.
            result = self._submit_intent(
                intent,
                review_threshold=chairman_decision.threshold if chairman_decision else None,
            )
            _stage(stages, tool, "submit", stage_start, intent_id=intent.intent_id)

        if not result.success:
            # Policy DENY is a final review outcome → one consolidated record.
            # A submission error (missing justification, max-pending) is not an
            # accepted-and-reviewed intent → no audit entry.
            if result.workflow is not None and result.workflow.state == WorkflowState.DENIED:
                await self._record_consolidated_review(
                    intent,
                    stages=stages,
                    request_type="propose",
                    final_state=result.workflow.state.value,
                    decision="deny",
                    workflow=result.workflow,
                    opa_decision=opa_decision,
                    # A deterministic policy denial owns this outcome.  The
                    # legacy path may already have called the chairman, but its
                    # result did not participate and cannot exist on the
                    # required zero-LLM parallel short circuit.
                    chairman=None,
                    code_review=code_review_vote,
                )
            _stage(stages, tool, "total", total_start, intent_id=intent.intent_id)
            self._publish_latency(
                tool=tool,
                intent_id=intent.intent_id,
                outcome="error",
                stages=stages,
                actors=actors,
                stage_intervals=stage_intervals or None,
                timing_model=timing_model,
            )
            if deferred_cancellation:
                raise asyncio.CancelledError
            return ProposeIntentOutput(
                opa_evaluation=intent._opa_evaluation,
                api_version=input_data.api_version,
                council_id=effective_council_id,
                success=False,
                intent_id=intent.intent_id,
                state=result.workflow.state.value if result.workflow else "",
                error=result.error or "",
                code_review=code_review_vote,
            )

        if parallel_enabled:
            review_continuation_started = time.perf_counter()
            if not initial_review_succeeded or (
                initial_workflow is not None
                and initial_workflow.state != WorkflowState.AWAITING_APPROVAL
            ):
                votes = initial_round.votes
                review_succeeded = initial_review_succeeded
                debate_history = [DebateRound(round_number=0, votes=list(votes))]
                debate_rounds_completed = 0
                reviewed_workflow = initial_workflow
            else:
                continuation, continuation_cancelled = await self._shield_and_drain(
                    asyncio.create_task(
                        self._continue_review_outcome(
                            intent,
                            initial_round,
                            initial_workflow,
                            review_succeeded=initial_review_succeeded,
                            enable_debate=enable_debate,
                            max_debate_rounds=max_debate_rounds,
                            actor_timings=actors,
                        )
                    )
                )
                (
                    votes,
                    debate_history,
                    debate_rounds_completed,
                    reviewed_workflow,
                    review_succeeded,
                ) = continuation
                deferred_cancellation = deferred_cancellation or continuation_cancelled
            stages["review_collect"] = stages.get("member_evaluation", 0.0) + _elapsed_ms(
                review_continuation_started
            )
        else:
            stage_start = time.perf_counter()
            (
                votes,
                debate_history,
                debate_rounds_completed,
                reviewed_workflow,
                review_succeeded,
            ) = await self._collect_review_outcome(
                intent,
                workflow=result.workflow,
                enable_debate=enable_debate,
                max_debate_rounds=max_debate_rounds,
                actor_timings=actors,
            )
            _stage(stages, tool, "review_collect", stage_start, intent_id=intent.intent_id)
        review_succeeded = review_succeeded and not self._review_expired_before_decision(
            reviewed_workflow
        )
        state = reviewed_workflow.state if reviewed_workflow is not None else WorkflowState.FAILED
        if not review_succeeded and state != WorkflowState.EXPIRED:
            state = WorkflowState.FAILED
        state_value = state.value if state else "unknown"

        if state in _REVIEW_DECISIONS:
            await self._record_consolidated_review(
                intent,
                stages=stages,
                request_type="propose",
                final_state=state_value,
                decision=_REVIEW_DECISIONS[state],
                workflow=reviewed_workflow,
                opa_decision=opa_decision,
                votes=votes,
                chairman=chairman_info,
                code_review=code_review_vote,
                debate_history=debate_history,
                denial_reason=(
                    _REVIEW_FAILED_MESSAGE
                    if state == WorkflowState.FAILED
                    else _EXPIRED_REVIEW_REASON
                    if state == WorkflowState.EXPIRED
                    else ""
                ),
                timing=self._review_timing(stages, actors, stage_intervals, timing_model),
            )
        _stage(stages, tool, "total", total_start, intent_id=intent.intent_id)
        self._publish_latency(
            tool=tool,
            intent_id=intent.intent_id,
            outcome="error" if not review_succeeded else state_value,
            stages=stages,
            actors=actors,
            stage_intervals=stage_intervals or None,
            timing_model=timing_model,
        )
        if deferred_cancellation:
            raise asyncio.CancelledError
        return ProposeIntentOutput(
            opa_evaluation=intent._opa_evaluation,
            api_version=input_data.api_version,
            council_id=effective_council_id,
            success=review_succeeded,
            error_code="review_failed" if not review_succeeded else None,
            error=_REVIEW_FAILED_MESSAGE if not review_succeeded else "",
            intent_id=intent.intent_id,
            state=state_value if review_succeeded else WorkflowState.FAILED.value,
            requires_approval=state == WorkflowState.AWAITING_APPROVAL,
            council_members=votes,
            chairman=chairman_info,
            code_review=code_review_vote,
            debate_rounds=debate_rounds_completed,
            debate_history=debate_history,
        )

    async def _evaluate_with_agents(
        self,
        intent: Intent,
        *,
        finalize: bool = True,
        actor_timings: list[dict[str, Any]] | None = None,
    ) -> list[MemberVote]:
        """Compatibility wrapper that evaluates members and immediately records votes."""
        evaluations = await self._evaluate_agents(intent, actor_timings=actor_timings)
        review_round = self._record_agent_votes(intent, evaluations)
        if finalize:
            self._finalize_review_round(intent, review_round, None, allow_debate=False)
        return review_round.votes

    async def _evaluate_agents(
        self,
        intent: Intent,
        *,
        actor_timings: list[dict[str, Any]] | None = None,
        role: str = "council_member",
        evaluate: Callable[[CouncilMemberAgent], Awaitable[IntentEvaluation | ReviewFailure]]
        | None = None,
    ) -> list[PendingMemberEvaluation]:
        """Evaluate members concurrently without creating workflows or casting votes."""

        async def _evaluate_one(agent: CouncilMemberAgent) -> PendingMemberEvaluation:
            started = time.perf_counter()
            outcome: IntentEvaluation | ReviewFailure | None
            try:
                outcome = await evaluate(agent) if evaluate else await agent.evaluate_intent(intent)
            except asyncio.CancelledError as exc:
                if actor_timings is not None:
                    actor_timings.append(
                        self._actor_latency(
                            role=role,
                            member_id=agent.member_id,
                            provider=agent.provider_name,
                            duration_ms=_elapsed_ms(started),
                            status="cancelled",
                            execution=getattr(exc, "llm_execution", None),
                        )
                    )
                raise
            except Exception:
                outcome = None

            evaluation = (
                outcome
                if isinstance(outcome, IntentEvaluation) and outcome.decision in ("approve", "deny")
                else None
            )
            if actor_timings is not None:
                actor_timings.append(
                    self._actor_latency(
                        role=role,
                        member_id=agent.member_id,
                        provider=agent.provider_name,
                        duration_ms=_elapsed_ms(started),
                        decision=evaluation.decision if evaluation else "",
                        status="error" if evaluation is None else None,
                        timing=getattr(outcome, "timing", None),
                        execution=getattr(outcome, "execution", None),
                    )
                )
            return PendingMemberEvaluation(agent=agent, evaluation=evaluation)

        tasks = [asyncio.create_task(_evaluate_one(agent)) for agent in self._agents]
        try:
            return list(await asyncio.gather(*tasks))
        except (asyncio.CancelledError, Exception):
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

    def _record_agent_votes(
        self,
        intent: Intent,
        evaluations: list[PendingMemberEvaluation],
    ) -> MemberReviewRound:
        """Cast buffered member evaluations in configured member order."""
        votes: list[MemberVote] = []
        for pending in evaluations:
            agent = pending.agent
            eval_result = pending.evaluation
            if eval_result is None:
                continue
            # Cast the vote in the council
            vote_result = self._council.cast_member_vote(
                intent.intent_id,
                agent.member_id,
                VoteType.APPROVE if eval_result.decision == "approve" else VoteType.DENY,
                reason=eval_result.reasoning,
                finalize=False,
            )
            if not vote_result.success:
                logger.warning(
                    "Vote cast failed for %s on %s: %s",
                    agent.member_id,
                    intent.intent_id,
                    vote_result.error,
                )
                continue

            votes.append(
                MemberVote(
                    member_id=agent.member_id,
                    display_name=agent.display_name,
                    decision=eval_result.decision,
                    reasoning=eval_result.reasoning,
                    risk_concerns=eval_result.risk_concerns,
                    conditions=eval_result.conditions,
                    execution=eval_result.execution,
                    timing=eval_result.timing,
                    guidance=eval_result.guidance,
                )
            )

        return MemberReviewRound(votes, len(votes) == len(evaluations))

    @staticmethod
    def _all_agree(votes: list[MemberVote]) -> bool:
        """Check if all votes agree (all approve or all deny).

        Returns False for an empty list — no votes cast is not consensus.
        The debate loop guards against empty lists via ``if votes and not _all_agree(votes)``,
        so returning False here is safe and prevents a future fast-path
        "if unanimous, approve" from incorrectly approving when all members failed.
        """
        if not votes:
            return False
        decisions = {v.decision for v in votes}
        return len(decisions) == 1

    @staticmethod
    def _votes_to_dicts(votes: list[MemberVote]) -> list[dict[str, Any]]:
        """Convert MemberVote list to dicts for format_debate_context()."""
        return [
            {
                "member_id": v.member_id,
                "display_name": v.display_name,
                "decision": v.decision,
                "reasoning": v.reasoning,
                "risk_concerns": v.risk_concerns,
            }
            for v in votes
        ]

    async def _run_debate_round(
        self,
        intent: Intent,
        previous_votes: list[MemberVote],
        round_number: int,
        *,
        actor_timings: list[dict[str, Any]] | None = None,
    ) -> MemberReviewRound:
        """Run a debate round where each member re-evaluates using its own backend.

        Each agent receives the debate context (all members' previous
        positions) and re-evaluates the intent in parallel, using the same
        LLM it used for the initial evaluation to preserve model diversity.
        """
        vote_dicts = self._votes_to_dicts(previous_votes)
        previous_decisions = {v.member_id: v.decision for v in previous_votes}

        evaluations = await self._evaluate_agents(
            intent,
            role=f"council_member_debate_{round_number}",
            evaluate=lambda agent: agent.debate_evaluate(
                intent, format_debate_context(vote_dicts, agent.member_id, round_number)
            ),
            actor_timings=actor_timings,
        )

        new_votes: list[MemberVote] = []
        for pending in evaluations:
            agent, eval_result = pending.agent, pending.evaluation
            if eval_result is None:
                continue

            changed = (
                agent.member_id in previous_decisions
                and previous_decisions[agent.member_id] != eval_result.decision
            )

            # Record the revised vote in the council and ledger
            vote_result = self._council.revise_vote(
                intent.intent_id,
                agent.member_id,
                vote_type_str=eval_result.decision,
                reason=eval_result.reasoning,
                debate_round=round_number,
                finalize=False,
            )
            if not vote_result.success:
                logger.warning(
                    "Debate vote failed for %s on %s: %s",
                    agent.member_id,
                    intent.intent_id,
                    vote_result.error,
                )
                continue

            new_votes.append(
                MemberVote(
                    member_id=agent.member_id,
                    display_name=agent.display_name,
                    decision=eval_result.decision,
                    reasoning=eval_result.reasoning,
                    risk_concerns=eval_result.risk_concerns,
                    conditions=eval_result.conditions,
                    execution=eval_result.execution,
                    timing=eval_result.timing,
                    guidance=eval_result.guidance,
                    changed_vote=changed,
                )
            )

        return MemberReviewRound(new_votes, len(new_votes) == len(evaluations))

    async def check_intent_status_async(self, input_data: IntentStatusInput) -> IntentStatusOutput:
        read_error = ""
        workflow = self._council.get_workflow(input_data.intent_id)
        if workflow is None and self._workflow_store is not None:
            try:
                data = await self._workflow_runtime.read("get_workflow", input_data.intent_id)
            except Exception:
                data = None
                read_error = "Workflow status temporarily unavailable"
                logger.warning("Workflow status read failed")
            # A local transition during the I/O always wins over the loaded row.
            workflow = self._council.get_workflow(input_data.intent_id)
            if workflow is None and data is not None:
                workflow = IntentWorkflow.from_durable_dict(data)
                expiry = self._council._workflow_expiry(workflow)
                if (
                    workflow.state in (WorkflowState.APPROVED, WorkflowState.AWAITING_APPROVAL)
                    and expiry is not None
                    and self._council._clock.now() >= expiry
                ):
                    workflow.transition_to(WorkflowState.EXPIRED)
        if workflow is None:
            return IntentStatusOutput(
                found=False, intent_id=input_data.intent_id, error=read_error or "Intent not found"
            )
        return IntentStatusOutput(
            found=True,
            intent_id=input_data.intent_id,
            state=workflow.state.value,
            decision=(
                workflow.evaluation_result.decision.decision.value
                if workflow.evaluation_result
                else ""
            ),
        )

    async def get_pending_approvals_async(self) -> PendingApprovalsOutput:
        loaded: list[dict[str, Any]] = []
        read_error = ""
        limit = min(self._settings.max_pending_intents, 10000)
        if self._workflow_store is not None:
            try:
                loaded = (
                    await self._workflow_runtime.read(
                        "list_workflows_by_state",
                        [WorkflowState.AWAITING_APPROVAL.value],
                        limit=limit + 1,
                    )
                    or []
                )
            except Exception:
                read_error = "Shared pending status temporarily unavailable"
                logger.warning("Pending workflow status read failed")
        has_more = len(loaded) > limit
        by_id = {
            data["intent"]["intent_id"]: IntentWorkflow.from_durable_dict(data)
            for data in loaded[:limit]
        }
        # Owner state wins, including a local transition out of awaiting approval.
        self._council.maintain_local_workflows()
        by_id.update(self._council._workflows)
        now = self._council._clock.now()
        intents = []
        for wf in by_id.values():
            expiry = self._council._workflow_expiry(wf)
            if wf.state != WorkflowState.AWAITING_APPROVAL or (expiry and now >= expiry):
                continue
            intents.append(
                {
                    "intent_id": wf.intent_id,
                    "agent_id": wf.intent.agent_id,
                    "council_id": wf.intent.council_id,
                    "action_type": wf.intent.action_type,
                    "description": wf.intent.description,
                }
            )
        # The limit covers the merged list: reviews held here are not in the
        # shared read's count.
        has_more = has_more or len(intents) > limit
        intents = intents[:limit]
        return PendingApprovalsOutput(
            council_id=self.council_id,
            count=len(intents),
            intents=intents,
            has_more=has_more,
            error=read_error,
        )

    def check_intent_status(self, input_data: IntentStatusInput) -> IntentStatusOutput:
        """Check the current status of an intent."""
        workflow = self._council.get_workflow(input_data.intent_id)
        if workflow is None:
            return IntentStatusOutput(
                found=False,
                intent_id=input_data.intent_id,
                error="Intent not found",
            )

        decision = ""
        if workflow.evaluation_result:
            decision = workflow.evaluation_result.decision.decision.value

        return IntentStatusOutput(
            found=True,
            intent_id=input_data.intent_id,
            state=workflow.state.value,
            decision=decision,
        )

    def get_pending_approvals(self) -> PendingApprovalsOutput:
        """List all intents currently awaiting approval."""
        pending = self._council.get_pending_approvals()
        intents = []
        for wf in pending:
            intents.append(
                {
                    "intent_id": wf.intent.intent_id,
                    "agent_id": wf.intent.agent_id,
                    "council_id": wf.intent.council_id,
                    "action_type": wf.intent.action_type,
                    "description": wf.intent.description,
                }
            )
        return PendingApprovalsOutput(
            council_id=self.council_id,
            count=len(intents),
            intents=intents,
        )

    async def _authorize(
        self,
        input_data: AuthorizeInput,
        enable_debate: bool = False,
        max_debate_rounds: int = 1,
    ) -> AuthorizeOutput:
        """
        Full authorization flow: authenticate → categorize → pre-auth → evaluate → mint writ.

        1. Authenticate agent (if Redis configured)
        2. Build Intent from request
        3. Categorize intent → required permissions
        4. Chairman pre-auth (permission gate + risk assessment)
        5. If not authorized → return denial with missing permissions
        6. Members evaluate in parallel
        6b. Debate rounds (if enabled and not unanimous)
        7. Apply threshold
        8. If approved → mint writ → return serialized writ blob
        9. If denied → return denial with guidance
        """
        tool = "council_authorize"
        self._ensure_loop_lag_monitor()
        stages: dict[str, float] = {}
        actors: list[dict[str, Any]] = []
        stage_intervals: list[dict[str, Any]] = []
        timing_model: str | None = None
        total_start = time.perf_counter()
        stage_start = time.perf_counter()
        if input_data.api_version == API_VERSION_V2 and not input_data.council_id:
            _stage(stages, tool, "total", total_start)
            return AuthorizeOutput(
                api_version=input_data.api_version,
                council_id="",
                status="error",
                error="council_id is required for v2 council API calls",
            )
        effective_council_id = input_data.council_id or self.council_id
        metadata_error = self._validate_request_metadata(
            input_data.api_version,
            effective_council_id,
        )
        if metadata_error:
            _stage(stages, tool, "total", total_start)
            return AuthorizeOutput(
                api_version=input_data.api_version,
                council_id=effective_council_id,
                status="error",
                error=metadata_error,
            )
        input_data = input_data.model_copy(update={"council_id": effective_council_id})
        try:
            agent_identity, auth_error = await self._resolve_pre_intent_agent(
                input_data.agent_id,
                input_data.auth_token,
            )
        except DependencyUnavailableError as exc:
            _stage(stages, tool, "auth", stage_start)
            _stage(stages, tool, "total", total_start)
            return AuthorizeOutput(
                api_version=input_data.api_version,
                council_id=effective_council_id,
                status="error",
                error=str(exc),
                error_code="dependency_unavailable",
                retryable=True,
            )
        _stage(stages, tool, "auth", stage_start)
        if auth_error:
            _stage(stages, tool, "total", total_start)
            return AuthorizeOutput(
                api_version=input_data.api_version,
                council_id=effective_council_id,
                status="error",
                error=auth_error,
            )

        # Inspections promise account-attributed policy results even when ordinary
        # development requests may be anonymous. Reject before building an Intent
        # or recording a policy review under an unverified caller-supplied ID.
        if input_data.policy_only and agent_identity is None:
            _stage(stages, tool, "total", total_start)
            return AuthorizeOutput(
                api_version=input_data.api_version,
                council_id=effective_council_id,
                status="error",
                error="Policy inspection requires a valid Council account token.",
                error_code="authentication_required",
            )

        trusted_runtime, runtime_error = self._trusted_runtime_context(input_data, agent_identity)
        if runtime_error:
            _stage(stages, tool, "total", total_start)
            return AuthorizeOutput(
                api_version=input_data.api_version,
                council_id=effective_council_id,
                status="error",
                error=runtime_error,
                error_code="untrusted_runtime_context",
            )

        # Enforced screening needs model capacity to complete a policy inspection.
        # Ordinary authorization also needs model capacity for its Council review.
        screening_settings = self._settings.system_one.screening
        needs_model = not input_data.policy_only or (
            screening_settings.enabled
            and bool(selected_screening_rules(screening_settings, policy_only=True))
        )
        overload = self._overload_rejection() if needs_model else None
        skip_overloaded_shadow = (
            overload is not None and input_data.policy_only and screening_settings.mode == "shadow"
        )
        if overload is not None and not skip_overloaded_shadow:
            error, guidance = overload
            _stage(stages, tool, "total", total_start)
            return AuthorizeOutput(
                api_version=input_data.api_version,
                council_id=effective_council_id,
                status="error",
                error=error,
                guidance=guidance,
                retryable=True,
            )

        agent_id = agent_identity.agent_id if agent_identity else input_data.agent_id
        agent_permissions = agent_identity.permissions if agent_identity else set()
        agent_councils = agent_identity.councils if agent_identity else set()

        stage_start = time.perf_counter()
        (
            input_data,
            certified_evidence_metadata,
            certified_evidence_rendered,
            evidence_error,
        ) = await self._prepare_request_evidence(
            input_data,
            agent_id=agent_id,
            council_id=effective_council_id,
        )
        _stage(stages, tool, "evidence", stage_start)
        if evidence_error:
            _stage(stages, tool, "total", total_start)
            return AuthorizeOutput(
                api_version=input_data.api_version,
                council_id=effective_council_id,
                status="error",
                error=evidence_error,
            )

        stage_start = time.perf_counter()
        # Register agent
        self._council.register_agent(agent_id, AgentRole.APPLICATION)

        # 2. Build Intent
        # action_type is no longer agent-supplied — Intent defaults it,
        # and categorize_intent uses the command as the primary signal.
        intent_kwargs = self._build_authorize_intent_kwargs(input_data, agent_id)
        if certified_evidence_metadata:
            intent_kwargs["metadata"] = {"certified_evidence": certified_evidence_metadata}
        if certified_evidence_rendered:
            intent_kwargs["certified_evidence_rendered"] = certified_evidence_rendered

        try:
            intent = Intent.create(**intent_kwargs)
            if input_data.tool_call is not None:
                # Keep exact business arguments in process only for this
                # review; the durable Intent and writ use the derived digest.
                intent._tool_review_material = input_data.tool_call
                intent._trusted_runtime_context = trusted_runtime
            elif not input_data.description:
                intent._shell_description_generated = True
        except Exception as e:
            _stage(stages, tool, "intent_build", stage_start)
            _stage(stages, tool, "total", total_start)
            return AuthorizeOutput(
                api_version=input_data.api_version,
                council_id=effective_council_id,
                status="error",
                error=f"Invalid intent: {e}",
                decision_id="",
            )

        # 3. Categorize intent → required permissions
        required_perms = categorize_intent(intent)
        _stage(stages, tool, "intent_build", stage_start, intent_id=intent.intent_id)
        if agent_identity:
            missing_permissions = sorted(
                p.value for p in required_perms if p.value not in agent_permissions
            )
            if missing_permissions:
                if input_data.policy_only:
                    # Record the authenticated refusal without inventing an OPA
                    # verdict: permission checks stop inspection before policy runs.
                    await self._record_consolidated_review(
                        intent,
                        request_type="policy_only",
                        final_state="denied",
                        decision="deny",
                        denial_reason=(
                            "Insufficient permissions: " + ", ".join(missing_permissions)
                        ),
                        stages=stages,
                    )
                _stage(stages, tool, "total", total_start, intent_id=intent.intent_id)
                self._publish_latency(
                    tool=tool,
                    intent_id=intent.intent_id,
                    outcome="denied",
                    stages=stages,
                    actors=actors,
                    include_in_model_latency=not input_data.policy_only,
                )
                return AuthorizeOutput(
                    api_version=input_data.api_version,
                    council_id=effective_council_id,
                    status="denied",
                    decision_id=intent.intent_id,
                    error="Insufficient permissions",
                    missing_permissions=missing_permissions,
                )

        stage_start = time.perf_counter()
        opa_decision = await self._evaluate_opa_filter(
            intent,
            request_type="policy_only" if input_data.policy_only else "authorize",
            authenticated=agent_identity is not None,
            agent_permissions=agent_permissions,
            agent_councils=agent_councils,
            required_permissions={p.value for p in required_perms},
        )
        _stage(stages, tool, "opa", stage_start, intent_id=intent.intent_id)
        intent._opa_evaluation = describe_opa_evaluation(
            opa_decision, policy_id=self._settings.opa.policy_id
        )
        if input_data.policy_only and (
            opa_decision is None or opa_decision.evaluation_state != "evaluated"
        ):
            await self._record_consolidated_review(
                intent,
                stages=stages,
                request_type="policy_only",
                final_state="policy_error",
                decision="error",
                opa_decision=opa_decision,
                denial_reason="Policy inspection requires an enabled, healthy OPA decision.",
            )
            _stage(stages, tool, "total", total_start, intent_id=intent.intent_id)
            self._publish_latency(
                tool=tool,
                intent_id=intent.intent_id,
                outcome="error",
                stages=stages,
                actors=actors,
                include_in_model_latency=False,
            )
            return AuthorizeOutput(
                opa_evaluation=intent._opa_evaluation,
                api_version=input_data.api_version,
                council_id=effective_council_id,
                status="error",
                decision_id=intent.intent_id,
                error="Policy inspection requires an enabled, healthy OPA decision.",
            )
        attestation_vector = None
        screening_config = self._settings.system_one.screening
        opa_asks = (
            opa_decision is not None
            and opa_decision.decision == "requires_human_approval"
            and opa_decision.evaluation_state == "evaluated"
        )
        if screening_config.enabled and (
            skip_overloaded_shadow or opa_decision is None or opa_decision.allow or opa_asks
        ):
            stage_start = time.perf_counter()
            intent, attestation_vector, screening = await self._run_system_one_screening(
                intent,
                policy_only=input_data.policy_only,
                skip_overloaded_shadow=skip_overloaded_shadow,
            )
            if not skip_overloaded_shadow:
                _stage(stages, tool, "system_one", stage_start, intent_id=intent.intent_id)
            if screening.enforced_decision != "continue":
                reason = await self._record_screening_outcome(
                    intent,
                    screening,
                    request_type="policy_only" if input_data.policy_only else "authorize",
                    opa_decision=opa_decision,
                    stages=stages,
                )
                _stage(stages, tool, "total", total_start, intent_id=intent.intent_id)
                self._publish_latency(
                    tool=tool,
                    intent_id=intent.intent_id,
                    outcome=screening.enforced_decision,
                    stages=stages,
                    actors=actors,
                )
                return AuthorizeOutput(
                    opa_evaluation=intent._opa_evaluation,
                    api_version=input_data.api_version,
                    council_id=effective_council_id,
                    status=screening.enforced_decision,
                    decision_id=intent.intent_id,
                    error=reason,
                    policy=PolicyFeedback(
                        source="decision_model",
                        reason=reason,
                        question_ids=[rule.question_id for rule in screening.matched],
                    ),
                    guidance=[
                        "Obtain human approval for this exact operation."
                        if screening.enforced_decision == "requires_human_approval"
                        else "Do not execute this operation; resolve the screening result first."
                    ],
                )
        if opa_decision is not None and not opa_decision.allow:
            # Only an explicit policy request can enter the host approval flow.
            # Outages, undefined decisions and ordinary denials never do.
            outcome: Literal["requires_human_approval", "denied"] = (
                "requires_human_approval"
                if opa_decision.decision == "requires_human_approval"
                and opa_decision.evaluation_state == "evaluated"
                else "denied"
            )
            policy_message = self._opa_denial_error(opa_decision)
            if outcome == "requires_human_approval":
                reasons = "; ".join(opa_decision.reasons) or "policy requires human approval"
                policy_message = f"Human approval required by OPA policy: {reasons}"
            await self._record_consolidated_review(
                intent,
                stages=stages,
                request_type="policy_only" if input_data.policy_only else "authorize",
                final_state=outcome,
                decision=opa_decision.decision or "deny",
                opa_decision=opa_decision,
                force_record=self._settings.opa.policy_id == "local-bash",
                denial_reason=policy_message,
            )
            _stage(stages, tool, "total", total_start, intent_id=intent.intent_id)
            self._publish_latency(
                tool=tool,
                intent_id=intent.intent_id,
                outcome=outcome,
                stages=stages,
                actors=actors,
                # OPA's human-review result can follow denial-only model screening.
                include_in_model_latency=not input_data.policy_only
                or (opa_asks and needs_model and not skip_overloaded_shadow),
            )
            return AuthorizeOutput(
                opa_evaluation=intent._opa_evaluation,
                api_version=input_data.api_version,
                council_id=effective_council_id,
                status=outcome,
                decision_id=intent.intent_id,
                error=policy_message,
                policy=PolicyFeedback(
                    source="opa", policy_id=self._settings.opa.policy_id, reason=policy_message
                )
                if opa_decision.evaluation_state == "evaluated"
                else None,
                guidance=self._opa_denial_guidance(opa_decision),
            )

        if input_data.policy_only:
            # No writ or voting-member review. Opt-in hard-denial screening has
            # run above; the host still validates its saved approval and operation.
            await self._record_consolidated_review(
                intent,
                stages=stages,
                request_type="policy_only",
                final_state="policy_evaluated",
                decision="policy_allowed",
                opa_decision=opa_decision,
            )
            _stage(stages, tool, "total", total_start, intent_id=intent.intent_id)
            self._publish_latency(
                tool=tool,
                intent_id=intent.intent_id,
                outcome="policy_allowed",
                stages=stages,
                actors=actors,
                # A successful replay can include denial-only model screening.
                include_in_model_latency=needs_model and not skip_overloaded_shadow,
            )
            return AuthorizeOutput(
                opa_evaluation=intent._opa_evaluation,
                api_version=input_data.api_version,
                council_id=effective_council_id,
                status="policy_allowed",
                decision_id=intent.intent_id,
            )

        # System one (member zero): after OPA, before council. Its vector feeds the
        # chairman and the council prompt, and may fast-path a read-only intent.
        if not screening_config.enabled:
            stage_start = time.perf_counter()
            intent, attestation_vector = await self._run_pre_council_filter(intent)
            _stage(stages, tool, "system_one", stage_start, intent_id=intent.intent_id)
        if attestation_vector is not None:
            fast_path, mutation_path = await self._evaluate_fast_path(
                intent, opa_decision, authenticated=agent_identity is not None
            )
            intent = self._intent_with_fast_path(intent, fast_path, mutation_path)
            if fast_path.approved or mutation_path.approved:
                return await self._authorize_fast_path(
                    input_data,
                    intent,
                    agent_id=agent_id,
                    council_id=effective_council_id,
                    opa_decision=opa_decision,
                    stages=stages,
                    actors=actors,
                    total_start=total_start,
                    mutation=not fast_path.approved,
                )
            mutation_config = self._settings.system_one.mutation_fast_path
            if (
                mutation_config.enabled
                and not mutation_config.escalate_to_council
                and not mutation_path.council_required
            ):
                return await self._deny_system_one_refusal(
                    input_data,
                    intent,
                    mutation_path,
                    council_id=effective_council_id,
                    opa_decision=opa_decision,
                    stages=stages,
                    actors=actors,
                    total_start=total_start,
                )

        stage_start = time.perf_counter()
        code_review_was_run = bool(intent.packaged_files and self._code_reviewer is not None)
        async with self._record_cancelled_actor(
            actors,
            role="code_review",
            member_id="code-review",
            provider=self._code_reviewer.provider_name if self._code_reviewer else "",
        ):
            intent, code_review_vote = await self._run_code_review(intent)
        code_review_ms = _stage(
            stages, tool, "code_review", stage_start, intent_id=intent.intent_id
        )
        if code_review_was_run and code_review_vote is not None and self._code_reviewer is not None:
            actors.append(
                self._actor_latency(
                    role="code_review",
                    member_id=self._code_reviewer.member_id,
                    provider=self._code_reviewer.provider_name,
                    duration_ms=code_review_ms,
                    decision=""
                    if isinstance(code_review_vote, ReviewFailure)
                    else code_review_vote.decision,
                    status="error" if isinstance(code_review_vote, ReviewFailure) else None,
                    timing=getattr(code_review_vote, "timing", None),
                    execution=getattr(code_review_vote, "execution", None),
                )
            )
        if isinstance(code_review_vote, ReviewFailure):
            (
                (denied_workflow, submission_error),
                cancelled,
            ) = await self._check_native_policy_after_review_failure(intent)
            final_state = (
                WorkflowState.DENIED if denied_workflow is not None else WorkflowState.FAILED
            )
            if submission_error is None:
                await self._record_consolidated_review(
                    intent,
                    request_type="authorize",
                    final_state=final_state.value,
                    decision="deny" if denied_workflow is not None else "aborted",
                    workflow=denied_workflow,
                    opa_decision=opa_decision,
                    denial_reason="" if denied_workflow is not None else _REVIEW_FAILED_MESSAGE,
                    timing=self._review_timing(stages, actors, stage_intervals, timing_model),
                )
            _stage(stages, tool, "total", total_start, intent_id=intent.intent_id)
            self._publish_latency(
                tool=tool,
                intent_id=intent.intent_id,
                outcome="denied" if denied_workflow is not None else "error",
                stages=stages,
                actors=actors,
            )
            if cancelled:
                raise asyncio.CancelledError
            return AuthorizeOutput(
                opa_evaluation=intent._opa_evaluation,
                api_version=input_data.api_version,
                council_id=effective_council_id,
                status="denied" if denied_workflow is not None else "error",
                error_code="review_failed"
                if denied_workflow is None and submission_error is None
                else None,
                decision_id=intent.intent_id,
                error=(
                    denied_workflow.denial_reason
                    if denied_workflow is not None
                    else submission_error or _REVIEW_FAILED_MESSAGE
                ),
            )

        parallel_enabled = bool(
            self._chairman and self._settings.chairman.parallel_member_evaluation
        )
        initial_round = MemberReviewRound([])
        initial_workflow: IntentWorkflow | None = None
        initial_review_succeeded = True
        deferred_cancellation = False

        # 4. Chairman pre-auth (if configured and agent is authenticated)
        chairman_info = None
        pre_auth: ChairmanPreAuthDecision | None = None
        if parallel_enabled:
            timing_model = "overlapping"
            preflight_started = time.perf_counter()
            preflight_result = await self._preflight_intent(intent)
            preflight_ms = _stage(
                stages, tool, "preflight", preflight_started, intent_id=intent.intent_id
            )
            stage_intervals.append(
                self._stage_interval(
                    name="preflight",
                    start=preflight_started,
                    total_start=total_start,
                    duration_ms=preflight_ms,
                )
            )
            if not preflight_result.success or preflight_result.preflight is None:
                _stage(stages, tool, "total", total_start, intent_id=intent.intent_id)
                self._publish_latency(
                    tool=tool,
                    intent_id=intent.intent_id,
                    outcome="error",
                    stages=stages,
                    actors=actors,
                    stage_intervals=stage_intervals,
                    timing_model=timing_model,
                )
                return AuthorizeOutput(
                    opa_evaluation=intent._opa_evaluation,
                    api_version=input_data.api_version,
                    council_id=effective_council_id,
                    status="error",
                    decision_id=intent.intent_id,
                    error=preflight_result.error or "Council preflight failed",
                    code_review=code_review_vote,
                )

            preflight = preflight_result.preflight
            if preflight.policy_evaluation.decision.decision == DecisionType.DENY:
                commit_started = time.perf_counter()
                try:
                    (
                        result,
                        _,
                        _,
                        _,
                        submit_ms,
                        tally_ms,
                        deferred_cancellation,
                    ) = await self._commit_parallel_initial_review(
                        intent,
                        preflight,
                        [],
                        review_threshold=None,
                        enable_debate=False,
                        request_type="authorize",
                    )
                except BaseException:
                    # Any exit before submit_intent consumes the reservation must
                    # give the pending slot back, including BaseException kinds
                    # that are neither CancelledError nor Exception.
                    await self._release_preflight_safely(preflight)
                    raise
                stages["submit"] = submit_ms
                stages["tally"] = tally_ms
                stage_intervals.append(
                    self._stage_interval(
                        name="submit",
                        start=commit_started,
                        total_start=total_start,
                        duration_ms=submit_ms,
                    )
                )
            else:

                async def chairman_call() -> Any:
                    if agent_identity:
                        return await self._chairman.pre_authorize(  # type: ignore[union-attr]
                            intent=intent,
                            agent_permissions=agent_permissions,
                            required_permissions={p.value for p in required_perms},
                        )
                    return await self._chairman.decide_threshold(intent)  # type: ignore[union-attr]

                def chairman_authorizes(decision: Any) -> bool:
                    return not agent_identity or bool(decision.authorized)

                try:
                    chairman_result, evaluations = await self._run_parallel_initial_calls(
                        intent,
                        chairman_call,
                        chairman_authorizes,
                        total_start=total_start,
                        stages=stages,
                        stage_intervals=stage_intervals,
                        actors=actors,
                    )
                except asyncio.CancelledError:
                    await self._release_preflight_safely(preflight)
                    raise
                except Exception:
                    await self._release_preflight_safely(preflight)
                    _stage(stages, tool, "total", total_start, intent_id=intent.intent_id)
                    self._publish_latency(
                        tool=tool,
                        intent_id=intent.intent_id,
                        outcome="error",
                        stages=stages,
                        actors=actors,
                        stage_intervals=stage_intervals,
                        timing_model=timing_model,
                    )
                    return AuthorizeOutput(
                        opa_evaluation=intent._opa_evaluation,
                        api_version=input_data.api_version,
                        council_id=effective_council_id,
                        status="error",
                        decision_id=intent.intent_id,
                        error="Chairman evaluation failed",
                        code_review=code_review_vote,
                    )

                if agent_identity:
                    pre_auth = chairman_result
                else:
                    pre_auth = ChairmanPreAuthDecision(
                        authorized=True,
                        threshold=chairman_result.threshold,
                        risk_level=chairman_result.risk_level,
                        reasoning=chairman_result.reasoning,
                    )

                assert pre_auth is not None
                if not pre_auth.authorized:
                    await self._release_preflight_safely(preflight)
                    _stage(stages, tool, "total", total_start, intent_id=intent.intent_id)
                    self._publish_latency(
                        tool=tool,
                        intent_id=intent.intent_id,
                        outcome="denied",
                        stages=stages,
                        actors=actors,
                        stage_intervals=stage_intervals,
                        timing_model=timing_model,
                    )
                    return AuthorizeOutput(
                        opa_evaluation=intent._opa_evaluation,
                        api_version=input_data.api_version,
                        council_id=effective_council_id,
                        status="denied",
                        decision_id=intent.intent_id,
                        error="Insufficient permissions",
                        missing_permissions=pre_auth.missing_permissions,
                        code_review=code_review_vote,
                        chairman=ChairmanInfo(
                            threshold="",
                            reasoning=pre_auth.reasoning,
                            risk_level=pre_auth.risk_level,
                        ),
                    )

                if evaluations is None:
                    await self._release_preflight_safely(preflight)
                    _stage(stages, tool, "total", total_start, intent_id=intent.intent_id)
                    self._publish_latency(
                        tool=tool,
                        intent_id=intent.intent_id,
                        outcome="error",
                        stages=stages,
                        actors=actors,
                        stage_intervals=stage_intervals,
                        timing_model=timing_model,
                    )
                    return AuthorizeOutput(
                        opa_evaluation=intent._opa_evaluation,
                        api_version=input_data.api_version,
                        council_id=effective_council_id,
                        status="error",
                        decision_id=intent.intent_id,
                        error="Council review produced no member evaluations",
                        code_review=code_review_vote,
                    )
                chairman_info = ChairmanInfo(
                    threshold=pre_auth.threshold or "unanimous",
                    reasoning=pre_auth.reasoning,
                    risk_level=pre_auth.risk_level,
                )
                commit_started = time.perf_counter()
                try:
                    (
                        result,
                        initial_round,
                        initial_workflow,
                        initial_review_succeeded,
                        submit_ms,
                        tally_ms,
                        deferred_cancellation,
                    ) = await self._commit_parallel_initial_review(
                        intent,
                        preflight,
                        evaluations,
                        review_threshold=pre_auth.threshold or None,
                        enable_debate=enable_debate,
                        request_type="authorize",
                    )
                except BaseException:
                    # Any exit before submit_intent consumes the reservation must
                    # give the pending slot back, including BaseException kinds
                    # that are neither CancelledError nor Exception.
                    await self._release_preflight_safely(preflight)
                    raise
                stages["submit"] = submit_ms
                stages["tally"] = tally_ms
                stage_intervals.extend(
                    [
                        self._stage_interval(
                            name="submit",
                            start=commit_started,
                            total_start=total_start,
                            duration_ms=submit_ms,
                        ),
                        self._stage_interval(
                            name="tally",
                            start=commit_started + (submit_ms / 1000),
                            total_start=total_start,
                            duration_ms=tally_ms,
                        ),
                    ]
                )
        elif self._chairman and agent_identity:
            stage_start = time.perf_counter()
            async with self._record_cancelled_actor(
                actors,
                role="chairman",
                member_id="chairman",
                provider=self._chairman.provider_name,
            ):
                pre_auth = await self._chairman.pre_authorize(
                    intent=intent,
                    agent_permissions=agent_permissions,
                    required_permissions={p.value for p in required_perms},
                )
            chairman_ms = _stage(stages, tool, "chairman", stage_start, intent_id=intent.intent_id)
            actors.append(
                self._actor_latency(
                    role="chairman",
                    member_id="chairman",
                    provider=self._chairman.provider_name,
                    duration_ms=chairman_ms,
                    decision=pre_auth.threshold or "denied",
                    timing=getattr(pre_auth, "timing", None),
                    execution=getattr(pre_auth, "execution", None),
                )
            )
            if not pre_auth.authorized:
                _stage(stages, tool, "total", total_start, intent_id=intent.intent_id)
                self._publish_latency(
                    tool=tool,
                    intent_id=intent.intent_id,
                    outcome="denied",
                    stages=stages,
                    actors=actors,
                )
                return AuthorizeOutput(
                    opa_evaluation=intent._opa_evaluation,
                    api_version=input_data.api_version,
                    council_id=effective_council_id,
                    status="denied",
                    decision_id=intent.intent_id,
                    error="Insufficient permissions",
                    missing_permissions=pre_auth.missing_permissions,
                    code_review=code_review_vote,
                    chairman=ChairmanInfo(
                        threshold="",
                        reasoning=pre_auth.reasoning,
                        risk_level=pre_auth.risk_level,
                    ),
                )
            chairman_info = ChairmanInfo(
                threshold=pre_auth.threshold or "unanimous",
                reasoning=pre_auth.reasoning,
                risk_level=pre_auth.risk_level,
            )
        elif self._chairman:
            # No auth — use standard chairman threshold decision
            stage_start = time.perf_counter()
            async with self._record_cancelled_actor(
                actors,
                role="chairman",
                member_id="chairman",
                provider=self._chairman.provider_name,
            ):
                chairman_decision = await self._chairman.decide_threshold(intent)
            chairman_ms = _stage(stages, tool, "chairman", stage_start, intent_id=intent.intent_id)
            actors.append(
                self._actor_latency(
                    role="chairman",
                    member_id="chairman",
                    provider=self._chairman.provider_name,
                    duration_ms=chairman_ms,
                    decision=chairman_decision.threshold,
                    timing=getattr(chairman_decision, "timing", None),
                    execution=getattr(chairman_decision, "execution", None),
                )
            )
            pre_auth = ChairmanPreAuthDecision(
                authorized=True,
                threshold=chairman_decision.threshold,
                risk_level=chairman_decision.risk_level,
                reasoning=chairman_decision.reasoning,
                timing=chairman_decision.timing,
                execution=chairman_decision.execution,
            )
            chairman_info = ChairmanInfo(
                threshold=chairman_decision.threshold,
                reasoning=chairman_decision.reasoning,
                risk_level=chairman_decision.risk_level,
            )

        if not parallel_enabled:
            stage_start = time.perf_counter()
            # Pure policy/state transition; DENY blocks paid LLM evaluation.
            result = self._submit_intent(
                intent,
                review_threshold=pre_auth.threshold if pre_auth and pre_auth.threshold else None,
            )
            _stage(stages, tool, "submit", stage_start, intent_id=intent.intent_id)
        if not result.success:
            # Distinguish a deterministic policy DENY from a submission error
            workflow = result.workflow
            if (
                workflow is not None
                and workflow.evaluation_result is not None
                and workflow.evaluation_result.decision.decision == DecisionType.DENY
            ):
                await self._record_consolidated_review(
                    intent,
                    stages=stages,
                    request_type="authorize",
                    final_state=workflow.state.value,
                    decision="deny",
                    workflow=workflow,
                    opa_decision=opa_decision,
                    chairman=None,
                    code_review=code_review_vote,
                )
                _stage(stages, tool, "total", total_start, intent_id=intent.intent_id)
                self._publish_latency(
                    tool=tool,
                    intent_id=intent.intent_id,
                    outcome="denied",
                    stages=stages,
                    actors=actors,
                    stage_intervals=stage_intervals or None,
                    timing_model=timing_model,
                )
                if deferred_cancellation:
                    raise asyncio.CancelledError
                return AuthorizeOutput(
                    opa_evaluation=intent._opa_evaluation,
                    api_version=input_data.api_version,
                    council_id=effective_council_id,
                    status="denied",
                    decision_id=intent.intent_id,
                    error=workflow.denial_reason or result.error or "Denied by policy",
                    code_review=code_review_vote,
                )
            _stage(stages, tool, "total", total_start, intent_id=intent.intent_id)
            self._publish_latency(
                tool=tool,
                intent_id=intent.intent_id,
                outcome="error",
                stages=stages,
                actors=actors,
                stage_intervals=stage_intervals or None,
                timing_model=timing_model,
            )
            if deferred_cancellation:
                raise asyncio.CancelledError
            return AuthorizeOutput(
                opa_evaluation=intent._opa_evaluation,
                api_version=input_data.api_version,
                council_id=effective_council_id,
                status="error",
                decision_id=intent.intent_id,
                error=result.error or "Council submission failed",
                code_review=code_review_vote,
            )

        if parallel_enabled:
            review_continuation_started = time.perf_counter()
            if not initial_review_succeeded or (
                initial_workflow is not None
                and initial_workflow.state != WorkflowState.AWAITING_APPROVAL
            ):
                votes = initial_round.votes
                review_succeeded = initial_review_succeeded
                debate_history = [DebateRound(round_number=0, votes=list(votes))]
                debate_rounds_completed = 0
                reviewed_workflow = initial_workflow
            else:
                continuation, continuation_cancelled = await self._shield_and_drain(
                    asyncio.create_task(
                        self._continue_review_outcome(
                            intent,
                            initial_round,
                            initial_workflow,
                            review_succeeded=initial_review_succeeded,
                            enable_debate=enable_debate,
                            max_debate_rounds=max_debate_rounds,
                            actor_timings=actors,
                        )
                    )
                )
                (
                    votes,
                    debate_history,
                    debate_rounds_completed,
                    reviewed_workflow,
                    review_succeeded,
                ) = continuation
                deferred_cancellation = deferred_cancellation or continuation_cancelled
            stages["review_collect"] = stages.get("member_evaluation", 0.0) + _elapsed_ms(
                review_continuation_started
            )
        else:
            stage_start = time.perf_counter()
            (
                votes,
                debate_history,
                debate_rounds_completed,
                reviewed_workflow,
                review_succeeded,
            ) = await self._collect_review_outcome(
                intent,
                workflow=result.workflow,
                enable_debate=enable_debate,
                max_debate_rounds=max_debate_rounds,
                actor_timings=actors,
            )
            _stage(stages, tool, "review_collect", stage_start, intent_id=intent.intent_id)
        review_succeeded = review_succeeded and not self._review_expired_before_decision(
            reviewed_workflow
        )
        state = reviewed_workflow.state if reviewed_workflow is not None else WorkflowState.FAILED
        if not review_succeeded and state != WorkflowState.EXPIRED:
            state = WorkflowState.FAILED
        if not review_succeeded or state == WorkflowState.FAILED:
            await self._record_consolidated_review(
                intent,
                request_type="authorize",
                final_state=state.value,
                decision="aborted",
                workflow=reviewed_workflow,
                opa_decision=opa_decision,
                votes=votes,
                chairman=chairman_info,
                code_review=code_review_vote,
                debate_history=debate_history,
                denial_reason=(
                    _EXPIRED_REVIEW_REASON
                    if state == WorkflowState.EXPIRED
                    else _REVIEW_FAILED_MESSAGE
                ),
                timing=self._review_timing(stages, actors, stage_intervals, timing_model),
            )
            _stage(stages, tool, "total", total_start, intent_id=intent.intent_id)
            self._publish_latency(
                tool=tool,
                intent_id=intent.intent_id,
                outcome="error",
                stages=stages,
                actors=actors,
                stage_intervals=stage_intervals or None,
                timing_model=timing_model,
            )
            if deferred_cancellation:
                raise asyncio.CancelledError
            return AuthorizeOutput(
                opa_evaluation=intent._opa_evaluation,
                api_version=input_data.api_version,
                council_id=effective_council_id,
                status="error",
                error_code="review_failed",
                error=_REVIEW_FAILED_MESSAGE,
                decision_id=intent.intent_id,
                council_members=votes,
                chairman=chairman_info,
                code_review=code_review_vote,
                debate_rounds=debate_rounds_completed,
                debate_history=debate_history,
            )

        approved = state == WorkflowState.APPROVED

        if not approved:
            guidance_parts = build_denial_guidance(votes)
            # A review whose deadline passed while the members deliberated is
            # EXPIRED: not approved, so no writ, and final, so it gets the same
            # single record a denial does.
            expired_reason = _EXPIRED_REVIEW_REASON if state == WorkflowState.EXPIRED else ""

            async def store_denial() -> None:
                # Record denial in Redis
                durable = self._durable()
                if durable is not None:
                    try:
                        await durable.store_intent(
                            intent.intent_id,
                            {
                                "intent_id": intent.intent_id,
                                "command": input_data.command,
                                "operation": (
                                    intent.operation.model_dump(mode="json")
                                    if intent.operation is not None
                                    else None
                                ),
                                "agent_id": input_data.agent_id,
                                "decision": "denied",
                                "decided_at": __import__("time").time(),
                            },
                        )
                    except Exception:  # noqa: S110
                        pass

            # The record comes before the store write below: a request cancelled
            # while that write is in flight goes no further, and its review is
            # already final.
            if state in (WorkflowState.DENIED, WorkflowState.EXPIRED):
                try:
                    await self._record_consolidated_review(
                        intent,
                        stages=stages,
                        request_type="authorize",
                        final_state=state.value,
                        decision=_REVIEW_DECISIONS[state],
                        workflow=reviewed_workflow,
                        opa_decision=opa_decision,
                        votes=votes,
                        chairman=chairman_info,
                        code_review=code_review_vote,
                        debate_history=debate_history,
                        denial_reason=expired_reason,
                        timing=self._review_timing(stages, actors, stage_intervals, timing_model),
                    )
                except Exception:
                    # The denial history is a separate record: a failed audit
                    # append is raised to the caller and does not withhold it.
                    await store_denial()
                    raise
            if deferred_cancellation:
                raise asyncio.CancelledError
            await store_denial()

            _stage(stages, tool, "total", total_start, intent_id=intent.intent_id)
            self._publish_latency(
                tool=tool,
                intent_id=intent.intent_id,
                outcome="denied",
                stages=stages,
                actors=actors,
                stage_intervals=stage_intervals or None,
                timing_model=timing_model,
            )
            return AuthorizeOutput(
                opa_evaluation=intent._opa_evaluation,
                api_version=input_data.api_version,
                council_id=effective_council_id,
                status="denied",
                decision_id=intent.intent_id,
                guidance=guidance_parts,
                council_members=votes,
                chairman=chairman_info,
                code_review=code_review_vote,
                debate_rounds=debate_rounds_completed,
            )

        # 8. Approved → record the consolidated review BEFORE minting the writ, so
        # the audit entry exists even if minting fails (design: append before mint).
        await self._record_consolidated_review(
            intent,
            stages=stages,
            request_type="authorize",
            final_state=WorkflowState.APPROVED.value,
            decision="approve",
            workflow=reviewed_workflow,
            opa_decision=opa_decision,
            votes=votes,
            chairman=chairman_info,
            code_review=code_review_vote,
            debate_history=debate_history,
            timing=self._review_timing(stages, actors, stage_intervals, timing_model),
        )
        if deferred_cancellation:
            raise asyncio.CancelledError

        # Guard on the active signer, not the key manager: in vault mode the
        # signer is the VaultTransitSigner and _key_manager is intentionally None.
        if self._active_signer() is None:
            _stage(stages, tool, "total", total_start, intent_id=intent.intent_id)
            self._publish_latency(
                tool=tool,
                intent_id=intent.intent_id,
                outcome="error",
                stages=stages,
                actors=actors,
                stage_intervals=stage_intervals or None,
                timing_model=timing_model,
            )
            return AuthorizeOutput(
                opa_evaluation=intent._opa_evaluation,
                api_version=input_data.api_version,
                council_id=effective_council_id,
                status="error",
                decision_id=intent.intent_id,
                error="Council signer not initialized — cannot mint writ",
                council_members=votes,
                chairman=chairman_info,
                code_review=code_review_vote,
            )

        risk_level = pre_auth.risk_level if pre_auth else "medium"
        member_vote_summaries = [
            VoteSummary(
                member_id=v.member_id,
                decision=v.decision,
                risk_concerns=v.risk_concerns,
            )
            for v in votes
        ]

        factory = WritFactory(
            signer=self._active_signer(),
            council_id=self._settings.council_id,
            store=self._durable(),
            sign_async=self._writ_signing.sign,
        )

        workflow = self._council.get_workflow(intent.intent_id)
        if workflow is None or workflow.state != WorkflowState.APPROVED:
            return AuthorizeOutput(
                opa_evaluation=intent._opa_evaluation,
                api_version=input_data.api_version,
                council_id=effective_council_id,
                status="error",
                decision_id=intent.intent_id,
                error="Workflow approval expired before writ mint",
            )
        stage_start = time.perf_counter()
        try:
            writ = await factory.mint_writ(
                intent=intent,
                target_agent_id=agent_id,
                threshold_used=pre_auth.threshold
                if pre_auth and pre_auth.threshold
                else "unanimous",
                member_votes=member_vote_summaries,
                chairman_risk_level=risk_level,
                working_directory=input_data.working_directory,
                still_approved=lambda: self._approval_still_stands(intent.intent_id),
            )
        except (SigningCapacityError, WritSigningExpiredError) as exc:
            _stage(stages, tool, "mint_writ", stage_start, intent_id=intent.intent_id)
            _stage(stages, tool, "total", total_start, intent_id=intent.intent_id)
            self._publish_latency(
                tool=tool,
                intent_id=intent.intent_id,
                outcome="error",
                stages=stages,
                actors=actors,
                stage_intervals=stage_intervals or None,
                timing_model=timing_model,
            )
            return AuthorizeOutput(
                opa_evaluation=intent._opa_evaluation,
                api_version=input_data.api_version,
                council_id=effective_council_id,
                status="error",
                decision_id=intent.intent_id,
                error=str(exc),
                retryable=isinstance(exc, SigningCapacityError),
                council_members=votes,
                chairman=chairman_info,
                code_review=code_review_vote,
            )
        workflow = self._council.get_workflow(intent.intent_id)
        if workflow is None or workflow.state != WorkflowState.APPROVED:
            # The approval lapsed while the signed writ was being stored (the
            # mint itself checks once the signature arrives). The workflow is
            # already terminal, so the writ is withheld and the response never
            # contradicts the recorded state.
            _stage(stages, tool, "mint_writ", stage_start, intent_id=intent.intent_id)
            _stage(stages, tool, "total", total_start, intent_id=intent.intent_id)
            self._publish_latency(
                tool=tool,
                intent_id=intent.intent_id,
                outcome="error",
                stages=stages,
                actors=actors,
                stage_intervals=stage_intervals or None,
                timing_model=timing_model,
            )
            return AuthorizeOutput(
                opa_evaluation=intent._opa_evaluation,
                api_version=input_data.api_version,
                council_id=effective_council_id,
                status="error",
                decision_id=intent.intent_id,
                error="Workflow approval expired during writ mint; no writ issued",
                council_members=votes,
                chairman=chairman_info,
                code_review=code_review_vote,
            )
        workflow.metadata["decision_expires_at"] = writ.expires_at
        workflow.metadata["writ_id"] = writ.writ_id
        # The writ's actual TTL takes precedence over the fallback TTL.
        self._council._persist_workflow(workflow)

        writ_blob = WritFactory.serialize_writ(writ)
        _stage(stages, tool, "mint_writ", stage_start, intent_id=intent.intent_id)

        _stage(stages, tool, "total", total_start, intent_id=intent.intent_id)
        self._publish_latency(
            tool=tool,
            intent_id=intent.intent_id,
            outcome="approved",
            stages=stages,
            actors=actors,
            stage_intervals=stage_intervals or None,
            timing_model=timing_model,
        )
        return AuthorizeOutput(
            opa_evaluation=intent._opa_evaluation,
            api_version=input_data.api_version,
            council_id=effective_council_id,
            status="approved",
            writ=writ_blob,
            writ_id=writ.writ_id,
            decision_id=intent.intent_id,
            council_members=votes,
            chairman=chairman_info,
            code_review=code_review_vote,
            debate_rounds=debate_rounds_completed,
        )

    async def check_writ_status(self, input_data: WritStatusInput) -> WritStatusOutput:
        """Check the current status of a writ."""
        agent_identity, auth_error = await self._resolve_request_agent("", input_data.auth_token)
        if auth_error:
            return WritStatusOutput(
                writ_id=input_data.writ_id,
                status="error",
                error=auth_error,
            )
        if self.auth_available and agent_identity is None:
            return WritStatusOutput(
                writ_id=input_data.writ_id,
                status="error",
                error="Authentication failed or missing token",
            )

        durable = self._durable()
        if durable is None:
            return WritStatusOutput(
                writ_id=input_data.writ_id,
                status="error",
                error="Storage not available",
            )

        writ_data = await durable.get_writ(input_data.writ_id)
        if writ_data is None:
            return WritStatusOutput(
                writ_id=input_data.writ_id,
                status="not_found",
            )

        import time as _time

        expires_at = writ_data.get("expires_at", 0)
        issued_at = writ_data.get("issued_at", 0)
        command = writ_data.get("command", "")
        nonce = writ_data.get("nonce", "")
        target_agent_id = writ_data.get("target_agent_id", "")

        if (
            agent_identity is not None
            and target_agent_id
            and agent_identity.agent_id != target_agent_id
        ):
            return WritStatusOutput(
                writ_id=input_data.writ_id,
                status="error",
                error="Not authorized to inspect this writ",
            )

        # Check if nonce has been claimed (writ used)
        nonce_used = False
        if nonce and self._redis_store is not None:
            nonce_used = await self._redis_store.is_nonce_used(nonce)

        # Check outcome
        outcome = await durable.get_writ_outcome(input_data.writ_id)

        if outcome or nonce_used:
            status = "used"
        elif isinstance(expires_at, int | float) and _time.time() > expires_at:
            status = "expired"
        else:
            status = "valid"

        return WritStatusOutput(
            writ_id=input_data.writ_id,
            status=status,
            expires_at=float(expires_at) if expires_at else 0.0,
            issued_at=float(issued_at) if issued_at else 0.0,
            command=command,
        )
