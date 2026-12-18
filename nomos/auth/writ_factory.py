# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Writ Factory — mints cryptographically signed Writs of Execution.

After the council approves an intent, the factory:
1. Generates a unique writ ID and nonce
2. Computes the intent hash
3. Sets temporal constraints based on risk level
4. Signs the canonical writ bytes with the council's Ed25519 private key
5. Stores writ metadata in the configured durable store
6. Returns the signed shell or tool-call authorization writ
"""

import asyncio
import base64
import json
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from typing import Any, Literal, TypedDict

from nomos.auth.signing_executor import drain_signing
from nomos.crypto.signer_provider import InMemorySigner, SignerProvider
from nomos.level_0.crypto.hashing import ContentHasher
from nomos.level_0.crypto.signing import KeyPair, Signature
from nomos.level_0.types import Intent
from nomos.level_0.types.host_approval import HostApprovalAuthorization
from nomos.level_0.types.runtime_context import ToolRuntimeContext
from nomos.level_0.types.writ import (
    AuthorizationWrit,
    ToolCallWrit,
    ToolCallWritPayload,
    VoteSummary,
    WritOfExecution,
)
from nomos.store.base import DurableStore
from nomos_runtime.shell_line import shell_line_problem
from trusted_executor_contract.models import SHELL_DESTINATION_WRIT_VERSION, is_shell_destination_id

logger = logging.getLogger(__name__)


class WritSigningExpiredError(RuntimeError):
    """The writ's validity window, or the approval behind it, closed before the
    writ could be returned; none was issued."""


class WritPersistenceError(RuntimeError):
    """A configured store did not confirm the write. The Writ was withheld."""


class WritIssuanceAuditError(RuntimeError):
    """A required mint audit entry could not be acknowledged."""


class WritIssuanceEvent(TypedDict):
    """Council's observation of one mint attempt, excluding signed bytes and arguments."""

    intent_id: str
    writ_id: str
    threshold_used: str
    outcome: Literal["started", "completed", "failed"]
    stage: Literal["signing", "store_writ", "link_intent", "validity", "complete"]
    signature_confirmed: bool
    writ_storage: Literal["not_attempted", "acknowledged", "uncertain"]
    intent_link: Literal["not_attempted", "acknowledged", "uncertain"]


# TTL mapping by risk level (seconds)
_TTL_BY_RISK = {
    "low": 300,  # 5 minutes
    "medium": 120,  # 2 minutes
    "high": 60,  # 1 minute
    "critical": 30,  # 30 seconds
}


def _generate_writ_id() -> str:
    """
    Generate a time-sortable writ identifier.

    Format is 'writ-' followed by a 48-bit millisecond timestamp
    and 32-bit random data in hex.

    Returns
    -------
    str
        The generated writ ID.
    """
    ts_ms = int(time.time() * 1000)
    rand = secrets.token_bytes(4)
    return f"writ-{ts_ms:012x}{rand.hex()}"


def _compute_intent_hash(intent: Intent) -> str:
    """
    Compute SHA-256 of canonical intent data.

    Parameters
    ----------
    intent : Intent
        The intent to compute the hash for.

    Returns
    -------
    str
        The computed SHA-256 hex digest.
    """
    hasher = ContentHasher()
    data: dict[str, Any] = {
        "intent_id": intent.intent_id,
        "agent_id": intent.agent_id,
        "action_type": intent.action_type,
        "command": intent.command or "",
        "command_type": intent.command_type or "",
        "packaged_files": [f.content_for_hashing() for f in intent.packaged_files],
        "working_directory": intent.working_directory or "",
        "target_resource": intent.target_resource,
        "description": intent.description,
    }
    if intent.operation is not None:
        data["operation"] = intent.operation.model_dump(mode="json")
    elif intent.target_host:
        data["target_host"] = intent.target_host
    result = hasher.hash_json(data)
    return result.hex_digest


