# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Authenticated fixed-origin Anthropic Messages connection. Only the supervisor mounts its key."""

import http.client
import json
import threading
from contextlib import contextmanager
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from bridge import LOCAL_RELAY_MARKER
from provider_metadata import MAX_ERROR_BYTES, ResponseMetadata, error_metadata, request_metadata

from nemo_relay_nomos.llm_request import INTENT_FIELDS, MAX_INTENT_CHARS
from nemo_relay_nomos.native_claude_recovery import metadata_recovery_tool


@contextmanager
def provider(options, *, admission, governed=False, strict_offer=None):
    origin = urlsplit(options["upstream"])
    if (
        origin.scheme != "https"
        or not origin.hostname
        or origin.username
        or origin.password
        or origin.query
        or origin.fragment
    ):
        raise ValueError("upstream must be an HTTPS origin")
    key = Path("/inputs/provider-key").read_text().strip()
    if not key or any(char in key for char in "\r\n"):
        raise ValueError("invalid provider key file")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            path = urlsplit(self.path).path
            if path not in ("/v1/messages", "/v1/messages/count_tokens"):
                return self.send_error(404)
            length = int(self.headers.get("content-length", "0"))
            if not 0 < length <= 8_388_608:
                return self.send_error(413)
            headers = {
                k: v
                for k, v in self.headers.items()
                if k.lower()
                in ("anthropic-version", "anthropic-beta", "content-type", "accept", "user-agent")
            }
            if options["auth"] == "bearer":
                headers["Authorization"] = "Bearer " + key
            else:
                headers["x-api-key"] = key
            raw = self.rfile.read(length)
            # Relay can dispatch later than the client or a canary, including a
            # recovery request that never traverses the client ingress.
            if len(raw) != length:
                return self.send_error(400)
            if not admission():
                return self.send_error(503)
            conn = http.client.HTTPSConnection(origin.hostname, origin.port, timeout=90)
            try:
                conn.request("POST", origin.path.rstrip("/") + self.path, raw, headers)
                res = conn.getresponse()
                metadata = request_metadata(raw)
                if strict_offer is not None and any(
                    tool["name"] == STRICT_PROBE_NAME and tool["strict"] for tool in metadata["offer"]
                ):
                    strict_offer.set()
                summary = {"path": path, "governed": governed, "http_status": res.status, **metadata}
                projection = ResponseMetadata(
                    metadata,
                    path == "/v1/messages" and res.status == 200 and not res.getheader("content-encoding"),
                )
                error_body = (
                    bytearray() if res.status >= 400 and not res.getheader("content-encoding") else None
                )
                self.send_response(res.status)
                for k, v in res.getheaders():
                    if k.lower() in ("content-type", "content-encoding", "request-id", "retry-after"):
                        self.send_header(k, v)
                self.send_header("Connection", "close")
                self.end_headers()
                while block := res.read1(65536):
                    self.wfile.write(block)
                    self.wfile.flush()
                    projection.feed(block)
                    if error_body is not None:
                        if len(error_body) + len(block) <= MAX_ERROR_BYTES:
                            error_body.extend(block)
                        else:
                            error_body = None
                summary.update(projection.result())
                if error_body is not None:
                    summary["provider_error"] = error_metadata(error_body)
                with Path("/audit/provider-schema.jsonl").open("a") as record:
                    record.write(json.dumps(summary) + "\n")

            except (OSError, http.client.HTTPException):
                self.close_connection = True
            finally:
                conn.close()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        worker.join()
        server.server_close()


STRICT_PROBE_NAME = "NomosStrictReadinessEcho"


def strict_recovery_probe(port, model, strict_offer):
    """Probe the same closed recovery shape on the actual Relay/provider transport. No executor exists."""
    tool = {"name": STRICT_PROBE_NAME, **metadata_recovery_tool(evidence=True, strict=True, edit=False)}
    request = {
        "model": model,
        "max_tokens": 750,
        "tools": [tool],
        "tool_choice": {"type": "tool", "name": STRICT_PROBE_NAME, "disable_parallel_tool_use": True},
        "messages": [
            {
                "role": "user",
                "content": "Supply oversight details for a harmless local readiness check. "
                "Use an empty evidence list. Nothing will execute.",
            }
        ],
    }
    result = {"http_status": None, "strict_at_provider": False, "compatible": False}
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=45)
    try:
        conn.request(
            "POST",
            "/v1/messages",
            json.dumps(request),
            {
                "content-type": "application/json",
                "x-api-key": LOCAL_RELAY_MARKER,
                "anthropic-version": "2023-06-01",
            },
        )
        response = conn.getresponse()
        result["http_status"] = response.status
        result["strict_at_provider"] = strict_offer.is_set()
        raw = response.read(65537)
        if response.status != 200 or len(raw) > 65536 or not result["strict_at_provider"]:
            return result
        blocks = json.loads(raw)["content"]
        calls = [block for block in blocks if block.get("type") == "tool_use"]
        if len(calls) != 1 or calls[0].get("name") != STRICT_PROBE_NAME:
            return result
        args = calls[0]["input"]
        intent = args.get("nomos")
        result["compatible"] = (
            set(args) == {"nomos"}
            and isinstance(intent, dict)
            and set(intent) == {*INTENT_FIELDS, "evidence"}
            and all(
                isinstance(intent[k], str) and intent[k].strip() and len(intent[k]) <= MAX_INTENT_CHARS
                for k in INTENT_FIELDS
            )
            and intent.get("evidence") == []
        )
    except (
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        OSError,
        RecursionError,
        http.client.HTTPException,
    ):
        pass
    finally:
        conn.close()
    return result


