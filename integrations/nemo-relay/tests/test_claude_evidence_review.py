# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""What the Claude reviewer and the next model invocation can actually see."""

import json
from contextlib import contextmanager
from dataclasses import replace

import pytest
import test_native_core as core_tests

from nemo_relay_nomos.native_contracts import HookReply
from nemo_relay_nomos.tool_call import canonical_tool_arguments
from nemo_relay_nomos.verify import EvidenceError, verify_plugin_certified
from nemo_relay_nomos.wire import canonical, sha256_hex


@pytest.mark.parametrize("name", ["gate.txt", "other.txt", "δ.txt"])
async def test_signed_review_has_the_actual_source_and_hook_output(monkeypatch, name):
    command = "cat " + name
    monkeypatch.setattr(core_tests, "ARGUMENTS", {"command": command})
    monkeypatch.setattr(core_tests, "TOOL_NAME", "Bash")
    schema = {
        "name": "Bash",
        "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}},
    }
    with contextmanager(core_tests.native_case)(schema=schema, observed_inventory=True) as f:
        core = f["core"]
        claim = await core_tests.claimed(f)
        result = b'{"stdout":"OPEN"}'
        observation = replace(core_tests.observed(f, claim), captured=result, original_bytes=len(result))
        receipt = core.observe(observation)
        (signed,) = core._certificates(f["session"], (receipt.evidence_id,))
        body = json.loads(signed["stdout"])
        view = body["nomos.claude_review"]
        assert canonical(view).decode() in signed["stdout"][:4000]
        args = {"command": command, "nomos": {"cwd": "/fixture/work"}}
        (entry,) = core.catalog(f["session"], (receipt.evidence_id,))
        assert entry.arguments["tool_use_id"] == observation.call.provider_call_id
        assert command not in str(entry.arguments) and "OPEN" not in str(entry.arguments)
        assert view["arguments"] == args
        assert view["arguments_sha256"] == sha256_hex(canonical_tool_arguments(args))
        assert view["tool"] == "Bash" and view["outcome"] == "success"
        assert view["result"] == result.decode()
        assert view["complete"] and not view["truncated"]
        assert view["source"] == "claude.PostToolUse"
        assert body["nomos.native_observation"]["operation"]["arguments_sha256"] == view["arguments_sha256"]
        view["arguments"]["command"] = "cat substituted.txt"
        with pytest.raises(EvidenceError):
            verify_plugin_certified(
                {**signed, "stdout": canonical(body).decode()},
                f["signer"].public_key_hex,
                executor_id=f["signer"].executor_id,
                agent_id=f["settings"].agent_id,
                council_id=f["settings"].council_id,
                writ_id=signed["writ_id"],
            )


async def test_large_inputs_still_offer_a_bounded_receipt_without_replaying_content(monkeypatch):
    monkeypatch.setattr(core_tests, "ARGUMENTS", {"value": "never replay this " * 1400})
    with contextmanager(core_tests.native_case)() as f:
        core = f["core"]
        claim = await core_tests.claimed(f)
        output = b"x" * 5000
        receipt = core.observe(
            replace(
                core_tests.observed(f, claim),
                captured=output,
                complete=False,
                truncated=True,
                original_bytes=None,
            )
        )
        assert receipt.citable
        (entry,) = core.catalog(f["session"], (receipt.evidence_id,))
        assert len(canonical(entry.arguments)) < 900
        assert "never replay this" not in str(entry.arguments)
        assert entry.arguments["truncated"] and entry.arguments["arguments_omitted"]
        (signed,) = core._certificates(f["session"], (receipt.evidence_id,))
        view = json.loads(signed["stdout"])["nomos.claude_review"]
        assert canonical(view).decode() in signed["stdout"][:4000]
        raw = json.loads(signed["stdout"])["nomos.native_observation"]
        assert "captured" not in raw["observation"] and raw["observation"]["capture_digest_only"]
        assert raw["captured_sha256"] == sha256_hex(output)
        assert view["arguments_omitted"] and view["result_omitted"]
        assert "arguments" not in view and "result" not in view
        assert view["truncated"] and not view["complete"]


async def test_certification_failure_is_visible_without_repeating_output():
    with contextmanager(core_tests.native_case)() as f:
        core = f["core"]
        claim = await core_tests.claimed(f)
        captured = b"hidden" * 10000
        receipt = core.observe_for_hook(
            replace(core_tests.observed(f, claim), captured=captured, original_bytes=len(captured)),
            deadline=None,
            reserved_rpc=None,
        )
        assert not receipt.citable and receipt.evidence_status == "unavailable"
        reply = HookReply.from_observation(
            receipt, captured, event="PostToolUse", terminal=True, feedback_bytes=512, report_unavailable=True
        )
        assert "no citable" in json.loads(reply.stdout)["hookSpecificOutput"]["additionalContext"].lower()
        assert "hidden" not in reply.stdout and "ev_" not in reply.stdout
        assert (
            HookReply.from_observation(
                receipt,
                captured,
                event="PostToolUse",
                terminal=True,
                feedback_bytes=12,
                report_unavailable=True,
            ).stdout
            == "{}"
        )
