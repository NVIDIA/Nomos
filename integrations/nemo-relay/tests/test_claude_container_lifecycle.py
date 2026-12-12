# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Check the isolated native container's lifecycle without the daemon or a credentialed endpoint."""

import asyncio
import hashlib
import http.client
import json
import os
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

    gate = FirstOffer("http://127.0.0.1:12345")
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
    require_admission(evidence, time.time() + 10, stop, proc, broker)
    path.write_text("changed")
    with pytest.raises(RuntimeError, match="admission"):
        require_admission(evidence, time.time() + 10, stop, proc, broker)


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


def test_count_requests_reach_provider_only_after_release():
    from first_offer import FirstOffer

    seen = []

    class Counter(BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append((self.path, self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"input_tokens": 1}')

    with ThreadingHTTPServer(("127.0.0.1", 0), Counter) as upstream:
        thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        thread.start()
        gate = FirstOffer(f"http://127.0.0.1:{upstream.server_port}")
        body = json.dumps({"messages": [{"role": "user", "content": "hello"}]}).encode()
        try:
            with gate.listen() as ingress:

                def count():
                    conn = http.client.HTTPConnection("127.0.0.1", ingress, timeout=3)
                    try:
                        conn.request("POST", "/v1/messages/count_tokens", body)
                        response = conn.getresponse()
                        response.read()
                        return response.status
                    finally:
                        conn.close()

                assert count() == 503
                assert seen == [] and not gate.offered.is_set()
                gate.tools = []
                gate.release(upstream.server_port)
                assert count() == 200
                assert seen == [("/v1/messages/count_tokens", body)]
        finally:
            upstream.shutdown()
            thread.join(3)
