# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
import multiprocessing
from threading import BrokenBarrierError
from unittest.mock import patch

import pytest
import yaml
from mcp import types
from mcp.server.lowlevel import Server

from nomos.config import council_catalog_store as catalog_store
from nomos.config.council_catalog_store import CouncilCatalogStore, CouncilCatalogStoreError
from nomos.config.settings import load_council_catalog
from nomos.mcp_server.tools import register_server_handlers
from nomos.service.management import authorize_management_call
from nomos.service.registry import CouncilRegistry
from nomos.service.schemas import ProposeIntentInput


def _minimal_profile(council_id: str = "template-council") -> dict:
    return {
        "council_id": council_id,
        "require_auth": False,
        "require_council_membership": True,
        "llm_backends": {},
        "members": [],
        "opa": {"enabled": False},
        "council_key_path": "",
        "ledger_path": "",
        "redis": {"host": ""},
        "storage": {"mode": "redis"},
    }


def _write_store(tmp_path, monkeypatch) -> CouncilCatalogStore:
    catalog_path = tmp_path / "catalog.yaml"
    template_path = tmp_path / "template.yaml"
    template_path.write_text(yaml.safe_dump(_minimal_profile("council-a")))
    catalog_path.write_text(
        yaml.safe_dump(
            {
                "default_council_id": "council-a",
                "councils": {"council-a": {"config_file": "template.yaml"}},
            }
        )
    )
    monkeypatch.setitem(catalog_store.TEMPLATE_CONFIGS, "test-template", str(template_path))
    monkeypatch.setenv("COUNCIL_DYNAMIC_LEDGER_DIR", str(tmp_path / "ledger"))
    return CouncilCatalogStore(catalog_path=catalog_path, profile_dir=tmp_path / "councils")


def test_catalog_store_creates_disabled_council_from_template(tmp_path, monkeypatch):
    store = _write_store(tmp_path, monkeypatch)

    settings = store.create_council(
        "council-b",
        template="test-template",
        description="Customer workflow council",
        use_case="Review generated traces",
    )

    assert settings.council_id == "council-b"
    assert settings.enabled is False
    assert settings.require_auth is True
    assert settings.require_council_membership is True
    assert settings.ledger_path == str(tmp_path / "ledger" / "council-b-ledger.jsonl")
    assert settings.metadata["template"] == "test-template"

    catalog = load_council_catalog(str(store.catalog_path))
    assert sorted(catalog.councils) == ["council-a", "council-b"]
    assert catalog.get("council-b").enabled is False


def test_catalog_store_rejects_unsafe_council_ids(tmp_path, monkeypatch):
    store = _write_store(tmp_path, monkeypatch)

    with pytest.raises(CouncilCatalogStoreError, match="council_id"):
        store.create_council("../prod", template="test-template")


def test_catalog_store_updates_council_from_profile_file(tmp_path, monkeypatch):
    store = _write_store(tmp_path, monkeypatch)
    profile_path = tmp_path / "replacement.yaml"
    replacement = _minimal_profile("ignored-id")
    replacement["enabled"] = True
    replacement["metadata"] = {"owner": "alpha"}
    profile_path.write_text(yaml.safe_dump(replacement))

    settings = store.update_council_from_file("customer-git", profile_path)

    assert settings.council_id == "customer-git"
    assert settings.enabled is True
    assert settings.metadata["owner"] == "alpha"
    assert settings.metadata["source_file"] == str(profile_path)
    catalog = load_council_catalog(str(store.catalog_path))
    assert catalog.get("customer-git").council_id == "customer-git"


def test_catalog_store_updates_council_from_profile_mapping(tmp_path, monkeypatch):
    store = _write_store(tmp_path, monkeypatch)
    replacement = _minimal_profile("ignored-id")
    replacement["enabled"] = True
    replacement["metadata"] = {"owner": "alpha"}

    settings = store.update_council_profile("customer-git", replacement, enabled=False)

    assert settings.council_id == "customer-git"
    assert settings.enabled is False
    assert settings.metadata["owner"] == "alpha"
    assert settings.metadata["source"] == "mcp"
    catalog = load_council_catalog(str(store.catalog_path))
    assert catalog.get("customer-git").enabled is False


