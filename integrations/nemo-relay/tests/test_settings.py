# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shared configuration boundaries for the opt-in native worker."""

import json
import tomllib
from importlib.resources import files
from pathlib import Path

import pytest
from support import base_config

from nemo_relay_nomos.settings import Settings, SettingsError, diagnostics

PROFILE = "native-claude-2.1.318-cooperative-v1"


def native_config(tmp_path):
    credential = tmp_path / "relay-capability"
    credential.write_text("private-relay-capability\n")
    credential.chmod(0o600)
    manifest = tmp_path / "activation.json"
    manifest.write_text(json.dumps({"v": 1}))
    manifest.chmod(0o600)
    cfg = base_config(
        connection={**base_config()["connection"], "auth_token": ""},
        native={
            "enabled": True,
            "profile": PROFILE,
            "acknowledge_cooperative_limits": True,
            "broker_socket": "/role/runtime/broker.sock",
            "broker_auth": {"file": str(credential)},
            "activation_manifest": {"file": str(manifest)},
            "supported_tools": ["mcp__nomos_toy__append"],
            "limits": {"rpc_seconds": 5.0, "response_bytes": 1024},
        },
    )
    cfg.pop("signing_key", None)
    return cfg


def test_default_mcp_url_points_to_the_compose_gateway():
    from nemo_relay_nomos.settings import Connection

    assert Connection(agent_id="agent", council_id="council-prod").mcp_url == "http://127.0.0.1:9900/mcp"


def test_native_absent_or_disabled_preserves_direct_settings():
    settings = Settings.from_config(base_config())
    assert settings.native.enabled is False
    assert Settings.from_config(base_config(native={"enabled": False})).native.enabled is False


def test_direct_correlation_and_framework_configuration_can_be_combined():
    settings = Settings.from_config(
        base_config(
            stream_format="openai_chat",
            correlation={"allow_single_agent_root": True},
            council_context={"include_user_request": False},
            tool_result_format="langchain",
        )
    )
    assert settings.stream_format == "openai_chat"
    assert settings.allow_single_agent_root is True
    assert settings.include_user_request is False
    assert settings.tool_result_format == "langchain"


def test_shipped_native_config_matches_schema_and_preserves_direct_mode():
    package = files("nemo_relay_nomos")
    template = package.joinpath("native-config.example.toml").read_text(encoding="utf-8")
    entry = tomllib.loads("[[plugins.dynamic]]\n" + template)["plugins"]["dynamic"][0]
    native = entry["config"]["native"]
    schema = json.loads(package.joinpath("config.schema.json").read_text(encoding="utf-8"))
    assert native == schema["properties"]["native"]["default"]
    assert native == {"enabled": False, "acknowledge_cooperative_limits": False}
    assert (
        Settings.from_config(base_config(native=native)).native == Settings.from_config(base_config()).native
    )


def test_starter_direct_policy_works_with_or_without_a_selector():
    package = files("nemo_relay_nomos")
    text = package.joinpath("harnesses.example.toml").read_text(encoding="utf-8")
    config = tomllib.loads("[[plugins.dynamic]]\n" + text)["plugins"]["dynamic"][0]["config"]
    sections = config.pop("harnesses")
    schema = json.loads(package.joinpath("config.schema.json").read_text(encoding="utf-8"))
    assert sections == schema["properties"]["harnesses"]["default"]
    assert set(sections) == {"active", "codex", "claude"}
    cfg = base_config(**config)
    cfg["trust"].pop("executors")
    for selector in ({}, {"harnesses": {"active": "direct"}}, {"harnesses": sections}):
        settings = Settings.from_config({**cfg, **selector}, environ={})
        assert not settings.native.enabled and settings.tool_result_format == "auto"
        assert all(settings.guard.matches(tool) for tool in ("terminal", "run_shell", "app_tool"))
        assert not settings.guard.matches("nomos_evidence")
        assert not settings.tools and settings.default_executor == "local" and not settings.trust.executors

    cfg["guard"]["exclude"] = ["read_*"]
    assert Settings.from_config(cfg).guard.matches("terminal")
    assert not Settings.from_config(cfg).guard.matches("read_file")
    cfg["guard"]["include"] = ["read_*", "lookup"]
    assert not Settings.from_config(cfg).guard.matches("terminal")

    cfg["tools"] = {"lookup": {"executor": "nomos_http", "command_argument": "query"}}
    assert any(item.field == "trust.executors" for item in diagnostics(cfg))
    cfg["trust"]["executors"] = base_config()["trust"]["executors"]
    assert Settings.from_config(cfg).tools["lookup"].executor == "nomos_http"


