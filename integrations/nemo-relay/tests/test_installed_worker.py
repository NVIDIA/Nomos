# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Opt-in acceptance test: the real Relay CLI installs the bundle, the real host runs the worker.

An application with no Nomos code makes ordinary ``llm.execute`` / ``tools.execute``
calls. Loopback MCP (Council) and HTTP (Executor) services sign with test-only keys.

Set NOMOS_TEST_RELAY_BIN to the Relay 1.0 CLI matching the installed ``nemo-relay``
binding. ``plugins install`` verifies and installs the bundle into a fresh environment.
Set NOMOS_TEST_WHEELHOUSE to a directory of wheels (``scripts/wheelhouse.sh``) to install offline.
"""

import asyncio
import base64
import hashlib
import ipaddress
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

if not os.getenv("NOMOS_TEST_RELAY_BIN"):
    pytest.skip("opt-in installed Relay acceptance test", allow_module_level=True)

import tomli_w
import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from mcp.server.fastmcp import FastMCP
from nemo_relay import (
    LLMRequest,
    ScopeType,
    ToolExecutionInterceptOutcome,
    ToolExecutionResult,
    create_scope_stack,
    fork_scope_stack,
    intercepts,
    llm,
    plugin,
    scope,
    subscribers,
    tools,
    use_scope_stack,
)
from nemo_relay.codecs import OpenAIChatCodec
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from support import (
    FIXTURE_ACCOUNT_TOKEN,
    LOCAL_TOOL,
    TOOL,
    TURN,
    Council,
    base_config,
    call,
    cite,
    history,
    observed_user_request,
    sign_result,
)

pytestmark = pytest.mark.installed
PACKAGE = Path(__file__).resolve().parents[1]
BUNDLE_FILES = ("pyproject.toml", "relay-plugin.toml", "LICENSE", "NOTICE", "README.md")


def build_bundle(directory: Path, *, gate_restarts: bool = False) -> Path:
    bundle = directory / "bundle"
    bundle.mkdir()
    shutil.copytree(
        PACKAGE / "nemo_relay_nomos",
        bundle / "nemo_relay_nomos",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    for name in BUNDLE_FILES:
        shutil.copy2(PACKAGE / name, bundle / name)
    manifest = bundle / "relay-plugin.toml"
    data = tomllib.loads(manifest.read_text())
    artifact = (bundle / data["source"]["artifact"]).read_bytes()
    assert data["integrity"]["sha256"] == "sha256:" + hashlib.sha256(artifact).hexdigest(), "stale integrity"
    if gate_restarts:
        gate = "managed_worker_restart_gate"
        path = Path("nemo_relay_nomos") / f"{gate}.py"
        shutil.copy2(Path(__file__).with_name("fixtures") / path.name, bundle / path)
        data["source"]["artifact"] = str(path)
        data["integrity"]["sha256"] = "sha256:" + hashlib.sha256((bundle / path).read_bytes()).hexdigest()
        data["load"]["entrypoint"] = f"nemo_relay_nomos.{gate}:main"
        data["load"]["forward_env"] = ["NOMOS_TEST_RESTART_STATE"]
        manifest.write_text(tomli_w.dumps(data))
    return manifest


def install(directory: Path, cfg: dict, monkeypatch, *, restart_state: Path | None = None) -> Path:
    manifest = build_bundle(directory, gate_restarts=restart_state is not None)
    archive = directory / "nomos-worker.tar.gz"
    with tarfile.open(archive, "w:gz") as bundle:
        bundle.add(manifest.parent, arcname="nomos-worker")
    digest = "sha256:" + hashlib.sha256(archive.read_bytes()).hexdigest()
    xdg = directory / "xdg"
    config_dir = xdg / "nemo-relay"
    config_dir.mkdir(parents=True)
    registry = config_dir / "plugins.toml"
    policy = {"plugins": {"policy": {"defaults": {"startup": "required"}}}}
    registry.write_text(tomli_w.dumps(policy))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    monkeypatch.setenv("NEMO_RELAY_TEST_SKIP_IMPLICIT_CONFIG", "1")
    monkeypatch.setenv("NEMO_RELAY_PYTHON", sys.executable)
    if restart_state is not None:
        monkeypatch.setenv("NOMOS_TEST_RESTART_STATE", str(restart_state))
    if os.getenv("NOMOS_TEST_WHEELHOUSE"):
        monkeypatch.setenv("PIP_NO_INDEX", "1")
        monkeypatch.setenv("PIP_FIND_LINKS", os.environ["NOMOS_TEST_WHEELHOUSE"])
    cli = os.environ["NOMOS_TEST_RELAY_BIN"]
    installed = subprocess.run(
        [cli, "plugins", "install", f"file:{archive}", "--user", "--no-enable", "--approve-sha256", digest],
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert installed.returncode == 0, installed.stderr[-4000:] + installed.stdout[-2000:]
    write_config(registry, cfg)
    enabled = subprocess.run(
        [cli, "--plugin-config-path", str(registry), "plugins", "enable", "nomos.council"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert enabled.returncode == 0, enabled.stderr
    return registry


def write_config(registry: Path, cfg: dict) -> None:
    document = tomllib.loads(registry.read_text())
    document["plugins"]["dynamic"][0]["config"] = cfg
    registry.write_text(tomli_w.dumps(document))


def loopback_certificate(directory: Path) -> tuple[Path, Path]:
    """Generate a test-only TLS certificate for the loopback server and its clients."""
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), True)
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = directory / "loopback.crt", directory / "loopback.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    key_path.chmod(0o600)
    return cert_path, key_path


def require_mcp_bearer(app, account_token):
    """The loopback Council requires its account token starting at MCP initialization."""

    async def authenticate_mcp(request, call_next):
        if request.url.path.rstrip("/") == "/mcp" and request.headers.getlist("authorization") != [
            f"Bearer {account_token}"
        ]:
            return Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})
        return await call_next(request)

    app.add_middleware(BaseHTTPMiddleware, dispatch=authenticate_mcp)


class Services:
    """A loopback Council (MCP) and Executor (HTTP) with test-only signing keys."""

    def __init__(self, *, account_token: str = FIXTURE_ACCOUNT_TOKEN, tls: tuple[Path, Path] | None = None):
        self.tls = tls
        self.council, self.results = Council(), []
        self.tamper_next = False
        self.council_delay_s = 0.0
        mcp = FastMCP("test-council", stateless_http=True, json_response=True)

        @mcp.tool()
        async def council_authorize(
            agent_id: str,
            council_id: str,
            description: str = "",
            justification: str = "",
            target_resource: str = "",
            blast_radius: str = "",
            evidence: list[str] | None = None,
            certified_evidence: list[dict] | None = None,
            command: str = "",
            working_directory: str = "",
            context: str = "",
            api_version: str = "v1",
            tool_call: dict | None = None,
            policy_only: bool = False,
            host_approval: dict | None = None,
        ) -> dict:
            fields = {k: v for k, v in locals().items() if k != "self"}
            await asyncio.sleep(self.council_delay_s)
            self.council.status = "denied" if command.startswith("/bin/rm") else "approved"
            return await self.council.authorize(**fields)

        @mcp.tool()
        async def council_get_public_key(council_id: str = "", api_version: str = "v1") -> dict:
            return await self.council.public_key(council_id)

        async def execute(request):
            body = await request.json()
            writ = json.loads(base64.b64decode(body["writ"]))
            assert request.headers["X-Agent-ID"] == writ["target_agent_id"]
            result = sign_result(writ)
            if self.tamper_next:
                result["stdout"], self.tamper_next = "UNVERIFIED OUTPUT", False
            self.results.append(result)
            return JSONResponse(result)

        self.app = mcp.streamable_http_app()
        require_mcp_bearer(self.app, account_token)
        self.app.routes.append(Route("/execute", execute, methods=["POST"]))

    async def __aenter__(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        scheme = "https" if self.tls else "http"
        self.url = f"{scheme}://127.0.0.1:{sock.getsockname()[1]}"
        cert, key = self.tls or (None, None)
        self.server = uvicorn.Server(
            uvicorn.Config(self.app, log_level="error", ssl_certfile=cert, ssl_keyfile=key)
        )
        self.task = asyncio.create_task(self.server.serve(sockets=[sock]))
        while not self.server.started:
            if self.task.done():
                await self.task
            await asyncio.sleep(0.01)
        return self

    async def __aexit__(self, *exc):
        self.server.should_exit = True
        await self.task


def must_not_run(args):
    raise AssertionError(f"the application's own run_shell ran with {args}")


@pytest.fixture(autouse=True)
def application_agent():
    """A framework must provide one native Agent owner for model and tool callbacks."""
    with use_scope_stack(create_scope_stack()), scope.scope("fixture-agent", ScopeType.Agent):
        yield


async def ask_model(provider_requests, messages=None, *, proposals=()):
    """Return synthetic provider proposals with known IDs through the real response codec."""

    async def model_provider(request):
        """Supply controlled model proposals for installed-worker authorization tests."""
        provider_requests.append(request.content)
        calls = [
            {"id": identity, "type": "function", "function": {"name": name, "arguments": "{}"}}
            for identity, name in proposals
        ]
        return {
            "id": "fixture",
            "model": "fixture",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": None, "tool_calls": calls},
                    "finish_reason": "tool_calls" if calls else "stop",
                }
            ],
        }

    messages = messages or [{"role": "user", "content": "check and cite"}]
    await llm.execute(
        "model",
        LLMRequest({}, {"messages": messages, "tools": [TOOL, LOCAL_TOOL]}),
        model_provider,
        codec=OpenAIChatCodec(),
        response_codec=OpenAIChatCodec(),
    )
    return None  # no model-carried correlation token


async def run(ctx, func=must_not_run):
    return await tools.execute(ctx.tool_name, ctx.args, func, tool_call_id=ctx.tool_call_id)


@pytest.mark.parametrize("selector", [{}, {"harnesses": {"active": "direct"}}], ids=["default", "direct"])
async def test_plain_and_langchain_calls_share_one_installed_worker(tmp_path, monkeypatch, selector):
    pytest.importorskip("langchain")
    from langchain.agents.middleware import ModelRequest, ModelResponse, ToolCallRequest
    from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
    from nemo_relay.integrations.langchain import NemoRelayMiddleware, _serialization

    class NamedModel(FakeMessagesListChatModel):
        model_name: str = "fixture"

    middleware = NemoRelayMiddleware()
    dispatched = []
    turns = []

    async def model_handler(req):
        assert all("nomos" in tool["function"]["parameters"]["required"] for tool in req.tools)
        messages = [msg.content for msg in [req.system_message, *req.messages] if msg is not None]
        turns.append(TURN.search(str(messages))[0])
        return ModelResponse(result=[AIMessage(content="Fixture response")])

    async def invoke(ctx):
        request = ToolCallRequest(
            tool_call={"id": ctx.tool_call_id, "name": ctx.tool_name, "args": ctx.args, "type": "tool_call"},
            tool=None,
            state={},
            runtime=None,
        )

        async def handler(req):
            dispatched.append(req.tool_call["args"])
            return ToolMessage(
                content="visible",
                artifact="host-only",
                tool_call_id=req.tool_call["id"],
                status="error" if req.tool_call["id"] == "failed" else "success",
            )

        return await middleware.awrap_tool_call(request, handler)

    async with Services() as services:
        cfg = base_config(guard={"include": ["*"]}, **selector)
        cfg["connection"].update(mcp_url=services.url + "/mcp", executor_url=services.url)
        registry = install(tmp_path, cfg, monkeypatch)
        activation = await plugin.initialize(plugin.PluginConfig(), str(registry))
        try:
            await middleware.awrap_model_call(
                ModelRequest(
                    model=NamedModel(responses=[]),
                    messages=[HumanMessage(content="Use the tools")],
                    tools=[TOOL, LOCAL_TOOL],
                ),
                model_handler,
            )
            (token,) = turns
            denied = await invoke(call(turn=token, call_id="denied", command="/bin/rm fixture"))
            assert denied.status == "error" and denied.tool_call_id == "denied"
            assert json.loads(denied.content)["status"] == "denied"
            assert not dispatched and not services.results

            plain = await run(
                call(name="read_file", turn=token, call_id="plain", path="a"),
                lambda args: ToolExecutionResult(args["path"]),
            )
            assert plain.result["status"] == "executed" and plain.result["output"] == "a"

            local = call(name="read_file", turn=token, call_id="typed", path="b")
            for reply in (await invoke(local), await invoke(local)):
                assert reply.tool_call_id == "typed" and reply.artifact == "host-only"
                receipt = json.loads(reply.content)
                assert receipt["status"] == "executed" and receipt["output"] == "visible"
                assert "host-only" not in reply.content
            assert dispatched == [{"path": "b"}]
            remote = await invoke(call(turn=token, call_id="remote", command="echo fixture"))
            assert remote.tool_call_id == "remote" and json.loads(remote.content)["status"] == "executed"
            assert len(services.results) == 1 and len(dispatched) == 1

            failed_call = call(name="read_file", turn=token, call_id="failed", path="c")
            for failed in (await invoke(failed_call), await invoke(failed_call)):
                assert failed.tool_call_id == "failed" and failed.status == "error"
                assert json.loads(failed.content)["status"] == "execution_failed"
            assert dispatched.count({"path": "c"}) == 1

            async def inspect_next(req):
                (message,) = [msg for msg in req.messages if isinstance(msg, ToolMessage)]
                assert message.tool_call_id == "failed"
                assert json.loads(message.content)["status"] == "execution_failed"
                # Stock 0.11.2 drops status here. The documented host patch preserves it.
                stock = "f40d5bc9f8107d2fed80a0797146a13c18c3d83b414c0679a88449953a7ee923"
                source_digest = hashlib.sha256(Path(_serialization.__file__).read_bytes()).hexdigest()
                assert message.status == ("success" if source_digest == stock else "error")
                return ModelResponse(result=[AIMessage(content="Failure received")])

            await middleware.awrap_model_call(
                ModelRequest(
                    model=NamedModel(responses=[]),
                    messages=[
                        HumanMessage(content="Read the file"),
                        AIMessage(
                            content="",
                            tool_calls=[{"name": "read_file", "id": "failed", "args": {"path": "c"}}],
                        ),
                        failed,
                    ],
                    tools=[TOOL, LOCAL_TOOL],
                ),
                inspect_next,
            )
        finally:
            await activation.close()


async def test_installed_worker_governs_an_uninstrumented_application(tmp_path, monkeypatch):
    """Exercise authorization through an installed worker without application-side Nomos code."""
    cfg = base_config(
        guard={"include": ["*"], "exclude": ["unguarded"]},
        tools={"run_shell": {"executor": "nomos_http", "command_argument": "command"}},
        tool_call={"subject": "opaque-test-user"},
    )
    token = tmp_path / "token"
    token.write_text("worker-file-token\n")
    token.chmod(0o600)
    cfg["connection"]["auth_token"] = {"file": str(token)}
    async with Services(account_token="worker-file-token") as services:
        cfg["connection"].update(mcp_url=services.url + "/mcp", executor_url=services.url)
        registry = install(tmp_path, cfg, monkeypatch)
        activation = await plugin.initialize(plugin.PluginConfig(), str(registry))
        try:
            # H2 prepares intent schemas and binds the provider's proposed IDs without a model-carried token.
            requests = []
            t = await ask_model(
                requests,
                proposals=[
                    ("first", "run_shell"),
                    ("local", "read_file"),
                    ("deny", "run_shell"),
                    ("second", "run_shell"),
                ],
            )
            params = [tool["function"]["parameters"] for tool in requests[0]["tools"]]
            assert all(p["required"][-1] == "nomos" for p in params)

            # H3, nomos_http: the Executor runs it; the application's function never does.
            first_call = call(turn=t, call_id="first", command="echo hello")
            first = await run(first_call)
            assert first.result["status"] == "executed", first.result
            assert first.result["evidence_status"] == "locally_verified"
            assert "auth_token" not in services.council.calls[0]
            assert first.annotation["nomos"]["evidence_id"] == first.result["evidence_id"]
            eid = first.result["evidence_id"]

            # H3, local: the application's function runs after approval, without `nomos`.
            seen = []
            local_call = call(name="read_file", turn=t, call_id="local", path="/etc/hostname")
            local = await run(
                local_call, lambda args: (seen.append(args), ToolExecutionResult({"text": "host"}))[1]
            )
            assert local.result["output"] == {"text": "host"} and seen == [{"path": "/etc/hostname"}]
            structured_request = services.council.calls[1]
            assert structured_request["tool_call"] == {
                "schema_version": 1,
                "tool_name": "read_file",
                "arguments": {"path": "/etc/hostname"},
                "subject": "opaque-test-user",
            }

            # Denial: the full Council response comes back from tools.execute.
            denied_call = call(turn=t, call_id="deny", command="/bin/rm -rf /")
            denied = await run(denied_call)
            assert denied.result["status"] == "denied"
            assert denied.result["council"]["council_members"][0]["member_id"] == "blast-containment"

            # The next model request, carrying the transcript, continues the conversation and lists its
            # evidence: tool and arguments, never the output.
            seen_so_far = history(
                "check and cite",
                (first_call, first.result),
                (local_call, local.result),
                (denied_call, denied.result),
            )
            t2 = await ask_model(
                requests,
                seen_so_far,
                proposals=[("second_new", "run_shell"), ("bad", "run_shell"), ("stale", "run_shell")],
            )
            catalog = requests[-1]["messages"][-1]["content"]
            assert eid in catalog and '"command":"echo hello"' in catalog and "second" not in catalog
            assert denied.result["evidence_id"] in catalog and local.result["evidence_id"] in catalog

            # Citation: the cited record reaches the Council as the full signed original.
            second = await run(cite(t2, eid, call_id="second_new", command="echo next"))
            assert second.result["status"] == "executed"
            cited, observed_request = services.council.calls[-1]["certified_evidence"]
            assert cited == services.results[0]
            observation = json.loads(observed_request["stdout"])
            assert observation["type"] == "nomos.observed_user_request"
            assert observation["turn_token"].startswith("rq_")
            assert observation["text"] == "check and cite"
            first_observation = json.loads(services.council.calls[0]["certified_evidence"][0]["stdout"])
            assert observation["turn_token"] != first_observation["turn_token"]

            # Replay: the same call id and arguments return the stored outcome; nothing is re-sent.
            replay = await run(first_call)
            assert replay.result["evidence_id"] == eid and len(services.results) == 2

            # New application tools are governed automatically. Only the explicit exclusion passes through.
            blocked = await tools.execute("new_app_tool", {}, must_not_run)
            assert blocked.result["execution_status"] == "not_executed"
            plain = await tools.execute("unguarded", {}, lambda args: ToolExecutionResult({"local": True}))
            assert plain.result == {"local": True}

            # A tampered Executor result is quarantined, and its output withheld.
            services.tamper_next = True
            bad = await run(call(turn=t2, call_id="bad", command="echo tamper"))
            assert bad.result["evidence_status"] == "invalid" and "stdout" not in bad.result
        finally:
            await activation.close()

        # Restart: evidence and turns live in the worker's memory, so a new activation starts empty.
        council_calls = len(services.council.calls)
        activation = await plugin.initialize(plugin.PluginConfig(), str(registry))
        try:
            old_turn = await run(cite(t2, eid, call_id="stale", command="echo stale"))
            assert old_turn.result["status"] == "native_context_unavailable", old_turn.result
            t3 = await ask_model(requests, seen_so_far, proposals=[("fresh", "run_shell")])
            assert eid not in requests[-1]["messages"][-1]["content"], "a new worker lists no old evidence"
            old_evidence = await run(cite(t3, eid, call_id="fresh", command="echo stale"))
            assert old_evidence.result["status"] == "evidence_not_found", old_evidence.result
            assert len(services.council.calls) == council_calls, "a stale citation must not reach the Council"
        finally:
            await activation.close()


async def test_installed_worker_keeps_origins_separate_through_agent_scope_forks(tmp_path, monkeypatch):
    cfg = base_config(
        guard={"include": ["read_file"]},
        tools={"read_file": {"executor": "local"}},
        tool_call={"subject": "fixture-user"},
    )
    async with Services() as services:
        cfg["connection"].update(mcp_url=services.url + "/mcp", executor_url=services.url)
        registry = install(tmp_path, cfg, monkeypatch)
        activation = await plugin.initialize(plugin.PluginConfig(), str(registry))
        barrier = asyncio.Barrier(2)

        async def agent(label):
            with use_scope_stack(create_scope_stack()), scope.scope(label, ScopeType.Agent):
                with use_scope_stack(fork_scope_stack()):
                    await ask_model(
                        [],
                        [{"role": "user", "content": f"fixture request for {label}"}],
                        proposals=[("shared-provider-id", "read_file")],
                    )
                await asyncio.wait_for(barrier.wait(), timeout=10)
                with use_scope_stack(fork_scope_stack()):
                    result = await run(
                        call(name="read_file", call_id="shared-provider-id", path=label),
                        lambda args: ToolExecutionResult(args),
                    )
                assert result.result["status"] == "executed", result.result
                assert result.result["output"] == {"path": label}

        try:
            await asyncio.gather(agent("agent-a"), agent("agent-b"))
            assert len(services.council.calls) == 2
            contexts = {
                request["tool_call"]["arguments"]["path"]: observed_user_request(request)
                for request in services.council.calls
            }
            for label in ("agent-a", "agent-b"):
                assert f"fixture request for {label}" in contexts[label]
        finally:
            await activation.close()


async def test_without_a_signing_key_the_installed_worker_offers_and_stores_no_evidence(
    tmp_path, monkeypatch
):
    """Verify managed-worker execution remains governed when evidence signing is disabled."""
    cfg = base_config()
    del cfg["signing_key"]
    async with Services() as services:
        cfg["connection"].update(mcp_url=services.url + "/mcp", executor_url=services.url)
        registry = install(tmp_path, cfg, monkeypatch)
        activation = await plugin.initialize(plugin.PluginConfig(), str(registry))
        try:
            requests = []
            t = await ask_model(
                requests,
                proposals=[
                    ("first", "run_shell"),
                    ("local", "read_file"),
                    ("deny", "run_shell"),
                    ("second", "run_shell"),
                ],
            )
            nomos = requests[0]["tools"][0]["function"]["parameters"]["properties"]["nomos"]
            assert "evidence" not in nomos["properties"]
            first_call = call(turn=t, call_id="first", command="echo hello")
            first = await run(first_call)
            assert first.result["status"] == "executed" and "evidence_id" not in first.result, first.result
            await ask_model(requests, history("check and cite", (first_call, first.result)))
            assert "Nomos turn:" not in json.dumps(requests[-1])
            assert "evidence catalog" not in requests[-1]["messages"][-1]["content"]
        finally:
            await activation.close()


async def test_worker_environment_is_stripped_so_env_references_fail_closed(tmp_path, monkeypatch):
    """Pins the Relay finding: a managed worker does not inherit the host's environment."""
    monkeypatch.setenv("NOMOS_TEST_TOKEN", "present-in-host")
    cfg = base_config()
    cfg["connection"]["auth_token"] = {"env": "NOMOS_TEST_TOKEN"}
    registry = install(tmp_path, cfg, monkeypatch)
    with pytest.raises(Exception, match="NOMOS_TEST_TOKEN"):
        activation = await plugin.initialize(plugin.PluginConfig(), str(registry))
        await activation.close()