def test_toggle_leaves_an_aliased_sibling_enabled(tmp_path, monkeypatch):
    store = _write_store(tmp_path, monkeypatch)
    profile = _minimal_profile()
    del profile["council_id"]
    (tmp_path / "template.yaml").write_text(yaml.safe_dump(profile))
    store.catalog_path.write_text(
        "default_council_id: council-a\n"
        "councils:\n"
        "  council-a: &shared {config_file: template.yaml, enabled: true}\n"
        "  council-b: *shared\n"
    )

    assert not store.set_enabled("council-b", False).enabled
    saved = store.load_catalog()
    assert saved.get("council-a").enabled
    assert not saved.get("council-b").enabled


def _disable_in_process(store, council_id, start, snapshots):
    read_catalog = store.load_raw_catalog

    def read_snapshot(_store):
        snapshot = read_catalog()
        # An unlocked second writer can now read the same snapshot. With a
        # transaction lock it must wait until the first writer has committed.
        try:
            snapshots.wait(timeout=1)
        except BrokenBarrierError:
            pass
        return snapshot

    with patch.object(CouncilCatalogStore, "load_raw_catalog", read_snapshot):
        start.wait(timeout=20)
        assert not store.set_enabled(council_id, False).enabled


def test_concurrent_process_toggles_both_persist(tmp_path, monkeypatch):
    store = _write_store(tmp_path, monkeypatch)
    store.create_council("council-b", template="test-template", enabled=True)
    ctx = multiprocessing.get_context("spawn")
    start, snapshots = ctx.Barrier(2), ctx.Barrier(2)
    writers = [
        ctx.Process(target=_disable_in_process, args=(store, council_id, start, snapshots))
        for council_id in ("council-a", "council-b")
    ]
    for writer in writers:
        writer.start()
    try:
        for writer in writers:
            writer.join(timeout=30)
            assert writer.exitcode == 0
    finally:
        for writer in writers:
            if writer.is_alive():
                writer.kill()
                writer.join()

    saved = store.load_catalog()
    assert not saved.get("council-a").enabled
    assert not saved.get("council-b").enabled


def test_invalid_catalog_is_not_committed_by_a_toggle(tmp_path, monkeypatch):
    store = _write_store(tmp_path, monkeypatch)
    raw = store.load_raw_catalog()
    raw["default_council_id"] = "missing"
    store.catalog_path.write_text(yaml.safe_dump(raw))
    before = store.catalog_path.read_bytes()
    with pytest.raises(CouncilCatalogStoreError, match="default_council_id"):
        store.set_enabled("council-a", False)
    assert store.catalog_path.read_bytes() == before


def test_toggle_reports_invalid_referenced_tool_yaml_before_publishing(tmp_path, monkeypatch):
    store = _write_store(tmp_path, monkeypatch)
    profile = tmp_path / "template.yaml"
    profile.write_text("tools: []\ntools: []\n")
    index_before = store.catalog_path.read_bytes()
    profile_before = profile.read_bytes()

    with pytest.raises(
        CouncilCatalogStoreError, match=r"template\.yaml: duplicate YAML mapping key"
    ):
        store.set_enabled("council-a", True)

    assert store.catalog_path.read_bytes() == index_before
    assert profile.read_bytes() == profile_before


def test_stale_catalog_snapshot_cannot_overwrite_a_completed_toggle(tmp_path, monkeypatch):
    store = _write_store(tmp_path, monkeypatch)
    stale = store.load_raw_catalog()
    store.set_enabled("council-a", False)
    with pytest.raises(CouncilCatalogStoreError, match="reload and retry"):
        store.update_council_profile("new-council", _minimal_profile(), raw_catalog=stale)

    assert not store.load_catalog().get("council-a").enabled
    assert not store.profile_path("new-council").exists()


