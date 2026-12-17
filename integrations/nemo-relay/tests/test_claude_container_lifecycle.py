# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Check the isolated native container's lifecycle without the daemon or a credentialed endpoint."""

import asyncio
import contextlib
import dataclasses
import hashlib
import http.client
import json
import os
import select
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

RUNTIME = Path(__file__).resolve().parents[1] / "examples/claude-container/launcher"


@pytest.fixture(autouse=True)
def runtime_imports(monkeypatch):
    monkeypatch.syspath_prepend(str(RUNTIME))


@pytest.mark.parametrize(
    "guest",
    [
        "/",
        "/kit/bin",
        "/opt/venv",
        "/proc/1",
        "/sys/kernel",
        "/case/home",
        "/scratch",
        "//case/run",
        "/safe,readonly",
        "/usr/local",
        "/ordinary/../kit",
    ],
)
def test_workspace_destination_cannot_mask_runtime(guest):
    from launch import workspace_mount

    with pytest.raises(ValueError):
        workspace_mount(guest)
    assert workspace_mount("/review/Shift Planner") == Path("/review/Shift Planner")
    assert workspace_mount("/case/work") == Path("/case/work")


def test_scratch_cleanup_preserves_external_work_and_audit_and_retains_live_mount(tmp_path):
    from launch import launch_scratch

    work, audit, base = (tmp_path / n for n in ("work", "audit", "tmp"))
    for path in (work, audit, base):
        path.mkdir()
    (work / "operator.txt").write_text("keep")
    (audit / "journal").touch()
    with launch_scratch(base) as (scratch, active):
        (scratch / "to-work").symlink_to(work, target_is_directory=True)
        (scratch / "transient").touch()
    assert not scratch.exists()
    assert (work / "operator.txt").read_text() == "keep" and (audit / "journal").is_file()
    with launch_scratch(base) as (retained, active):
        active.add("still-mounted")
    assert retained.is_dir()


