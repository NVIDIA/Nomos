# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Per-activation, in-memory SQLite repository.

Evidence records, the call journal, writ claims, turns and conversations live
in one SQLite ``:memory:`` database owned by the worker process. Nothing is
written to disk, and nothing outlives the worker: a new activation starts empty.
Records are immutable BLOBs written in the same transaction as the journal
entry that produced them.

One worker can serve many native Agents. Each Agent UUID isolates its evidence,
journal, denial count, blocked flag and quotas. Completed provider tool-call
IDs bind immutable request snapshots to H3 without reading identity from prompts.
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from .records import CATALOG_KINDS
from .settings import LIVE_CALL_BINDING_BYTES, Limits
from .wire import canonical, sha256_hex

MAX_REFUSAL_RECORDS = 200
_UNFINISHED = {"dispatching": "execution_unknown", "authorizing": "authorization_interrupted"}


class StoreError(RuntimeError):
    pass


@dataclass(frozen=True)
class Turn:
    """An immutable request snapshot; ``token`` is an internal database key, never a model field."""

    token: str
    conversation: str
    citable: frozenset[str]  # conversations whose evidence this turn may cite
    user_request: str
    user_request_truncated: bool = False
    tools_sha256: str | None = None  # the request's tool list, when tool_definitions is on (see tool_list)
    tools_kept: bool = False  # whether that list was admitted for this turn's conversation
    user_request_omissions: tuple[str, ...] = ()


