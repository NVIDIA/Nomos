# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Certified executor evidence verification and prompt rendering."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Callable, Sequence
from typing import Any

import anyio

from nomos.level_0.types.packaged_file import PackagedFile
from nomos.service.errors import DEPENDENCY_TRANSPORT_ERRORS
from nomos.store.base import DurableStore
from trusted_executor_contract import (
    UNAUTHENTICATED_VERIFICATION_STAGES,
    ExecutionEvidence,
    ExecutionResult,
)


class EvidenceStoreUnavailable(str):
    """Typed, payload-safe evidence failure when the trust store cannot be read."""


def _single_line(value: str) -> str:
    """Escape line breaks and other non-printable characters, e.g. ``\\n``."""
    return "".join(
        ch if ch.isprintable() else ch.encode("unicode_escape").decode("ascii") for ch in value
    )


def _truncate_block(value: str, max_chars: int) -> str:
    if len(value) <= max_chars:
        return value
    return value[:max_chars] + f"\n... truncated {len(value) - max_chars} chars ..."


def validate_evidence_payload_matches_result(
    result: ExecutionResult,
    evidence: ExecutionEvidence,
) -> str:
    """Verify signed evidence payload fields and output hashes match the ExecutionResult."""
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


async def _validate_certified_evidence_writ(
    evidence: ExecutionEvidence,
    durable: DurableStore,
) -> str:
    """Bind certified evidence to a writ this council actually minted.

    The executor copies command/council/agent/nonce/signature out of the
    writ blob it was handed. The council's own writ record is the only
    trustworthy source for those fields, so the payload must match it
    exactly, whatever stage the result reached.

    An ``observed`` record is signed by an agent-side integration (the NeMo
    Relay plugin), not an executor. Without a writ it claims none; with one
    it carries only the writ's identity fields, which must match.
    """
    payload = evidence.payload
    observed = payload.result.verification_stage == "observed"
    if not payload.writ_id:
        if not observed:
            return "Certified evidence is missing writ_id"
        if payload.intent_hash or payload.nonce or payload.writ_signature:
            return "Certified evidence carries writ fields without a writ_id"
        return ""
    try:
        writ_data = await durable.get_writ(payload.writ_id)
    except DEPENDENCY_TRANSPORT_ERRORS:
        return EvidenceStoreUnavailable("Certified evidence trust store is unavailable")
    if not writ_data:
        return f"Certified evidence references a writ this council did not issue: {payload.writ_id}"
    identity_checks = (
        ("council_id", writ_data.get("council_id", ""), payload.council_id),
        ("target_agent_id", writ_data.get("target_agent_id", ""), payload.target_agent_id),
        ("nonce", writ_data.get("nonce", ""), payload.nonce),
        ("intent_hash", writ_data.get("intent_hash", ""), payload.intent_hash),
    )
    if observed:
        for name, minted, claimed in identity_checks:
            if minted != claimed:
                return f"Certified evidence {name} does not match the writ issued by this council"
        return ""
    checks = (
        ("council_id", writ_data.get("council_id", ""), payload.council_id),
        ("target_agent_id", writ_data.get("target_agent_id", ""), payload.target_agent_id),
        ("nonce", writ_data.get("nonce", ""), payload.nonce),
        ("signature", writ_data.get("signature", ""), payload.writ_signature),
        ("intent_hash", writ_data.get("intent_hash", ""), payload.intent_hash),
        ("command", writ_data.get("command", ""), payload.command.command),
        (
            "working_directory",
            writ_data.get("working_directory", ""),
            payload.command.working_directory,
        ),
    )
    for name, minted, claimed in checks:
        if minted != claimed:
            return f"Certified evidence {name} does not match the writ issued by this council"
    # The attachment manifest is rendered as certified too, so it must be
    # the packaged-file set the writ actually carried, field for field.
    try:
        minted_packaged = [
            PackagedFile.model_validate(f) for f in writ_data.get("packaged_files") or []
        ]
    except ValueError:
        return "Certified evidence references a writ with an unreadable packaged-file set"
    minted_files = sorted(
        (f.path, f.sha256, f.mode, len(f.decoded_bytes()), f.description) for f in minted_packaged
    )
    claimed_files = sorted(
        (
            a.path,
            a.sha256,
            a.mode,
            a.size_bytes if a.size_bytes is not None else -1,
            a.description,
        )
        for a in payload.attachments
    )
    if minted_files != claimed_files:
        return "Certified evidence attachments do not match the writ issued by this council"
    return ""


