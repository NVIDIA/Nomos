# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from nomos.config.settings import CouncilSettings
from nomos.service.runtime_identity import runtime_identity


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
    config.opa.url = "https://user:fixture-password@policy.example/team-b?secret=fixture#private"
    assert runtime_identity(config) == second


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
