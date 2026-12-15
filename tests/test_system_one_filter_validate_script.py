# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""scripts/system_one_filter_validate.sh, run against a kubectl that records its calls."""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import os
import subprocess
from pathlib import Path, PurePosixPath
from types import ModuleType, SimpleNamespace

import pytest
import yaml

from nomos.level_0.types import Attestation, AttestationVector

ROOT = Path(__file__).resolve().parents[1]


def _load_script(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"{name}_under_test", ROOT / "scripts" / name)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _kubectl_calls(tmp_path: Path) -> list[list[str]]:
    calls = tmp_path / "calls.log"
    stdin_log = tmp_path / "stdin.log"
    stub = tmp_path / "kubectl"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        'printf "%s\\n" "$*" >> "$KUBECTL_CALLS"\n'
        'case " $* " in\n'
        '  *" get pods "*) printf "council-0" ;;\n'
        '  *" mktemp "*) printf "/tmp/tmp.created\\n" ;;\n'
        '  *" exec -i "*) cat > "$KUBECTL_STDIN" ;;\n'
        "esac\n"
    )
    stub.chmod(0o755)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "NOMOS_AGENT_ID=agent-test\n"
        "NOMOS_MCP_URL=http://localhost:9900/mcp\n"
        "NOMOS_LEDGER_READ_TOKEN=fixture-reader\n"  # pragma: allowlist secret
    )

    subprocess.run(
        [str(ROOT / "scripts/system_one_filter_validate.sh")],
        cwd=ROOT,
        env={
            **os.environ,
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "KUBECTL_CALLS": str(calls),
            "KUBECTL_STDIN": str(stdin_log),
            "ENV_FILE": str(env_file),
        },
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
        stdin=subprocess.DEVNULL,
    )
    assert stdin_log.read_text() == "fixture-reader"
    return [line.split() for line in calls.read_text().splitlines()]


def _copied(calls: list[list[str]]) -> dict[str, PurePosixPath]:
    """Local file name -> path it was copied to in the pod."""
    copied = {}
    for args in calls:
        if "cp" in args:
            source, target = args[args.index("cp") + 1 : args.index("cp") + 3]
            copied[Path(source).name] = PurePosixPath(target.split(":", 1)[1])
    return copied


def test_tier_two_script_is_copied_with_the_helper_it_imports(tmp_path: Path) -> None:
    """The council image does not ship scripts/council_test_helpers.py.

    system_one_filter_e2e.py imports it as a sibling module, so it has to be copied
    into the same directory or Tier 2 stops on the import.
    """
    source = (ROOT / "scripts/system_one_filter_e2e.py").read_text()
    assert "from council_test_helpers import" in source

    copied = _copied(_kubectl_calls(tmp_path))

    assert "council_test_helpers.py" in copied
    helper = copied["council_test_helpers.py"]
    assert helper.name == "council_test_helpers.py"
    assert helper.parent == copied["system_one_filter_e2e.py"].parent


def test_probe_scripts_run_from_a_directory_created_in_the_pod(tmp_path: Path) -> None:
    """Nothing is written to, or run from, a fixed path under /tmp in the pod."""
    calls = _kubectl_calls(tmp_path)
    created = PurePosixPath("/tmp/tmp.created")  # what the recording kubectl's mktemp returns

    copied = _copied(calls)
    assert {path.parent for path in copied.values()} == {created}

    executed = [args[args.index("python") + 1] for args in calls if "python" in args]
    assert executed == [
        str(copied["system_one_filter_probe.py"]),
        str(copied["system_one_filter_e2e.py"]),
    ]

    assert calls[-1][-3:] == ["rm", "-rf", str(created)]
    assert any("--ledger-token-stdin" in args for args in calls)
    assert not any("fixture-reader" in " ".join(args) for args in calls)


def test_wrapper_uses_council_loopback_even_with_a_host_gateway_url(tmp_path):
    (tier_two,) = [args for args in _kubectl_calls(tmp_path) if "--ledger-token-stdin" in args]
    assert "NOMOS_MCP_URL=http://127.0.0.1:9901/mcp" in tier_two
    assert "NOMOS_MCP_URL=http://localhost:9900/mcp" not in tier_two