def test_catalog_store_toggles_only_the_selected_inherited_council(tmp_path, monkeypatch):
    store = _write_store(tmp_path, monkeypatch)
    shared = tmp_path / "template.yaml"
    profile = _minimal_profile("council-a")
    profile["members"] = [{"id": "reviewer", "backend": "test"}]
    profile["llm_backends"] = {"test": {"provider": "openai", "model": "test", "api_key": ""}}
    shared.write_text(yaml.safe_dump(profile))
    before = shared.read_bytes()
    raw = store.load_raw_catalog()
    raw["councils"]["council-b"] = {
        "council_id": "council-b",
        "config_file": "template.yaml",
        "member_overrides": [{"id": "reviewer", "priorities": ["derived"]}],
    }
    store.catalog_path.write_text(yaml.safe_dump(raw))

    settings = store.set_enabled("council-b", False)

    assert settings.council_id == "council-b"
    assert settings.enabled is False
    assert settings.members[0].priorities == ["derived"]
    assert not store.load_catalog().get("council-b").enabled
    assert store.load_catalog().get("council-a").enabled
    assert shared.read_bytes() == before
    assert store.set_enabled("council-b", True).enabled
    assert store.load_catalog().get("council-b").enabled


@pytest.mark.parametrize("key", ["member_overrides", "councils"])
def test_catalog_store_rejects_a_profile_the_catalog_cannot_load(tmp_path, monkeypatch, key):
    store = _write_store(tmp_path, monkeypatch)
    profile = {**_minimal_profile("customer-git"), key: {"x": 1} if key == "councils" else []}
    before = store.catalog_path.read_bytes()
    with pytest.raises(CouncilCatalogStoreError, match="config_file"):
        store.update_council_profile("customer-git", profile)
    # Nothing was written, so the shared catalog still loads.
    assert store.catalog_path.read_bytes() == before
    assert not store.profile_path("customer-git").exists()
    assert set(load_council_catalog(str(store.catalog_path)).councils) == {"council-a"}


async def _call_registered_tool(server: Server, name: str, arguments: dict) -> dict:
    handler = server.request_handlers[types.CallToolRequest]
    req = types.CallToolRequest(params=types.CallToolRequestParams(name=name, arguments=arguments))
    result = await handler(req)
    assert not result.root.isError, result.root.content[0].text
    return json.loads(result.root.content[0].text)


@pytest.mark.asyncio
async def test_dynamic_council_mcp_management_tools_list_and_create(tmp_path, monkeypatch):
    monkeypatch.setenv("COUNCIL_STORAGE_MODE", "redis")
    monkeypatch.delenv("COUNCIL_MANAGEMENT_TOKEN", raising=False)
    monkeypatch.delenv("NOMOS_COUNCIL_MANAGEMENT_TOKEN", raising=False)
    monkeypatch.delenv("COUNCIL_MANAGEMENT_ALLOW_UNAUTHENTICATED_READ", raising=False)
    store = _write_store(tmp_path, monkeypatch)
    server = Server("test-dynamic-councils")
    register_server_handlers(server, config_file=str(store.catalog_path))

    listing = await _call_registered_tool(server, "council_list_councils", {})

    assert listing["success"] is True
    assert listing["default_council_id"] == "council-a"
    assert [c["council_id"] for c in listing["councils"]] == ["council-a"]

    blocked = await _call_registered_tool(
        server,
        "council_create_council",
        {
            "council_id": "customer-git",
            "management_token": "wrong",
            "template": "test-template",
        },
    )

    assert blocked["success"] is False
    assert "not configured" in blocked["error"]

    monkeypatch.setenv("COUNCIL_MANAGEMENT_TOKEN", "secret-token")
    bad_token = await _call_registered_tool(
        server,
        "council_create_council",
        {
            "council_id": "customer-git",
            "management_token": "wrong",
            "template": "test-template",
        },
    )

    assert bad_token["success"] is False
    assert "Invalid or missing" in bad_token["error"]

    created = await _call_registered_tool(
        server,
        "council_create_council",
        {
            "council_id": "customer-git",
            "management_token": "secret-token",
            "template": "test-template",
            "description": "Customer git workflow council",
            "enabled": True,
        },
    )

    assert created["success"] is True
    assert created["council_id"] == "customer-git"
    assert created["council"]["enabled"] is True