async def validate_certified_evidence_result(
    result: ExecutionResult,
    *,
    agent_id: str,
    council_id: str,
    durable_getter: Callable[[], DurableStore | None],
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
    if evidence.payload.result.verification_stage in UNAUTHENTICATED_VERIFICATION_STAGES:
        # The executor stopped before verifying the writ's signature, so the
        # command/council/agent fields it signed are whatever the caller sent.
        return (
            "Certified evidence was signed before writ verification: "
            f"{evidence.payload.result.verification_stage or '(empty)'}"
        )
    if evidence.payload.council_id != council_id:
        return "Certified evidence council_id does not match request council_id"
    if evidence.payload.target_agent_id != agent_id:
        return "Certified evidence target_agent_id does not match request agent_id"
    if not evidence.verify():
        return "Certified evidence signature verification failed"
    try:
        durable = durable_getter()
        trusted = await durable.get_trusted_executor(evidence.key_fingerprint) if durable else None
    except DEPENDENCY_TRANSPORT_ERRORS:
        return EvidenceStoreUnavailable("Certified evidence trust store is unavailable")
    if durable is None:
        return EvidenceStoreUnavailable(
            "Cannot verify certified evidence because Redis is unavailable"
        )
    if not trusted:
        return f"Certified evidence executor is not registered: {evidence.key_fingerprint}"
    if trusted.get("enabled") != "1":
        return f"Certified evidence executor is disabled: {evidence.key_fingerprint}"
    if trusted.get("public_key_hex", "").lower() != evidence.public_key_hex.lower():
        return "Certified evidence public key does not match registered executor key"
    writ_error = await _validate_certified_evidence_writ(evidence, durable)
    if writ_error:
        return writ_error
    return validate_evidence_payload_matches_result(result, evidence)


def render_certified_evidence(
    result: ExecutionResult,
    evidence: ExecutionEvidence,
) -> str:
    """Render verified executor evidence for the LLM council prompt."""
    payload = evidence.payload
    stdout = _truncate_block(result.stdout, 4000)
    stderr = _truncate_block(result.stderr, 2000)
    # Signed fields are rendered one per line; a line break inside one would
    # let its content forge further lines of this block.
    attachments = ", ".join(
        f"{_single_line(item.path)} sha256={_single_line(item.sha256)} "
        f"mode={_single_line(item.mode)}"
        for item in payload.attachments
    )
    return (
        "CERTIFIED EXECUTOR EVIDENCE "
        f"(signature verified, executor_key={evidence.key_fingerprint[:16]}):\n"
        "verified_by_council: executor Ed25519 signature, registered public key, "
        "signed command/result payload, and stdout/stderr hashes matched\n"
        "trust_assumption: this certifies the named trusted executor returned this "
        "result; it relies on the executor private key remaining secure\n"
        f"executor_id: {_single_line(payload.executor_id)}\n"
        f"writ_id: {_single_line(payload.writ_id)}\n"
        f"council_id: {_single_line(payload.council_id)}\n"
        f"command: {_single_line(payload.command.command)}\n"
        f"working_directory: {_single_line(payload.command.working_directory)}\n"
        f"attachments: {attachments or '(none)'}\n"
        f"success: {result.success}\n"
        f"exit_code: {result.exit_code}\n"
        f"verification_stage: {_single_line(result.verification_stage)}\n"
        f"stdout_sha256: {payload.result.stdout_sha256}\n"
        f"stderr_sha256: {payload.result.stderr_sha256}\n"
        f"stdout:\n{stdout or '(empty)'}\n"
        f"stderr:\n{stderr or '(empty)'}"
    )


def _summarize_certified_evidence(
    result: ExecutionResult,
    evidence: ExecutionEvidence,
) -> dict[str, Any]:
    return {
        "executor_id": evidence.payload.executor_id,
        "executor_key_fingerprint": evidence.key_fingerprint,
        "writ_id": evidence.payload.writ_id,
        "command": evidence.payload.command.command,
        "success": result.success,
        "exit_code": result.exit_code,
        "stdout_sha256": evidence.payload.result.stdout_sha256,
        "stderr_sha256": evidence.payload.result.stderr_sha256,
    }


async def verify_certified_evidence_batch(
    results: Sequence[ExecutionResult],
    *,
    agent_id: str,
    council_id: str,
    durable_getter: Callable[[], DurableStore | None],
    max_concurrency: int = 4,
) -> tuple[list[dict[str, Any]], list[str], str]:
    """Verify a batch of certified evidence results concurrently with bounded parallelism.

    Preserves deterministic input-order accepted prefix and returns the first
    input-order validation error. Cancels and drains all sibling tasks on
    exception or caller cancellation so no task outlives request_scope().
    """
    if max_concurrency < 1:
        raise ValueError("max_concurrency must be positive")
    if not results:
        return [], [], ""

    sem = asyncio.Semaphore(max_concurrency)

    async def _check(item: ExecutionResult) -> str:
        async with sem:
            return await validate_certified_evidence_result(
                item,
                agent_id=agent_id,
                council_id=council_id,
                durable_getter=durable_getter,
            )

    tasks = [asyncio.create_task(_check(item)) for item in results]

    async def _cancel_and_drain(remaining: list[asyncio.Task[str]]) -> None:
        if not remaining:
            return
        cancellation: asyncio.CancelledError | None = None
        for task in remaining:
            if not task.done():
                task.cancel()
        while True:
            pending = [t for t in remaining if not t.done()]
            if not pending:
                break
            try:
                with anyio.CancelScope(shield=cancellation is not None):
                    await asyncio.shield(asyncio.gather(*pending, return_exceptions=True))
            except asyncio.CancelledError as cancel_exc:
                if cancellation is None:
                    cancellation = cancel_exc
        # Consume any finished sibling exceptions so Python does not emit
        # "Task exception was never retrieved" when an earlier index stopped first.
        for task in remaining:
            if task.done() and not task.cancelled():
                task.exception()
        if cancellation is not None:
            raise cancellation from None

    certified_summaries: list[dict[str, Any]] = []
    certified_rendered: list[str] = []
    for idx, (result, task) in enumerate(zip(results, tasks, strict=True)):
        try:
            error = await task
        except BaseException as exc:
            await _cancel_and_drain(tasks[idx + 1 :])
            if isinstance(exc, asyncio.CancelledError):
                raise exc from None
            raise

        if error:
            await _cancel_and_drain(tasks[idx + 1 :])
            return certified_summaries, certified_rendered, error
        evidence = result.evidence
        if evidence is None:
            await _cancel_and_drain(tasks[idx + 1 :])
            return (
                certified_summaries,
                certified_rendered,
                "Certified evidence is missing signature",
            )
        certified_rendered.append(render_certified_evidence(result, evidence))
        certified_summaries.append(_summarize_certified_evidence(result, evidence))

    return certified_summaries, certified_rendered, ""
