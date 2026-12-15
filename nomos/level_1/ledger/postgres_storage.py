# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
PostgreSQL-backed ledger storage for concurrent council replicas.

The append critical section runs inside one database transaction:

    SELECT ... FOR UPDATE on the chain row   (the lock; the row carries the
                                              head sequence and hash)
    -> builder constructs/hashes/signs the next entry (in-transaction)
    -> INSERT entry and UPDATE chain head     (one statement)
    -> COMMIT

Retries with bounded backoff on serialization/lock/connection failures and
fails closed (LedgerAppendError) when the budget is exhausted — no partial
entries, no writ minting. The (chain_id, sequence) primary key makes chain
forks structurally impossible even under a locking bug.

Synchronous psycopg by design: every append call site is synchronous code
that already runs inside thread-offloaded request paths.
"""

from __future__ import annotations

import logging
import os
import random
import time
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from nomos.level_0.crypto import ContentHash

from .entry import LedgerEntry
from .storage import AtomicLedgerStorage, ChainHead, EntryBuilder, GenesisBuilder, LedgerAppendError

if TYPE_CHECKING:
    from collections.abc import Iterator

    import psycopg
    from psycopg_pool import ConnectionPool

logger = logging.getLogger(__name__)

_SELECT_COLUMNS = (
    "sequence, entry_type, payload_json, metadata_json, previous_hash, "
    "entry_hash, signatures_json, entry_timestamp_iso"
)


@dataclass(frozen=True)
class LedgerRetryPolicy:
    """Bounded retry for append transactions."""

    max_attempts: int = 5
    base_delay_s: float = 0.05
    max_delay_s: float = 0.8
    total_deadline_s: float = 3.0

    def delay_for(self, attempt: int) -> float:
        backoff = min(self.base_delay_s * (2**attempt), self.max_delay_s)
        jitter: float = random.uniform(0, 0.025)  # noqa: S311 # nosec B311 - jitter, not crypto
        return float(backoff) + jitter


def _retryable_errors() -> tuple[type[Exception], ...]:
    import psycopg
    from psycopg import errors

    return (
        errors.SerializationFailure,
        errors.DeadlockDetected,
        errors.LockNotAvailable,
        errors.UniqueViolation,
        psycopg.OperationalError,
    )


_AUDIT_IDEMPOTENCY_INDEXES = {
    "ledger_entries_review_idem_idx",
    "ledger_entries_writ_event_idem_idx",
}


def _is_duplicate_audit_event(exc: Exception) -> bool:
    diag = getattr(exc, "diag", None)
    return getattr(diag, "constraint_name", None) in _AUDIT_IDEMPOTENCY_INDEXES


class _HeadLinkError(LedgerAppendError):
    """The entry does not link to the head entry as stored; nothing was written."""


class PostgresLedgerStorage(AtomicLedgerStorage):
    """One canonical hash-linked chain per chain_id, safe for many writers."""

    def __init__(
        self,
        pool: ConnectionPool,
        chain_id: str,
        *,
        council_id: str = "",
        writer_instance_id: str | None = None,
        lock_timeout_ms: int = 2000,
        statement_timeout_ms: int = 5000,
        retry: LedgerRetryPolicy | None = None,
    ):
        self._pool = pool
        self._chain_id = chain_id
        self._council_id = council_id or chain_id.removeprefix("ledger-")
        self._writer_instance_id = (
            writer_instance_id or os.environ.get("HOSTNAME") or f"writer-{uuid.uuid4().hex[:8]}"
        )
        self._lock_timeout_ms = int(lock_timeout_ms)
        self._statement_timeout_ms = int(statement_timeout_ms)
        self._retry = retry or LedgerRetryPolicy()
        # The chain row's head hash is used in place of reading the head entry
        # only after this process has seen the two agree once, and no longer
        # once an entry built from it is refused.
        self._row_head_trusted = False
        self._row_head_mismatch_reported = False

    # ── AtomicLedgerStorage ────────────────────────────────────────────

    def append_atomic(self, build: EntryBuilder) -> LedgerEntry:
        retryable = _retryable_errors()
        deadline = time.monotonic() + self._retry.total_deadline_s
        last_error: Exception | None = None

        for attempt in range(self._retry.max_attempts):
            try:
                return self._append_once(build)
            except _HeadLinkError as exc:
                # Rolled back, and the chain row is no longer trusted: the next
                # attempt builds from the head entry itself.
                last_error = exc
            except retryable as exc:
                if _is_duplicate_audit_event(exc):
                    # Return the conflict to the caller for receipt validation.
                    # A retry would only re-sign and hit the same unique index.
                    raise
                last_error = exc
                delay = self._retry.delay_for(attempt)
                if time.monotonic() + delay >= deadline:
                    break
                logger.warning(
                    "ledger append attempt %d/%d failed (%s); retrying in %.0fms",
                    attempt + 1,
                    self._retry.max_attempts,
                    exc.__class__.__name__,
                    delay * 1000,
                )
                time.sleep(delay)

        raise LedgerAppendError(
            f"ledger append failed after retries for chain {self._chain_id}: {last_error}"
        ) from last_error

    def _append_once(self, build: EntryBuilder) -> LedgerEntry:
        started = time.perf_counter()
        with self._pool.connection() as conn, conn.transaction():
            self._set_local_timeouts(conn)
            lock_requested = time.perf_counter()
            row = conn.execute(
                "SELECT current_head_sequence, current_head_hash FROM ledger_chains "
                "WHERE chain_id = %s FOR UPDATE",
                (self._chain_id,),
            ).fetchone()
            lock_acquired = time.perf_counter()
            if row is None:
                raise LedgerAppendError(
                    f"chain {self._chain_id} not initialized; call initialize() first"
                )
            head_sequence, head_hash = row
            head: LedgerEntry | ChainHead | None
            if head_sequence is None:
                head = None
            elif head_hash and self._row_head_trusted:
                # The chain row is written in the same transaction as each entry,
                # so it already holds what the next entry links to. Reading the
                # head entry back would be one more round trip under the lock.
                head = ChainHead(int(head_sequence), ContentHash.from_string(head_hash))
            else:
                head = self._fetch_entry(conn, head_sequence)
                self._check_row_head(head, head_hash)

            build_started = time.perf_counter()
            entry = build(head)
            build_ms = (time.perf_counter() - build_started) * 1000

            self._insert_entry_and_advance_head(conn, entry)
        committed = time.perf_counter()
        # The chain row lock is the one section every replica shares; these three
        # numbers say whether an append waited for it, held it, or spent it signing.
        logger.info(
            "ledger_append_timing chain=%s seq=%s setup_ms=%.1f lock_wait_ms=%.1f "
            "build_sign_ms=%.1f lock_hold_ms=%.1f",
            self._chain_id,
            entry.sequence,
            (lock_requested - started) * 1000,
            (lock_acquired - lock_requested) * 1000,
            build_ms,
            (committed - lock_acquired) * 1000,
        )
        return entry

    def _check_row_head(self, head: LedgerEntry | None, row_hash: str | None) -> None:
        """Start trusting the chain row's head hash once it matches the head entry.

        A row that disagrees with the entry it points at is left untrusted, so
        appends keep linking to the entry itself, as they always did.
        """
        if head is None or head.content_hash is None or not row_hash:
            return
        if str(head.content_hash) == row_hash:
            self._row_head_trusted = True
        elif not self._row_head_mismatch_reported:
            self._row_head_mismatch_reported = True
            logger.error(
                "chain %s: head hash on the chain row does not match entry %s; "
                "the row will not be used to build entries",
                self._chain_id,
                head.sequence,
            )

    def initialize_atomic(self, build_genesis: GenesisBuilder) -> LedgerEntry:
        with self._pool.connection() as conn, conn.transaction():
            self._set_local_timeouts(conn)
            # The chain row may not exist yet, so FOR UPDATE alone cannot
            # serialize first-boot races; the advisory lock can.
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (self._chain_id,),
            )
            conn.execute(
                "INSERT INTO ledger_chains (chain_id, council_id, created_by) "
                "VALUES (%s, %s, %s) ON CONFLICT (chain_id) DO NOTHING",
                (self._chain_id, self._council_id, self._writer_instance_id),
            )
            row = conn.execute(
                "SELECT current_head_sequence FROM ledger_chains WHERE chain_id = %s FOR UPDATE",
                (self._chain_id,),
            ).fetchone()
            if row is not None and row[0] is not None:
                existing = self._fetch_entry(conn, 0)
                if existing is None:
                    raise LedgerAppendError(
                        f"chain {self._chain_id} has a head but no genesis entry"
                    )
                return existing

            genesis = build_genesis()
            self._insert_entry(conn, genesis)
            conn.execute(
                "UPDATE ledger_chains SET current_head_sequence = %s, current_head_hash = %s "
                "WHERE chain_id = %s",
                (genesis.sequence, str(genesis.content_hash), self._chain_id),
            )
        return genesis

    # ── LedgerStorage (read side) ──────────────────────────────────────

    def append(self, entry: LedgerEntry) -> None:
        raise NotImplementedError(
            "PostgresLedgerStorage only supports append_atomic(); the in-process "
            "read-head-then-append pattern would fork the chain under concurrency"
        )

    def get(self, sequence: int) -> LedgerEntry | None:
        with self._pool.connection() as conn:
            return self._fetch_entry(conn, sequence)

    def get_head(self) -> LedgerEntry | None:
        with self._pool.connection() as conn:
            row = conn.execute(
                "SELECT current_head_sequence FROM ledger_chains WHERE chain_id = %s",
                (self._chain_id,),
            ).fetchone()
            if row is None or row[0] is None:
                return None
            return self._fetch_entry(conn, row[0])

    def length(self) -> int:
        with self._pool.connection() as conn:
            row = conn.execute(
                "SELECT current_head_sequence FROM ledger_chains WHERE chain_id = %s",
                (self._chain_id,),
            ).fetchone()
        if row is None or row[0] is None:
            return 0
        return int(row[0]) + 1

    def get_review_by_intent(self, intent_id: str) -> LedgerEntry | None:
        """Read the row protected by the consolidated-review unique index."""
        with self._pool.connection() as conn:
            row = conn.execute(
                f"SELECT {_SELECT_COLUMNS} FROM ledger_entries "  # noqa: S608 # nosec B608 - static cols
                "WHERE chain_id = %s AND entry_type = 'intent_review_recorded' "
                "AND payload_json ->> 'intent_id' = %s",
                (self._chain_id, intent_id),
            ).fetchone()
        return self._row_to_entry(row) if row is not None else None

    def get_writ_issuance_event(self, event_id: str) -> LedgerEntry | None:
        """Read the event protected by the Writ issuance unique index."""
        with self._pool.connection() as conn:
            row = conn.execute(
                f"SELECT {_SELECT_COLUMNS} FROM ledger_entries "  # noqa: S608 # nosec B608 - static cols
                "WHERE chain_id = %s AND entry_type = 'writ_issuance_recorded' "
                "AND payload_json ->> 'event_id' = %s",
                (self._chain_id, event_id),
            ).fetchone()
        return self._row_to_entry(row) if row is not None else None

    def get_descending(self, start: int, limit: int) -> list[LedgerEntry]:
        if limit <= 0 or start < 0:
            return []
        with self._pool.connection() as conn:
            rows = conn.execute(
                f"SELECT {_SELECT_COLUMNS} FROM ledger_entries "  # noqa: S608 # nosec B608 - static cols
                "WHERE chain_id = %s AND sequence <= %s ORDER BY sequence DESC LIMIT %s",
                (self._chain_id, start, limit),
            ).fetchall()
        return [self._row_to_entry(row) for row in rows]

    def iterate(self) -> Iterator[LedgerEntry]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                f"SELECT {_SELECT_COLUMNS} FROM ledger_entries "  # noqa: S608 # nosec B608 - static cols
                "WHERE chain_id = %s ORDER BY sequence",
                (self._chain_id,),
            ).fetchall()
        for row in rows:
            yield self._row_to_entry(row)

    # ── internals ──────────────────────────────────────────────────────

    def _set_local_timeouts(self, conn: psycopg.Connection) -> None:
        # SET LOCAL does not accept bind parameters; both values are ints
        # validated by config. One statement, one round trip.
        conn.execute(
            f"SET LOCAL lock_timeout = '{self._lock_timeout_ms}ms'; "
            f"SET LOCAL statement_timeout = '{self._statement_timeout_ms}ms'"
        )

    _INSERT_ENTRY_SQL = (
        "INSERT INTO ledger_entries (chain_id, sequence, entry_type, payload_json, "
        "metadata_json, previous_hash, entry_hash, signatures_json, signer_key_id, "
        "writer_instance_id, entry_timestamp_iso) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
    )

    def _entry_params(self, entry: LedgerEntry) -> tuple[Any, ...]:
        from psycopg.types.json import Json

        data = entry.to_dict()
        return (
            self._chain_id,
            entry.sequence,
            data["entry_type"],
            Json(data["payload"]),
            Json(data["metadata"]),
            data["previous_hash"],
            data["content_hash"],
            Json(data["signatures"]),
            entry.signatures[0].signer_id if entry.signatures else None,
            self._writer_instance_id,
            data["timestamp"],
        )

    def _insert_entry(self, conn: psycopg.Connection, entry: LedgerEntry) -> None:
        conn.execute(self._INSERT_ENTRY_SQL, self._entry_params(entry))

    def _insert_entry_and_advance_head(self, conn: psycopg.Connection, entry: LedgerEntry) -> None:
        """Insert the entry and move the chain head in one statement.

        The head moves only if the entry links to the head entry as stored.
        An entry built from the chain row is checked here, in the statement
        that writes it, so a row changed outside the append path cannot put
        an entry on the chain that links to something else.
        """
        cursor = conn.execute(
            f"WITH inserted AS ({self._INSERT_ENTRY_SQL} RETURNING sequence) "  # noqa: S608 # nosec B608 - static SQL
            "UPDATE ledger_chains SET current_head_sequence = inserted.sequence, "
            "current_head_hash = %s FROM inserted WHERE chain_id = %s "
            # One primary-key lookup, evaluated once before the update.
            "AND (SELECT head.entry_hash FROM ledger_entries AS head "
            "WHERE head.chain_id = %s AND head.sequence = %s) = %s",
            (
                *self._entry_params(entry),
                str(entry.content_hash),
                self._chain_id,
                self._chain_id,
                entry.sequence - 1,
                str(entry.previous_hash) if entry.previous_hash else None,
            ),
        )
        if cursor.rowcount != 1:
            # Raising rolls the insert back with the rest of the transaction.
            self._row_head_trusted = False
            raise _HeadLinkError(
                f"chain {self._chain_id}: head did not advance to sequence {entry.sequence}"
            )

    def _fetch_entry(self, conn: psycopg.Connection, sequence: int) -> LedgerEntry | None:
        row = conn.execute(
            f"SELECT {_SELECT_COLUMNS} FROM ledger_entries "  # noqa: S608 # nosec B608 - static cols
            "WHERE chain_id = %s AND sequence = %s",
            (self._chain_id, sequence),
        ).fetchone()
        if row is None:
            return None
        return self._row_to_entry(row)

    @staticmethod
    def _row_to_entry(row: tuple[Any, ...]) -> LedgerEntry:
        (
            sequence,
            entry_type,
            payload,
            metadata,
            previous_hash,
            entry_hash,
            signatures,
            timestamp_iso,
        ) = row
        return LedgerEntry.from_dict(
            {
                "sequence": sequence,
                "entry_type": entry_type,
                "payload": payload,
                "metadata": metadata,
                "previous_hash": previous_hash,
                "content_hash": entry_hash,
                "signatures": signatures,
                "timestamp": timestamp_iso,
            }
        )