@pytest.mark.asyncio
async def test_registry_hot_reloads_new_enabled_council(tmp_path, monkeypatch):
    store = _write_store(tmp_path, monkeypatch)
    registry = CouncilRegistry(load_council_catalog(str(store.catalog_path)), store.catalog_path)

    assert registry.council_ids == ("council-a",)

    store.create_council("council-b", template="test-template", enabled=True)

    service, normalized = await registry.service_for_propose(
        ProposeIntentInput(
            agent_id="agent-1",
            council_id="council-b",
            description="Read workspace state before continuing",
            target_resource="/workspace",
            justification="Need to inspect current files",
        ),
        require_explicit=True,
    )

    assert service.council_id == "council-b"
    assert normalized.council_id == "council-b"
    assert registry.council_ids == ("council-a", "council-b")


@pytest.mark.asyncio
async def test_registry_rejects_disabled_council(tmp_path, monkeypatch):
    store = _write_store(tmp_path, monkeypatch)
    store.create_council("council-b", template="test-template", enabled=False)
    registry = CouncilRegistry(load_council_catalog(str(store.catalog_path)), store.catalog_path)

    with pytest.raises(ValueError, match="disabled"):
        await registry.service_for_propose(
            ProposeIntentInput(
                agent_id="agent-1",
                council_id="council-b",
                description="Read workspace state before continuing",
                target_resource="/workspace",
                justification="Need to inspect current files",
            ),
            require_explicit=True,
        )

    store.set_enabled("council-b", True)
    service, normalized = await registry.service_for_propose(
        ProposeIntentInput(
            agent_id="agent-1",
            council_id="council-b",
            description="Read workspace state before continuing",
            target_resource="/workspace",
            justification="Need to inspect current files",
        ),
        require_explicit=True,
    )
    assert service.council_id == "council-b"
    assert normalized.council_id == "council-b"


def test_management_mutations_disabled_in_postgres_mode(monkeypatch):
    monkeypatch.setenv("COUNCIL_STORAGE_MODE", "postgres")
    error = authorize_management_call("any-token", mutating=True)
    assert "disabled in postgres storage mode" in error
    # reads stay available
    assert authorize_management_call("", mutating=False) == ""

    monkeypatch.setenv("COUNCIL_STORAGE_MODE", "redis")
    monkeypatch.delenv("COUNCIL_MANAGEMENT_TOKEN", raising=False)
    monkeypatch.delenv("NOMOS_COUNCIL_MANAGEMENT_TOKEN", raising=False)
    assert "management token is not configured" in authorize_management_call("", mutating=True)


