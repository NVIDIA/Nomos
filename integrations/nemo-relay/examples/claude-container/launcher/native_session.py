# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Construct a single native activation from operator evidence and the registered broker key."""

import dataclasses
import hashlib
import importlib.metadata
import json
import os
import secrets
import shutil
import sqlite3
import subprocess
import sys
import time
import tomllib
import uuid
from pathlib import Path

import tomli_w

from nemo_relay_nomos import native_contracts as c
from nemo_relay_nomos.native_claude import claude_capabilities, claude_configuration
from nemo_relay_nomos.native_claude_bootstrap import claude_hook_settings
from nemo_relay_nomos.native_codec import prepare_tools
from nemo_relay_nomos.native_core import NativeCore
from nemo_relay_nomos.repository import EvidenceStore
from nemo_relay_nomos.wire import canonical

CASE, CTRL, AUDIT = map(Path, ["/case", "/ctrl", "/audit"])
CLAUDE, RELAY = "/opt/claude/claude", "/opt/venv/bin/nemo-relay"
PROFILE = "native-claude-2.1.318-cooperative-v1"
MODEL_URL = "http://127.0.0.1:28411"
COUNCIL_SECONDS = c.NativeLimits.for_profile(PROFILE).council_seconds
HOOK_SECONDS = int(c.NativeLimits.for_profile(PROFILE).rpc_timeout("call.authorize") + 12)
READINESS_SECONDS = 58
HOOK = (
    sys.executable,
    "-m",
    "nemo_relay_nomos.native_claude",
    "--manifest",
    str(CASE / "native-manifest.json"),
)
REG = c.RegistrationManifest(
    ("native-intent-h1", "native-intent-h2", "native-intent-stream-h2"),
    ("llm.request", "llm.execute", "llm.stream.execute"),
    "0.11.2",
    True,
)


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def file_digest(path):
    with open(path, "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def write(path, content):
    raw = content if isinstance(content, bytes) else canonical(content)
    temporary = path.with_name("." + uuid.uuid4().hex)
    with temporary.open("xb") as out:
        out.write(raw)
    temporary.chmod(0o600)
    os.replace(temporary, path)


def ref(path):
    return {"file": str(path)}


def durable_store(owner, path):
    """Move the empty shared schema into an exclusively owned file before the broker can issue receipts."""
    path.touch(mode=0o600, exist_ok=False)
    store = EvidenceStore(owner, c.StoreLimits(certified_local_results=True))
    try:
        db = sqlite3.connect(path)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA synchronous=FULL")
            store.db.backup(db)
            store.close()
            store.db = db
        except BaseException:
            db.close()
            raise
    except BaseException:
        store.close()
        raise
    return store


class Session:
    def __init__(self, options, council, signer, identity, trace, acceptance, offer, store, *, prompts=None):
        self.options = options
        self.identity = identity
        self.route = "route-" + uuid.uuid4().hex
        self.creds = {role: secrets.token_hex(32).encode() for role in ("supervisor", "relay", "native")}
        self.socket = CASE / "broker.sock"
        self.limits = c.NativeLimits.for_profile(PROFILE)
        runtime = c.RuntimeManifest(
            CLAUDE,
            subprocess.check_output([CLAUDE, "--version"], text=True).split()[0],
            file_digest(CLAUDE),
            "linux",
        )
        if (
            runtime.version != "2.1.318"
            or runtime.executable_sha256 != Path("/kit/claude.sha256").read_text().split()[0]
        ):
            raise ValueError("Claude artifact mismatch")
        names = tuple(t["name"] for t in offer)
        self.names = names
        requested = options.get("guarded_tool_names")
        self.scope = tuple(requested) if requested is not None else None
        guarded = tuple(name for name in names if self.scope is None or name in self.scope)
        native_only = tuple(name for name in names if name not in guarded)
        self.policy = c.RelayPolicy(
            guarded,
            native_only,
            names,
            True,
            ("anthropic_messages",),
            observed_tool_inventory=True,
            guarded_tool_names=self.scope,
        )
        definitions, _ = prepare_tools("anthropic_messages", {"tools": offer}, self.policy, self.limits)
        policy_hash = digest(
            {"council": identity["council"], "subject": identity["agent"], "acceptance": acceptance}
        )
        bindings = tuple(
            c.NativeToolBinding(
                t.tool_name,
                t.tool_name,
                digest(t.definition),
                "identity",
                c.ExecutionContext(
                    options["workdir"],
                    (),
                    digest(trace),
                    False,
                    "none",
                    False,
                    digest(t.definition),
                    policy_hash,
                ),
            )
            for t in definitions
        )
        self.tools = json.loads(canonical([dataclasses.asdict(t) for t in bindings]))
        self.reg_hash = digest(dataclasses.asdict(REG))
        settings_json = claude_hook_settings(
            HOOK, HOOK_SECONDS, self.scope, prompt_capture=prompts is not None
        )
        content = {
            "profile": PROFILE,
            "acknowledge_cooperative_limits": True,
            "runtime_sha256": runtime.executable_sha256,
            "hook_timeout_seconds": HOOK_SECONDS,
            "synchronous": True,
            "on_failure": "block",
            "tool_bindings": self.tools,
            "unsupported_reachable": [],
            "relay_gateway_url": MODEL_URL,
            "relay_registration_digest": self.reg_hash,
            "observed_tool_inventory": True,
            "native_settings": settings_json,
            **({"guarded_tool_names": list(self.scope)} if self.scope is not None else {}),
        }
        if prompts is not None:
            content["prompt_capture"] = True
        self.config_hash = digest(content)
        self.trace_hash = digest(trace)
        config = c.EffectiveConfig(content, self.config_hash, names, ())
        isolation = c.IsolationEvidence(
            runtime.executable_sha256, self.config_hash, "/case", "/case/run", self.trace_hash, True
        )
        agent, council_id = identity["agent"], identity["council"]
        policy_version = "local-review-" + acceptance[:16]
        self.trust = {
            "policy_version": policy_version,
            "valid_until": options["expires_at"],
            "council_public_key_hex": identity["council_key"],
            "executors": {signer.executor_id: [signer.public_key_hex]},
        }
        observer = c.ObserverTrust(
            executor_id=signer.executor_id,
            public_key_hex=signer.public_key_hex,
            agent_id=agent,
            council_id=council_id,
            status="registered_enabled",
            valid_until=options["expires_at"],
            policy_version=policy_version,
            acceptance_evidence_sha256=identity["registration_hash"],
        )
        limits = store.limits
        native = c.NativeSettings(
            agent,
            council_id,
            agent,
            self.trust,
            observer,
            limits,
            PROFILE,
            True,
            names,
            bindings,
            self.limits,
            policy_hash,
            "local-cooperative",
            observed_tool_inventory=True,
            guarded_tool_names=self.scope,
        )
        self.store = store
        self.core = NativeCore(
            native, self.store, council, signer, time.time, lambda: str(uuid.uuid4()), (), prompts=prompts
        )
        spec = c.ActivationSpec(PROFILE, agent, agent, council_id, self.route, self.config_hash, True)
        self.activation = self.core.open_activation(spec, claude_capabilities(runtime, config, isolation))
        self.closed = False
        try:
            self._bind(options, bindings, runtime, config, isolation)
        except BaseException:
            self.close()
            raise

    def close(self):
        if not self.closed:
            self.core.close_activation(self.activation.activation_id, "supervisor_shutdown")
            self.closed = True

    def _bind(self, options, bindings, runtime, config, isolation):
        self.binding = self.core.bind_session(
            self.activation.activation_id, options["session_id"], "root", self.route
        )
        hook_binding = c.HookBinding(
            bindings,
            self.binding,
            runtime,
            PROFILE,
            self.config_hash,
            self.names,
            self.limits,
            observed_tool_inventory=True,
            guarded_tool_names=self.scope,
        )
        args = options["cli_args"]
        launch = c.LaunchSpec(
            runtime,
            config,
            isolation,
            self.activation,
            hook_binding,
            "/case",
            "/case/run",
            MODEL_URL,
            HOOK,
            tuple(args),
        )
        prepared = claude_configuration(launch)
        for name, data in prepared.files.items():
            # settings.json also has a read-only single-file mount in the isolated client.
            if name.endswith("/settings.json"):
                if json.loads(Path(name).read_text()) != json.loads(data):
                    raise ValueError("started native hooks differ from bound native hooks")
            else:
                write(Path(name), data.encode())
        write(
            AUDIT / "session.json",
            {
                "activation": dataclasses.asdict(self.activation),
                "session": dataclasses.asdict(self.binding),
                "model": options["model"],
                "route": self.route,
            },
        )

    def install(self, canaries, acceptance):
        for role, root, name in (("native", CASE, "broker-native-client"), ("relay", CTRL, "relay-client")):
            path = root / (role + "-role")
            write(path, self.creds[role])
            write(
                root / (name + ".json"),
                {"schema_version": 1, "socket_path": str(self.socket), "role": role, "credential": ref(path)},
            )
        worker = {
            "connection": {"agent_id": self.identity["agent"], "council_id": self.identity["council"]},
            "trust": self.trust,
            "tool_call": {"subject": self.identity["agent"]},
            "harnesses": {
                "active": "claude",
                "claude": {
                    "mode": "cooperative",
                    "supported_tools": list(self.names),
                    "broker_socket": str(self.socket),
                    "broker_auth": ref(CTRL / "relay-role"),
                    "activation_manifest": ref(CTRL / "activation.json"),
                },
            },
        }
        if self.scope is not None:
            worker["guard"] = {"include": list(self.scope), "exclude": []}
        write(CTRL / "worker.json", worker)
        sdk = importlib.metadata.distribution("nemo-relay-plugin")
        evidence = {
            "schema_version": 1,
            "kind": "native-binding-evidence",
            "mode": "h1-token-v1",
            "sdk_version": sdk.version,
            "sdk_artifact_sha256": file_digest(sdk.locate_file("nemo_relay_plugin/__init__.py")),
            "gateway_artifact_sha256": file_digest(RELAY),
            "configuration_sha256": file_digest(CTRL / "worker.json"),
            **{key + "_canary_sha256": digest(val) for key, val in canaries.items()},
            "security_acceptance_sha256": acceptance,
        }
        write(CTRL / "binding-evidence.json", evidence)
        policy = dataclasses.asdict(self.policy)
        policy.pop("observed_tool_inventory")
        policy.pop("guarded_tool_names")
        write(
            CTRL / "activation.json",
            {
                "schema_version": 1,
                "kind": "native-relay-activation",
                "activation": dataclasses.asdict(self.activation),
                "session": dataclasses.asdict(self.binding),
                "route_id": self.route,
                "config_sha256": self.config_hash,
                "tool_bindings": self.tools,
                "relay_policy": policy,
                **(
                    {"claude_strict_recovery": True, "claude_strict_recovery_model": self.options["model"]}
                    if self.options["claude_strict_recovery"]
                    else {}
                ),
                "observed_tool_inventory": True,
                **({"guarded_tool_names": list(self.scope)} if self.scope is not None else {}),
                "broker_client_file": ref(CTRL / "relay-client.json"),
                "registration_file": ref(CTRL / "registration.json"),
                "readiness_file": ref(CASE / "native-readiness.json"),
                "binding_mode": "h1-token-v1",
                "binding_evidence_file": ref(CTRL / "binding-evidence.json"),
            },
        )
        registry = CTRL / "plugins.toml"
        registry.write_text(
            '[plugins.policy.defaults]\nattestation = "integrity_only"\nstartup = "required"\n'
        )
        bundle = CTRL / "bundle"
        shutil.copytree("/kit/plugin", bundle)
        prefix = [RELAY, "--config", str(CTRL / "relay.toml"), "--plugin-config-path", str(registry)]
        transcript = (AUDIT / "install.log").open("wb")
        try:

            def run(args):
                subprocess.run(
                    [*prefix, *args],
                    cwd=CTRL,
                    stdout=transcript,
                    stderr=subprocess.STDOUT,
                    timeout=180,
                    check=True,
                )

            run(["plugins", "add", str(bundle / "relay-plugin.toml")])
            record = tomllib.loads(registry.read_text())
            (entry,) = record["plugins"]["dynamic"]
            entry["config"] = worker
            registry.write_text(tomli_w.dumps(record))
            run(["plugins", "enable", "nomos.council"])
        finally:
            transcript.close()
        return prefix

    def ready(self, canary_hash):
        registration = json.loads((CTRL / "registration.json").read_text())
        if (
            registration.get("route_id") != self.route
            or registration.get("activation_id") != self.activation.activation_id
            or registration.get("epoch") != self.activation.epoch
            or digest(registration["registration"]) != self.reg_hash
        ):
            raise ValueError("registration binding mismatch")
        now = time.time()
        if now >= self.options["expires_at"]:
            raise ValueError("security acceptance expired")
        write(
            CASE / "native-readiness.json",
            {
                "schema_version": 1,
                "kind": "native-readiness",
                "activation_id": self.activation.activation_id,
                "epoch": self.activation.epoch,
                "route_id": self.route,
                "config_sha256": self.config_hash,
                "registration_sha256": self.reg_hash,
                "binding_evidence_sha256": file_digest(CTRL / "binding-evidence.json"),
                "gateway_canary_sha256": canary_hash,
                "isolation_trace_sha256": self.trace_hash,
                "checked_at": now,
                "expires_at": min(now + READINESS_SECONDS, self.options["expires_at"]),
                "ready": True,
            },
        )
