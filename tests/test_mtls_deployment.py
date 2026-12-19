# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import threading
import urllib.error
from hashlib import sha256
from html import unescape
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def _tool(name: str) -> str:
    path = shutil.which(name)
    if path is None:
        pytest.skip(f"{name} is not installed")
    return path


def _helm_template_args() -> list[str]:
    return [
        _tool("helm"),
        "template",
        "nomos",
        "deploy/kubernetes/nomos",
        "-f",
        str(ROOT / "tests/fixtures/helm-render-values.yaml"),
    ]


@pytest.fixture(autouse=True)
def compose_telemetry_reader(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MONITOR_REDIS_PASSWORD", "fixture-reader-password")
    monkeypatch.setenv("MONITOR_DASHBOARD_PASSWORD", "fixture-dashboard-value")


def test_compose_mtls_overlay_renders_protected_edges(monkeypatch) -> None:
    monkeypatch.setenv("COUNCIL_GATEWAY_TLS_BIND_ADDR", "192.0.2.10")
    monkeypatch.setenv("NOMOS_SIGNUP_COUNCIL_ENDPOINT", "https://nomos.example.com:9900/mcp")
    result = subprocess.run(
        [
            _tool("docker"),
            "compose",
            "-f",
            "deploy/docker-compose.yml",
            "-f",
            "deploy/docker-compose.mtls.yml",
            "--profile",
            "executor-default",
            "--profile",
            "executor-openshell",
            "--profile",
            "executor-dev",
            "config",
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    compose = yaml.safe_load(result.stdout)
    services = compose["services"]
    assert "council-mtls" in services
    assert services["council-mtls"]["network_mode"] == "service:council"
    image = services["council-mtls"]["image"]
    assert image.startswith("nginxinc/nginx-unprivileged:1.27-alpine@sha256:")
    assert re.fullmatch(r"[0-9a-f]{64}", image.rsplit("@sha256:", 1)[1])
    nginx_config = (ROOT / "deploy/nginx/council-mtls.conf").read_text()
    assert "proxy_pass http://127.0.0.1:9901;" in nginx_config
    assert "proxy_pass http://council:9901;" not in nginx_config
    assert "proxy_set_header Host 127.0.0.1:9901;" in nginx_config
    assert "ssl_verify_client on;" in nginx_config
    assert "client_max_body_size 0;" in nginx_config
    assert "optional_no_ca" not in nginx_config
    assert services["council"]["entrypoint"][-1] == "127.0.0.1"
    env = services["council"]["environment"]
    for suffix in ("ENABLED", "CA_FILE", "CERT_FILE", "KEY_FILE"):
        assert env[f"COUNCIL_GUARDRAILS_TLS_{suffix}"] == env[f"COUNCIL_OPA_TLS_{suffix}"]
    assert services["monitor"]["environment"]["MONITOR_UPSTREAM"].startswith("https://")
    assert services["monitor"]["environment"]["MONITOR_LISTENER_TLS_ENABLED"] == "true"
    assert services["agent-signup"]["environment"]["NOMOS_SIGNUP_COUNCIL_ENDPOINT"] == (
        "https://nomos.example.com:9900/mcp"
    )
    (gateway_port,) = services["council-gateway"]["ports"]
    assert gateway_port["host_ip"] == "192.0.2.10"
    assert services["council-gateway"]["environment"]["MCP_LISTEN_OPTIONS"] == "ssl"
    assert services["council-gateway"]["environment"]["MCP_UPSTREAM"] == "https://council:9443"
    assert (
        services["demo"]["environment"]["NOMOS_COUNCIL_URL"] == "https://council-gateway:8080/mcp"
    )
    for name in ("executor-default", "executor-openshell"):
        environment = services[name]["environment"]
        assert environment["EXECUTOR_COUNCIL_URL"] == "https://council:9443"
        assert environment["EXECUTOR_COUNCIL_TLS_ENABLED"] == "true"
        assert environment["EXECUTOR_COUNCIL_TLS_CA_FILE"]
        assert environment["EXECUTOR_COUNCIL_TLS_CERT_FILE"]
        assert environment["EXECUTOR_COUNCIL_TLS_KEY_FILE"]
        assert services[name]["healthcheck"]["test"][-1].startswith("https://")
    assert services["redis"]["command"][-2] == "--requirepass"
    assert services["redis"]["command"][-1]
    assert "--tls-auth-clients" in services["redis"]["command"]
    assert services["opa"]["command"].count("--authentication=tls") == 1
    dev = services["executor-dev"]
    assert dev["environment"]["EXECUTOR_REDIS_URL"].startswith("rediss://")
    assert dev["environment"]["EXECUTOR_REDIS_TLS_ENABLED"] == "true"
    assert dev["environment"]["EXECUTOR_LISTENER_TLS_ENABLED"] == "true"
    assert any(mount["target"] == "/run/nomos/tls/tls.crt" for mount in dev["volumes"])
    assert dev["healthcheck"]["test"][-1].startswith("https://")


def test_compose_mtls_preserves_configured_demo_executor() -> None:
    result = subprocess.run(
        [
            _tool("docker"),
            "compose",
            "-f",
            "deploy/docker-compose.yml",
            "-f",
            "deploy/docker-compose.mtls.yml",
            "config",
        ],
        cwd=ROOT,
        env={**os.environ, "NOMOS_EXECUTOR_URL": "https://executor-default:9902"},
        check=True,
        capture_output=True,
        text=True,
    )
    demo = yaml.safe_load(result.stdout)["services"]["demo"]
    assert demo["environment"]["NOMOS_EXECUTOR_URL"] == "https://executor-default:9902"


def test_compose_sentinel_mtls_overlay_protects_discovery_and_data_nodes() -> None:
    result = subprocess.run(
        [
            _tool("docker"),
            "compose",
            "-f",
            "deploy/docker-compose.yml",
            "-f",
            "deploy/docker-compose.redis-sentinel.yml",
            "-f",
            "deploy/docker-compose.mtls.yml",
            "-f",
            "deploy/docker-compose.redis-sentinel-mtls.yml",
            "config",
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    services = yaml.safe_load(result.stdout)["services"]
    for name in ("redis", "redis-1", "redis-2"):
        command = "\n".join(services[name]["command"])
        assert "port 0" in command
        assert "tls-port 6379" in command
        assert "tls-replication yes" in command
        assert "--tls" in services[name]["healthcheck"]["test"][-1]
    for name in ("redis-sentinel-1", "redis-sentinel-2", "redis-sentinel-3"):
        command = "\n".join(services[name]["command"])
        assert "port 0" in command
        assert "tls-port 26379" in command
        assert "tls-auth-clients yes" in command
        assert "if [ ! -s /data/sentinel/sentinel.conf ]" in command
        assert "redis-sentinel /data/sentinel/sentinel.conf" in command
        mounts = services[name]["volumes"]
        assert any(
            mount["target"] == "/data/sentinel"
            and mount["source"] == f"redis-sentinel-mtls-{name[-1]}-data"
            for mount in mounts
        )
        assert "--tls" in services[name]["healthcheck"]["test"][-1]


@pytest.mark.parametrize(
    ("compose_file", "anchor"),
    [
        ("deploy/docker-compose.redis-sentinel.yml", "x-redis-sentinel-command"),
        ("deploy/docker-compose.redis-sentinel-mtls.yml", "x-redis-sentinel-mtls-command"),
    ],
)
def test_sentinel_startup_refreshes_password_without_erasing_learned_state(
    tmp_path: Path, compose_file: str, anchor: str
) -> None:
    script = yaml.safe_load((ROOT / compose_file).read_text())[anchor][-1]
    config_dir = tmp_path / "sentinel"
    script = (
        script.replace("$$", "$")
        .replace("/data/sentinel", str(config_dir))
        .replace(
            "/run/nomos/monitor-reader.sh", "deploy/kubernetes/nomos/files/redis/monitor-reader.sh"
        )
    )
    bindir = tmp_path / "bin"
    bindir.mkdir()
    sentinel = bindir / "redis-sentinel"
    sentinel.write_text("#!/bin/sh\nexit 0\n")
    sentinel.chmod(0o755)

    def start(
        password: str,
        service: str = "nomos-master",
        down_after: str = "5000",
        failover: str = "30000",
    ) -> None:
        result = subprocess.run(
            ["sh", "-c", script],
            env={
                **os.environ,
                "PATH": f"{bindir}:{os.environ['PATH']}",
                "REDIS_PASSWORD": password,
                "MONITOR_REDIS_PASSWORD": f"{password}-reader",
                "REDIS_SENTINEL_SERVICE_NAME": service,
                "REDIS_SENTINEL_DOWN_AFTER_MS": down_after,
                "REDIS_SENTINEL_FAILOVER_TIMEOUT_MS": failover,
            },
            check=False,
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr

    start("first-password")
    conf = config_dir / "sentinel.conf"
    with conf.open("a") as handle:
        handle.write("sentinel known-replica nomos-master redis-2 6379\n")
    start("second-password", down_after="7000", failover="45000")
    refreshed = conf.read_text()
    assert "requirepass second-password" in refreshed
    assert "sentinel auth-pass nomos-master second-password" in refreshed
    digest = sha256(b"second-password-reader").hexdigest()
    assert refreshed.count("user nomos-monitor ") == 1
    rule = f"user nomos-monitor reset on #{digest} +sentinel|masters +ping"
    assert rule in refreshed
    assert "first-password" not in refreshed
    assert "sentinel known-replica nomos-master redis-2 6379" in refreshed
    assert "sentinel down-after-milliseconds nomos-master 7000" in refreshed
    assert "sentinel failover-timeout nomos-master 45000" in refreshed

    start("second-password", "replacement-master")
    reconfigured = conf.read_text()
    assert "sentinel monitor replacement-master redis 6379 2" in reconfigured
    assert "sentinel auth-pass replacement-master second-password" in reconfigured
    assert "sentinel known-replica nomos-master" not in reconfigured


@pytest.mark.parametrize(
    ("compose_file", "anchor", "state_volume_prefix"),
    [
        (
            "deploy/docker-compose.redis-sentinel.yml",
            "x-redis-node-command",
            "redis-sentinel-{}-data",
        ),
        (
            "deploy/docker-compose.redis-sentinel-mtls.yml",
            "x-redis-node-mtls-command",
            "redis-sentinel-mtls-{}-data",
        ),
    ],
)
@pytest.mark.parametrize(
    ("records", "expected_master"),
    [
        ((("redis-1", 1), ("redis-1", 1), ("redis-1", 1)), "redis-1"),
        ((("redis-1", 1), ("redis", 2), ("redis", 2)), "redis"),
        ((("redis-1", 3), ("redis", 2), ("redis", 2)), None),
    ],
)
def test_redis_cold_start_uses_authoritative_persisted_sentinel_quorum(
    tmp_path: Path,
    compose_file: str,
    anchor: str,
    state_volume_prefix: str,
    records: tuple[tuple[str, int], ...],
    expected_master: str | None,
) -> None:
    overlay = yaml.safe_load((ROOT / compose_file).read_text())
    for node in ("redis", "redis-1", "redis-2"):
        mounts = overlay["services"][node]["volumes"]
        for index in (1, 2, 3):
            state_volume = state_volume_prefix.format(index)
            assert f"{state_volume}:/run/nomos/sentinel-state-{index}:ro" in mounts

    for index, (host, epoch) in enumerate(records, start=1):
        state_dir = tmp_path / f"sentinel-state-{index}"
        state_dir.mkdir()
        (state_dir / "sentinel.conf").write_text(
            f"sentinel monitor nomos-master {host} 6379 2\n"
            f"sentinel config-epoch nomos-master {epoch}\n"
        )
    script = (
        overlay[anchor][-1]
        .replace("$$", "$")
        .replace("/run/nomos/sentinel-state", str(tmp_path / "sentinel-state"))
        .replace("/tmp/redis.conf", str(tmp_path / "source.conf"))
        .replace("/tmp/current-master", str(tmp_path / "current-master"))
        .replace(
            "/run/nomos/monitor-reader.sh", "deploy/kubernetes/nomos/files/redis/monitor-reader.sh"
        )
    )
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in {
        "timeout": 'shift\nexec "$@"',
        "redis-cli": "exit 1",
        "redis-server": 'cp "$1" "$CAPTURE_FILE"',
    }.items():
        executable = bindir / name
        executable.write_text(f"#!/bin/sh\n{body}\n")
        executable.chmod(0o755)

    for node in ("redis", "redis-1", "redis-2"):
        captured = tmp_path / f"{node}.conf"
        result = subprocess.run(
            ["sh", "-c", script],
            env={
                **os.environ,
                "PATH": f"{bindir}:{os.environ['PATH']}",
                "CAPTURE_FILE": str(captured),
                "REDIS_PASSWORD": "test-password",  # pragma: allowlist secret
                "MONITOR_REDIS_PASSWORD": "fixture-reader-password",  # pragma: allowlist secret
                "MONITOR_STATS_STREAM": "test:telemetry",
                "REDIS_SENTINEL_SERVICE_NAME": "nomos-master",
                "REDIS_INITIAL_MASTER": "redis",
                "REDIS_ANNOUNCE_HOST": node,
            },
            check=False,
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        if expected_master is None:
            assert result.returncode != 0
            assert "Ambiguous persisted Sentinel master" in result.stderr
            assert not captured.exists()
            continue
        assert result.returncode == 0, result.stderr
        text = captured.read_text()
        assert "%R~test:telemetry %R~test:telemetry:preauth +xrevrange +ping" in text
        if node == expected_master:
            assert "replicaof " not in text
        else:
            assert f"replicaof {expected_master} 6379" in text


def test_helm_monitor_can_reach_sentinel_without_the_gateway() -> None:
    result = subprocess.run(
        [
            *_helm_template_args(),
            "--set",
            "networkPolicy.enabled=true",
            "--set",
            "councilGateway.enabled=false",
            "--set",
            "councilGateway.allowDirectPlaintextClients=true",
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    policies = {
        item["metadata"]["name"]: item["spec"]
        for item in yaml.safe_load_all(result.stdout)
        if item and item.get("kind") == "NetworkPolicy"
    }
    sentinel_peers = policies["nomos-redis-sentinel"]["ingress"][0]["from"]
    assert any(
        peer.get("podSelector", {}).get("matchLabels", {}).get("app.kubernetes.io/component")
        == "monitor"
        for peer in sentinel_peers
    )
    assert any(
        peer.get("podSelector", {}).get("matchLabels", {}).get("app.kubernetes.io/component")
        == "redis-sentinel"
        for rule in policies["nomos-monitor"]["egress"]
        for peer in rule.get("to", [])
    )


@pytest.mark.parametrize("target", ["council", "monitor"])
def test_helm_admits_ingress_to_the_explicit_direct_council_route(target: str) -> None:
    result = subprocess.run(
        [
            *_helm_template_args(),
            "--set",
            "networkPolicy.enabled=true",
            "--set",
            "councilGateway.enabled=false",
            "--set",
            "councilGateway.allowDirectPlaintextClients=true",
            "--set",
            "ingress.enabled=true",
            "--set",
            f"ingress.hosts[0].host=mcp.example.test,ingress.hosts[0].service={target},"
            "ingress.hosts[0].port=9901,ingress.hosts[0].path=/mcp",
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    policy = next(
        item
        for item in yaml.safe_load_all(result.stdout)
        if item and item["kind"] == "NetworkPolicy" and item["metadata"]["name"] == "nomos-council"
    )
    peers = policy["spec"]["ingress"][0]["from"]
    ingress_nginx = {
        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "ingress-nginx"}}
    }
    assert (ingress_nginx in peers) is (target == "council")
    assert policy["spec"]["ingress"][0]["ports"] == [{"protocol": "TCP", "port": 9901}]


@pytest.mark.parametrize("stats_source", ["redis", "inline"])
def test_helm_monitor_requires_dashboard_auth_for_each_stats_source(stats_source: str) -> None:
    result = subprocess.run(
        [
            *_helm_template_args(),
            "--set",
            f"monitor.statsSource={stats_source}",
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    monitor = next(
        item
        for item in yaml.safe_load_all(result.stdout)
        if item and (item["kind"], item["metadata"]["name"]) == ("Deployment", "nomos-monitor")
    )
    container = monitor["spec"]["template"]["spec"]["containers"][0]
    env = {entry["name"]: entry for entry in container["env"]}
    assert env["MONITOR_STATS_SOURCE"]["value"] == stats_source
    assert env["MONITOR_REQUIRE_DASHBOARD_PASSWORD"]["value"] == "true"


def test_helm_defines_a_scoped_monitor_identity_and_mcp_body_limit() -> None:
    result = subprocess.run(
        [
            *_helm_template_args(),
            "--set",
            "councilGateway.enabled=true",
            "--set",
            "councilGateway.maxRequestBodySize=8m",
            "--set",
            "councilGateway.authRequestsPerSecond=250",
            "--set",
            "councilGateway.authBurst=500",
            "--set",
            "monitor.statsStream=custom:telemetry",
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    rendered = {
        (item["kind"], item["metadata"]["name"]): item
        for item in yaml.safe_load_all(result.stdout)
        if item
    }
    monitor = rendered["Deployment", "nomos-monitor"]["spec"]["template"]["spec"]["containers"][0]
    redis = rendered["StatefulSet", "nomos-redis"]["spec"]["template"]["spec"]["containers"][0]
    sentinel = rendered["Deployment", "nomos-redis-sentinel"]["spec"]["template"]["spec"][
        "containers"
    ][0]
    monitor_env, redis_env, sentinel_env = (
        {entry["name"]: entry for entry in service["env"]} for service in (monitor, redis, sentinel)
    )
    dashboard_secret = monitor_env["MONITOR_DASHBOARD_PASSWORD"]["valueFrom"]["secretKeyRef"]
    assert rendered["Secret", dashboard_secret["name"]]["stringData"][dashboard_secret["key"]] == ""
    assert "REDIS_PASSWORD" not in monitor_env
    assert monitor_env["MONITOR_REDIS_USERNAME"]["value"] == "nomos-monitor"
    assert (
        monitor_env["MONITOR_STATS_STREAM"]["value"]
        == redis_env["MONITOR_STATS_STREAM"]["value"]
        == "nomos:custom:telemetry"
    )
    for env in (monitor_env, redis_env, sentinel_env):
        assert (
            env["MONITOR_REDIS_PASSWORD"]["valueFrom"]["secretKeyRef"]["key"]
            == "MONITOR_REDIS_PASSWORD"
        )
    gateway = rendered["ConfigMap", "nomos-council-gateway-config"]["data"]["default.conf.template"]
    assert gateway.index("client_max_body_size 8m;") < gateway.index("location /mcp")
    assert "limit_req_zone $server_name zone=nomos_mcp_admission:1m rate=250r/s;" in gateway
    mcp_location = gateway.split("location /mcp {", 1)[1]
    assert "limit_req zone=nomos_mcp_admission burst=500 nodelay;" in mcp_location
    assert "limit_req_status 429;" in mcp_location


def test_helm_mtls_values_render_sidecar_and_projected_identities() -> None:
    settings = [
        "mtls.enabled=true",
        "mtls.caSecretName=nomos-ca",
        "mtls.identities.council=nomos-council-tls",
        "mtls.identities.monitor=nomos-monitor-tls",
        "mtls.identities.councilGrpc=nomos-grpc-tls",
        "mtls.identities.councilGateway=nomos-gateway-tls",
        "mtls.identities.executor=nomos-executor-tls",
        "mtls.identities.openshell=nomos-openshell-tls",
        "mtls.identities.agentSignup=nomos-signup-tls",
        "mtls.identities.redis=nomos-redis-tls",
        "mtls.identities.opa=nomos-opa-tls",
        "councilGateway.enabled=true",
        "global.podAnnotations.nomos-test-reload=enabled",
        "monitor.service.port=10901",
        "council.mtlsResources.requests.cpu=23m",
    ]
    args = _helm_template_args()
    for setting in settings:
        args.extend(("--set", setting))
    result = subprocess.run(
        args,
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    documents = [item for item in yaml.safe_load_all(result.stdout) if item]
    deployments = {
        item["metadata"]["name"]: item for item in documents if item.get("kind") == "Deployment"
    }
    council = deployments["nomos-council"]
    assert council["spec"]["template"]["spec"]["serviceAccountName"] == "nomos-council"
    assert {item["name"] for item in council["spec"]["template"]["spec"]["containers"]} >= {
        "council",
        "council-mtls",
    }
    assert council["spec"]["template"]["spec"]["containers"][0]["command"][-1] == "127.0.0.1"
    council_containers = {
        item["name"]: item for item in council["spec"]["template"]["spec"]["containers"]
    }
    council_app = council_containers["council"]
    env = {item["name"]: item.get("value") for item in council_app["env"]}
    for suffix in ("ENABLED", "CA_FILE", "CERT_FILE", "KEY_FILE"):
        assert env[f"COUNCIL_GUARDRAILS_TLS_{suffix}"] == env[f"COUNCIL_OPA_TLS_{suffix}"]
    assert council_app["livenessProbe"]["exec"]["command"] == [
        "curl",
        "-sf",
        "http://127.0.0.1:9901/debug/tools/list",
    ]
    readiness_command = council_app["readinessProbe"]["exec"]["command"]
    assert "nomos-council:9443:127.0.0.1" in readiness_command
    assert "https://nomos-council:9443/debug/tools/list" in readiness_command
    assert council_containers["council-mtls"]["livenessProbe"]["tcpSocket"]["port"] == "mtls"
    assert council_containers["council-mtls"]["securityContext"]["seccompProfile"] == {
        "type": "RuntimeDefault"
    }
    assert council_containers["council-mtls"]["resources"]["requests"]["cpu"] == "23m"
    council_service = next(
        item
        for item in documents
        if item.get("kind") == "Service" and item["metadata"]["name"] == "nomos-council"
    )
    assert council_service["spec"]["ports"][0]["targetPort"] == "mtls"
    monitor = deployments["nomos-monitor"]
    assert monitor["spec"]["template"]["spec"]["serviceAccountName"] == "nomos-monitor"
    for probe_name in ("livenessProbe", "readinessProbe"):
        command = monitor["spec"]["template"]["spec"]["containers"][0][probe_name]["exec"][
            "command"
        ]
        assert "nomos-monitor:9901:127.0.0.1" in command
        assert "https://nomos-monitor:9901/livez" in command
        assert not any("https://localhost" in item for item in command)
    executor_openshell = deployments["nomos-executor-openshell"]
    executor_container = executor_openshell["spec"]["template"]["spec"]["containers"][0]
    for probe_name in ("livenessProbe", "readinessProbe"):
        command = executor_container[probe_name]["exec"]["command"]
        assert "nomos-executor-openshell:9906:127.0.0.1" in command
        assert "https://nomos-executor-openshell:9906/v1/health" in command
    service_accounts = {
        item["metadata"]["name"] for item in documents if item.get("kind") == "ServiceAccount"
    }
    assert {"nomos-council", "nomos-monitor", "nomos-executor"} <= service_accounts
    controllers = {
        item["metadata"]["name"]: item
        for item in documents
        if item.get("kind") in {"Deployment", "StatefulSet"}
    }
    for name in (
        "nomos-agent-signup",
        "nomos-council",
        "nomos-council-gateway",
        "nomos-council-grpc",
        "nomos-executor-openshell",
        "nomos-monitor",
        "nomos-opa",
        "nomos-openshell",
        "nomos-redis",
        "nomos-redis-sentinel",
    ):
        assert (
            controllers[name]["spec"]["template"]["metadata"]["annotations"]["nomos-test-reload"]
            == "enabled"
        )
    tls_volume = next(
        volume
        for volume in council["spec"]["template"]["spec"]["volumes"]
        if volume["name"] == "nomos-mtls"
    )
    assert tls_volume["projected"]["defaultMode"] == 0o440
    env = {
        item["name"]: item.get("value")
        for item in monitor["spec"]["template"]["spec"]["containers"][0]["env"]
    }
    assert env["MONITOR_UPSTREAM_TLS_ENABLED"] == "true"
    assert env["MONITOR_LISTENER_TLS_ENABLED"] == "true"
    redis_config = next(
        item
        for item in documents
        if item.get("kind") == "ConfigMap" and item["metadata"]["name"] == "nomos-redis-config"
    )
    assert "tls-auth-clients yes" in redis_config["data"]["redis.conf"]
    council_mtls_config = next(
        item
        for item in documents
        if item.get("kind") == "ConfigMap" and item["metadata"]["name"] == "nomos-council-mtls"
    )
    nginx_config = council_mtls_config["data"]["nginx.conf"]
    assert "proxy_pass http://127.0.0.1:9901;" in nginx_config
    assert "proxy_set_header Host 127.0.0.1:9901;" in nginx_config
    assert "ssl_verify_client on;" in nginx_config
    assert "client_max_body_size 0;" in nginx_config
    assert "optional_no_ca" not in nginx_config
    assert "fastcgi_temp_path /tmp/fastcgi_temp;" in nginx_config
    assert "uwsgi_temp_path /tmp/uwsgi_temp;" in nginx_config
    assert "scgi_temp_path /tmp/scgi_temp;" in nginx_config


@pytest.mark.parametrize(
    ("mtls", "settings", "endpoint", "grpc_endpoint"),
    [
        (
            False,
            [],
            "http://nomos-council-gateway:8080/mcp",
            "http://nomos-council-gateway:8080/mcp",
        ),
        (True, [], "https://nomos-council:9901/mcp", "https://nomos-council:9901/mcp"),
        (
            True,
            ["councilGateway.enabled=true"],
            "https://nomos-council:9901/mcp",
            "https://nomos-council:9901/mcp",
        ),
        (
            True,
            [
                "councilGateway.enabled=true",
                "agentSignup.councilEndpoint=https://council.example.com/mcp",
            ],
            "https://council.example.com/mcp",
            "https://nomos-council:9901/mcp",
        ),
        (
            False,
            ["councilGateway.enabled=false", "councilGateway.allowDirectPlaintextClients=true"],
            "http://nomos-council:9901/mcp",
            "http://nomos-council:9901/mcp",
        ),
    ],
)
def test_helm_routes_signup_and_grpc_through_the_configured_transport(
    mtls: bool,
    settings: list[str],
    endpoint: str,
    grpc_endpoint: str,
) -> None:
    args = _helm_template_args()
    if mtls:
        args.extend(("-f", "deploy/kubernetes/mtls-values.example.yaml"))
    for setting in settings:
        args.extend(("--set", setting))
    result = subprocess.run(args, cwd=ROOT, check=True, capture_output=True, text=True)
    env_by_deployment = {
        item["metadata"]["name"]: {
            item_env["name"]: item_env
            for item_env in item["spec"]["template"]["spec"]["containers"][0]["env"]
        }
        for item in yaml.safe_load_all(result.stdout)
        if item
        and item.get("kind") == "Deployment"
        and item["metadata"]["name"] in {"nomos-agent-signup", "nomos-council-grpc"}
    }
    signup_env = env_by_deployment["nomos-agent-signup"]
    grpc_env = env_by_deployment["nomos-council-grpc"]
    assert signup_env["NOMOS_SIGNUP_COUNCIL_ENDPOINT"]["value"] == endpoint
    assert grpc_env["COUNCIL_MCP_URL"]["value"] == grpc_endpoint
    assert "COUNCIL_MCP_PROXY_TOKEN" not in grpc_env
    assert ("COUNCIL_MCP_TLS_CA_FILE" in grpc_env) is mtls


@pytest.mark.parametrize("endpoint", ["http://council.example.com/mcp", "https:///mcp"])
def test_helm_mtls_rejects_an_insecure_signup_endpoint(endpoint: str) -> None:
    result = subprocess.run(
        [
            *_helm_template_args(),
            "-f",
            "deploy/kubernetes/mtls-values.example.yaml",
            "--set",
            "councilGateway.enabled=true",
            "--set",
            f"agentSignup.councilEndpoint={endpoint}",
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "agentSignup.councilEndpoint must be an absolute HTTPS URL" in result.stderr


@pytest.mark.parametrize("disabled_client", ["agentSignup", "councilGrpc"])
def test_helm_direct_plaintext_requires_dev_opt_in_for_each_client(disabled_client: str) -> None:
    result = subprocess.run(
        [
            *_helm_template_args(),
            "--set",
            "councilGateway.enabled=false",
            "--set",
            f"{disabled_client}.enabled=false",
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "councilGateway.allowDirectPlaintextClients=true" in result.stderr


def test_helm_gateway_checks_agent_bearer_and_has_no_external_route_by_default() -> None:
    result = subprocess.run(
        [
            *_helm_template_args(),
            "--set",
            "monitor.enabled=false",
            "--set",
            "secrets.componentSecrets.enabled=true",
            "--set",
            "secrets.componentSecrets.monitor=monitor-credentials",
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    resources = {
        (item["kind"], item["metadata"]["name"]): item
        for item in yaml.safe_load_all(result.stdout)
        if item
    }
    assert resources["Service", "nomos-council-gateway"]["spec"]["type"] == "ClusterIP"
    gateway_config = resources["ConfigMap", "nomos-council-gateway-config"]["data"]
    assert "client_max_body_size 1m;" in gateway_config["default.conf.template"]
    assert "auth_request /__nomos_agent_auth;" in gateway_config["default.conf.template"]
    assert not any(kind in {"Ingress", "Route"} for kind, _ in resources)
    gateway = resources["Deployment", "nomos-council-gateway"]["spec"]["template"]["spec"]
    grpc = resources["Deployment", "nomos-council-grpc"]["spec"]["template"]["spec"]
    for pod, token_name in (
        (gateway, "MCP_PROXY_TOKEN"),
        (grpc, "COUNCIL_MCP_PROXY_TOKEN"),
    ):
        assert all(env["name"] != token_name for env in pod["containers"][0].get("env", []))
    assert gateway["containers"][0]["readinessProbe"]["httpGet"]["path"] == "/healthz"


@pytest.mark.parametrize("profile", ["alpha", "production", "prod", "Production"])
def test_helm_strict_profile_rejects_plaintext_transport(profile: str) -> None:
    result = subprocess.run(
        [
            *_helm_template_args(),
            "--set",
            f"deploymentProfile={profile}",
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "requires mtls.enabled=true" in result.stderr


def test_documented_strict_helm_install_renders_direct_council_mtls() -> None:
    guide = (ROOT / "docs/guides/01-council-cluster-deployment.html").read_text()

    def documented_command(prefix: str) -> list[str]:
        snippet = prefix + guide.split(prefix, 1)[1].split("</pre>", 1)[0]
        return shlex.split(unescape(re.sub(r"<[^>]+>", "", snippet)).replace("\\\n", ""))

    command = documented_command("helm upgrade --install ")
    command[command.index("/absolute/path/mtls-values.yaml")] = (
        "deploy/kubernetes/mtls-values.example.yaml"
    )
    result = subprocess.run(
        [_tool("helm"), "template", *command[3:]],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    resources = {
        (item["kind"], item["metadata"]["name"]): item
        for item in yaml.safe_load_all(result.stdout)
        if item
    }
    council = resources["Deployment", "nomos-council"]["spec"]["template"]["spec"]
    assert {"name": "NOMOS_DEPLOY_PROFILE", "value": "alpha"} in council["containers"][0]["env"]
    (listener,) = resources["Service", "nomos-council"]["spec"]["ports"]
    assert listener["targetPort"] == "mtls"
    assert (
        "ssl_verify_client on;"
        in resources["ConfigMap", "nomos-council-mtls"]["data"]["nginx.conf"]
    )
    assert ("Service", "nomos-council-gateway") not in resources
    assert ("NetworkPolicy", "nomos-council") in resources

    secret_command = documented_command("kubectl -n nomos create secret generic ")
    secret_name = secret_command[secret_command.index("generic") + 1]
    supplied_keys = {
        argument.split("=", 2)[1]
        for argument in secret_command
        if argument.startswith("--from-literal=")
    }
    signup = resources["Deployment", "nomos-agent-signup"]["spec"]["template"]["spec"]
    required_keys = set()
    for container in [*signup.get("initContainers", []), *signup["containers"]]:
        for entry in container.get("env", []):
            ref = entry.get("valueFrom", {}).get("secretKeyRef")
            if ref and ref["name"] == secret_name and not ref.get("optional", False):
                required_keys.add(ref["key"])
    assert required_keys
    missing_keys = required_keys - supplied_keys
    assert not missing_keys, f"{secret_name} lacks required Signup keys: {sorted(missing_keys)}"


@pytest.mark.parametrize("profile", ["alpha", "production", "prod", "Production"])
@pytest.mark.parametrize("gateway_enabled", [False, True])
def test_helm_strict_profile_rejects_plaintext_gateway(profile: str, gateway_enabled: bool) -> None:
    result = subprocess.run(
        [
            *_helm_template_args(),
            "-f",
            "deploy/kubernetes/mtls-values.example.yaml",
            "--set",
            f"deploymentProfile={profile}",
            "--set",
            f"councilGateway.enabled={str(gateway_enabled).lower()}",
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    if gateway_enabled:
        assert result.returncode != 0
        assert "gateway incoming listener is plaintext" in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert "listen 9443 ssl;" in result.stdout


@pytest.mark.parametrize(
    ("setting", "message"),
    [
        ("postgres.dev.enabled=true", "development PostgreSQL listener is plaintext"),
        ("vault.dev.enabled=true", "development Vault listener is plaintext"),
    ],
)
def test_helm_mtls_rejects_plaintext_development_backends(setting: str, message: str) -> None:
    result = subprocess.run(
        [
            *_helm_template_args(),
            "-f",
            "deploy/kubernetes/mtls-values.example.yaml",
            "--set",
            setting,
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert message in result.stderr


@pytest.mark.parametrize(
    ("profile", "enabled", "url", "renders"),
    [
        ("alpha", True, "", False),
        ("production", True, "http://screen.internal:8000", False),
        ("prod", True, "https://screen.internal:8443", True),
        ("alpha", False, "", True),
        ("dev", True, "", True),
    ],
)
def test_helm_guardrails_transport(profile, enabled, url, renders):
    args = _helm_template_args()
    if profile != "dev":
        args.extend(["-f", "deploy/kubernetes/mtls-values.example.yaml"])
    args.extend(
        [
            "--set",
            f"deploymentProfile={profile}",
            "--set",
            f"council.guardrails.enabled={str(enabled).lower()}",
            "--set-string",
            f"council.guardrails.url={url}",
        ]
    )
    result = subprocess.run(args, cwd=ROOT, capture_output=True, text=True)
    if renders:
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode != 0
        assert "council.guardrails.url" in result.stderr
        assert "https://" in result.stderr


def test_helm_mtls_service_ledger_and_custom_redis_port_render_securely() -> None:
    result = subprocess.run(
        [
            *_helm_template_args(),
            "-f",
            "deploy/kubernetes/mtls-values.example.yaml",
            "--set",
            "monitor.ledgerSource=api",
            "--set",
            "redis.service.port=6380",
            "--set",
            "storage.mode=service",
            "--set",
            "signing.provider=vault",
            "--set",
            "signing.councilKeyId=nomos-council",
            "--set",
            "signing.executorKeyId=nomos-executor",
            "--set",
            "signing.vault.addr=https://vault.example",
            "--set",
            "signing.vault.auth.role=nomos-signer",
            "--set",
            "networkPolicy.egress.vault.cidrs[0]=10.0.0.0/8",
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    documents = [item for item in yaml.safe_load_all(result.stdout) if item]
    monitor = next(
        item
        for item in documents
        if item.get("kind") == "Deployment" and item["metadata"]["name"] == "nomos-monitor"
    )
    monitor_env = {
        item["name"]: item for item in monitor["spec"]["template"]["spec"]["containers"][0]["env"]
    }
    assert monitor_env["MONITOR_LEDGER_API_URL"]["value"] == "https://nomos-council:9901"
    reader_credential = monitor_env["MONITOR_LEDGER_AGENT_TOKEN"]["valueFrom"]["secretKeyRef"]
    assert reader_credential["key"] == "MONITOR_LEDGER_AGENT_TOKEN"
    assert "COUNCIL_MCP_AUTH_MODE" not in monitor_env
    assert "MONITOR_MCP_PROXY_TOKEN" not in monitor_env

    redis = next(
        item
        for item in documents
        if item.get("kind") == "StatefulSet" and item["metadata"]["name"] == "nomos-redis"
    )
    redis_container = redis["spec"]["template"]["spec"]["containers"][0]
    assert redis_container["ports"][0]["containerPort"] == 6380
    for probe_name in ("startupProbe", "livenessProbe", "readinessProbe"):
        command = redis_container[probe_name]["exec"]["command"][-1]
        assert "redis-cli -p 6380 " in command

    council = next(
        item
        for item in documents
        if item.get("kind") == "Deployment" and item["metadata"]["name"] == "nomos-council"
    )
    wait = next(
        item
        for item in council["spec"]["template"]["spec"]["initContainers"]
        if item["name"] == "wait-for-backends"
    )
    script = wait["args"][0]
    assert 'urlparse(addr).scheme.lower() != "https"' in script
    assert script.index("urlparse(addr)") < script.index("def vault_ready")


def test_helm_plaintext_redis_honors_custom_service_port() -> None:
    result = subprocess.run(
        [
            *_helm_template_args(),
            "--set",
            "redis.service.port=6380",
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    redis_config = next(
        item
        for item in yaml.safe_load_all(result.stdout)
        if item
        and item.get("kind") == "ConfigMap"
        and item["metadata"]["name"] == "nomos-redis-config"
    )
    assert "port 6380" in redis_config["data"]["redis.conf"]


def test_monitor_image_healthcheck_supports_listener_tls() -> None:
    dockerfile = (ROOT / "deploy/Dockerfile.monitor").read_text()
    assert 'tls_enabled="$(printf' in dockerfile
    assert '"$tls_enabled" = "yes"' in dockerfile
    assert '--cacert "$MONITOR_LISTENER_TLS_CLIENT_CA_FILE"' in dockerfile
    assert '--cert "$MONITOR_LISTENER_TLS_CERT_FILE"' in dockerfile
    assert '--key "$MONITOR_LISTENER_TLS_KEY_FILE"' in dockerfile
    assert "https://localhost:9901/healthz" in dockerfile


def test_helm_development_profile_allows_plaintext_vault_wait() -> None:
    """The bundled dev Vault is plaintext, so the Kind path must still render.

    Requiring https:// unconditionally left council and executor-openshell in
    Init:CrashLoopBackOff on the repository's own Kind deployment.
    """
    result = subprocess.run(
        [
            *_helm_template_args(),
            "-f",
            "deploy/kubernetes/kind-values.yaml",
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    manifests = [doc for doc in yaml.safe_load_all(result.stdout) if doc]
    waits = [
        container
        for doc in manifests
        if doc.get("kind") == "Deployment"
        for container in doc["spec"]["template"]["spec"].get("initContainers", [])
        if container["name"] == "wait-for-backends"
    ]
    assert waits, "the Kind values must still render the backend wait init container"
    for container in waits:
        assert 'urlparse(addr).scheme.lower() != "https"' not in container["args"][0]


@pytest.mark.parametrize("mode", [288, 256])
def test_helm_mtls_accepts_modes_without_world_access(mode: int) -> None:
    result = subprocess.run(
        [
            *_helm_template_args(),
            "-f",
            "deploy/kubernetes/mtls-values.example.yaml",
            "--set",
            f"mtls.secretDefaultMode={mode}",
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    projected = [
        volume["projected"]["defaultMode"]
        for doc in yaml.safe_load_all(result.stdout)
        if doc and doc.get("kind") == "Deployment"
        for volume in doc["spec"]["template"]["spec"].get("volumes", [])
        if volume["name"] == "nomos-mtls"
    ]
    assert projected, "mTLS values must project certificate material"
    assert set(projected) == {mode}


@pytest.mark.parametrize(
    "component",
    [
        "council",
        "monitor",
        "councilGrpc",
        "councilGateway",
        "executorOpenshell",
        "openshell",
        "agentSignup",
        "redis",
        "opa",
    ],
)
def test_helm_plain_kubernetes_mtls_requires_group_for_each_workload(
    tmp_path: Path, component: str
) -> None:
    values = yaml.safe_load((ROOT / "deploy/kubernetes/mtls-values.example.yaml").read_text())
    del values[component]["podSecurityContext"]["fsGroup"]
    if component == "councilGateway":
        values["councilGateway"]["enabled"] = True
    values_file = tmp_path / "mtls-values.yaml"
    values_file.write_text(yaml.safe_dump(values))
    result = subprocess.run(
        [
            *_helm_template_args(),
            "-f",
            str(values_file),
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert f"{component}.podSecurityContext.fsGroup is required" in result.stderr


def test_helm_mtls_allows_admission_assigned_group(tmp_path: Path) -> None:
    values = yaml.safe_load((ROOT / "deploy/kubernetes/mtls-values.example.yaml").read_text())
    values["mtls"]["requireFsGroup"] = False
    del values["monitor"]["podSecurityContext"]["fsGroup"]
    values_file = tmp_path / "mtls-values.yaml"
    values_file.write_text(yaml.safe_dump(values))
    result = subprocess.run(
        [
            *_helm_template_args(),
            "-f",
            str(values_file),
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    monitor = next(
        doc
        for doc in yaml.safe_load_all(result.stdout)
        if doc and doc.get("kind") == "Deployment" and doc["metadata"]["name"] == "nomos-monitor"
    )
    assert "fsGroup" not in monitor["spec"]["template"]["spec"]["securityContext"]


def test_helm_mtls_accepts_explicit_group_zero() -> None:
    result = subprocess.run(
        [
            *_helm_template_args(),
            "-f",
            "deploy/kubernetes/mtls-values.example.yaml",
            "--set",
            "monitor.podSecurityContext.fsGroup=0",
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    monitor = next(
        doc
        for doc in yaml.safe_load_all(result.stdout)
        if doc and doc.get("kind") == "Deployment" and doc["metadata"]["name"] == "nomos-monitor"
    )
    assert monitor["spec"]["template"]["spec"]["securityContext"]["fsGroup"] == 0


@pytest.mark.parametrize(
    ("mode", "message"),
    [
        (420, "would grant world access"),
        (511, "would grant world access"),
        ("0440", "must be a number"),
        (1000, "must be between 1 and 511"),
        (0, "must be between 1 and 511"),
    ],
)
def test_helm_mtls_rejects_insecure_secret_default_mode(mode: object, message: str) -> None:
    result = subprocess.run(
        [
            *_helm_template_args(),
            "-f",
            "deploy/kubernetes/mtls-values.example.yaml",
            "--set",
            f"mtls.secretDefaultMode={mode}",
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert message in result.stderr


@pytest.mark.parametrize("mtls", [False, True])
def test_executor_network_policy_allows_council_egress(mtls: bool) -> None:
    args = _helm_template_args()
    if mtls:
        args.extend(["-f", "deploy/kubernetes/mtls-values.example.yaml"])
    args.extend(
        [
            "--set",
            "networkPolicy.enabled=true",
            "--set",
            "council.service.port=10901",
            "--set",
            "monitor.enabled=false",
            "--set",
            "demo.enabled=false",
            "--set",
            "councilGateway.enabled=false",
            "--set",
            "councilGrpc.enabled=false",
            "--set",
            "agentSignup.enabled=false",
        ]
    )
    result = subprocess.run(args, cwd=ROOT, check=True, capture_output=True, text=True)
    documents = [item for item in yaml.safe_load_all(result.stdout) if item]
    policy = next(
        item
        for item in documents
        if item.get("kind") == "NetworkPolicy"
        and item["metadata"]["name"] == "nomos-executor-openshell"
    )
    council_rules = [
        rule
        for rule in policy["spec"]["egress"]
        if any(
            peer.get("podSelector", {}).get("matchLabels", {}).get("app.kubernetes.io/component")
            == "council"
            for peer in rule.get("to", [])
        )
    ]
    assert len(council_rules) == 1
    assert council_rules[0]["ports"] == [{"protocol": "TCP", "port": 9443 if mtls else 10901}]
    council_policy = next(
        item
        for item in documents
        if item.get("kind") == "NetworkPolicy" and item["metadata"]["name"] == "nomos-council"
    )
    ingress = council_policy["spec"]["ingress"]
    assert len(ingress) == 1
    assert ingress[0]["ports"] == council_rules[0]["ports"]
    assert (
        ingress[0]["from"][0]["podSelector"]["matchLabels"]["app.kubernetes.io/component"]
        == "executor-openshell"
    )


@pytest.mark.parametrize("redirect_on", ["login", "read"])
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_rendered_vault_wait_refuses_redirects(monkeypatch, tmp_path, redirect_on, status):
    result = subprocess.run(
        [
            *_helm_template_args(),
            "-f",
            "deploy/kubernetes/kind-values.yaml",
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    manifests = [doc for doc in yaml.safe_load_all(result.stdout) if doc]
    council = next(
        doc
        for doc in manifests
        if doc.get("kind") == "Deployment" and doc["metadata"]["name"] == "nomos-council"
    )
    wait = next(
        container
        for container in council["spec"]["template"]["spec"]["initContainers"]
        if container["name"] == "wait-for-backends"
    )
    requests = []

    class VaultHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.handle_request()

        def do_GET(self):
            self.handle_request()

        def handle_request(self):
            requests.append((self.path, self.headers.get("X-Vault-Token")))
            if self.path == "/v1/auth/kubernetes/login" and redirect_on == "read":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"auth":{"client_token":"test-token"}}')
            else:
                self.send_response(status)
                self.send_header("Location", "/redirect-target")
                self.end_headers()

        def log_message(self, *_args):
            pass

    jwt = tmp_path / "jwt"
    jwt.write_text("test-jwt")
    with HTTPServer(("127.0.0.1", 0), VaultHandler) as vault:
        thread = threading.Thread(target=vault.serve_forever, daemon=True)
        thread.start()
        monkeypatch.setenv("NOMOS_VAULT_ADDR", f"http://127.0.0.1:{vault.server_port}")
        monkeypatch.setenv("NOMOS_VAULT_TLS_ENABLED", "false")
        monkeypatch.setenv("NOMOS_VAULT_K8S_ROLE", "test-role")
        monkeypatch.setenv("NOMOS_WAIT_KEY_ID", "test-key")
        monkeypatch.setenv("NOMOS_VAULT_K8S_TOKEN_PATH", str(jwt))
        namespace = {}
        try:
            # Define the rendered readiness functions without starting its retry loop.
            exec(compile(wait["args"][0].split("deadline =")[0], "vault-wait", "exec"), namespace)  # noqa: S102
            with pytest.raises(urllib.error.HTTPError) as error:
                namespace["vault_ready"]()
            assert error.value.code == status
            assert requests == (
                [("/v1/auth/kubernetes/login", None)]
                if redirect_on == "login"
                else [
                    ("/v1/auth/kubernetes/login", None),
                    ("/v1/transit/keys/test-key", "test-token"),
                ]
            )
        finally:
            vault.shutdown()
            thread.join(timeout=5)


def test_helm_assurance_mtls_wires_reader_identity_and_destination_port() -> None:
    result = subprocess.run(
        [
            *_helm_template_args(),
            "-f",
            "deploy/assurance/helm-values.yaml",
            "-f",
            "deploy/kubernetes/mtls-values.example.yaml",
            "--set",
            "council.service.port=10901",
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    documents = [item for item in yaml.safe_load_all(result.stdout) if item]
    reader = next(
        item
        for item in documents
        if item["kind"] == "Deployment" and item["metadata"]["name"] == "nomos-assurance-reader"
    )
    pod = reader["spec"]["template"]["spec"]
    assert pod["serviceAccountName"] == "nomos-assurance-reader"
    env = {item["name"]: item.get("value") for item in pod["containers"][0]["env"]}
    assert env["COUNCIL_SOURCE_URL"] == "https://nomos-council:10901"
    assert env["COUNCIL_SOURCE_TLS_ENABLED"] == "true"
    assert env["COUNCIL_SOURCE_TLS_CERT_FILE"] == "/run/nomos/tls/tls.crt"
    volume = next(item for item in pod["volumes"] if item["name"] == "nomos-mtls")
    assert any(
        item.get("secret", {}).get("name") == "nomos-assurance-reader-tls"
        for item in volume["projected"]["sources"]
    )
    policy = next(
        item
        for item in documents
        if item["kind"] == "NetworkPolicy" and item["metadata"]["name"] == "nomos-assurance-reader"
    )
    assert policy["spec"]["egress"][-1]["ports"] == [{"protocol": "TCP", "port": 9443}]


@pytest.mark.parametrize("profile", ["alpha", "production", "prod"])
def test_helm_strict_profile_rejects_plaintext_assurance_listeners(profile: str) -> None:
    result = subprocess.run(
        [
            *_helm_template_args(),
            "-f",
            "deploy/assurance/helm-values.yaml",
            "-f",
            "deploy/kubernetes/mtls-values.example.yaml",
            "--set",
            f"deploymentProfile={profile}",
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "Assurance API and reader listeners are plaintext" in result.stderr


def test_compose_assurance_mtls_wires_reader_identity() -> None:
    result = subprocess.run(
        [
            _tool("docker"),
            "compose",
            "--env-file",
            os.devnull,
            "-f",
            "deploy/docker-compose.yml",
            "-f",
            "deploy/docker-compose.assurance.yml",
            "-f",
            "deploy/docker-compose.mtls.yml",
            "--profile",
            "assurance",
            "config",
            "--format",
            "json",
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    reader = yaml.safe_load(result.stdout)["services"]["assurance-reader"]
    assert reader["environment"]["COUNCIL_SOURCE_URL"] == "https://council:9443"
    assert reader["environment"]["COUNCIL_SOURCE_TLS_ENABLED"] == "true"
    assert "assurance.council_source:create_app" in reader["command"]
    assert any(
        item["source"].endswith("/mtls/assurance-reader.key")
        and item["target"] == "/run/nomos/tls/tls.key"
        and item["read_only"]
        for item in reader["volumes"]
    )


@pytest.fixture
def council_mtls_listener(tmp_path):
    import json

    from nomos_runtime import ServerTLSConfig
    from scripts.generate_dev_mtls_pki import generate

    pki = tmp_path / "pki"
    generate(pki)
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(
                (body, self.headers.get("Authorization"), self.connection.getpeercert())
            )
            if body["method"] == "notifications/initialized":
                self.send_response(202)
                self.end_headers()
                return
            if body["method"] == "initialize":
                result = {
                    "protocolVersion": body["params"]["protocolVersion"],
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "fixture-council", "version": "1"},
                }
            elif body["method"] == "tools/list":
                result = {
                    "tools": [{"name": "council_ledger_page", "inputSchema": {"type": "object"}}]
                }
            else:
                assert body["method"] == "tools/call"
                result = {
                    "content": [
                        {"type": "text", "text": json.dumps({"council_id": "test", "entries": []})}
                    ]
                }
            response = json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": result}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    context = ServerTLSConfig(
        enabled=True,
        cert_file=str(pki / "council.crt"),
        key_file=str(pki / "council.key"),
        client_ca_file=str(pki / "ca.crt"),
    ).ssl_context()
    assert context is not None
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"https://localhost:{server.server_port}", pki, requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize("identity", ["valid", "missing", "untrusted"])
def test_assurance_reader_ledger_read_over_mutual_tls(
    tmp_path: Path, monkeypatch, identity: str, council_mtls_listener
) -> None:
    from fastapi.testclient import TestClient

    from assurance.council_source import create_app
    from scripts.generate_dev_mtls_pki import generate

    origin, pki, requests = council_mtls_listener
    monkeypatch.setenv("COUNCIL_SOURCE_TLS_ENABLED", "true")
    monkeypatch.setenv("COUNCIL_SOURCE_LEDGER_AGENT_TOKEN", "fixture-ledger-account")
    ca = pki / "ca.crt"
    if identity == "untrusted":
        other = tmp_path / "other"
        generate(other)
        ca = other / "ca.crt"
    monkeypatch.setenv("COUNCIL_SOURCE_TLS_CA_FILE", str(ca))
    monkeypatch.setenv(
        "COUNCIL_SOURCE_TLS_CERT_FILE",
        str(pki / "assurance-reader.crt") if identity != "missing" else "",
    )
    monkeypatch.setenv(
        "COUNCIL_SOURCE_TLS_KEY_FILE",
        str(pki / "assurance-reader.key") if identity != "missing" else "",
    )
    app = create_app(upstream_url=origin, council_id="test", token="reader")
    with TestClient(app) as client:
        response = client.post(
            "/debug/tools/call/council_ledger_page",
            json={},
            headers={"Authorization": "Bearer reader"},
        )
    if identity == "valid":
        assert response.status_code == 200, response.text
        assert response.json() == {"council_id": "test", "entries": []}
        assert len(requests) == 3
        assert all(bearer == "Bearer fixture-ledger-account" for _, bearer, _ in requests)
        assert "auth_token" not in requests[-1][0]["params"]["arguments"]
        assert any(
            value == "assurance-reader"
            for rdn in requests[0][2]["subject"]
            for key, value in rdn
            if key == "commonName"
        )
    else:
        assert response.status_code == 502
        assert requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("trusted", [True, False])
async def test_demo_mcp_verifies_tls_before_sending_account_bearer(
    monkeypatch, tmp_path, council_mtls_listener, trusted
):
    from demo.server.council import CouncilClient
    from scripts.generate_dev_mtls_pki import generate

    origin, pki, requests = council_mtls_listener
    ca = pki / "ca.crt"
    if not trusted:
        other = tmp_path / "other-ca"
        generate(other)
        ca = other / "ca.crt"
    monkeypatch.setenv("NOMOS_COUNCIL_TLS_ENABLED", "true")
    monkeypatch.setenv("NOMOS_COUNCIL_TLS_CA_FILE", str(ca))
    monkeypatch.setenv("NOMOS_COUNCIL_TLS_CERT_FILE", str(pki / "demo.crt"))
    monkeypatch.setenv("NOMOS_COUNCIL_TLS_KEY_FILE", str(pki / "demo.key"))

    async with CouncilClient(f"{origin}/mcp") as client:
        if not trusted:
            with pytest.raises(RuntimeError, match="CERTIFICATE_VERIFY_FAILED"):
                await client.authorize("agent", "fixture-demo-account", {"command": "echo demo"})
            assert not requests
            return
        await client.authorize("agent", "fixture-demo-account", {"command": "echo demo"})

    assert len(requests) == 3
    assert all(bearer == "Bearer fixture-demo-account" for _, bearer, _ in requests)
    assert all(peer for _, _, peer in requests)
    (call,) = [body for body, _, _ in requests if body["method"] == "tools/call"]
    assert call["params"]["name"] == "council_authorize"


@pytest.mark.asyncio
async def test_grpc_bridge_forwards_account_bearer_over_mutual_tls(council_mtls_listener):
    import grpc

    from nomos.grpc.mcp_client import StreamableHttpMCPClient
    from nomos.grpc.server import CouncilGrpcProxy
    from nomos.grpc.v1 import council_pb2, council_pb2_grpc
    from nomos_runtime import ClientTLSConfig, ServerTLSConfig

    origin, pki, requests = council_mtls_listener

    def client_tls(identity: str) -> ClientTLSConfig:
        return ClientTLSConfig(
            enabled=True,
            ca_file=str(pki / "ca.crt"),
            cert_file=str(pki / f"{identity}.crt"),
            key_file=str(pki / f"{identity}.key"),
        )

    listener_tls = ServerTLSConfig(
        enabled=True,
        cert_file=str(pki / "council-grpc.crt"),
        key_file=str(pki / "council-grpc.key"),
        client_ca_file=str(pki / "ca.crt"),
    )
    url = f"{origin}/mcp"
    server = grpc.aio.server()
    async with StreamableHttpMCPClient(url, tls=client_tls("council-grpc")) as upstream:
        council_pb2_grpc.add_CouncilProxyServicer_to_server(
            CouncilGrpcProxy(upstream, mcp_url=url), server
        )
        port = server.add_secure_port("127.0.0.1:0", listener_tls.grpc_server_credentials())
        await server.start()
        try:
            async with grpc.aio.secure_channel(
                f"localhost:{port}", client_tls("admin").grpc_channel_credentials()
            ) as channel:
                stub = council_pb2_grpc.CouncilProxyStub(channel)
                result = await stub.GetPublicKey(
                    council_pb2.CouncilToolRequest(),
                    metadata=(("authorization", "Bearer fixture-bridge-account"),),
                    timeout=10,
                )
        finally:
            await server.stop(0)

    assert result.tool_name == "council_get_public_key"
    assert all(bearer == "Bearer fixture-bridge-account" for _, bearer, _ in requests)
    assert all(peer for _, _, peer in requests)
    (call,) = [body for body, _, _ in requests if body["method"] == "tools/call"]
    assert call["params"] == {"name": "council_get_public_key", "arguments": {}}


@pytest.mark.asyncio
async def test_ladder_opens_real_mcp_session_over_mutual_tls(monkeypatch, council_mtls_listener):
    from mcp import ClientSession

    from scripts.qa.ladder_probe import call, council_stream

    origin, pki, requests = council_mtls_listener
    monkeypatch.setenv("COUNCIL_MCP_TLS_ENABLED", "true")
    monkeypatch.setenv("COUNCIL_MCP_TLS_CA_FILE", str(pki / "ca.crt"))
    monkeypatch.setenv("COUNCIL_MCP_TLS_CERT_FILE", str(pki / "assurance-reader.crt"))
    monkeypatch.setenv("COUNCIL_MCP_TLS_KEY_FILE", str(pki / "assurance-reader.key"))
    async with (
        council_stream(f"{origin}/mcp", "fixture-ladder-agent") as (read, write, _),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        await session.list_tools()
        async with (
            council_stream(f"{origin}/mcp", "fixture-ladder-reader") as (reader, writer, _),
            ClientSession(reader, writer) as ledger_session,
        ):
            await ledger_session.initialize()
            result = await call(ledger_session, "council_ledger_page", {"limit": 1})
    assert result == {"council_id": "test", "entries": []}
    assert [bearer for body, bearer, _ in requests if body["method"] == "initialize"] == [
        "Bearer fixture-ladder-agent",
        "Bearer fixture-ladder-reader",
    ]
    assert all(peer for _, _, peer in requests)
    (ledger_call,) = [
        (body, bearer) for body, bearer, _ in requests if body["method"] == "tools/call"
    ]
    assert ledger_call[1] == "Bearer fixture-ladder-reader"
    assert ledger_call[0]["params"]["arguments"] == {"limit": 1}


@pytest.mark.parametrize("client_certificate", [True, False])
def test_assurance_validator_cli_uses_council_tls_configuration(
    tmp_path, monkeypatch, council_mtls_listener, client_certificate
):
    import json
    import ssl
    import sys
    import time

    import httpx

    from scripts import assurance_live_council_tests as validator

    origin, pki, requests = council_mtls_listener
    values = {
        "NOMOS_MCP_URL": f"{origin}/mcp",
        "NOMOS_EXECUTOR_URL": "http://executor.test",
        "NOMOS_AGENT_ID": "fixture-agent",
        "NOMOS_AUTH_TOKEN": "fixture-worker",
        "NOMOS_LEDGER_READ_TOKEN": "fixture-reader",
        "NOMOS_COUNCIL_ID": "test",
        "COUNCIL_MCP_TLS_ENABLED": "true",
        "COUNCIL_MCP_TLS_CA_FILE": str(pki / "ca.crt"),
        "COUNCIL_MCP_TLS_CERT_FILE": str(pki / "assurance-reader.crt")
        if client_certificate
        else "",
        "COUNCIL_MCP_TLS_KEY_FILE": str(pki / "assurance-reader.key") if client_certificate else "",
    }
    env = tmp_path / "validator.env"
    env.write_text("\n".join(f"{key}={value}" for key, value in values.items()) + "\n")
    trust = tmp_path / "trust.json"
    trust.write_text(
        json.dumps(
            {
                "trust": {
                    "valid_until": time.time() + 60,
                    "council_public_key_hex": "00" * 32,
                    "executors": {"fixture": ["public-key"]},
                }
            }
        )
    )
    output = tmp_path / "report.json"
    monkeypatch.setattr(
        sys,
        "argv",
        ["validator", "--env-file", str(env), "--trust-file", str(trust), "--output", str(output)],
    )

    async def check_ledger(config, _run_id, *, client, council_client):
        assert client is not council_client
        council = validator.Council(config, council_client)
        if not client_certificate:
            # Depending on when the TLS alert arrives, HTTPX may propagate
            # the SSL error directly instead of wrapping it.
            with pytest.raises((httpx.TransportError, ssl.SSLError)):
                await council.call("council_ledger_page", {"limit": 1})
            return {"passed": False}
        result = await council.call("council_ledger_page", {"limit": 1})
        assert result == {"council_id": "test", "entries": []}
        return {"passed": True}

    monkeypatch.setattr(validator, "run", check_ledger)
    with pytest.raises(SystemExit) as result:
        validator.main()
    assert result.value.code == (0 if client_certificate else 1)
    assert json.loads(output.read_text()) == {"passed": client_certificate}
    if client_certificate:
        assert all(bearer == "Bearer fixture-reader" and peer for _, bearer, peer in requests)
        assert "auth_token" not in requests[-1][0]["params"]["arguments"]
    else:
        assert requests == []
