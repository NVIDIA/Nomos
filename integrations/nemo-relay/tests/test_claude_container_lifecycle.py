# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Check the isolated native container's lifecycle without the daemon or a credentialed endpoint."""

import asyncio
import os
import sqlite3
import subprocess
import sys
import time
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
