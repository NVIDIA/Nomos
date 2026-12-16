# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""The container's optional diagnostic projection must not write provider content to its log."""

import hashlib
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
        {
            "name": "Read",
            "input_schema_sha256": hashlib.sha256(
                b'{"properties":{"nomos":{}},"required":["nomos"]}'
            ).hexdigest(),
            "deferred": False,
            "strict": False,
            "private_schema": True,
            "private_required": True,
        }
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


def test_strict_commissioning_requires_upstream_strict_receipt_and_metadata_only(monkeypatch):
    from threading import Event

    root = Path(__file__).resolve().parents[1] / "examples/claude-container/launcher"
    monkeypatch.syspath_prepend(str(root))
    module = run_path(str(root / "provider.py"))
    observed = Event()
    settings = {"http_status": 200, "extra_field": False}
    seen = {}

    class Transport:
        def __init__(self, *args, **kwargs):
            pass

        def request(self, method, path, body, headers):
            seen.update(json.loads(body))

        def getresponse(self):
            self.status = settings["http_status"]
            return self

        def read(self, limit):
            assert "nt_" not in str(seen)
            assert seen["tools"][0]["input_schema"]["required"] == ["nomos"]
            intent = {
                key: "local check"
                for key in ("description", "justification", "target_resource", "blast_radius")
            }
            intent["evidence"] = []
            if settings["extra_field"]:
                intent["turn"] = "unexpected"
            return json.dumps(
                {
                    "content": [
                        {
                            "type": "tool_use",
                            "name": seen["tools"][0]["name"],
                            "input": {"nomos": intent},
                        }
                    ]
                }
            ).encode()

        def close(self):
            pass

    monkeypatch.setattr(module["http"].client, "HTTPConnection", Transport)
    probe = module["strict_recovery_probe"]
    assert probe(1, "local", observed)["compatible"] is False
    observed.set()
    assert probe(1, "local", observed) == {"http_status": 200, "strict_at_provider": True, "compatible": True}
    assert seen["tools"][0]["strict"] is True
    settings["extra_field"] = True
    assert probe(1, "local", observed)["compatible"] is False
    settings["http_status"] = 400
    assert probe(1, "local", observed)["compatible"] is False


def test_malformed_stream_permanently_disables_diagnostics_and_discards_partial_data():
    projection = MODULE["ResponseMetadata"]({"offer": [{"name": "Read"}], "stream": True}, True)
    projection.feed(
        b'data: {"type":"content_block_start","index":0,"content_block":{"type":"tool_use","name":"Read"}}\n\n'
    )
    projection.feed(
        b'data: {"type":"content_block_delta","index":0,"delta":{"type":"input_json_delta","partial_json":"{"}}\n\n'
    )
    assert projection.pending
    projection.feed(b'data: {"type":"content_block_start"}\n\n')
    assert not projection.enabled and not projection.pending and not projection.buffer
    projection.feed(b'data: {"type":"message_stop"}\n\n')
    assert projection.result() == {"metadata_complete": False}


def test_provider_error_diagnostics_discard_unknown_words_values_and_paths():
    raw = json.dumps(
        {
            "error": {
                "type": "invalid_request_error",
                "message": "messages.13.content.0.tool_use: cache_control not supported. token-private, /private/file.md, tools.4.untrustedValue",
            }
        }
    )
    fields = MODULE["error_metadata"](raw)
    assert "messages.13.content.0.tool_use" in fields["paths"]
    assert "cache_control" in fields["terms"]
    assert not any(v in json.dumps(fields) for v in ("token-private", "private/file", "untrusted"))
    assert MODULE["error_metadata"](b"malformed") == {}


def test_metadata_tracks_the_actual_system_correction_without_retaining_operator_content():
    from nemo_relay_nomos.native_relay import _correction_request

    marker = "Nomos wrapper validation (intent_missing)"
    body = {"messages": [{"role": "user", "content": marker}], "tools": []}
    original = MODULE["request_metadata"](json.dumps(body))
    assert original["repair_attempt"] is False
    corrected = _correction_request({"content": body}, "nt_" + "1" * 32, diagnostic="intent_missing")
    metadata = MODULE["request_metadata"](json.dumps(corrected["content"]))
    assert metadata["repair_attempt"] is True
    assert marker not in json.dumps(metadata)
    assert corrected["content"]["messages"] == body["messages"]