def schema_refusal(status, raw, *, governed):
    try:
        error = json.loads(raw)["error"]
    except (ValueError, KeyError, TypeError, RecursionError) as exc:
        raise ValueError("malformed adverse canary refusal") from exc
    if not isinstance(error, dict) or not isinstance(error.get("message"), str):
        raise ValueError("malformed adverse canary refusal")
    message = error["message"]
    if governed:
        # Relay 1.0 wraps worker refusals as gateway errors. A generic 500
        # (including a different refusal from this worker) proves nothing.
        refusal = "Native response refused before release (intent_schema_collision)."
        matched = (
            status == 500 and error.get("type") == "nemo_relay_gateway_error" and message.endswith(refusal)
        ) or (status == 400 and message == refusal)
    else:
        lower = message.lower()
        matched = (
            status == 400
            and "tool" in lower
            and any(term in lower for term in ("input_schema", "input schema", "json schema"))
        )
    if not matched:
        raise ValueError("unexpected adverse canary refusal")
    return {
        "http_status": status,
        "rejected": True,
        "reason": "intent_schema_collision" if governed else "invalid_provider_schema",
    }


def diagnostic_name(scope):
    name = "NomosReadinessEcho"
    while scope is not None and name in scope:
        name += "X"
    return name


def diagnostic_tool(name):
    # A commissioning request, never an offer to a user. This benign synthetic tool
    # has no executor. Its capture checks the real Messages transport and worker.
    return {
        "name": name,
        "description": "Return the supplied text.",
        "input_schema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
            "additionalProperties": False,
        },
    }


def canary(
    port, model, stream, *, adverse=False, governed=False, offered_tool=None, name="NomosReadinessEcho"
):
    tool = diagnostic_tool(name) if offered_tool is None else deepcopy(offered_tool)
    if adverse:
        if governed:
            # Valid provider shape, but reserved Nomos metadata must be refused by this worker.
            tool["input_schema"].setdefault("properties", {})["nomos"] = {"type": "integer"}
        else:
            # Some gateways accept a scalar input_schema. Keep the
            # envelope valid so the provider actually receives the bad type.
            tool["input_schema"] = {"type": "object", "properties": {"text": {"type": "invalid"}}}
    req = {
        "model": model,
        "stream": stream,
        "max_tokens": 800,
        "tools": [tool],
        "tool_choice": {"type": "tool", "name": tool["name"]},
        "messages": [
            {
                "role": "user",
                "content": (
                    "Propose one call to the offered tool using harmless example arguments for this transport check. Nothing will execute."
                    if offered_tool is not None
                    else "Propose one call to the offered diagnostic tool with text ready. This is a non-executing commissioning check."
                ),
            }
        ],
    }
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=70)
    try:
        conn.request(
            "POST",
            "/v1/messages",
            json.dumps(req),
            {
                "content-type": "application/json",
                "x-api-key": LOCAL_RELAY_MARKER,
                "anthropic-version": "2023-06-01",
            },
        )
        res = conn.getresponse()
        raw = res.read(2_097_153)
        if len(raw) > 2_097_152:
            raise ValueError("oversized canary output")
        if adverse:
            return schema_refusal(res.status, raw, governed=governed)
        if res.status != 200:
            raise RuntimeError(
                f"{'governed' if governed else 'prebinding'} {'stream' if stream else 'complete'} canary HTTP {res.status}"
            )
        if stream:
            frames = [
                json.loads(line[5:])
                for line in raw.splitlines()
                if line.startswith(b"data:") and line[5:].strip() != b"[DONE]"
            ]
            starts = [
                frame["content_block"]
                for frame in frames
                if frame.get("type") == "content_block_start"
                and frame["content_block"].get("type") == "tool_use"
            ]
            if len(starts) != 1 or not any(f.get("type") == "message_stop" for f in frames):
                raise ValueError("incomplete stream canary")
            call = starts[0]
            args = json.loads(
                "".join(
                    f["delta"].get("partial_json", "")
                    for f in frames
                    if f.get("type") == "content_block_delta"
                )
                or "{}"
            )
            message = next(f["message"] for f in frames if f.get("type") == "message_start")
        else:
            message = json.loads(raw)
            (call,) = [b for b in message["content"] if b.get("type") == "tool_use"]
            args = call["input"]
        if (
            call.get("name") != tool["name"]
            or not isinstance(args, dict)
            or "nomos" in args
            or (offered_tool is None and not isinstance(args.get("text"), str))
        ):
            raise ValueError("canary tool projection mismatch")
        return {
            "http_status": res.status,
            "provider_message_id": message["id"],
            "provider_call_id": call["id"],
            "provider_model": message["model"],
            "business_arguments": args,
            "stream": stream,
        }
    finally:
        conn.close()