async def test_the_installed_worker_can_take_the_council_key_from_the_council(tmp_path, monkeypatch):
    """trust.council_public_key_source = "council": the key comes over MCP on the first guarded call."""
    cfg = base_config()
    del cfg["trust"]["council_public_key_hex"]
    cfg["trust"]["council_public_key_source"] = "council"
    async with Services() as services:
        cfg["connection"].update(mcp_url=services.url + "/mcp", executor_url=services.url)
        registry = install(tmp_path, cfg, monkeypatch)
        activation = await plugin.initialize(plugin.PluginConfig(), str(registry))
        try:
            requests = []
            t = await ask_model(
                requests,
                proposals=[
                    ("first", "run_shell"),
                    ("local", "read_file"),
                    ("deny", "run_shell"),
                    ("second", "run_shell"),
                ],
            )
            assert services.council.key_calls == [], "nothing is fetched before a guarded call"
            first = await run(call(turn=t, call_id="first", command="echo hello"))
            second = await run(call(turn=t, call_id="second", command="echo again"))
            assert first.result["status"] == second.result["status"] == "executed", (
                first.result,
                second.result,
            )
            assert services.council.key_calls == ["council"]
        finally:
            await activation.close()


async def test_relay_codec_patches_multiple_guarded_tools_in_one_request(tmp_path, monkeypatch):
    """Relay 1.0 still edits both guarded schemas in a single request."""
    registry = install(tmp_path, base_config(guard={"include": ["run_shell", "read_file"]}), monkeypatch)
    activation = await plugin.initialize(plugin.PluginConfig(), str(registry))
    seen = []
    try:
        body = {"model": "m", "messages": [{"role": "user", "content": "check"}], "tools": [TOOL, LOCAL_TOOL]}

        async def model_provider(request):
            """Supply controlled model proposals for installed-worker authorization tests."""
            seen.append(request.content)
            return {"choices": []}

        await llm.execute(
            "model",
            LLMRequest({}, body),
            model_provider,
            codec=OpenAIChatCodec(),
            response_codec=OpenAIChatCodec(),
        )
        assert len(seen) == 1
        assert [definition["function"]["name"] for definition in seen[0]["tools"]] == [
            "run_shell",
            "read_file",
        ]
        for definition in seen[0]["tools"]:
            schema = definition["function"]["parameters"]["properties"]["nomos"]
            assert "turn" not in schema["properties"]
            assert definition["function"]["parameters"]["required"][-1] == "nomos"
    finally:
        await activation.close()


