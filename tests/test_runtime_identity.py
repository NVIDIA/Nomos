# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from urllib.parse import urlunsplit

import pytest

from nomos.config.settings import CouncilSettings
from nomos.service.runtime_identity import _source_digest, runtime_identity


def test_source_digest_requires_complete_readable_packages(tmp_path):
    for package in ("nomos", "nomos_runtime"):
        (tmp_path / package).mkdir()
        (tmp_path / package / "__init__.py").touch()
    package_root = tmp_path / "trusted_executor_contract"
    with pytest.raises(RuntimeError, match="trusted_executor_contract"):
        _source_digest(tmp_path)
    package_root.mkdir()
    with pytest.raises(RuntimeError, match="Incomplete Python package"):
        _source_digest(tmp_path)
    (package_root / "__init__.py").touch()
    original = _source_digest(tmp_path)
    (package_root / "module.py").symlink_to(tmp_path / "missing")
    with pytest.raises(RuntimeError, match="trusted_executor_contract"):
        _source_digest(tmp_path)
    (tmp_path / "missing").write_text("value = 1")
    assert _source_digest(tmp_path) != original


def test_configuration_identity_distinguishes_tool_catalogs_and_endpoint_paths():
    config = CouncilSettings(llm_backends={}, members=[])
    original = runtime_identity(config)
    config.tools = ()
    assert runtime_identity(config).configuration_digest != original.configuration_digest
    config.opa.url = "https://policy.example/team-a"
    first = runtime_identity(config)
    config.opa.url = "https://policy.example/team-b"
    second = runtime_identity(config)
    assert first.configuration_digest != second.configuration_digest
    config.opa.url = urlunsplit(
        ("https", "user:fixture@policy.example", "/team-b", "token=fixture", "private")
    )
    assert runtime_identity(config) == second


def test_configuration_identity_excludes_credentials_and_tracks_screening_endpoint():
    config = CouncilSettings(
        members=[],
        llm_backends={
            "fixture": {
                "model": "offline",
                "provider": "nv_inference",
                "base_url": "https://backend.example/v1",
            }
        },
    )
    original = runtime_identity(config)
    assert runtime_identity(config.model_copy(deep=True)) == original

    backend = config.llm_backends["fixture"]
    backend.api_key = backend.model
    backend.base_url = urlunsplit(("https", "user:fixture@backend.example", "/v1", "", ""))
    assert runtime_identity(config) == original
    config.system_one.base_url = "https://screening.example/v1"
    assert runtime_identity(config).configuration_digest != original.configuration_digest


def test_configuration_identity_tracks_member_prompt_order():
    config = CouncilSettings(
        members=[
            {
                "id": "reviewer",
                "backend": "fixture",
                "evaluation_criteria": {
                    "relevance": "Review scope",
                    "certainty": "Review evidence",
                },
            }
        ],
        llm_backends={"fixture": {"model": "offline", "provider": "nv_inference"}},
    )
    identity = runtime_identity(config)
    member = config.members[0]
    criteria = member.evaluation_criteria
    member.evaluation_criteria = dict(reversed(list(criteria.items())))
    assert runtime_identity(config).configuration_digest != identity.configuration_digest
