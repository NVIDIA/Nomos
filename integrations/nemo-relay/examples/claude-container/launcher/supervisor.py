# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Hold Council credentials, verify real Relay admission and renew an individual local session."""

import asyncio
import contextlib
import hashlib
import json
import os
import signal
import socket
import sys
import threading
import time
from pathlib import Path

from bridge import tcp_to_unix, unix_to_tcp
from first_offer import FirstOffer
from host_watch import observe_host_watch
from native_session import (
    AUDIT,
    CASE,
    COUNCIL_SECONDS,
    CTRL,
    HOOK,
    HOOK_SECONDS,
    RELAY,
    Session,
    digest,
    durable_store,
    file_digest,
    write,
)
from provider import canary, provider, strict_recovery_probe

from nemo_relay_nomos import native_contracts as c
from nemo_relay_nomos.native_broker import _CredentialCouncil, serve_broker
from nemo_relay_nomos.native_claude_bootstrap import claude_hook_settings
from nemo_relay_nomos.nomos_client import McpCouncil
from nemo_relay_nomos.settings import Connection
from nemo_relay_nomos.signing import PluginSigner
from nemo_relay_nomos.wire import canonical


def load(path):
    return json.loads(Path(path).read_text())


def load_admission_record(path):
    raw = Path(path).read_bytes()
    return json.loads(raw), hashlib.sha256(raw).hexdigest()


def positive_registration(options, signer, row):
    if (
        str(row.get("enabled")).lower() not in ("1", "true")
        or row.get("executor_id") != signer.executor_id
        or row.get("public_key_hex") != signer.public_key_hex
        or options["executor"] != signer.executor_id
        or options["observer_key"] != signer.public_key_hex
    ):
        raise ValueError("observer does not match the enabled deployment registration")
    return {
        "agent": options["agent"],
        "council": options["council"],
        "council_key": options["council_key"],
        "registration_hash": digest(row),
    }


class AuditCouncil:
    def __init__(self, transport):
        self.transport = transport
        self.public_key = transport.public_key

    async def authorize(self, **fields):
        row = {
            k: fields[k]
            for k in ("agent_id", "council_id", "tool_call", "user_request", "certified_evidence")
        }
        row["submitted_at"] = time.time()
        try:
            reply = await self.transport.authorize(**fields)
            row.update(
                {
                    k: reply.get(k)
                    for k in (
                        "status",
                        "decision_id",
                        "writ_id",
                        "guidance",
                        "missing_permissions",
                        "council_members",
                    )
                }
            )
            return reply
        except BaseException:
            row["status"] = "unresolved"
            raise
        finally:
            row["finished_at"] = time.time()
            with (AUDIT / "council.jsonl").open("a") as out:
                print(json.dumps(row, separators=(",", ":")), file=out, flush=True)


@contextlib.asynccontextmanager
async def gateway(prefix, upstream, name):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    with (AUDIT / (name + ".log")).open("wb") as out:
        proc = await asyncio.create_subprocess_exec(
            *prefix,
            "--bind",
            f"127.0.0.1:{port}",
            "--anthropic-base-url",
            upstream,
            cwd=CTRL,
            stdout=out,
            stderr=out,
        )
        try:
            async with asyncio.timeout(100):
                while True:
                    if proc.returncode is not None:
                        raise RuntimeError(f"{name} exited during startup")
                    try:
                        _, w = await asyncio.open_connection("127.0.0.1", port)
                        w.close()
                        break
                    except OSError:
                        await asyncio.sleep(0.2)
            yield port, proc
        finally:
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), 5)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()


async def probes(port, model, governed=False):
    result = {}
    for key, stream, adverse in (
        ("complete", False, False),
        ("stream", True, False),
        ("adverse", False, True),
    ):
        result[key] = await asyncio.to_thread(canary, port, model, stream, adverse=adverse, governed=governed)
    return result


def require_admission(previous, expires_at, stop, proc, broker, host_alive):
    if (
        stop.is_set()
        or not host_alive()
        or time.time() >= expires_at
        or proc.returncode is not None
        or broker.done()
        or any(file_digest(p) != v for p, v in previous.items())
    ):
        raise RuntimeError("admission evidence or service changed")


async def keep_admitted(gate, port, renew, stop):
    try:
        renew()
        gate.release(port)
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), 2)
            except TimeoutError:
                renew()
    finally:
        # The guarded gateway and broker can take seconds to drain.
        gate.withdraw()
        (CASE / "native-readiness.json").unlink(missing_ok=True)


async def main():
    os.umask(0o077)
    with observe_host_watch(Path("/inputs")) as host_alive:
        await supervise(host_alive)