def test_implicit_harness_selection_requires_one_unambiguous_section():
    assert diagnostics(base_config(harnesses={"claude": {}, "codex": {}}))[0].field == "harnesses.active"
    assert diagnostics(base_config(harnesses={"codex": {}}))[0].field == "harnesses.codex.mode"
    direct = Settings.from_config(base_config(harnesses={}))
    assert direct.guard.matches("run_shell") and not direct.guard.matches("terminal")
    assert direct.tools["run_shell"].executor == "nomos_http"


@pytest.mark.parametrize(
    ("name", "profile"), [("codex", "native-codex-0.166-cooperative-v1"), ("claude", PROFILE)]
)
def test_selected_native_harness_uses_pinned_profile_and_protected_paths(tmp_path, name, profile):
    cfg = native_config(tmp_path)
    original = cfg.pop("native")
    cfg["harnesses"] = {
        "active": name,
        name: {key: original[key] for key in ("broker_auth", "activation_manifest", "supported_tools")}
        | {"mode": "cooperative"},
    }
    settings = Settings.from_config(cfg)
    assert settings.native.profile == profile
    assert settings.native.enabled and settings.native.acknowledge_cooperative_limits
    assert settings.native.broker_socket == f"/run/nomos/{name}/broker.sock"
    assert settings.native.broker_auth_file == original["broker_auth"]["file"]
    assert settings.native.activation_manifest_file == original["activation_manifest"]["file"]
    assert settings.guard.matches(settings.native.supported_tools[0])
    assert not settings.tools


@pytest.mark.parametrize("name", ["codex", "claude"])
def test_native_selector_alone_cannot_fall_back_to_direct(name):
    cfg = base_config(harnesses={"active": name})
    assert diagnostics(cfg)[0].field == f"harnesses.{name}.mode"
    cfg["harnesses"][name] = {"mode": "cooperative"}
    assert diagnostics(cfg)[0].field == f"harnesses.{name}.supported_tools"
    cfg["harnesses"][name]["supported_tools"] = ["example"]
    cfg["harnesses"][name]["broker_auth"] = {"value": "hidden"}
    assert diagnostics(cfg)[0].field == f"harnesses.{name}.broker_auth"
    assert "hidden" not in str(diagnostics(cfg))


def test_named_selection_overrides_and_conflicting_legacy_settings():
    cfg = base_config(harnesses={"active": {"env": "HARNESS"}}, tool_result_format="json")
    assert Settings.from_config(cfg, environ={"HARNESS": "direct"}).tool_result_format == "json"
    assert diagnostics(cfg, environ={"HARNESS": "unknown"})[0].field == "harnesses.active"
    assert diagnostics(cfg, environ={"HARNESS": "codex"})[0].field == "tool_result_format"
    cfg["native"] = {"enabled": True}
    assert diagnostics(cfg, environ={"HARNESS": "direct"})[0].field == "native"


def test_native_enabled_resolves_protected_files_without_secret_repr(tmp_path):
    settings = Settings.from_config(native_config(tmp_path))
    assert settings.native.enabled is True
    assert settings.native.profile == PROFILE
    assert settings.native.broker_auth == "private-relay-capability"
    assert settings.native.supported_tools == ("mcp__nomos_toy__append",)
    assert settings.native.limits == {"rpc_seconds": 5.0, "response_bytes": 1024}
    assert "private-relay-capability" not in repr(settings)


@pytest.mark.parametrize(
    "field", ["profile", "broker_socket", "broker_auth", "activation_manifest", "supported_tools"]
)
def test_enabled_native_requires_each_activation_field(tmp_path, field):
    cfg = native_config(tmp_path)
    del cfg["native"][field]
    assert any(d.field.startswith("native") for d in diagnostics(cfg)), field


@pytest.mark.parametrize(
    "profile", ["native-codex-0.166-enforced-v1", "native-claude-2.1.318-enforced-v1", "unknown", ""]
)
def test_native_unsupported_or_enforced_profiles_refuse_configuration(tmp_path, profile):
    cfg = native_config(tmp_path)
    cfg["native"]["profile"] = profile
    with pytest.raises(SettingsError):
        Settings.from_config(cfg)


def test_cooperative_profile_requires_explicit_limits_acknowledgment(tmp_path):
    cfg = native_config(tmp_path)
    cfg["native"]["acknowledge_cooperative_limits"] = False
    assert any(d.field == "native.acknowledge_cooperative_limits" for d in diagnostics(cfg))


