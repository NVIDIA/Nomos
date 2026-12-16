# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Delegated approval assertions and their Council-signed authorization basis."""

from __future__ import annotations

import hashlib
import json
import math
from typing import Literal

from pydantic import (
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
    model_validator,
)

from nomos.level_0.types.tool_call import ToolCallOperation, ToolCallRequest
from nomos.strict_json import DuplicateSafeJsonModel

#: Maximum lifetime of a worker assertion, not the saved human approval.
MAX_ATTESTATION_WINDOW_SECONDS = 120
#: Tolerated future timestamp skew between the attester and Council clocks.
CLOCK_SKEW_SECONDS = 5


class HostApprovalAttestation(DuplicateSafeJsonModel):
    """An authenticated, separately permissioned caller vouches for host checks.

    This is not a JWT or independent proof of a person's identity. The caller
    must have validated the host's saved approval and exact operation before
    creating this short-lived assertion. Council admission grants that account
    delegated authority and does not infer trust from the source string.
    Runtime facts accompany the tool call and are signed in the Writ itself.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)
    version: Literal[1, 2]
    source: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z][A-Za-z0-9_.:-]*$")
    approval_id: str = Field(min_length=1, max_length=256, pattern=r"^[^\x00-\x20\x7f]+$")
    operation: ToolCallOperation
    attested_at: float
    expires_at: float
    origin: Literal["host_policy", "nomos_review"] | None = None
    approval_request_id: str | None = Field(
        default=None, min_length=1, max_length=256, pattern=r"^[^\x00-\x20\x7f]+$"
    )

    @field_validator("version", mode="before")
    @classmethod
    def strict_version(cls, value: object) -> object:
        """Reject coercions such as the boolean True for version 1."""
        if type(value) is not int or value not in (1, 2):
            raise ValueError("host approval version must be integer 1 or 2")
        return value

    @field_validator("origin", "approval_request_id", mode="before")
    @classmethod
    def omit_unset_provenance(cls, value: object) -> object:
        if value is None:
            raise ValueError("absent approval provenance fields must be omitted")
        return value

    @model_serializer(mode="wrap")
    def serialize_provenance(self, handler: SerializerFunctionWrapHandler) -> dict:
        """Keep the v1 assertion and signed Writ bytes unchanged."""
        data: dict = handler(self)
        if self.origin is None:
            data.pop("origin", None)
        if self.approval_request_id is None:
            data.pop("approval_request_id", None)
        return data

    @model_validator(mode="after")
    def validate_provenance(self) -> HostApprovalAttestation:
        """An original review ID is meaningful only for a Nomos-issued approval request."""
        if (self.version == 2) != (self.origin is not None):
            raise ValueError("host approval version 2 requires origin, version 1 omits it")
        if (self.origin == "nomos_review") != (self.approval_request_id is not None):
            raise ValueError("approval_request_id is required exactly for origin nomos_review")
        return self

    @field_validator("attested_at", "expires_at", mode="before")
    @classmethod
    def finite_time(cls, value: object) -> object:
        """Accept bounded numeric Unix times without boolean/string coercion."""
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not 0 <= value <= 1e12
            or not math.isfinite(value)
        ):
            raise ValueError("approval times must be finite numbers")
        return value

    @model_validator(mode="after")
    def bounded_window(self) -> HostApprovalAttestation:
        """Bound the assertion window independently of the requested Writ lifetime."""
        if not 0 < self.expires_at - self.attested_at <= MAX_ATTESTATION_WINDOW_SECONDS:
            raise ValueError(
                "approval assertion must have a positive window of at most 120 seconds"
            )
        return self

    def validate_for(self, call: ToolCallRequest, now: float) -> None:
        """Require a fresh assertion for the exact operation."""
        if self.attested_at > now + CLOCK_SKEW_SECONDS or now >= self.expires_at:
            raise ValueError("host approval assertion is not current")
        if self.operation != call.to_operation():
            raise ValueError("host approval operation does not match")

    def consumption_key(self, authenticated_agent_id: str) -> str:
        """Use one durable claim across councils and replicas; never expose raw IDs."""
        value = [authenticated_agent_id, self.source, self.approval_id]
        return hashlib.sha256(json.dumps(value, separators=(",", ":")).encode()).hexdigest()


class HostApprovalAuthorization(HostApprovalAttestation):
    """Signed provenance of a grant issued without fabricating Council votes."""

    kind: Literal["host_human_approval"] = "host_human_approval"
    authenticated_agent_id: str = Field(min_length=1, max_length=256)
    policy_check_id: str = Field(min_length=1, max_length=256)
    policy_decision: Literal["allow", "requires_human_approval"]
