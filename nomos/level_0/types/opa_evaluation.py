# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Service-owned OPA evaluation diagnostics, separate from execution authority."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class OPAEvaluationSummary(BaseModel):
    """Describe what OPA evaluated and how its result affected request routing.

    A fail-open error can have ``effective_allow=True`` without a policy verdict.
    Disabled OPA has neither a verdict nor an effective allow value. This object
    is diagnostic; only a verified Writ can authorize normal execution.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    state: Literal["evaluated", "disabled", "undefined", "error", "local_validation_rejected"]
    policy_id: str
    effective_allow: bool | None = Field(
        default=None,
        description="Whether this OPA stage let review continue; not execution approval",
    )
    decision: Literal["allow", "deny", "requires_human_approval"] | None = Field(
        default=None,
        description="Verdict returned by OPA, when available",
    )
    reason: str = ""

    def audit_fields(self) -> dict[str, object]:
        """Keep the legacy effective ``allow`` field while labeling its provenance."""
        return {
            "enabled": self.state != "disabled",
            "evaluation_state": self.state,
            "allow": self.effective_allow,
            "effective_allow": self.effective_allow,
            "decision": self.decision,
            "policy_id": self.policy_id,
            "reason": self.reason,
        }