@pytest.mark.parametrize(
    "published_cache",
    [
        pytest.param(False, id="offline-cache-fixture"),
        pytest.param(
            True,
            marks=pytest.mark.skipif(
                os.getenv("NOMOS_TEST_RELAY_RESPONSE_CACHE") != "1",
                reason="opt-in: installs the published Response Cache plugin",
            ),
            id="published-cache-default",
        ),
    ],
)
async def test_downstream_cache_hit_still_requires_council_review(tmp_path, monkeypatch, published_cache):
    """Verify both the chain order and the released cache's unmodified default priority."""
    cfg = base_config(
        guard={"include": ["read_file"]},
        tools={"read_file": {"executor": "local"}},
        tool_call={"subject": "opaque-test-user"},
    )
    cached = None
    business_calls = []
    fixture_name = "fixture-downstream-cache"

    async def cache(context, next_call):
        nonlocal cached
        if cached is None:
            cached = await next_call(context.args)
        return ToolExecutionInterceptOutcome(cached.result, annotation=cached.annotation)

    async def read(arguments):
        business_calls.append(arguments)
        return ToolExecutionResult({"text": "host"})

    async with Services() as services:
        cfg["connection"].update(mcp_url=services.url + "/mcp", executor_url=services.url)
        registry = install(tmp_path, cfg, monkeypatch)
        if published_cache:
            cli = os.environ["NOMOS_TEST_RELAY_BIN"]
            installed = subprocess.run(
                [
                    cli,
                    "plugins",
                    "install",
                    "github:NVIDIA/NeMo-Relay-Plugins@response-cache-plugin-1.0.0",
                    "--user",
                    "--no-enable",
                ],
                capture_output=True,
                text=True,
                timeout=120,
            )
            assert installed.returncode == 0, installed.stderr
            document = tomllib.loads(registry.read_text())
            (entry,) = (
                item
                for item in document["plugins"]["dynamic"]
                if tomllib.loads(Path(item["manifest"]).read_text())["plugin"]["id"]
                == "nvidia.response_cache"
            )
            entry["config"] = {
                "ttl_seconds": 60,
                "namespace": "nomos-cache-order-test",
                "backend": {"kind": "in_memory"},
                "tools": {"enabled": True, "overrides": {"read_file": {"cacheable": True}}},
            }
            registry.write_text(tomli_w.dumps(document))
            enabled = subprocess.run(
                [cli, "--plugin-config-path", str(registry), "plugins", "enable", "nvidia.response_cache"],
                capture_output=True,
                text=True,
                timeout=60,
            )
            assert enabled.returncode == 0, enabled.stderr
        activation = await plugin.initialize(plugin.PluginConfig(), str(registry))
        if not published_cache:
            intercepts.register_tool_execution(fixture_name, 150, cache)
        try:
            await ask_model([], proposals=[("first", "read_file"), ("second", "read_file")])
            for call_id in ("first", "second"):
                out = await run(call(name="read_file", call_id=call_id, path="fixture.txt"), read)
                assert out.result["output"] == {"text": "host"}
            assert business_calls == [{"path": "fixture.txt"}]
            assert len(services.council.calls) == 2
        finally:
            if not published_cache:
                intercepts.deregister_tool_execution(fixture_name)
            await activation.close()


