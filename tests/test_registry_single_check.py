# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""A route checks current config once without weakening reload or lease safety."""

import asyncio
from typing import ClassVar

import pytest
import yaml

import nomos.service.registry as registry_module
from nomos.config.settings import load_council_catalog
from nomos.service.registry import CouncilRegistry
from nomos.service.schemas import AuthorizeInput, ProposeIntentInput
from tests.test_council_registry import _write_catalog


class FakeService:
    """Minimal CouncilService stand-in for stat-gated registry reload tests."""

    auth_available = True
    instances: ClassVar[list] = []
    init_release = None
    init_entered = None

    def __init__(self, settings, limiter_pool=None):
        self.settings = settings
        self.closed = asyncio.Event()
        self.initialized = False
        type(self).instances.append(self)

    async def init_redis(self):
        if len(type(self).instances) == 1 and type(self).init_release is not None:
            type(self).init_entered.set()
            await type(self).init_release.wait()
        self.initialized = True

    async def aclose(self):
        self.closed.set()


@pytest.fixture
def registry(tmp_path, monkeypatch):
    FakeService.instances = []
    FakeService.init_release = FakeService.init_entered = None
    monkeypatch.setattr("nomos.service.registry.CouncilService", FakeService)
    path = _write_catalog(tmp_path)
    return CouncilRegistry(load_council_catalog(str(path)), path)


def _change(registry):
    path = registry._catalog_path
    data = yaml.safe_load(path.read_text())
    data["shared"]["metadata"] = {"changed": True}
    path.write_text(yaml.safe_dump(data))


def _request(authorize):
    common = dict(
        agent_id="agent",
        council_id="council-a",
        description="Read workspace for test",
        target_resource="/workspace",
        justification="single-check test",
    )
    return (
        AuthorizeInput(**common, command="pwd", working_directory="/workspace")
        if authorize
        else ProposeIntentInput(**common)
    )


async def select(registry, operation):
    if operation == "get":
        return await registry.get("council-a")
    method = getattr(registry, "service_for_" + operation)
    service, normalized = await method(_request(operation == "authorize"))
    assert normalized.council_id == "council-a"
    return service


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["get", "authorize", "propose"])
async def test_one_stat_check_per_routed_selection(registry, monkeypatch, operation):
    original_stat = registry_module._stat_signature
    original_read = registry_module._read_candidate_state
    stat_calls = []
    read_calls = []

    def counted_stat(path, ref_paths=()):
        stat_calls.append((path, ref_paths))
        return original_stat(path, ref_paths)

    def counted_read(path, *, strict_yaml=False):
        read_calls.append(path)
        return original_read(path, strict_yaml=strict_yaml)

    monkeypatch.setattr(registry_module, "_stat_signature", counted_stat)
    monkeypatch.setattr(registry_module, "_read_candidate_state", counted_read)
    async with registry.request_scope():
        first = await select(registry, operation)
        assert stat_calls == [(registry._catalog_path, registry._ref_paths)]
        assert read_calls == []
        assert registry._lease_counts[first] == 1
        stat_calls.clear()
        assert await select(registry, operation) is first
        assert stat_calls == [(registry._catalog_path, registry._ref_paths)]
        assert read_calls == []
    await registry.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["authorize", "propose"])
async def test_changed_and_invalid_catalog_are_observed_on_next_route(registry, operation):
    async with registry.request_scope():
        old = await select(registry, operation)
        _change(registry)
        current = await select(registry, operation)
        assert current is not old
        assert current.settings.metadata == {"changed": True}
        assert not old.closed.is_set()
        good = registry._catalog_path.read_text()
        generation = registry._generation
        registry._catalog_path.write_text("councils: [")
        with pytest.raises(yaml.YAMLError):
            await select(registry, operation)
        assert registry._generation == generation
        assert registry._services["council-a"] is current
        registry._catalog_path.write_text(good)
        assert await select(registry, operation) is current
    await registry.aclose()
    assert old.closed.is_set() and current.closed.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["authorize", "propose"])
async def test_reload_during_initialization_selects_new_generation(registry, operation):
    FakeService.init_release = asyncio.Event()
    FakeService.init_entered = asyncio.Event()

    async def scoped_select():
        async with registry.request_scope():
            return await select(registry, operation)

    delayed = asyncio.create_task(scoped_select())
    await FakeService.init_entered.wait()
    old = FakeService.instances[0]
    _change(registry)
    current = await scoped_select()
    assert current is not old and current.settings.metadata == {"changed": True}
    assert not old.closed.is_set()
    FakeService.init_release.set()
    assert await delayed is current
    await asyncio.wait_for(old.closed.wait(), 1)
    assert registry._services["council-a"] is current
    await registry.aclose()
