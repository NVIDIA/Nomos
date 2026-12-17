# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Hold Council credentials, verify real Relay admission and renew an individual local session."""

import asyncio
import contextlib
import dataclasses
import hashlib
import json
import os
import signal
import socket
import sys
import threading
import time
from pathlib import Path

from bridge import council_origin, tcp_to_unix, unix_to_tcp
from first_offer import FirstOffer
from guard_scope import exact_guard_scope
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
from provider import canary, diagnostic_name, diagnostic_tool, provider, strict_recovery_probe

from nemo_relay_nomos import native_contracts as c
from nemo_relay_nomos.native_broker import prompt_receiver, serve_broker
from nemo_relay_nomos.native_claude_bootstrap import claude_hook_settings
from nemo_relay_nomos.native_rpc import _record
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


class BridgedCouncil(McpCouncil):
    """Keep the isolated socket as the destination and preserve the Council's HTTP authority."""

    def __init__(self, connection, origin):
        super().__init__(connection)
        self.authority = council_origin(origin).netloc

    def _headers(self):
        return {**super()._headers(), "Host": self.authority}


class AuditCouncil:
    def __init__(self, transport):
        self.transport = transport
        self.public_key = transport.public_key

    async def authorize(self, **fields):
        row = {k: fields[k] for k in ("agent_id", "council_id", "tool_call")}
        # The broker always places the verified prompt first. Never log its stdout.
        observation, *tool_results = fields["certified_evidence"]
        row["certified_evidence"] = tool_results
        row["prompt_signature"] = observation["evidence"]["signature"]
        context = json.loads(fields["context"])
        if context.get("source") != "UserPromptSubmit":
            raise ValueError("operator_prompt_unavailable")
        prompt = context["current_operator_request"]
        row["user_request_sha256"] = hashlib.sha256(prompt.encode()).hexdigest()
        row["user_request_chars"] = len(prompt)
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


def reviewed_scope(options, acceptance, trace):
    # Keep the original file digests for detecting withdrawal. Policy and hook
    # hashes use canonical names so an equivalent approval has one representation.
    for record in (options, acceptance, trace):
        if "guarded_tool_names" in record:
            record["guarded_tool_names"] = exact_guard_scope(record["guarded_tool_names"])
    names = options.get("guarded_tool_names")
    if names != acceptance.get("guarded_tool_names") or names != trace.get("guarded_tool_names"):
        raise ValueError("reviewed scope differs from the launcher or the client isolation evidence")
    return tuple(names) if names is not None else None


def require_admission(previous, expires_at, stop, proc, broker, host_alive):
    if (
        stop.is_set()
        or not host_alive()
        or time.time() >= expires_at
        or (proc is not None and proc.returncode is not None)
        or (broker is not None and broker.done())
        or any(file_digest(p) != v for p, v in previous.items())
    ):
        raise RuntimeError("admission evidence or service changed")


class Admission:
    """Serialize dispatch decisions and permanently latch withdrawal, even between polls."""

    def __init__(self, previous, expires_at, stop, host_alive):
        self.previous, self.expires_at = previous, expires_at
        self.stop, self.host_alive = stop, host_alive
        self.deadline = time.monotonic() + max(0, expires_at - time.time())
        self.lock = threading.Lock()
        self.withdrawn = False
        self.proc = self.broker = None

    def __call__(self):
        with self.lock:
            if not self.withdrawn:
                try:
                    require_admission(
                        self.previous, self.expires_at, self.stop, self.proc, self.broker, self.host_alive
                    )
                    self.withdrawn = time.monotonic() >= self.deadline
                except (OSError, RuntimeError):
                    self.withdrawn = True
            return not self.withdrawn

    def check(self):
        if not self():
            raise RuntimeError("admission evidence or service changed")

    def withdraw(self):
        with self.lock:
            self.withdrawn = True


def selected_tool(offer, scope, *, deferred=False):
    selected = [t for t in offer if scope is None or t["name"] in scope]
    for tool in selected:
        if not tool.get("defer_loading"):
            return tool
    if deferred and selected:
        # Discovery can leave defer_loading set. The isolated one-tool check
        # explicitly offers the same input schema and never dispatches a tool.
        return {k: v for k, v in selected[0].items() if k != "defer_loading"}
    return None


def verify_capture(session, check, tool_name):
    scope = digest(dataclasses.asdict(session.binding))
    matches = [
        row["value"]
        for row in session.store.native_scan("call", scope, now=time.time())
        if row["value"]["capture"]["key"]["provider_call_id"] == check["provider_call_id"]
        and row["value"]["capture"]["key"]["provider_response_id"] == check["provider_message_id"]
    ]
    if not check["guarded"]:
        if matches:
            raise RuntimeError("native-only commissioning call was captured")
        return
    if len(matches) != 1:
        raise RuntimeError("missing or ambiguous commissioning capture")
    match = matches[0]
    capture = match["capture"]
    if (
        not match.get("capture_id")
        or match.get("claim")
        or capture["tool_name"] != tool_name
        or canonical(capture["business_arguments"]) != canonical(check["business_arguments"])
    ):
        raise RuntimeError("gateway released a different call than the broker captured")
    session.core.cancel_request(_record(c.RequestHandle, capture["request"]), "commissioning_complete")
    check["capture_id"] = match["capture_id"]