async def supervise(host_alive):
    options = load("/inputs/options.json")
    previous = {}
    trace, previous["/inputs/isolation.json"] = load_admission_record("/inputs/isolation.json")
    acceptance, previous["/inputs/acceptance.json"] = load_admission_record("/inputs/acceptance.json")
    registration, previous["/inputs/te-record"] = load_admission_record("/inputs/te-record")
    if (
        acceptance.get("scope") != "local-cooperative-claude"
        or acceptance.get("accepted") is not True
        or not acceptance.get("reviewer")
        or trace["image_id"] != acceptance["image_id"]
        or not time.time() < acceptance["expires_at"]
    ):
        raise ValueError("operator acceptance missing or expired")
    options["expires_at"] = min(acceptance["expires_at"], time.time() + 3600)
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    signer = PluginSigner(bytes.fromhex(Path("/inputs/te-seed").read_text().strip()))
    identity = positive_registration(options, signer, registration)
    (AUDIT / "council.jsonl").touch(mode=0o600)
    async with await tcp_to_unix(28901, "/link/monitor.sock"):
        conn = Connection(
            options["agent"],
            options["council"],
            mcp_url="http://127.0.0.1:28901/mcp",
            proxy_token=Path("/inputs/monitor-token").read_text().strip(),
            timeout_s=COUNCIL_SECONDS,
        )
        transport = _CredentialCouncil(McpCouncil(conn), Path("/inputs/agent-token").read_text().strip())
        key = await transport.public_key(options["council"])
        if (
            key.get("public_key_hex") != options["council_key"]
            or key.get("council_id") != options["council"]
            or key.get("error")
        ):
            raise ValueError("live Council signing key differs from deployment")
        cfg = CTRL / "relay.toml"
        cfg.write_text('insecure_http_model_hosts = ["127.0.0.1"]\n')
        bare = CTRL / "bare.toml"
        bare.write_text("")
        strict_offer = threading.Event()
        with provider(options, strict_offer=strict_offer) as upstream:
            async with gateway(
                [RELAY, "--config", str(cfg), "--plugin-config-path", str(bare)],
                upstream,
                "prebinding-gateway",
            ) as (port, _):
                binding = await probes(port, options["model"])
                write(AUDIT / "prebinding.json", binding)
                support = await asyncio.to_thread(strict_recovery_probe, port, options["model"], strict_offer)
                write(AUDIT / "strict-recovery.json", support)
                options["claude_strict_recovery"] = support["compatible"]
        with provider(options, governed=True) as upstream, contextlib.ExitStack() as resources:
            gate = FirstOffer(upstream, host_alive)
            with gate.listen() as ingress:
                async with await unix_to_tcp(str(CASE / "relay.sock"), "127.0.0.1", ingress):
                    # Native hooks are installed before the client starts. Its first real
                    # Messages call waits at this gate until the broker and Relay are ready.
                    (CASE / "claude-config/settings.json").write_bytes(
                        canonical(claude_hook_settings(HOOK, HOOK_SECONDS))
                    )
                    write(
                        CASE / "startup.json",
                        {
                            "args": options["cli_args"],
                            "session": options["session_id"],
                            "workdir": options["workdir"],
                        },
                    )
                    try:
                        offer = await gate.first(stop, options["expires_at"])
                        if offer is None:
                            return
                        store = resources.enter_context(
                            contextlib.closing(
                                durable_store(
                                    (identity["agent"], identity["council"], "native-operator"),
                                    AUDIT / "native.sqlite",
                                )
                            )
                        )
                        session = Session(
                            options,
                            AuditCouncil(transport),
                            signer,
                            identity,
                            trace,
                            digest(acceptance),
                            offer,
                            store,
                        )
                        ended = asyncio.Event()
                        broker = asyncio.create_task(
                            serve_broker(
                                session.core,
                                c.BrokerConfig(
                                    str(session.socket), os.getuid(), session.creds, session.limits
                                ),
                                ended,
                            )
                        )
                        try:
                            async with asyncio.timeout(8):
                                while not session.socket.is_socket():
                                    await asyncio.sleep(0.05)
                            prefix = await asyncio.to_thread(session.install, binding, digest(acceptance))
                            async with gateway(prefix, upstream, "guarded-gateway") as (port, proc):
                                async with asyncio.timeout(70):
                                    while not (CTRL / "registration.json").exists():
                                        if proc.returncode is not None:
                                            raise RuntimeError("guarded gateway stopped before registration")
                                        await asyncio.sleep(0.2)
                                checks = await probes(port, options["model"], governed=True)
                                rows = [
                                    json.loads(r[0])
                                    for r in session.store.db.execute(
                                        "select payload from native_state where kind='call'"
                                    )
                                ]
                                for kind in ("complete", "stream"):
                                    check = checks[kind]
                                    (match,) = [
                                        r
                                        for r in rows
                                        if r["capture"]["key"]["provider_call_id"]
                                        == check["provider_call_id"]
                                        and r["capture"]["key"]["provider_response_id"]
                                        == check["provider_message_id"]
                                    ]
                                    if (
                                        not match.get("capture_id")
                                        or match.get("claim")
                                        or match["capture"]["business_arguments"]
                                        != check["business_arguments"]
                                    ):
                                        raise RuntimeError(
                                            "gateway released a different call than the broker captured"
                                        )
                                    check["capture_id"] = match["capture_id"]
                                write(AUDIT / "gateway-canaries.json", checks)
                                canary_hash = digest(checks)

                                def renew():
                                    require_admission(
                                        previous, options["expires_at"], stop, proc, broker, host_alive
                                    )
                                    session.ready(canary_hash)

                                await keep_admitted(gate, port, renew, stop)
                        finally:
                            ended.set()
                            await broker
                    finally:
                        gate.withdraw()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as exc:
        # No request, service response or credential text belongs on the terminal.
        import traceback

        frame = traceback.extract_tb(exc.__traceback__)[-1]
        detail = (
            str(exc)
            if isinstance(exc, (ValueError, RuntimeError)) and exc.__class__.__module__ == "builtins"
            else ""
        )
        safe = (
            detail
            if len(detail) < 95 and not any(x in detail for x in ["{", "https://", "sk-", "Bearer "])
            else ""
        )
        print(
            f"Supervisor stopped at {Path(frame.filename).name}:{frame.lineno} ({type(exc).__name__}) {safe}",
            file=sys.stderr,
        )
        sys.exit(1)
