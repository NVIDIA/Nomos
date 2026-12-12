# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""The container's optional diagnostic projection must not write provider content to its log."""

import json
from pathlib import Path
from runpy import run_path

MODULE = run_path(
    str(Path(__file__).resolve().parents[1] / "examples/claude-container/launcher/provider_metadata.py")
)


def test_metadata_preserves_only_proposal_shape_across_fragment_boundaries():
    sentinel = "private fixture value"
    request = MODULE["request_metadata"](
        json.dumps(
            {
                "stream": True,
                "tools": [
                    {
                        "name": "Read",
                        "description": sentinel,
                        "input_schema": {"properties": {"nomos": {}}, "required": ["nomos"]},
                    }
                ],
                "system": [{"type": "text", "text": MODULE["CORRECTION_PREFIX"]}],
                "messages": [{"role": "user", "content": sentinel}],
            }
        )
    )
    projection = MODULE["ResponseMetadata"](request, True)
    events = [
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": sentinel}},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "name": "Read"}},
        {
            "type": "content_block_delta",
            "index": 1,
            "delta": {
                "type": "input_json_delta",
                "partial_json": json.dumps({"file": sentinel, "nomos": {}}),
            },
        },
        {"type": "content_block_stop", "index": 1},
        {"type": "message_stop"},
    ]
    stream = b"".join(b"data: " + json.dumps(event).encode() + b"\n\n" for event in events)
    for pos in range(0, len(stream), 3):
        projection.feed(stream[pos : pos + 3])
    result = projection.result()
    assert request["repair_attempt"] is True
    assert request["offer"] == [
        {"name": "Read", "deferred": False, "private_schema": True, "private_required": True}
    ]
    assert result == {
        "metadata_complete": True,
        "call_count": 1,
        "calls": [{"name": "Read", "private_field": True}],
    }
    assert sentinel not in json.dumps([request, result])
    assert not projection.pending and not projection.buffer


def test_metadata_fails_independently_of_unrecognized_or_oversized_streams():
    projection = MODULE["ResponseMetadata"]({"offer": [], "stream": True}, True)
    projection.feed(b"X" * (MODULE["MAX_RESPONSE_BYTES"] + 1))
    projection.feed(b'data: {"type": "message_stop"}\n\n')
    assert projection.result() == {"metadata_complete": False}
    assert not projection.pending and not projection.buffer


def test_unoffered_names_and_arguments_stay_private_for_complete_messages():
    projection = MODULE["ResponseMetadata"]({"offer": [{"name": "Read"}], "stream": False}, True)
    projection.feed(
        json.dumps(
            {"content": [{"type": "tool_use", "name": "untrusted", "input": {"x": "private"}}]}
        ).encode()
    )
    assert projection.result() == {
        "metadata_complete": True,
        "call_count": 1,
        "calls": [{"name": None, "private_field": False}],
    }