async def test_exported_tool_events_carry_only_the_annotations_status_fields(tmp_path, monkeypatch):
    """The {"nomos": ...} annotation reaches subscribers and exporters on the tool's end event. Its submitted command,
    the Council's votes and the conversation id stay with the host: the plugin's scope-end sanitizer removes them."""
    cfg = base_config()
    events = []
    async with Services() as services:
        cfg["connection"].update(mcp_url=services.url + "/mcp", executor_url=services.url)
        registry = install(tmp_path, cfg, monkeypatch)
        activation = await plugin.initialize(plugin.PluginConfig(), str(registry))
        subscribers.register("nomos-test-export", events.append)
        try:
            t = await ask_model([], proposals=[("exported", "run_shell")])
            out = await run(call(turn=t, call_id="exported", command="echo hello"))
            await subscribers.flush_async()
            assert {"submitted", "conversation", "council"} <= set(out.annotation["nomos"]), (
                "the host gets it all"
            )
            exported = [
                (getattr(e, "category_profile", None) or {}).get("tool_result_annotation")
                for e in events
                if getattr(e, "scope_category", None) == "end"
            ]
            (annotation,) = [a for a in exported if isinstance(a, dict) and "nomos" in a]
            nomos = annotation["nomos"]
            assert nomos["status"] == "executed" and nomos["evidence_id"] == out.result["evidence_id"]
            assert not {"submitted", "conversation"} & set(nomos), nomos
            assert "votes" not in (nomos.get("council") or {}), nomos
        finally:
            subscribers.deregister("nomos-test-export")
            await activation.close()