@pytest.mark.parametrize("field", ["broker_auth", "activation_manifest"])
@pytest.mark.parametrize("reference", ["inline-secret", {"value": "inline-secret"}, {"env": "CAPABILITY"}])
def test_native_capability_and_manifest_require_protected_file_references(tmp_path, field, reference):
    cfg = native_config(tmp_path)
    cfg["native"][field] = reference
    found = diagnostics(cfg, environ={"CAPABILITY": "inline-secret"})
    assert any(d.field == "native." + field for d in found)
    assert "inline-secret" not in str(found)


@pytest.mark.parametrize("field", ["broker_auth", "activation_manifest"])
def test_native_references_retain_existing_file_permission_checks(tmp_path, field):
    cfg = native_config(tmp_path)
    Path(cfg["native"][field]["file"]).chmod(0o644)
    assert any(d.field == "native." + field for d in diagnostics(cfg))


@pytest.mark.parametrize("tools", [[], ["tool", "tool"], [""], [1]])
def test_native_inventory_must_be_nonempty_unique_exact_strings(tmp_path, tools):
    cfg = native_config(tmp_path)
    cfg["native"]["supported_tools"] = tools
    assert diagnostics(cfg)


@pytest.mark.parametrize("socket", ["relative.sock", "/" + "x" * 100])
def test_native_broker_socket_requires_absolute_portable_length(tmp_path, socket):
    cfg = native_config(tmp_path)
    cfg["native"]["broker_socket"] = socket
    assert any(d.field == "native.broker_socket" for d in diagnostics(cfg))


@pytest.mark.parametrize(
    "limits", [{"rpc_bytes": 1048577}, {"rpc_seconds": 0}, {"calls_per_response": True}, {"unknown": 1}]
)
def test_native_limits_can_only_lower_declared_hard_caps(tmp_path, limits):
    cfg = native_config(tmp_path)
    cfg["native"]["limits"] = limits
    assert diagnostics(cfg)


@pytest.mark.parametrize("secret", ["auth_token", "signing_key"])
def test_native_worker_refuses_broker_only_credentials(tmp_path, secret):
    cfg = native_config(tmp_path)
    if secret == "signing_key":
        cfg[secret] = "ab" * 32
    else:
        cfg["connection"][secret] = "broker-only-secret"
    found = diagnostics(cfg)
    assert any(d.field == (secret if secret == "signing_key" else "connection." + secret) for d in found)
    assert "broker-only-secret" not in str(found)


def test_native_unknown_configuration_keys_refuse(tmp_path):
    cfg = native_config(tmp_path)
    cfg["native"]["fallback_to_direct"] = True
    assert diagnostics(cfg)


def test_native_limits_reject_nonfinite_values(tmp_path):
    cfg = native_config(tmp_path)
    cfg["native"]["limits"] = {"rpc_seconds": float("nan")}
    assert any(d.field == "native.limits.rpc_seconds" for d in diagnostics(cfg))


def test_native_broker_socket_can_use_existing_value_reference(tmp_path):
    cfg = native_config(tmp_path)
    cfg["native"]["broker_socket"] = {"env": "NATIVE_BROKER_SOCKET"}
    settings = Settings.from_config(cfg, environ={"NATIVE_BROKER_SOCKET": "/role/r/b.sock"})
    assert settings.native.broker_socket == "/role/r/b.sock"


def test_native_limit_snapshot_detaches_operator_input(tmp_path):
    cfg = native_config(tmp_path)
    settings = Settings.from_config(cfg)
    cfg["native"]["limits"]["rpc_seconds"] = 999
    assert settings.native.limits["rpc_seconds"] == 5.0


def test_native_retains_protected_reference_provenance_for_worker_consistency(tmp_path):
    cfg = native_config(tmp_path)
    settings = Settings.from_config(cfg)
    assert settings.native.broker_auth_file == cfg["native"]["broker_auth"]["file"]
    assert settings.native.activation_manifest_file == cfg["native"]["activation_manifest"]["file"]


