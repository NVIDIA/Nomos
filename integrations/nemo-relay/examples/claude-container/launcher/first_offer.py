# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Hold a client's first Messages request until its immutable activation is ready."""

import asyncio
import contextlib
import http.client
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit


class FirstOffer:
    def __init__(self, counter_url, admission):
        # After admission, counts use the provider's counting endpoint directly.
        self.count_port = urlsplit(counter_url).port
        self.offered = threading.Event()
        self.ready = threading.Event()
        self.lock = threading.Lock()
        self.admission = admission
        self.verify = None
        self.tools = None
        self.port = None

    def release(self, port):
        with self.lock:
            if self.ready.is_set() or self.tools is None or not self.admission():
                raise RuntimeError("Unobserved or previously released Claude activation")
            self.port = port
            self.ready.set()

    def withdraw(self):
        with self.lock:
            self.port = None
            self.ready.set()  # Wake the first request even when startup failed.

    async def first(self, stop, expires_at):
        while True:
            if stop.is_set():
                return None
            if time.time() >= expires_at:
                raise RuntimeError("native commissioning expired while waiting for the first request")
            if not self.admission():
                raise RuntimeError("host admission is unavailable")
            if self.offered.is_set():
                return self.tools
            await asyncio.sleep(0.05)

    @contextlib.contextmanager
    def listen(self):
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                path = urlsplit(self.path).path
                if path not in ("/v1/messages", "/v1/messages/count_tokens"):
                    return self.send_error(404)
                try:
                    length = int(self.headers.get("content-length", "0"))
                    if not 0 < length <= 8_388_608:
                        return self.send_error(413)
                    raw = self.rfile.read(length)
                    if len(raw) != length:
                        return self.send_error(400)
                    if path == "/v1/messages":
                        if not owner.offered.is_set():
                            body = json.loads(raw)
                            if not isinstance(body, dict) or not isinstance(body.get("tools", []), list):
                                return self.send_error(400, "Invalid Messages request")
                            with owner.lock:
                                if not owner.offered.is_set():
                                    owner.tools = body.get("tools", [])
                                    owner.offered.set()
                        # Startup has to finish before even a byte of inference is forwarded.
                        if not owner.ready.wait(480):
                            return self.send_error(503, "Native activation has not completed")
                        verify = owner.verify
                        if verify is not None:
                            body = json.loads(raw)
                            if not isinstance(body, dict) or not isinstance(body.get("tools", []), list):
                                return self.send_error(400, "Invalid Messages request")
                            if not verify(body.get("tools", [])):
                                return self.send_error(503, "Guarded verification unavailable")
                    # A count can precede the first Messages request. Taking the same admission
                    # snapshot for both paths also closes new forwards before teardown drains.
                    with owner.lock:
                        admitted = owner.port if owner.port is not None and owner.admission() else None
                    if admitted is None:
                        self.send_response(503)
                        self.send_header("Retry-After", "1")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    port = owner.count_port if path == "/v1/messages/count_tokens" else admitted
                    with contextlib.closing(
                        http.client.HTTPConnection("127.0.0.1", port, timeout=180)
                    ) as conn:
                        headers = {
                            key: value
                            for key, value in self.headers.items()
                            if key.lower()
                            not in (
                                "host",
                                "connection",
                                "transfer-encoding",
                                "content-length",
                                "proxy-connection",
                            )
                        }
                        conn.request("POST", self.path, raw, headers)
                        response = conn.getresponse()
                        self.send_response(response.status)
                        for key, value in response.getheaders():
                            if key.lower() in (
                                "content-type",
                                "content-encoding",
                                "request-id",
                                "retry-after",
                            ):
                                self.send_header(key, value)
                        self.send_header("Connection", "close")
                        self.end_headers()
                        while block := response.read1(65536):
                            self.wfile.write(block)
                            self.wfile.flush()
                except (ValueError, ConnectionError, OSError, http.client.HTTPException):
                    self.close_connection = True

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_port
        finally:
            self.withdraw()
            server.shutdown()
            server.server_close()
            thread.join()