class WritFactory:
    """
    Mints signed Writs of Execution after council approval.

    Dependencies:
    - signer: SignerProvider for signing writs (or council_key_pair for
      back-compat, wrapped in an in-memory signer)
    - council_id: Identifier of the issuing council
    - store: DurableStore for persisting writ metadata (optional)
    - audit_issuance: Records observations in the Council audit ledger (optional)
    """

    def __init__(
        self,
        council_key_pair: KeyPair | None = None,
        council_id: str = "",
        store: DurableStore | None = None,
        *,
        signer: SignerProvider | None = None,
        sign_async: Callable[[SignerProvider, bytes], Awaitable[Signature]] | None = None,
        audit_issuance: Callable[[WritIssuanceEvent], Awaitable[None]] | None = None,
        require_issuance_audit: bool = False,
    ):
        if signer is None:
            if council_key_pair is None:
                raise ValueError("WritFactory requires a signer or a council_key_pair")
            signer = InMemorySigner(council_key_pair)
        self._signer = signer
        self._sign_async = sign_async
        self._council_id = council_id
        self._store = store
        if require_issuance_audit and audit_issuance is None:
            raise ValueError("Required Writ issuance audit must have a recorder")
        self._audit_issuance = audit_issuance
        self._require_issuance_audit = require_issuance_audit

    async def mint_writ(
        self,
        intent: Intent,
        target_agent_id: str,
        threshold_used: str,
        member_votes: list[VoteSummary],
        chairman_risk_level: str,
        ledger_entry_hash: str = "",
        working_directory: str = "",
        still_approved: Callable[[], bool] | None = None,
        authorization_basis: HostApprovalAuthorization | None = None,
    ) -> AuthorizationWrit:
        """
        Mint a new signed writ for an approved intent.

        Parameters
        ----------
        intent : Intent
            The intent that has been approved.
        target_agent_id : str
            The agent authorized to use this writ.
        threshold_used : str
            The threshold mechanism used for approval (e.g., 'quorum').
        member_votes : List[VoteSummary]
            Advisory summary of the council's vote.
        chairman_risk_level : str
            Risk level determined by the chairman.
        ledger_entry_hash : str, optional
            Hash of the corresponding ledger entry, by default "".
        working_directory : str, optional
            Working directory for execution, by default "".
        still_approved : Callable[[], bool], optional
            Checked once the signature has arrived and before anything is
            stored, and again once the writ has been stored. False means the
            approval lapsed while the writ was being signed or stored, and no
            writ is issued.
        authorization_basis : HostApprovalAuthorization, optional
            Validated host-approval provenance to bind into the signed structured
            payload. Its expiry also caps the Writ lifetime. Ordinary Council
            approvals omit this field and retain their existing serialization.

        Returns
        -------
        AuthorizationWrit
            A signed command writ or structured tool-call writ.
        """
        now = time.time()
        risk = chairman_risk_level.lower()
        ttl = float(_TTL_BY_RISK.get(risk, _TTL_BY_RISK["medium"]))

        if authorization_basis is not None:
            if self._store is None:
                raise ValueError("Host-approved Writs require durable storage")
            authorization_basis = HostApprovalAuthorization.model_validate(
                authorization_basis.model_dump(mode="json")
            )
            ttl = min(ttl, authorization_basis.expires_at - now)
            if ttl <= 0:
                raise WritSigningExpiredError("Host approval assertion expired before signing")
        operation = intent.operation
        if authorization_basis is not None and operation is None:
            raise ValueError("host approval authorization requires a structured operation")
        if operation is not None and intent.packaged_files:
            raise ValueError("tool-call writs do not support packaged files")

        writ: AuthorizationWrit
        if operation is None:
            target_host = intent.target_host or None
            if target_host is not None and not is_shell_destination_id(target_host):
                raise ValueError("target_host must be a canonical shell destination ID")
            version_fields: dict[str, Any] = (
                {"writ_version": SHELL_DESTINATION_WRIT_VERSION} if target_host else {}
            )
            # Command Writs carry shell text regardless of the intent's review type.
            command = intent.command or ""
            problem = shell_line_problem(command)
            if problem:
                raise ValueError(problem)
            writ = WritOfExecution(
                target_host=target_host,
                writ_id=_generate_writ_id(),
                intent_hash=_compute_intent_hash(intent),
                command=command,
                working_directory=working_directory or intent.working_directory or "",
                target_agent_id=target_agent_id,
                packaged_files=intent.packaged_files,
                issued_at=now,
                expires_at=now + ttl,
                max_executions=1,
                nonce=secrets.token_hex(32),
                council_id=self._council_id,
                threshold_used=threshold_used,
                member_votes=member_votes,
                chairman_risk_level=risk,
                ledger_entry_hash=ledger_entry_hash,
                **version_fields,
            )
            bytes_to_sign = writ.canonical_bytes()
        else:
            # Only Council-admitted facts may enter the signed payload. Frozen
            # context models still contain mutable lists, so revalidate a fresh
            # snapshot before signing; never infer context from tool arguments.
            runtime_fields: dict[str, Any] = {}
            if intent._trusted_runtime_context is not None:
                runtime_fields["runtime_context"] = ToolRuntimeContext.model_validate(
                    intent._trusted_runtime_context.model_dump(mode="json")
                )
            if authorization_basis is not None:
                runtime_fields["authorization_basis"] = authorization_basis
            payload = ToolCallWritPayload(
                writ_id=_generate_writ_id(),
                intent_hash=_compute_intent_hash(intent),
                operation=operation,
                target_agent_id=target_agent_id,
                issued_at=now,
                expires_at=now + ttl,
                nonce=secrets.token_hex(32),
                council_id=self._council_id,
                threshold_used=threshold_used,
                chairman_risk_level=risk,
                ledger_entry_hash=ledger_entry_hash,
                **runtime_fields,
            )
            writ = ToolCallWrit.from_payload(payload, member_votes=member_votes)
            bytes_to_sign = writ.signed_bytes()

        event: WritIssuanceEvent = {
            "intent_id": intent.intent_id,
            "writ_id": writ.writ_id,
            "threshold_used": threshold_used,
            "outcome": "started",
            "stage": "signing",
            "signature_confirmed": False,
            "writ_storage": "not_attempted",
            "intent_link": "not_attempted",
        }
        await self._record_issuance(event)
        try:
            signed_writ = await self._sign_and_store(
                writ,
                bytes_to_sign,
                intent,
                now,
                ttl,
                still_approved,
                event,
                require_persistence=authorization_basis is not None,
            )
        except Exception:
            event["outcome"] = "failed"
            await self._record_issuance(event)
            raise
        event["outcome"] = "completed"
        await self._record_issuance(event)
        if self._audit_issuance is not None:
            # The ledger write may wait. Recheck authority immediately before
            # handing the Writ back to the caller.
            self._check_validity(now + ttl, still_approved, "while recording its audit")
        return signed_writ

    async def _record_issuance(self, event: WritIssuanceEvent) -> None:
        """Append a snapshot. An audit outage preserves ordinary issuance behavior."""
        if self._audit_issuance is None:
            return
        try:
            await self._audit_issuance(event.copy())
        except Exception as exc:
            logger.warning(
                "Writ audit unconfirmed for intent %s, writ %s, outcome %s: %s",
                event["intent_id"],
                event["writ_id"],
                event["outcome"],
                type(exc).__name__,
            )
            if self._require_issuance_audit:
                raise WritIssuanceAuditError("Required Writ audit could not be confirmed") from exc

    async def _sign_and_store(
        self,
        writ: AuthorizationWrit,
        bytes_to_sign: bytes,
        intent: Intent,
        now: float,
        ttl: float,
        still_approved: Callable[[], bool] | None,
        event: WritIssuanceEvent,
        *,
        require_persistence: bool,
    ) -> AuthorizationWrit:
        """Sign and persist, recording only operations acknowledged by their provider."""
        if self._sign_async is not None:
            signature = await self._sign_async(self._signer, bytes_to_sign)
        else:
            # Standalone callers retain their executor choice, but cancellation
            # cannot abandon the actual signature operation.
            signature = await drain_signing(
                asyncio.create_task(asyncio.to_thread(self._signer.sign, bytes_to_sign))
            )
        event["signature_confirmed"] = True
        event["stage"] = "validity"
        self._check_validity(now + ttl, still_approved, "while waiting for its signature")
        signed_writ = writ.with_signature(signature.signature_bytes.hex())

        # A configured durable store must record the exact Writ before release.
        if self._store is not None:
            try:
                stored_writ = (
                    {
                        **signed_writ.payload().model_dump(mode="json"),
                        "signature": signed_writ.signature,
                    }
                    if isinstance(signed_writ, ToolCallWrit)
                    else signed_writ.model_dump(mode="json")
                )
                event["stage"] = "store_writ"
                event["writ_storage"] = "uncertain"
                await self._store.store_writ(signed_writ.writ_id, stored_writ)
            except Exception as exc:
                logger.warning("Failed to store writ in durable storage: %s", type(exc).__name__)
                raise WritPersistenceError("Writ could not be stored. No writ issued.") from exc

            try:
                # The secondary intent index is separate from the stored Writ.
                event["writ_storage"] = "acknowledged"
                event["stage"] = "link_intent"
                event["intent_link"] = "uncertain"
                await self._store.store_intent(
                    intent.intent_id,
                    {
                        "intent_id": intent.intent_id,
                        "command": intent.command or "",
                        "agent_id": intent.agent_id,
                        "decision": "approved",
                        "writ_id": signed_writ.writ_id,
                        "threshold_used": stored_writ["threshold_used"],
                        "chairman_risk_level": stored_writ["chairman_risk_level"],
                        "decided_at": now,
                    },
                )
                event["intent_link"] = "acknowledged"
                logger.info(
                    "Writ %s minted and stored for intent %s", signed_writ.writ_id, intent.intent_id
                )
            except Exception as e:
                logger.warning("Failed to index the approved intent: %s", type(e).__name__)
                if require_persistence:
                    # Delegated grants require a durable authorization record.
                    # Keep consumption claimed; a partial write is not retried.
                    raise

        stage = event["stage"]
        event["stage"] = "validity"
        self._check_validity(now + ttl, still_approved, "while being stored")
        event["stage"] = (
            stage if "uncertain" in (event["writ_storage"], event["intent_link"]) else "complete"
        )
        return signed_writ

    @staticmethod
    def _check_validity(
        expires_at: float, still_approved: Callable[[], bool] | None, phase: str
    ) -> None:
        """Withhold an expired grant or one whose approval lapsed."""
        if time.time() >= expires_at:
            raise WritSigningExpiredError(
                f"Writ expired {phase}; no writ issued. Retry the request."
            )
        if still_approved is not None and not still_approved():
            raise WritSigningExpiredError(
                "Workflow approval expired during writ mint; no writ issued"
            )

    @staticmethod
    def serialize_writ(writ: AuthorizationWrit) -> str:
        """
        Serialize a writ to a base64-encoded JSON blob.

        This is the opaque token returned to the requesting agent.
        Strips ``member_votes`` since they are advisory-only and not
        covered by the Ed25519 signature — including them would allow
        tampering without invalidating the signature.

        Parameters
        ----------
        writ : AuthorizationWrit
            The command or structured tool-call writ to serialize.

        Returns
        -------
        str
            A base64-encoded JSON string representing the writ.
        """
        data = writ.model_dump(mode="json")
        data.pop("member_votes", None)
        json_bytes = json.dumps(data, separators=(",", ":")).encode("utf-8")
        return base64.b64encode(json_bytes).decode("ascii")

    @staticmethod
    def deserialize_writ(blob: str) -> AuthorizationWrit:
        """
        Deserialize a base64-encoded writ blob into its typed writ model.

        Parameters
        ----------
        blob : str
            The base64-encoded JSON string.

        Returns
        -------
        WritOfExecution
            The parsed command or structured tool-call writ.
        """
        json_bytes = base64.b64decode(blob, validate=True)
        raw = json.loads(json_bytes)
        if isinstance(raw, dict) and "writ_version" in raw:
            version = raw["writ_version"]
            if type(version) is not int or version != SHELL_DESTINATION_WRIT_VERSION:
                return ToolCallWrit.model_validate(raw)
        return WritOfExecution.model_validate(raw)

    @staticmethod
    def writ_expired(blob: str) -> bool:
        """
        Check whether a serialized writ's validity window has closed.

        Parameters
        ----------
        blob : str
            The base64-encoded JSON string.

        Returns
        -------
        bool
            True once the writ's expiry has been reached.
        """
        return time.time() >= WritFactory.deserialize_writ(blob).expires_at