@pytest.mark.parametrize("mutation", [None, "profile", "overlap", "duplicate", "utf8", "capacity"])
def test_exact_native_exclusion_settings(tmp_path, mutation):
    cfg = native_config(tmp_path)
    cfg["native"]["profile"] = "native-codex-0.166-cooperative-v1"
    rows = [{"api": "openai_responses", "name": "apply_patch", "definition_sha256": "ab" * 32}]
    cfg["native"]["excluded_offers"] = rows
    if mutation == "profile":
        cfg["native"]["profile"] = PROFILE
    if mutation == "overlap":
        rows[0]["name"] = cfg["native"]["supported_tools"][0]
    if mutation == "duplicate":
        rows *= 2
    if mutation == "utf8":
        rows[0]["name"] = "µ" * 200
    if mutation == "capacity":
        cfg["native"]["excluded_offers"] = [dict(rows[0], name=f"x{i}") for i in range(17)]
    if mutation is None:
        parsed = Settings.from_config(cfg)
        rows.clear()
        assert parsed.native.excluded_offers[0].name == "apply_patch"
    else:
        with pytest.raises(SettingsError):
            Settings.from_config(cfg)


def test_legacy_native_limits_use_selected_profile(tmp_path):
    cfg = native_config(tmp_path)
    cfg["native"]["limits"] = {"response_seconds": 90, "council_seconds": 60}
    assert Settings.from_config(cfg).native.limits == cfg["native"]["limits"]

    cfg["native"]["profile"] = "native-codex-0.166-cooperative-v1"
    assert {d.field for d in diagnostics(cfg)} == {
        "native.limits.response_seconds",
        "native.limits.council_seconds",
    }


@pytest.mark.parametrize("field,value", [("proxy_token", "fixture-token"), ("auth_token_in_header", True)])
def test_connection_rejects_previous_mcp_auth_options(field, value):
    config = base_config()
    config["connection"][field] = value
    with pytest.raises(SettingsError, match=field):
        Settings.from_config(config)


@pytest.mark.parametrize("token", [None, "", " "])
def test_direct_worker_requires_account_token(token):
    config = base_config()
    if token is None:
        del config["connection"]["auth_token"]
    else:
        config["connection"]["auth_token"] = token
    with pytest.raises(SettingsError, match=r"connection\.auth_token.*required in direct mode"):
        Settings.from_config(config)


def test_host_approval_and_runtime_settings_can_be_loaded_together():
    settings = Settings.from_config(
        base_config(
            connection={**base_config()["connection"], "mcp_url": "https://council.example/mcp"},
            guard={"include": ["read_file"]},
            tools={"read_file": {"executor": "local"}},
            host_approval={"source": "example.application", "tools": ["read_file"]},
            runtime_context={"source": "example.application", "tools": ["read_file"]},
        )
    )
    assert settings.host_approval.source == settings.runtime_context.source == "example.application"
    assert settings.host_approval.tools == settings.runtime_context.tools == ("read_file",)
    assert not settings.native.enabled


@pytest.mark.parametrize("setting", ["host_approval", "runtime_context"])
def test_native_worker_rejects_direct_application_context_settings(tmp_path, setting):
    cfg = native_config(tmp_path)
    cfg[setting] = {"source": "example.application", "tools": ["read_file"]}
    with pytest.raises(SettingsError, match=rf"{setting}.*supported only in direct worker mode"):
        Settings.from_config(cfg)


@pytest.mark.parametrize(
    "source",
    ["9app", "private.application\n", "a" * 129, {"env": "HOST_APPROVAL_SOURCE"}],
)
def test_invalid_configured_host_approval_source_is_rejected_at_startup(source):
    cfg = base_config(
        connection={**base_config()["connection"], "mcp_url": "https://council.example/mcp"},
        guard={"include": ["read_file"]},
        tools={"read_file": {"executor": "local"}},
        host_approval={"source": source, "tools": ["read_file"]},
    )
    environ = {"HOST_APPROVAL_SOURCE": "9private.application"}
    problems = diagnostics(cfg, environ=environ)
    assert [problem.field for problem in problems] == ["host_approval.source"]
    submitted_source = environ["HOST_APPROVAL_SOURCE"] if isinstance(source, dict) else source
    assert submitted_source not in problems[0].message
    with pytest.raises(SettingsError, match=r"host_approval\.source"):
        Settings.from_config(cfg, environ=environ)


@pytest.mark.parametrize("source", ["example.application\n", {"env": "RUNTIME_SOURCE"}])
def test_runtime_source_requires_a_complete_identifier(source):
    cfg = base_config(
        guard={"include": ["read_file"]},
        tools={"read_file": {"executor": "local"}},
        runtime_context={"source": source, "tools": ["read_file"]},
    )
    with pytest.raises(SettingsError, match=r"runtime_context\.source"):
        Settings.from_config(cfg, environ={"RUNTIME_SOURCE": "example.application\n"})
