# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Check the isolated native container's lifecycle without the daemon or a credentialed endpoint."""

import asyncio
import contextlib
import hashlib
import http.client
import os
import select
import sqlite3
import subprocess
import sys
import threading
import time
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
        "store.open_turn([], 'observation'); os._exit(0)"
    )
    subprocess.run(
        [sys.executable, "-c", script, str(RUNTIME), str(journal)],
        check=True,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    with sqlite3.connect(journal) as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert db.execute("SELECT user_request FROM turns").fetchone() == ("observation",)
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
@pytest.mark.parametrize("reason", ["stop", "watcher", "record"])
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
                gate = FirstOffer(f"http://127.0.0.1:{upstream.server_port}", alive)
                stop, admitted, draining, finish = (asyncio.Event() for _ in range(4))
                record = tmp_path / "acceptance.json"
                record.write_text("approved")
                previous = {record: supervisor.file_digest(record)}
                readiness = tmp_path / "native-readiness.json"

                def renew():
                    supervisor.require_admission(
                        previous,
                        time.time() + 30,
                        stop,
                        SimpleNamespace(returncode=None),
                        SimpleNamespace(done=lambda: False),
                        alive,
                    )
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
                        else:
                            stop.set()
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