def test_durable_journal_is_committed_before_process_exit(tmp_path):
    journal = tmp_path / "native.sqlite"
    script = (
        "import os,sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); "
        "from native_session import durable_store; os.umask(0o077); "
        "store=durable_store(('test','local','native'),Path(sys.argv[2])); "
        "record=dict(kind='call', key='test-action', scope='session', state='OBSERVED', "
        "value={'outcome':'success'}, created=1000, expires=1100, critical=True); "
        "store.native_commit([record], [('call','test-action',None)], now=1000); os._exit(0)"
    )
    subprocess.run(
        [sys.executable, "-c", script, str(RUNTIME), str(journal)],
        check=True,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    with sqlite3.connect(journal) as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        state, payload = db.execute(
            "SELECT state, payload FROM native_state WHERE id='test-action'"
        ).fetchone()
        assert state == "OBSERVED"
        assert json.loads(payload) == {"outcome": "success"}
    assert journal.stat().st_mode & 0o777 == 0o600


@pytest.mark.asyncio
async def test_first_offer_observes_stop_and_expiry():
    from first_offer import FirstOffer

    gate = FirstOffer("http://127.0.0.1:12345", lambda: True)
    stop = asyncio.Event()
    with pytest.raises(RuntimeError, match="expired"):
        await gate.first(stop, time.time() - 1)
    stop.set()
    assert await gate.first(stop, time.time() + 10) is None


def test_admission_must_still_match_before_model_release(tmp_path):
    from supervisor import file_digest, require_admission

    path = tmp_path / "acceptance.json"
    path.write_text("reviewed")
    evidence = {path: file_digest(path)}
    stop = asyncio.Event()
    proc, broker = SimpleNamespace(returncode=None), SimpleNamespace(done=lambda: False)
    require_admission(evidence, time.time() + 10, stop, proc, broker, lambda: True)
    path.write_text("changed")
    with pytest.raises(RuntimeError, match="admission"):
        require_admission(evidence, time.time() + 10, stop, proc, broker, lambda: True)


@pytest.mark.parametrize(
    "status,raw,governed",
    [
        (503, b'{"error":{"message":"unavailable"}}', False),
        (500, b'{"error":{"type":"nemo_relay_gateway_error","message":"intent_schema_collision"}}', True),
        (
            500,
            b'{"error":{"type":"nemo_relay_gateway_error","message":"Native response refused before release (native_route_closed)."}}',
            True,
        ),
        (
            500,
            b'{"error":{"type":"other","message":"Native response refused before release (intent_schema_collision)."}}',
            True,
        ),
        (500, b'{"error":{"message":"tools.0.input_schema must be an object"}}', False),
        (500, b'{"error":null}', True),
        (500, b"not JSON", True),
        (401, b'{"error":{"message":"bad credential"}}', True),
        (400, b'{"error":{"message":"other problem"}}', False),
    ],
)
def test_adverse_transport_or_auth_errors_do_not_prove_schema_rejection(status, raw, governed):
    from provider import schema_refusal

    with pytest.raises(ValueError):
        schema_refusal(status, raw, governed=governed)
    assert schema_refusal(
        400, b'{"error":{"message":"tools.0.input_schema must be an object"}}', governed=False
    )["rejected"]
    assert schema_refusal(
        400,
        b'{"error":{"message":"Native response refused before release (intent_schema_collision)."}}',
        governed=True,
    )["rejected"]


def test_relay_gateway_schema_refusal_only_commissions_guarded_mode():
    from provider import schema_refusal

    error = {
        "type": "nemo_relay_gateway_error",
        "message": "worker.error: Native response refused before release (intent_schema_collision).",
    }
    raw = json.dumps({"error": error}).encode()
    assert schema_refusal(500, raw, governed=True)["reason"] == "intent_schema_collision"
    with pytest.raises(ValueError):
        schema_refusal(500, raw, governed=False)
    with pytest.raises(ValueError):
        schema_refusal(503, raw, governed=True)


@pytest.mark.parametrize(
    "origin",
    [
        "http://example.org:9900",
        "https://localhost:9900",
        "http://localhost",
        "http://user@localhost:9900",
        "http://localhost:9900/mcp",
        "http://localhost:9900/?key=x",
        "http://localhost:9900/#fragment",
        "http://localhost:0",
    ],
)
def test_council_bridge_refuses_non_loopback_or_ambiguous_authority(origin):
    from bridge import council_origin

    with pytest.raises(ValueError):
        council_origin(origin)


def test_admission_baseline_matches_the_bytes_that_were_parsed(tmp_path):
    from supervisor import load_admission_record, require_admission

    path = tmp_path / "record.json"
    raw = b'{ "accepted" : true }'
    path.write_bytes(raw)
    record, baseline = load_admission_record(path)
    assert record == {"accepted": True}
    assert baseline == hashlib.sha256(raw).hexdigest()
    path.write_text('{"accepted": false}')
    with pytest.raises(RuntimeError, match="admission"):
        require_admission(
            {path: baseline},
            time.time() + 5,
            asyncio.Event(),
            SimpleNamespace(returncode=None),
            SimpleNamespace(done=lambda: False),
            lambda: True,
        )


def test_host_withdrawal_by_atomic_replacement_stops_the_session(tmp_path):
    from launch import admission_file_identity, check_admission_sources

    path = tmp_path / "acceptance.json"
    path.write_text('{"accepted": true}')
    path.chmod(0o600)
    sources = {path: admission_file_identity(path)}
    check_admission_sources(sources)
    replacement = tmp_path / "replacement.json"
    replacement.write_text('{"accepted": false}')
    replacement.chmod(0o600)
    replacement.replace(path)
    with pytest.raises(RuntimeError, match="admission"):
        check_admission_sources(sources)


def test_abrupt_host_exit_with_surviving_source_inode_withdraws_watch(tmp_path):
    from host_watch import observe_host_watch

    original = tmp_path / "acceptance.json"
    original.write_text("approved")
    script = (
        "import sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); "
        "from host_watch import hold_host_watch; "
        "owner = hold_host_watch(Path(sys.argv[2])); owner.__enter__(); "
        "print('watching', flush=True); sys.stdin.read()"
    )
    with (
        original.open() as pinned,
        subprocess.Popen(
            [sys.executable, "-c", script, str(RUNTIME), str(tmp_path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        ) as owner,
    ):
        try:
            assert select.select([owner.stdout], [], [], 5)[0] and owner.stdout.readline() == "watching\n"
            with observe_host_watch(tmp_path) as alive:
                assert alive()
                owner.kill()
                owner.wait(timeout=5)
                assert not alive()
                replacement = tmp_path / "replacement"
                replacement.write_text("withdrawn")
                replacement.replace(original)
                assert pinned.read() == "approved"
                assert original.read_text() == "withdrawn" and not alive()
        finally:
            if owner.poll() is None:
                owner.kill()


def test_exec_children_do_not_inherit_the_host_watch(tmp_path):
    from host_watch import hold_host_watch, observe_host_watch

    with contextlib.ExitStack() as owner:
        owner.enter_context(hold_host_watch(tmp_path))
        with (
            observe_host_watch(tmp_path) as alive,
            subprocess.Popen(
                [sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE, close_fds=False
            ) as child,
        ):
            try:
                assert alive()
                owner.close()
                assert child.poll() is None and not alive()
            finally:
                child.communicate(timeout=5)


@pytest.mark.parametrize("replace", [False, True])
def test_missing_or_replaced_host_watch_fails_closed(tmp_path, replace):
    from host_watch import hold_host_watch, observe_host_watch

    other = tmp_path / "other"
    other.mkdir()
    watch = tmp_path / "host-watch.lock"
    with hold_host_watch(tmp_path), hold_host_watch(other), observe_host_watch(tmp_path) as alive:
        assert alive()
        watch.rename(tmp_path / "original")
        if replace:
            (other / watch.name).rename(watch)
        assert not alive()
        (tmp_path / "original").replace(watch)
        assert not alive()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["stop", "watcher", "record", "expires", "monotonic"])
async def test_count_admission_withdraws_before_gateway_and_broker_drain(tmp_path, monkeypatch, reason):
    import supervisor
    from first_offer import FirstOffer
    from host_watch import hold_host_watch, observe_host_watch

    monkeypatch.setattr(supervisor, "CASE", tmp_path)
    seen = []

    class Counter(BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append((self.path, self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"input_tokens": 1}')

    with ThreadingHTTPServer(("127.0.0.1", 0), Counter) as upstream, contextlib.ExitStack() as owner:
        thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        thread.start()
        owner.enter_context(hold_host_watch(tmp_path))
        try:
            with observe_host_watch(tmp_path) as alive:
                stop, admitted, draining, finish = (asyncio.Event() for _ in range(4))
                record = tmp_path / "acceptance.json"
                record.write_text("approved")
                previous = {record: supervisor.file_digest(record)}
                grant = supervisor.Admission(previous, time.time() + 30, stop, alive)
                gate = FirstOffer(f"http://127.0.0.1:{upstream.server_port}", grant)
                readiness = tmp_path / "native-readiness.json"

                def renew():
                    grant.check()
                    readiness.write_text("ready")
                    admitted.set()

                async def session():
                    try:
                        await supervisor.keep_admitted(gate, upstream.server_port, renew, stop)
                    finally:
                        draining.set()
                        await finish.wait()

                with gate.listen() as ingress:
                    body = b'{"messages":[{"role":"user","content":"hello"}]}'

                    def post(path="/v1/messages/count_tokens"):
                        with contextlib.closing(
                            http.client.HTTPConnection("127.0.0.1", ingress, timeout=3)
                        ) as conn:
                            conn.request("POST", path, body)
                            response = conn.getresponse()
                            response.read()
                            return response.status

                    assert await asyncio.to_thread(post) == 503
                    assert seen == [] and not gate.offered.is_set()
                    gate.tools = []
                    task = asyncio.create_task(session())
                    try:
                        await asyncio.wait_for(admitted.wait(), 3)
                        assert await asyncio.to_thread(post) == 200 and readiness.is_file()
                        if reason == "watcher":
                            owner.close()
                            # Withdrawal also covers the interval before the next readiness check.
                            assert await asyncio.to_thread(post) == 503
                        elif reason == "record":
                            record.write_text("changed")
                        elif reason == "expires":
                            grant.expires_at = time.time() - 1
                        elif reason == "monotonic":
                            grant.deadline = time.monotonic() - 1
                        else:
                            stop.set()
                        # Neither route may forward even within the two-second polling interval.
                        assert await asyncio.to_thread(post) == 503
                        assert await asyncio.to_thread(post, "/v1/messages") == 503
                        await asyncio.wait_for(draining.wait(), 4)
                        assert not task.done() and not readiness.exists()
                        assert await asyncio.to_thread(post) == 503
                        assert await asyncio.to_thread(post, "/v1/messages") == 503
                        assert seen == [("/v1/messages/count_tokens", body)]
                        with pytest.raises(RuntimeError):
                            gate.release(upstream.server_port)
                    finally:
                        stop.set()
                        finish.set()
                        if reason != "stop":
                            with pytest.raises(RuntimeError, match="admission"):
                                await asyncio.wait_for(task, 4)
                        else:
                            await asyncio.wait_for(task, 4)
        finally:
            upstream.shutdown()
            thread.join(3)


def test_exact_guard_scope_accepts_native_names_and_rejects_patterns():
    from launch import exact_guard_scope

    assert exact_guard_scope(None) is None
    assert exact_guard_scope(["Write", "Bash", "Edit"]) == ["Bash", "Edit", "Write"]
    for ambiguous in ([], ["*"], ["Bash", "Bash"], [" Read"], "Bash"):
        with pytest.raises(ValueError):
            exact_guard_scope(ambiguous)


def test_reviewed_scope_validates_all_three_records_and_canonicalizes_policy_digest():
    from supervisor import digest, reviewed_scope

    def record(*names):
        return {"guarded_tool_names": list(names)}

    canonical = record("Bash", "Edit", "Write")
    review = record("Write", "Bash", "Edit")
    assert reviewed_scope(canonical, review, record("Edit", "Write", "Bash")) == ("Bash", "Edit", "Write")
    assert digest(review) == digest(canonical)
    assert reviewed_scope({}, {}, {}) is None
    for invalid in (record("Bash", "Edit", "Edit"), record("bash", "Edit", "Write"), record("*"), {}):
        with pytest.raises(ValueError):
            reviewed_scope(canonical, invalid, canonical)


@pytest.mark.asyncio
async def test_withdrawal_during_probe_blocks_all_subsequent_requests(monkeypatch):
    import supervisor

    received = []
    grant = supervisor.Admission({}, time.time() + 30, asyncio.Event(), lambda: True)

    def canary(port, model, stream, **kwargs):
        received.append(stream)
        grant.withdraw()
        return {}

    monkeypatch.setattr(supervisor, "canary", canary)
    with pytest.raises(RuntimeError, match="admission"):
        await supervisor.probes(12345, "demo", grant)
    assert received == [False]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [False, True])
async def test_delayed_guarded_commissioning(tmp_path, monkeypatch, failure):
    import supervisor

    monkeypatch.setattr(supervisor, "AUDIT", tmp_path)
    calls = []
    readiness = []
    native = {"name": "Read"}
    deferred = {"name": "Edit", "input_schema": {"type": "object"}, "defer_loading": True}
    gate = SimpleNamespace(verify=None)
    session = SimpleNamespace(options={"model": "demo"}, scope=("Edit",), ready=readiness.append)
    grant = supervisor.Admission({}, time.time() + 30, asyncio.Event(), lambda: True)

    async def probes(port, model, admission, *, session, selected):
        calls.append(selected)
        if selected and failure:
            raise RuntimeError("missing commissioning capture")
        return {"complete": {}, "stream": {}}

    monkeypatch.setattr(supervisor, "probes", probes)
    checks = supervisor.Commissioning(session, gate, 12345, grant)
    await checks.commission(supervisor.selected_tool([native, deferred], session.scope))
    audit = tmp_path / "gateway-canaries.json"
    assert json.loads(audit.read_text())["guarded_capture"] == "pending"
    assert await asyncio.to_thread(gate.verify, [native])
    assert calls == [None]
    assert await asyncio.to_thread(gate.verify, [native, deferred]) is not failure
    assert calls == [None, {"name": "Edit", "input_schema": deferred["input_schema"]}]
    assert deferred["defer_loading"]
    if failure:
        assert not grant()
        assert len(readiness) == 1
        assert json.loads(audit.read_text())["guarded_capture"] == "pending"
    else:
        assert gate.verify is None
        assert len(readiness) == 2
        assert json.loads(audit.read_text())["guarded_capture"] == "verified"


def test_abrupt_supervisor_exit_reports_stale_epochs_without_mutating_journal(tmp_path):
    from launch import mark_interrupted

    with sqlite3.connect(tmp_path / "native.sqlite") as db:
        db.execute("CREATE TABLE native_state (kind, id, state)")
        db.execute("INSERT INTO native_state VALUES ('activation','former','CLOSED')")
        db.commit()
        mark_interrupted(tmp_path)
        assert not (tmp_path / "interrupted.json").exists()
        db.execute("INSERT INTO native_state VALUES ('activation','newer','ACTIVE')")
        db.commit()
        mark_interrupted(tmp_path)
        mark_interrupted(tmp_path)
        assert json.loads((tmp_path / "interrupted.json").read_text()) == {
            "state": "INTERRUPTED",
            "activation_ids": ["newer"],
        }
        assert db.execute("SELECT state FROM native_state WHERE id='newer'").fetchone() == ("ACTIVE",)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["normal", "empty", "withdraw_install", "startup_failure", "bad_capture"])
async def test_supervisor_opens_prompt_receiver_first_and_closes_real_activation(
    tmp_path, monkeypatch, outcome
):
    import native_session as native
    import supervisor

    from nemo_relay_nomos import native_contracts as c

    key = "a" * 64
    options = {
        "print": False,
        "workdir": "/case/work",
        "model": "demo",
        "cli_args": ["--model", "demo"],
        "session_id": str(uuid.uuid4()),
        "council": "Demo",
        "agent": "Alice",
        "council_key": key,
        "council_origin": "http://localhost:9900",
        "guarded_tool_names": ["Alpha", "Demo"],
    }
    trace = {"image_id": "fixture", "guarded_tool_names": options["guarded_tool_names"]}
    acceptance = {
        "accepted": True,
        "image_id": "fixture",
        "scope": "local-cooperative-claude",
        "reviewer": "tester",
        "expires_at": time.time() + 100,
        "guarded_tool_names": ["Demo", "Alpha"],
    }
    records = {"isolation.json": trace, "acceptance.json": acceptance, "te-record": {}}
    identity = {"agent": "Alice", "council": "Demo", "council_key": key, "registration_hash": key}
    tool = {"name": "Demo", "description": "Test", "input_schema": {"type": "object", "properties": {}}}
    (tmp_path / "claude-config").mkdir()
    for module in (native, supervisor):
        for name in ("CASE", "AUDIT", "CTRL"):
            monkeypatch.setattr(module, name, tmp_path)
        monkeypatch.setattr(module, "file_digest", lambda path: key)
    monkeypatch.setattr(supervisor, "load", lambda p: options)
    monkeypatch.setattr(supervisor, "load_admission_record", lambda p: (records[Path(p).name], key))
    monkeypatch.setattr(supervisor, "positive_registration", lambda *a: identity)
    monkeypatch.setattr(native.subprocess, "check_output", lambda *a, **kw: "2.1.318 (Claude Code)")
    monkeypatch.setattr(Path, "is_socket", lambda p: True)
    monkeypatch.setattr(asyncio.get_running_loop(), "add_signal_handler", lambda *a: None)
    read_text, write = Path.read_text, native.write

    def fixture_read(path, *args, **kw):
        if path.parent == Path("/inputs") or path == Path("/kit/claude.sha256"):
            if path.name == "agent-token":
                return "fixture-agent-account"
            return key
        if path == Path("/case/claude-config/settings.json"):
            return read_text(tmp_path / "claude-config/settings.json")
        return read_text(path, *args, **kw)

    def fixture_write(path, data):
        if outcome == "startup_failure" and path.name == "native-manifest.json":
            raise RuntimeError("startup fixture")
        write(tmp_path / path.name, data)

    monkeypatch.setattr(Path, "read_text", fixture_read)
    monkeypatch.setattr(native, "write", fixture_write)
    events = []
    withdrawn = threading.Event()

    @contextlib.asynccontextmanager
    async def prompts(path, session_id, *, signer, agent_id, council_id, single_input):
        assert single_input is False
        assert path == tmp_path and session_id == options["session_id"]
        assert not (path / "startup.json").exists()
        events.append("prompts")
        yield lambda session, prompt_id: "operator"

    async def transport_key(*args):
        return {"public_key_hex": key, "council_id": "Demo"}

    async def bridge(*args):
        return contextlib.nullcontext()

    @contextlib.asynccontextmanager
    async def gateway(prefix, upstream, name):
        events.append(name)
        yield 12345, SimpleNamespace(returncode=None)
        if name == "guarded-gateway":
            assert not (tmp_path / "native-readiness.json").exists()
            events.append("gateway_stopped")

    class Gate:
        def __init__(self, *args):
            pass

        def listen(self):
            return contextlib.nullcontext(9876)

        async def first(self, stop, until):
            self.stop = stop
            assert (tmp_path / "startup.json").exists()
            hooks = json.loads((tmp_path / "claude-config/settings.json").read_text())["hooks"]
            assert "UserPromptSubmit" in hooks
            events.append("first")
            return [] if outcome == "empty" else [tool]

        def release(self, port):
            assert (tmp_path / "native-readiness.json").exists()
            events.append("release")
            if outcome == "empty":
                status = json.loads((tmp_path / "gateway-canaries.json").read_text())
                assert status["guarded_capture"] == "pending"
                self.followup = asyncio.create_task(self.offer_guarded())
            else:
                self.stop.set()

        async def offer_guarded(self):
            try:
                if await asyncio.get_running_loop().run_in_executor(None, self.verify, [tool]):
                    events.append("verified")
            finally:
                self.stop.set()

        def withdraw(self):
            events.append("withdraw")

    async def broker(core, config, ended):
        await ended.wait()
        events.append("broker_stopped")

    def install(session, *args):
        nonlocal active_session
        active_session = session
        events.append("install")
        if outcome == "withdraw_install":
            withdrawn.set()
        write(
            tmp_path / "registration.json",
            {
                "route_id": session.route,
                "activation_id": session.activation.activation_id,
                "epoch": session.activation.epoch,
                "registration": dataclasses.asdict(native.REG),
            },
        )
        write(tmp_path / "binding-evidence.json", {})
        return []

    active_session = None

    def canary(port, model, stream, *, adverse, governed, offered_tool, name):
        if not governed or adverse:
            return {}
        if offered_tool is None:
            assert outcome == "empty" and name == "NomosReadinessEcho"
            return {"provider_call_id": "diagnostic", "provider_message_id": "diagnostic"}
        assert offered_tool == tool
        session = active_session
        kind = "stream" if stream else "complete"
        events.append(kind)
        binding = c.RequestBinding(session.binding, "request-" + kind, "attempt-" + kind, session.route)
        handle = session.core.open_request(binding, (c.ToolSchema("Demo", tool, True),), "demo")
        intent = dict(
            turn=handle.turn_token,
            description="demo",
            justification="test",
            target_resource="demo",
            blast_radius="test",
        )
        session.core.capture(
            c.CapturedCall(
                c.CallKey(binding, "response-" + kind, "call-" + kind),
                handle,
                "Demo",
                {},
                intent,
                key,
                "call-" + kind,
            )
        )
        return {
            "provider_call_id": "call-" + kind,
            "provider_message_id": "response-" + kind,
            "business_arguments": {"different": True} if outcome == "bad_capture" else {},
        }

    # Fixture canaries own the same SQLite connection as the broker. Run on the supervisor loop.
    async def inline(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", inline)
    monkeypatch.setattr(supervisor, "prompt_receiver", prompts)

    def transport(connection, origin):
        assert connection.mcp_url == "http://127.0.0.1:28901/mcp"
        assert original_client(connection, origin)._headers() == {
            "Authorization": "Bearer fixture-agent-account",
            "Host": "localhost:9900",
        }
        return SimpleNamespace(public_key=transport_key)

    original_client = supervisor.BridgedCouncil
    monkeypatch.setattr(supervisor, "BridgedCouncil", transport)
    monkeypatch.setattr(supervisor, "tcp_to_unix", bridge)
    monkeypatch.setattr(supervisor, "unix_to_tcp", bridge)
    monkeypatch.setattr(supervisor, "gateway", gateway)
    monkeypatch.setattr(supervisor, "provider", lambda *a, **kw: contextlib.nullcontext("http://127.0.0.1:1"))
    monkeypatch.setattr(supervisor, "strict_recovery_probe", lambda *a: {"compatible": False})
    monkeypatch.setattr(supervisor, "FirstOffer", Gate)
    monkeypatch.setattr(supervisor, "serve_broker", broker)
    monkeypatch.setattr(supervisor, "canary", canary)
    monkeypatch.setattr(native.Session, "install", install)

    if outcome in ("normal", "empty"):
        await asyncio.wait_for(supervisor.supervise(lambda: not withdrawn.is_set()), 5)
        if outcome == "empty":
            assert events.index("release") < events.index("complete") < events.index("verified")
            assert (
                json.loads((tmp_path / "gateway-canaries.json").read_text())["guarded_capture"] == "verified"
            )
        assert events.index("prompts") < events.index("first") < events.index("release")
        assert events.index("withdraw") < events.index("gateway_stopped") < events.index("broker_stopped")
        active_session.close()
    else:
        with pytest.raises(RuntimeError, match="admission|startup fixture|different call"):
            await supervisor.supervise(lambda: not withdrawn.is_set())
        assert "release" not in events
        if outcome != "bad_capture":
            assert "guarded-gateway" not in events
    assert not (tmp_path / "native-readiness.json").exists()
    with sqlite3.connect(tmp_path / "native.sqlite") as db:
        assert db.execute("SELECT state FROM native_state WHERE kind='activation'").fetchall() == [
            ("CLOSED",)
        ]
        calls = db.execute("SELECT state FROM native_state WHERE kind='call'").fetchall()
        assert calls == [("CANCELLED_BEFORE_CLAIM",)] * {"normal": 2, "empty": 2, "bad_capture": 1}.get(
            outcome, 0
        )


@pytest.mark.asyncio
async def test_council_audit_does_not_duplicate_certified_operator_prompt(tmp_path, monkeypatch):
    import supervisor

    prompt = "operator text"
    context = json.dumps(
        {
            "source": "UserPromptSubmit",
            "current_operator_request": prompt,
            "previous_operator_request": "private prior text",
        }
    )

    async def authorize(**fields):
        assert "user_request" not in fields
        assert fields["context"] == context
        assert fields["certified_evidence"][0]["stdout"] == prompt
        return {"status": "approved"}

    monkeypatch.setattr(supervisor, "AUDIT", tmp_path)
    council = supervisor.AuditCouncil(SimpleNamespace(public_key=None, authorize=authorize))
    await council.authorize(
        agent_id="a",
        council_id="c",
        tool_call={},
        context=context,
        certified_evidence=[
            {"stdout": prompt, "evidence": {"signature": "signature"}},
            {"stdout": "tool receipt"},
        ],
    )
    raw = (tmp_path / "council.jsonl").read_text()
    assert prompt not in raw and "private prior text" not in raw
    assert json.loads(raw)["certified_evidence"] == [{"stdout": "tool receipt"}]
    assert json.loads(raw)["prompt_signature"] == "signature"
    assert json.loads(raw)["user_request_sha256"] == hashlib.sha256(prompt.encode()).hexdigest()


def test_provider_rechecks_admission_for_recovery_and_token_counts(monkeypatch):
    from provider import provider

    outbound = []
    monkeypatch.setattr(Path, "read_text", lambda path: "test-key")
    monkeypatch.setattr(http.client, "HTTPSConnection", lambda *a, **kw: outbound.append(a))
    with provider({"upstream": "https://fixture.invalid", "auth": "bearer"}, admission=lambda: False) as url:
        for path in ("/v1/messages", "/v1/messages/count_tokens"):
            with contextlib.closing(
                http.client.HTTPConnection(url.removeprefix("http://"), timeout=3)
            ) as conn:
                conn.request("POST", path, b"{}")
                assert conn.getresponse().status == 503
    assert not outbound


@pytest.mark.asyncio
async def test_pending_ingress_holds_guarded_messages_until_verification():
    from first_offer import FirstOffer

    seen = []

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append(self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(200)
            self.end_headers()

    with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as upstream:
        thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        thread.start()
        try:
            gate = FirstOffer(f"http://127.0.0.1:{upstream.server_port}", lambda: True)
            with gate.listen() as ingress:

                def post(raw):
                    with contextlib.closing(
                        http.client.HTTPConnection("127.0.0.1", ingress, timeout=5)
                    ) as conn:
                        conn.request("POST", "/v1/messages", raw)
                        return conn.getresponse().status

                first = asyncio.create_task(asyncio.to_thread(post, b"{}"))
                assert await gate.first(asyncio.Event(), time.time() + 4) == []
                gate.verify = lambda tools: not tools
                gate.release(upstream.server_port)
                assert await first == 200
                guarded = b'{"tools":[{"name":"Edit"}]}'
                assert await asyncio.to_thread(post, guarded) == 503
                assert await asyncio.to_thread(post, b'{"tools":{}}') == 400
                assert seen == [b"{}"]
                gate.verify = lambda tools: tools == [{"name": "Edit"}]
                assert await asyncio.to_thread(post, guarded) == 200
                assert seen == [b"{}", guarded]
        finally:
            upstream.shutdown()
            thread.join(3)
    with pytest.raises(RuntimeError, match="admission"):
        await FirstOffer("http://127.0.0.1:1", lambda: False).first(asyncio.Event(), time.time() + 10)


def test_diagnostic_canary_respects_scope_and_rejects_unstripped_metadata(monkeypatch):
    from provider import canary, diagnostic_name

    name = diagnostic_name(("NomosReadinessEcho",))
    assert name == "NomosReadinessEchoX"
    supplied = {"text": "ready"}

    class LocalConnection:
        status = 200

        def __init__(self, *args, **kwargs):
            pass

        def request(self, method, path, raw, headers):
            assert json.loads(raw)["tools"][0]["name"] == name

        def getresponse(self):
            return self

        def read(self, limit):
            return json.dumps(
                {
                    "id": "message",
                    "model": "demo",
                    "content": [{"type": "tool_use", "id": "call", "name": name, "input": supplied}],
                }
            ).encode()

        def close(self):
            pass

    monkeypatch.setattr(http.client, "HTTPConnection", LocalConnection)
    assert canary(1, "demo", False, name=name)["business_arguments"] == supplied
    supplied["nomos"] = {}
    with pytest.raises(ValueError, match="projection mismatch"):
        canary(1, "demo", False, name=name)


def test_unreadable_native_journal_is_reported_as_interrupted(tmp_path):
    from launch import mark_interrupted

    (tmp_path / "native.sqlite").write_bytes(b"interrupted database write")
    mark_interrupted(tmp_path)
    assert json.loads((tmp_path / "interrupted.json").read_text()) == {
        "state": "INTERRUPTED",
        "activation_ids": None,
    }


@pytest.mark.parametrize("command", ["inspect", "matching", "changed"])
def test_host_reuses_inspected_scope_only_when_review_matches(tmp_path, monkeypatch, command):
    import launch

    image = "sha256:" + "a" * 64
    private = tmp_path / "private"
    private.mkdir()
    (tmp_path / "tmp").mkdir()
    (private / "launcher-image.id").write_text(image)
    approval = private / "launcher-acceptance.json"
    approval.write_text(
        json.dumps(
            {
                "accepted": True,
                "reviewer": "local",
                "scope": "local-cooperative-claude",
                "expires_at": time.time() + 30,
                "image_id": image,
                "guarded_tool_names": ["Write", "Edit"],
            }
        )
    )
    approval.chmod(0o600)
    monkeypatch.setenv("RUN_DIR", str(tmp_path))
    names = "Edit,Bash" if command == "changed" else "Edit,Write"
    mode = ["--inspect"] if command == "inspect" else ["--print", "hello"]
    monkeypatch.setattr(sys, "argv", ["launch", "--case", "trial", "--guard-tools", names, *mode])
    monkeypatch.setattr(launch, "inspect_client", lambda *a: {"image_id": image})
    work = tmp_path / "cases/trial/work"

    def docker(args, **kwargs):
        if "exec" in args:
            stat = work.stat()
            return SimpleNamespace(
                stdout=json.dumps(
                    {
                        "device": stat.st_dev,
                        "inode": stat.st_ino,
                        "owner_uid": stat.st_uid,
                    }
                )
            )
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(launch.subprocess, "run", docker)
    if os.getuid() == 0:
        # The fixture has no daemon. Emulate a non-root container user for the launcher check.
        monkeypatch.setattr(launch.os, "getgid", lambda: 1000)
        monkeypatch.setattr(launch, "private_file", lambda path: Path(path))
        original = launch.run_session

        def nonroot(*args):
            with monkeypatch.context() as m:
                m.setattr(launch.os, "getuid", lambda: 1000)
                return original(*args)

        monkeypatch.setattr(launch, "run_session", nonroot)
    if command == "inspect":
        assert launch.main() == 0
    elif command == "changed":
        with pytest.raises(ValueError, match="reviewed scope"):
            launch.main()
        return
    else:
        # No deployment inputs are supplied. A matching scope must reach credential loading.
        with pytest.raises(FileNotFoundError, match="nomos.env"):
            launch.main()
    trace = json.loads((work.parent / "audit/isolation.json").read_text())
    assert trace["guarded_tool_names"] == ["Edit", "Write"]


def test_prebinding_negative_probe_survives_object_schema_normalization(monkeypatch):
    import provider

    class Gateway:
        def request(self, method, path, body, headers):
            schema = json.loads(body)["tools"][0]["input_schema"]
            assert schema["type"] == "object"
            assert schema["properties"]["text"]["type"] == "invalid"

        def getresponse(self):
            return SimpleNamespace(
                status=400,
                read=lambda _: b'{"error":{"message":"tools.0.custom.input_schema: JSON schema is invalid"}}',
            )

        def close(self):
            pass

    monkeypatch.setattr(provider.http.client, "HTTPConnection", lambda *args, **kwargs: Gateway())
    assert provider.canary(1, "demo", False, adverse=True)["rejected"]


def test_case_status_reports_only_known_outcomes_without_replaying_payloads(tmp_path):
    from launch import case_events

    journal = tmp_path / "native.sqlite"
    with sqlite3.connect(journal) as db:
        journal.chmod(0o600)
        db.execute("CREATE TABLE native_state(kind,state,payload,created)")
        events = [
            ("request", "CANCELLED", {"cancellation": {"stage": "proposal_withheld"}}),
            ("call", "CANCELLED_BEFORE_CLAIM", {}),
            ("call", "DENIED", {"decision": {"status": "denied"}}),
            ("call", "DENIED", {"decision": {"status": "error"}}),
            ("call", "CLAIMED", {}),
            ("call", "BATCH_COMPLETED_UNKNOWN", {}),
            ("call", "CERTIFIED", {"observation": {"outcome": "failure"}}),
            ("call", "OBSERVED", {"observation": {"outcome": "success"}}),
        ]
        for index, (kind, state, value) in enumerate(events):
            value["capture"] = {"tool_name": "Bash", "business_arguments": {"command": "sensitive"}}
            db.execute("INSERT INTO native_state VALUES(?,?,?,?)", (kind, state, json.dumps(value), index))
    assert list(case_events(journal)) == [
        "Wrapper withheld proposal before Council review",
        '"Bash"  Council denied',
        '"Bash"  Authorization blocked',
        '"Bash"  Claimed, outcome unconfirmed',
        '"Bash"  Outcome unknown',
        '"Bash"  Observed failure (certified)',
        '"Bash"  Observed success',
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("host", ["localhost", "127.0.0.1"])
async def test_council_allowlist_through_isolated_bridge(tmp_path, monkeypatch, host):
    import socket

    import uvicorn
    from bridge import tcp_to_unix, unix_to_tcp
    from mcp.server.fastmcp import FastMCP
    from mcp.server.transport_security import TransportSecuritySettings
    from supervisor import BridgedCouncil, Connection

    monkeypatch.chdir(tmp_path)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    authority = f"{host}:{port}"
    mcp = FastMCP(
        "loopback",
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True, allowed_hosts=[authority]
        ),
    )

    @mcp.tool()
    async def council_get_public_key(council_id: str) -> dict:
        return {"council_id": council_id, "public_key_hex": "a" * 64}

    @mcp.tool()
    async def council_authorize(agent_id: str) -> dict:
        return {"agent_id": agent_id, "status": "denied"}

    app = mcp.streamable_http_app()
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", ws="none"))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        async with asyncio.timeout(10):
            while not server.started:
                if task.done():
                    await task
                await asyncio.sleep(0.01)
            async with (
                await unix_to_tcp("council.sock", "127.0.0.1", port),
                await tcp_to_unix(0, "council.sock") as bridge,
            ):
                local = bridge.sockets[0].getsockname()[1]
                conn = Connection(
                    "Alice", "Demo", mcp_url=f"http://127.0.0.1:{local}/mcp", auth_token="fixture"
                )
                transport = BridgedCouncil(conn, f"http://{authority}/")
                assert (await transport.public_key("Demo"))["council_id"] == "Demo"
                assert (await transport.authorize(agent_id="Alice"))["status"] == "denied"
    finally:
        server.should_exit = True
        await task
