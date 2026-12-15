# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Consolidated review-audit payload (NOMOS Tier-1b, 1-to-1 ledger writes).

A normal council review used to emit ~7 ledger entries (submitted, evaluated, vote
opened, N votes, decision). Tier-1b collapses those to a single
``INTENT_REVIEW_RECORDED`` entry written once, after the review resolves, carrying
the full evaluation trace. This module owns the pure payload shape (schema v1) so
it can be unit-tested without a ledger or council.

Redaction contract: NEVER include bearer/auth tokens, raw secret values, private
keys, or full stdout/stderr. The intent dict (the audit subject) is included as-is,
matching the prior ``INTENT_SUBMITTED`` exposure.
"""

from __future__ import annotations

from typing import Any

from nomos.level_1.ledger import LedgerAppendError

SCHEMA_VERSION = 1


class _ReviewRecordedDifferentlyError(LedgerAppendError):
    """The ledger holds an intact review record for the intent, and it is another one."""


def _is_duplicate_review_violation(exc: BaseException) -> bool:
    """Recognize only the review idempotency constraint, including wrapped errors."""
    return _is_unique_constraint_violation(exc, "ledger_entries_review_idem_idx")


def _is_unique_constraint_violation(exc: BaseException, constraint: str) -> bool:
    """Match the named PostgreSQL uniqueness violation through exception wrappers."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if (
            getattr(cur, "sqlstate", None) == "23505"
            and getattr(getattr(cur, "diag", None), "constraint_name", None) == constraint
        ):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def build_intent_review_ledger_payload(
    *,
    request_type: str,
    intent_dict: dict[str, Any],
    council_id: str,
    agent_id: str,
    final_state: str,
    decision: str,
    denial_reason: str = "",
    approved_at: str | None = None,
    denied_at: str | None = None,
    opa: dict[str, Any] | None = None,
    guardrails: dict[str, Any] | None = None,
    policy_evaluation: dict[str, Any] | None = None,
    chairman: dict[str, Any] | None = None,
    code_review: dict[str, Any] | None = None,
    attestation: dict[str, Any] | None = None,
    quorum: dict[str, Any] | None = None,
    debate_rounds: list[dict[str, Any]] | None = None,
    timing: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the schema-v1 consolidated review record.

    Unevaluated trace sections remain empty so a deny-before-review path
    produces a valid record with no votes. ``opa=None`` means no OPA evaluation
    was recorded; it must not manufacture a disabled stage or an allow verdict.
    """
    return {
        "schema_version": SCHEMA_VERSION,
        "request_type": request_type,
        "intent_id": intent_dict.get("intent_id", ""),
        "council_id": council_id,
        "agent_id": agent_id,
        "intent": intent_dict,
        "opa": opa,
        "guardrails": guardrails,
        "policy_evaluation": policy_evaluation or {},
        "chairman": chairman or {},
        "code_review": code_review or {},
        "attestation": attestation or {},
        "quorum": quorum or {},
        "debate_rounds": debate_rounds or [],
        "final": {
            "state": final_state,
            "decision": decision,
            "denial_reason": denial_reason,
            "approved_at": approved_at,
            "denied_at": denied_at,
        },
        "timing": timing or {},
    }
