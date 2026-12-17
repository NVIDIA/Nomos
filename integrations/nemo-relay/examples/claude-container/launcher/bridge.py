# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Move bytes between local sockets without terminating TLS or inspecting application data."""

import asyncio
import json
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

# Claude sends this public marker only to its local, network-isolated transport.
LOCAL_RELAY_MARKER = "local-relay-placeholder-not-a-secret"

# Stream protocols can release their final reference while a half-closed MCP response
# still has a live peer. Keep each forwarding task until both directions finish.
connections = set()


def council_origin(value):
    """Only a loopback HTTP origin with an explicit port may cross the bridge."""
    url = urlsplit(value)
    if (
        url.scheme != "http"
        or url.hostname not in ("127.0.0.1", "localhost")
        or not url.port
        or url.netloc.lower() != f"{url.hostname}:{url.port}"
        or url.path not in ("", "/")
        or url.query
        or url.fragment
    ):
        raise ValueError("expect a loopback Council MCP origin")
    return url


def accept(local_reader, local_writer, remote):
    task = asyncio.create_task(connect(local_reader, local_writer, remote))
    connections.add(task)
    task.add_done_callback(connections.discard)


async def connect(reader, writer, remote):
    try:
        other, out = await (
            asyncio.open_unix_connection(remote)
            if isinstance(remote, str)
            else asyncio.open_connection(*remote)
        )

        async def copy(src, dst):
            while chunk := await src.read(65536):
                dst.write(chunk)
                await dst.drain()
            if dst.can_write_eof():
                dst.write_eof()

        try:
            await asyncio.gather(copy(reader, out), copy(other, writer))
        finally:
            out.close()
    except (ConnectionError, OSError):
        pass
    finally:
        writer.close()


async def unix_to_tcp(path, host, port):
    server = await asyncio.start_unix_server(lambda r, w: accept(r, w, (host, port)), path)
    os.chmod(path, 0o600)
    return server


async def tcp_to_unix(port, path):
    return await asyncio.start_server(lambda r, w: accept(r, w, path), "127.0.0.1", port)


async def main():
    if sys.argv[1] == "client":
        onboarding = Path("/case/onboarding.json")
        if onboarding.is_file():
            if json.loads(onboarding.read_text()) != {"hasCompletedOnboarding": True}:
                raise ValueError("unexpected onboarding preference")
            # The entire CLI home is ephemeral. Project a single genuine preference.
            config = Path("/case/claude-config/.claude.json")
            with config.open("x") as stream:
                json.dump({"hasCompletedOnboarding": True}, stream)
            config.chmod(0o600)
        server = await tcp_to_unix(28411, "/case/relay.sock")
    else:
        server = await unix_to_tcp(sys.argv[2], sys.argv[3], int(sys.argv[4]))
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
