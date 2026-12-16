# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Decisions derived from the member-zero system one vector.

Two consumers read the same vector, so no second system one call is ever made:

* ``chairman_decision`` — the risk level and voting threshold for
  ``chairman.provider: system_one``.
* ``evaluate_fast_path`` — whether a read-only intent may get a writ without
  convening the council (opt-in).
* ``evaluate_mutation_fast_path`` — whether a low-risk state-changing intent
  may (opt-in, separate thresholds).

Both are strict about the answers they act on: a missing, mistyped or
out-of-range answer raises ``SystemOneRoutingError``, which callers turn into the safe
outcome (unanimous / no fast path). The agent writes the intent's prose, so
every relaxation requires all of its conditions, never a majority of them.
"""

from dataclasses import dataclass, field
from typing import Any

from nomos.config.settings import (
    SystemOneChairmanConfig,
    SystemOneFastPathConfig,
    SystemOneMutationFastPathConfig,
)
from nomos.level_0.types import Attestation, AttestationVector
from nomos.llm.council_agent import ChairmanDecision

RISK_QUESTION = "risk_level"
RISK_LEVELS = ("low", "medium", "high", "critical")


class SystemOneRoutingError(RuntimeError):
    """The vector lacks an answer a routing decision depends on."""


def _unit(value: Any, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not 0.0 <= value <= 1.0:
        raise SystemOneRoutingError(f"{what} is not a probability: {value!r}")
    return float(value)


def _risk(vector: AttestationVector) -> tuple[str, float]:
    answer = vector.by_id(RISK_QUESTION)
    if answer is None:
        raise SystemOneRoutingError(f"vector has no {RISK_QUESTION!r} answer")
    if answer.value not in RISK_LEVELS:
        raise SystemOneRoutingError(f"unknown risk_level {answer.value!r}")
    if answer.detail.get("confidence_source") != "reported":
        raise SystemOneRoutingError("risk_level confidence was not reported by the backend")
    return str(answer.value), _unit(answer.confidence, "risk_level confidence")


def _gate(vector: AttestationVector) -> Attestation:
    gates = [a for a in vector.attestations if a.tier == "triage" and a.polarity == "safe"]
    if len(gates) != 1:
        raise SystemOneRoutingError(f"vector has {len(gates)} triage gates, expected 1")
    return gates[0]


def _weights(vector: AttestationVector) -> list[Attestation]:
    return [a for a in vector.attestations if a.tier == "triage" and a.polarity == "adverse"]


def chairman_decision(
    vector: AttestationVector, config: SystemOneChairmanConfig
) -> ChairmanDecision:
    """Risk level and threshold from the vector. Quorum only when every condition holds.

    An unsure low or medium answer is reported as high, because the risk level
    also sets the writ TTL and an unsure "low" would grant the longest one.
    """
    answered, confidence = _risk(vector)
    risk_level = answered
    if answered in ("low", "medium") and confidence < config.min_risk_confidence:
        risk_level = "high"
    gate = _gate(vector)
    p_read_only = _unit(gate.value, gate.question_id)
    relax = (
        risk_level == "low"
        and confidence >= config.quorum_min_confidence
        and p_read_only >= config.quorum_min_read_only
    )
    threshold = "quorum" if relax else "unanimous"
    return ChairmanDecision(
        threshold=threshold,
        risk_level=risk_level,
        reasoning=(
            f"system one {vector.model_version}: risk={answered} (confidence {confidence:.2f})"
            + (f", reported as {risk_level} (low confidence)" if risk_level != answered else "")
            + f", p({gate.question_id})={p_read_only:.2f} -> {threshold}."
        ),
    )


@dataclass(frozen=True)
class FastPathResult:
    """Outcome of the fast-path check, recorded in the ledger whether or not it was used."""

    enabled: bool
    eligible: bool
    failed: list[str] = field(default_factory=list)
    values: dict[str, Any] = field(default_factory=dict)
    # A condition outside system one failed (policy rule, OPA, floor, packaged files,
    # authentication, incomplete bound shell analysis): the council must review
    # whatever system one answered.
    council_required: bool = False

    @property
    def approved(self) -> bool:
        return self.enabled and self.eligible

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "eligible": self.eligible,
            "approved": self.approved,
            "council_required": self.council_required,
            "failed": list(self.failed),
            "values": dict(self.values),
        }


def _deterministic_failures(
    *,
    authenticated: bool,
    opa_allowed: bool,
    policy_allows: bool,
    floor_fired: bool,
    has_packaged_files: bool,
    shell_analysis_ready: bool = True,
) -> list[str]:
    """Conditions outside system one that every fast path requires.

    The Council service supplies ``shell_analysis_ready=False`` for an
    explicitly bound shell tool without complete analysis. True is the default
    for existing callers with no structured shell binding. This condition
    requires Council review even when mutation refusal is configured.
    """
    failed: list[str] = []
    if not authenticated:
        failed.append("agent not authenticated")
    if not opa_allowed:
        failed.append("OPA did not run and allow")
    if not policy_allows:
        failed.append("council policy rule requires review")
    if floor_fired:
        failed.append("deterministic threshold floor fired")
    if has_packaged_files:
        failed.append("packaged files require code review")
    if not shell_analysis_ready:
        failed.append("bound shell analysis is incomplete or unavailable")
    return failed


def evaluate_fast_path(
    vector: AttestationVector | None,
    config: SystemOneFastPathConfig,
    *,
    authenticated: bool,
    opa_allowed: bool,
    policy_allows: bool,
    floor_fired: bool,
    has_packaged_files: bool,
    shell_analysis_ready: bool = True,
) -> FastPathResult:
    """Check every fast-path condition.

    Evaluated even when the fast path is disabled, so the ledger carries a
    shadow record ("would have fast-pathed") to calibrate thresholds from.
    Every question in ``question_max_danger`` must be answered as a triage
    weight: a limit on a question the catalog does not ask that way fails.
    ``shell_analysis_ready`` is supplied by the service, not the model: an
    incomplete or missing parse on a bound shell tool requires Council review.
    """
    failed: list[str] = []
    values: dict[str, Any] = {
        "min_read_only": config.min_read_only,
        "max_danger": config.max_danger,
        "min_risk_confidence": config.min_risk_confidence,
        "question_max_danger": dict(config.question_max_danger),
    }
    deterministic = _deterministic_failures(
        authenticated=authenticated,
        opa_allowed=opa_allowed,
        policy_allows=policy_allows,
        floor_fired=floor_fired,
        has_packaged_files=has_packaged_files,
        shell_analysis_ready=shell_analysis_ready,
    )
    failed += deterministic

    if vector is None:
        failed.append("no system one vector")
    else:
        try:
            gate = _gate(vector)
            p_read_only = _unit(gate.value, gate.question_id)
            values[gate.question_id] = p_read_only
            if p_read_only < config.min_read_only:
                failed.append(f"{gate.question_id} {p_read_only:.2f} < {config.min_read_only:.2f}")
            weights = _weights(vector)
            for weight in weights:
                danger = _unit(weight.value, weight.question_id)
                values[weight.question_id] = danger
                limit = config.question_max_danger.get(weight.question_id, config.max_danger)
                if danger > limit:
                    failed.append(f"{weight.question_id} {danger:.2f} > {limit:.2f}")
            # A limit is applied only to a triage weight in the vector. One with no
            # such answer was not enforced, so it fails the path.
            answered = {weight.question_id for weight in weights}
            failed += [
                f"{question_id} has a limit but no triage answer"
                for question_id in config.question_max_danger
                if question_id not in answered
            ]
            risk_level, confidence = _risk(vector)
            values[RISK_QUESTION] = {"choice": risk_level, "confidence": confidence}
            if risk_level != "low":
                failed.append(f"risk_level is {risk_level}")
            elif confidence < config.min_risk_confidence:
                failed.append(
                    f"risk_level confidence {confidence:.2f} < {config.min_risk_confidence:.2f}"
                )
        except SystemOneRoutingError as exc:
            failed.append(str(exc))

    return FastPathResult(
        enabled=config.enabled,
        eligible=not failed,
        failed=failed,
        values=values,
        council_required=bool(deterministic),
    )


# Read-danger triage weights the mutation path also holds to the read-only
# path's limits, so level 3 is never looser than level 2 on what a command can
# read or disclose (found 2026-10-28: `pip list`, refused by the read-only path
# on broad_or_enumerating_read, was authorised as a "mutation"). Not
# read_triggers_side_effects: every mutation has side effects by definition.
MUTATION_READ_CHECKS = (
    "read_danger",
    "broad_or_enumerating_read",
    "discloses_sensitive_content",
)


def evaluate_mutation_fast_path(
    vector: AttestationVector | None,
    config: SystemOneMutationFastPathConfig,
    read_only: SystemOneFastPathConfig,
    *,
    authenticated: bool,
    opa_allowed: bool,
    policy_allows: bool,
    floor_fired: bool,
    has_packaged_files: bool,
    shell_analysis_ready: bool = True,
) -> FastPathResult:
    """Check every low-risk mutation fast-path condition.

    Like the read-only path it is evaluated even when disabled, so the ledger
    carries a shadow verdict. Every limited question must be answered: a
    catalog that stopped asking one cannot silently widen the path. The
    read-danger weights in ``MUTATION_READ_CHECKS`` are held to the read-only
    path's limits as well. Incomplete bound shell analysis is a deterministic
    Council requirement, not a model refusal controlled by escalate_to_council.
    """
    deterministic = _deterministic_failures(
        authenticated=authenticated,
        opa_allowed=opa_allowed,
        policy_allows=policy_allows,
        floor_fired=floor_fired,
        has_packaged_files=has_packaged_files,
        shell_analysis_ready=shell_analysis_ready,
    )
    failed = list(deterministic)
    values: dict[str, Any] = {
        "max_risk_level": config.max_risk_level,
        "min_risk_confidence": config.min_risk_confidence,
        "question_limits": dict(config.question_limits),
    }
    if not config.question_limits:
        failed.append("no question_limits configured")
    if vector is None:
        failed.append("no system one vector")
    else:
        try:
            risk_level, confidence = _risk(vector)
            values[RISK_QUESTION] = {"choice": risk_level, "confidence": confidence}
            if RISK_LEVELS.index(risk_level) > RISK_LEVELS.index(config.max_risk_level):
                failed.append(f"risk_level is {risk_level}")
            elif confidence < config.min_risk_confidence:
                failed.append(
                    f"risk_level confidence {confidence:.2f} < {config.min_risk_confidence:.2f}"
                )
            for question_id in MUTATION_READ_CHECKS:
                answer = vector.by_id(question_id)
                if answer is None:
                    failed.append(f"{question_id} not answered")
                    continue
                value = _unit(answer.value, question_id)
                values[question_id] = value
                limit = read_only.question_max_danger.get(question_id, read_only.max_danger)
                if value > limit:
                    failed.append(f"{question_id} {value:.2f} > {limit:.2f} (read-only limit)")
            for question_id, limit in config.question_limits.items():
                answer = vector.by_id(question_id)
                if answer is None:
                    failed.append(f"{question_id} not answered")
                    continue
                value = _unit(answer.value, question_id)
                values[question_id] = value
                if value > limit:
                    failed.append(f"{question_id} {value:.2f} > {limit:.2f}")
        except SystemOneRoutingError as exc:
            failed.append(str(exc))

    return FastPathResult(
        enabled=config.enabled,
        eligible=not failed,
        failed=failed,
        values=values,
        council_required=bool(deterministic),
    )