async def probes(port, model, admission, *, session=None, selected=None):
    scope = session.scope if session is not None else None
    result = {}
    for key, stream, adverse in (
        ("complete", False, False),
        ("stream", True, False),
        ("adverse", False, True),
    ):
        admission.check()
        name = scope[0] if adverse and scope is not None else diagnostic_name(scope)
        check = await asyncio.to_thread(
            canary,
            port,
            model,
            stream,
            adverse=adverse,
            governed=session is not None,
            offered_tool=selected,
            name=name,
        )
        admission.check()
        if session is not None and not adverse:
            check["guarded"] = selected is not None or scope is None
            verify_capture(session, check, selected["name"] if selected is not None else name)
        result[key] = check
    return result


class Commissioning:
    """Permit native-only turns while waiting for a real guarded schema."""

    def __init__(self, session, gate, port, admission):
        self.session, self.gate, self.port, self.admission = session, gate, port, admission
        self.loop = asyncio.get_running_loop()
        self.lock = asyncio.Lock()
        self.verified = False
        self.canary_hash = None

    async def commission(self, selected):
        async with self.lock:
            if self.verified:
                return
            checks = await probes(
                self.port,
                self.session.options["model"],
                self.admission,
                session=self.session,
                selected=selected,
            )
            checks["guarded_capture"] = "verified" if selected is not None else "pending"
            write(AUDIT / "gateway-canaries.json", checks)
            self.canary_hash = digest(checks)
            self.renew()
            self.verified = selected is not None
            self.gate.verify = None if self.verified else self.verify

    def verify(self, tools):
        # Called by the ingress thread. Diagnostics address the guarded gateway
        # directly, so a pending user request never waits on itself.
        try:
            self.admission.check()
            selected = selected_tool(tools, self.session.scope, deferred=True)
            if selected is not None:
                future = asyncio.run_coroutine_threadsafe(self.commission(selected), self.loop)
                future.result(timeout=230)
            return True
        except Exception:
            self.admission.withdraw()
            return False

    def renew(self):
        self.admission.check()
        self.session.ready(self.canary_hash)


async def keep_admitted(gate, port, renew, stop, *, admission=None):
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
        if admission is not None:
            admission.withdraw()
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
    scope = reviewed_scope(options, acceptance, trace)
    options["expires_at"] = min(acceptance["expires_at"], time.time() + 3600)
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    admission = Admission(previous, options["expires_at"], stop, host_alive)
    signer = PluginSigner(bytes.fromhex(Path("/inputs/te-seed").read_text().strip()))
    identity = positive_registration(options, signer, registration)
    (AUDIT / "council.jsonl").touch(mode=0o600)
    async with await tcp_to_unix(28901, "/link/council.sock"):
        conn = Connection(
            options["agent"],
            options["council"],
            mcp_url="http://127.0.0.1:28901/mcp",
            auth_token=Path("/inputs/agent-token").read_text().strip(),
            timeout_s=COUNCIL_SECONDS,
        )
        transport = BridgedCouncil(conn, options["council_origin"])
        admission.check()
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
        admission.check()
        with provider(options, admission=admission, strict_offer=strict_offer) as upstream:
            async with gateway(
                [RELAY, "--config", str(cfg), "--plugin-config-path", str(bare)],
                upstream,
                "prebinding-gateway",
            ) as (port, _):
                binding = await probes(port, options["model"], admission)
                write(AUDIT / "prebinding.json", binding)
                admission.check()
                support = await asyncio.to_thread(strict_recovery_probe, port, options["model"], strict_offer)
                write(AUDIT / "strict-recovery.json", support)
                options["claude_strict_recovery"] = support["compatible"]
        admission.check()
        with (
            provider(options, admission=admission, governed=True) as upstream,
            contextlib.ExitStack() as resources,
        ):
            gate = FirstOffer(upstream, admission)
            with gate.listen() as ingress:
                async with (
                    await unix_to_tcp(str(CASE / "relay.sock"), "127.0.0.1", ingress),
                    prompt_receiver(
                        CASE,
                        options["session_id"],
                        signer=signer,
                        agent_id=identity["agent"],
                        council_id=identity["council"],
                        # --print supplies one argument and launches Docker without -i.
                        single_input=options["print"] is True,
                    ) as prompts,
                ):
                    # Native hooks are installed before the client starts. Its first real
                    # Messages call waits at this gate until the broker and Relay are ready.
                    (CASE / "claude-config/settings.json").write_bytes(
                        canonical(claude_hook_settings(HOOK, HOOK_SECONDS, scope, prompt_capture=True))
                    )
                    admission.check()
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
                        # Observed inventories need a binding to carry the execution context.
                        # A tool-free request uses the transport diagnostic as that template
                        # only. The actual offer and the client's request stay untouched.
                        template = offer or [diagnostic_tool(diagnostic_name(scope))]
                        session = Session(
                            options,
                            AuditCouncil(transport),
                            signer,
                            identity,
                            trace,
                            digest(acceptance),
                            template,
                            store,
                            prompts=prompts,
                        )
                        resources.callback(session.close)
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
                            admission.broker = broker
                            async with asyncio.timeout(8):
                                while not session.socket.is_socket():
                                    await asyncio.sleep(0.05)
                            admission.check()
                            prefix = await asyncio.to_thread(session.install, binding, digest(acceptance))
                            admission.check()
                            async with gateway(prefix, upstream, "guarded-gateway") as (port, proc):
                                admission.proc = proc
                                async with asyncio.timeout(70):
                                    while not (CTRL / "registration.json").exists():
                                        admission.check()
                                        await asyncio.sleep(0.2)
                                checks = Commissioning(session, gate, port, admission)
                                await checks.commission(selected_tool(offer, scope))
                                await keep_admitted(gate, port, checks.renew, stop, admission=admission)
                        finally:
                            ended.set()
                            await broker
                    finally:
                        admission.withdraw()
                        gate.withdraw()
                        (CASE / "native-readiness.json").unlink(missing_ok=True)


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
