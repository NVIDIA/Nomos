# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Owned exact-offer authority regressions. Independent QA is separate."""

import dataclasses
import hashlib
import json

import pytest
from test_native_codex import binding as binding
from test_native_codex import launch as launch
from test_native_core import fixture as fixture

from nemo_relay_nomos import native_contracts as c
from nemo_relay_nomos.native_codex import codex_capabilities, codex_configuration
from nemo_relay_nomos.native_core import NativeCore
from nemo_relay_nomos.native_rpc import _record
from nemo_relay_nomos.wire import canonical
from nemo_relay_nomos.worker import _worker_policy


def offer():
    return c.ExcludedToolOffer("openai_responses", "apply_patch", "ab" * 32)


def policy(exclusions=()):
    return c.RelayPolicy(("guarded",), (), ("guarded",), True, ("openai_responses",), exclusions)


def test_owned_exclusion_record_and_policy_snapshot():
    records = [offer()]
    held = policy(records)
    records.clear()
    assert held.excluded_offers == (offer(),)
    assert "ExcludedToolOffer" in c.__all__
    with pytest.raises(dataclasses.FrozenInstanceError):
        offer().name = "changed"


def test_legacy_and_new_strict_decoding():
    raw = {
        "guarded_tools": ["guarded"],
        "control_tools": [],
        "supported_tools": ["guarded"],
        "evidence_enabled": True,
        "allowed_apis": ["openai_responses"],
    }
    assert _worker_policy(raw).excluded_offers == ()
    assert _record(c.RelayPolicy, raw).excluded_offers == ()
    raw["excluded_offers"] = [dataclasses.asdict(offer())]
    assert _worker_policy(raw).excluded_offers == (offer(),)
    assert _record(c.RelayPolicy, raw).excluded_offers == (offer(),)


@pytest.mark.parametrize("mutation", ["api", "name", "digest", "duplicate", "overlap", "extra", "capacity"])
def test_worker_policy_refuses_exclusion_drift(mutation):
    raw = json.loads(json.dumps(dataclasses.asdict(policy((offer(),)))))
    row = raw["excluded_offers"][0]
    if mutation == "api":
        row["api"] = "openai_chat"
    if mutation == "name":
        row["name"] = " "
    if mutation == "digest":
        row["definition_sha256"] = "A" * 64
    if mutation == "duplicate":
        raw["excluded_offers"] *= 2
    if mutation == "overlap":
        row["name"] = "guarded"
    if mutation == "extra":
        row["other"] = True
    if mutation == "capacity":
        raw["excluded_offers"] = [dict(row, name=f"x{i}") for i in range(17)]
    with pytest.raises(c.NativeError):
        _worker_policy(raw)


@pytest.mark.parametrize(
    "mutation",
    [None, "profile", "provider_overlap", "native_overlap", "duplicate", "capacity", "api", "digest"],
)
def test_broker_settings_exclusion_authority(fixture, mutation):
    f = fixture
    tool_binding = dataclasses.replace(f["settings"].tool_bindings[0], native_name="native_alias")
    rows = (offer(),)
    profile = "native-codex-0.166-cooperative-v1"
    if mutation == "profile":
        profile = f["settings"].profile
    if mutation == "provider_overlap":
        rows = (dataclasses.replace(offer(), name=tool_binding.provider_name),)
    if mutation == "native_overlap":
        rows = (dataclasses.replace(offer(), name=tool_binding.native_name),)
    if mutation == "duplicate":
        rows = (offer(), offer())
    if mutation == "capacity":
        rows = tuple(dataclasses.replace(offer(), name=f"x{i}") for i in range(17))
    if mutation == "api":
        rows = (dataclasses.replace(offer(), api="openai_chat"),)
    if mutation == "digest":
        rows = (dataclasses.replace(offer(), definition_sha256="not a digest"),)
    settings = dataclasses.replace(
        f["settings"], profile=profile, tool_bindings=(tool_binding,), excluded_offers=rows
    )

    def build():
        return NativeCore(
            settings, f["store"], f["council"], f["signer"], lambda: f["now"][0], lambda: "id", ()
        )

    if mutation is None:
        assert build()._s.excluded_offers == rows
    else:
        with pytest.raises(c.NativeError):
            build()


@pytest.mark.parametrize(
    "mutation",
    [None, "missing_list", "missing_digest", "wrong_digest", "empty", "overlap", "profile", "extra"],
)
def test_codex_metadata_pairs_and_exact_digest(launch, mutation):
    content = dict(launch.config.content)
    rows = [dataclasses.asdict(dataclasses.replace(offer(), name="µ-goal"))]
    content["excluded_offers"] = rows
    content["excluded_offers_sha256"] = hashlib.sha256(canonical(rows)).hexdigest()
    if mutation == "missing_list":
        content.pop("excluded_offers")
    if mutation == "missing_digest":
        content.pop("excluded_offers_sha256")
    if mutation == "wrong_digest":
        content["excluded_offers_sha256"] = "00" * 32
    if mutation == "empty":
        content["excluded_offers"] = []
        content["excluded_offers_sha256"] = hashlib.sha256(canonical([])).hexdigest()
    if mutation == "overlap":
        content["excluded_offers"][0]["name"] = launch.binding.supported_tools[0]
        content["excluded_offers_sha256"] = hashlib.sha256(canonical(content["excluded_offers"])).hexdigest()
    if mutation == "profile":
        content["profile"] = "native-claude-2.1.318-cooperative-v1"
    if mutation == "extra":
        content["excluded_offers"][0]["extra"] = True
        content["excluded_offers_sha256"] = hashlib.sha256(canonical(rows)).hexdigest()
    digest = hashlib.sha256(
        json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    ).hexdigest()
    spec = dataclasses.replace(
        launch,
        config=dataclasses.replace(launch.config, content=content, sha256=digest),
        isolation=dataclasses.replace(launch.isolation, config_sha256=digest),
        binding=dataclasses.replace(launch.binding, effective_config_sha256=digest),
    )
    if mutation is None:
        assert (
            codex_capabilities(spec.runtime, spec.config, spec.isolation).predicates["managed_relay_capture"]
            == "verified"
        )
        output = codex_configuration(spec)
        native_toml = next(v for k, v in output.files.items() if k.endswith("config.toml"))
        assert "excluded_offers" not in native_toml
    else:
        with pytest.raises(c.NativeError):
            codex_configuration(spec)


@pytest.mark.parametrize("legacy", [True, False])
def test_broker_settings_exact_record_decoder_legacy_default(fixture, legacy):
    raw = json.loads(json.dumps(dataclasses.asdict(fixture["settings"])))
    if legacy:
        raw.pop("excluded_offers")
    else:
        raw["excluded_offers"] = [dataclasses.asdict(offer())]
    decoded = _record(c.NativeSettings, raw)
    assert decoded.excluded_offers == (() if legacy else (offer(),))
    raw["unexpected"] = True
    with pytest.raises(c.NativeError):
        _record(c.NativeSettings, raw)