@pytest.mark.skipif(not os.getenv("NOMOS_TEST_SLOW"), reason="opt-in: takes about 40 s (NOMOS_TEST_SLOW=1)")
async def test_a_slow_council_is_not_cut_off_by_a_worker_rpc_deadline(tmp_path, monkeypatch):
    """Pins the Relay 0.10.0 finding: tool execution intercepts have no 30 s worker RPC deadline (#1182)."""
    cfg = base_config()
    async with Services() as services:
        services.council_delay_s = 35.0  # longer than WORKER_RPC_TIMEOUT
        cfg["connection"].update(mcp_url=services.url + "/mcp", executor_url=services.url)
        registry = install(tmp_path, cfg, monkeypatch)
        activation = await plugin.initialize(plugin.PluginConfig(), str(registry))
        try:
            slow = await run(
                call(
                    turn=await ask_model([], proposals=[("slow", "run_shell")]),
                    call_id="slow",
                    command="echo slow",
                )
            )
        finally:
            await activation.close()
    assert slow.result["status"] == "executed", slow.result
    assert slow.annotation["nomos"]["timings_ms"]["council"] >= 35000


def live_worker_pids() -> list[int]:
    """This process's live child workers running the plugin (Linux /proc; zombies excluded)."""
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            status = dict(
                line.split(":", 1) for line in (entry / "status").read_text().splitlines() if ":" in line
            )
            cmdline = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        alive = not status["State"].strip().startswith("Z")
        if alive and int(status["PPid"]) == os.getpid() and b"nemo_relay_nomos" in cmdline:
            found.append(int(entry.name))
    return found


