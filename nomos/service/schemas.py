# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Pydantic I/O schemas and protocol constants for council service operations."""

from __future__ import annotations

from typing import Annotated, Any, ClassVar, Literal, TypeVar

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
    model_validator,
)

from nomos.level_0.types import ToolCallRequest
from nomos.level_0.types.host_approval import HostApprovalAttestation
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
from nomos.llm.base import LLMExecution
from nomos.llm.call_accounting import ModelUsage
from nomos.service.runtime_identity import RuntimeIdentity
from nomos.strict_json import DuplicateSafeJsonModel
from nomos_runtime.shell_writ import is_shell_destination_id
from trusted_executor_contract import ExecutionResult

API_VERSION_V1 = "v1"
API_VERSION_V2 = "v2"
SUPPORTED_API_VERSIONS = {API_VERSION_V1, API_VERSION_V2}

DEFAULT_MCP_MAX_REQUEST_BYTES = 16 * 1024 * 1024
DEFAULT_MCP_BODY_TIMEOUT_S = 30.0

CorrelationId = Annotated[
    str,
    Field(
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9._:-]+$",
        description="Opaque client identifier echoed for request correlation.",
    ),
]


class ProposeIntentInput(BaseModel):
    """Input schema for proposing an intent to the council."""

    api_version: str = Field(default=API_VERSION_V1, description="Council API version")
    correlation_id: CorrelationId | None = None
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

    request_id: str | None = Field(default=None, description="Server-owned request identifier")
    correlation_id: CorrelationId | None = None
    loaded_runtime_identity: RuntimeIdentity | None = None
    model_usage: ModelUsage | None = None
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
        if self.model_usage is None:
            data.pop("model_usage", None)
        if not self.retryable:
            data.pop("retryable", None)
        if self.error_code is None:
            data.pop("error_code", None)
        if self.request_id is None:
            data.pop("request_id", None)
        if self.correlation_id is None:
            data.pop("correlation_id", None)
        if self.loaded_runtime_identity is None:
            data.pop("loaded_runtime_identity", None)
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

    auth_token: str = Field(default="", repr=False, description="Credential with ledger:read")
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

    auth_token: str = Field(default="", repr=False, description="Credential with ledger:read")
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
    """Input for council_authorize: authenticate -> evaluate -> mint writ."""

    correlation_id: CorrelationId | None = None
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

    # Empty, not v1: callers that pass every omitted field's default explicitly
    # would otherwise be indistinguishable from an explicit v1 caller.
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
    host_approval: HostApprovalAttestation | None = Field(
        default=None,
        description="Permission-gated assertion requesting a host-approved execution Writ",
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
        default="", max_length=255, description="Canonical deployment ID for shell execution"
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

    @field_validator("target_host")
    @classmethod
    def validate_target_host(cls, host: str) -> str:
        if host and not is_shell_destination_id(host):
            raise ValueError("target_host must be a canonical shell destination ID")
        return host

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
    def validate_operation_shape(self) -> AuthorizeInput:
        """Require exactly one of the shell and structured operation shapes."""
        if self.host_approval is not None and (self.policy_only or self.tool_call is None):
            raise ValueError(
                "host approval requires a structured authorization, not policy inspection"
            )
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
    def clarify_denial_retry_semantics(self) -> AuthorizeOutput:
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
    command: str = Field(
        default="", description="Authorized shell command, visible to the authenticated recipient"
    )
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


class CouncilRuntimeReadinessInput(BaseModel):
    """Input for checking the loaded identity of a selected Council."""

    council_id: str = Field(..., min_length=1)
    management_token: str = Field(
        default="", description="Optional management token for deployments that require read auth"
    )


class CouncilRuntimeReadinessOutput(BaseModel):
    """Readiness of the Council selected by the runtime registry."""

    success: bool
    council_id: str
    loaded_runtime_identity: RuntimeIdentity | None = None
    error: str = ""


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
        default="", description="Management token required to validate the Council catalog"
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