class EvidenceStore:
    def __init__(self, owner: tuple[str, str, str], limits: Limits):
        """Create the activation-local SQLite schema; no evidence or request state persists to disk."""
        self.owner, self.limits = owner, limits
        self.db: sqlite3.Connection | None = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE conversations (
                id TEXT PRIMARY KEY, created REAL NOT NULL,
                denials INTEGER NOT NULL DEFAULT 0, blocked INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE host_scopes (conversation TEXT PRIMARY KEY, expires REAL NOT NULL);
            CREATE TABLE turns (
                token TEXT PRIMARY KEY, conversation TEXT NOT NULL, citable TEXT NOT NULL,
                user_request TEXT NOT NULL, user_request_truncated INTEGER NOT NULL,
                created REAL NOT NULL, expires REAL NOT NULL, tools_sha256 TEXT,
                tools_kept INTEGER NOT NULL DEFAULT 0, user_request_omissions TEXT NOT NULL);
            CREATE TABLE tool_lists (sha256 TEXT PRIMARY KEY, tools BLOB NOT NULL);
            CREATE TABLE records (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL, conversation TEXT,
                kind TEXT NOT NULL, status TEXT NOT NULL,
                created REAL NOT NULL, expires REAL NOT NULL,
                record BLOB NOT NULL, digest TEXT NOT NULL,
                citation TEXT NOT NULL DEFAULT 'not_submitted');
            CREATE TABLE calls (
                conversation TEXT NOT NULL, id TEXT NOT NULL, request_hash TEXT NOT NULL, state TEXT NOT NULL,
                outcome BLOB, digest TEXT, created REAL NOT NULL, PRIMARY KEY (conversation, id));
            CREATE TABLE native_calls (
                conversation TEXT NOT NULL, id_sha256 TEXT NOT NULL, token TEXT, name TEXT,
                ambiguous INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (conversation, id_sha256));
            CREATE INDEX live_native_origins ON native_calls(token) WHERE token IS NOT NULL;
            CREATE TABLE writ_claims (
                nonce TEXT PRIMARY KEY, writ_id TEXT NOT NULL, claimed REAL NOT NULL);
            CREATE TABLE native_state (
                kind TEXT NOT NULL, id TEXT NOT NULL, scope TEXT NOT NULL,
                state TEXT NOT NULL, payload BLOB, digest TEXT NOT NULL,
                created REAL NOT NULL, expires REAL NOT NULL, critical INTEGER NOT NULL, reserved_rows INTEGER NOT NULL, reserved_records INTEGER NOT NULL,
                PRIMARY KEY(kind, id));
            CREATE INDEX native_scope ON native_state(kind, scope);
        """)

    def close(self) -> None:
        if self.db is not None:
            self.db.close()
            self.db = None

    # ── turns and conversations ──────────────────────────────────────────

    @staticmethod
    def _new_request_id() -> str:
        """Create an opaque internal snapshot key that is never sent to the model."""
        return "rq_" + uuid.uuid4().hex

    def _agent_invocation_limit(self) -> int:
        return max(1, self.limits.max_invocations * self.limits.conversation_share_percent // 100)

    def open_native_turn(
        self,
        agent: str,
        user_request: str,
        tools: list | None = None,
        *,
        user_request_truncated: bool = False,
        user_request_omissions: tuple[str, ...] = (),
    ) -> Turn:
        """Capture one immutable request inside its host-owned Agent conversation."""
        now = time.time()
        with self.db:
            self._purge(now)
            total, owned = self.db.execute(
                "SELECT count(*), coalesce(sum(conversation=?), 0) FROM turns", (agent,)
            ).fetchone()
            if total >= self.limits.max_invocations or owned >= self._agent_invocation_limit():
                raise StoreError("native_snapshot_quota")
            self.db.execute("INSERT OR IGNORE INTO conversations VALUES (?, ?, 0, 0)", (agent, now))
            return self._issue_turn(
                agent, user_request, tools, now, user_request_truncated, user_request_omissions
            )

    def host_approval_scope(self, source: str, subject: str) -> str:
        """An operator-owned journal scope, independent of model request provenance."""
        conversation = "host_" + sha256_hex(canonical([source, subject]))
        now = time.time()
        with self.db:
            self._purge(now)
            self.db.execute("INSERT OR IGNORE INTO conversations VALUES (?, ?, 0, 0)", (conversation, now))
            self.db.execute(
                "INSERT OR REPLACE INTO host_scopes VALUES (?, ?)",
                (conversation, now + self.limits.retention_seconds),
            )
        return conversation

    def _issue_turn(
        self,
        conversation: str,
        user_request: str,
        tools: list | None,
        now: float,
        user_request_truncated: bool,
        user_request_omissions: tuple[str, ...],
    ) -> Turn:
        """Allocate a bounded internal request record; its key is never model-visible."""
        token = self._new_request_id()
        tools_sha256, tools_kept = None, False
        if tools is not None:
            blob = canonical(tools)
            tools_sha256 = sha256_hex(blob)
            tools_kept = self._keep_tool_list(conversation, tools_sha256, blob)
        self.db.execute(
            "INSERT INTO turns VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                token,
                conversation,
                canonical([conversation]).decode(),
                user_request,
                int(user_request_truncated),
                now,
                now + self.limits.retention_seconds,
                tools_sha256,
                int(tools_kept),
                canonical(user_request_omissions).decode(),
            ),
        )
        return Turn(
            token,
            conversation,
            frozenset([conversation]),
            user_request,
            user_request_truncated,
            tools_sha256,
            tools_kept,
            user_request_omissions,
        )

    def bind_native_calls(self, turn: Turn, calls: list[tuple[str, str]]) -> None:
        """Publish complete response identities atomically within binding count and byte limits.

        Text-only responses need no binding, even if their snapshot expired. Publishing an
        identity is not guarded admission: journal/record count limits apply later in ``begin``.
        """
        if not calls:
            return
        identities = [(sha256_hex(json.dumps(call_id).encode("ascii")), name) for call_id, name in calls]
        with self.db:
            self._purge(time.time())
            if self.turn(turn.token) is None:
                raise StoreError("native_context_expired")
            collisions = [
                identity
                for identity, _ in identities
                if self.db.execute(
                    "SELECT 1 FROM native_calls WHERE conversation=? AND id_sha256=?",
                    (turn.conversation, identity),
                ).fetchone()
            ]
            if collisions:
                self.db.executemany(
                    "UPDATE native_calls SET ambiguous=1 WHERE conversation=? AND id_sha256=?",
                    ((turn.conversation, identity) for identity in collisions),
                )
            elif (
                self.db.execute("SELECT count(*) FROM native_calls WHERE token IS NOT NULL").fetchone()[0]
                + len(calls)
                > self.limits.max_invocations
            ):
                raise StoreError("native_binding_quota")
            else:
                count = self.db.execute(
                    "SELECT count(*) FROM native_calls WHERE conversation=? AND token IS NOT NULL",
                    (turn.conversation,),
                ).fetchone()[0]
                if count + len(calls) > self._agent_invocation_limit():
                    raise StoreError("native_binding_quota")
                # Charge active origin metadata and the eventual reuse record to the same byte budget.
                self._check_quota(
                    turn.conversation,
                    extra_calls=0,
                    extra_bytes=(len(calls) * LIVE_CALL_BINDING_BYTES,) * 2,
                    binding_only=True,
                )
                self.db.executemany(
                    "INSERT INTO native_calls VALUES (?, ?, ?, ?, 0)",
                    ((turn.conversation, identity, turn.token, name) for identity, name in identities),
                )
        if collisions:
            raise StoreError("native_call_id_reused")

    def native_turn(self, agent: str, call_id: str) -> Turn | None:
        """Resolve origin, not permission: a host may resolve a model's wrapper into a leaf tool.

        Council authorizes H3's actual name and held arguments. The stored model
        name is provenance and does not claim that it is the canonical leaf.
        """
        row = self.db.execute(
            "SELECT token, ambiguous FROM native_calls WHERE conversation=? AND id_sha256=?",
            (agent, sha256_hex(json.dumps(call_id).encode("ascii"))),
        ).fetchone()
        if row is None or row["token"] is None:
            return None
        if row["ambiguous"]:
            raise StoreError("native_call_id_reused")
        return self.turn(row["token"])

    def turn(self, token: str) -> Turn | None:
        """The live turn for a token, or None when it is unknown or expired."""
        row = self.db.execute(
            "SELECT * FROM turns WHERE token=? AND expires>?", (token, time.time())
        ).fetchone()
        if row is None:
            return None
        return Turn(
            row["token"],
            row["conversation"],
            frozenset(json.loads(row["citable"])),
            row["user_request"],
            bool(row["user_request_truncated"]),
            row["tools_sha256"],
            bool(row["tools_kept"]),
            tuple(json.loads(row["user_request_omissions"])),
        )

    def tool_list(self, sha256: str) -> list | None:
        """A tool list a live turn names, by its digest; None when it was not kept."""
        row = self.db.execute("SELECT tools FROM tool_lists WHERE sha256=?", (sha256,)).fetchone()
        return json.loads(row["tools"]) if row else None

    def _keep_tool_list(self, conversation: str, sha256: str, blob: bytes) -> bool:
        """Admit a tool list for one conversation's turn: stored once, charged to each conversation that keeps it.

        It must be no larger than one citation may be and fit the quota: store-wide when the list is new, and in
        the conversation's share unless one of its turns already keeps it. A list that does not fit is not kept
        for this turn: the turn still names its digest, and H3 reports it unavailable.
        """
        if len(blob) > self.limits.max_citation_bytes:
            return False
        if self.db.execute(
            "SELECT 1 FROM turns WHERE conversation=? AND tools_sha256=? AND tools_kept=1",
            (conversation, sha256),
        ).fetchone():
            return True
        stored = self.db.execute("SELECT 1 FROM tool_lists WHERE sha256=?", (sha256,)).fetchone() is not None
        try:
            self._check_quota(
                conversation,
                extra_calls=0,
                extra_bytes=(
                    (0 if stored else len(blob)) + LIVE_CALL_BINDING_BYTES,
                    len(blob) + LIVE_CALL_BINDING_BYTES,
                ),
            )
        except StoreError:
            return False
        if not stored:
            self.db.execute("INSERT INTO tool_lists VALUES (?, ?)", (sha256, blob))
        return True

    def _drop_unnamed_tool_lists(self) -> None:
        """A tool list no live turn keeps is never read again."""
        self.db.execute(
            "DELETE FROM tool_lists WHERE sha256 NOT IN (SELECT tools_sha256 FROM turns WHERE tools_kept=1)"
        )

    def denials(self, conversation: str) -> int:
        row = self.db.execute("SELECT denials FROM conversations WHERE id=?", (conversation,)).fetchone()
        return row["denials"] if row else 0

    def set_denials(self, conversation: str, count: int) -> None:
        with self.db:
            self.db.execute("UPDATE conversations SET denials=? WHERE id=?", (count, conversation))

    # ── call journal ─────────────────────────────────────────────────────

    @staticmethod
    def new_id() -> str:
        return "ev_" + uuid.uuid4().hex

    @staticmethod
    def _journal_outcome(row: sqlite3.Row, request_hash: str) -> dict:
        if row["request_hash"] != request_hash:
            raise StoreError("tool_call_id_conflict")
        if row["state"] != "complete":
            raise StoreError(_UNFINISHED.get(row["state"], "journal_integrity_failure"))
        if sha256_hex(row["outcome"]) != row["digest"]:
            raise StoreError("journal_integrity_failure")
        return json.loads(row["outcome"])

    def recover_outcome(self, conversation: str, call_id: str, request_hash: str) -> dict | None:
        """Read a retained result or report an unfinished attempt without opening a new call."""
        row = self.db.execute(
            "SELECT * FROM calls WHERE conversation=? AND id=? AND (state!='complete' OR created>?)",
            (conversation, call_id, time.time() - self.limits.retention_seconds),
        ).fetchone()
        return self._journal_outcome(row, request_hash) if row else None

    def begin(self, conversation: str, call_id: str, request_hash: str) -> dict | None:
        """Reserve capacity before any network request. None means a new call."""
        with self.db:
            row = self.db.execute(
                "SELECT * FROM calls WHERE conversation=? AND id=?", (conversation, call_id)
            ).fetchone()
            if row:
                return self._journal_outcome(row, request_hash)
            blocked = self.db.execute(
                "SELECT blocked FROM conversations WHERE id=?", (conversation,)
            ).fetchone()
            if (blocked and blocked["blocked"]) or self.db.execute(
                "SELECT 1 FROM calls WHERE conversation=? AND state='dispatching' LIMIT 1", (conversation,)
            ).fetchone():
                raise StoreError("session_requires_reconciliation")
            self._purge(time.time())
            self._check_quota(conversation, extra_calls=1)
            self.db.execute(
                "INSERT INTO calls VALUES (?, ?, ?, 'authorizing', NULL, NULL, ?)",
                (conversation, call_id, request_hash, time.time()),
            )
        return None

    def dispatch(self, conversation: str, call_id: str) -> None:
        with self.db:
            self.db.execute(
                "UPDATE calls SET state='dispatching' WHERE conversation=? AND id=?", (conversation, call_id)
            )

    def finish(self, conversation: str, call_id: str, outcome: dict, record: dict | None = None) -> None:
        """Persist the immutable record and the replay outcome together, before exposure."""
        encoded = canonical(outcome)
        with self.db:
            if record is not None:
                self._insert(record, conversation)
            self.db.execute(
                "UPDATE calls SET state='complete', outcome=?, digest=? WHERE conversation=? AND id=?",
                (encoded, sha256_hex(encoded), conversation, call_id),
            )
            if outcome.get("execution_status") == "unknown":
                self.db.execute("UPDATE conversations SET blocked=1 WHERE id=?", (conversation,))

    # ── evidence records ─────────────────────────────────────────────────

    def put(self, record: dict, conversation: str | None = None) -> None:
        """Store a record outside the journal. ``conversation`` is None when the call named no live turn."""
        with self.db:
            if record["kind"] == "plugin_refusal":
                # Refusals cost the model nothing to produce; keep only each conversation's most recent ones so
                # a flood of them can never exhaust the record quota and lock governed tools.
                self.db.execute(
                    "DELETE FROM records WHERE kind='plugin_refusal' AND conversation IS ? AND seq NOT IN "
                    "(SELECT seq FROM records WHERE kind='plugin_refusal' AND conversation IS ? "
                    "ORDER BY seq DESC LIMIT ?)",
                    (conversation, conversation, MAX_REFUSAL_RECORDS - 1),
                )
            else:
                self._check_quota(conversation, extra_calls=0)
            self._insert(record, conversation)

    def get(self, evidence_id: str, citable: frozenset[str] | None = None) -> dict:
        """A stored record. With ``citable``, a record from any other conversation reads as not found."""
        row = self.db.execute("SELECT * FROM records WHERE id=?", (evidence_id,)).fetchone()
        if row is None or (citable is not None and row["conversation"] not in citable):
            # Another conversation's IDs, like another worker's, are indistinguishable from unknown IDs.
            raise StoreError("evidence_not_found")
        if row["expires"] <= time.time():
            with self.db:
                self._purge(time.time())
            raise StoreError("evidence_expired")
        if sha256_hex(row["record"]) != row["digest"]:
            raise StoreError("evidence_integrity_failure")
        record = json.loads(row["record"])
        record.update(
            council_citation_status=row["citation"], expires_at=row["expires"], parent_digest=row["digest"]
        )
        return record

    def catalog(self, visible: list[str], citable: frozenset[str], limit: int) -> list[dict]:
        """Citable records among ``visible`` (the IDs a request's own messages show), newest first."""
        ids = list(dict.fromkeys(visible))
        if not ids or not citable:
            return []
        kinds, id_marks, conv_marks = (
            ",".join("?" * n) for n in (len(CATALOG_KINDS), len(ids), len(citable))
        )
        rows = self.db.execute(
            f"SELECT id FROM records WHERE expires>? AND status!='invalid' AND kind IN ({kinds}) "
            f"AND id IN ({id_marks}) AND conversation IN ({conv_marks}) ORDER BY seq DESC LIMIT ?",
            (time.time(), *CATALOG_KINDS, *ids, *sorted(citable), limit),
        ).fetchall()
        out = []
        for row in rows:
            try:
                out.append(self.get(row["id"]))
            except StoreError:
                continue  # an expired or corrupt record is simply not offered
        return out

    def mark_citations(self, ids: list[str], status: str) -> None:
        with self.db:
            self.db.executemany(
                "UPDATE records SET citation=? WHERE id=? AND citation!='accepted'",
                [(status, i) for i in ids],
            )

    def claim_writ(self, writ_id: str, nonce: str) -> bool:
        with self.db:
            cursor = self.db.execute(
                "INSERT OR IGNORE INTO writ_claims VALUES (?, ?, ?)", (nonce, writ_id, time.time())
            )
        return cursor.rowcount == 1

    # ── internals ────────────────────────────────────────────────────────

    def _insert(self, record: dict, conversation: str | None) -> None:
        blob = canonical(record)
        self.db.execute(
            "INSERT INTO records (id, conversation, kind, status, created, expires, record, digest) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                record["evidence_id"],
                conversation,
                record["kind"],
                record["evidence_status"],
                record["created_at"],
                record["created_at"] + self.limits.retention_seconds,
                blob,
                sha256_hex(blob),
            ),
        )

    def _purge(self, now: float) -> None:
        """Retention for a worker that may live for weeks: nothing grows without bound."""
        retention = self.limits.retention_seconds
        # An expired record keeps an ID tombstone for one more retention period, so a caller can tell expiry
        # from an unknown ID; then the row goes.
        self.db.execute(
            "UPDATE records SET record=x'', digest='' WHERE expires<=? AND length(record)>0", (now,)
        )
        self.db.execute("DELETE FROM records WHERE expires<=?", (now - retention,))
        self.db.execute("DELETE FROM calls WHERE state='complete' AND created<=?", (now - retention,))
        # The SDK gives H3 a provider ID and Agent, without a proven age for a late callback.
        # Free the snapshot while keeping its ID reserved for this worker process.
        self.db.execute(
            "UPDATE native_calls SET token=NULL, name=NULL WHERE token IN (SELECT token FROM turns WHERE expires<=?)",
            (now,),
        )
        self.db.execute("DELETE FROM turns WHERE expires<=?", (now,))
        self.db.execute("DELETE FROM host_scopes WHERE expires<=?", (now,))
        self._drop_unnamed_tool_lists()
        # Agent IDs can appear in new turns after the old snapshots expire. Keep an
        # unresolved outcome blocked for this activation even after its journal expires.
        self.db.execute(
            "DELETE FROM conversations WHERE blocked=0 AND id NOT IN (SELECT conversation FROM turns) "
            "AND id NOT IN (SELECT conversation FROM host_scopes) "
            "AND id NOT IN (SELECT conversation FROM calls WHERE state!='complete')"
        )

    def _check_quota(
        self,
        conversation: str | None,
        *,
        extra_calls: int,
        extra_bytes: tuple[int, int] = (0, 0),
        binding_only: bool = False,
    ) -> None:
        """Store-wide caps, plus a per-conversation share so one conversation cannot fill the store.

        Kept tool lists count too: all of them store-wide, and each list a conversation's turns keep in its share.
        ``extra_bytes`` is (store-wide, conversation) bytes about to be added.
        ``binding_only`` checks bytes, including existing in-flight result reservations,
        without applying guarded-admission count limits or reserving a future guarded result.
        """
        scopes = (
            ("1", (), 100, extra_bytes[0]),
            ("conversation IS ?", (conversation,), self.limits.conversation_share_percent, extra_bytes[1]),
        )
        for where, params, share, extra in scopes:
            invocation_limit = self.limits.max_invocations if where == "1" else self._agent_invocation_limit()
            calls, in_flight, journal = self.db.execute(
                f"SELECT count(*), coalesce(sum(state!='complete'), 0), coalesce(sum(length(outcome)), 0) "
                f"FROM calls WHERE {where}",
                params,
            ).fetchone()
            count, size = self.db.execute(
                "SELECT coalesce(sum(kind != 'plugin_refusal'), 0), coalesce(sum(length(record)), 0) "
                f"FROM records WHERE length(record)>0 AND {where}",
                params,
            ).fetchone()
            lists = self.db.execute(
                "SELECT coalesce(sum(length(tools)), 0) FROM tool_lists"
                + (
                    ""
                    if where == "1"
                    else f" WHERE sha256 IN (SELECT tools_sha256 FROM turns WHERE {where} AND tools_kept=1)"
                ),
                params,
            ).fetchone()[0]
            native_bytes = self.db.execute(
                f"SELECT coalesce(sum(CASE WHEN token IS NULL THEN 256 ELSE {LIVE_CALL_BINDING_BYTES} END), 0) "
                f"FROM native_calls WHERE {where}",
                params,
            ).fetchone()[0]
            size += lists + extra + native_bytes
            journal += calls * 1024  # bounded IDs, hashes and index overhead
            # Every call in flight may still store one full result; hold that space back for each of them.
            reserve = self.limits.reserve_bytes * max(0 if binding_only else 1, in_flight + extra_calls)
            if (
                not binding_only
                and (calls + extra_calls > invocation_limit or count * 100 >= self.limits.max_records * share)
            ) or (size + journal + reserve) * 100 > self.limits.max_storage_bytes * share:
                raise StoreError("storage_quota_exceeded")

    # Native broker state uses this SAME connection, never a per-hook database.
    # Every transition has an immutable expected digest and all writes/nonce
    # insertion either commit together or roll back together.

    @contextmanager
    def native_transaction(self) -> Iterator[None]:
        """Group synchronous native transitions, including nested cleanup operations."""
        if self.db is None:
            raise StoreError("native_store_closed")
        self.db.execute("SAVEPOINT native_transition")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK TO native_transition")
            raise
        finally:
            self.db.execute("RELEASE native_transition")

    def _native_purge(self, now: float) -> None:
        self.db.execute("DELETE FROM native_state WHERE critical=0 AND expires<=?", (now,))
        self.db.execute(
            "UPDATE native_state SET payload=NULL,reserved_rows=0,reserved_records=0 WHERE expires<=? AND payload IS NOT NULL",
            (now,),
        )

    def native_get(self, kind: str, key: str, *, now: float) -> dict | None:
        with self.native_transaction():
            self._native_purge(now)
            row = self.db.execute("SELECT * FROM native_state WHERE kind=? AND id=?", (kind, key)).fetchone()
            if row is None:
                return None
            return self._native_row(row, now)

    @staticmethod
    def _native_row(row: sqlite3.Row, now: float) -> dict:
        blob = row["payload"]
        if blob is not None and sha256_hex(blob) != row["digest"]:
            raise StoreError("native_integrity_failure")
        return {
            "kind": row["kind"],
            "key": row["id"],
            "scope": row["scope"],
            "state": row["state"],
            "value": None if blob is None else json.loads(blob),
            "digest": row["digest"],
            "created": row["created"],
            "expires": row["expires"],
            "critical": bool(row["critical"]),
            "expired": now >= row["expires"],
        }

    def native_scan(self, kind: str, scope: str, *, now: float) -> list[dict]:
        with self.native_transaction():
            self._native_purge(now)
            return [
                self._native_row(row, now)
                for row in self.db.execute(
                    "SELECT * FROM native_state WHERE kind=? AND scope=? AND expires>? AND payload IS NOT NULL ORDER BY id",
                    (kind, scope, now),
                )
            ]

    @staticmethod
    def _native_reservations(item: dict) -> tuple[int, int]:
        """Reserve bounded completion work against the same scope and total row caps."""
        kind, state = item["kind"], item["state"]
        if kind == "activation" and state in ("ACTIVE", "QUARANTINED"):
            return 1, 0  # activation.close replay fence
        if kind == "request" and state == "OPEN":
            return 1, 0  # request.cancel replay fence
        if (
            kind == "call"
            and state in ("CLAIMED", "OUTCOME_UNKNOWN")
            and item["value"].get("observation") is None
        ):
            # The post-hook resolves its claim before observing. Keep one lookup
            # fence, one observation fence, and one possible evidence record.
            evidence = int(item.get("may_sign_observation", True))
            return 1 + int(not item["value"].get("post_lookup_consumed", False)) + evidence, evidence
        return 0, 0

    def native_commit(
        self,
        writes: list[dict],
        expected: list[tuple[str, str, str | None]],
        *,
        now: float,
        nonce: tuple[str, str] | None = None,
    ) -> None:
        if self.db is None:
            raise StoreError("native_store_closed")
        if len({(item[0], item[1]) for item in expected}) != len(expected):
            raise StoreError("native_state_conflict")
        if {(item["kind"], item["key"]) for item in writes} != {(item[0], item[1]) for item in expected}:
            raise StoreError("native_state_conflict")
        if len({(item["kind"], item["key"]) for item in writes}) != len(writes):
            raise StoreError("native_state_conflict")
        with self.native_transaction():
            self._native_purge(now)
            for kind, key, digest in expected:
                held = self.db.execute(
                    "SELECT digest FROM native_state WHERE kind=? AND id=?", (kind, key)
                ).fetchone()
                if (held[0] if held else None) != digest:
                    raise StoreError("native_state_conflict")
            for item in writes:
                blob = canonical(item["value"])
                self.db.execute(
                    "INSERT INTO native_state VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(kind,id) DO UPDATE SET "
                    "scope=excluded.scope,state=excluded.state,payload=excluded.payload,digest=excluded.digest,"
                    "expires=excluded.expires,critical=excluded.critical,reserved_rows=excluded.reserved_rows,"
                    "reserved_records=excluded.reserved_records",
                    (
                        item["kind"],
                        item["key"],
                        item["scope"],
                        item["state"],
                        blob,
                        sha256_hex(blob),
                        item["created"],
                        item["expires"],
                        int(item["critical"]),
                        *self._native_reservations(item),
                    ),
                )
            if nonce is not None:
                writ_id, value = nonce
                cursor = self.db.execute(
                    "INSERT OR IGNORE INTO writ_claims VALUES(?,?,?)", (value, writ_id, now)
                )
                if cursor.rowcount != 1:
                    raise StoreError("writ_replayed")
            self._native_quota({item["scope"] for item in writes})

    def _native_quota(self, scopes: set[str]) -> None:
        for scope in [None, *sorted(scopes)]:
            where, params, fraction = (
                ("1", (), 1.0)
                if scope is None
                else ("scope=?", (scope,), self.limits.conversation_share_percent / 100)
            )
            # A claimed call reserves a first observation only until it is recorded.
            # An interrupted call can remain OUTCOME_UNKNOWN after spending that reservation.
            count, calls, records, size, pending, reserved = self.db.execute(
                "SELECT count(*),coalesce(sum(kind='call'),0),"
                "coalesce(sum((kind='evidence' AND payload IS NOT NULL) + reserved_records),0),"
                "coalesce(sum(length(payload)),0),"
                "coalesce(sum(kind='call' AND payload IS NOT NULL AND "
                "(state IN ('AUTHORIZING','AUTHORIZED') OR reserved_rows>0)),0),"
                "coalesce(sum(reserved_rows),0) "
                f"FROM native_state WHERE {where}",
                params,
            ).fetchone()
            count += reserved
            # Include row overhead and enough payload for a bounded replay marker.
            # The existing pending-call byte reservation covers the evidence itself.
            size += count * 1024 + reserved * 256 + pending * self.limits.reserve_bytes
            if scope is None:
                # Eight bounded broker request/reply pairs, including in-flight
                # framing buffers, count against the SAME total storage budget.
                size += 16 * 1048576
                # Include direct records and nonce tombstones if this store is
                # deliberately composed for both lanes; neither can evade caps.
                size += self.db.execute("SELECT coalesce(sum(length(record)),0) FROM records").fetchone()[0]
                size += self.db.execute("SELECT count(*)*256 FROM writ_claims").fetchone()[0]
                calls += self.db.execute("SELECT count(*) FROM calls").fetchone()[0]
            if (
                count > self.limits.max_invocations * 8 * fraction
                or calls > self.limits.max_invocations * fraction
                or records > self.limits.max_records * fraction
                or size > self.limits.max_storage_bytes * fraction
            ):
                raise StoreError("storage_quota_exceeded")