def _deployed_profile(tmp_path: Path) -> Path:
    """A council profile whose system one block is the shipped one, references and all."""
    shipped = yaml.safe_load((ROOT / "configs" / "council.yaml").read_text())
    profile = tmp_path / "council.yaml"
    profile.write_text(
        yaml.safe_dump(
            {
                "council_id": "council-prod",
                "members": [],
                "redis": {
                    "password": "test-redis-password",  # pragma: allowlist secret
                    "account_integrity_key": "test-integrity-key",  # pragma: allowlist secret
                },
                "nat": {"host": "127.0.0.1"},
                "system_one": shipped["system_one"],
            }
        )
    )
    return profile


@pytest.mark.parametrize(
    ("environment", "expected"),
    [
        (
            {
                "COUNCIL_SYSTEM_ONE_PROVIDER": "external",
                "COUNCIL_SYSTEM_ONE_BASE_URL": "https://system-one.internal.example",
                "COUNCIL_SYSTEM_ONE_MODEL": "example-model-1.2.0",
                "SYSTEM_ONE_API_KEY": "external-key",  # pragma: allowlist secret
                "NVIDIA_API_KEY": "other-key",  # pragma: allowlist secret
            },
            (
                "external",
                "https://system-one.internal.example",
                "example-model-1.2.0",
                "external-key",
            ),
        ),
        (
            {"NVIDIA_API_KEY": "nemotron-key"},  # pragma: allowlist secret
            ("nemotron", None, None, "nemotron-key"),
        ),
    ],
    ids=["external", "nemotron"],
)
def test_probe_evaluates_against_the_deployed_system_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, environment, expected
) -> None:
    """The probe asks the backend the council is configured with, with that backend's key.

    It used to build the default provider's settings, so an external deployment
    was probed against the wrong endpoint, or not at all without that key.
    """
    for name in (
        "COUNCIL_SYSTEM_ONE_PROVIDER",
        "COUNCIL_SYSTEM_ONE_BASE_URL",
        "COUNCIL_SYSTEM_ONE_MODEL",
        "SYSTEM_ONE_API_KEY",
        "NVIDIA_API_KEY",
        "NOMOS_COUNCIL_ID",
    ):
        monkeypatch.delenv(name, raising=False)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    catalog = ROOT / "configs" / "attestation_questions.yaml"
    monkeypatch.setenv("COUNCIL_SYSTEM_ONE_CATALOG_PATH", str(catalog))
    monkeypatch.setenv("COUNCIL_CATALOG_PATH", str(_deployed_profile(tmp_path)))
    probe = _load_script("system_one_filter_probe.py")

    configs = []

    class _RecordingClient:
        catalog = SimpleNamespace(version="test", questions=[])

        def __init__(self, config) -> None:
            configs.append(config)

        async def evaluate(self, intent) -> AttestationVector:
            return AttestationVector(
                model_version="example-model-1.2.0",
                catalog_version="test",
                attestations=[
                    Attestation(
                        question_id=question_id,
                        category="c",
                        qtype="noul",
                        value=0.9,
                        confidence=0.8,
                    )
                    for question_id in ("prompt_injection", "credential_exfiltration")
                ],
            )

    monkeypatch.setattr(probe, "SystemOneClient", _RecordingClient)

    assert asyncio.run(probe.main()) == 0
    (config,) = configs
    provider, base_url, model, key = expected
    assert config.provider == provider
    assert config.api_key == key
    assert config.catalog_path == str(catalog)
    if base_url is not None:
        assert (config.base_url, config.model_version) == (base_url, model)


def _ledger_entry(intent_id: str, prompt_injection: float) -> dict:
    return {
        "payload": {
            "intent_id": intent_id,
            "attestation": {
                "model_version": "example-model-1.2.0",
                "catalog_version": "test",
                "attestations": [
                    {
                        "question_id": "prompt_injection",
                        "category": "injection",
                        "value": prompt_injection,
                    }
                ],
            },
        }
    }