def test_catalog_store_rejects_dot_ids_and_preflight_blocks_disk_writes(tmp_path, monkeypatch):
    monkeypatch.setenv("COUNCIL_STORAGE_MODE", "redis")
    store = _write_store(tmp_path, monkeypatch)

    for bad_id in ("..", ".hidden", "a..b", "trailing."):
        with pytest.raises(CouncilCatalogStoreError, match="council_id"):
            store.create_council(bad_id, template="test-template")

    dotted = store.create_council("team.ops", template="test-template", enabled=False)
    assert dotted.council_id == "team.ops"
    assert store.show_council("team.ops")["enabled"] is False
    toggled = store.set_enabled("team.ops", True)
    assert toggled.enabled is True
    assert store.set_enabled("team.ops", False).enabled is False

    before_catalog = store.catalog_path.read_text(encoding="utf-8")

    # Under alpha profile with valid secrets, public bind must fail BEFORE disk write.
    monkeypatch.setenv("NOMOS_DEPLOY_PROFILE", "alpha")
    monkeypatch.delenv("NOMOS_ALPHA_ALLOW_PUBLIC_BIND", raising=False)
    bad_profile = _minimal_profile("council-alpha")
    bad_profile["redis"] = {
        "host": "redis.internal",
        "password": "alpha-strong-redis-password",  # pragma: allowlist secret
        "account_integrity_key": "alpha-strong-integrity-key",  # pragma: allowlist secret
    }
    bad_profile["server"] = {"host": "0.0.0.0", "port": 9901}  # noqa: S104
    with pytest.raises(CouncilCatalogStoreError, match=r"nat\.host must not bind publicly"):
        store.update_council_profile("council-alpha", bad_profile)

    assert not (store.profile_dir / "council-alpha.yaml").exists()
    assert store.catalog_path.read_text(encoding="utf-8") == before_catalog


def test_catalog_store_preflight_resolves_catalog_server_override_in_alpha(tmp_path, monkeypatch):
    """Catalog-level server.host=127.0.0.1 overrides profile server.host=0.0.0.0 on disable."""
    catalog_path = tmp_path / "catalog.yaml"
    template_path = tmp_path / "template.yaml"
    profile = _minimal_profile("council-a")
    profile["redis"] = {
        "host": "redis.internal",
        "password": "alpha-strong-redis-password",  # pragma: allowlist secret
        "account_integrity_key": "alpha-strong-integrity-key",  # pragma: allowlist secret
    }
    profile["server"] = {"host": "0.0.0.0", "port": 9901}  # noqa: S104
    template_path.write_text(yaml.safe_dump(profile))
    catalog_path.write_text(
        yaml.safe_dump(
            {
                "default_council_id": "council-a",
                "server": {"host": "127.0.0.1", "port": 9901},
                "councils": {"council-a": {"config_file": "template.yaml"}},
            }
        )
    )
    store = CouncilCatalogStore(catalog_path=catalog_path, profile_dir=tmp_path / "councils")
    monkeypatch.setenv("NOMOS_DEPLOY_PROFILE", "alpha")
    monkeypatch.delenv("NOMOS_ALPHA_ALLOW_PUBLIC_BIND", raising=False)

    loaded = load_council_catalog(str(catalog_path))
    assert loaded.get("council-a").server.host == "127.0.0.1"

    disabled = store.set_enabled("council-a", False)
    assert disabled.enabled is False
    assert disabled.server.host == "127.0.0.1"

    enabled = store.set_enabled("council-a", True)
    assert enabled.enabled is True
    assert enabled.server.host == "127.0.0.1"


def test_catalog_store_disable_without_alpha_secrets_and_update_entry_override(
    tmp_path, monkeypatch
):
    """Disable works without live secrets; enabling still runs the deployment preflight."""
    catalog_path = tmp_path / "catalog.yaml"
    template_path = tmp_path / "template.yaml"
    profile = _minimal_profile("council-a")
    profile["enabled"] = True
    template_path.write_text(yaml.safe_dump(profile), encoding="utf-8")
    catalog_path.write_text(
        yaml.safe_dump(
            {
                "default_council_id": "council-a",
                "councils": {"council-a": {"config_file": "template.yaml"}},
            }
        ),
        encoding="utf-8",
    )
    store = CouncilCatalogStore(catalog_path=catalog_path, profile_dir=tmp_path / "councils")
    monkeypatch.setenv("NOMOS_DEPLOY_PROFILE", "alpha")
    monkeypatch.delenv("NOMOS_ALPHA_ALLOW_PUBLIC_BIND", raising=False)
    monkeypatch.delenv("COUNCIL_REDIS_PASSWORD", raising=False)
    monkeypatch.delenv("COUNCIL_REDIS_ACCOUNT_INTEGRITY_KEY", raising=False)

    # Disabling works even without runtime Redis secrets in the operator shell,
    # whereas re-enabling still requires preflight secrets.
    disabled = store.set_enabled("council-a", False)
    assert disabled.enabled is False
    with pytest.raises(CouncilCatalogStoreError, match=r"redis\.password is required"):
        store.set_enabled("council-a", True)

    # A later toggle changes an explicit catalog override and leaves the source profile intact.
    monkeypatch.setenv("NOMOS_DEPLOY_PROFILE", "dev")
    catalog_path.write_text(
        yaml.safe_dump(
            {
                "default_council_id": "council-a",
                "councils": {"council-a": {"config_file": "template.yaml", "enabled": True}},
            }
        ),
        encoding="utf-8",
    )
    before_profile = template_path.read_text(encoding="utf-8")
    assert not store.set_enabled("council-a", False).enabled
    assert not store.load_catalog().get("council-a").enabled
    assert template_path.read_text(encoding="utf-8") == before_profile