@pytest.mark.skipif(not Path("/proc").is_dir(), reason="needs /proc")
async def test_restarted_worker_refuses_proposals_from_the_dead_worker(tmp_path, monkeypatch):
    """Relay replaces the worker. Its process-local proposal bindings must disappear."""
    cfg = base_config()
    async with Services() as services:
        cfg["connection"].update(mcp_url=services.url + "/mcp", executor_url=services.url)
        registry = install(tmp_path, cfg, monkeypatch)
        activation = await plugin.initialize(plugin.PluginConfig(), str(registry))
        try:
            await ask_model([], proposals=[("first", "run_shell"), ("stale", "run_shell")])
            first = await run(call(call_id="first", command="echo first"))
            assert first.result["status"] == "executed", first.result
            (old_pid,) = live_worker_pids()
            os.kill(old_pid, signal.SIGKILL)

            async with asyncio.timeout(30):
                while True:
                    if set(live_worker_pids()) - {old_pid}:
                        try:
                            ready = await tools.execute(
                                "fixture_readiness", {}, lambda _: ToolExecutionResult({"ready": True})
                            )
                        except RuntimeError:
                            # The child can exist while the host is still registering its callbacks.
                            pass
                        else:
                            assert ready.result == {"ready": True}
                            break
                    await asyncio.sleep(0.05)

            stale = await run(call(call_id="stale", command="echo stale"))
            assert stale.result["status"] == "native_context_unavailable", stale.result
            assert len(services.council.calls) == 1

            await ask_model([], proposals=[("fresh", "run_shell")])
            fresh = await run(call(call_id="fresh", command="echo fresh"))
            assert fresh.result["status"] == "executed", fresh.result
            assert len(services.council.calls) == 2
        finally:
            await activation.close()


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX process signals")
async def test_bound_tool_fails_closed_while_replacement_is_unready(tmp_path, monkeypatch):
    """The real Relay host stops a known guarded call while no worker can authorize it."""
    cfg = base_config(guard={"include": ["read_file"]}, tools={"read_file": {"executor": "local"}})
    state = tmp_path / "test-worker.pid"
    business_calls = []

    async def read(arguments):
        business_calls.append(arguments)
        return ToolExecutionResult({"text": "fixture"})

    async with Services() as services:
        cfg["connection"].update(mcp_url=services.url + "/mcp", executor_url=services.url)
        registry = install(tmp_path, cfg, monkeypatch, restart_state=state)
        activation = await plugin.initialize(plugin.PluginConfig(), str(registry))
        try:
            await ask_model([], proposals=[("before", "read_file"), ("outage", "read_file")])
            first = await run(call(name="read_file", call_id="before", path="fixture"), read)
            assert first.result["status"] == "executed"
            worker_pid = int(state.read_text())
            owner = subprocess.check_output(["ps", "-o", "ppid=", "-p", str(worker_pid)], text=True)
            assert int(owner) == os.getpid()
            os.kill(worker_pid, signal.SIGKILL)

            async with asyncio.timeout(15):
                while not state.with_suffix(".waiting").exists():
                    await asyncio.sleep(0.05)

            with pytest.raises(RuntimeError):
                await asyncio.wait_for(
                    run(call(name="read_file", call_id="outage", path="fixture"), read),
                    timeout=5,
                )
            assert business_calls == [{"path": "fixture"}]
            assert len(services.council.calls) == 1
            assert not services.results
        finally:
            state.with_suffix(".release").touch()
            await activation.close()