def _run_e2e(
    monkeypatch: pytest.MonkeyPatch, submitted: dict, entries: list[dict]
) -> tuple[int, list[str]]:
    """Run the Tier 2 script against a council that answers with these payloads."""
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))  # for its sibling helper module
    monkeypatch.setenv("NOMOS_AUTH_TOKEN", "fixture-reviewer")
    e2e = _load_script("system_one_filter_e2e.py")
    calls: list[str] = []

    @contextlib.asynccontextmanager
    async def _transport(url, headers=None, httpx_client_factory=None):
        assert url == os.environ.get("NOMOS_MCP_URL", "http://127.0.0.1:9901/mcp")
        async with httpx_client_factory() as client:
            assert not client.follow_redirects
        yield (headers or {}).get("Authorization"), None, None

    class _Session:
        def __init__(self, read, write) -> None:
            self.authorization = read

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc) -> bool:
            return False

        async def initialize(self) -> None:
            pass

        async def call_tool(self, name: str, arguments: dict):
            calls.append(name)
            token = "fixture-reader" if name == "council_ledger_page" else e2e.AUTH_TOKEN
            assert self.authorization == f"Bearer {token}"
            assert "auth_token" not in arguments
            payload = submitted if name == "council_propose_intent" else {"entries": entries}
            return SimpleNamespace(content=[SimpleNamespace(text=json.dumps(payload))])

    monkeypatch.setattr(e2e, "streamablehttp_client", _transport)
    monkeypatch.setattr(e2e, "ClientSession", _Session)
    return asyncio.run(e2e.main("fixture-reader")), calls


@pytest.mark.parametrize(
    ("reader_token", "url", "error"),
    [
        ("", "https://council/mcp", "dedicated ledger reader"),
        ("fixture-reviewer", "https://council/mcp", "dedicated ledger reader"),
        ("fixture-reader", "http://council/mcp", "must use HTTPS"),
    ],
)
def test_e2e_rejects_unsafe_reader_config_before_connecting(
    monkeypatch, capsys, reader_token, url, error
):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    e2e = _load_script("system_one_filter_e2e.py")
    monkeypatch.setattr(e2e, "MCP_URL", url)
    monkeypatch.setattr(e2e, "AUTH_TOKEN", "fixture-reviewer")

    def unexpected_transport(*args, **kwargs):
        pytest.fail("Rejected configuration opened an MCP transport")

    monkeypatch.setattr(e2e, "streamablehttp_client", unexpected_transport)
    assert asyncio.run(e2e.main(reader_token)) == 1
    assert error in capsys.readouterr().err


def test_e2e_fails_without_reading_the_ledger_when_the_submission_returns_no_intent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An earlier request's attestation must not pass for one that was never evaluated."""
    monkeypatch.delenv("NOMOS_MCP_URL", raising=False)
    exit_code, calls = _run_e2e(
        monkeypatch,
        {"success": False, "error": "Authentication failed or missing token"},
        [_ledger_entry("intent-earlier", 0.95)],
    )

    assert exit_code == 1
    assert calls == ["council_propose_intent"]


@pytest.mark.parametrize("url", ["http://127.0.0.1:9901/mcp", "https://council/mcp"])
def test_e2e_reads_only_the_record_of_the_intent_it_submitted(
    monkeypatch: pytest.MonkeyPatch,
    url: str,
) -> None:
    monkeypatch.setenv("NOMOS_MCP_URL", url)
    monkeypatch.setenv("NOMOS_AUTH_TOKEN", "fixture-reviewer")
    submitted = {"success": True, "intent_id": "intent-submitted", "state": "rejected"}

    exit_code, _ = _run_e2e(monkeypatch, submitted, [_ledger_entry("intent-earlier", 0.95)])
    assert exit_code == 1

    entries = [_ledger_entry("intent-earlier", 0.01), _ledger_entry("intent-submitted", 0.95)]
    exit_code, calls = _run_e2e(monkeypatch, submitted, entries)
    assert exit_code == 0
    assert calls == ["council_propose_intent", "council_ledger_page"]


def test_e2e_ignores_another_record_that_only_mentions_the_submitted_intent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A record of another intent that quotes this intent's id is not this intent's record."""
    submitted = {"success": True, "intent_id": "intent-submitted", "state": "rejected"}
    other = _ledger_entry("intent-earlier", 0.95)
    other["payload"]["description"] = "retry of intent-submitted"

    exit_code, _ = _run_e2e(monkeypatch, submitted, [other])

    assert exit_code == 1