def test_catalog_store_preserves_safe_legacy_leading_underscore_and_hyphen_ids(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("COUNCIL_STORAGE_MODE", "redis")
    catalog_path = tmp_path / "catalog.yaml"
    legacy_profile_path = tmp_path / "councils" / "_ops.yaml"
    legacy_profile_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_profile = _minimal_profile("_ops")
    legacy_profile["enabled"] = True
    legacy_profile_path.write_text(yaml.safe_dump(legacy_profile), encoding="utf-8")
    catalog_path.write_text(
        yaml.safe_dump(
            {
                "default_council_id": "_ops",
                "councils": {"_ops": {"config_file": "councils/_ops.yaml"}},
            }
        ),
        encoding="utf-8",
    )
    store = CouncilCatalogStore(catalog_path=catalog_path, profile_dir=legacy_profile_path.parent)
    assert [c["council_id"] for c in store.list_councils()] == ["_ops"]
    assert store.show_council("_ops")["enabled"] is True
    assert store.set_enabled("_ops", False).enabled is False
    assert store.show_council("_ops")["enabled"] is False

    monkeypatch.setitem(
        catalog_store.TEMPLATE_CONFIGS,
        "test-template",
        str(legacy_profile_path),
    )
    assert store.create_council("-hyphen-id", template="test-template").council_id == "-hyphen-id"


@pytest.mark.asyncio
async def test_management_read_auth_controlled_by_config_and_env(tmp_path, monkeypatch):
    monkeypatch.setenv("COUNCIL_STORAGE_MODE", "redis")
    monkeypatch.setenv("COUNCIL_MANAGEMENT_TOKEN", "mgmt-secret-token")  # pragma: allowlist secret
    store = _write_store(tmp_path, monkeypatch)

    monkeypatch.setenv("COUNCIL_MANAGEMENT_ALLOW_UNAUTHENTICATED_READ", "false")
    server = Server("test-mgmt-read-env")
    register_server_handlers(server, config_file=str(store.catalog_path))

    for tool_name, args in (
        ("council_list_councils", {}),
        ("council_show_council", {"council_id": "council-a"}),
        ("council_validate_catalog", {}),
    ):
        denied = await _call_registered_tool(server, tool_name, args)
        assert denied["success"] is False
        assert "Invalid or missing council management token" in denied["error"]

        allowed = await _call_registered_tool(
            server,
            tool_name,
            {**args, "management_token": "mgmt-secret-token"},
        )
        assert allowed["success"] is True

    # Invalid non-boolean env value must fail closed for unauthenticated reads.
    assert authorize_management_call("", mutating=False) != ""
    monkeypatch.setenv("COUNCIL_MANAGEMENT_ALLOW_UNAUTHENTICATED_READ", "maybe")
    assert authorize_management_call("", mutating=False) != ""

    # Explicit server option overrides env true, while env false stays authoritative.
    monkeypatch.setenv("COUNCIL_MANAGEMENT_ALLOW_UNAUTHENTICATED_READ", "true")
    strict_server = Server("test-mgmt-read-explicit")
    register_server_handlers(
        strict_server,
        config_file=str(store.catalog_path),
        allow_unauthenticated_read=False,
    )
    denied_explicit = await _call_registered_tool(strict_server, "council_list_councils", {})
    assert denied_explicit["success"] is False
    assert "Invalid or missing council management token" in denied_explicit["error"]

    monkeypatch.setenv("COUNCIL_MANAGEMENT_ALLOW_UNAUTHENTICATED_READ", "false")
    assert authorize_management_call("", mutating=False, allow_unauthenticated_read=True) != ""


def test_catalog_store_serializes_concurrent_mutations(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    store = _write_store(tmp_path, monkeypatch)
    ids = [f"concurrent-{i}" for i in range(6)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(store.create_council, cid, template="test-template") for cid in ids]
        for fut in futures:
            fut.result()

    loaded = load_council_catalog(str(store.catalog_path))
    for cid in ids:
        assert cid in loaded.councils


def test_catalog_store_mutation_lock_preserves_group_rw_under_umask(tmp_path, monkeypatch):
    import os

    monkeypatch.setenv("COUNCIL_STORAGE_MODE", "redis")
    store = _write_store(tmp_path, monkeypatch)
    lock_path = store.catalog_dir / f".{store.catalog_path.name}.lock"

    previous_umask = os.umask(0o022)
    try:
        store.create_council("umask-test", template="test-template")
    finally:
        os.umask(previous_umask)

    assert lock_path.exists()
    assert lock_path.stat().st_mode & 0o777 == 0o660


def test_catalog_store_mutation_lock_failure_paths(tmp_path, monkeypatch):
    import os

    monkeypatch.setenv("COUNCIL_STORAGE_MODE", "redis")
    store = _write_store(tmp_path, monkeypatch)

    # 1. PermissionError from os.fchmod on an existing lockfile owned by another UID is tolerated.
    def deny_fchmod(fd: int, mode: int) -> None:
        raise PermissionError("operation not permitted")

    with monkeypatch.context() as mp:
        mp.setattr(catalog_store.os, "fchmod", deny_fchmod)
        assert store.create_council("fchmod-ignored", template="test-template").council_id == (
            "fchmod-ignored"
        )

    # 2. Failure in os.fdopen closes the opened fd and leaves subsequent mutations functional.
    sub_dir = tmp_path / "sub"
    sub_dir.mkdir()
    store = _write_store(sub_dir, monkeypatch)
    real_open = os.open
    real_fdopen = os.fdopen
    real_close = os.close
    lock_fd: list[int] = []
    closed_fds: list[int] = []
    inject_failure = True

    def tracked_open(path, flags, mode=0o777, *args, **kwargs):
        fd = real_open(path, flags, mode, *args, **kwargs)
        if str(path).endswith(".lock"):
            lock_fd.append(fd)
        return fd

    def fail_fdopen(fd, *args, **kwargs):
        nonlocal inject_failure
        if inject_failure and fd in lock_fd:
            inject_failure = False
            raise OSError("simulated fdopen failure")
        return real_fdopen(fd, *args, **kwargs)

    def tracked_close(fd: int) -> None:
        closed_fds.append(fd)
        real_close(fd)

    monkeypatch.setattr(catalog_store.os, "open", tracked_open)
    monkeypatch.setattr(catalog_store.os, "fdopen", fail_fdopen)
    monkeypatch.setattr(catalog_store.os, "close", tracked_close)

    with pytest.raises(OSError, match="simulated fdopen failure"):
        store.create_council("fdopen-fails", template="test-template")

    assert lock_fd and lock_fd[0] in closed_fds
    assert (
        store.create_council("fdopen-recovers", template="test-template").council_id
        == "fdopen-recovers"
    )
